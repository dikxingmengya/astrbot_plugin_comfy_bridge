"""审核展示信息（生成人 / 会话）与审核按钮样式的纯函数测试。

依赖 ``test_comfy_bridge_main`` 里已装好的 astrbot stub：本文件只测文本与键盘结构，
不需要真实事件或网络。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_DIR = PLUGIN_DIR.parent
TESTS_DIR = Path(__file__).resolve().parent
for _path in (str(WORKSPACE_DIR), str(PLUGIN_DIR), str(TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import test_comfy_bridge_main as base  # noqa: E402  （安装 astrbot stub）

from astrbot_plugin_comfy_bridge import comfy_bridge_menu as menu  # noqa: E402
from astrbot_plugin_comfy_bridge import comfy_bridge_review as review  # noqa: E402

TASK_ID = "a" * 32


def _item(**overrides):
    base_fields = {
        "task_id": TASK_ID,
        "origin_platform": "aiocqhttp",
        "wait_seconds": 65.0,
        "result_path": "/tmp/x.png",
        "requester_id": "10001",
        "requester_name": "小明",
        "chat_type": "group",
        "group_id": "778899",
        "group_name": "测试群",
    }
    base_fields.update(overrides)
    return SimpleNamespace(**base_fields)


class ReviewSubjectTests(unittest.TestCase):
    def test_group_subject_shows_nickname_id_and_group(self) -> None:
        subject = review.build_review_subject(_item())
        lines = review.format_review_subject_lines(subject)
        self.assertEqual(
            lines,
            [
                "生成人：小明（QQ 号 10001）",
                "会话：群聊 测试群（群号 778899）",
            ],
        )
        self.assertIn(
            "生成人：小明（QQ 号 10001）",
            review.build_review_subject_text(subject),
        )

    def test_private_subject_has_no_group_fields(self) -> None:
        subject = review.build_review_subject(
            _item(chat_type="private", group_id="", group_name="")
        )
        self.assertFalse(subject.is_group)
        self.assertEqual(
            review.format_review_subject_lines(subject)[1], "会话：私聊"
        )

    def test_official_platform_uses_openid_labels(self) -> None:
        subject = review.build_review_subject(
            _item(
                origin_platform="qq_official",
                requester_id="OPENID-1",
                group_id="GROUP-OPENID",
                group_name="",
            )
        )
        self.assertTrue(subject.is_official)
        lines = review.format_review_subject_lines(subject)
        self.assertEqual(
            lines[0], "生成人：小明（OpenID OPENID-1）"
        )
        self.assertEqual(
            lines[1], "会话：群聊（群 OpenID GROUP-OPENID）"
        )

    def test_missing_name_or_group_name_degrades_gracefully(self) -> None:
        subject = review.build_review_subject(
            _item(requester_name="", group_name="")
        )
        lines = review.format_review_subject_lines(subject)
        self.assertEqual(lines[0], "生成人：未知昵称（QQ 号 10001）")
        self.assertEqual(lines[1], "会话：群聊（群号 778899）")

    def test_group_id_alone_infers_group_chat(self) -> None:
        subject = review.build_review_subject(_item(chat_type=""))
        self.assertEqual(subject.chat_type, "group")
        self.assertTrue(subject.is_group)

    def test_snapshot_object_and_dict_sources(self) -> None:
        snapshot = SimpleNamespace(
            user_id="20002",
            requester_name="小红",
            origin_platform="aiocqhttp",
            chat_type="group",
            origin_group_id="555",
            origin_group_name="二群",
        )
        subject = review.build_review_subject(snapshot)
        self.assertEqual(subject.requester_id, "20002")
        self.assertEqual(subject.group_id, "555")
        self.assertEqual(subject.group_name, "二群")

        from_dict = review.build_review_subject(
            {"requester_id": "30003", "group_id": "666"}
        )
        self.assertEqual(from_dict.requester_id, "30003")
        self.assertEqual(from_dict.group_id, "666")
        self.assertEqual(from_dict.chat_type, "group")

    def test_values_are_clipped_and_single_line(self) -> None:
        subject = review.build_review_subject(
            _item(
                requester_name="名\n" * 100,
                group_name="群" * 200,
                group_id="9" * 300,
            )
        )
        self.assertLessEqual(
            len(subject.requester_name), review.MAX_SUBJECT_NAME_CHARS
        )
        self.assertLessEqual(
            len(subject.group_name), review.MAX_SUBJECT_NAME_CHARS
        )
        self.assertLessEqual(len(subject.group_id), review.MAX_SUBJECT_ID_CHARS)
        for line in review.format_review_subject_lines(subject):
            self.assertNotIn("\n", line)


class ReviewCardTests(unittest.TestCase):
    def test_decision_keyboard_styles_approve_blue_reject_red(self) -> None:
        keyboard = menu.build_review_decision_keyboard(TASK_ID)
        buttons = [
            button
            for row in keyboard["content"]["rows"]
            for button in row["buttons"]
        ]
        self.assertEqual(
            [button["render_data"]["style"] for button in buttons],
            [menu.STYLE_PRIMARY, menu.STYLE_DANGER],
        )
        # 驳回是白底红字（3），不能退回默认灰/蓝样式。
        self.assertEqual(menu.STYLE_DANGER, 3)
        self.assertEqual(menu.STYLE_PRIMARY, 4)
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["✅ 通过", "🚫 驳回"],
        )
        self.assertIn("approve", buttons[0]["action"]["data"])
        self.assertIn("reject", buttons[1]["action"]["data"])
        self.assertTrue(buttons[0]["action"]["enter"])
        self.assertTrue(buttons[1]["action"]["enter"])
        for button in buttons:
            self.assertLessEqual(menu._units(button["render_data"]["label"]), 14)

    def test_card_content_includes_subject_and_escapes_markdown(self) -> None:
        subject_lines = review.format_review_subject_lines(
            review.build_review_subject(
                _item(requester_name="小*明*", group_name="a_b")
            )
        )
        content = menu.build_review_card_content(TASK_ID, subject_lines)
        self.assertIn("待审图片（任务 aaaaaaaa）", content)
        self.assertIn("生成人：小\\*明\\*", content)
        self.assertIn("会话：群聊 a\\_b", content)

    def test_card_content_without_subject_still_renders_title(self) -> None:
        content = menu.build_review_card_content(TASK_ID)
        self.assertEqual(content, "🛡️ 待审图片（任务 aaaaaaaa）")


class PendingListTests(unittest.TestCase):
    def test_list_shows_requester_and_group_per_item(self) -> None:
        text = review.build_pending_list_text(
            [_item(), _item(task_id="b" * 32, chat_type="private", group_id="", group_name="")]
        )
        self.assertIn("生图待审（2）", text)
        self.assertIn("生成人：小明（QQ 号 10001）", text)
        self.assertIn("会话：群聊 测试群（群号 778899）", text)
        self.assertIn("会话：私聊", text)
        self.assertNotIn("cat", text)

    def test_list_without_subject_fields_keeps_old_layout(self) -> None:
        bare = SimpleNamespace(
            task_id=TASK_ID,
            origin_platform="aiocqhttp",
            wait_seconds=5.0,
            result_path=None,
        )
        text = review.build_pending_list_text([bare])
        self.assertIn("[aaaaaaaa]", text)
        self.assertIn("生成人：未知昵称", text)
        self.assertIn("会话：私聊", text)

    def test_empty_list(self) -> None:
        self.assertIn("暂无待审图片", review.build_pending_list_text([]))


if __name__ == "__main__":
    unittest.main()
