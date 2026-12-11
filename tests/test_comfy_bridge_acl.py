"""群聊/账号授权（``comfy_bridge_acl``）与 ``/生图授权`` 指令的测试。

第一部分只测纯函数（不导入 astrbot）；第二部分复用
``test_comfy_bridge_main`` 里的 stub 环境，验证指令真的会写回配置并立刻影响
``_access_denied`` 的判定。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_DIR = PLUGIN_DIR.parent
TESTS_DIR = Path(__file__).resolve().parent
for _path in (str(WORKSPACE_DIR), str(PLUGIN_DIR), str(TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from astrbot_plugin_comfy_bridge import comfy_bridge_acl as acl  # noqa: E402

# 复用主测试里的 astrbot stub 与 FakeEvent/FakeContext，避免两套 stub 打架。
import test_comfy_bridge_main as base  # noqa: E402


# --------------------------------------------------------------------- 纯函数


class AccountRuleTests(unittest.TestCase):
    def test_empty_config_means_legacy_whitelist(self) -> None:
        for raw in (None, "", [], ()):
            rules = acl.parse_account_rules(raw)
            self.assertIsNone(rules.accounts)
            self.assertFalse(rules.configured)

    def test_per_account_whitelist_is_isolated(self) -> None:
        rules = acl.parse_account_rules(
            [
                {"platform_id": "aiocqhttp", "users": "10001\n10002"},
                {"platform_id": "napcat-2", "users": "20001,20002"},
            ]
        )
        self.assertTrue(rules.configured)
        self.assertEqual(
            rules.get("aiocqhttp").users, frozenset({"10001", "10002"})
        )
        self.assertEqual(
            rules.get("napcat-2").users, frozenset({"20001", "20002"})
        )
        self.assertIsNone(rules.get("unknown"))

    def test_invalid_disabled_duplicate_and_empty_entries_are_rejected(
        self,
    ) -> None:
        rules = acl.parse_account_rules(
            [
                {"platform_id": "", "users": "10001"},
                {"platform_id": "dup", "users": "10001"},
                {"platform_id": "dup", "users": "10002"},
                {"platform_id": "off", "enable": False, "users": "10003"},
                {"platform_id": "empty", "users": ""},
                "not-a-dict",
            ]
        )
        self.assertEqual(rules.accounts, {})
        joined = " ".join(rules.diagnostics)
        self.assertIn("缺少合法适配器 ID", joined)
        self.assertIn("重复", joined)
        self.assertIn("已禁用", joined)
        self.assertIn("缺少用户白名单", joined)
        # 诊断里绝不能出现用户标识。
        self.assertNotIn("10001", joined)
        self.assertNotIn("10002", joined)

    def test_non_list_config_fails_closed(self) -> None:
        rules = acl.parse_account_rules("10001")
        self.assertEqual(rules.accounts, {})
        self.assertTrue(rules.diagnostics)


class GroupWhitelistTests(unittest.TestCase):
    def test_empty_config_has_no_entries(self) -> None:
        for raw in (None, "", [], ()):
            self.assertEqual(acl.parse_group_whitelist(raw).entries, ())

    def test_auth_modes_and_members(self) -> None:
        config = acl.parse_group_whitelist(
            [
                {
                    "platform_id": "aiocqhttp",
                    "group_id": "123456",
                    "group_name": "测试群",
                    "mode": "all",
                },
                {
                    "platform_id": "aiocqhttp",
                    "group_id": "654321",
                    "mode": "members",
                    "members": "10001 10002\n10003",
                },
            ]
        )
        self.assertEqual(config.diagnostics, ())
        first = config.find("aiocqhttp", "123456")
        assert first is not None
        self.assertEqual(first.mode, acl.GROUP_MODE_ALL)
        self.assertEqual(first.label, "测试群（123456）")
        second = config.find("aiocqhttp", "654321")
        assert second is not None
        self.assertEqual(second.mode, acl.GROUP_MODE_MEMBERS)
        self.assertEqual(
            second.members, frozenset({"10001", "10002", "10003"})
        )
        self.assertIsNone(config.find("other", "123456"))
        self.assertIsNone(config.find("aiocqhttp", ""))

    def test_chinese_mode_words_and_member_separators(self) -> None:
        config = acl.parse_group_whitelist(
            [
                {
                    "platform_id": "aiocqhttp",
                    "group_id": "1",
                    "mode": "指定",
                    "members": "10001，10002；10003",
                }
            ]
        )
        entry = config.find("aiocqhttp", "1")
        assert entry is not None
        self.assertEqual(entry.mode, acl.GROUP_MODE_MEMBERS)
        self.assertEqual(
            entry.members, frozenset({"10001", "10002", "10003"})
        )

    def test_invalid_entries_are_skipped_or_fail_closed(self) -> None:
        config = acl.parse_group_whitelist(
            [
                {"platform_id": "", "group_id": "1"},
                {"platform_id": "aiocqhttp", "group_id": ""},
                {"platform_id": "aiocqhttp", "group_id": "2"},
                {"platform_id": "aiocqhttp", "group_id": "2"},
                {"platform_id": "aiocqhttp", "group_id": "3", "enable": False},
                {
                    "platform_id": "aiocqhttp",
                    "group_id": "4",
                    "mode": "乱写",
                },
                {
                    "platform_id": "aiocqhttp",
                    "group_id": "5",
                    "mode": "members",
                    "members": "",
                },
                "not-a-dict",
            ]
        )
        self.assertIsNone(config.find("aiocqhttp", "1"))
        self.assertIsNone(config.find("aiocqhttp", "2"))
        self.assertIsNone(config.find("aiocqhttp", "3"))
        # 模式非法 → 按「谁都不能用」处理，但仍然存在条目。
        entry = config.find("aiocqhttp", "4")
        assert entry is not None
        self.assertEqual(entry.mode, acl.GROUP_MODE_MEMBERS)
        empty = config.find("aiocqhttp", "5")
        assert empty is not None
        self.assertEqual(empty.members, frozenset())
        joined = " ".join(config.diagnostics)
        self.assertIn("重复", joined)
        self.assertIn("已禁用", joined)
        self.assertIn("授权模式非法", joined)
        self.assertIn("没有成员名单", joined)

    def test_non_list_config_fails_closed(self) -> None:
        config = acl.parse_group_whitelist({"platform_id": "x"})
        self.assertEqual(config.entries, ())
        self.assertTrue(config.diagnostics)


class DecideAccessTests(unittest.TestCase):
    def _groups(self):
        return acl.parse_group_whitelist(
            [
                {
                    "platform_id": "aiocqhttp",
                    "group_id": "g-all",
                    "mode": "all",
                },
                {
                    "platform_id": "aiocqhttp",
                    "group_id": "g-some",
                    "mode": "members",
                    "members": "10001",
                },
            ]
        )

    def _decide(self, **kwargs):
        params = {
            "platform": "aiocqhttp",
            "platform_id": "aiocqhttp",
            "group_id": "",
            "sender_id": "55555",
            "accounts": acl.LEGACY_ACCOUNT_RULES,
            "legacy_users": frozenset(),
            "groups": self._groups(),
        }
        params.update(kwargs)
        return acl.decide_access(**params)

    def test_group_all_allows_anyone_only_inside_that_group(self) -> None:
        inside = self._decide(group_id="g-all")
        self.assertTrue(inside.allowed)
        self.assertEqual(inside.source, "group-all")
        # 同一个陌生人：私聊或别的群仍按用户白名单 → 拒绝。
        self.assertFalse(self._decide(group_id="").allowed)
        self.assertFalse(self._decide(group_id="other").allowed)

    def test_group_members_mode(self) -> None:
        allowed = self._decide(group_id="g-some", sender_id="10001")
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.source, "group-members")
        denied = self._decide(group_id="g-some", sender_id="10002")
        self.assertFalse(denied.allowed)
        self.assertIn("仅对指定成员开放", denied.message)

    def test_group_entry_is_scoped_to_platform_id(self) -> None:
        decision = self._decide(
            group_id="g-all", platform_id="napcat-2"
        )
        self.assertFalse(decision.allowed)

    def test_account_rules_take_precedence_over_legacy(self) -> None:
        rules = acl.parse_account_rules(
            [{"platform_id": "aiocqhttp", "users": "10001"}]
        )
        ok = self._decide(
            accounts=rules,
            legacy_users=frozenset({"99999"}),
            sender_id="10001",
        )
        self.assertTrue(ok.allowed)
        self.assertEqual(ok.source, "account-user")
        legacy_only = self._decide(
            accounts=rules,
            legacy_users=frozenset({"99999"}),
            sender_id="99999",
        )
        self.assertFalse(legacy_only.allowed)
        self.assertIn("没有使用生图功能的权限", legacy_only.message)

    def test_account_rules_fail_closed_on_missing_or_disabled_account(
        self,
    ) -> None:
        rules = acl.parse_account_rules(
            [{"platform_id": "aiocqhttp", "users": "10001"}]
        )
        missing = self._decide(accounts=rules, platform_id="")
        self.assertFalse(missing.allowed)
        self.assertIn("无法识别当前 QQ 账号", missing.message)
        other = self._decide(accounts=rules, platform_id="napcat-2")
        self.assertFalse(other.allowed)
        self.assertIn("未启用生图功能", other.message)

    def test_official_label_keeps_legacy_wording(self) -> None:
        rules = acl.parse_account_rules([{"platform_id": "QQBot", "users": "x"}])
        decision = self._decide(
            platform="qq_official", platform_id="", accounts=rules
        )
        self.assertIn("无法识别当前 QQ 官方账号", decision.message)

    def test_legacy_whitelist_and_empty_whitelist(self) -> None:
        allowed = self._decide(legacy_users=frozenset({"55555"}))
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.source, "user")
        empty = self._decide()
        self.assertFalse(empty.allowed)
        self.assertIn("白名单为空", empty.message)

    def test_empty_sender_is_rejected(self) -> None:
        decision = self._decide(sender_id="  ")
        self.assertFalse(decision.allowed)


class AclCommandParsingTests(unittest.TestCase):
    def test_bare_and_help(self) -> None:
        for message in (
            "/生图授权",
            "生图授权",
            "/生图授权 帮助",
            "/生图权限 ?",
        ):
            self.assertEqual(acl.parse_acl_request(message).action, acl.ACTION_HELP)

    def test_current_group_modes(self) -> None:
        request = acl.parse_acl_request("/生图授权 本群")
        self.assertEqual(request.action, acl.ACTION_GROUP)
        self.assertEqual(request.mode, acl.GROUP_MODE_ALL)
        for message in ("/生图授权 本群 指定", "/生图授权 本群 部分"):
            self.assertEqual(
                acl.parse_acl_request(message).mode, acl.GROUP_MODE_MEMBERS
            )
        with self.assertRaises(acl.AclCommandError):
            acl.parse_acl_request("/生图授权 本群 乱写")

    def test_members_and_indexes(self) -> None:
        request = acl.parse_acl_request("/生图授权 成员 1 3")
        self.assertEqual(request.action, acl.ACTION_MEMBERS)
        self.assertEqual(request.indexes, (1, 3))
        self.assertEqual(request.raw_ids, ())
        raw = acl.parse_acl_request("/生图授权 成员 12345678 OPENID-X")
        self.assertEqual(raw.indexes, ())
        self.assertEqual(raw.raw_ids, ("12345678", "OPENID-X"))
        self.assertEqual(
            acl.parse_acl_request("/生图授权 成员").action, acl.ACTION_MEMBERS
        )

    def test_group_sessions(self) -> None:
        self.assertEqual(
            acl.parse_acl_request("/生图授权 群").action,
            acl.ACTION_GROUP_SESSIONS,
        )
        add = acl.parse_acl_request("/生图授权 群 2 指定")
        self.assertEqual(add.action, acl.ACTION_GROUP_SESSION_ADD)
        self.assertEqual(add.indexes, (2,))
        self.assertEqual(add.mode, acl.GROUP_MODE_MEMBERS)

    def test_me_list_and_remove(self) -> None:
        self.assertEqual(
            acl.parse_acl_request("/生图授权 我").action, acl.ACTION_ME
        )
        self.assertEqual(
            acl.parse_acl_request("/生图授权 列表").action, acl.ACTION_LIST
        )
        self.assertEqual(
            acl.parse_acl_request("/生图授权 移除 本群").action,
            acl.ACTION_REMOVE_GROUP,
        )
        self.assertEqual(
            acl.parse_acl_request("/生图授权 移除 我").action,
            acl.ACTION_REMOVE_ME,
        )
        removed = acl.parse_acl_request("/生图授权 移除 群 3")
        self.assertEqual(removed.action, acl.ACTION_REMOVE_CONFIGURED_GROUP)
        self.assertEqual(removed.indexes, (3,))

    def test_invalid_requests(self) -> None:
        for message in (
            "/生图授权 乱写",
            "/生图授权 移除",
            "/生图授权 移除 群",
            "/生图授权 移除 群 abc",
            "/生图授权 我 多余",
            "/生图授权 列表 多余",
        ):
            with self.assertRaises(acl.AclCommandError, msg=message):
                acl.parse_acl_request(message)


class GroupUmoTests(unittest.TestCase):
    def test_group_and_channel_umo(self) -> None:
        self.assertEqual(
            acl.parse_group_umo("aiocqhttp:GroupMessage:123456"),
            ("aiocqhttp", "123456"),
        )
        self.assertEqual(
            acl.parse_group_umo("QQBot:ChannelMessage:channel-1"),
            ("QQBot", "channel-1"),
        )

    def test_private_and_malformed_umo(self) -> None:
        for umo in (
            "aiocqhttp:FriendMessage:10001",
            "aiocqhttp:GroupMessage:",
            "",
            "not-a-umo",
        ):
            self.assertIsNone(acl.parse_group_umo(umo))


class ConfigRewriteTests(unittest.TestCase):
    def test_upsert_group_entry_create_and_update(self) -> None:
        entries, edit = acl.upsert_group_entry(
            [],
            platform_id="aiocqhttp",
            group_id="123456",
            name="测试群",
            mode=acl.GROUP_MODE_ALL,
        )
        self.assertTrue(edit.created)
        self.assertEqual(entries[0]["__template_key"], acl.GROUP_TEMPLATE_KEY)
        self.assertEqual(entries[0]["group_name"], "测试群")
        self.assertEqual(entries[0]["mode"], "all")
        self.assertEqual(entries[0]["members"], "")

        entries, edit = acl.upsert_group_entry(
            entries,
            platform_id="aiocqhttp",
            group_id="123456",
            mode=acl.GROUP_MODE_MEMBERS,
            add_members=("10001", "10002"),
        )
        self.assertFalse(edit.created)
        self.assertEqual(edit.added, 2)
        self.assertEqual(entries[0]["mode"], "members")
        self.assertEqual(entries[0]["members"], "10001\n10002")
        self.assertEqual(entries[0]["group_name"], "测试群")

        entries, edit = acl.upsert_group_entry(
            entries,
            platform_id="aiocqhttp",
            group_id="123456",
            remove_members=("10002",),
        )
        self.assertEqual(entries[0]["members"], "10001")
        self.assertEqual(edit.removed, 1)

    def test_upsert_keeps_unknown_fields_and_rejects_bad_ids(self) -> None:
        entries, _ = acl.upsert_group_entry(
            [
                {
                    "platform_id": "aiocqhttp",
                    "group_id": "1",
                    "custom": "keep-me",
                }
            ],
            platform_id="aiocqhttp",
            group_id="1",
            mode="all",
        )
        self.assertEqual(entries[0]["custom"], "keep-me")
        with self.assertRaises(ValueError):
            acl.upsert_group_entry([], platform_id="", group_id="1")
        with self.assertRaises(ValueError):
            acl.upsert_group_entry([], platform_id="aiocqhttp", group_id="1", mode="x")

    def test_member_list_is_truncated(self) -> None:
        long_id = "1" * 60
        entries, edit = acl.upsert_group_entry(
            [],
            platform_id="aiocqhttp",
            group_id="1",
            mode="members",
            add_members=[f"{long_id}{index}" for index in range(200)],
        )
        self.assertTrue(edit.truncated)
        self.assertLessEqual(
            len(entries[0]["members"]), acl.MAX_MEMBER_TEXT_CHARS
        )

    def test_remove_group_entry_and_by_index(self) -> None:
        entries = [
            {"platform_id": "a", "group_id": "1"},
            {"platform_id": "a", "group_id": "2"},
            {"platform_id": "b", "group_id": "3"},
        ]
        kept, removed = acl.remove_group_entry(
            entries, platform_id="a", group_id="2"
        )
        self.assertTrue(removed)
        self.assertEqual(len(kept), 2)
        kept, removed = acl.remove_group_entry(
            kept, platform_id="a", group_id="999"
        )
        self.assertFalse(removed)
        self.assertEqual(len(kept), 2)
        kept, dropped = acl.remove_group_entry_at(kept, 1)
        self.assertEqual(dropped["group_id"], "1")
        _, missing = acl.remove_group_entry_at(kept, 9)
        self.assertIsNone(missing)

    def test_account_user_upsert_and_remove(self) -> None:
        entries, created, changed = acl.upsert_account_user(
            [], platform_id="aiocqhttp", user_id="10001"
        )
        self.assertTrue(created)
        self.assertTrue(changed)
        self.assertEqual(entries[0]["__template_key"], acl.ACCOUNT_TEMPLATE_KEY)
        self.assertEqual(entries[0]["users"], "10001")

        entries, created, changed = acl.upsert_account_user(
            entries, platform_id="aiocqhttp", user_id="10002"
        )
        self.assertFalse(created)
        self.assertTrue(changed)
        self.assertEqual(entries[0]["users"], "10001\n10002")

        entries, created, changed = acl.upsert_account_user(
            entries, platform_id="aiocqhttp", user_id="10002"
        )
        self.assertFalse(created)
        self.assertFalse(changed)

        # 官方账号用 user_openids 字段，互不影响。
        entries, created, _ = acl.upsert_account_user(
            entries,
            platform_id="QQBot",
            user_id="OPENID-1",
            users_field="user_openids",
            template_key="qq_official_account",
        )
        self.assertTrue(created)
        self.assertEqual(entries[1]["user_openids"], "OPENID-1")

        entries, removed = acl.remove_account_user(
            entries, platform_id="aiocqhttp", user_id="10002"
        )
        self.assertTrue(removed)
        self.assertEqual(entries[0]["users"], "10001")
        _, removed = acl.remove_account_user(
            entries, platform_id="aiocqhttp", user_id="40404"
        )
        self.assertFalse(removed)

    def test_legacy_whitelist_text_editing(self) -> None:
        text = acl.add_whitelist_token("10002, 10001", "10003")
        self.assertEqual(text.split(), ["10001", "10002", "10003"])
        self.assertEqual(acl.add_whitelist_token(text, "10001"), text)
        self.assertEqual(
            acl.remove_whitelist_token(text, "10002").split(), ["10001", "10003"]
        )
        self.assertEqual(acl.remove_whitelist_token(text, "99999"), text)

    def test_admin_list_and_matching(self) -> None:
        admins = acl.parse_admin_list("10001\naiocqhttp:10002")
        self.assertTrue(acl.is_acl_admin("10001", "aiocqhttp", admins))
        self.assertTrue(acl.is_acl_admin("10002", "aiocqhttp", admins))
        self.assertFalse(acl.is_acl_admin("10002", "napcat-2", admins))
        self.assertFalse(acl.is_acl_admin("", "aiocqhttp", admins))
        self.assertFalse(acl.is_acl_admin("10001", "aiocqhttp", frozenset()))


class AclTextTests(unittest.TestCase):
    def test_overview_indexes_match_removal(self) -> None:
        entries = [
            {"platform_id": "aiocqhttp", "group_id": "1", "mode": "all"},
            {
                "platform_id": "aiocqhttp",
                "group_id": "2",
                "mode": "members",
                "members": "10001\n10002",
                "group_name": "二群",
            },
            {"platform_id": "QQBot", "group_id": "OPENID-G"},
        ]
        text = acl.build_acl_overview(
            account_rows=[("QQ 账号", "aiocqhttp", 2)],
            group_entries=entries,
            admins=frozenset({"10001"}),
            legacy_users=0,
        )
        self.assertIn("1. [aiocqhttp] 1：群内所有人可用", text)
        self.assertIn("2. [aiocqhttp] 二群（2）：仅群内指定成员可用，名单 2 人", text)
        self.assertIn("3. [QQBot] OPENID-G", text)
        self.assertIn("删除群：/生图授权 移除 群 <序号>", text)

        # 序号与 remove_group_entry_at 完全对应。
        _, removed = acl.remove_group_entry_at(entries, 2)
        self.assertEqual(removed["group_id"], "2")

    def test_member_list_with_and_without_auto_rows(self) -> None:
        text = acl.build_member_list_text(
            group_label="测试群（1）",
            mode="members",
            rows=[("10001", "小明"), ("10002", "")],
            members=frozenset({"10001"}),
            auto=True,
            pending=[("10003", "小红")],
        )
        self.assertIn("自动读取的群成员", text)
        self.assertIn("1. 小明（10001）✓ 已在名单", text)
        self.assertIn("2. 未知名（10002）—", text)
        self.assertIn("最近被拒绝的成员：小红", text)

        fallback = acl.build_member_list_text(
            group_label="官方群（G）",
            mode="all",
            rows=[],
            members=frozenset(),
            auto=False,
            pending=[("OPENID-1", "小刚")],
        )
        self.assertIn("无法自动读取成员列表", fallback)
        self.assertIn("1. 小刚（OPENID-1）", fallback)

    def test_session_summary_reports_source(self) -> None:
        summary = acl.build_session_summary(
            platform_name="aiocqhttp",
            platform_id="aiocqhttp",
            group_id="123456",
            sender_id="10001",
            sender_name="管理员",
            decision=acl.AccessDecision(True, "group-all"),
            group_entry=acl.GroupEntry(
                platform_id="aiocqhttp",
                group_id="123456",
                mode=acl.GROUP_MODE_ALL,
            ),
            admins=True,
        )
        self.assertIn("群号/群 OpenID：123456", summary)
        self.assertIn("当前授权：可用（本群白名单（群内所有人可用））", summary)
        self.assertIn("本群配置：群内所有人可用", summary)
        self.assertIn("/生图授权", summary)


# --------------------------------------------------------------------- 指令集成


class FakeSaveConfig(dict):
    """模拟 AstrBotConfig：dict + save_config()，记录写盘次数。"""

    def __init__(self, data: dict | None = None) -> None:
        super().__init__(data or {})
        self.saved = 0

    def save_config(self, *args, **kwargs) -> None:
        self.saved += 1


class FakeConversation:
    def __init__(self, umo: str, title: str = "", updated_at: int = 0) -> None:
        self.user_id = umo
        self.title = title
        self.updated_at = updated_at


class FakeConversationManager:
    def __init__(self, conversations: list[FakeConversation]) -> None:
        self.conversations = conversations
        self.calls: list[dict] = []

    async def get_filtered_conversations(self, **kwargs):
        self.calls.append(kwargs)
        return list(self.conversations), len(self.conversations),


class FakePlatformInstance:
    """模拟真实适配器：``Platform.meta()`` 是方法而不是属性。"""

    def __init__(self, platform_id: str, name: str) -> None:
        self._meta = SimpleNamespace(id=platform_id, name=name)

    def meta(self):
        return self._meta


class FakePlatformManager:
    def __init__(self, entries: list[tuple[str, str]]) -> None:
        self.platform_insts = [
            FakePlatformInstance(platform_id, name) for platform_id, name in entries
        ]


class GroupEvent(base.FakeEvent):
    """带群号/群成员/管理员标记的 FakeEvent。"""

    def __init__(
        self,
        platform: str,
        sender_id: str,
        message_str: str,
        *,
        platform_id: str = "aiocqhttp",
        group_id: str = "123456",
        group_name: str = "测试群",
        members: list[tuple[str, str]] | None = None,
        admin: bool = False,
        group_supported: bool = True,
        sender_name: str = "测试用户",
        at_ids: list[str] | None = None,
    ) -> None:
        super().__init__(
            platform,
            sender_id,
            message_str,
            sender_name=sender_name,
            platform_id=platform_id,
        )
        self._group_id = group_id
        self._group_name = group_name
        self._members = list(members or [])
        self._admin = admin
        self._group_supported = group_supported
        self._at_ids = list(at_ids or [])

    # base FakeEvent 的 unified_msg_origin 固定是私聊；群事件要覆盖。
    @property
    def unified_msg_origin(self) -> str:
        return f"{self.platform}:GroupMessage:{self._group_id}"

    def is_private_chat(self) -> bool:
        return False

    def get_group_id(self) -> str:
        return self._group_id

    def is_admin(self) -> bool:
        return self._admin

    async def get_group(self, group_id=None, **kwargs):
        if not self._group_supported:
            return None
        return SimpleNamespace(
            group_id=self._group_id,
            group_name=self._group_name,
            members=[
                SimpleNamespace(user_id=user_id, nickname=nickname)
                for user_id, nickname in self._members
            ],
        )

    def get_messages(self):
        return [
            SimpleNamespace(type="at", qq=value, name="")
            for value in self._at_ids
        ]


class AclCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base.bridge_main.StarTools.data_dir = self.tmp.name
        self.context = base.FakeContext()
        # 非空，避免 ComfyBridgePlugin 把空 dict 换成普通 {}；断言也统一读 config。
        self.config = FakeSaveConfig({"enable": True})
        self.plugin = base.bridge_main.ComfyBridgePlugin(
            self.context, config=self.config
        )
        self.assertEqual(self.plugin.config, self.config)
        self.plugin._started = True
        self.plugin._whitelist = set()

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def _run(self, event) -> str:
        results = [
            item async for item in self.plugin.acl_command(event)
        ]
        self.assertEqual(len(results), 1)
        return results[0].text

    async def test_group_whitelist_all_lets_members_use_without_ids(
        self,
    ) -> None:
        admin = GroupEvent(
            "aiocqhttp",
            "10001",
            "/生图授权 本群",
            admin=True,
            members=[("10001", "管理员"), ("10002", "路人")],
        )
        text = await self._run(admin)
        self.assertIn("已加入本群白名单", text)
        self.assertEqual(self.config.saved, 1)
        self.assertEqual(len(self.config["qq_group_whitelist"]), 1)
        entry = self.config["qq_group_whitelist"][0]
        self.assertEqual(entry["platform_id"], "aiocqhttp")
        self.assertEqual(entry["group_id"], "123456")
        self.assertEqual(entry["group_name"], "测试群")
        self.assertEqual(entry["mode"], "all")

        # 群内陌生人现在可用；私聊仍然不行（权限不外溢）。
        member = GroupEvent("aiocqhttp", "10002", "/文生图 猫")
        self.assertIsNone(self.plugin._access_denied(member))
        private = base.FakeEvent("aiocqhttp", "10002", "/文生图 猫")
        self.assertIn("白名单为空", self.plugin._access_denied(private))

    async def test_group_members_mode_and_member_indexes(self) -> None:
        admin = GroupEvent(
            "aiocqhttp",
            "10001",
            "/生图授权 本群 指定",
            admin=True,
            members=[("10001", "管理员"), ("10002", "路人")],
        )
        text = await self._run(admin)
        self.assertIn("仅群内指定成员可用", text)
        entry = self.config["qq_group_whitelist"][0]
        self.assertEqual(entry["mode"], "members")
        self.assertEqual(entry["members"], "10001")

        denied = GroupEvent("aiocqhttp", "10002", "/文生图 猫")
        self.assertIn("仅对指定成员开放", self.plugin._access_denied(denied))

        # 成员列表自动读取；序号与列表一致。
        listing = await self._run(
            GroupEvent(
                "aiocqhttp",
                "10001",
                "/生图授权 成员",
                admin=True,
                members=[("10001", "管理员"), ("10002", "路人")],
            )
        )
        self.assertIn("1. 管理员（10001）✓ 已在名单", listing)
        self.assertIn("2. 路人（10002）—", listing)

        added = await self._run(
            GroupEvent(
                "aiocqhttp",
                "10001",
                "/生图授权 成员 2",
                admin=True,
                members=[("10001", "管理员"), ("10002", "路人")],
            )
        )
        self.assertIn("本次新增 1", added)
        member = GroupEvent("aiocqhttp", "10002", "/文生图 猫")
        self.assertIsNone(self.plugin._access_denied(member))

    async def test_member_at_mention_and_out_of_range(self) -> None:
        await self._run(
            GroupEvent(
                "aiocqhttp",
                "10001",
                "/生图授权 本群 指定",
                admin=True,
            )
        )
        added = await self._run(
            GroupEvent(
                "aiocqhttp",
                "10001",
                "/生图授权 成员",
                admin=True,
                members=[("10001", "管理员"), ("10009", "朋友")],
                at_ids=["10009"],
            )
        )
        self.assertIn("本次新增 1", added)
        self.assertIn("10009", self.config["qq_group_whitelist"][0]["members"])

        bad = await self._run(
            GroupEvent(
                "aiocqhttp",
                "10001",
                "/生图授权 成员 99",
                admin=True,
                members=[("10001", "管理员")],
            )
        )
        self.assertIn("序号越界", bad)

    async def test_unknown_group_session_list_and_add(self) -> None:
        self.context.conversation_manager = FakeConversationManager(
            [
                FakeConversation("aiocqhttp:GroupMessage:111", "甲群", 300),
                FakeConversation("aiocqhttp:FriendMessage:10001", "私聊", 200),
                FakeConversation("telegram:GroupMessage:-100", "TG 群", 100),
            ]
        )
        self.context.platform_manager = FakePlatformManager(
            [("aiocqhttp", "aiocqhttp"), ("telegram", "telegram")]
        )
        listing = await self._run(
            GroupEvent("aiocqhttp", "10001", "/生图授权 群", admin=True)
        )
        self.assertIn("1. [aiocqhttp] 甲群（111）", listing)
        self.assertNotIn("私聊", listing)
        self.assertNotIn("TG 群", listing)

        added = await self._run(
            GroupEvent("aiocqhttp", "10001", "/生图授权 群 1", admin=True)
        )
        self.assertIn("已加入群白名单", added)
        entry = self.config["qq_group_whitelist"][0]
        self.assertEqual(entry["group_id"], "111")
        self.assertEqual(entry["mode"], "all")

    async def test_me_adds_to_legacy_whitelist_and_enables_private_use(
        self,
    ) -> None:
        event = GroupEvent("aiocqhttp", "10001", "/生图授权 我", admin=True)
        text = await self._run(event)
        self.assertIn("已加入全局 QQ 白名单", text)
        self.assertEqual(self.config["qq_whitelist"], "10001")
        private = base.FakeEvent("aiocqhttp", "10001", "/文生图 猫")
        self.assertIsNone(self.plugin._access_denied(private))

    async def test_me_writes_account_entry_when_accounts_configured(
        self,
    ) -> None:
        self.config["qq_accounts"] = [
            {"platform_id": "napcat-2", "users": "20001"}
        ]
        self.plugin._apply_acl_config()
        event = GroupEvent(
            "aiocqhttp",
            "10001",
            "/生图授权 我",
            admin=True,
            platform_id="aiocqhttp",
        )
        text = await self._run(event)
        self.assertIn("已新建账号白名单 aiocqhttp", text)
        entries = {
            item["platform_id"]: item for item in self.config["qq_accounts"]
        }
        self.assertEqual(set(entries), {"napcat-2", "aiocqhttp"})
        self.assertEqual(entries["aiocqhttp"]["users"], "10001")
        self.assertIn("10001", self.plugin._aiocqhttp_accounts.get("aiocqhttp").users)

    async def test_remove_group_and_overview_and_remove_by_index(self) -> None:
        await self._run(
            GroupEvent("aiocqhttp", "10001", "/生图授权 本群", admin=True)
        )
        overview = await self._run(
            GroupEvent("aiocqhttp", "10001", "/生图授权 列表", admin=True)
        )
        self.assertIn("群白名单：", overview)
        self.assertIn("1. [aiocqhttp] 测试群（123456）", overview)

        removed = await self._run(
            GroupEvent("aiocqhttp", "10001", "/生图授权 移除 群 1", admin=True)
        )
        self.assertIn("已删除群白名单", removed)
        self.assertEqual(self.config["qq_group_whitelist"], [])

        await self._run(
            GroupEvent("aiocqhttp", "10001", "/生图授权 本群", admin=True)
        )
        removed = await self._run(
            GroupEvent("aiocqhttp", "10001", "/生图授权 移除 本群", admin=True)
        )
        self.assertIn("已移除群白名单", removed)
        self.assertEqual(self.config["qq_group_whitelist"], [])

    async def test_non_admin_is_rejected(self) -> None:
        event = GroupEvent("aiocqhttp", "10002", "/生图授权 本群")
        text = await self._run(event)
        self.assertIn("仅 AstrBot 管理员", text)
        self.assertNotIn("qq_group_whitelist", self.config)

    async def test_extra_admin_from_config_can_authorize(self) -> None:
        self.config["acl_admins"] = "10002"
        self.plugin._apply_acl_config()
        event = GroupEvent("aiocqhttp", "10002", "/生图授权 本群")
        text = await self._run(event)
        self.assertIn("已加入本群白名单", text)

    async def test_official_group_falls_back_to_recent_denials(self) -> None:
        # QQ 官方群拿不到成员列表：先让成员被拒绝一次，再用序号授权。
        self.config["qq_official_accounts"] = [
            {"platform_id": "QQBot", "user_openids": "OPENID-1\nOPENID-9"}
        ]
        self.plugin._apply_acl_config()
        denied_event = GroupEvent(
            "qq_official",
            "OPENID-2",
            "/文生图 猫",
            platform_id="QQBot",
            group_id="GROUP-OPENID",
            group_supported=False,
        )
        self.assertIn(
            "没有使用生图功能的权限", self.plugin._access_denied(denied_event)
        )
        admin = GroupEvent(
            "qq_official",
            "OPENID-1",
            "/生图授权 本群 指定",
            admin=True,
            platform_id="QQBot",
            group_id="GROUP-OPENID",
            group_supported=False,
        )
        listing = await self._run(
            GroupEvent(
                "qq_official",
                "OPENID-1",
                "/生图授权 成员",
                admin=True,
                platform_id="QQBot",
                group_id="GROUP-OPENID",
                group_supported=False,
            )
        )
        self.assertIn("无法自动读取成员列表", listing)
        self.assertIn("最近尝试使用但未授权的成员", listing)
        added = await self._run(
            GroupEvent(
                "qq_official",
                "OPENID-1",
                "/生图授权 成员 1",
                admin=True,
                platform_id="QQBot",
                group_id="GROUP-OPENID",
                group_supported=False,
            )
        )
        self.assertIn("本次新增 1", added)
        self.assertIn(
            "OPENID-2", self.config["qq_group_whitelist"][0]["members"]
        )

    async def test_bare_command_reports_session_ids(self) -> None:
        text = await self._run(
            GroupEvent(
                "aiocqhttp",
                "10001",
                "/生图授权",
                admin=True,
                group_name="测试群",
            )
        )
        self.assertIn("适配器 ID：aiocqhttp", text)
        self.assertIn("群号/群 OpenID：123456", text)
        self.assertIn("发送者：测试用户（10001）", text)
        self.assertIn("当前授权：不可用", text)

    async def test_private_chat_cannot_open_group(self) -> None:
        event = base.FakeEvent("aiocqhttp", "10001", "/生图授权 本群")
        event.is_admin = lambda: True
        text = await self._run(event)
        self.assertIn("请在要授权的群里发送", text)

    async def test_config_without_save_support_reports_write_failure(self) -> None:
        plugin = base.bridge_main.ComfyBridgePlugin(self.context, config={})
        results = [
            item
            async for item in plugin.acl_command(
                GroupEvent("aiocqhttp", "10001", "/生图授权 本群", admin=True)
            )
        ]
        self.assertIn("配置写盘失败", results[0].text)
        # 内存里仍然生效。
        self.assertIsNone(
            plugin._access_denied(
                GroupEvent("aiocqhttp", "10002", "/文生图 猫")
            )
        )

    async def test_unsupported_platform_is_rejected(self) -> None:
        event = GroupEvent(
            "telegram", "10001", "/生图授权 本群", admin=True
        )
        text = await self._run(event)
        self.assertIn("仅支持 QQ", text)

    async def test_invalid_subcommand_returns_usage(self) -> None:
        text = await self._run(
            GroupEvent("aiocqhttp", "10001", "/生图授权 乱写", admin=True)
        )
        self.assertIn("未知的授权子指令", text)
        self.assertIn("/生图授权", text)


if __name__ == "__main__":
    unittest.main()
