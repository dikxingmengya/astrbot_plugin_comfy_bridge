"""QQ 文生图菜单的纯 mock 测试。

不导入 astrbot / botpy，不访问网络，也不发真实 QQ：这里用最小 FakeEvent /
FakeAPI 记录 send_menu 实际交给 botpy 的 payload，覆盖群聊、C2C、原消息 ID、
Markdown + keyboard、纯文本兜底、msg_seq 撞号重试和异常不回显敏感信息。

新版命令约定：生成指令 ``/文生图``，参数名/参数值/短预设开关只用英文；
列表和状态按钮继续填原指令 ``/生图列表``、``/生图状态``。
"""

from __future__ import annotations

import asyncio
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_comfy_bridge import comfy_bridge_media as media  # noqa: E402
from astrbot_plugin_comfy_bridge import comfy_bridge_menu as menu  # noqa: E402
from astrbot_plugin_comfy_bridge.comfy_bridge_ui import (  # noqa: E402
    UiAckLinks,
)

# 旧版中文标签 / 语法，任何菜单正文或按钮里都不应再出现。这里用拼接保留
# 断言，避免源码里再次出现这些字面量。
LEGACY_TOKENS = (
    "V4 " + "快修",
    "V3.1 " + "快修",
    "关" + "系统词",
    "负" + "面=",
    "brac" + "ket_" + "options",
)


class SequenceNumberError(RuntimeError):
    """模拟 botpy.errors.SequenceNumberError，只靠类名触发换号重试。"""


class FakeLogger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def _add(self, level: str, args: tuple) -> None:
        text = " ".join(str(arg) for arg in args)
        self.lines.append(f"{level} {text}")

    def info(self, *args, **kwargs) -> None:
        self._add("INFO", args)

    def warning(self, *args, **kwargs) -> None:
        self._add("WARNING", args)

    def error(self, *args, **kwargs) -> None:
        self._add("ERROR", args)

    def debug(self, *args, **kwargs) -> None:
        self._add("DEBUG", args)

    def exception(self, *args, **kwargs) -> None:
        self._add("EXCEPTION", args)


class FakeRoute:
    def __init__(self, method: str, path: str, **params: str) -> None:
        self.method = method
        self.path = path
        self.params = dict(params)


class FakeHTTP:
    """模拟 botpy ``_http.request(Route(...), json=payload)``。"""

    def __init__(self, api: "FakeAPI") -> None:
        self.api = api

    async def request(self, route: FakeRoute, json: dict | None = None) -> object:
        return self.api._handle_http(route, json or {})


class FakeAPI:
    def __init__(
        self,
        *,
        fail_rich: BaseException | None = None,
        fail_all: BaseException | None = None,
        seq_error_once: bool = False,
        result: object = None,
    ) -> None:
        self.calls: list[dict] = []
        self.http_calls: list[dict] = []
        self.fail_rich = fail_rich
        self.fail_all = fail_all
        self.seq_error_once = seq_error_once
        self.result = {"id": "fake-sent"} if result is None else result
        self._http = FakeHTTP(self)

    def _handle(self, kwargs: dict) -> object:
        self.calls.append(dict(kwargs))
        if self.seq_error_once:
            self.seq_error_once = False
            raise SequenceNumberError("msg_seq conflict")
        if self.fail_all is not None:
            raise self.fail_all
        if self.fail_rich is not None and kwargs.get("msg_type") == 2:
            raise self.fail_rich
        return self.result

    def _handle_http(self, route: FakeRoute, payload: dict) -> object:
        self.http_calls.append(
            {
                "method": route.method,
                "path": route.path,
                "params": dict(route.params),
                "json": dict(payload),
            }
        )
        if route.path == media.PREPARE_PATH:
            return {
                "upload_id": "upload-1",
                "presigned_url": (
                    "https://bucket.cos.ap-guangzhou.myqcloud.com/upload/obj"
                    "?sign=1"
                ),
                "expires_in": 3600,
            }
        if route.path == media.COMPLETE_PATH:
            return {
                "image_id": "102083127_3f9a1c4b7d2e8065",
                "url": "qqbot-media://image/v1/token_from_fake",
                "ttl": 7776000,
            }
        if route.path == media.DELETE_PATH:
            return {}
        return self._handle(payload)

    async def post_group_message(self, **kwargs) -> object:
        return self._handle(kwargs)

    async def post_c2c_message(self, **kwargs) -> object:
        return self._handle(kwargs)


class GroupOnlyAPI:
    """老版本 botpy 没有 BotAPI.post_c2c_message 时，事件方法应被使用。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def post_group_message(self, **kwargs) -> object:
        self.calls.append(dict(kwargs))
        return {"id": "fake-group-sent"}


class FakeRaw:
    def __init__(
        self,
        *,
        group_openid: str = "",
        user_openid: str = "",
        message_id: str = "MSG-1",
        channel_id: str = "",
    ) -> None:
        self.group_openid = group_openid
        self.author = SimpleNamespace(user_openid=user_openid)
        self.id = message_id
        self.channel_id = channel_id


class FakeMessageObj:
    def __init__(self, raw: FakeRaw, message_id: str) -> None:
        self.raw_message = raw
        self.message_id = message_id


class FakeBot:
    def __init__(self, api: object) -> None:
        self.api = api


class FakeEvent:
    def __init__(
        self,
        *,
        platform: str = "qq_official",
        api: object | None = None,
        raw: FakeRaw | None = None,
        message_id: str = "MSG-1",
        bot: object | None = None,
    ) -> None:
        self.platform = platform
        self.bot = bot if bot is not None else FakeBot(api)
        self.message_obj = FakeMessageObj(
            raw if raw is not None else FakeRaw(user_openid="USER-1"),
            message_id,
        )
        self.stopped = False
        self.event_c2c_calls: list[dict] = []

    def get_platform_name(self) -> str:
        return self.platform

    def stop_event(self) -> None:
        self.stopped = True

    async def post_c2c_message(self, **kwargs) -> object:
        self.event_c2c_calls.append(dict(kwargs))
        return {"id": "fake-event-c2c-sent"}


def _all_buttons(keyboard: dict) -> list[dict]:
    return [
        button
        for row in keyboard["content"]["rows"]
        for button in row["buttons"]
    ]


class MenuTextTests(unittest.TestCase):
    def test_markdown_menu_is_short_and_points_to_usage_index(self) -> None:
        text = menu.build_menu(True)
        lines = text.splitlines()

        # 只保留标题 + 一句操作说明 + 用法索引入口，不再承载参数文档。
        self.assertEqual(len(lines), 3)
        self.assertLessEqual(len(text), 80)
        self.assertIn("**🎨 生图菜单**", text)
        self.assertIn("选择预设后补提示词再发送", text)
        self.assertIn(menu.USAGE_COMMAND, text)
        self.assertNotIn(menu.PARAMS_COMMAND, text)

        # 菜单正文不列英文旗标、参数解释、例子、负面规则或模型档位说明。
        for forbidden in (
            "--model",
            "--profile",
            "--no-system",
            "-v4",
            "-v31",
            "-fast",
            "-模糊",
            "- 模糊",
            "fast-hands",
            "hd-hands",
            "realvisxl",
            "v3.1",
            "/文生图 --",
            "/文生图 少女",
        ):
            self.assertNotIn(forbidden, text)

        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertNotIn("/文生图" + "菜单", text)
        for legacy in LEGACY_TOKENS:
            self.assertNotIn(legacy, text)

    def test_plain_menu_is_copyable_and_points_to_usage_index(self) -> None:
        text = menu.build_menu(False)
        lines = text.splitlines()

        self.assertEqual(len(lines), 3)
        self.assertLessEqual(len(text), 80)
        self.assertNotIn("**", text)
        self.assertNotIn("`", text)
        self.assertNotIn("](", text)
        self.assertIn("🎨 生图菜单", text)
        self.assertIn("选择预设后补提示词再发送", text)
        # 纯文本兜底必须能让人通过 /生图用法 找到完整说明。
        self.assertIn(menu.USAGE_COMMAND, text)
        self.assertNotIn(menu.PARAMS_COMMAND, text)
        for legacy in LEGACY_TOKENS:
            self.assertNotIn(legacy, text)

    def test_keyboard_has_ten_buttons_two_per_row_and_bounded_labels(self) -> None:
        keyboard = menu.build_keyboard()
        rows = keyboard["content"]["rows"]
        buttons = _all_buttons(keyboard)

        # 7 个预设 + 列表/状态/用法 3 个导航 = 10 个；最多 2 个/行、5 行。
        self.assertEqual(len(buttons), len(menu.OPTIONS) + 3)
        self.assertEqual(len(buttons), 10)
        self.assertEqual([len(row["buttons"]) for row in rows], [2, 2, 2, 2, 2])
        self.assertLessEqual(len(rows), menu.MAX_ROWS)
        self.assertEqual(
            len({button["id"] for button in buttons}), len(buttons)
        )

        expected_labels = [
            "V4 快速+修手",
            "V4 高清+修手",
            "V3.1 快速+修手",
            "V3.1 高清+修手",
            "V4 快速",
            "V3.1 快速",
            "写实 快速",
            "任务列表",
            "状态",
            "用法",
        ]
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            expected_labels,
        )
        # 上限取完整标签所需的最小值，最长的是 V3.1 的 +修手/高清 档（14）。
        self.assertEqual(menu.MAX_LABEL_UNITS, 14)
        self.assertEqual(
            menu.MAX_LABEL_UNITS,
            max(menu._units(label) for label in expected_labels),
        )
        for label in expected_labels:
            self.assertLessEqual(menu._units(label), menu.MAX_LABEL_UNITS)
            # 空格只用于分隔模型/档位名，不用首尾空格或省略号凑宽度。
            self.assertEqual(label, label.strip())
            self.assertLessEqual(label.count(" "), 1)
            self.assertNotIn("\u3000", label)
            self.assertNotIn("…", label)

        preset_buttons = buttons[: len(menu.OPTIONS)]
        nav_buttons = buttons[len(menu.OPTIONS) :]
        expected_generation = {
            "/文生图 -v4 -fast-hands ",
            "/文生图 -v4 -hd-hands ",
            "/文生图 -v4 -fast ",
            "/文生图 -v31 -fast-hands ",
            "/文生图 -v31 -hd-hands ",
            "/文生图 -v31 -fast ",
            "/文生图 -realvisxl -fast ",
        }
        generation_data = {
            button["action"]["data"] for button in preset_buttons
        }
        self.assertEqual(generation_data, expected_generation)
        for value in generation_data:
            self.assertRegex(value, r"^/文生图 [-a-z0-9. ]+$")
            self.assertTrue(value.endswith(" "))

        # 预设只填入、不发送；静态导航点击直接发送。
        for button in preset_buttons:
            self.assertIs(button["action"]["enter"], False)
        self.assertEqual(
            [button["action"]["data"] for button in nav_buttons],
            [menu.TASK_LIST_COMMAND, menu.STATUS_COMMAND, menu.USAGE_COMMAND],
        )
        self.assertEqual(menu.USAGE_COMMAND, "/生图用法")
        self.assertEqual(menu.PARAMS_COMMAND, "/生图参数")
        for button in nav_buttons:
            self.assertIs(button["action"]["enter"], True)

        for button in buttons:
            action = button["action"]
            self.assertEqual(action["type"], 2)
            self.assertEqual(action["permission"], {"type": 2})

    def test_usage_keyboard_has_two_enter_buttons_in_one_row(self) -> None:
        keyboard = menu.build_usage_keyboard("文生图")
        rows = keyboard["content"]["rows"]
        buttons = _all_buttons(keyboard)

        self.assertEqual([len(row["buttons"]) for row in rows], [2])
        self.assertEqual(len(buttons), 2)
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["查看用法", "菜单"],
        )
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            ["/生图用法 ? 文生图", menu.MENU_COMMAND],
        )
        self.assertEqual(buttons[1]["action"]["data"], "/生图菜单")
        for button in buttons:
            self.assertEqual(button["action"]["type"], 2)
            self.assertIs(button["action"]["enter"], True)
            self.assertEqual(button["action"]["permission"], {"type": 2})
        self.assertEqual(
            len({button["id"] for button in buttons}), len(buttons)
        )
        # 带前导斜杠的指令名也归一到同一条按钮数据。
        self.assertEqual(
            menu.build_usage_keyboard("/生图列表"),
            menu.build_usage_keyboard("生图列表"),
        )
        self.assertEqual(
            _all_buttons(menu.build_usage_keyboard("生图列表"))[0]["action"][
                "data"
            ],
            "/生图用法 ? 生图列表",
        )
        with self.assertRaises(ValueError):
            menu.build_usage_keyboard("文生图 少女")

    def test_escape_markdown_only_changes_rich_text(self) -> None:
        raw = "未知参数：**x** <@1> [链接] # 标题"
        escaped = menu.escape_markdown(raw)
        for token in ("**x**", "<@1>", "[链接]"):
            self.assertNotIn(token, escaped)
        self.assertIn("\\*\\*x\\*\\*", escaped)
        self.assertIn("\\<@1\\>", escaped)
        self.assertIn("\\[链接\\]", escaped)
        self.assertIn("\\# 标题", escaped)

    def test_default_option_is_v4_fast_hands(self) -> None:
        self.assertEqual(menu.DEFAULT_MODEL, "v4")
        self.assertEqual(menu.DEFAULT_PROFILE, "fast-hands")
        self.assertEqual(menu.DEFAULT_OPTION, "-v4 -fast-hands")

        buttons = _all_buttons(menu.build_keyboard())
        first = buttons[0]
        self.assertEqual(first["render_data"]["style"], menu.STYLE_PRIMARY)
        self.assertEqual(first["render_data"]["label"], "V4 快速+修手")
        self.assertEqual(
            first["action"]["data"], "/文生图 -v4 -fast-hands "
        )

    def test_model_profile_matrix(self) -> None:
        self.assertEqual(menu.MODEL_PROFILES["v4"], menu.PROFILES)
        self.assertEqual(menu.MODEL_PROFILES["v3.1"], menu.PROFILES)
        self.assertEqual(menu.MODEL_PROFILES["realvisxl"], ("fast",))
        self.assertEqual(menu.PROFILES, ("fast", "fast-hands", "hd-hands"))

    def test_task_ack_text_is_exact_for_queued_and_running(self) -> None:
        queued = menu.build_task_ack(
            "0123456789abcdef",
            "V3.1",
            "高清+修手",
            system_prompt=False,
            has_negative=True,
        )
        self.assertEqual(
            queued,
            "已受理任务 01234567，图片正在排队，"
            "可点击「任务列表」或「状态」按钮查看生成情况。",
        )

        running = menu.build_task_ack(
            "0123456789abcdef",
            "V3.1",
            "高清+修手",
            system_prompt=False,
            has_negative=True,
            status="running",
        )
        self.assertEqual(
            running,
            "已受理任务 01234567，图片正在生成，"
            "可点击「任务列表」或「状态」按钮查看生成情况。",
        )

        # Markdown 与纯文本是同一句话：不额外加粗，也不展示模型/档位/系统词。
        plain = menu.build_task_ack(
            "0123456789abcdef",
            "V3.1",
            "高清+修手",
            system_prompt=False,
            has_negative=True,
            markdown=False,
        )
        self.assertEqual(plain, queued)
        self.assertNotIn("**", plain)
        self.assertNotIn("V3.1", plain)
        self.assertEqual(menu.build_task_ack("01234567", status="done"), queued)

    def test_task_ack_keyboard_has_only_list_and_status(self) -> None:
        keyboard = menu.build_task_ack_keyboard()
        rows = keyboard["content"]["rows"]
        buttons = _all_buttons(keyboard)

        # 只保留列表/状态两个快捷按钮，排成一行。
        self.assertEqual([len(row["buttons"]) for row in rows], [2])
        self.assertLessEqual(len(rows), menu.MAX_ROWS)
        self.assertEqual(len(buttons), 2)
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            [menu.TASK_LIST_COMMAND, menu.STATUS_COMMAND],
        )
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["任务列表", "状态"],
        )
        self.assertNotIn(
            menu.MENU_COMMAND,
            [button["action"]["data"] for button in buttons],
        )
        self.assertEqual(
            len({button["id"] for button in buttons}), len(buttons)
        )
        for button in buttons:
            action = button["action"]
            self.assertEqual(action["type"], 2)
            self.assertIs(action["enter"], True)
            self.assertEqual(action["permission"], {"type": 2})
            self.assertLessEqual(
                menu._units(button["render_data"]["label"]),
                menu.MAX_LABEL_UNITS,
            )

        # 菜单里的预设按钮仍然只填入，不自动发送；只有静态导航直接发送。
        menu_buttons = _all_buttons(menu.build_keyboard())
        for button in menu_buttons[: len(menu.OPTIONS)]:
            self.assertIs(button["action"]["enter"], False)
        for button in menu_buttons[len(menu.OPTIONS) :]:
            self.assertIs(button["action"]["enter"], True)
        self.assertEqual(menu.MENU_COMMAND, "/生图菜单")

    def test_no_legacy_chinese_tokens_in_text_or_buttons(self) -> None:
        texts = [menu.build_menu(True), menu.build_menu(False)]
        buttons = _all_buttons(menu.build_keyboard())
        values = texts + [
            button["action"]["data"]
            for button in buttons
        ] + [
            button["render_data"]["label"]
            for button in buttons
        ]
        for value in values:
            for legacy in LEGACY_TOKENS:
                self.assertNotIn(legacy, value)

    def test_menu_command_and_original_list_status_commands(self) -> None:
        self.assertEqual(menu.GENERATE_COMMAND, "/文生图")
        self.assertEqual(menu.MENU_COMMAND, "/生图菜单")
        self.assertEqual(menu.PARAMS_COMMAND, "/生图参数")
        self.assertEqual(menu.TASK_LIST_COMMAND, "/生图列表")
        self.assertEqual(menu.STATUS_COMMAND, "/生图状态")
        self.assertEqual(menu.USAGE_COMMAND, "/生图用法")


class SendMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._old_logger = menu.logger
        self.log = FakeLogger()
        menu.logger = self.log
        self._route_patch = mock.patch.object(
            media, "_route_factory", FakeRoute
        )
        self._route_patch.start()

    def tearDown(self) -> None:
        self._route_patch.stop()
        menu.logger = self._old_logger

    def _group_event(
        self, api: object, *, message_id: str = "MSG-GROUP-1"
    ) -> FakeEvent:
        return FakeEvent(
            api=api,
            raw=FakeRaw(group_openid="GROUP-OPENID-1"),
            message_id=message_id,
        )

    def _c2c_event(
        self, api: object, *, message_id: str = "MSG-C2C-1"
    ) -> FakeEvent:
        return FakeEvent(
            api=api,
            raw=FakeRaw(user_openid="USER-OPENID-1"),
            message_id=message_id,
        )

    async def test_usage_reply_has_two_buttons_and_escaped_markdown(self) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="MSG-USAGE-1")
        detail = "未知参数：**x** <@1>"

        ok = await menu.send_usage_reply(
            event, detail=detail, command="文生图"
        )

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(call["msg_id"], "MSG-USAGE-1")
        # 富消息只承载错处，不能出现纯文本兜底里的用法行。
        self.assertEqual(
            call["markdown"]["content"], menu.escape_markdown(detail)
        )
        self.assertIn("\\*\\*x\\*\\*", call["markdown"]["content"])
        self.assertIn("\\<@1\\>", call["markdown"]["content"])
        self.assertNotIn("**x**", call["markdown"]["content"])
        self.assertNotIn("查看用法", call["markdown"]["content"])
        self.assertNotIn("/生图用法", call["markdown"]["content"])
        buttons = _all_buttons(call["keyboard"])
        self.assertEqual(len(buttons), 2)
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["查看用法", "菜单"],
        )
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            ["/生图用法 ? 文生图", menu.MENU_COMMAND],
        )
        for button in buttons:
            self.assertIs(button["action"]["enter"], True)
        self.assertEqual(
            len({button["id"] for button in buttons}), len(buttons)
        )
        self.assertFalse(event.stopped)

    async def test_usage_reply_rich_failure_sends_one_plain_fallback(self) -> None:
        api = FakeAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = self._group_event(api, message_id="MSG-USAGE-FALLBACK")
        detail = "页码不合法：0"

        ok = await menu.send_usage_reply(
            event, detail=detail, command="生图列表"
        )

        self.assertTrue(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        rich, plain = api.calls
        self.assertEqual(rich["markdown"]["content"], detail)
        self.assertEqual(plain["msg_id"], "MSG-USAGE-FALLBACK")
        self.assertEqual(
            plain["content"],
            f"{detail}\n查看用法：/生图用法 ? 生图列表",
        )
        self.assertNotIn("keyboard", plain)
        self.assertNotIn("markdown", plain)

    async def test_usage_reply_both_transports_failing_returns_false(self) -> None:
        api = FakeAPI(
            fail_all=RuntimeError(
                "SECRET-TOKEN-abc123 GROUP-OPENID-1 MSG-LEAK-1"
            )
        )
        event = self._group_event(api)

        ok = await menu.send_usage_reply(
            event, detail="提示词不能为空", command="文生图"
        )

        self.assertFalse(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        joined = "\n".join(self.log.lines)
        self.assertNotIn("SECRET-TOKEN-abc123", joined)
        self.assertNotIn("GROUP-OPENID-1", joined)
        self.assertNotIn("MSG-LEAK-1", joined)
        self.assertIn("RuntimeError", joined)

    async def test_usage_reply_non_qq_does_not_send(self) -> None:
        event = FakeEvent(platform="aiocqhttp", api=FakeAPI())

        ok = await menu.send_usage_reply(
            event, detail="提示词不能为空", command="文生图"
        )

        self.assertFalse(ok)
        self.assertEqual(event.bot.api.calls, [])

    async def test_group_send_is_passive_markdown_with_keyboard(self) -> None:
        api = FakeAPI()
        event = self._group_event(api)

        ok = await menu.send_menu(event)

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["group_openid"], "GROUP-OPENID-1")
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(call["msg_id"], "MSG-GROUP-1")
        self.assertEqual(call["markdown"]["content"], menu.build_menu(True))
        self.assertEqual(call["keyboard"], menu.build_keyboard())
        self.assertGreaterEqual(call["msg_seq"], 10001)
        self.assertLessEqual(call["msg_seq"], 100000)
        # 本模块只负责发；stop_event 由主插件按返回值调用。
        self.assertFalse(event.stopped)

    async def test_c2c_send_uses_botpy_api(self) -> None:
        api = FakeAPI()
        event = self._c2c_event(api)

        ok = await menu.send_menu(event)

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["openid"], "USER-OPENID-1")
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(call["msg_id"], "MSG-C2C-1")
        self.assertFalse(event.stopped)

    async def test_c2c_falls_back_to_event_method_without_botpy_api(self) -> None:
        api = GroupOnlyAPI()
        event = self._c2c_event(api, message_id="MSG-C2C-2")

        ok = await menu.send_menu(event)

        self.assertTrue(ok)
        self.assertEqual(api.calls, [])
        self.assertEqual(len(event.event_c2c_calls), 1)
        call = event.event_c2c_calls[0]
        self.assertEqual(call["openid"], "USER-OPENID-1")
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(call["msg_id"], "MSG-C2C-2")

    async def test_message_id_falls_back_to_raw_message_id(self) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="")
        event.message_obj.message_id = ""
        event.message_obj.raw_message.id = "RAW-MSG-9"

        ok = await menu.send_menu(event)

        self.assertTrue(ok)
        self.assertEqual(api.calls[0]["msg_id"], "RAW-MSG-9")

    async def test_non_qq_and_guild_events_return_false_without_sending(
        self,
    ) -> None:
        aiocqhttp = FakeEvent(platform="aiocqhttp", api=FakeAPI())
        self.assertFalse(await menu.send_menu(aiocqhttp))
        self.assertEqual(aiocqhttp.bot.api.calls, [])

        guild_api = FakeAPI()
        guild = FakeEvent(
            api=guild_api,
            raw=FakeRaw(channel_id="CHANNEL-1", message_id="GUILD-MSG-1"),
        )
        self.assertFalse(await menu.send_menu(guild))
        self.assertEqual(guild_api.calls, [])

    async def test_missing_message_id_or_bot_returns_false(self) -> None:
        api = FakeAPI()
        no_id = FakeEvent(api=api, raw=FakeRaw(group_openid="GROUP-1"), message_id="")
        no_id.message_obj.message_id = ""
        no_id.message_obj.raw_message.id = ""
        self.assertFalse(await menu.send_menu(no_id))
        self.assertEqual(api.calls, [])

        no_bot = FakeEvent(
            api=api,
            raw=FakeRaw(group_openid="GROUP-1"),
            message_id="MSG-1",
            bot=None,
        )
        no_bot.bot = None
        self.assertFalse(await menu.send_menu(no_bot))
        self.assertEqual(api.calls, [])

    async def test_rich_failure_falls_back_to_copyable_plain_text(self) -> None:
        api = FakeAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = self._group_event(api, message_id="MSG-FALLBACK-1")

        ok = await menu.send_menu(event)

        self.assertTrue(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        plain = api.calls[1]
        self.assertEqual(plain["msg_id"], "MSG-FALLBACK-1")
        self.assertEqual(plain["content"], menu.build_menu(False))
        self.assertNotIn("markdown", plain)
        self.assertNotIn("keyboard", plain)
        # 纯文本兜底只给短说明和 /生图用法 入口，不再重复参数文档。
        self.assertIn(menu.USAGE_COMMAND, plain["content"])
        self.assertIn("选择预设后补提示词再发送", plain["content"])
        self.assertNotIn(menu.PARAMS_COMMAND, plain["content"])
        self.assertNotIn("--model", plain["content"])
        self.assertNotIn("-v4", plain["content"])
        self.assertFalse(event.stopped)

    async def test_group_task_ack_is_same_markdown_message_with_buttons(
        self,
    ) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="MSG-ACK-1")

        ok = await menu.send_task_ack(
            event,
            task_id="0123456789abcdef",
            model_label="V4",
            profile_label="快速+修手",
            system_prompt=True,
            has_negative=False,
        )

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["group_openid"], "GROUP-OPENID-1")
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(call["msg_id"], "MSG-ACK-1")
        self.assertEqual(
            call["markdown"]["content"],
            menu.build_task_ack(
                "0123456789abcdef", "V4", "快速+修手", markdown=True
            ),
        )
        self.assertEqual(call["keyboard"], menu.build_task_ack_keyboard())
        self.assertGreaterEqual(call["msg_seq"], 10001)
        self.assertLessEqual(call["msg_seq"], 100000)
        self.assertIn("01234567", call["markdown"]["content"])
        self.assertIn("图片正在排队", call["markdown"]["content"])
        self.assertNotIn("V4 / 快速+修手", call["markdown"]["content"])

    async def test_task_ack_reports_running_from_status_getter(self) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="MSG-ACK-RUNNING")

        async def running() -> str:
            return "running"

        ok = await menu.send_task_ack(
            event,
            task_id="0123456789abcdef",
            model_label="V4",
            profile_label="快速+修手",
            status_getter=running,
        )

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        content = api.calls[0]["markdown"]["content"]
        self.assertIn("图片正在生成", content)
        self.assertNotIn("图片正在排队", content)
        buttons = _all_buttons(api.calls[0]["keyboard"])
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            [menu.TASK_LIST_COMMAND, menu.STATUS_COMMAND],
        )

    async def test_task_ack_status_getter_failure_falls_back_to_queued(
        self,
    ) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="MSG-ACK-STATUS-FAIL")

        async def broken() -> str:
            raise RuntimeError("SECRET-TOKEN-abc123")

        ok = await menu.send_task_ack(
            event,
            task_id="0123456789abcdef",
            status_getter=broken,
        )

        self.assertTrue(ok)
        self.assertIn("图片正在排队", api.calls[0]["markdown"]["content"])
        joined = "\n".join(self.log.lines)
        self.assertNotIn("SECRET-TOKEN-abc123", joined)
        self.assertIn("RuntimeError", joined)

    async def test_task_ack_uses_one_web_token_for_both_url_buttons(self) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="MSG-ACK-WEB")
        links = UiAckLinks(
            list_url=(
                "https://bot.example.com/comfy-bridge/v1/ui/"
                "#t=" + "a" * 43
            ),
            status_url=(
                "https://bot.example.com/comfy-bridge/v1/ui/"
                "#t=" + "a" * 43 + "&v=status"
            ),
        )

        ok = await menu.send_task_ack(
            event,
            task_id="0123456789abcdef",
            model_label="V4",
            profile_label="快速+修手",
            ack_links=links,
        )

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["msg_id"], "MSG-ACK-WEB")
        buttons = _all_buttons(call["keyboard"])
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["任务列表", "状态"],
        )
        self.assertEqual(
            [button["action"]["type"] for button in buttons], [0, 0]
        )
        self.assertEqual(buttons[0]["action"]["data"], links.list_url)
        self.assertEqual(buttons[1]["action"]["data"], links.status_url)
        self.assertIn("a" * 43, buttons[0]["action"]["data"])
        self.assertIn("a" * 43, buttons[1]["action"]["data"])
        # 正文仍复用旧文案，不把 token/URL 拼进 Markdown 文本。
        self.assertEqual(
            call["markdown"]["content"],
            menu.build_task_ack("0123456789abcdef", "V4", "快速+修手"),
        )
        self.assertNotIn("a" * 43, call["markdown"]["content"])
        self.assertNotIn("https://", call["markdown"]["content"])

    async def test_task_ack_link_fallback_keeps_plain_text_without_token(
        self,
    ) -> None:
        api = FakeAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = self._group_event(api, message_id="MSG-ACK-WEB-FALLBACK")
        links = UiAckLinks(
            list_url="https://bot.example.com/comfy-bridge/v1/ui/#t=" + "b" * 43,
            status_url=(
                "https://bot.example.com/comfy-bridge/v1/ui/"
                "#t=" + "b" * 43 + "&v=status"
            ),
        )

        ok = await menu.send_task_ack(
            event,
            task_id="0123456789abcdef",
            ack_links=links,
        )

        self.assertTrue(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        plain = api.calls[1]
        self.assertNotIn("keyboard", plain)
        self.assertNotIn("b" * 43, plain["content"])
        self.assertEqual(
            plain["content"],
            "已受理任务 01234567，图片正在排队，"
            "可点击「任务列表」或「状态」按钮查看生成情况。",
        )

    async def test_c2c_task_ack_with_web_links_uses_both_urls(self) -> None:
        api = FakeAPI()
        event = self._c2c_event(api, message_id="MSG-ACK-C2C-WEB")
        links = UiAckLinks(
            list_url="https://bot.example.com/comfy-bridge/v1/ui/#t=" + "c" * 43,
            status_url=(
                "https://bot.example.com/comfy-bridge/v1/ui/"
                "#t=" + "c" * 43 + "&v=status"
            ),
        )

        ok = await menu.send_task_ack(
            event,
            task_id="fedcba9876543210",
            ack_links=links,
        )

        self.assertTrue(ok)
        call = api.calls[0]
        self.assertEqual(call["openid"], "USER-OPENID-1")
        self.assertEqual(call["msg_id"], "MSG-ACK-C2C-WEB")
        buttons = _all_buttons(call["keyboard"])
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            [links.list_url, links.status_url],
        )
        self.assertEqual(
            [button["action"]["type"] for button in buttons], [0, 0]
        )

    async def test_c2c_task_ack_reuses_event_message_id_and_buttons(self) -> None:
        api = FakeAPI()
        event = self._c2c_event(api, message_id="MSG-ACK-C2C")

        ok = await menu.send_task_ack(
            event,
            task_id="fedcba9876543210",
            model_label="V3.1",
            profile_label="快速",
        )

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["openid"], "USER-OPENID-1")
        self.assertEqual(call["msg_id"], "MSG-ACK-C2C")
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(call["keyboard"], menu.build_task_ack_keyboard())

    async def test_task_ack_rich_failure_sends_exactly_one_plain_fallback(
        self,
    ) -> None:
        api = FakeAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = self._group_event(api, message_id="MSG-ACK-FALLBACK")

        ok = await menu.send_task_ack(
            event,
            task_id="0123456789abcdef",
            model_label="V4",
            profile_label="快速+修手",
            system_prompt=False,
            has_negative=True,
        )

        self.assertTrue(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        plain = api.calls[1]
        self.assertEqual(plain["msg_id"], "MSG-ACK-FALLBACK")
        self.assertEqual(
            plain["content"],
            menu.build_task_ack(
                "0123456789abcdef",
                "V4",
                "快速+修手",
                system_prompt=False,
                has_negative=True,
                markdown=False,
            ),
        )
        self.assertNotIn("markdown", plain)
        self.assertNotIn("keyboard", plain)
        self.assertEqual(
            plain["content"],
            "已受理任务 01234567，图片正在排队，"
            "可点击「任务列表」或「状态」按钮查看生成情况。",
        )
        self.assertNotIn("系统词关", plain["content"])
        self.assertFalse(event.stopped)

    async def test_task_ack_plain_fallback_refreshes_status(self) -> None:
        api = FakeAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = self._group_event(api, message_id="MSG-ACK-REFRESH")
        statuses = iter(("queued", "running"))
        calls = 0

        async def changing_status() -> str:
            nonlocal calls
            calls += 1
            return next(statuses)

        ok = await menu.send_task_ack(
            event,
            task_id="0123456789abcdef",
            status_getter=changing_status,
        )

        self.assertTrue(ok)
        self.assertEqual(calls, 2)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        self.assertIn("图片正在排队", api.calls[0]["markdown"]["content"])
        self.assertIn("图片正在生成", api.calls[1]["content"])

    async def test_task_ack_both_transports_failing_returns_false_without_leaking(
        self,
    ) -> None:
        api = FakeAPI(
            fail_all=RuntimeError(
                "SECRET-TOKEN-abc123 GROUP-OPENID-1 MSG-LEAK-1"
            )
        )
        event = self._group_event(api)

        ok = await menu.send_task_ack(
            event,
            task_id="0123456789abcdef",
            model_label="V4",
            profile_label="快速+修手",
        )

        self.assertFalse(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        joined = "\n".join(self.log.lines)
        self.assertNotIn("SECRET-TOKEN-abc123", joined)
        self.assertNotIn("GROUP-OPENID-1", joined)
        self.assertNotIn("MSG-LEAK-1", joined)
        self.assertIn("RuntimeError", joined)

    async def test_sent_payload_has_no_legacy_tokens(self) -> None:
        api = FakeAPI()
        event = self._group_event(api)

        self.assertTrue(await menu.send_menu(event))

        rich = api.calls[0]
        serialized = repr(rich)
        for legacy in LEGACY_TOKENS:
            self.assertNotIn(legacy, serialized)

    async def test_group_result_card_is_one_passive_markdown_with_preview_and_buttons(
        self,
    ) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="MSG-RESULT-1")
        task_id = "0123456789abcdef0123456789abcdef"
        preview_url = (
            f"https://bot.example.com/comfy-bridge/v1/public/preview/"
            f"{task_id}?exp=1700000000&sig=abc_DEF-123"
        )

        ok = await menu.send_result_card(
            event,
            task_id=task_id,
            preview_url=preview_url,
            width=512,
            height=384,
        )

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(
            api.http_calls[0]["params"], {"group_openid": "GROUP-OPENID-1"}
        )
        self.assertEqual(api.http_calls[0]["path"], media.GROUP_MESSAGE_PATH)
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(call["msg_id"], "MSG-RESULT-1")
        # 平台侧强制校验图片转存；外链回退也不会静默破图。
        self.assertIs(call["force_verify_image_resource"], True)
        self.assertEqual(
            call["markdown"]["content"],
            "生图完成（任务 01234567）\n"
            f"![预览 #512px #384px]({preview_url})",
        )
        # 正文只有完成文案与预览；下载只出现在按钮里。
        self.assertEqual(len(call["markdown"]["content"].splitlines()), 2)
        self.assertNotIn("/生图下载", call["markdown"]["content"])
        buttons = _all_buttons(call["keyboard"])
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["菜单", "原图下载"],
        )
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            ["/生图菜单", f"/生图下载 {task_id}"],
        )
        for button in buttons:
            self.assertIs(button["action"]["enter"], True)
        self.assertEqual(len(call["keyboard"]["content"]["rows"]), 1)
        self.assertEqual(len(call["keyboard"]["content"]["rows"][0]["buttons"]), 2)
        self.assertGreaterEqual(call["msg_seq"], 10001)
        self.assertLessEqual(call["msg_seq"], 100000)
        self.assertFalse(event.stopped)

    async def test_result_card_uploads_qq_media_and_cleans_up_same_account(
        self,
    ) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="MSG-RESULT-MEDIA")
        task_id = "0123456789abcdef0123456789abcdef"
        uploaded = media.MarkdownImage(
            image_id="102083127_3f9a1c4b7d2e8065",
            url="qqbot-media://image/v1/token_from_upload",
            ttl=7776000,
        )
        download_url = (
            "https://bot.example.com/comfy-bridge/v1/public/download/"
            f"{task_id}?exp=1700000000&sig=download"
        )
        upload = mock.AsyncMock(return_value=uploaded)
        delete = mock.AsyncMock(return_value=None)
        with mock.patch.object(
            media, "upload_markdown_image", upload
        ), mock.patch.object(media, "delete_markdown_image", delete):
            ok = await menu.send_result_card(
                event,
                task_id=task_id,
                preview_url="https://bot.example.com/preview",
                width=512,
                height=384,
                image_bytes=b"reencoded-thumbnail",
                image_mime="image/png",
                download_url=download_url,
            )

        self.assertTrue(ok)
        upload.assert_awaited_once()
        self.assertIs(upload.await_args.args[0], api)
        self.assertEqual(upload.await_args.args[1], b"reencoded-thumbnail")
        self.assertEqual(
            upload.await_args.kwargs["content_type"], "image/png"
        )
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(
            call["markdown"]["content"],
            "生图完成（任务 01234567）\n"
            "![预览 #512px #384px]"
            "(qqbot-media://image/v1/token_from_upload)",
        )
        self.assertNotIn("https://bot.example.com/preview", repr(call))
        self.assertIs(call["force_verify_image_resource"], True)
        buttons = _all_buttons(call["keyboard"])
        self.assertEqual(buttons[1]["render_data"]["label"], "原图下载")
        self.assertEqual(buttons[1]["action"]["type"], 0)
        self.assertEqual(buttons[1]["action"]["data"], download_url)
        self.assertNotIn("enter", buttons[1]["action"])
        delete.assert_awaited_once_with(api, uploaded.image_id)

    async def test_result_card_media_failure_without_external_link_returns_false(
        self,
    ) -> None:
        api = FakeAPI()
        event = self._group_event(api)
        upload = mock.AsyncMock(side_effect=media.MediaImageUploadError("no"))
        delete = mock.AsyncMock(return_value=None)
        with mock.patch.object(
            media, "upload_markdown_image", upload
        ), mock.patch.object(media, "delete_markdown_image", delete):
            ok = await menu.send_result_card(
                event,
                task_id="0123456789abcdef0123456789abcdef",
                width=512,
                height=384,
                image_bytes=b"thumb",
                image_mime="image/png",
            )

        # 没有可校验外链时绝不发破图，由调用方回退原生图片消息。
        self.assertFalse(ok)
        self.assertEqual(api.calls, [])
        delete.assert_not_awaited()

    async def test_result_card_media_failure_uses_verified_external_fallback(
        self,
    ) -> None:
        api = FakeAPI()
        event = self._group_event(api)
        preview_url = (
            "https://bot.example.com/comfy-bridge/v1/public/preview/"
            "0123456789abcdef0123456789abcdef?exp=1&sig=s"
        )
        upload = mock.AsyncMock(side_effect=media.MediaImageUploadError("no"))
        with mock.patch.object(media, "upload_markdown_image", upload):
            ok = await menu.send_result_card(
                event,
                task_id="0123456789abcdef0123456789abcdef",
                preview_url=preview_url,
                width=512,
                height=384,
                image_bytes=b"thumb",
                image_mime="image/png",
            )

        self.assertTrue(ok)
        call = api.calls[0]
        self.assertIn(preview_url, call["markdown"]["content"])
        # 外链回退也由平台强制校验转存，失败会返回错误而不是破图。
        self.assertIs(call["force_verify_image_resource"], True)

    async def test_result_card_send_failure_still_cleans_up_media(self) -> None:
        api = FakeAPI(fail_rich=RuntimeError("send failed"))
        event = self._group_event(api)
        uploaded = media.MarkdownImage(
            image_id="image-1",
            url="qqbot-media://image/v1/token_fail",
        )
        upload = mock.AsyncMock(return_value=uploaded)
        delete = mock.AsyncMock(return_value=None)
        with mock.patch.object(
            media, "upload_markdown_image", upload
        ), mock.patch.object(media, "delete_markdown_image", delete):
            ok = await menu.send_result_card(
                event,
                task_id="0123456789abcdef0123456789abcdef",
                width=512,
                height=384,
                image_bytes=b"thumb",
                image_mime="image/png",
            )

        self.assertFalse(ok)
        # 只尝试一次富消息，不做纯文本兜底；失败后仍清理本次素材。
        self.assertEqual([call["msg_type"] for call in api.calls], [2])
        delete.assert_awaited_once_with(api, "image-1")

    async def test_result_card_cancellation_still_cleans_up_media(self) -> None:
        api = FakeAPI()
        event = self._group_event(api)
        uploaded = media.MarkdownImage(
            image_id="image-cancel",
            url="qqbot-media://image/v1/token_cancel",
        )
        entered = asyncio.Event()

        async def hang(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        upload = mock.AsyncMock(return_value=uploaded)
        delete = mock.AsyncMock(return_value=None)
        with mock.patch.object(
            media, "upload_markdown_image", upload
        ), mock.patch.object(
            media, "delete_markdown_image", delete
        ), mock.patch.object(
            menu.media, "send_markdown_message", hang
        ):
            task = asyncio.create_task(
                menu.send_result_card(
                    event,
                    task_id="0123456789abcdef0123456789abcdef",
                    width=512,
                    height=384,
                    image_bytes=b"thumb",
                    image_mime="image/png",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            # shield 让删除任务在取消后继续跑完；等待它完成再断言。
            for _ in range(50):
                if delete.await_count:
                    break
                await asyncio.sleep(0.01)

        delete.assert_awaited_once_with(api, "image-cancel")

    async def test_c2c_result_card_reuses_event_message_id(self) -> None:
        api = FakeAPI()
        event = self._c2c_event(api, message_id="MSG-RESULT-C2C")
        task_id = "fedcba9876543210fedcba9876543210"
        preview_url = (
            f"https://bot.example.com/comfy-bridge/v1/public/preview/"
            f"{task_id}?exp=1700000000&sig=sig"
        )
        download_url = (
            f"https://bot.example.com/comfy-bridge/v1/public/download/"
            f"{task_id}?exp=1700000000&sig=download"
        )

        ok = await menu.send_result_card(
            event,
            task_id=task_id,
            preview_url=preview_url,
            width=256,
            height=128,
            download_url=download_url,
        )

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(api.http_calls[0]["path"], media.C2C_MESSAGE_PATH)
        self.assertEqual(
            api.http_calls[0]["params"], {"openid": "USER-OPENID-1"}
        )
        self.assertEqual(call["msg_id"], "MSG-RESULT-C2C")
        self.assertEqual(call["msg_type"], 2)
        self.assertIn("生图完成（任务 fedcba98）", call["markdown"]["content"])
        button = _all_buttons(call["keyboard"])[1]
        self.assertEqual(button["render_data"]["label"], "原图下载")
        self.assertEqual(button["action"]["type"], 0)
        self.assertEqual(button["action"]["data"], download_url)
        self.assertNotIn("enter", button["action"])

    async def test_result_card_sequence_collision_retries_with_new_seq(self) -> None:
        api = FakeAPI(seq_error_once=True)
        event = self._group_event(api, message_id="MSG-RESULT-SEQ")
        task_id = "0123456789abcdef0123456789abcdef"

        ok = await menu.send_result_card(
            event,
            task_id=task_id,
            preview_url=(
                "https://bot.example.com/comfy-bridge/v1/public/preview/"
                f"{task_id}?exp=1700000000&sig=sig"
            ),
            width=512,
            height=256,
        )

        self.assertTrue(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 2])
        self.assertEqual(api.calls[0]["msg_id"], "MSG-RESULT-SEQ")
        self.assertEqual(api.calls[1]["msg_id"], "MSG-RESULT-SEQ")
        self.assertNotEqual(
            api.calls[0]["msg_seq"], api.calls[1]["msg_seq"]
        )

    async def test_result_card_rich_failure_has_no_plain_fallback(self) -> None:
        api = FakeAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = self._group_event(api, message_id="MSG-RESULT-FAIL")

        ok = await menu.send_result_card(
            event,
            task_id="0123456789abcdef0123456789abcdef",
            preview_url=(
                "https://bot.example.com/comfy-bridge/v1/public/preview/"
                "0123456789abcdef0123456789abcdef?exp=1700000000&sig=sig"
            ),
            width=512,
            height=512,
        )

        # 只尝试富消息；调用方必须回退到原有“文字 + 原图”，不能只发完成文案。
        self.assertFalse(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2])
        joined = "\n".join(self.log.lines)
        self.assertIn("RuntimeError", joined)

    async def test_download_link_rich_markdown(self) -> None:
        api = FakeAPI()
        event = self._group_event(api, message_id="MSG-DOWNLOAD-1")
        task_id = "0123456789abcdef0123456789abcdef"
        download_url = (
            f"https://bot.example.com/comfy-bridge/v1/public/download/"
            f"{task_id}?exp=1700000000&sig=abc_DEF-123"
        )

        ok = await menu.send_download_link(
            event, task_id=task_id, download_url=download_url
        )

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["msg_id"], "MSG-DOWNLOAD-1")
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(
            call["markdown"]["content"],
            "原图下载（任务 01234567）\n"
            f"[点击下载原图]({download_url})",
        )
        buttons = _all_buttons(call["keyboard"])
        self.assertEqual(len(buttons), 1)
        self.assertEqual(buttons[0]["render_data"]["label"], "下载原图")
        self.assertEqual(buttons[0]["action"]["type"], 0)
        self.assertEqual(buttons[0]["action"]["data"], download_url)
        self.assertEqual(
            buttons[0]["action"]["permission"], {"type": 2}
        )
        self.assertNotIn("enter", buttons[0]["action"])
        self.assertNotIn("attachment", call["markdown"]["content"])

    async def test_sequence_collision_retries_with_new_seq(self) -> None:
        api = FakeAPI(seq_error_once=True)
        event = self._group_event(api)

        ok = await menu.send_menu(event)

        self.assertTrue(ok)
        self.assertEqual(len(api.calls), 2)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 2])
        self.assertNotEqual(
            api.calls[0]["msg_seq"], api.calls[1]["msg_seq"]
        )

    async def test_both_transports_failing_returns_false_without_leaking(
        self,
    ) -> None:
        api = FakeAPI(
            fail_all=RuntimeError(
                "SECRET-TOKEN-abc123 GROUP-OPENID-1 MSG-LEAK-1"
            )
        )
        event = self._group_event(api)

        ok = await menu.send_menu(event)

        self.assertFalse(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        joined = "\n".join(self.log.lines)
        self.assertNotIn("SECRET-TOKEN-abc123", joined)
        self.assertNotIn("GROUP-OPENID-1", joined)
        self.assertNotIn("MSG-LEAK-1", joined)
        self.assertIn("RuntimeError", joined)

    async def test_empty_success_response_falls_back_to_plain(self) -> None:
        api = FakeAPI(result=None)
        # FakeAPI 把 result=None 当默认成功值，这里显式改成空响应。
        api.result = None
        event = self._group_event(api)

        ok = await menu.send_menu(event)

        self.assertFalse(ok)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])


if __name__ == "__main__":
    unittest.main()
