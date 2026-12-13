"""命令鉴权与异步图片投递的模拟测试。

这里用最小 astrbot stub 加载插件包，不依赖正在运行的 AstrBot 进程。QQ 官方的
行为按本地源码 ``astrbot/core/platform/sources/qqofficial/qqofficial_message_event.py``
模拟：``event.send(MessageChain)`` 用收到消息的 ``message_id`` 走被动回复；
``_parse_to_qqofficial`` 对 ``Image.fromFileSystem`` 生成的 ``file://`` URI 读取
本地文件并转 base64 上传。
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import tempfile
import time
import types
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_DIR = PLUGIN_DIR.parent
for _path in (str(WORKSPACE_DIR), str(PLUGIN_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)


@dataclass
class FakePlain:
    text: str
    type: str = "plain"


@dataclass
class FakeImage:
    file: str
    path: str
    type: str = "image"


class FakeMessageChain:
    def __init__(self, chain: list[object] | None = None) -> None:
        self.chain = list(chain or [])

    def message(self, text: str) -> "FakeMessageChain":
        self.chain.append(FakePlain(text))
        return self

    def file_image(self, path: str) -> "FakeMessageChain":
        resolved = Path(path).resolve(strict=False)
        self.chain.append(FakeImage(file=resolved.as_uri(), path=str(resolved)))
        return self


@dataclass
class FakeResult:
    text: str


class FakeLogger:
    def info(self, *args, **kwargs) -> None:
        pass

    def warning(self, *args, **kwargs) -> None:
        pass

    def error(self, *args, **kwargs) -> None:
        pass

    def exception(self, *args, **kwargs) -> None:
        pass

    def debug(self, *args, **kwargs) -> None:
        pass


class FakeFilter:
    @staticmethod
    def command(*args, **kwargs):
        def decorator(func):
            return func

        return decorator

    @staticmethod
    def llm_tool(*args, **kwargs):
        def decorator(func):
            return func

        return decorator


def _install_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return

    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = FakeLogger()

    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.AstrMessageEvent = object
    event_mod.MessageChain = FakeMessageChain
    event_mod.filter = FakeFilter

    star_mod = types.ModuleType("astrbot.api.star")

    class Star:
        def __init__(self, context, config=None) -> None:
            self.context = context
            self.config = config

    class StarTools:
        data_dir: str | None = None

        @staticmethod
        def get_data_dir(name: str) -> Path:
            assert StarTools.data_dir is not None
            return Path(StarTools.data_dir)

    star_mod.Context = object
    star_mod.Star = Star
    star_mod.StarTools = StarTools

    astrbot.api = api
    astrbot.api.event = event_mod
    astrbot.api.star = star_mod
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod


_install_astrbot_stubs()

from astrbot_plugin_comfy_bridge import comfy_bridge_media as media  # noqa: E402
from astrbot_plugin_comfy_bridge import main as bridge_main  # noqa: E402
from astrbot_plugin_comfy_bridge.comfy_bridge_queue import (  # noqa: E402
    CAPABILITY_ANIME_PRESETS_V1,
    CAPABILITY_ASSET_HISTORY_V1,
    CAPABILITY_SIZES_V1,
    GENERATION_MODEL_ANIMAGINE_V4,
    GENERATION_MODEL_ANIMAGINE_V31,
    GENERATION_MODEL_REALVISXL,
    GENERATION_PROFILE_FAST,
    GENERATION_PROFILE_FAST_HANDS,
    GENERATION_PROFILE_HD_HANDS,
    REVIEW_APPROVED,
    REVIEW_PENDING,
    REVIEW_REJECTED,
    BridgeTaskQueue,
    ReviewPending,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_review import (  # noqa: E402
    normalize_private_umo,
    parse_review_config,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_public import (  # noqa: E402
    PublicLinkSigner,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_security import (  # noqa: E402
    GENERATE_PARAM_HELP,
    parse_official_accounts,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"simulated-image-bytes"


def _real_png(width: int = 800, height: int = 400) -> bytes:
    """完成卡片测试用的真实 PNG；缩略图必须能解码。"""

    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "royalblue").save(
        buffer, format="PNG"
    )
    return buffer.getvalue()


class FakeRoute:
    def __init__(self, method: str, path: str, **params: str) -> None:
        self.method = method
        self.path = path
        self.params = dict(params)


class FakeQQHTTP:
    """模拟 botpy ``_http.request``：素材接口 + 被动 Markdown 直发。"""

    def __init__(self, api: "FakeQQAPI") -> None:
        self.api = api

    async def request(self, route: FakeRoute, json: dict | None = None) -> object:
        payload = dict(json or {})
        self.api.http_calls.append(
            {
                "method": route.method,
                "path": route.path,
                "params": dict(route.params),
                "json": payload,
            }
        )
        if route.path == media.PREPARE_PATH:
            return {
                "upload_id": "upload-main-test",
                "presigned_url": (
                    "https://bucket.cos.ap-guangzhou.myqcloud.com/upload/obj"
                    "?sign=main"
                ),
                "expires_in": 3600,
            }
        if route.path == media.COMPLETE_PATH:
            return {
                "image_id": "102083127_main_test",
                "url": "qqbot-media://image/v1/token_main_test",
                "ttl": 7776000,
            }
        if route.path == media.DELETE_PATH:
            return {}
        # 结果卡片直发；仍把 payload 记录到 calls，供旧断言统计。
        self.api.calls.append(payload)
        if self.api.fail_all is not None:
            raise self.api.fail_all
        if self.api.fail_rich is not None and payload.get("msg_type") == 2:
            raise self.api.fail_rich
        if (
            self.api.no_media_receipt
            and payload.get("msg_type") == 7
        ):
            return None
        return {"id": "fake-qq-sent"}


class FakeQQAPI:
    """记录 QQ 官方 botpy 发送 payload；可只让富消息失败。"""

    def __init__(
        self,
        *,
        fail_rich: BaseException | None = None,
        fail_all: BaseException | None = None,
        no_media_receipt: bool = False,
    ) -> None:
        self.calls: list[dict] = []
        self.http_calls: list[dict] = []
        self.fail_rich = fail_rich
        self.fail_all = fail_all
        self.no_media_receipt = no_media_receipt
        self._http = FakeQQHTTP(self)

    async def post_group_message(self, **kwargs) -> object:
        self.calls.append(dict(kwargs))
        if self.fail_all is not None:
            raise self.fail_all
        if self.fail_rich is not None and kwargs.get("msg_type") == 2:
            raise self.fail_rich
        return {"id": "fake-qq-sent"}

    async def post_c2c_message(self, **kwargs) -> object:
        return await self.post_group_message(**kwargs)


class FakeEvent:
    def __init__(
        self,
        platform: str,
        sender_id: str,
        message_str: str = "/生图 一只猫",
        *,
        fail_send: bool = False,
        sender_name: str = "测试用户",
        qq_api: FakeQQAPI | None = None,
        qq_message_id: str = "MSG-QQ-1",
        qq_group: bool = True,
        platform_id: str = "",
    ) -> None:
        self.platform = platform
        self.sender_id = sender_id
        self.message_str = message_str
        self.fail_send = fail_send
        self.sender_name = sender_name
        self.sent: list[FakeMessageChain] = []
        self.image_bytes: list[bytes] = []
        self.uploads: list[tuple[str, int, dict]] = []
        self.stopped = False
        self.qq_api = qq_api
        self.platform_id = platform_id
        self.extras: dict[str, object] = {}
        if qq_api is not None:
            # 让 comfy_bridge_menu._resolve_target 能取到群聊被动回复目标。
            self.bot = SimpleNamespace(api=qq_api)
            self.message_obj = SimpleNamespace(
                message_id=qq_message_id,
                raw_message=SimpleNamespace(
                    group_openid="GROUP-OPENID-1" if qq_group else "",
                    author=SimpleNamespace(user_openid="USER-OPENID-1"),
                    id=qq_message_id,
                ),
            )

    def get_platform_name(self) -> str:
        return self.platform

    def get_platform_id(self) -> str:
        return self.platform_id

    def get_extra(self, key: str | None = None, default=None):
        if key is None:
            return dict(self.extras)
        return self.extras.get(key, default)

    def set_extra(self, key: str, value) -> None:
        self.extras[key] = value

    def is_private_chat(self) -> bool:
        return True

    def get_sender_id(self) -> str:
        return self.sender_id

    def get_sender_name(self) -> str:
        return self.sender_name

    def get_message_str(self) -> str:
        return self.message_str

    @property
    def unified_msg_origin(self) -> str:
        return f"{self.platform}:FriendMessage:{self.sender_id}"

    def plain_result(self, text: str) -> FakeResult:
        return FakeResult(text)

    def stop_event(self) -> None:
        self.stopped = True

    async def send(self, chain: FakeMessageChain) -> None:
        if self.fail_send:
            raise RuntimeError("qq official passive reply failed")
        self.sent.append(chain)
        # 模拟 QQOfficialMessageEvent._parse_to_qqofficial：本地 file:// 图片
        # 会被解析为可读取的本地路径，再读成 bytes 上传。
        for component in chain.chain:
            if isinstance(component, FakeImage):
                self.image_bytes.append(Path(component.path).read_bytes())

    async def upload_group_and_c2c_image(
        self, image_base64: str, file_type: int, **kwargs
    ) -> object:
        self.uploads.append((image_base64, file_type, dict(kwargs)))
        return SimpleNamespace(file_info="FILE-INFO-TEST")


class FakeContext:
    def __init__(self) -> None:
        self.messages: list[tuple[str, FakeMessageChain]] = []
        self.image_bytes: list[bytes] = []

    async def send_message(self, umo: str, chain: FakeMessageChain) -> bool:
        self.messages.append((umo, chain))
        for component in chain.chain:
            if isinstance(component, FakeImage):
                self.image_bytes.append(Path(component.path).read_bytes())
        return True


class MainPluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        # 真实素材上传需要 botpy Route 和公网 PUT；这里只替换这两处，prepare/
        # complete/delete 与结果卡片直发仍走 FakeQQAPI._http。
        self._route_patch = mock.patch.object(
            media, "_route_factory", FakeRoute
        )
        self._route_patch.start()

        async def fake_put(url, data, content_type, **kwargs):
            return hashlib.md5(data).hexdigest()

        self._put_patch = mock.patch.object(
            media, "_put_bytes", side_effect=fake_put
        )
        self._put_patch.start()
        bridge_main.StarTools.data_dir = self.tmp.name
        self.context = FakeContext()
        self.plugin = bridge_main.ComfyBridgePlugin(self.context, config={})
        self.plugin._result_dir = self.tmp_path / "results"
        self.plugin._result_dir.mkdir(parents=True, exist_ok=True)
        self.plugin._queue = BridgeTaskQueue(
            max_queue_size=4,
            max_pending_per_user=2,
            max_prompt_chars=400,
            task_timeout_seconds=10.0,
            lease_seconds=5.0,
            result_ttl_seconds=3600.0,
        )
        self.plugin._started = True
        self.plugin._task_timeout = 10
        self.plugin._max_prompt_chars = 400
        self.plugin._whitelist = {"OPENID-10001", "10001"}

    async def asyncTearDown(self) -> None:
        self.plugin._closing = True
        for task in list(self.plugin._delivery_tasks):
            task.cancel()
        if self.plugin._delivery_tasks:
            await asyncio.gather(
                *self.plugin._delivery_tasks, return_exceptions=True
            )
        await self.plugin._queue.close()
        self._put_patch.stop()
        self._route_patch.stop()
        self.tmp.cleanup()

    async def _register_worker(self, worker_id: str = "worker-test") -> None:
        """用一次无任务心跳把测试工作器登记为在线。"""

        payload = await self.plugin._queue.heartbeat(worker_id)
        self.assertTrue(payload["ok"])

    async def _run_command_and_complete(
        self, event: FakeEvent, *, payload: bytes = PNG
    ) -> Path:
        await self._register_worker()
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("已受理", yielded[0].text)

        tasks = list(self.plugin._queue._tasks.values())
        self.assertEqual(len(tasks), 1)
        task_id = tasks[0].task_id
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        self.assertEqual(claim.task_id, task_id)

        result_path = self.tmp_path / "worker-result.png"
        result_path.write_bytes(payload)
        await self.plugin._queue.complete(
            task_id,
            claim.lease_id,
            "worker-test",
            result_path,
            len(payload),
            "image/png",
        )

        delivery = list(self.plugin._delivery_tasks)
        self.assertEqual(len(delivery), 1)
        await asyncio.gather(*delivery)
        return result_path

    async def test_qq_official_direct_ack_skips_wait_and_never_duplicates(
        self,
    ) -> None:
        await self._register_worker()
        event = FakeEvent("qq_official", "OPENID-10001")
        ack_calls: list[dict] = []

        async def fake_ack(current: FakeEvent, **kwargs) -> bool:
            self.assertIs(current, event)
            # 直发 ACK 时还没有任何结果图片被发送。
            self.assertEqual(event.sent, [])
            ack_calls.append(kwargs)
            return True

        wait = mock.AsyncMock()
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", fake_ack
        ), mock.patch.object(self.plugin, "_wait_initial_reply", wait):
            yielded = [item async for item in self.plugin.generate_image(event)]

            self.assertEqual(yielded, [])
            self.assertTrue(event.stopped)
            self.assertEqual(len(ack_calls), 1)
            self.assertEqual(len(self.plugin._delivery_tasks), 1)
            task = next(iter(self.plugin._queue._tasks.values()))
            self.assertEqual(ack_calls[0]["task_id"], task.task_id)
            self.assertEqual(ack_calls[0]["model_label"], "V4")
            self.assertEqual(ack_calls[0]["profile_label"], "快速+修手")
            self.assertTrue(ack_calls[0]["system_prompt"])
            self.assertFalse(ack_calls[0]["has_negative"])

            claim = await self.plugin._queue.claim("worker-test", 0)
            assert claim is not None
            result_path = self.tmp_path / "ack-result.png"
            result_path.write_bytes(PNG)
            await self.plugin._queue.complete(
                task.task_id,
                claim.lease_id,
                "worker-test",
                result_path,
                len(PNG),
                "image/png",
            )
            await asyncio.gather(*list(self.plugin._delivery_tasks))

        # 直发 ACK 不设置 _has_send_oper；必须显式跳过等待，不能空等 2 秒。
        wait.assert_not_awaited()
        self.assertEqual(len(event.sent), 1)
        self.assertEqual(event.image_bytes, [PNG])
        sent_text = [
            component.text
            for chain in event.sent
            for component in chain.chain
            if isinstance(component, FakePlain)
        ]
        self.assertFalse(any("已受理" in text for text in sent_text))
        self.assertTrue(any("生图完成" in text for text in sent_text))

    async def test_qq_official_ack_failure_yields_one_plain_ack(self) -> None:
        await self._register_worker()
        event = FakeEvent("qq_official", "OPENID-10001")
        ack_calls: list[dict] = []

        async def fake_ack(_current: FakeEvent, **kwargs) -> bool:
            ack_calls.append(kwargs)
            return False

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", fake_ack
        ):
            yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(len(yielded), 1)
        task_id = next(iter(self.plugin._queue._tasks.values())).task_id
        self.assertEqual(
            yielded[0].text,
            f"已受理任务 {task_id[:8]}，图片正在排队，"
            "可点击「任务列表」或「状态」按钮查看生成情况。",
        )
        self.assertNotIn("V4 / 快速+修手", yielded[0].text)
        self.assertNotIn("**", yielded[0].text)
        self.assertFalse(event.stopped)
        self.assertEqual(len(ack_calls), 1)
        # 富消息失败时只走这一条纯文本，没有再发第二条受理。
        self.assertEqual(event.sent, [])

    async def test_qq_official_ack_exception_falls_back_without_leak(self) -> None:
        await self._register_worker()
        event = FakeEvent("qq_official", "OPENID-10001")

        async def fake_ack(_current: FakeEvent, **_kwargs) -> bool:
            raise RuntimeError("SECRET-TOKEN-abc123")

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", fake_ack
        ):
            yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(len(yielded), 1)
        self.assertIn("图片正在排队", yielded[0].text)
        self.assertNotIn("SECRET-TOKEN-abc123", yielded[0].text)
        self.assertFalse(event.stopped)

    async def test_qq_official_uses_event_send_for_associated_image_reply(self) -> None:
        event = FakeEvent("qq_official", "OPENID-10001")
        result_path = await self._run_command_and_complete(event)

        self.assertEqual(len(event.sent), 1)
        self.assertEqual(event.image_bytes, [PNG])
        image = next(
            component
            for component in event.sent[0].chain
            if isinstance(component, FakeImage)
        )
        self.assertTrue(image.file.startswith("file://"))
        # 投递完成后结果文件应已释放。
        self.assertFalse(result_path.exists())
        self.assertEqual(self.context.messages, [])

    async def test_aiocqhttp_keeps_context_send_path(self) -> None:
        event = FakeEvent("aiocqhttp", "10001")
        result_path = await self._run_command_and_complete(event)

        self.assertEqual(event.sent, [])
        self.assertEqual(len(self.context.messages), 1)
        umo, chain = self.context.messages[0]
        self.assertEqual(umo, "aiocqhttp:FriendMessage:10001")
        self.assertEqual(self.context.image_bytes, [PNG])
        self.assertTrue(any(isinstance(c, FakeImage) for c in chain.chain))
        self.assertFalse(result_path.exists())

    async def test_qq_official_openid_is_matched_exactly(self) -> None:
        self.plugin._whitelist = {"OPENID-10001"}
        allowed = FakeEvent("qq_official", "OPENID-10001")
        self.assertIsNone(self.plugin._access_denied(allowed))

        # 白名单里的 QQ 号不能匹配 QQ 官方 OpenID。
        qq_number = FakeEvent("qq_official", "10001")
        self.assertIsNotNone(self.plugin._access_denied(qq_number))

        unknown = FakeEvent("qq_official", "OPENID-OTHER")
        self.assertIsNotNone(self.plugin._access_denied(unknown))

    async def test_supported_platforms_and_empty_whitelist(self) -> None:
        self.assertIsNone(self.plugin._access_denied(FakeEvent("aiocqhttp", "10001")))
        self.assertIsNone(
            self.plugin._access_denied(FakeEvent("qq_official", "OPENID-10001"))
        )

        telegram = FakeEvent("telegram", "10001")
        self.assertIn("aiocqhttp 或 qq_official", self.plugin._access_denied(telegram))

        self.plugin._whitelist = set()
        self.assertIn(
            "白名单为空",
            self.plugin._access_denied(FakeEvent("aiocqhttp", "10001")),
        )

    async def test_denied_command_does_not_enqueue(self) -> None:
        event = FakeEvent("qq_official", "OPENID-DENIED")
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("没有使用生图功能的权限", yielded[0].text)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_status_command_works_for_qq_official(self) -> None:
        event = FakeEvent("qq_official", "OPENID-10001", "/生图状态")
        yielded = [item async for item in self.plugin.image_status(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("生图服务：运行中", yielded[0].text)

    async def test_qq_official_send_failure_falls_back_to_context(self) -> None:
        event = FakeEvent("qq_official", "OPENID-10001", fail_send=True)
        result_path = await self._run_command_and_complete(event)

        self.assertEqual(event.sent, [])
        self.assertEqual(len(self.context.messages), 1)
        self.assertEqual(self.context.image_bytes, [PNG])
        self.assertFalse(result_path.exists())

    async def test_public_result_base_url_config_is_https_only(self) -> None:
        enabled = bridge_main.ComfyBridgePlugin(
            self.context,
            config={
                "public_result_base_url": (
                    "https://bot.example.com/comfy-bridge/"
                )
            },
        )
        self.assertTrue(enabled._public_links.enabled)
        self.assertEqual(
            enabled._public_result_base_url,
            "https://bot.example.com/comfy-bridge",
        )

        for bad in (
            "http://bot.example.com/comfy-bridge",
            "https://user:pass@bot.example.com/comfy-bridge",
            "https://bot.example.com/comfy-bridge?x=1",
        ):
            with self.subTest(value=bad):
                plugin = bridge_main.ComfyBridgePlugin(
                    self.context,
                    config={"public_result_base_url": bad},
                )
                self.assertFalse(plugin._public_links.enabled)
                self.assertEqual(plugin._public_result_base_url, "")

    def _enable_public_links(self) -> None:
        self.plugin._public_links = PublicLinkSigner(
            "https://bot.example.com/comfy-bridge",
            secret=b"p" * 32,
        )

    def _enable_ui_links(self) -> None:
        self.plugin._public_result_base_url = (
            "https://bot.example.com/comfy-bridge"
        )
        self.plugin._public_links = PublicLinkSigner(
            self.plugin._public_result_base_url,
            secret=b"p" * 32,
        )
        self.plugin._ui_links.set_base_url(
            self.plugin._public_result_base_url
        )

    async def test_ui_ack_links_private_and_group_issue_one_scoped_token(
        self,
    ) -> None:
        self._enable_ui_links()
        private_event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=FakeQQAPI(),
            qq_group=False,
            platform_id="QQBot",
        )
        private_links = self.plugin._ui_ack_links(
            private_event, "a" * 32
        )
        assert private_links is not None
        private_token = private_links.list_url.split("#t=", 1)[1]
        self.assertIn(f"#t={private_token}", private_links.status_url)
        self.assertIn("&v=status", private_links.status_url)
        self.assertNotIn("?t=", private_links.list_url)
        grant = self.plugin._ui_links.authenticate(
            f"Bearer {private_token}"
        )
        assert grant is not None
        self.assertEqual(grant.kind, "private")
        self.assertEqual(grant.sender_id, "OPENID-10001")
        self.assertEqual(grant.owner_scope, "qq_official:QQBot")
        self.assertEqual(grant.task_id, "")

        group_event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=FakeQQAPI(),
            qq_group=True,
            platform_id="QQBot",
        )
        group_links = self.plugin._ui_ack_links(group_event, "b" * 32)
        assert group_links is not None
        group_token = group_links.list_url.split("#t=", 1)[1]
        group_grant = self.plugin._ui_links.authenticate(
            f"Bearer {group_token}"
        )
        assert group_grant is not None
        self.assertEqual(group_grant.kind, "group")
        self.assertEqual(group_grant.task_id, "b" * 32)
        self.assertEqual(group_grant.sender_id, "OPENID-10001")

        # 未配置公网前缀：不签发任何网页授权，保持旧按钮/纯文本回退。
        self.plugin._ui_links.set_base_url("")
        self.assertIsNone(self.plugin._ui_ack_links(private_event, "c" * 32))
        self.assertIsNone(
            self.plugin._ui_links.issue_private(
                "qq_official:QQBot", "OPENID-10001"
            )
        )

        # 非 QQ 官方适配器即使误配前缀也不签发网页授权。
        self.plugin._ui_links.set_base_url(
            "https://bot.example.com/comfy-bridge"
        )
        aiocqhttp_event = FakeEvent("aiocqhttp", "10001")
        self.assertIsNone(
            self.plugin._ui_ack_links(aiocqhttp_event, "d" * 32)
        )

    async def test_list_and_status_commands_keep_original_text_with_ui(self) -> None:
        self._enable_ui_links()
        await self.plugin._queue.enqueue(
            "OPENID-10001", "一只猫", owner_scope=""
        )
        listed = [
            item
            async for item in self.plugin.image_list(
                FakeEvent(
                    "qq_official", "OPENID-10001", "/生图列表"
                )
            )
        ]
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].text.startswith("生图任务"))
        self.assertIn("排队中（全局第 1 位）", listed[0].text)
        self.assertNotIn("https://", listed[0].text)
        self.assertNotIn("Authorization", listed[0].text)

        status = [
            item
            async for item in self.plugin.image_status(
                FakeEvent(
                    "qq_official", "OPENID-10001", "/生图状态"
                )
            )
        ]
        self.assertEqual(len(status), 1)
        self.assertTrue(status[0].text.startswith("生图服务：运行中"))
        self.assertIn("我的任务：", status[0].text)
        self.assertNotIn("https://", status[0].text)
        self.assertNotIn("OPENID-10001", status[0].text)

    async def test_only_manual_commands_send_ui_ack(
        self,
    ) -> None:
        self._enable_ui_links()
        await self._register_worker()
        calls: list[dict] = []

        async def fake_ack(_event: FakeEvent, **kwargs) -> bool:
            calls.append(kwargs)
            return True

        manual = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=FakeQQAPI(),
            qq_group=False,
            platform_id="QQBot",
        )
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", fake_ack
        ):
            yielded = [
                item async for item in self.plugin.generate_image(manual)
            ]
        self.assertEqual(yielded, [])
        self.assertEqual(len(calls), 1)
        manual_links = calls[0]["ack_links"]
        self.assertIsNotNone(manual_links)
        self.assertIn("/v1/ui/#t=", manual_links.list_url)

        ai = FakeEvent(
            "qq_official",
            "OPENID-10001",
            "帮我画一只猫",
            qq_api=FakeQQAPI(),
            qq_group=False,
            platform_id="QQBot",
        )
        self.plugin._ai_image_enabled = True
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", fake_ack
        ):
            result = await self.plugin.comfy_bridge_generate_image(
                ai, prompt="a cat"
            )
        self.assertIn("已排队", result)
        self.assertEqual(len(calls), 1)
        self.assertFalse(ai.stopped)

    async def test_qq_official_success_prefers_one_rich_card_and_keeps_original(
        self,
    ) -> None:
        self._enable_public_links()
        payload = _real_png()
        qq_api = FakeQQAPI()
        event = FakeEvent("qq_official", "OPENID-10001", qq_api=qq_api)
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            result_path = await self._run_command_and_complete(
                event, payload=payload
            )

        task = next(iter(self.plugin._queue._tasks.values()))
        # 只发一条结果富消息；不再额外发文字或图片。
        self.assertEqual(len(qq_api.calls), 1)
        self.assertEqual(event.sent, [])
        self.assertEqual(event.image_bytes, [])
        call = qq_api.calls[0]
        self.assertEqual(call["msg_type"], 2)
        message_calls = [
            item
            for item in qq_api.http_calls
            if item["path"] == media.GROUP_MESSAGE_PATH
        ]
        self.assertEqual(len(message_calls), 1)
        self.assertEqual(
            message_calls[0]["params"],
            {"group_openid": "GROUP-OPENID-1"},
        )
        self.assertEqual(call["msg_id"], "MSG-QQ-1")
        self.assertIs(call["force_verify_image_resource"], True)

        content = call["markdown"]["content"]
        self.assertEqual(
            content.splitlines()[0], f"生图完成（任务 {task.task_id[:8]}）"
        )
        # 真实卡片改用 QQ 原生素材引用，不再依赖公网预览 URL。
        self.assertIn(
            "![预览 #512px #256px]"
            "(qqbot-media://image/v1/token_main_test)",
            content,
        )
        self.assertNotIn("https://", content)
        self.assertEqual(len(content.splitlines()), 2)
        self.assertNotIn("/生图下载", content)

        # 群聊卡片同样直接下载；发送完成后只清理本次素材。
        delete_calls = [
            item
            for item in qq_api.http_calls
            if item["path"] == media.DELETE_PATH
        ]
        self.assertEqual(len(delete_calls), 1)
        self.assertEqual(
            delete_calls[0]["params"],
            {"image_id": "102083127_main_test"},
        )

        buttons = [
            button
            for row in call["keyboard"]["content"]["rows"]
            for button in row["buttons"]
        ]
        self.assertEqual(len(call["keyboard"]["content"]["rows"]), 1)
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["菜单", "原图下载"],
        )
        self.assertEqual(buttons[0]["action"]["data"], "/生图菜单")
        # 群聊完成卡片不再发送 /生图下载 指令，而是 5 分钟 HTTPS 直链。
        self.assertEqual(buttons[1]["action"]["type"], 0)
        self.assertNotIn("enter", buttons[1]["action"])
        group_download_url = buttons[1]["action"]["data"]
        self.assertTrue(
            group_download_url.startswith(
                "https://bot.example.com/comfy-bridge/v1/public/download/"
                f"{task.task_id}?exp="
            )
        )
        self.assertIn("sig=", group_download_url)
        self.assertIs(buttons[0]["action"]["enter"], True)

        # 启用公开链接时原图保留，供预览/下载与 TTL 回收使用。
        self.assertTrue(result_path.exists())
        self.assertEqual(await self.plugin._queue.task_status(task.task_id), "done")

    async def test_qq_official_private_card_uses_direct_download_url(
        self,
    ) -> None:
        self._enable_public_links()
        payload = _real_png()
        qq_api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=qq_api,
            qq_group=False,
        )
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            await self._run_command_and_complete(event, payload=payload)

        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(len(qq_api.calls), 1)
        call = qq_api.calls[0]
        message_calls = [
            item
            for item in qq_api.http_calls
            if item["path"] == media.C2C_MESSAGE_PATH
        ]
        self.assertEqual(len(message_calls), 1)
        self.assertEqual(message_calls[0]["params"], {"openid": "USER-OPENID-1"})
        buttons = [
            button
            for row in call["keyboard"]["content"]["rows"]
            for button in row["buttons"]
        ]
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["菜单", "原图下载"],
        )
        self.assertEqual(buttons[1]["action"]["type"], 0)
        self.assertNotIn("enter", buttons[1]["action"])
        self.assertTrue(
            buttons[1]["action"]["data"].startswith(
                "https://bot.example.com/comfy-bridge/v1/public/download/"
                f"{task.task_id}?exp="
            )
        )
        # 私聊和群聊都直接下载；菜单按钮仍是点击发送指令。
        self.assertEqual(buttons[0]["action"]["data"], "/生图菜单")
        self.assertIn("sig=", buttons[1]["action"]["data"])

    async def test_qq_official_completion_card_failure_sends_original_image(
        self,
    ) -> None:
        self._enable_public_links()
        payload = _real_png()
        qq_api = FakeQQAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = FakeEvent("qq_official", "OPENID-10001", qq_api=qq_api)
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            result_path = await self._run_command_and_complete(
                event, payload=payload
            )

        task = next(iter(self.plugin._queue._tasks.values()))
        # 富消息失败后只发原有的“文字 + 原图”，并给手动下载命令。
        self.assertEqual(len(qq_api.calls), 1)
        self.assertEqual(len(event.sent), 1)
        chain = event.sent[0].chain
        texts = [
            component.text
            for component in chain
            if isinstance(component, FakePlain)
        ]
        images = [
            component for component in chain if isinstance(component, FakeImage)
        ]
        self.assertEqual(len(images), 1)
        self.assertEqual(event.image_bytes, [payload])
        joined = "\n".join(texts)
        self.assertIn("生图完成", joined)
        self.assertIn(f"/生图下载 {task.task_id}", joined)
        self.assertNotIn("https://", joined)
        # 卡片发送失败也清理本次素材，避免占满机器人 100 张配额。
        delete_calls = [
            item
            for item in qq_api.http_calls
            if item["path"] == media.DELETE_PATH
        ]
        self.assertEqual(len(delete_calls), 1)
        self.assertEqual(
            delete_calls[0]["params"],
            {"image_id": "102083127_main_test"},
        )
        # 公开链接开启时仍保留原图，下载命令仍可用。
        self.assertTrue(result_path.exists())

    async def test_public_link_retention_is_cleaned_on_queue_close(self) -> None:
        self._enable_public_links()
        payload = _real_png()
        qq_api = FakeQQAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = FakeEvent("qq_official", "OPENID-10001", qq_api=qq_api)
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            result_path = await self._run_command_and_complete(
                event, payload=payload
            )

        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(await self.plugin._queue.task_status(task.task_id), "done")
        self.assertTrue(result_path.exists())

        await self.plugin._queue.close()
        self.assertFalse(result_path.exists())

    async def test_download_command_short_id_and_access_control(self) -> None:
        self._enable_public_links()
        task = await self._complete_task("10001", "私密提示词")

        mine = FakeEvent(
            "aiocqhttp", "10001", f"/生图下载 {task.task_id[:8]}"
        )
        yielded = [item async for item in self.plugin.image_download(mine)]
        self.assertEqual(len(yielded), 1)
        text = yielded[0].text
        self.assertIn(f"原图下载（任务 {task.task_id[:8]}，5 分钟内有效）", text)
        self.assertIn(
            f"https://bot.example.com/comfy-bridge/v1/public/download/"
            f"{task.task_id}?exp=",
            text,
        )
        self.assertNotIn("私密提示词", text)
        link = text.splitlines()[-1]
        self.assertIn("sig=", link)

        self.plugin._whitelist.add("10002")
        other = FakeEvent(
            "aiocqhttp", "10002", f"/生图下载 {task.task_id[:8]}"
        )
        denied = [item async for item in self.plugin.image_download(other)]
        self.assertEqual(len(denied), 1)
        self.assertIn("任务不存在、已过期或无权访问", denied[0].text)
        self.assertNotIn("https://", denied[0].text)
        self.assertNotIn("私密提示词", denied[0].text)

        # 配置关闭时给出明确提示，且不查任务/不生成链接。
        self.plugin._public_links = PublicLinkSigner(secret=b"p" * 32)
        disabled = [
            item
            async for item in self.plugin.image_download(
                FakeEvent("aiocqhttp", "10001", f"/生图下载 {task.task_id}")
            )
        ]
        self.assertIn("原图下载未启用", disabled[0].text)

    async def test_qq_download_reply_has_real_url_jump_button(self) -> None:
        self._enable_public_links()
        task = await self._complete_task("OPENID-10001", "私密提示词")
        qq_api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            f"/生图下载 {task.task_id[:8]}",
            qq_api=qq_api,
        )

        yielded = [item async for item in self.plugin.image_download(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual(len(qq_api.calls), 1)
        call = qq_api.calls[0]
        self.assertEqual(call["msg_type"], 2)
        buttons = [
            button
            for row in call["keyboard"]["content"]["rows"]
            for button in row["buttons"]
        ]
        self.assertEqual(len(buttons), 1)
        self.assertEqual(buttons[0]["action"]["type"], 0)
        url = buttons[0]["action"]["data"]
        self.assertTrue(
            url.startswith(
                "https://bot.example.com/comfy-bridge/v1/public/download/"
                f"{task.task_id}?exp="
            )
        )
        self.assertIn("sig=", url)
        self.assertNotIn("私密提示词", repr(call))

    async def test_download_command_missing_or_bad_id_uses_usage_hint(self) -> None:
        self._enable_public_links()
        event = FakeEvent("aiocqhttp", "10001", "/生图下载")
        yielded = [item async for item in self.plugin.image_download(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("缺少任务 ID", yielded[0].text)
        self.assertIn("/生图用法 ? 生图下载", yielded[0].text)

        bad = FakeEvent("aiocqhttp", "10001", "/生图下载 xyz")
        yielded = [item async for item in self.plugin.image_download(bad)]
        self.assertIn("任务 ID 不合法", yielded[0].text)
        self.assertIn("/生图用法 ? 生图下载", yielded[0].text)

    async def test_usage_index_and_detail_include_download(self) -> None:
        event = FakeEvent("aiocqhttp", "10001", "/生图用法")
        yielded = [item async for item in self.plugin.image_usage(event)]
        self.assertIn("/生图下载 <任务ID>", yielded[0].text)

        detail = FakeEvent(
            "aiocqhttp", "10001", "/生图用法 ? 生图下载"
        )
        yielded = [item async for item in self.plugin.image_usage(detail)]
        self.assertIn("生图下载：/生图下载 <任务ID>", yielded[0].text)
        self.assertIn("5 分钟内有效", yielded[0].text)

    def _configure_official_accounts(self, accounts: list[dict]) -> None:
        self.plugin._official_account_config = parse_official_accounts(accounts)

    def _two_official_accounts(self) -> None:
        self._configure_official_accounts(
            [
                {
                    "platform_id": "QQBot",
                    "enable": True,
                    "user_openids": "OPENID-SAME",
                },
                {
                    "platform_id": "DeepSeek",
                    "enable": True,
                    "user_openids": "OPENID-SAME",
                },
            ]
        )

    async def _complete_current_task(
        self, *, payload: bytes = PNG
    ) -> tuple[object, Path]:
        task = next(iter(self.plugin._queue._tasks.values()))
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        path = self.tmp_path / f"tool-{task.task_id}.png"
        path.write_bytes(payload)
        await self.plugin._queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-test",
            path,
            len(payload),
            "image/png",
        )
        await asyncio.gather(*list(self.plugin._delivery_tasks))
        return task, path

    async def test_official_account_config_isolates_platform_id_and_sender(
        self,
    ) -> None:
        self._two_official_accounts()
        allowed_a = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "/生图 A",
            platform_id="QQBot",
        )
        allowed_b = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "/生图 B",
            platform_id="DeepSeek",
        )
        wrong_sender = FakeEvent(
            "qq_official",
            "OPENID-OTHER",
            "/生图 C",
            platform_id="QQBot",
        )
        missing_id = FakeEvent(
            "qq_official", "OPENID-SAME", "/生图 D"
        )
        self.assertIsNone(self.plugin._access_denied(allowed_a))
        self.assertIsNone(self.plugin._access_denied(allowed_b))
        self.assertIn(
            "没有使用生图功能的权限",
            self.plugin._access_denied(wrong_sender),
        )
        self.assertIn(
            "无法识别当前 QQ 官方账号",
            self.plugin._access_denied(missing_id),
        )

        # 重复 platform_id 整体安全拒绝，诊断不出现 OpenID。
        self._configure_official_accounts(
            [
                {
                    "platform_id": "QQBot",
                    "user_openids": "SECRET-OPENID-X",
                },
                {
                    "platform_id": "QQBot",
                    "user_openids": "SECRET-OPENID-Y",
                },
            ]
        )
        self.assertIn(
            "未启用生图功能",
            self.plugin._access_denied(
                FakeEvent(
                    "qq_official",
                    "SECRET-OPENID-X",
                    "/生图 E",
                    platform_id="QQBot",
                )
            ),
        )

        # aiocqhttp 仍走旧 qq_whitelist。
        self.plugin._whitelist = {"10001"}
        self.assertIsNone(
            self.plugin._access_denied(FakeEvent("aiocqhttp", "10001", "/生图"))
        )

    async def test_generate_list_and_status_are_scoped_to_adapter_account(
        self,
    ) -> None:
        self._two_official_accounts()
        await self._register_worker()
        event_a = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "/生图 account-a",
            platform_id="QQBot",
        )
        event_b = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "/生图 account-b",
            platform_id="DeepSeek",
        )
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            yielded_a = [
                item async for item in self.plugin.generate_image(event_a)
            ]
            yielded_b = [
                item async for item in self.plugin.generate_image(event_b)
            ]
        self.assertIn("已受理", yielded_a[0].text)
        self.assertIn("已受理", yielded_b[0].text)

        tasks = {
            task.prompt: task for task in self.plugin._queue._tasks.values()
        }
        self.assertEqual(
            tasks["account-a"].owner_scope, "qq_official:QQBot"
        )
        self.assertEqual(
            tasks["account-b"].owner_scope, "qq_official:DeepSeek"
        )

        list_a = [
            item async for item in self.plugin.image_list(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    "/生图列表",
                    platform_id="QQBot",
                )
            )
        ][0].text
        list_b = [
            item async for item in self.plugin.image_list(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    "/生图列表",
                    platform_id="DeepSeek",
                )
            )
        ][0].text
        self.assertIn(tasks["account-a"].task_id[:8], list_a)
        self.assertNotIn(tasks["account-b"].task_id[:8], list_a)
        self.assertIn(tasks["account-b"].task_id[:8], list_b)
        self.assertNotIn(tasks["account-a"].task_id[:8], list_b)

        status_a = [
            item async for item in self.plugin.image_status(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    "/生图状态",
                    platform_id="QQBot",
                )
            )
        ][0].text
        status_b = [
            item async for item in self.plugin.image_status(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    "/生图状态",
                    platform_id="DeepSeek",
                )
            )
        ][0].text
        self.assertIn("等待 1", status_a)
        self.assertIn("等待 1", status_b)

    async def test_ai_tool_rejects_chinese_prompt_without_translator(self) -> None:
        """没有可用翻译模型时，中文提示词必须被拒绝，不能塞给只认英文的底模。"""

        self._configure_official_accounts(
            [{"platform_id": "QQBot", "user_openids": "OPENID-SAME"}]
        )
        self.plugin._ai_image_enabled = True
        await self._register_worker()
        event = FakeEvent(
            "qq_official", "OPENID-SAME", "帮我画一只猫", platform_id="QQBot"
        )
        self.context.get_current_chat_provider_id = mock.AsyncMock(
            side_effect=RuntimeError("no provider")
        )

        rejected = await self.plugin.comfy_bridge_generate_image(
            event, prompt="一位白色长发的少女坐在床边"
        )
        self.assertIn("必须是英文标签", rejected)
        self.assertEqual(len(self.plugin._queue._tasks), 0)
        # 这次没有入队，所以允许用英文重试；重试成功后才锁定去重。
        self.assertFalse(
            self.plugin._get_event_extra(event, bridge_main.AI_QUEUED_EXTRA_KEY, False)
        )
        self.assertFalse(
            self.plugin._get_event_extra(event, bridge_main.AI_INFLIGHT_EXTRA_KEY, False)
        )
        retried = await self.plugin.comfy_bridge_generate_image(
            event, prompt="1girl, long white hair, sitting on a bed"
        )
        self.assertIn("已排队", retried)
        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(task.prompt, "1girl, long white hair, sitting on a bed")
        self.assertEqual(task.prompt_source, "原文")

    async def test_ai_tool_translates_chinese_prompt_before_enqueue(self) -> None:
        """能翻译时把中文整理成英文标签再入队，并把来源标记为「已整理」。"""

        self._configure_official_accounts(
            [{"platform_id": "QQBot", "user_openids": "OPENID-SAME"}]
        )
        self.plugin._ai_image_enabled = True
        await self._register_worker()
        self.context.get_current_chat_provider_id = mock.AsyncMock(return_value="chat")
        self.context.llm_generate = mock.AsyncMock(
            return_value=SimpleNamespace(
                completion_text=(
                    '{"prompt": "1girl, long white hair, sitting by a bed, '
                    'warm sunlight, cozy room", "negative": "blurry, low quality"}'
                )
            )
        )
        event = FakeEvent(
            "qq_official", "OPENID-SAME", "帮我画一只猫", platform_id="QQBot"
        )

        result = await self.plugin.comfy_bridge_generate_image(
            event,
            prompt="白色长发的少女坐在床边，室内阳光温暖",
            negative="模糊，低质量",
        )
        self.assertIn("已排队", result)
        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertTrue(task.prompt.startswith("1girl, long white hair"))
        assert task.generation is not None
        self.assertEqual(task.generation.negative, "blurry, low quality")
        self.assertEqual(task.prompt_source, "已整理")
        self.context.llm_generate.assert_awaited_once()

    async def test_ai_tool_success_defaults_dedupes_and_returns_ack_once(
        self,
    ) -> None:
        self._configure_official_accounts(
            [
                {
                    "platform_id": "QQBot",
                    "user_openids": "OPENID-SAME",
                }
            ]
        )
        self.plugin._ai_image_enabled = True
        await self._register_worker()
        event = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "帮我画一只猫",
            platform_id="QQBot",
        )
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            result = await self.plugin.comfy_bridge_generate_image(
                event, prompt="a cat"
            )

        self.assertIn("已排队", result)
        self.assertFalse(event.stopped)
        self.assertEqual(len(self.plugin._queue._tasks), 1)
        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(task.prompt, "a cat")
        self.assertEqual(task.owner_scope, "qq_official:QQBot")
        assert task.generation is not None
        self.assertEqual(task.generation.model, GENERATION_MODEL_ANIMAGINE_V4)
        self.assertEqual(
            task.generation.profile, GENERATION_PROFILE_FAST_HANDS
        )
        self.assertEqual(task.generation.negative, "")
        self.assertTrue(task.generation.system_prompt)

        ack.assert_not_awaited()
        self.assertEqual(event.sent, [])

        # 同一原消息第二次调用不再排队。
        duplicate = await self.plugin.comfy_bridge_generate_image(
            event, prompt="a cat"
        )
        self.assertIn("未重复排队", duplicate)
        self.assertEqual(len(self.plugin._queue._tasks), 1)

        await self._complete_current_task()
        texts = [
            component.text
            for chain in event.sent
            for component in chain.chain
            if isinstance(component, FakePlain)
        ]
        self.assertEqual(sum("已受理" in text for text in texts), 0)
        self.assertTrue(any("生图完成" in text for text in texts))
        self.assertEqual(event.image_bytes, [PNG])

    async def test_agent_contextual_requests_deduplicate_during_enqueue(self):
        self.plugin._ai_image_enabled = True
        await self._register_worker()
        event = FakeEvent("qq_official", "OPENID-10001", "给刚才的故事配张图")
        started = asyncio.Event()
        release = asyncio.Event()
        enqueue = self.plugin._enqueue_generation

        async def delayed(*args, **kwargs):
            started.set()
            await release.wait()
            return await enqueue(*args, **kwargs)

        with mock.patch.object(self.plugin, "_enqueue_generation", delayed):
            first = asyncio.create_task(self.plugin.comfy_bridge_generate_image(event, "two cats"))
            await asyncio.wait_for(started.wait(), 1)
            duplicate = await self.plugin.comfy_bridge_generate_image(event, "two cats")
            self.assertIn("正在提交", duplicate)
            release.set()
            self.assertIn("已排队", await first)
        self.assertEqual(len(self.plugin._delivery_tasks), 1)

    async def test_private_prompt_details_and_seeded_revision(self):
        await self._register_worker()
        self.plugin._ai_image_enabled = True
        event = FakeEvent("qq_official", "OPENID-10001", "/生图 --visible-text 写着 MOON 的蓝伞 -watermark")
        _ = [r async for r in self.plugin.generate_image(event)]
        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertTrue(task.generation.visible_text)
        self.assertIn("整理失败", task.prompt_source)
        self.assertIsNone(await self.plugin._queue.claim("old", 0, ["anime_presets_v1"]))
        claim = await self.plugin._queue.claim("worker-test", 0, ["anime_presets_v1", "prompt_options_v1"])
        path = self.tmp_path / "base.png"
        path.write_bytes(PNG)
        await self.plugin._queue.complete(task.task_id, claim.lease_id, "worker-test", path,
                                          len(PNG), "image/png", rendered_seed=0,
                                          preset_tags=("quality", "blurry"))
        await asyncio.gather(*self.plugin._delivery_tasks)
        event.message_str = "/生图状态 详情"
        detail = [r.text async for r in self.plugin.image_status(event)][0]
        self.assertIn("实际正面词：quality, 写着 MOON 的蓝伞", detail)
        self.assertIn("实际种子：0", detail)
        with mock.patch.object(event, "is_private_chat", return_value=False):
            message = [r.text async for r in self.plugin.image_status(event)][0]
            self.assertNotIn("MOON", message)
        self.assertIn(task.task_id, await self.plugin.comfy_bridge_get_edit_source(event))
        other = FakeEvent("qq_official", "OPENID-10001", "把蓝色改为红色")
        with mock.patch.object(FakeEvent, "unified_msg_origin", "other-group"):
            self.assertNotIn(task.task_id, await self.plugin.comfy_bridge_get_edit_source(other))
            self.assertIn("未受理", await self.plugin.comfy_bridge_generate_image(
                other, "red umbrella", base_task=task.task_id))
        reply = await self.plugin.comfy_bridge_generate_image(
            other, "red umbrella reading MOON", base_task=task.task_id)
        self.assertIn("已排队", reply)
        revised = list(self.plugin._queue._tasks.values())[-1]
        self.assertEqual(revised.generation.negative, "watermark")
        self.assertTrue(revised.generation.visible_text)
        self.assertEqual(revised.generation.seed, 0)
        self.assertEqual(revised.generation.model, task.generation.model)
        self.assertEqual(revised.generation.profile, task.generation.profile)
        self.assertEqual(task.prompt, "写着 MOON 的蓝伞")

    async def test_command_translates_only_sentence_fields_before_enqueue(self):
        self.context.get_current_chat_provider_id = mock.AsyncMock(return_value="chat")
        response = SimpleNamespace(completion_text='{"prompt":"two cats under a blue umbrella"}')
        self.context.llm_generate = mock.AsyncMock(return_value=response)
        await self._register_worker()
        event = FakeEvent("qq_official", "OPENID-10001", "/生图 两只猫躲在蓝伞下 -watermark")
        replies = [reply async for reply in self.plugin.generate_image(event)]
        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(task.prompt, "two cats under a blue umbrella")
        self.assertEqual(task.generation.negative, "watermark")
        self.context.get_current_chat_provider_id.assert_awaited_once_with(event.unified_msg_origin)
        self.assertTrue(replies)

    async def test_ai_tool_enqueue_failure_releases_inflight_for_retry(
        self,
    ) -> None:
        self._configure_official_accounts(
            [{"platform_id": "QQBot", "user_openids": "OPENID-SAME"}]
        )
        self.plugin._ai_image_enabled = True
        event = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "帮我画一只猫",
            platform_id="QQBot",
        )
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            offline = await self.plugin.comfy_bridge_generate_image(
                event, prompt="a cat"
            )
            self.assertIn("桌面工作器离线", offline)
            self.assertEqual(len(self.plugin._queue._tasks), 0)
            self.assertFalse(
                self.plugin._get_event_extra(
                    event, bridge_main.AI_QUEUED_EXTRA_KEY, False
                )
            )
            self.assertFalse(
                self.plugin._get_event_extra(
                    event, bridge_main.AI_INFLIGHT_EXTRA_KEY, False
                )
            )

            await self._register_worker()
            retried = await self.plugin.comfy_bridge_generate_image(
                event, prompt="a cat"
            )
        self.assertIn("已排队", retried)
        self.assertEqual(len(self.plugin._queue._tasks), 1)
        self.assertTrue(
            self.plugin._get_event_extra(
                event, bridge_main.AI_QUEUED_EXTRA_KEY, False
            )
        )
        self.assertFalse(
            self.plugin._get_event_extra(
                event, bridge_main.AI_INFLIGHT_EXTRA_KEY, True
            )
        )

    async def test_ai_tool_structured_args_and_realvisxl_default(self) -> None:
        self._configure_official_accounts(
            [
                {
                    "platform_id": "QQBot",
                    "user_openids": "OPENID-SAME",
                }
            ]
        )
        self.plugin._ai_image_enabled = True
        await self._register_worker()
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            structured = await self.plugin.comfy_bridge_generate_image(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    "帮我画一只蓝色头发的少女",
                    platform_id="QQBot",
                ),
                prompt="blue-haired girl",
                negative="blurry, low quality",
                model="v3.1",
                profile="hd-hands",
            )
            realvis = await self.plugin.comfy_bridge_generate_image(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    "生成一张写实少女",
                    platform_id="QQBot",
                ),
                prompt="realistic young woman",
                model="realvisxl",
            )
        self.assertIn("已排队", structured)
        self.assertIn("已排队", realvis)

        tasks = {
            task.prompt: task for task in self.plugin._queue._tasks.values()
        }
        generation = tasks["blue-haired girl"].generation
        assert generation is not None
        self.assertEqual(
            generation.model, GENERATION_MODEL_ANIMAGINE_V31
        )
        self.assertEqual(generation.profile, GENERATION_PROFILE_HD_HANDS)
        self.assertEqual(generation.negative, "blurry, low quality")
        self.assertTrue(generation.system_prompt)

        real_generation = tasks["realistic young woman"].generation
        assert real_generation is not None
        self.assertEqual(real_generation.model, GENERATION_MODEL_REALVISXL)
        self.assertEqual(real_generation.profile, GENERATION_PROFILE_FAST)

        invalid = await self.plugin.comfy_bridge_generate_image(
            FakeEvent(
                "qq_official",
                "OPENID-SAME",
                "帮我画一只猫",
                platform_id="QQBot",
            ),
            prompt="a cat",
            model="realvisxl",
            profile="hd-hands",
        )
        self.assertIn("realvisxl 只支持 fast", invalid)
        self.assertEqual(len(self.plugin._queue._tasks), 2)

    async def test_ai_tool_rejects_disabled_unauthorized_implicit_and_offline(
        self,
    ) -> None:
        event = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "帮我画一只猫",
            platform_id="QQBot",
        )
        disabled = await self.plugin.comfy_bridge_generate_image(
            event, prompt="a cat"
        )
        self.assertIn("AI 生图工具未开启", disabled)
        self.assertEqual(len(self.plugin._queue._tasks), 0)

        self.plugin._ai_image_enabled = True
        self._configure_official_accounts(
            [
                {
                    "platform_id": "QQBot",
                    "user_openids": "OPENID-ALLOWED",
                }
            ]
        )
        unauthorized = await self.plugin.comfy_bridge_generate_image(
            event, prompt="a cat"
        )
        self.assertIn("没有使用生图功能的权限", unauthorized)
        self.assertEqual(len(self.plugin._queue._tasks), 0)

        self._configure_official_accounts(
            [
                {
                    "platform_id": "QQBot",
                    "user_openids": "OPENID-SAME",
                }
            ]
        )
        self.plugin.config["strict_ai_intent"] = True
        implicit = await self.plugin.comfy_bridge_generate_image(
            FakeEvent(
                "qq_official",
                "OPENID-SAME",
                "生图怎么用",
                platform_id="QQBot",
            ),
            prompt="a cat",
        )
        self.assertIn("没有明确、直接的生图请求", implicit)
        self.assertEqual(len(self.plugin._queue._tasks), 0)

        # 显式请求但桌面工作器离线：保持统一离线规则，不创建任务。
        offline = await self.plugin.comfy_bridge_generate_image(
            event, prompt="a cat"
        )
        self.assertIn("桌面工作器离线", offline)
        self.assertEqual(len(self.plugin._queue._tasks), 0)

    async def test_download_is_scoped_to_the_same_official_account(self) -> None:
        self._two_official_accounts()
        self._enable_public_links()
        await self._register_worker()
        event_a = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "/生图 account-a",
            platform_id="QQBot",
        )
        ack = mock.AsyncMock(return_value=False)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            yielded = [
                item async for item in self.plugin.generate_image(event_a)
            ]
        self.assertIn("已受理", yielded[0].text)
        task, _path = await self._complete_current_task()

        denied = [
            item
            async for item in self.plugin.image_download(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    f"/生图下载 {task.task_id[:8]}",
                    platform_id="DeepSeek",
                )
            )
        ][0].text
        self.assertIn("任务不存在、已过期或无权访问", denied)
        self.assertNotIn("https://", denied)

        allowed = [
            item
            async for item in self.plugin.image_download(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    f"/生图下载 {task.task_id[:8]}",
                    platform_id="QQBot",
                )
            )
        ][0].text
        self.assertIn(
            f"/v1/public/download/{task.task_id}", allowed
        )

    async def test_ai_tool_result_returns_to_original_account_api(self) -> None:
        self._two_official_accounts()
        self.plugin._ai_image_enabled = True
        self._enable_public_links()
        await self._register_worker()
        api_a = FakeQQAPI()
        api_b = FakeQQAPI()
        event_a = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "帮我画一只猫",
            platform_id="QQBot",
            qq_api=api_a,
        )
        event_b = FakeEvent(
            "qq_official",
            "OPENID-SAME",
            "帮我画一只猫",
            platform_id="DeepSeek",
            qq_api=api_b,
        )

        result = await self.plugin.comfy_bridge_generate_image(
            event_a, prompt="a cat"
        )
        self.assertIn("已排队", result)
        self.assertEqual(len(api_a.calls), 0)
        self.assertEqual(event_a.sent, [])
        self.assertEqual(api_b.calls, [])
        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(task.owner_scope, "qq_official:QQBot")

        # 同一 sender 在另一个官方账号看不到该任务。
        list_b = [
            item async for item in self.plugin.image_list(
                FakeEvent(
                    "qq_official",
                    "OPENID-SAME",
                    "/生图列表",
                    platform_id="DeepSeek",
                )
            )
        ][0].text
        self.assertNotIn(task.task_id[:8], list_b)

        await self._complete_current_task(payload=_real_png())
        self.assertEqual(len(api_a.calls), 1)
        self.assertEqual(api_b.calls, [])
        self.assertEqual(event_a.sent, [])
        self.assertEqual(event_b.sent, [])
        self.assertEqual(api_a.calls[-1]["msg_type"], 2)
        self.assertIn(
            "qqbot-media://image/v1/token_main_test",
            api_a.calls[-1]["markdown"]["content"],
        )
        self.assertNotIn(
            f"/v1/public/preview/{task.task_id}",
            api_a.calls[-1]["markdown"]["content"],
        )

    async def _complete_task(self, user_id: str, prompt: str):
        task = await self.plugin._queue.enqueue(user_id, prompt)
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        result_path = self.tmp_path / f"{task.task_id}.png"
        result_path.write_bytes(PNG)
        await self.plugin._queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-test",
            result_path,
            len(PNG),
            "image/png",
        )
        return task

    async def _list_text(self, event: FakeEvent) -> str:
        yielded = [item async for item in self.plugin.image_list(event)]
        self.assertEqual(len(yielded), 1)
        return yielded[0].text

    async def test_list_command_requires_supported_platform_and_whitelist(
        self,
    ) -> None:
        task = await self._complete_task("10001", "私密提示词")
        short_id = task.task_id[:8]

        telegram = await self._list_text(
            FakeEvent("telegram", "10001", "/生图列表")
        )
        self.assertIn("仅支持 QQ", telegram)
        self.assertNotIn("私密提示词", telegram)
        self.assertNotIn(short_id, telegram)

        unknown = await self._list_text(
            FakeEvent("aiocqhttp", "99999", "/生图列表")
        )
        self.assertIn("没有使用生图功能的权限", unknown)
        self.assertNotIn("私密提示词", unknown)

        openid_task = await self._complete_task("OPENID-10001", "OpenID 任务")
        official = await self._list_text(
            FakeEvent("qq_official", "OPENID-10001", "/生图列表")
        )
        self.assertEqual(official, f"生图任务\n[{openid_task.task_id[:8]}] 已完成")
        self.assertNotIn("OpenID 任务", official)
        self.assertNotIn(short_id, official)
        self.assertNotIn("私密提示词", official)

        self.plugin._whitelist = set()
        empty = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表")
        )
        self.assertIn("白名单为空", empty)
        self.assertNotIn("私密提示词", empty)

    async def test_list_command_isolates_users_and_prefers_active_tasks(
        self,
    ) -> None:
        other = await self._complete_task("10002", "别人的秘密")
        old = await self._complete_task("10001", "old-mine")
        new = await self._complete_task("10001", "new-mine")

        running = await self.plugin._queue.enqueue("10001", "running-mine")
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        self.assertEqual(claim.task_id, running.task_id)
        waiting = await self.plugin._queue.enqueue("10001", "waiting-mine")

        text = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表")
        )
        self.assertTrue(text.startswith("生图任务\n"))
        self.assertNotIn("共 4 个", text)
        self.assertNotIn("仅本人", text)
        self.assertNotIn("活动任务优先", text)
        for task in (running, waiting, new, old):
            self.assertIn(task.task_id[:8], text)
        for prompt in ("running-mine", "waiting-mine", "new-mine", "old-mine"):
            self.assertNotIn(prompt, text)
        self.assertNotIn("别人的秘密", text)
        self.assertNotIn(other.task_id[:8], text)
        self.assertIn("全局第 2 位", text)
        self.assertLess(
            text.index(running.task_id[:8]), text.index(waiting.task_id[:8])
        )
        self.assertLess(
            text.index(waiting.task_id[:8]), text.index(new.task_id[:8])
        )
        self.assertLess(
            text.index(new.task_id[:8]), text.index(old.task_id[:8])
        )

    async def test_list_command_shows_sampling_progress_for_own_running_task(
        self,
    ) -> None:
        running = await self.plugin._queue.enqueue("10001", "sampling-mine")
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        self.assertEqual(claim.task_id, running.task_id)
        await self.plugin._queue.heartbeat(
            "worker-test",
            claim.task_id,
            claim.lease_id,
            {"value": 3, "max": 10, "node": "7"},
        )

        text = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表")
        )
        self.assertIn(f"[{running.task_id[:8]}] 生成中", text)
        self.assertIn("采样 30%", text)
        self.assertNotIn("sampling-mine", text)
        self.assertNotIn("已完成", text)

        # 其他用户看不到这个任务的短 ID 或采样进度。
        self.plugin._whitelist.add("10002")
        other = await self._list_text(
            FakeEvent("aiocqhttp", "10002", "/生图列表")
        )
        self.assertEqual(other, "生图任务\n暂无生图任务。")
        self.assertNotIn(running.task_id[:8], other)
        self.assertNotIn("采样 30%", other)

    async def test_list_command_pages_and_rejects_bad_page(self) -> None:
        self.plugin._list_page_size = 2
        completed = []
        for index in range(1, 6):
            completed.append(await self._complete_task("10001", f"p{index}"))

        page1 = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表")
        )
        page2 = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表 2")
        )
        page3 = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表 3")
        )
        newest, second, middle, fourth, oldest = [
            task.task_id[:8] for task in reversed(completed)
        ]
        self.assertTrue(page1.startswith("生图任务（第 1/3 页）\n"))
        self.assertIn(newest, page1)
        self.assertIn(second, page1)
        self.assertNotIn(middle, page1)
        self.assertIn("下一页：/生图列表 2", page1)
        self.assertTrue(page2.startswith("生图任务（第 2/3 页）\n"))
        self.assertIn(middle, page2)
        self.assertIn(fourth, page2)
        self.assertNotIn(second, page2)
        self.assertIn("下一页：/生图列表 3", page2)
        self.assertTrue(page3.startswith("生图任务（第 3/3 页）\n"))
        self.assertIn(oldest, page3)
        self.assertNotIn(fourth, page3)
        self.assertNotIn("下一页", page3)
        for text in (page1, page2, page3):
            for forbidden in ("p1", "p2", "p3", "p4", "p5", "共 ", "仅本人"):
                self.assertNotIn(forbidden, text)

        overflow = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表 9")
        )
        self.assertIn("没有第 9 页；请发送 /生图列表 3。", overflow)
        self.assertNotIn("共 ", overflow)

        for bad_message in ("/生图列表 0", "/生图列表 abc", "/生图列表 2 3"):
            bad = await self._list_text(
                FakeEvent("aiocqhttp", "10001", bad_message)
            )
            self.assertIn("页码不合法", bad)
            self.assertIn("/生图用法 ? 生图列表", bad)
            self.assertNotIn("用法：/生图列表 [页码]", bad)
            self.assertNotIn("p5", bad)

    async def test_list_command_empty_state(self) -> None:
        text = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表")
        )
        self.assertEqual(text, "生图任务\n暂无生图任务。")
        self.assertNotIn("共 0 个", text)
        self.assertNotIn("仅本人", text)

    async def _generate(
        self, message: str, *, online: bool = True
    ) -> tuple[FakeEvent, list[FakeResult]]:
        if online:
            await self._register_worker()
        event = FakeEvent("aiocqhttp", "10001", message)
        yielded = [item async for item in self.plugin.generate_image(event)]
        return event, yielded

    async def test_new_generate_defaults_to_structured_v4_fast_hands(self) -> None:
        _event, yielded = await self._generate("/文生图 少女")
        self.assertEqual(len(yielded), 1)
        self.assertIn("已受理任务", yielded[0].text)
        self.assertIn("图片正在排队", yielded[0].text)
        self.assertNotIn("V4 / 快速+修手", yielded[0].text)

        tasks = list(self.plugin._queue._tasks.values())
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task.prompt, "少女")
        assert task.generation is not None
        self.assertEqual(task.generation.model, GENERATION_MODEL_ANIMAGINE_V4)
        self.assertEqual(task.generation.profile, GENERATION_PROFILE_FAST_HANDS)
        self.assertEqual(task.generation.negative, "")
        self.assertTrue(task.generation.system_prompt)

    async def test_legacy_generate_alias_uses_the_same_defaults(self) -> None:
        _event, yielded = await self._generate("/生图 一只猫")
        self.assertIn("已受理任务", yielded[0].text)
        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(task.prompt, "一只猫")
        assert task.generation is not None
        self.assertEqual(task.generation.model, GENERATION_MODEL_ANIMAGINE_V4)
        self.assertEqual(task.generation.profile, GENERATION_PROFILE_FAST_HANDS)
        self.assertTrue(task.generation.system_prompt)

    async def test_offline_queue_default_false_rejects_without_task_or_ack(
        self,
    ) -> None:
        self.assertFalse(self.plugin._allow_offline_queue)
        expected = (
            "未受理：桌面工作器离线。"
            "请启动并连接桌面端后重试。"
        )
        for message in ("/文生图 少女", "/生图 少女"):
            with self.subTest(message=message):
                event = FakeEvent("aiocqhttp", "10001", message)
                yielded = [
                    item async for item in self.plugin.generate_image(event)
                ]
                self.assertEqual(len(yielded), 1)
                self.assertEqual(yielded[0].text, expected)
                self.assertEqual(list(self.plugin._queue._tasks.values()), [])
                self.assertEqual(
                    await self.plugin._queue.active_task_count(), 0
                )
                self.assertEqual(self.plugin._delivery_tasks, set())

        ack = mock.AsyncMock(return_value=True)
        official = FakeEvent("qq_official", "OPENID-10001", "/文生图 少女")
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", ack
        ):
            yielded = [
                item async for item in self.plugin.generate_image(official)
            ]
        self.assertEqual([item.text for item in yielded], [expected])
        ack.assert_not_awaited()
        self.assertFalse(official.stopped)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_online_worker_allows_generate(self) -> None:
        await self._register_worker()
        event = FakeEvent("aiocqhttp", "10001", "/文生图 少女")
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("已受理任务", yielded[0].text)
        self.assertEqual(len(self.plugin._queue._tasks), 1)

    async def test_expired_worker_is_rejected_without_task(self) -> None:
        await self._register_worker()
        async with self.plugin._queue._condition:
            for worker in self.plugin._queue._workers.values():
                worker.last_seen -= (
                    self.plugin._queue.worker_online_seconds + 1
                )
        event = FakeEvent("aiocqhttp", "10001", "/文生图 少女")
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("未受理：桌面工作器离线", yielded[0].text)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_config_true_allows_offline_enqueue(self) -> None:
        configured = bridge_main.ComfyBridgePlugin(
            self.context, config={"allow_offline_queue": True}
        )
        self.assertTrue(configured._allow_offline_queue)
        configured._queue = self.plugin._queue
        configured._started = True
        configured._task_timeout = self.plugin._task_timeout
        configured._max_prompt_chars = 400
        configured._whitelist = {"10001"}

        event = FakeEvent("aiocqhttp", "10001", "/生图 少女")
        yielded = [
            item async for item in configured.generate_image(event)
        ]
        self.assertEqual(len(yielded), 1)
        self.assertIn("已受理任务", yielded[0].text)
        self.assertEqual(len(configured._queue._tasks), 1)

        delivery = list(configured._delivery_tasks)
        for task in delivery:
            task.cancel()
        if delivery:
            await asyncio.gather(*delivery, return_exceptions=True)

    async def test_ack_uses_running_snapshot_when_task_already_claimed(self) -> None:
        with mock.patch.object(
            self.plugin,
            "_task_status",
            mock.AsyncMock(return_value="running"),
        ):
            _event, yielded = await self._generate("/文生图 少女")

        self.assertEqual(len(yielded), 1)
        self.assertIn("图片正在生成", yielded[0].text)
        self.assertNotIn("图片正在排队", yielded[0].text)

    async def test_generate_command_size_presets_and_custom_pixels(self) -> None:
        await self._register_worker()

        preset = FakeEvent("aiocqhttp", "10001", "/文生图 --size 竖图 少女")
        [item async for item in self.plugin.generate_image(preset)]
        task = next(iter(self.plugin._queue._tasks.values()))
        assert task.generation is not None
        self.assertEqual((task.generation.width, task.generation.height), (832, 1216))

        self.plugin._queue._tasks.clear()
        custom = FakeEvent("aiocqhttp", "10001", "/生图 -s 1024x768 猫")
        [item async for item in self.plugin.generate_image(custom)]
        task = next(iter(self.plugin._queue._tasks.values()))
        assert task.generation is not None
        self.assertEqual((task.generation.width, task.generation.height), (1024, 768))

        self.plugin._queue._tasks.clear()
        plain = FakeEvent("aiocqhttp", "10001", "/文生图 猫")
        [item async for item in self.plugin.generate_image(plain)]
        task = next(iter(self.plugin._queue._tasks.values()))
        assert task.generation is not None
        self.assertFalse(task.generation.has_size)

    async def test_generate_command_size_respects_configured_limits(self) -> None:
        self.plugin.config["max_image_width"] = 1024
        self.plugin.config["max_image_height"] = 1024
        self.plugin._apply_size_config()
        await self._register_worker()

        event = FakeEvent("aiocqhttp", "10001", "/文生图 --size 竖图 少女")
        replies = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(replies), 1)
        self.assertIn("尺寸太大", replies[0].text)
        self.assertEqual(len(self.plugin._queue._tasks), 0)

    async def test_generate_command_size_error_points_at_multiple(self) -> None:
        await self._register_worker()
        event = FakeEvent("aiocqhttp", "10001", "/文生图 --size 1000x1000 少女")
        replies = [item async for item in self.plugin.generate_image(event)]
        self.assertTrue(replies)
        self.assertIn("64 的倍数", replies[0].text)
        self.assertEqual(len(self.plugin._queue._tasks), 0)

    async def test_ai_tool_size_argument_is_enqueued(self) -> None:
        self._configure_official_accounts(
            [{"platform_id": "QQBot", "user_openids": "OPENID-SAME"}]
        )
        self.plugin._ai_image_enabled = True
        await self._register_worker()
        event = FakeEvent(
            "qq_official", "OPENID-SAME", "帮我画一张横版风景", platform_id="QQBot"
        )

        result = await self.plugin.comfy_bridge_generate_image(
            event, prompt="landscape, mountains, lake at sunset", size="横图"
        )
        self.assertIn("已排队", result)
        task = next(iter(self.plugin._queue._tasks.values()))
        assert task.generation is not None
        self.assertEqual((task.generation.width, task.generation.height), (1216, 832))

    async def test_ai_tool_rejects_unknown_size(self) -> None:
        self._configure_official_accounts(
            [{"platform_id": "QQBot", "user_openids": "OPENID-SAME"}]
        )
        self.plugin._ai_image_enabled = True
        await self._register_worker()
        event = FakeEvent(
            "qq_official", "OPENID-SAME", "帮我画一只猫", platform_id="QQBot"
        )

        rejected = await self.plugin.comfy_bridge_generate_image(
            event, prompt="a cat", size="超大图"
        )
        self.assertIn("未受理", rejected)
        self.assertIn("未知尺寸", rejected)
        self.assertEqual(len(self.plugin._queue._tasks), 0)

    async def test_ai_tool_inherits_size_when_editing_base_task(self) -> None:
        self._configure_official_accounts(
            [{"platform_id": "QQBot", "user_openids": "OPENID-SAME"}]
        )
        self.plugin._ai_image_enabled = True
        await self._register_worker()
        event = FakeEvent(
            "qq_official", "OPENID-SAME", "帮我画一只竖版少女", platform_id="QQBot"
        )
        first = await self.plugin.comfy_bridge_generate_image(
            event, prompt="1girl, white hair", size="竖图"
        )
        self.assertIn("已排队", first)
        # 续画要求来源带实际种子，所以这里按工作器的完整流程完成一次。
        base = next(iter(self.plugin._queue._tasks.values()))
        claim = await self.plugin._queue.claim(
            "worker-test",
            0,
            capabilities=[CAPABILITY_ANIME_PRESETS_V1, CAPABILITY_SIZES_V1],
        )
        assert claim is not None
        path = self.tmp_path / f"sized-{base.task_id}.png"
        path.write_bytes(PNG)
        await self.plugin._queue.complete(
            base.task_id,
            claim.lease_id,
            "worker-test",
            path,
            len(PNG),
            "image/png",
            rendered_seed=11,
        )
        await asyncio.gather(*list(self.plugin._delivery_tasks))

        reply = await self.plugin.comfy_bridge_generate_image(
            FakeEvent(
                "qq_official", "OPENID-SAME", "把背景改成夜晚", platform_id="QQBot"
            ),
            prompt="1girl, white hair, night background",
            base_task=base.task_id,
        )
        self.assertIn("已排队", reply)
        revised = list(self.plugin._queue._tasks.values())[-1]
        assert revised.generation is not None
        self.assertEqual(
            (revised.generation.width, revised.generation.height), (832, 1216)
        )

    async def test_status_detail_shows_base_size(self) -> None:
        await self._register_worker()
        event = FakeEvent("aiocqhttp", "10001", "/文生图 --size 832x1216 少女")
        [item async for item in self.plugin.generate_image(event)]
        detail = FakeEvent("aiocqhttp", "10001", "/生图状态 详情")
        replies = [item async for item in self.plugin.image_status(detail)]
        self.assertIn("出图尺寸：832×1216（基础尺寸）", replies[0].text)

    async def test_generate_records_requester_for_asset_history_claim(self) -> None:
        await self._register_worker()
        event = FakeEvent("aiocqhttp", "10001", sender_name="画画的人")
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)

        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertIsNotNone(task.requester)
        assert task.requester is not None
        self.assertEqual(task.requester.id, "10001")
        self.assertEqual(task.requester.name, "画画的人")

        claim = await self.plugin._queue.claim(
            "asset-worker",
            0,
            capabilities=[
                CAPABILITY_ANIME_PRESETS_V1,
                CAPABILITY_ASSET_HISTORY_V1,
            ],
        )
        assert claim is not None
        self.assertEqual(
            claim.requester.as_dict() if claim.requester else None,
            {"id": "10001", "name": "画画的人"},
        )

    async def test_generate_requester_name_is_null_when_platform_has_none(self) -> None:
        await self._register_worker()
        event = FakeEvent("aiocqhttp", "10001", sender_name="")
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)

        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertIsNotNone(task.requester)
        assert task.requester is not None
        self.assertIsNone(task.requester.name)

    async def test_qq_official_ack_passes_status_getter(self) -> None:
        await self._register_worker()
        event = FakeEvent("qq_official", "OPENID-10001")
        ack_calls: list[dict] = []

        async def fake_ack(_current: FakeEvent, **kwargs) -> bool:
            ack_calls.append(kwargs)
            return True

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_task_ack", fake_ack
        ):
            yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        status_getter = ack_calls[0]["status_getter"]
        task = next(iter(self.plugin._queue._tasks.values()))
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        self.assertEqual(claim.task_id, task.task_id)
        self.assertEqual(await status_getter(), "running")

    async def test_flags_and_negative_are_mapped_to_generation(self) -> None:
        _event, yielded = await self._generate(
            "/文生图 --model v3.1 --profile hd-hands --no-system "
            "blue-haired 少女 - 模糊,低质量"
        )
        self.assertIn("已受理任务", yielded[0].text)
        self.assertNotIn("V3.1 / 高清+修手", yielded[0].text)
        self.assertNotIn("系统词关", yielded[0].text)

        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(task.prompt, "blue-haired 少女")
        assert task.generation is not None
        self.assertEqual(task.generation.model, GENERATION_MODEL_ANIMAGINE_V31)
        self.assertEqual(task.generation.profile, GENERATION_PROFILE_HD_HANDS)
        # 手动指令没有可用的翻译模型时按原文提交，负面词保持用户原样。
        self.assertEqual(task.generation.negative, "模糊,低质量")
        self.assertFalse(task.generation.system_prompt)

    async def test_realvisxl_defaults_to_fast(self) -> None:
        _event, yielded = await self._generate("/文生图 -realvisxl 写实少女")
        self.assertIn("已受理", yielded[0].text)
        task = next(iter(self.plugin._queue._tasks.values()))
        assert task.generation is not None
        self.assertEqual(task.generation.model, GENERATION_MODEL_REALVISXL)
        self.assertEqual(task.generation.profile, GENERATION_PROFILE_FAST)

    async def test_bad_or_repeated_flags_report_usage_before_enqueue(self) -> None:
        for message in (
            "/文生图 --model v4 --model v3.1 少女",
            "/文生图 --unknown 少女",
            "/文生图 少女 --model v4",
            "/文生图 --model 写实 少女",
            "/文生图 -realvisxl -hd-hands 少女",
        ):
            with self.subTest(message=message):
                _event, yielded = await self._generate(message)
                self.assertEqual(len(yielded), 1)
                self.assertIn("/生图用法 ? 文生图", yielded[0].text)
                self.assertNotIn("短开关：", yielded[0].text)
                self.assertNotIn("默认 v4 + fast-hands", yielded[0].text)
                self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_negative_only_task_is_accepted_and_listed(self) -> None:
        _event, yielded = await self._generate("/文生图 - 模糊,多余手指")
        self.assertIn("已受理", yielded[0].text)
        task = next(iter(self.plugin._queue._tasks.values()))
        self.assertEqual(task.prompt, "")
        assert task.generation is not None
        self.assertEqual(task.generation.negative, "模糊,多余手指")

        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        result_path = self.tmp_path / "negative-only.png"
        result_path.write_bytes(PNG)
        await self.plugin._queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-test",
            result_path,
            len(PNG),
            "image/png",
        )

        text = await self._list_text(
            FakeEvent("aiocqhttp", "10001", "/生图列表")
        )
        self.assertEqual(text, f"生图任务\n[{task.task_id[:8]}] 已完成")
        self.assertNotIn("（仅负面）", text)
        self.assertNotIn("负面：", text)
        self.assertNotIn("模糊,多余手指", text)

    async def test_combined_positive_and_negative_length_is_limited(self) -> None:
        self.plugin._max_prompt_chars = 5
        _event, yielded = await self._generate("/文生图 abc -def")
        self.assertEqual(len(yielded), 1)
        self.assertIn("正负合计 6 字符", yielded[0].text)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_menu_success_stops_event_without_plain_result(self) -> None:
        event = FakeEvent("qq_official", "OPENID-10001", "/生图菜单")
        calls: list[FakeEvent] = []

        async def fake_send(current: FakeEvent) -> bool:
            calls.append(current)
            return True

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_menu", fake_send
        ):
            yielded = [item async for item in self.plugin.image_menu(event)]

        self.assertEqual(yielded, [])
        self.assertEqual(calls, [event])
        self.assertTrue(event.stopped)

    async def test_menu_failure_falls_back_to_plain_build_menu(self) -> None:
        event = FakeEvent("aiocqhttp", "10001", "/生图菜单")
        builds: list[bool] = []

        async def fake_send(_current: FakeEvent) -> bool:
            return False

        def fake_build(*, markdown: bool = True) -> str:
            builds.append(markdown)
            return "PURE-TEXT-MENU"

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_menu", fake_send
        ), mock.patch.object(
            bridge_main.comfy_bridge_menu, "build_menu", fake_build
        ):
            yielded = [item async for item in self.plugin.image_menu(event)]

        self.assertEqual([item.text for item in yielded], ["PURE-TEXT-MENU"])
        self.assertEqual(builds, [False])
        self.assertFalse(event.stopped)

    async def test_menu_send_exception_falls_back_without_leaking(self) -> None:
        event = FakeEvent("qq_official", "OPENID-10001", "/生图菜单")

        async def fake_send(_current: FakeEvent) -> bool:
            raise RuntimeError("SECRET-TOKEN-abc123")

        def fake_build(*, markdown: bool = True) -> str:
            self.assertFalse(markdown)
            return "FALLBACK-MENU"

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_menu", fake_send
        ), mock.patch.object(
            bridge_main.comfy_bridge_menu, "build_menu", fake_build
        ):
            yielded = [item async for item in self.plugin.image_menu(event)]

        self.assertEqual([item.text for item in yielded], ["FALLBACK-MENU"])
        self.assertFalse(event.stopped)

    async def test_menu_builder_failure_fallback_points_to_usage(self) -> None:
        event = FakeEvent("aiocqhttp", "10001", "/生图菜单")

        async def fake_send(_current: FakeEvent) -> bool:
            return False

        def broken_build(*, markdown: bool = True) -> str:
            raise RuntimeError("SECRET-TOKEN-abc123")

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_menu", fake_send
        ), mock.patch.object(
            bridge_main.comfy_bridge_menu, "build_menu", broken_build
        ):
            yielded = [item async for item in self.plugin.image_menu(event)]

        self.assertEqual(len(yielded), 1)
        self.assertIn("/生图用法", yielded[0].text)
        self.assertNotIn("SECRET-TOKEN-abc123", yielded[0].text)

    async def test_menu_requires_whitelist(self) -> None:
        self.plugin._whitelist = set()
        event = FakeEvent("qq_official", "OPENID-10001", "/生图菜单")
        yielded = [item async for item in self.plugin.image_menu(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("白名单为空", yielded[0].text)
        self.assertFalse(event.stopped)

    async def test_parameters_command_returns_full_help_without_service(self) -> None:
        # 纯说明指令：只复用平台/白名单，服务未就绪也应返回帮助。
        self.plugin._started = False
        for message in ("/生图参数", "/文生图参数"):
            with self.subTest(message=message):
                event = FakeEvent("aiocqhttp", "10001", message)
                yielded = [
                    item async for item in self.plugin.image_parameters(event)
                ]
                self.assertEqual(len(yielded), 1)
                text = yielded[0].text

                self.assertIn("默认 v4 + fast-hands + 系统质量词", text)
                self.assertIn("所有参数写在提示词前面", text)
                self.assertIn("--model v4|v3.1|realvisxl", text)
                self.assertIn("--profile fast|fast-hands|hd-hands", text)
                self.assertIn("--no-system", text)
                self.assertIn("-v4 / -v31 / -realvisxl", text)
                self.assertIn("-fast / -fast-hands / -hd-hands", text)
                self.assertIn("v4、v3.1 均支持", text)
                self.assertIn("三档", text)
                self.assertIn("realvisxl 仅支持 fast", text)
                self.assertIn("正文后写 -模糊 或 - 模糊", text)
                self.assertIn("仅负面写 /文生图 -模糊 或 /文生图 - 模糊", text)
                self.assertIn("blue-haired 不会被拆开", text)
                self.assertIn(
                    "短例：/文生图 -v31 -fast-hands -s 竖图 少女 -模糊", text
                )
                self.assertIn(
                    "长例：/文生图 --model v3.1 --profile fast --size 1216x832 "
                    "--no-system",
                    text,
                )
                # 尺寸预设与上限是配置相关，单独拼在参数说明后面。
                self.assertIn("尺寸：--size 预设名 或 --size 832x1216", text)
                self.assertIn("预设：方图 1024×1024", text)
                self.assertIn("竖图 832×1216", text)
                self.assertIn("总像素 ≤ 4194304", text)
                self.assertNotIn("**", text)

    async def test_parameters_command_reuses_platform_and_whitelist(self) -> None:
        telegram = FakeEvent("telegram", "10001", "/生图参数")
        yielded = [
            item async for item in self.plugin.image_parameters(telegram)
        ]
        self.assertEqual(len(yielded), 1)
        self.assertIn("仅支持 QQ", yielded[0].text)
        self.assertNotIn("--model", yielded[0].text)

        denied = FakeEvent("aiocqhttp", "99999", "/生图参数")
        yielded = [item async for item in self.plugin.image_parameters(denied)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("没有使用生图功能的权限", yielded[0].text)
        self.assertNotIn("--model", yielded[0].text)

        self.plugin._whitelist = set()
        empty = FakeEvent("qq_official", "OPENID-10001", "/生图参数")
        yielded = [item async for item in self.plugin.image_parameters(empty)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("白名单为空", yielded[0].text)
        self.assertNotIn("--model", yielded[0].text)

    async def test_usage_command_index_and_details_without_service(self) -> None:
        # 纯说明指令：只复用平台/白名单，服务未就绪也应返回索引/详情。
        self.plugin._started = False
        for message in ("/生图用法", "/生图用法 ?", "/文生图用法"):
            with self.subTest(message=message):
                event = FakeEvent("aiocqhttp", "10001", message)
                yielded = [item async for item in self.plugin.image_usage(event)]
                self.assertEqual(len(yielded), 1)
                text = yielded[0].text
                for command in (
                    "/文生图",
                    "/生图",
                    "/生图菜单",
                    "/生图列表",
                    "/生图状态",
                    "/生图参数",
                    "/生图用法",
                ):
                    self.assertIn(command, text)
                self.assertIn("提交文生图任务", text)

        for message in (
            "/生图用法 ? 文生图",
            "/生图用法 文生图",
            "/生图用法 /文生图",
            "/生图用法 ? /生图",
        ):
            with self.subTest(message=message):
                event = FakeEvent("aiocqhttp", "10001", message)
                yielded = [item async for item in self.plugin.image_usage(event)]
                self.assertEqual(len(yielded), 1)
                self.assertEqual(yielded[0].text, GENERATE_PARAM_HELP)

        menu_answer = [
            item
            async for item in self.plugin.image_usage(
                FakeEvent("aiocqhttp", "10001", "/生图用法 ? 生图菜单")
            )
        ]
        self.assertEqual(len(menu_answer), 1)
        self.assertIn("打开生图快捷菜单", menu_answer[0].text)
        self.assertNotIn("--model", menu_answer[0].text)

    async def test_usage_command_unknown_target_is_short(self) -> None:
        event = FakeEvent(
            "aiocqhttp", "10001", "/生图用法 ? 不存在的指令"
        )
        yielded = [item async for item in self.plugin.image_usage(event)]
        self.assertEqual(len(yielded), 1)
        text = yielded[0].text
        self.assertIn("未知的用法目标：不存在的指令", text)
        self.assertIn("查看用法：/生图用法 ? 生图用法", text)
        self.assertNotIn("发送 ", text)
        self.assertNotIn("提交文生图任务", text)
        self.assertNotIn("--model", text)

    async def test_usage_command_reuses_platform_and_whitelist(self) -> None:
        telegram = FakeEvent("telegram", "10001", "/生图用法")
        yielded = [item async for item in self.plugin.image_usage(telegram)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("仅支持 QQ", yielded[0].text)
        self.assertNotIn("/文生图", yielded[0].text)

        denied = FakeEvent("aiocqhttp", "99999", "/生图用法")
        yielded = [item async for item in self.plugin.image_usage(denied)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("没有使用生图功能的权限", yielded[0].text)
        self.assertNotIn("/文生图", yielded[0].text)

        self.plugin._whitelist = set()
        empty = FakeEvent("qq_official", "OPENID-10001", "/生图用法")
        yielded = [item async for item in self.plugin.image_usage(empty)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("白名单为空", yielded[0].text)
        self.assertNotIn("/文生图", yielded[0].text)

    async def test_qq_official_generate_error_sends_one_usage_button(self) -> None:
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            "/文生图 --unknown 私密提示词",
        )
        calls: list[dict] = []

        async def fake_usage(_current: FakeEvent, **kwargs) -> bool:
            calls.append(kwargs)
            return True

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_usage_reply", fake_usage
        ):
            yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["command"], "文生图")
        self.assertEqual(calls[0]["detail"], "未知参数：--unknown")
        self.assertNotIn("查看用法", calls[0]["detail"])
        self.assertNotIn("私密提示词", calls[0]["detail"])
        self.assertNotIn("短开关：", calls[0]["detail"])
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_qq_official_generate_error_falls_back_without_duplicate(
        self,
    ) -> None:
        event = FakeEvent("qq_official", "OPENID-10001", "/文生图 --model")
        calls: list[dict] = []

        async def fake_usage(_current: FakeEvent, **kwargs) -> bool:
            calls.append(kwargs)
            return False

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_usage_reply", fake_usage
        ):
            yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(len(yielded), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["detail"], "--model 缺少取值")
        self.assertEqual(
            yielded[0].text,
            "--model 缺少取值\n查看用法：/生图用法 ? 文生图",
        )
        self.assertFalse(event.stopped)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_qq_official_generate_error_sender_exception_falls_back(
        self,
    ) -> None:
        event = FakeEvent("qq_official", "OPENID-10001", "/文生图 --unknown x")

        async def broken_usage(_current: FakeEvent, **_kwargs) -> bool:
            raise RuntimeError("SECRET-TOKEN-abc123")

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_usage_reply", broken_usage
        ):
            yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(len(yielded), 1)
        self.assertIn("未知参数：--unknown", yielded[0].text)
        self.assertIn("/生图用法 ? 文生图", yielded[0].text)
        self.assertNotIn("SECRET-TOKEN-abc123", yielded[0].text)
        self.assertFalse(event.stopped)

    async def test_aiocqhttp_generate_error_uses_plain_manual_command(self) -> None:
        event = FakeEvent("aiocqhttp", "10001", "/文生图 --unknown x")
        sender = mock.AsyncMock(return_value=True)

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_usage_reply", sender
        ):
            yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(len(yielded), 1)
        self.assertEqual(
            yielded[0].text,
            "未知参数：--unknown\n查看用法：/生图用法 ? 文生图",
        )
        sender.assert_not_awaited()

    async def test_qq_official_prompt_too_long_gets_usage_button(self) -> None:
        self.plugin._max_prompt_chars = 1
        event = FakeEvent("qq_official", "OPENID-10001", "/文生图 少女")
        calls: list[dict] = []

        async def fake_usage(_current: FakeEvent, **kwargs) -> bool:
            calls.append(kwargs)
            return True

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_usage_reply", fake_usage
        ):
            yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual(calls[0]["command"], "文生图")
        self.assertIn("提示词太长", calls[0]["detail"])
        self.assertNotIn("少女", calls[0]["detail"])
        self.assertNotIn("查看用法", calls[0]["detail"])
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_qq_official_bad_list_page_gets_usage_button(self) -> None:
        event = FakeEvent("qq_official", "OPENID-10001", "/生图列表 0")
        calls: list[dict] = []

        async def fake_usage(_current: FakeEvent, **kwargs) -> bool:
            calls.append(kwargs)
            return True

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_usage_reply", fake_usage
        ):
            yielded = [item async for item in self.plugin.image_list(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual(calls[0]["command"], "生图列表")
        self.assertEqual(
            calls[0]["detail"], "页码不合法：0；页码从 1 开始。"
        )
        self.assertNotIn("查看用法", calls[0]["detail"])

    async def test_qq_official_generate_error_rich_card_contains_only_detail(
        self,
    ) -> None:
        api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            "/文生图 --unknown 私密提示词",
            qq_api=api,
        )

        yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(
            call["markdown"]["content"], "未知参数：--unknown"
        )
        self.assertNotIn("查看用法", call["markdown"]["content"])
        self.assertNotIn("/生图用法", call["markdown"]["content"])
        self.assertNotIn("私密提示词", call["markdown"]["content"])
        rows = call["keyboard"]["content"]["rows"]
        self.assertEqual([len(row["buttons"]) for row in rows], [2])
        buttons = [button for row in rows for button in row["buttons"]]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["查看用法", "菜单"],
        )
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            ["/生图用法 ? 文生图", bridge_main.comfy_bridge_menu.MENU_COMMAND],
        )
        for button in buttons:
            self.assertIs(button["action"]["enter"], True)
        self.assertEqual(
            len({button["id"] for button in buttons}), len(buttons)
        )
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_qq_official_list_error_rich_card_contains_only_detail(
        self,
    ) -> None:
        api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            "/生图列表 0",
            qq_api=api,
        )

        yielded = [item async for item in self.plugin.image_list(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(
            call["markdown"]["content"],
            "页码不合法：0；页码从 1 开始。",
        )
        self.assertNotIn("查看用法", call["markdown"]["content"])
        rows = call["keyboard"]["content"]["rows"]
        self.assertEqual([len(row["buttons"]) for row in rows], [2])
        buttons = [button for row in rows for button in row["buttons"]]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            ["/生图用法 ? 生图列表", bridge_main.comfy_bridge_menu.MENU_COMMAND],
        )
        for button in buttons:
            self.assertIs(button["action"]["enter"], True)
        self.assertEqual(
            len({button["id"] for button in buttons}), len(buttons)
        )

    async def test_qq_official_list_rich_failure_plain_fallback_has_hint(
        self,
    ) -> None:
        api = FakeQQAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            "/生图列表 abc",
            qq_api=api,
        )

        yielded = [item async for item in self.plugin.image_list(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        rich, plain = api.calls
        self.assertEqual(
            rich["markdown"]["content"], "页码不合法：abc；需要从 1 开始的整数。"
        )
        self.assertEqual(
            plain["content"],
            "页码不合法：abc；需要从 1 开始的整数。\n"
            "查看用法：/生图用法 ? 生图列表",
        )
        self.assertNotIn("keyboard", plain)

    async def test_qq_official_usage_unknown_rich_card_contains_only_detail(
        self,
    ) -> None:
        api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            "/生图用法 ? 不存在的指令",
            qq_api=api,
        )

        yielded = [item async for item in self.plugin.image_usage(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(
            call["markdown"]["content"],
            "未知的用法目标：不存在的指令。",
        )
        self.assertNotIn("查看用法", call["markdown"]["content"])
        self.assertNotIn("/生图用法", call["markdown"]["content"])
        rows = call["keyboard"]["content"]["rows"]
        self.assertEqual([len(row["buttons"]) for row in rows], [2])
        buttons = [button for row in rows for button in row["buttons"]]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["查看用法", "菜单"],
        )
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            ["/生图用法 ? 生图用法", bridge_main.comfy_bridge_menu.MENU_COMMAND],
        )
        for button in buttons:
            self.assertIs(button["action"]["enter"], True)
        self.assertEqual(
            len({button["id"] for button in buttons}), len(buttons)
        )

    async def test_qq_official_rich_failure_plain_fallback_has_manual_hint(
        self,
    ) -> None:
        api = FakeQQAPI(fail_rich=RuntimeError("markdown not allowed"))
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            "/文生图 --unknown x",
            qq_api=api,
        )

        yielded = [item async for item in self.plugin.generate_image(event)]

        self.assertEqual(yielded, [])
        self.assertTrue(event.stopped)
        self.assertEqual([call["msg_type"] for call in api.calls], [2, 0])
        rich, plain = api.calls
        self.assertEqual(
            rich["markdown"]["content"], "未知参数：--unknown"
        )
        self.assertEqual(
            plain["content"],
            "未知参数：--unknown\n查看用法：/生图用法 ? 文生图",
        )
        self.assertNotIn("keyboard", plain)
        self.assertNotIn("markdown", plain)

    async def test_long_option_followed_by_known_flag_reports_missing_value(
        self,
    ) -> None:
        _event, yielded = await self._generate(
            "/文生图 --model --no-system 少女"
        )
        self.assertEqual(len(yielded), 1)
        self.assertIn("--model 缺少取值", yielded[0].text)
        self.assertNotIn("取值不合法", yielded[0].text)
        self.assertIn("/生图用法 ? 文生图", yielded[0].text)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_huge_list_page_reports_error_without_crashing(self) -> None:
        event = FakeEvent(
            "aiocqhttp",
            "10001",
            "/生图列表 " + "9" * 5000,
        )
        yielded = [item async for item in self.plugin.image_list(event)]
        self.assertEqual(len(yielded), 1)
        text = yielded[0].text
        self.assertIn("页码不合法", text)
        self.assertIn("需要从 1 开始的整数", text)
        self.assertIn("/生图用法 ? 生图列表", text)
        self.assertNotIn("9" * 33, text)

    async def test_qq_official_service_and_permission_errors_keep_old_text(
        self,
    ) -> None:
        sender = mock.AsyncMock(return_value=True)
        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_usage_reply", sender
        ):
            self.plugin._started = False
            not_ready = FakeEvent("qq_official", "OPENID-10001", "/文生图 少女")
            yielded = [
                item async for item in self.plugin.generate_image(not_ready)
            ]
            self.assertEqual(len(yielded), 1)
            self.assertIn("生图服务未就绪", yielded[0].text)
            self.assertNotIn("/生图用法", yielded[0].text)
            self.assertFalse(not_ready.stopped)

            denied = FakeEvent("qq_official", "OPENID-DENIED", "/文生图 少女")
            yielded = [item async for item in self.plugin.generate_image(denied)]
            self.assertEqual(len(yielded), 1)
            self.assertIn("没有使用生图功能的权限", yielded[0].text)
            self.assertNotIn("/生图用法", yielded[0].text)
            self.assertFalse(denied.stopped)
        sender.assert_not_awaited()

    async def test_status_and_menu_extra_arguments_remain_compatible(self) -> None:
        # 历史行为：状态/菜单不解析多余参数，直接忽略，保持兼容不报错。
        status_event = FakeEvent(
            "qq_official", "OPENID-10001", "/生图状态 extra"
        )
        status = [item async for item in self.plugin.image_status(status_event)]
        self.assertEqual(len(status), 1)
        self.assertIn("生图服务：运行中", status[0].text)

        menu_event = FakeEvent(
            "qq_official", "OPENID-10001", "/生图菜单 extra"
        )
        calls: list[FakeEvent] = []

        async def fake_menu(current: FakeEvent) -> bool:
            calls.append(current)
            return True

        with mock.patch.object(
            bridge_main.comfy_bridge_menu, "send_menu", fake_menu
        ):
            yielded = [item async for item in self.plugin.image_menu(menu_event)]

        self.assertEqual(yielded, [])
        self.assertEqual(calls, [menu_event])
        self.assertTrue(menu_event.stopped)


class ReviewFlowTests(unittest.IsolatedAsyncioTestCase):
    """图片审核：待审隔离、审批/驳回、管理员旁路、补领与失败补偿。"""

    REVIEW_UMO = "qq_official:FriendMessage:REVIEWER-OPENID"

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._route_patch = mock.patch.object(
            media, "_route_factory", FakeRoute
        )
        self._route_patch.start()

        async def fake_put(url, data, content_type, **kwargs):
            return hashlib.md5(data).hexdigest()

        self._put_patch = mock.patch.object(
            media, "_put_bytes", side_effect=fake_put
        )
        self._put_patch.start()
        bridge_main.StarTools.data_dir = self.tmp.name
        self.context = FakeContext()
        self.plugin = bridge_main.ComfyBridgePlugin(self.context, config={})
        self.plugin._result_dir = self.tmp_path / "results"
        self.plugin._result_dir.mkdir(parents=True, exist_ok=True)
        self.plugin._queue = BridgeTaskQueue(
            max_queue_size=4,
            max_pending_per_user=2,
            max_prompt_chars=400,
            task_timeout_seconds=10.0,
            lease_seconds=5.0,
            result_ttl_seconds=3600.0,
        )
        self.plugin._started = True
        self.plugin._task_timeout = 10
        self.plugin._max_prompt_chars = 400
        self.plugin._whitelist = {"OPENID-10001", "10001"}

    async def asyncTearDown(self) -> None:
        self.plugin._closing = True
        for task in list(self.plugin._delivery_tasks):
            task.cancel()
        if self.plugin._delivery_tasks:
            await asyncio.gather(
                *self.plugin._delivery_tasks, return_exceptions=True
            )
        await self.plugin._queue.close()
        self._put_patch.stop()
        self._route_patch.stop()
        self.tmp.cleanup()

    async def _register_worker(self, worker_id: str = "worker-test") -> None:
        payload = await self.plugin._queue.heartbeat(worker_id)
        self.assertTrue(payload["ok"])

    async def _run_command_and_complete(
        self, event: FakeEvent, *, payload: bytes = PNG
    ) -> Path:
        await self._register_worker()
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("已受理", yielded[0].text)

        tasks = list(self.plugin._queue._tasks.values())
        self.assertEqual(len(tasks), 1)
        task_id = tasks[0].task_id
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        self.assertEqual(claim.task_id, task_id)

        result_path = self.tmp_path / "worker-result.png"
        result_path.write_bytes(payload)
        await self.plugin._queue.complete(
            task_id,
            claim.lease_id,
            "worker-test",
            result_path,
            len(payload),
            "image/png",
        )
        delivery = list(self.plugin._delivery_tasks)
        self.assertEqual(len(delivery), 1)
        await asyncio.gather(*delivery)
        return result_path

    REVIEW_KEY = "review_20261207_abcdefghijklmnopqrstuvwxyz"

    def _enable_review(
        self,
        *,
        target: str | None = None,
        inbox: str = "",
        desktop_review_only: bool = False,
        review_key: str = "",
    ) -> None:
        config = parse_review_config(
            True,
            target or self.REVIEW_UMO,
            inbox,
            desktop_review_only=desktop_review_only,
            review_key=review_key,
        )
        self.plugin._review_config = config
        self.plugin._review_enabled = config.enabled
        self.plugin._review_target_umo = config.target_umo

    def _enable_desktop_only(self, key: str | None = None) -> None:
        config = parse_review_config(
            True,
            "",
            "",
            desktop_review_only=True,
            review_key=self.REVIEW_KEY if key is None else key,
        )
        self.plugin._review_config = config
        self.plugin._review_enabled = config.enabled
        self.plugin._review_target_umo = config.target_umo

    async def _drain_deliveries(self) -> None:
        await asyncio.sleep(0)
        pending = list(self.plugin._delivery_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _task(self):
        return next(iter(self.plugin._queue._tasks.values()))

    def _texts(self, event: FakeEvent) -> list[str]:
        return [
            component.text
            for chain in event.sent
            for component in chain.chain
            if isinstance(component, FakePlain)
        ]

    def _context_texts(self) -> list[str]:
        return [
            component.text
            for _umo, chain in self.context.messages
            for component in chain.chain
            if isinstance(component, FakePlain)
        ]

    async def test_review_config_parsing_and_private_umo_validation(self) -> None:
        for value in (
            "aiocqhttp:FriendMessage:10001",
            "qq_official:FriendMessage:OPENID",
            # 首段是适配器实例 ID，不是平台类型；跨实例收件箱可以是 DeepSeek。
            "DeepSeek:FriendMessage:OPENID",
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_private_umo(value), value)

        for bad in (
            "",
            "qq_official:GroupMessage:GROUP",
            ":FriendMessage:1",
            "bad id:FriendMessage:1",
            "qq_official:FriendMessage:",
            "qq_official:FriendMessage:OPENID extra",
        ):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    normalize_private_umo(bad)

        primary = "aiocqhttp:FriendMessage:10001"
        inbox = "qq_official:FriendMessage:REVIEWER"
        config = parse_review_config(True, primary, inbox)
        self.assertTrue(config.ready)
        self.assertEqual(config.target_umo, inbox)

        invalid_inbox = parse_review_config(
            True, primary, "qq_official:GroupMessage:GROUP"
        )
        self.assertFalse(invalid_inbox.ready)
        self.assertTrue(invalid_inbox.error)

        disabled = parse_review_config(False, "", "")
        self.assertFalse(disabled.enabled)
        self.assertFalse(disabled.ready)

    async def test_inbox_umo_with_custom_adapter_instance_id(self) -> None:
        target = "DeepSeek:FriendMessage:REVIEWER-OPENID"
        self._enable_review(target=target)
        qq_api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=qq_api,
            qq_group=False,
        )
        with mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_task_ack",
            mock.AsyncMock(return_value=False),
        ):
            await self._run_command_and_complete(event)
        task = self._task()

        class InstanceUMOEvent(FakeEvent):
            @property
            def unified_msg_origin(self) -> str:
                return f"{self.platform_id}:FriendMessage:{self.sender_id}"

        reviewer = InstanceUMOEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id} approve",
            platform_id="DeepSeek",
        )
        yielded = [
            item async for item in self.plugin.image_review_decide(reviewer)
        ]
        self.assertIn("已通过", yielded[0].text)
        await self._drain_deliveries()
        self.assertEqual(len(event.uploads), 1)
        self.assertEqual(len(qq_api.calls), 1)
        self.assertEqual(
            self.plugin._queue._tasks[task.task_id].delivery_state,
            "delivered",
        )

    async def test_claim_rejects_other_adapter_account_and_other_umo(self) -> None:
        self._enable_review(target="aiocqhttp:FriendMessage:REVIEWER")
        event = FakeEvent(
            "aiocqhttp", "10001", platform_id="account-a"
        )
        await self._run_command_and_complete(event)
        task = self._task()

        other_account = FakeEvent(
            "aiocqhttp",
            "10001",
            f"/生图领取 {task.task_id}",
            platform_id="account-b",
        )
        yielded = [
            item async for item in self.plugin.image_review_claim(other_account)
        ]
        self.assertIn("任务不存在", yielded[0].text)

        other_umo = FakeEvent(
            "aiocqhttp",
            "10002",
            f"/生图领取 {task.task_id}",
            platform_id="account-a",
        )
        self.plugin._whitelist.add("10002")
        yielded = [
            item async for item in self.plugin.image_review_claim(other_umo)
        ]
        self.assertIn("任务不存在", yielded[0].text)

    async def test_pending_review_result_expires_with_ttl(self) -> None:
        self._enable_review()
        event = FakeEvent("qq_official", "OPENID-10001")
        result_path = await self._run_command_and_complete(event)
        task = self._task()
        self.assertTrue(result_path.exists())

        # 模拟超过 result_ttl_seconds（当前测试队列为 3600s）后的定期回收。
        task.completed_wall = task.completed_wall - 3601
        await self.plugin._queue.reap_expired()
        self.assertNotIn(task.task_id, self.plugin._queue._tasks)
        self.assertFalse(result_path.exists())

    async def test_pending_review_never_leaks_image_and_gates_all_exits(
        self,
    ) -> None:
        self._enable_review()
        event = FakeEvent("qq_official", "OPENID-10001")
        result_path = await self._run_command_and_complete(event)
        task = self._task()

        self.assertTrue(task.needs_review)
        self.assertEqual(task.review_state, REVIEW_PENDING)
        self.assertTrue(result_path.exists())
        # 旧 waiter 语义保留：生成完成即可被 wait_result 唤醒，审核只是独立
        # 的 review_state，不会拖到审核结束才返回。
        waited = await self.plugin._queue.wait_result(task.task_id, 0.1)
        self.assertEqual(waited.status, "done")
        self.assertEqual(waited.review_state, REVIEW_PENDING)
        # 原会话只收到“正在审核”，没有图片/附件/URL。
        self.assertEqual(event.image_bytes, [])
        texts = self._texts(event)
        self.assertTrue(any("正在审核" in text for text in texts))
        self.assertFalse(any("https://" in text for text in texts))
        self.assertFalse(
            any(isinstance(c, FakeImage) for chain in event.sent for c in chain.chain)
        )
        # 审核人已收到受控推送（本机图片，不发公网预览）。
        self.assertEqual(len(self.context.image_bytes), 1)
        self.assertEqual(self.context.messages[0][0], self.REVIEW_UMO)

        # 公开读取、下载、补领全部被门禁拦住。
        self.assertIsNone(
            await self.plugin._queue.result_for_link(task.task_id)
        )
        with self.assertRaises(ReviewPending):
            await self.plugin._queue.resolve_download(
                "OPENID-10001",
                task.task_id[:8],
                owner_scope=self.plugin._owner_scope(event),
            )

        claim = FakeEvent(
            "qq_official",
            "OPENID-10001",
            f"/生图领取 {task.task_id}",
        )
        yielded = [item async for item in self.plugin.image_review_claim(claim)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("审核通过后才能领取", yielded[0].text)
        self.assertEqual(claim.image_bytes, [])

        listed = FakeEvent("qq_official", "OPENID-10001", "/生图列表")
        yielded = [item async for item in self.plugin.image_list(listed)]
        self.assertIn("审核中", yielded[0].text)

    async def test_approve_delivers_once_and_blocks_duplicate_claim(self) -> None:
        self._enable_review()
        qq_api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=qq_api,
            qq_group=False,
        )
        with mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_task_ack",
            mock.AsyncMock(return_value=False),
        ):
            result_path = await self._run_command_and_complete(event)
        task = self._task()
        self.assertEqual(event.image_bytes, [])

        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id[:8]} approve",
        )
        yielded = [
            item async for item in self.plugin.image_review_decide(reviewer)
        ]
        self.assertIn("已通过", yielded[0].text)
        await self._drain_deliveries()

        task = self.plugin._queue._tasks[task.task_id]
        self.assertEqual(task.review_state, REVIEW_APPROVED)
        self.assertEqual(task.delivery_state, "delivered")
        self.assertEqual(len(event.uploads), 1)
        self.assertEqual(len(qq_api.calls), 1)
        self.assertEqual(qq_api.calls[0]["msg_type"], 7)
        self.assertFalse(result_path.exists())

        # 重复通过不会再发一次，也不会让结果重新出现。
        again = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id[:8]} approve",
        )
        yielded = [item async for item in self.plugin.image_review_decide(again)]
        self.assertIn("已经通过", yielded[0].text)
        self.assertEqual(len(event.uploads), 1)
        self.assertEqual(len(qq_api.calls), 1)

        claim = FakeEvent(
            "qq_official",
            "OPENID-10001",
            f"/生图领取 {task.task_id}",
        )
        yielded = [item async for item in self.plugin.image_review_claim(claim)]
        self.assertIn("已经发送", yielded[0].text)
        self.assertEqual(claim.image_bytes, [])

    async def test_reject_releases_image_and_notifies_original(self) -> None:
        self._enable_review()
        event = FakeEvent("qq_official", "OPENID-10001")
        result_path = await self._run_command_and_complete(event)
        task = self._task()

        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id} reject",
        )
        yielded = [
            item async for item in self.plugin.image_review_decide(reviewer)
        ]
        self.assertIn("已驳回", yielded[0].text)
        await self._drain_deliveries()

        task = self.plugin._queue._tasks[task.task_id]
        self.assertEqual(task.review_state, REVIEW_REJECTED)
        self.assertIsNone(task.result_path)
        self.assertFalse(result_path.exists())
        texts = self._texts(event)
        self.assertTrue(any("未通过审核" in text for text in texts))
        self.assertEqual(event.image_bytes, [])

        listed = FakeEvent("qq_official", "OPENID-10001", "/生图列表")
        yielded = [item async for item in self.plugin.image_list(listed)]
        self.assertIn("已驳回", yielded[0].text)

        claim = FakeEvent(
            "qq_official",
            "OPENID-10001",
            f"/生图领取 {task.task_id}",
        )
        yielded = [item async for item in self.plugin.image_review_claim(claim)]
        self.assertIn("已被驳回", yielded[0].text)
        self.assertEqual(claim.image_bytes, [])

        download = FakeEvent(
            "qq_official",
            "OPENID-10001",
            f"/生图下载 {task.task_id}",
        )
        self.plugin._public_links = PublicLinkSigner(
            "https://bot.example.com/comfy-bridge", secret=b"r" * 32
        )
        yielded = [item async for item in self.plugin.image_download(download)]
        self.assertIn("已被驳回", yielded[0].text)

    async def test_admin_bypass_uses_is_admin_not_whitelist(self) -> None:
        self._enable_review()
        admin = FakeEvent("qq_official", "OPENID-10001")
        admin.is_admin = lambda: True
        await self._run_command_and_complete(admin)
        admin_task = self._task()
        self.assertFalse(admin_task.needs_review)
        self.assertEqual(admin.image_bytes, [PNG])
        self.assertEqual(self.context.messages, [])

        # 同一白名单用户但不是管理员：仍然必须审核。
        self.plugin._queue._tasks.clear()
        normal = FakeEvent("qq_official", "OPENID-10001")
        normal.is_admin = lambda: False
        await self._run_command_and_complete(normal)
        normal_task = self._task()
        self.assertTrue(normal_task.needs_review)
        self.assertEqual(normal_task.review_state, REVIEW_PENDING)
        self.assertEqual(normal.image_bytes, [])

    async def test_invalid_review_config_fails_closed_without_task(self) -> None:
        self._enable_review(target="qq_official:GroupMessage:GROUP")
        event = FakeEvent("qq_official", "OPENID-10001")
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("审核私聊目标配置无效", yielded[0].text)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

        # AI 入口同样在入队前 fail closed。
        self.plugin._ai_image_enabled = True
        result = await self.plugin.comfy_bridge_generate_image(
            FakeEvent("qq_official", "OPENID-10001", "帮我画一只猫"),
            prompt="a cat",
        )
        self.assertIn("审核私聊目标配置无效", result)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

    async def test_non_reviewer_and_non_private_events_are_denied(self) -> None:
        self._enable_review()
        event = FakeEvent("qq_official", "OPENID-10001")
        await self._run_command_and_complete(event)
        task = self._task()

        other = FakeEvent(
            "qq_official", "OPENID-OTHER", "/生图待审"
        )
        yielded = [
            item async for item in self.plugin.image_review_pending(other)
        ]
        self.assertIn("不是当前配置的审核私聊收件人", yielded[0].text)

        admin_other = FakeEvent(
            "qq_official",
            "OPENID-OTHER",
            f"/生图审核 {task.task_id} approve",
        )
        admin_other.is_admin = lambda: True
        yielded = [
            item async for item in self.plugin.image_review_decide(admin_other)
        ]
        self.assertIn("不是当前配置的审核私聊收件人", yielded[0].text)
        self.assertEqual(event.image_bytes, [])

        group = FakeEvent(
            "qq_official", "REVIEWER-OPENID", "/生图待审"
        )
        group.is_private_chat = lambda: False
        yielded = [item async for item in self.plugin.image_review_pending(group)]
        self.assertIn("只能在配置的审核私聊中使用", yielded[0].text)

    async def test_ai_entry_records_review_and_admin_bypass(self) -> None:
        self._enable_review()
        self.plugin._ai_image_enabled = True
        await self._register_worker()

        normal = FakeEvent("qq_official", "OPENID-10001", "帮我画一只猫")
        result = await self.plugin.comfy_bridge_generate_image(
            normal, prompt="a cat"
        )
        self.assertIn("已排队", result)
        task = self._task()
        self.assertTrue(task.needs_review)
        self.assertEqual(task.review_state, "")
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        payload = self.tmp_path / "ai-review.png"
        payload.write_bytes(PNG)
        await self.plugin._queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-test",
            payload,
            len(PNG),
            "image/png",
        )
        self.assertEqual(
            self.plugin._queue._tasks[task.task_id].review_state,
            REVIEW_PENDING,
        )

        admin = FakeEvent("qq_official", "OPENID-10001", "帮我画一只猫")
        admin.is_admin = lambda: True
        await self.plugin.comfy_bridge_generate_image(admin, prompt="a dog")
        tasks = list(self.plugin._queue._tasks.values())
        self.assertEqual(len(tasks), 2)
        self.assertFalse(tasks[1].needs_review)

    async def test_reviewer_push_failure_keeps_pending_and_owner_hint(
        self,
    ) -> None:
        self._enable_review()
        original = self.context.send_message

        async def fail_reviewer(umo, chain):
            if umo == self.REVIEW_UMO:
                raise RuntimeError("proactive push blocked")
            return await original(umo, chain)

        event = FakeEvent("qq_official", "OPENID-10001")
        with mock.patch.object(
            self.context, "send_message", new=fail_reviewer
        ):
            result_path = await self._run_command_and_complete(event)

        task = self._task()
        self.assertEqual(task.review_state, REVIEW_PENDING)
        self.assertTrue(result_path.exists())
        self.assertEqual(event.image_bytes, [])
        texts = self._texts(event)
        self.assertTrue(any("正在审核" in text for text in texts))
        self.assertTrue(any("审核通知暂时不可用" in text for text in texts))

    async def test_approved_auto_delivery_failure_allows_same_umo_claim(
        self,
    ) -> None:
        self._enable_review(target="aiocqhttp:FriendMessage:REVIEWER")
        event = FakeEvent("aiocqhttp", "10001")
        result_path = await self._run_command_and_complete(event)
        task = self._task()
        self.assertEqual(event.image_bytes, [])

        async def fail_delivery(*args, **kwargs) -> bool:
            return False

        reviewer = FakeEvent(
            "aiocqhttp",
            "REVIEWER",
            f"/生图审核 {task.task_id} approve",
        )
        with mock.patch.object(
            self.plugin, "_deliver_done_result", new=fail_delivery
        ):
            yielded = [
                item async for item in self.plugin.image_review_decide(reviewer)
            ]
            await self._drain_deliveries()
        self.assertIn("已通过", yielded[0].text)

        task = self.plugin._queue._tasks[task.task_id]
        self.assertEqual(task.delivery_state, "failed")
        self.assertTrue(result_path.exists())
        self.assertTrue(
            any(
                "补领" in text
                for umo, chain in self.context.messages
                if umo == "aiocqhttp:FriendMessage:10001"
                for component in chain.chain
                if isinstance(component, FakePlain)
                for text in [component.text]
            )
        )

        self.context.messages.clear()
        self.context.image_bytes.clear()
        claim = FakeEvent(
            "aiocqhttp",
            "10001",
            f"/生图领取 {task.task_id}",
        )
        yielded = [item async for item in self.plugin.image_review_claim(claim)]
        self.assertEqual(yielded, [])
        self.assertEqual(
            self.context.messages[-1][0], "aiocqhttp:FriendMessage:10001"
        )
        self.assertEqual(self.context.image_bytes, [PNG])
        self.assertEqual(
            self.plugin._queue._tasks[task.task_id].delivery_state, "delivered"
        )
        self.assertFalse(result_path.exists())

    async def test_cancel_during_approved_delivery_marks_failed_not_delivered(
        self,
    ) -> None:
        self._enable_review(target="aiocqhttp:FriendMessage:REVIEWER")
        event = FakeEvent("aiocqhttp", "10001")
        await self._run_command_and_complete(event)
        task = self._task()

        started = asyncio.Event()
        release = asyncio.Event()

        async def blocked_delivery(*args, **kwargs) -> bool:
            started.set()
            await release.wait()
            return True

        reviewer = FakeEvent(
            "aiocqhttp",
            "REVIEWER",
            f"/生图审核 {task.task_id} approve",
        )
        with mock.patch.object(
            self.plugin, "_deliver_done_result", new=blocked_delivery
        ):
            yielded = [
                item async for item in self.plugin.image_review_decide(reviewer)
            ]
            self.assertIn("已通过", yielded[0].text)
            await asyncio.wait_for(started.wait(), 2)
            running = [
                item
                for item in self.plugin._delivery_tasks
                if getattr(item, "_comfy_review_delivery", False)
            ]
            self.assertEqual(len(running), 1)
            running[0].cancel()
            await asyncio.gather(running[0], return_exceptions=True)

        task = self.plugin._queue._tasks[task.task_id]
        self.assertEqual(task.delivery_state, "failed")
        self.assertEqual(event.image_bytes, [])
        release.set()

        self.context.messages.clear()
        self.context.image_bytes.clear()
        claim = FakeEvent(
            "aiocqhttp",
            "10001",
            f"/生图领取 {task.task_id}",
        )
        yielded = [item async for item in self.plugin.image_review_claim(claim)]
        self.assertEqual(yielded, [])
        self.assertEqual(self.context.image_bytes, [PNG])

    async def test_reviewer_list_then_pull_one_item_card_from_real_event(
        self,
    ) -> None:
        self._enable_review()
        payload = _real_png(640, 480)
        event = FakeEvent("qq_official", "OPENID-10001")
        await self._run_command_and_complete(event, payload=payload)
        task = self._task()

        qq_api = FakeQQAPI()
        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            "/生图待审",
            qq_api=qq_api,
            qq_group=False,
        )
        yielded = [
            item async for item in self.plugin.image_review_pending(reviewer)
        ]
        self.assertEqual(len(yielded), 1)
        self.assertIn("逐条获取照片", yielded[0].text)
        self.assertIn(task.task_id[:8], yielded[0].text)
        self.assertFalse(reviewer.stopped)
        self.assertEqual(qq_api.calls, [])

        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图待审 {task.task_id[:8]}",
            qq_api=qq_api,
            qq_group=False,
        )
        yielded = [
            item async for item in self.plugin.image_review_pending(reviewer)
        ]
        self.assertEqual(yielded, [])
        self.assertTrue(reviewer.stopped)
        self.assertEqual(len(qq_api.calls), 1)
        call = qq_api.calls[0]
        self.assertEqual(call["msg_type"], 2)
        self.assertEqual(call["msg_id"], "MSG-QQ-1")
        self.assertIs(call["force_verify_image_resource"], True)
        content = call["markdown"]["content"]
        self.assertIn("qqbot-media://image/v1/", content)
        self.assertNotIn("https://", content)
        buttons = [
            button
            for row in call["keyboard"]["content"]["rows"]
            for button in row["buttons"]
        ]
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["✅ 通过", "🚫 驳回"],
        )
        # 驳回必须是红色样式（QQ render_data.style=3 白底红字），通过是蓝底白字。
        self.assertEqual(
            [button["render_data"]["style"] for button in buttons], [4, 3]
        )
        self.assertIn(task.task_id, buttons[0]["action"]["data"])
        self.assertIn("approve", buttons[0]["action"]["data"])
        self.assertIn("reject", buttons[1]["action"]["data"])
        self.assertTrue(
            any(
                item["path"] == media.DELETE_PATH
                for item in qq_api.http_calls
            )
        )

    async def test_proactive_review_card_uses_reviewer_account_not_origin(
        self,
    ) -> None:
        self._enable_review()
        reviewer_api = FakeQQAPI()
        inst = SimpleNamespace(
            meta=lambda: SimpleNamespace(
                id="qq_official", name="qq_official"
            ),
            client=SimpleNamespace(api=reviewer_api),
        )
        self.context.platform_manager = SimpleNamespace(
            platform_insts=[inst]
        )
        event = FakeEvent("qq_official", "OPENID-10001")
        payload = _real_png(500, 300)
        result_path = await self._run_command_and_complete(
            event, payload=payload
        )
        task = self._task()

        self.assertEqual(len(reviewer_api.calls), 1)
        call = reviewer_api.calls[0]
        self.assertEqual(call["msg_type"], 2)
        self.assertNotIn("msg_id", call)
        self.assertIs(call["force_verify_image_resource"], True)
        content = call["markdown"]["content"]
        self.assertIn("待审图片", content)
        self.assertIn("qqbot-media://image/v1/", content)
        self.assertNotIn("https://", content)
        buttons = [
            button
            for row in call["keyboard"]["content"]["rows"]
            for button in row["buttons"]
        ]
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["✅ 通过", "🚫 驳回"],
        )
        self.assertEqual(
            [button["render_data"]["style"] for button in buttons], [4, 3]
        )
        self.assertIn(task.task_id, buttons[0]["action"]["data"])
        self.assertTrue(result_path.exists())
        self.assertEqual(event.image_bytes, [])
        self.assertTrue(
            any(
                item["path"] == media.DELETE_PATH
                for item in reviewer_api.http_calls
            )
        )

    async def test_proactive_card_requires_exact_instance_id_and_platform_name(
        self,
    ) -> None:
        self._enable_review()
        wrong_id_api = FakeQQAPI()
        wrong_name_api = FakeQQAPI()
        insts = [
            SimpleNamespace(
                meta=lambda: SimpleNamespace(
                    id="OtherQQ", name="qq_official"
                ),
                client=SimpleNamespace(api=wrong_id_api),
            ),
            SimpleNamespace(
                meta=lambda: SimpleNamespace(
                    id="qq_official", name="aiocqhttp"
                ),
                client=SimpleNamespace(api=wrong_name_api),
            ),
        ]
        self.context.platform_manager = SimpleNamespace(
            platform_insts=insts
        )
        event = FakeEvent("qq_official", "OPENID-10001")
        await self._run_command_and_complete(event, payload=_real_png())

        self.assertEqual(wrong_id_api.calls, [])
        self.assertEqual(wrong_name_api.calls, [])
        # 精确匹配失败后仍走已有的受控照片兜底。
        self.assertEqual(len(self.context.image_bytes), 1)
        self.assertEqual(self.context.messages[-1][0], self.REVIEW_UMO)

    async def test_reviewer_waits_only_during_origin_notice_await(self) -> None:
        self._enable_review()
        origin_started = asyncio.Event()
        origin_release = asyncio.Event()

        async def blocked_origin(target, chain) -> bool:
            origin_started.set()
            await origin_release.wait()
            return True

        async def no_card(*args, **kwargs) -> bool:
            return False

        async def no_fallback(*args, **kwargs) -> bool:
            return False

        event = FakeEvent("qq_official", "OPENID-10001")
        await self._register_worker()
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)
        task = self._task()
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        result_path = self.tmp_path / "review-origin-race.png"
        result_path.write_bytes(PNG)
        await self.plugin._queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-test",
            result_path,
            len(PNG),
            "image/png",
        )
        delivery = list(self.plugin._delivery_tasks)
        self.assertEqual(len(delivery), 1)

        with mock.patch.object(
            self.plugin, "_send_chain", new=blocked_origin
        ), mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_review_card_proactive",
            new=no_card,
        ), mock.patch.object(
            self.plugin._review_flow, "_send_reviewer", new=no_fallback
        ):
            await asyncio.wait_for(origin_started.wait(), 2)
            self.assertFalse(task.review_notice_ready)

            reviewer = FakeEvent(
                "qq_official", "REVIEWER-OPENID", "/生图待审"
            )
            listed = [
                item
                async for item in self.plugin.image_review_pending(reviewer)
            ]
            self.assertIn("正在通知原会话", listed[0].text)

            decided = FakeEvent(
                "qq_official",
                "REVIEWER-OPENID",
                f"/生图审核 {task.task_id} approve",
            )
            attempted = [
                item
                async for item in self.plugin.image_review_decide(decided)
            ]
            self.assertIn("正在通知原会话", attempted[0].text)
            self.assertEqual(
                self.plugin._queue._tasks[task.task_id].review_state,
                REVIEW_PENDING,
            )
            origin_release.set()
            await asyncio.gather(*delivery, return_exceptions=True)

        self.assertTrue(
            self.plugin._queue._tasks[task.task_id].review_notice_ready
        )

    async def test_reviewer_can_pull_and_decide_while_card_hangs(self) -> None:
        self._enable_review()
        card_started = asyncio.Event()
        card_release = asyncio.Event()

        async def blocked_card(*args, **kwargs) -> bool:
            card_started.set()
            await card_release.wait()
            return False

        async def no_fallback(*args, **kwargs) -> bool:
            return False

        async def no_result_delivery(*args, **kwargs) -> bool:
            return False

        payload = _real_png(700, 500)
        event = FakeEvent("qq_official", "OPENID-10001")
        await self._register_worker()
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertEqual(len(yielded), 1)
        task = self._task()
        claim = await self.plugin._queue.claim("worker-test", 0)
        assert claim is not None
        result_path = self.tmp_path / "review-card-hang.png"
        result_path.write_bytes(payload)
        await self.plugin._queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-test",
            result_path,
            len(payload),
            "image/png",
        )
        delivery = list(self.plugin._delivery_tasks)
        self.assertEqual(len(delivery), 1)

        with mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_review_card_proactive",
            new=blocked_card,
        ), mock.patch.object(
            self.plugin._review_flow, "_send_reviewer", new=no_fallback
        ), mock.patch.object(
            self.plugin, "_deliver_done_result", new=no_result_delivery
        ):
            await asyncio.wait_for(card_started.wait(), 2)
            # 原会话通知 await 已结束；主动审核卡仍悬挂，但审核门禁必须已放开。
            self.assertTrue(
                self.plugin._queue._tasks[task.task_id].review_notice_ready
            )

            qq_api = FakeQQAPI()
            reviewer = FakeEvent(
                "qq_official",
                "REVIEWER-OPENID",
                f"/生图待审 {task.task_id}",
                qq_api=qq_api,
                qq_group=False,
            )
            pulled = [
                item
                async for item in self.plugin.image_review_pending(reviewer)
            ]
            self.assertEqual(pulled, [])
            self.assertTrue(reviewer.stopped)
            self.assertEqual(len(qq_api.calls), 1)

            decided = FakeEvent(
                "qq_official",
                "REVIEWER-OPENID",
                f"/生图审核 {task.task_id} approve",
            )
            approved = [
                item
                async for item in self.plugin.image_review_decide(decided)
            ]
            self.assertIn("已通过", approved[0].text)
            self.assertEqual(
                self.plugin._queue._tasks[task.task_id].review_state,
                REVIEW_APPROVED,
            )
            card_release.set()
            await asyncio.gather(*delivery, return_exceptions=True)
            await self._drain_deliveries()

    async def test_review_qq_native_delivery_success_locks_claim(self) -> None:
        self._enable_review()
        qq_api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=qq_api,
            qq_group=False,
        )
        with mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_task_ack",
            mock.AsyncMock(return_value=False),
        ):
            result_path = await self._run_command_and_complete(
                event, payload=_real_png()
            )
        task = self._task()

        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id} approve",
        )
        yielded = [
            item async for item in self.plugin.image_review_decide(reviewer)
        ]
        self.assertIn("已通过", yielded[0].text)
        await self._drain_deliveries()

        task = self.plugin._queue._tasks[task.task_id]
        self.assertEqual(task.delivery_state, "delivered")
        self.assertFalse(result_path.exists())
        self.assertEqual(len(event.uploads), 1)
        self.assertEqual(len(qq_api.calls), 1)
        payload = qq_api.calls[0]
        self.assertEqual(payload["msg_type"], 7)
        self.assertEqual(payload["msg_id"], "MSG-QQ-1")
        self.assertEqual(payload["media"], {"file_info": "FILE-INFO-TEST"})
        self.assertIsInstance(payload["msg_seq"], int)

        claim = FakeEvent(
            "qq_official",
            "OPENID-10001",
            f"/生图领取 {task.task_id}",
            qq_api=FakeQQAPI(),
            qq_group=False,
        )
        claimed = [
            item async for item in self.plugin.image_review_claim(claim)
        ]
        self.assertIn("已经发送", claimed[0].text)
        self.assertEqual(claim.uploads, [])

    async def test_review_qq_group_native_delivery_uses_group_target(self) -> None:
        self._enable_review()
        qq_api = FakeQQAPI()
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=qq_api,
            qq_group=True,
        )
        with mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_task_ack",
            mock.AsyncMock(return_value=False),
        ):
            await self._run_command_and_complete(event, payload=_real_png())
        task = self._task()

        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id} approve",
        )
        yielded = [
            item async for item in self.plugin.image_review_decide(reviewer)
        ]
        self.assertIn("已通过", yielded[0].text)
        await self._drain_deliveries()

        self.assertEqual(len(event.uploads), 1)
        self.assertEqual(
            event.uploads[0][2], {"group_openid": "GROUP-OPENID-1"}
        )
        self.assertEqual(len(qq_api.calls), 1)
        self.assertEqual(qq_api.calls[0]["msg_type"], 7)
        self.assertEqual(qq_api.calls[0]["msg_id"], "MSG-QQ-1")
        self.assertTrue(
            any(
                item["path"] == media.GROUP_MESSAGE_PATH
                for item in qq_api.http_calls
            )
        )

    async def test_review_qq_no_receipt_keeps_claim_and_new_event_wins(
        self,
    ) -> None:
        self._enable_review()
        auto_api = FakeQQAPI(no_media_receipt=True)
        event = FakeEvent(
            "qq_official",
            "OPENID-10001",
            qq_api=auto_api,
            qq_group=False,
        )
        with mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_task_ack",
            mock.AsyncMock(return_value=False),
        ):
            result_path = await self._run_command_and_complete(
                event, payload=_real_png()
            )
        task = self._task()

        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id} approve",
        )
        yielded = [
            item async for item in self.plugin.image_review_decide(reviewer)
        ]
        self.assertIn("已通过", yielded[0].text)
        await self._drain_deliveries()

        task = self.plugin._queue._tasks[task.task_id]
        self.assertEqual(task.delivery_state, "failed")
        self.assertTrue(result_path.exists())
        self.assertEqual(len(event.uploads), 1)
        self.assertEqual(len(auto_api.calls), 1)
        self.assertIn("补领", self._texts(event)[-1])

        claim_api = FakeQQAPI()
        claim = FakeEvent(
            "qq_official",
            "OPENID-10001",
            f"/生图领取 {task.task_id}",
            qq_api=claim_api,
            qq_group=False,
        )
        claimed = [
            item async for item in self.plugin.image_review_claim(claim)
        ]
        self.assertEqual(claimed, [])
        self.assertTrue(claim.stopped)
        self.assertEqual(len(claim.uploads), 1)
        self.assertEqual(len(claim_api.calls), 1)
        self.assertEqual(claim_api.calls[0]["msg_type"], 7)
        self.assertEqual(
            claim_api.calls[0]["media"], {"file_info": "FILE-INFO-TEST"}
        )
        self.assertEqual(claim_api.calls[0]["msg_id"], "MSG-QQ-1")
        self.assertEqual(
            self.plugin._queue._tasks[task.task_id].delivery_state,
            "delivered",
        )
        self.assertFalse(result_path.exists())

        again = FakeEvent(
            "qq_official",
            "OPENID-10001",
            f"/生图领取 {task.task_id}",
            qq_api=FakeQQAPI(),
            qq_group=False,
        )
        repeated = [
            item async for item in self.plugin.image_review_claim(again)
        ]
        self.assertIn("已经发送", repeated[0].text)
        self.assertEqual(again.uploads, [])

    async def test_claim_short_id_ignores_other_session_prefix_conflicts(
        self,
    ) -> None:
        self._enable_review(target="aiocqhttp:FriendMessage:REVIEWER")
        from astrbot_plugin_comfy_bridge.comfy_bridge_queue import Task

        prefix = "abcdef12"
        result_path = self.tmp_path / "claim-owner.png"
        result_path.write_bytes(PNG)
        owner = Task(
            task_id=prefix + "a" * 24,
            prompt="owner",
            user_id="10001",
            created_at=0.0,
            created_wall=time.time(),
            expires_at=999999.0,
            status="done",
            completed_wall=time.time(),
            result_path=result_path,
            result_bytes=len(PNG),
            result_mime="image/png",
            needs_review=True,
            review_state=REVIEW_APPROVED,
            review_notice_ready=True,
            origin_umo="aiocqhttp:FriendMessage:10001",
            owner_scope="aiocqhttp:account-a",
        )
        other = Task(
            task_id=prefix + "b" * 24,
            prompt="other",
            user_id="10002",
            created_at=0.0,
            created_wall=time.time(),
            expires_at=999999.0,
            status="done",
            completed_wall=time.time(),
            result_path=result_path,
            result_bytes=len(PNG),
            result_mime="image/png",
            needs_review=True,
            review_state=REVIEW_PENDING,
            review_notice_ready=True,
            origin_umo="aiocqhttp:FriendMessage:10002",
            owner_scope="aiocqhttp:account-b",
        )
        self.plugin._queue._tasks[owner.task_id] = owner
        self.plugin._queue._tasks[other.task_id] = other

        claim = FakeEvent(
            "aiocqhttp",
            "10001",
            f"/生图领取 {prefix}",
            platform_id="account-a",
        )
        yielded = [item async for item in self.plugin.image_review_claim(claim)]
        self.assertEqual(yielded, [])
        self.assertEqual(self.context.image_bytes, [PNG])

        # 跨 UMO（同账号）也不允许用短 ID 命中 owner 任务。
        stranger = FakeEvent(
            "aiocqhttp",
            "10002",
            f"/生图领取 {prefix}",
            platform_id="account-a",
        )
        self.plugin._whitelist.add("10002")
        yielded = [item async for item in self.plugin.image_review_claim(stranger)]
        self.assertIn("任务不存在", yielded[0].text)

    async def test_desktop_only_mode_sends_no_qq_review_and_delivers_origin(
        self,
    ) -> None:
        self._enable_desktop_only()
        event = FakeEvent("aiocqhttp", "10001")
        with mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_task_ack",
            mock.AsyncMock(return_value=False),
        ):
            result_path = await self._run_command_and_complete(event)
        task = self._task()
        self.assertTrue(task.needs_review)
        self.assertEqual(task.review_state, REVIEW_PENDING)
        self.assertEqual(task.review_umo, "")
        # 原会话只收到“正在审核”文字；没有审核人推送或 QQ 审核窗口。
        self.assertTrue(
            any("正在审核" in text for text in self._context_texts())
        )
        self.assertFalse(
            any(umo == self.REVIEW_UMO for umo, _chain in self.context.messages)
        )
        self.assertEqual(event.image_bytes, [])
        self.assertEqual(self.context.image_bytes, [])

        # 待审期间原用户不能用 /生图领取，也拿不到图片。
        claim = FakeEvent(
            "aiocqhttp", "10001", f"/生图领取 {task.task_id}"
        )
        yielded = [item async for item in self.plugin.image_review_claim(claim)]
        self.assertIn("正在审核", yielded[0].text)
        self.assertEqual(self.context.image_bytes, [])

        # 包括管理员和已知审核人在内，QQ 都不提供取图/决定。
        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图待审 {task.task_id}",
        )
        denied = [
            item async for item in self.plugin.image_review_pending(reviewer)
        ]
        self.assertIn("仅软件审核模式", denied[0].text)
        admin = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id} approve",
        )
        admin.is_admin = lambda: True
        denied = [item async for item in self.plugin.image_review_decide(admin)]
        self.assertIn("仅软件审核模式", denied[0].text)

        # 桌面端通过后自动发回原会话，而不是只改状态。
        outcome = await self.plugin._review_flow.decide_and_deliver(
            task.task_id, "approve", reviewer_id="desktop"
        )
        self.assertTrue(outcome.changed)
        self.assertEqual(outcome.review_state, REVIEW_APPROVED)
        await self._drain_deliveries()
        self.assertEqual(self.context.image_bytes, [PNG])
        self.assertEqual(
            self.plugin._queue._tasks[task.task_id].delivery_state, "delivered"
        )

    async def test_desktop_only_invalid_key_fails_closed_but_admin_bypasses(
        self,
    ) -> None:
        self._enable_desktop_only(key="short")
        event = FakeEvent("aiocqhttp", "10001")
        yielded = [item async for item in self.plugin.generate_image(event)]
        self.assertIn("独立审核密钥未配置或无效", yielded[0].text)
        self.assertEqual(list(self.plugin._queue._tasks.values()), [])

        # 管理员仍按现有 is_admin() 逻辑免审，不受审核密钥配置影响。
        await self._register_worker()
        admin = FakeEvent("aiocqhttp", "10001")
        admin.is_admin = lambda: True
        with mock.patch.object(
            bridge_main.comfy_bridge_menu,
            "send_task_ack",
            mock.AsyncMock(return_value=False),
        ):
            yielded = [item async for item in self.plugin.generate_image(admin)]
        self.assertEqual(len(yielded), 1)
        self.assertIn("已受理", yielded[0].text)
        self.assertFalse(self._task().needs_review)

    async def test_hybrid_desktop_key_without_qq_target_skips_qq_push(
        self,
    ) -> None:
        config = parse_review_config(
            True, "", "", review_key=self.REVIEW_KEY
        )
        self.plugin._review_config = config
        self.plugin._review_enabled = config.enabled
        self.plugin._review_target_umo = config.target_umo
        event = FakeEvent("aiocqhttp", "10001")
        await self._run_command_and_complete(event)
        task = self._task()
        self.assertTrue(task.needs_review)
        self.assertEqual(task.review_umo, "")
        self.assertFalse(
            any(umo == self.REVIEW_UMO for umo, _chain in self.context.messages)
        )
        # 队列 readiness 完成后桌面列表可见；通过后仍自动回原会话。
        items = await self.plugin._desktop_review.list_pending()
        self.assertEqual([item.task_id for item in items], [task.task_id])
        outcome = await self.plugin._review_flow.decide_and_deliver(
            task.task_id, "approve", reviewer_id="desktop"
        )
        self.assertTrue(outcome.changed)
        await self._drain_deliveries()
        self.assertEqual(self.context.image_bytes, [PNG])

    async def test_hybrid_review_accepts_either_channel_and_no_key_is_qq_only(
        self,
    ) -> None:
        qq_only = parse_review_config(True, self.REVIEW_UMO, "")
        self.assertTrue(qq_only.ready)
        self.assertTrue(qq_only.qq_ready)
        self.assertFalse(qq_only.desktop_ready)

        desktop_only_channel = parse_review_config(
            True, "", "", review_key=self.REVIEW_KEY
        )
        self.assertTrue(desktop_only_channel.ready)
        self.assertFalse(desktop_only_channel.qq_ready)
        self.assertTrue(desktop_only_channel.desktop_ready)
        # 配置对象即使被调试输出也不应带完整审核密钥。
        self.assertNotIn(self.REVIEW_KEY, repr(desktop_only_channel))

        # 混合模式下审核密钥与工作器 bearer 相同：不能作为审核凭证；若 QQ
        # 目标有效仍保持升级兼容，只保留 QQ 审核链路。
        collision = parse_review_config(
            True,
            self.REVIEW_UMO,
            "",
            review_key="same-token-value-0123456789",
            worker_token="same-token-value-0123456789",
        )
        self.assertTrue(collision.ready)
        self.assertTrue(collision.qq_ready)
        self.assertFalse(collision.desktop_ready)
        self.assertTrue(collision.key_error)

        software_collision = parse_review_config(
            True,
            "",
            "",
            desktop_review_only=True,
            review_key="same-token-value-0123456789",
            worker_token="same-token-value-0123456789",
        )
        self.assertFalse(software_collision.ready)
        self.assertTrue(software_collision.error)

    async def test_qq_and_desktop_decisions_are_shared_and_race_once(
        self,
    ) -> None:
        self._enable_review()
        event = FakeEvent("aiocqhttp", "10001")
        await self._run_command_and_complete(event)
        task = self._task()

        reviewer = FakeEvent(
            "qq_official",
            "REVIEWER-OPENID",
            f"/生图审核 {task.task_id} approve",
            platform_id="",
        )
        qq_result, desktop_result = await asyncio.gather(
            self._collect(self.plugin.image_review_decide(reviewer)),
            self.plugin._review_flow.decide_and_deliver(
                task.task_id, "approve", reviewer_id="desktop"
            ),
        )
        messages = [qq_result[0].text, desktop_result.message]
        changed_messages = [text for text in messages if text.startswith("已通过")]
        self.assertEqual(
            len(changed_messages),
            1,
            f"exactly one decision should win: {messages!r}",
        )
        self.assertEqual(
            self.plugin._queue._tasks[task.task_id].review_state,
            REVIEW_APPROVED,
        )
        await self._drain_deliveries()

    async def test_desktop_approve_failure_keeps_claim_path(self) -> None:
        self._enable_desktop_only()
        event = FakeEvent("aiocqhttp", "10001")
        result_path = await self._run_command_and_complete(event)
        task = self._task()
        with mock.patch.object(
            self.plugin,
            "_deliver_done_result",
            mock.AsyncMock(return_value=False),
        ):
            outcome = await self.plugin._review_flow.decide_and_deliver(
                task.task_id, "approve", reviewer_id="desktop"
            )
            self.assertTrue(outcome.changed)
            await self._drain_deliveries()

        self.assertEqual(
            self.plugin._queue._tasks[task.task_id].delivery_state, "failed"
        )
        self.assertTrue(result_path.exists())
        self.assertTrue(
            any("补领" in text for text in self._context_texts())
        )

        claim = FakeEvent(
            "aiocqhttp", "10001", f"/生图领取 {task.task_id}"
        )
        claimed = [
            item async for item in self.plugin.image_review_claim(claim)
        ]
        self.assertEqual(claimed, [])
        self.assertEqual(self.context.image_bytes, [PNG])
        self.assertEqual(
            self.plugin._queue._tasks[task.task_id].delivery_state, "delivered"
        )

    @staticmethod
    async def _collect(iterator):
        return [item async for item in iterator]


if __name__ == "__main__":
    unittest.main()
