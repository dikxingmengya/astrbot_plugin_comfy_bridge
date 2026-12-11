"""群聊/账号授权纯函数：独立白名单、群授权模式、授权指令解析与配置改写。

和 ``comfy_bridge_security`` 一样不导入 astrbot / aiohttp：这里只做「谁能用、
为什么不能用」的判定，以及 WebUI ``template_list`` 配置条目的读写。事件对象、
群成员拉取与配置落盘都在 ``main`` 里完成，方便 unittest 直接覆盖全部边界。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from .comfy_bridge_security import parse_whitelist

# 对用户可见的授权指令；别名只用于同一条 handler。
ACL_COMMAND = "/生图授权"
ACL_ALIAS = "/生图权限"

# 群授权模式：``all`` = 群内所有人可用（只在这个群内），``members`` = 仅名单内成员。
GROUP_MODE_ALL = "all"
GROUP_MODE_MEMBERS = "members"
GROUP_MODES = (GROUP_MODE_ALL, GROUP_MODE_MEMBERS)
GROUP_MODE_LABELS = {
    GROUP_MODE_ALL: "群内所有人可用",
    GROUP_MODE_MEMBERS: "仅群内指定成员可用",
}

# WebUI template_list 的模板键；指令写回条目时一并写入，界面才能正常渲染。
GROUP_TEMPLATE_KEY = "qq_group"
ACCOUNT_TEMPLATE_KEY = "qq_account"

# 拒绝提示里的账号称呼；与 HISTORY 文案保持一致，避免老用户困惑。
PLATFORM_ACCOUNT_LABELS = {
    "aiocqhttp": "QQ 账号",
    "qq_official": "QQ 官方账号",
}

# 自动读取的会话里哪些消息类型算群聊；渠道/guild 一起算，便于 QQ 频道复用。
GROUP_MESSAGE_TYPES = frozenset(
    {"groupmessage", "channelmessage", "guildmessage"}
)

# 单条 QQ 消息的展示上限：过多成员/群会撑爆消息，列表只给最近的若干条。
MAX_LISTED_MEMBERS = 30
MAX_LISTED_GROUPS = 15
MAX_LISTED_ACL_ENTRIES = 20
MAX_APPLY_MEMBERS = 20
MAX_MEMBER_TEXT_CHARS = 4000

_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
_INDEX_RE = re.compile(r"^[0-9]{1,3}$")


# --------------------------------------------------------------------- 基础解析


def _short(value: object, limit: int = 32) -> str:
    """把用户输入压成一行并限长，避免错误提示回显整段正文。"""

    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _as_bool(value: object, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def valid_platform_id(value: object) -> str:
    """适配器实例 ID 只接受可见 ASCII 标识符；空/控制/Unicode 伪装一律拒绝。"""

    text = str(value or "").strip()
    if not _ID_RE.fullmatch(text):
        return ""
    return text


def valid_group_id(value: object) -> str:
    """群号 / 群 OpenID 白名单校验；和适配器 ID 用同一套可见 ASCII 规则。"""

    return valid_platform_id(value)


def normalize_group_mode(value: object, *, default: str = GROUP_MODE_ALL) -> str:
    """把配置/指令里的模式词归一成 ``all`` / ``members``；非法值返回空串。

    空值用 ``default``；非法值必须由调用方 fail closed，不能悄悄当成放行。
    """

    text = str(value or "").strip().lower()
    if not text:
        return default
    if text in {GROUP_MODE_ALL, "all_all", "everyone", "所有人", "全部", "全员"}:
        return GROUP_MODE_ALL
    if text in {
        GROUP_MODE_MEMBERS,
        "member",
        "members_only",
        "部分",
        "指定",
        "指定成员",
    }:
        return GROUP_MODE_MEMBERS
    return ""


# --------------------------------------------------------------------- 账号白名单


@dataclass(frozen=True, slots=True)
class AccountRule:
    """一个适配器实例（一个 QQ 号）自己的启用状态与用户白名单。"""

    platform_id: str
    enable: bool
    users: frozenset[str]


@dataclass(frozen=True, slots=True)
class AccountRules:
    """某个平台的账号独立配置。

    ``accounts is None`` 表示没有配置账号条目，应沿用旧的全局 ``qq_whitelist``；
    否则（包括空字典）表示已进入账号独立模式，只允许明确匹配的账号。
    """

    accounts: dict[str, AccountRule] | None
    label: str = "QQ 账号"
    diagnostics: tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return self.accounts is not None

    def get(self, platform_id: object) -> AccountRule | None:
        if self.accounts is None:
            return None
        return self.accounts.get(str(platform_id or "").strip())


LEGACY_ACCOUNT_RULES = AccountRules(accounts=None)


def parse_account_rules(
    raw: object,
    *,
    label: str = "QQ 账号",
    users_field: str = "users",
    users_label: str = "用户白名单",
) -> AccountRules:
    """解析 ``template_list`` 形式的账号独立配置。

    - ``None`` / 空串 / 空列表：``accounts=None``，沿用旧全局白名单。
    - 非空列表：进入账号独立模式；缺少/非法 ``platform_id``、重复 ID、被禁用或
      缺少用户白名单的条目一律不加入映射，并由诊断信息说明原因。
    - 诊断只包含条目序号和原因，不回显任何用户标识或 platform_id。
    """

    if raw is None or raw == "" or (
        isinstance(raw, (list, tuple)) and len(raw) == 0
    ):
        return AccountRules(accounts=None, label=label)

    diagnostics: list[str] = []
    if not isinstance(raw, (list, tuple)):
        return AccountRules(
            accounts={},
            label=label,
            diagnostics=(f"{label}配置不是列表，已按「无可用账号」处理",),
        )

    entries = list(raw)
    parsed_ids: list[str] = []
    for index, item in enumerate(entries, start=1):
        if not isinstance(item, dict):
            diagnostics.append(f"第 {index} 个{label}条目格式不合法，已忽略")
            parsed_ids.append("")
            continue
        platform_id = valid_platform_id(item.get("platform_id"))
        if not platform_id:
            diagnostics.append(f"第 {index} 个{label}缺少合法适配器 ID，已忽略")
            parsed_ids.append("")
            continue
        parsed_ids.append(platform_id)

    counts: dict[str, int] = {}
    for platform_id in parsed_ids:
        if platform_id:
            counts[platform_id] = counts.get(platform_id, 0) + 1

    accounts: dict[str, AccountRule] = {}
    for index, item in enumerate(entries, start=1):
        if not isinstance(item, dict):
            continue
        platform_id = valid_platform_id(item.get("platform_id"))
        if not platform_id:
            continue
        if counts.get(platform_id, 0) > 1:
            diagnostics.append(
                f"第 {index} 个{label}适配器 ID 重复，已安全拒绝"
            )
            continue
        if not _as_bool(item.get("enable", True), True):
            diagnostics.append(f"第 {index} 个{label}已禁用，已忽略")
            continue
        raw_users = item.get(users_field, "")
        if raw_users is None:
            raw_users = ""
        if not isinstance(raw_users, (str, list, tuple, set)):
            diagnostics.append(
                f"第 {index} 个{label}{users_label}格式不合法，已忽略"
            )
            continue
        users = parse_whitelist(raw_users)
        if not users:
            diagnostics.append(
                f"第 {index} 个{label}缺少{users_label}，已忽略"
            )
            continue
        accounts[platform_id] = AccountRule(
            platform_id=platform_id,
            enable=True,
            users=frozenset(users),
        )

    unique: list[str] = []
    for message in diagnostics:
        if message not in unique:
            unique.append(message)
    return AccountRules(
        accounts=accounts,
        label=label,
        diagnostics=tuple(unique),
    )


# --------------------------------------------------------------------- 群白名单


@dataclass(frozen=True, slots=True)
class GroupEntry:
    """一条群白名单：适配器实例 ID + 群号唯一确定一个群。"""

    platform_id: str
    group_id: str
    name: str = ""
    enable: bool = True
    mode: str = GROUP_MODE_ALL
    members: frozenset[str] = frozenset()

    @property
    def mode_label(self) -> str:
        return GROUP_MODE_LABELS.get(self.mode, self.mode)

    @property
    def label(self) -> str:
        name = " ".join(str(self.name or "").split())
        if name and name != self.group_id:
            return f"{name}（{self.group_id}）"
        return self.group_id


@dataclass(frozen=True, slots=True)
class GroupConfig:
    """全部群白名单条目；按 (platform_id, group_id) 精确匹配。"""

    entries: tuple[GroupEntry, ...] = ()
    diagnostics: tuple[str, ...] = ()

    def find(self, platform_id: object, group_id: object) -> GroupEntry | None:
        group = str(group_id or "").strip()
        if not group:
            return None
        platform = str(platform_id or "").strip()
        for entry in self.entries:
            if entry.platform_id == platform and entry.group_id == group:
                return entry
        return None


EMPTY_GROUP_CONFIG = GroupConfig()


def parse_group_whitelist(raw: object) -> GroupConfig:
    """解析 ``qq_group_whitelist`` ``template_list``。

    空配置表示「没有群授权」，群聊继续按用户白名单判定（保持旧行为）。条目
    缺少/非法 ``platform_id``/``group_id``、重复或 ``enable=false`` 时安全拒绝；
    模式非法或 ``members`` 为空时按「谁都不能用」处理并给出诊断，不会静默放行。
    """

    if raw is None or raw == "" or (
        isinstance(raw, (list, tuple)) and len(raw) == 0
    ):
        return GroupConfig()

    diagnostics: list[str] = []
    if not isinstance(raw, (list, tuple)):
        return GroupConfig(
            diagnostics=("群聊白名单不是列表，已按「无群授权」处理",)
        )

    entries = [item for item in raw if isinstance(item, dict)]
    if len(entries) != len(raw):
        diagnostics.append("部分群聊白名单条目格式不合法，已忽略")

    keys = [
        (valid_platform_id(item.get("platform_id")), valid_group_id(item.get("group_id")))
        for item in entries
    ]
    counts: dict[tuple[str, str], int] = {}
    for key in keys:
        if key[0] and key[1]:
            counts[key] = counts.get(key, 0) + 1

    result: list[GroupEntry] = []
    seen: set[tuple[str, str]] = set()
    for index, (item, key) in enumerate(zip(entries, keys), start=1):
        platform_id, group_id = key
        if not platform_id or not group_id:
            diagnostics.append(
                f"第 {index} 个白名单群缺少合法的适配器 ID/群号，已忽略"
            )
            continue
        if counts.get(key, 0) > 1:
            diagnostics.append(
                f"第 {index} 个白名单群与其它条目重复，已安全拒绝"
            )
            continue
        if not _as_bool(item.get("enable", True), True):
            diagnostics.append(f"第 {index} 个白名单群已禁用，已忽略")
            continue
        mode = normalize_group_mode(item.get("mode", GROUP_MODE_ALL))
        if not mode:
            diagnostics.append(
                f"第 {index} 个白名单群授权模式非法，已按「谁都不能用」处理"
            )
            mode = GROUP_MODE_MEMBERS
        members_raw = parse_whitelist(item.get("members", ""))
        if mode == GROUP_MODE_MEMBERS and not members_raw:
            diagnostics.append(
                f"第 {index} 个白名单群是「仅指定成员」但没有成员名单，"
                "当前无人可用"
            )
        seen.add((platform_id, group_id))
        result.append(
            GroupEntry(
                platform_id=platform_id,
                group_id=group_id,
                name=str(item.get("group_name") or "").strip(),
                enable=True,
                mode=mode,
                members=frozenset(members_raw),
            )
        )

    return GroupConfig(entries=tuple(result), diagnostics=tuple(diagnostics))


# --------------------------------------------------------------------- 授权判定


@dataclass(frozen=True, slots=True)
class AccessDecision:
    """一次授权判定的结果；``message`` 只在拒绝时填充。"""

    allowed: bool
    source: str = ""
    message: str = ""

    @property
    def granted_by_group(self) -> bool:
        return self.source.startswith("group")


def _allow(source: str) -> AccessDecision:
    return AccessDecision(allowed=True, source=source)


def _deny(message: str) -> AccessDecision:
    return AccessDecision(allowed=False, message=message)


def decide_access(
    *,
    platform: str,
    platform_id: object,
    group_id: object,
    sender_id: object,
    accounts: AccountRules,
    legacy_users: frozenset[str] | set[str],
    groups: GroupConfig,
) -> AccessDecision:
    """判定一条消息能否使用生图功能。

    顺序：群白名单（群内所有人 / 群内指定成员，只在本群生效）→ 账号独立白名单
    （配置了 ``qq_accounts`` / ``qq_official_accounts`` 时）→ 旧的全局白名单。
    任何一步配置异常都 fail closed，不会回退成「放行所有人」。
    """

    label = PLATFORM_ACCOUNT_LABELS.get(platform, "QQ 账号")
    sender = str(sender_id or "").strip()
    if not sender:
        return _deny("无法识别当前用户身份，已安全拒绝生图请求。")

    entry = groups.find(platform_id, group_id)
    if entry is not None:
        if entry.mode == GROUP_MODE_ALL:
            return _allow("group-all")
        if sender in entry.members:
            return _allow("group-members")
        return _deny(
            "本群生图仅对指定成员开放，你不在名单中；"
            "可请群管理员用 生图授权 成员 添加。"
        )

    if accounts.configured:
        current_platform_id = str(platform_id or "").strip()
        if not current_platform_id:
            return _deny(f"无法识别当前 {label}，已安全拒绝生图请求。")
        rule = accounts.get(current_platform_id)
        if rule is None or not rule.enable:
            return _deny(f"当前 {label}未启用生图功能，请联系管理员配置。")
        if sender in rule.users:
            return _allow("account-user")
        return _deny("你没有使用生图功能的权限。")

    if not legacy_users:
        return _deny("生图功能未启用：QQ 白名单为空，请联系管理员配置。")
    if sender in legacy_users:
        return _allow("user")
    return _deny("你没有使用生图功能的权限。")


# --------------------------------------------------------------------- 授权管理员


def parse_admin_list(raw: object) -> frozenset[str]:
    """解析可用 ``/生图授权`` 的额外管理员。

    每行一个 sender id；多账号部署可写 ``适配器ID:sender`` 精确到账号。
    """

    return frozenset(parse_whitelist(raw))


def is_acl_admin(
    sender_id: object, platform_id: object, admins: frozenset[str]
) -> bool:
    """额外管理员匹配：裸 sender id 对全部账号生效，带前缀只对该账号生效。"""

    sender = str(sender_id or "").strip()
    if not sender or not admins:
        return False
    if sender in admins:
        return True
    platform = str(platform_id or "").strip()
    return bool(platform) and f"{platform}:{sender}" in admins


# --------------------------------------------------------------------- 指令解析


class AclCommandError(ValueError):
    """``/生图授权`` 参数错误；``detail`` 只保存具体错处。"""

    def __init__(self, detail: str) -> None:
        self.detail = str(detail)
        super().__init__(self.detail)


# 动作名集中在这里，handler 与测试共用同一份拼写。
ACTION_HELP = "help"
ACTION_GROUP = "group"
ACTION_MEMBERS = "members"
ACTION_GROUP_SESSIONS = "group-sessions"
ACTION_GROUP_SESSION_ADD = "group-session-add"
ACTION_ME = "me"
ACTION_LIST = "list"
ACTION_REMOVE_GROUP = "remove-group"
ACTION_REMOVE_ME = "remove-me"
ACTION_REMOVE_CONFIGURED_GROUP = "remove-configured-group"

_HELP_WORDS = {"帮助", "help", "?", "？", "用法"}
_GROUP_WORDS = {"本群", "本群聊", "当前群", "这个群"}
_GROUP_ALL_WORDS = {"全部", "所有人", "全员", "all", "群内所有人"}
_GROUP_MEMBERS_WORDS = {"指定", "部分", "成员", "members", "指定成员"}
_MEMBER_WORDS = {"成员", "群成员", "成员列表"}
_SESSION_WORDS = {"群", "群聊", "群列表", "会话", "会话列表"}
_ME_WORDS = {"我", "自己", "本人"}
_LIST_WORDS = {"列表", "查看", "配置"}
_REMOVE_WORDS = {"移除", "删除", "取消"}


@dataclass(frozen=True, slots=True)
class AclRequest:
    """一条已解析的授权指令；``targets`` 是原样保留的序号/ID token。"""

    action: str
    mode: str = GROUP_MODE_ALL
    targets: tuple[str, ...] = ()

    @property
    def indexes(self) -> tuple[int, ...]:
        """只取纯数字序号（1 起）；其它 token 视为原始 ID。"""

        result = []
        for token in self.targets:
            if _INDEX_RE.fullmatch(token):
                value = int(token)
                if value >= 1:
                    result.append(value)
        return tuple(result)

    @property
    def raw_ids(self) -> tuple[str, ...]:
        return tuple(
            token for token in self.targets if not _INDEX_RE.fullmatch(token)
        )


def _split_message(message_str: object) -> list[str]:
    text = str(message_str or "").strip()
    if text.startswith(("/", "／")):
        text = text[1:].strip()
    if text.startswith("生图授权"):
        text = text[len("生图授权") :].strip()
    elif text.startswith("生图权限"):
        text = text[len("生图权限") :].strip()
    return text.split()


def _read_mode(tokens: Sequence[str]) -> tuple[str | None, list[str]]:
    """从 token 里取模式词；返回 (模式或 None, 剩余 token)。"""

    mode: str | None = None
    rest: list[str] = []
    for token in tokens:
        lowered = token.lower()
        if lowered in _GROUP_ALL_WORDS:
            mode = GROUP_MODE_ALL
        elif lowered in _GROUP_MEMBERS_WORDS:
            mode = GROUP_MODE_MEMBERS
        else:
            rest.append(token)
    return mode, rest


def parse_acl_request(message_str: object) -> AclRequest:
    """解析 ``/生图授权`` 子指令；非法输入抛 :class:`AclCommandError`。

    裸命令返回帮助。所有子指令都只做语法解析，群/账号是否存在、序号是否越界
    由 ``main`` 用实时数据判断，这里不缓存任何状态。
    """

    tokens = _split_message(message_str)
    if not tokens:
        return AclRequest(ACTION_HELP)

    head = tokens[0].lower()
    tail = tokens[1:]

    if head in _HELP_WORDS:
        return AclRequest(ACTION_HELP)

    if head in _GROUP_WORDS:
        mode, rest = _read_mode(tail)
        if rest:
            raise AclCommandError(
                f"本群模式只接受「全部」或「指定」：{_short(' '.join(rest))}"
            )
        return AclRequest(ACTION_GROUP, mode=mode or GROUP_MODE_ALL)

    if head in _MEMBER_WORDS:
        mode, rest = _read_mode(tail)
        return AclRequest(
            ACTION_MEMBERS,
            mode=mode or GROUP_MODE_MEMBERS,
            targets=tuple(rest),
        )

    if head in _SESSION_WORDS:
        mode, rest = _read_mode(tail)
        if not rest:
            return AclRequest(ACTION_GROUP_SESSIONS, mode=mode or GROUP_MODE_ALL)
        return AclRequest(
            ACTION_GROUP_SESSION_ADD,
            mode=mode or GROUP_MODE_ALL,
            targets=tuple(rest),
        )

    if head in _ME_WORDS:
        if tail:
            raise AclCommandError("「我」后面不要带其它参数")
        return AclRequest(ACTION_ME)

    if head in _LIST_WORDS:
        if tail:
            raise AclCommandError("「列表」后面不要带其它参数")
        return AclRequest(ACTION_LIST)

    if head in _REMOVE_WORDS:
        if not tail:
            raise AclCommandError("移除需要指定「本群」「我」或「群 <序号>」")
        target = tail[0].lower()
        if target in _GROUP_WORDS:
            return AclRequest(ACTION_REMOVE_GROUP)
        if target in _ME_WORDS:
            return AclRequest(ACTION_REMOVE_ME)
        if target in _SESSION_WORDS:
            rest = tuple(tail[1:])
            if not rest:
                raise AclCommandError("请用 移除 群 <序号> 指定要删除的群")
            if not any(_INDEX_RE.fullmatch(token) for token in rest):
                raise AclCommandError("移除群需要用「列表」里的序号")
            return AclRequest(ACTION_REMOVE_CONFIGURED_GROUP, targets=rest)
        raise AclCommandError(f"未知的移除目标：{_short(tail[0])}")

    raise AclCommandError(f"未知的授权子指令：{_short(tokens[0])}")


# --------------------------------------------------------------------- 配置改写


def _copy_entries(raw: object) -> list[dict]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _entry_key(item: dict) -> tuple[str, str]:
    return (
        str(item.get("platform_id") or "").strip(),
        str(item.get("group_id") or "").strip(),
    )


@dataclass(frozen=True, slots=True)
class GroupEdit:
    """一次群白名单写入的结果，供指令回复说明改了什么。"""

    created: bool = False
    changed: bool = False
    mode: str = GROUP_MODE_ALL
    members: int = 0
    added: int = 0
    removed: int = 0
    truncated: bool = False


def _members_text(members: set[str]) -> tuple[str, bool]:
    ordered = sorted(token for token in members if token)
    text = "\n".join(ordered)
    if len(text) <= MAX_MEMBER_TEXT_CHARS:
        return text, False
    kept: list[str] = []
    length = 0
    for token in ordered:
        if length + len(token) + 1 > MAX_MEMBER_TEXT_CHARS:
            break
        kept.append(token)
        length += len(token) + 1
    return "\n".join(kept), True


def upsert_group_entry(
    raw_entries: object,
    *,
    platform_id: object,
    group_id: object,
    name: str | None = None,
    mode: str | None = None,
    enable: bool | None = None,
    add_members: Sequence[str] = (),
    remove_members: Sequence[str] = (),
) -> tuple[list[dict], GroupEdit]:
    """新增或更新一条群白名单，返回 (新列表, 变更说明)。

    ``mode``/``enable``/``name`` 为 ``None`` 时保留原值；新条目默认
    ``mode=all``、``enable=true``。成员按换行去重排序写入，超过长度上限时截断
    并在 :class:`GroupEdit` 里标记，绝不写出超长配置。
    """

    platform = valid_platform_id(platform_id)
    group = valid_group_id(group_id)
    if not platform or not group:
        raise ValueError("适配器 ID 或群号不合法")

    wanted_mode = mode
    if wanted_mode is not None:
        wanted_mode = normalize_group_mode(wanted_mode)
        if not wanted_mode:
            raise ValueError("群授权模式不合法")

    entries = _copy_entries(raw_entries)
    for item in entries:
        if _entry_key(item) != (platform, group):
            continue
        before = dict(item)
        item["__template_key"] = str(
            item.get("__template_key") or GROUP_TEMPLATE_KEY
        )
        item["platform_id"] = platform
        item["group_id"] = group
        if "group_name" not in item:
            item["group_name"] = ""
        if name is not None:
            item["group_name"] = " ".join(str(name).split())
        item["enable"] = (
            _as_bool(item.get("enable", True), True) if enable is None else bool(enable)
        )
        current_mode = normalize_group_mode(item.get("mode", GROUP_MODE_ALL))
        item["mode"] = wanted_mode or current_mode or GROUP_MODE_MEMBERS
        members = set(parse_whitelist(item.get("members", "")))
        added = {str(token).strip() for token in add_members if str(token).strip()}
        removed = {
            str(token).strip() for token in remove_members if str(token).strip()
        }
        added -= members
        members |= added
        members -= removed
        text, truncated = _members_text(members)
        item["members"] = text
        changed = before != item
        return entries, GroupEdit(
            created=False,
            changed=changed,
            mode=str(item["mode"]),
            members=len(members),
            added=len(added),
            removed=len(removed & set(parse_whitelist(before.get("members", "")))),
            truncated=truncated,
        )

    new_mode = wanted_mode or GROUP_MODE_MEMBERS
    members = {
        str(token).strip() for token in add_members if str(token).strip()
    }
    text, truncated = _members_text(members)
    entries.append(
        {
            "__template_key": GROUP_TEMPLATE_KEY,
            "group_name": " ".join(str(name or "").split()),
            "platform_id": platform,
            "group_id": group,
            "enable": True if enable is None else bool(enable),
            "mode": new_mode,
            "members": text,
        }
    )
    return entries, GroupEdit(
        created=True,
        changed=True,
        mode=new_mode,
        members=len(members),
        added=len(members),
        truncated=truncated,
    )


def remove_group_entry(
    raw_entries: object, *, platform_id: object, group_id: object
) -> tuple[list[dict], bool]:
    """删除一条群白名单；返回 (新列表, 是否删除)。"""

    platform = str(platform_id or "").strip()
    group = str(group_id or "").strip()
    entries = _copy_entries(raw_entries)
    kept = [
        item for item in entries if _entry_key(item) != (platform, group)
    ]
    return kept, len(kept) != len(entries)


def configured_group_entries(
    raw_entries: object, *, platform_id: object | None = None
) -> list[dict]:
    """按配置顺序返回群条目（可限定适配器 ID），用于列表与按序号删除。"""

    entries = _copy_entries(raw_entries)
    if platform_id is None:
        return entries
    platform = str(platform_id or "").strip()
    return [item for item in entries if _entry_key(item)[0] == platform]


def remove_group_entry_at(
    raw_entries: object, index: int
) -> tuple[list[dict], dict | None]:
    """按配置顺序删除第 ``index`` 条（1 起）；越界时返回 ``(原列表, None)``。"""

    entries = _copy_entries(raw_entries)
    if index < 1 or index > len(entries):
        return entries, None
    removed = entries.pop(index - 1)
    return entries, removed


def describe_group_entry(item: dict) -> str:
    """把一条群白名单条目压成单行展示文本，缺字段时也给出可读说明。"""

    platform_id = str(item.get("platform_id") or "").strip() or "（缺适配器 ID）"
    group_id = str(item.get("group_id") or "").strip() or "（缺群号）"
    name = " ".join(str(item.get("group_name") or "").split())
    label = f"{name}（{group_id}）" if name and name != group_id else group_id
    mode = normalize_group_mode(item.get("mode", GROUP_MODE_ALL))
    if not mode:
        return f"[{platform_id}] {label}：授权模式非法（谁都不能用）"
    text = f"[{platform_id}] {label}：{GROUP_MODE_LABELS[mode]}"
    if mode == GROUP_MODE_MEMBERS:
        text += f"，名单 {len(parse_whitelist(item.get('members', '')))} 人"
    if not _as_bool(item.get("enable", True), True):
        text += "（已禁用）"
    return text


def upsert_account_user(
    raw_entries: object,
    *,
    platform_id: object,
    user_id: object,
    users_field: str = "users",
    template_key: str = ACCOUNT_TEMPLATE_KEY,
    enable: bool = True,
) -> tuple[list[dict], bool, bool]:
    """把用户加入账号白名单；返回 (新列表, 是否新建条目, 是否新增用户)。

    条目已存在时只补用户，不动 ``enable``；新建时写入 ``__template_key``，并
    保留 ``users_field`` 以外的既有字段。
    """

    platform = valid_platform_id(platform_id)
    user = str(user_id or "").strip()
    if not platform or not user:
        raise ValueError("适配器 ID 或用户 ID 不合法")

    entries = _copy_entries(raw_entries)
    for item in entries:
        if _entry_key(item)[0] != platform:
            continue
        before = dict(item)
        item["__template_key"] = str(item.get("__template_key") or template_key)
        item["platform_id"] = platform
        if "enable" not in item:
            item["enable"] = True
        users = parse_whitelist(item.get(users_field, ""))
        added = user not in users
        users.add(user)
        text, _ = _members_text(users)
        item[users_field] = text
        return entries, False, added or before != item

    entries.append(
        {
            "__template_key": template_key,
            "platform_id": platform,
            "enable": bool(enable),
            users_field: user,
        }
    )
    return entries, True, True


def remove_account_user(
    raw_entries: object,
    *,
    platform_id: object,
    user_id: object,
    users_field: str = "users",
) -> tuple[list[dict], bool]:
    """从账号白名单里移除用户；返回 (新列表, 是否移除)。"""

    platform = str(platform_id or "").strip()
    user = str(user_id or "").strip()
    entries = _copy_entries(raw_entries)
    removed = False
    for item in entries:
        if _entry_key(item)[0] != platform:
            continue
        users = parse_whitelist(item.get(users_field, ""))
        if user in users:
            users.discard(user)
            text, _ = _members_text(users)
            item[users_field] = text
            removed = True
    return entries, removed


def add_whitelist_token(raw_text: object, token: object) -> str:
    """把用户追加进旧的 ``qq_whitelist`` 文本（换行分隔），已存在则原样返回。"""

    tokens = parse_whitelist(raw_text)
    value = str(token or "").strip()
    if value:
        tokens.add(value)
    return "\n".join(sorted(tokens))


def remove_whitelist_token(raw_text: object, token: object) -> str:
    """从 ``qq_whitelist`` 文本里去掉一个用户；不存在时原样返回。"""

    tokens = parse_whitelist(raw_text)
    tokens.discard(str(token or "").strip())
    return "\n".join(sorted(tokens))


# --------------------------------------------------------------------- 会话解析


def parse_group_umo(umo: object) -> tuple[str, str] | None:
    """把 ``适配器ID:GroupMessage:群号`` 拆成 ``(platform_id, group_id)``。

    只接受群聊/频道类型；私聊 UMO（``FriendMessage``）返回 ``None``，这样
    ``/生图授权 群`` 的会话列表不会把私聊当成群。
    """

    text = str(umo or "").strip()
    parts = text.split(":")
    if len(parts) < 3:
        return None
    platform_id = parts[0].strip()
    message_type = parts[1].strip().lower()
    group_id = ":".join(parts[2:]).strip()
    if not platform_id or not group_id:
        return None
    if message_type not in GROUP_MESSAGE_TYPES:
        return None
    return platform_id, group_id


@dataclass(frozen=True, slots=True)
class GroupSession:
    """从会话记录里自动读出来的一条群聊会话。"""

    platform_id: str
    platform_name: str
    group_id: str
    title: str = ""
    updated_at: int = 0
    configured: bool = False

    @property
    def label(self) -> str:
        title = " ".join(str(self.title or "").split())
        if title and title != self.group_id:
            return f"{title}（{self.group_id}）"
        return self.group_id


# --------------------------------------------------------------------- 回复文案


def build_acl_usage() -> str:
    """``/生图授权`` 的完整用法；管理员在群里发裸命令即可看到。"""

    return (
        f"生图授权（管理员）用法：{ACL_COMMAND} [子指令]\n"
        f"本群：把当前群加入白名单，群内所有人可用（{ACL_COMMAND} 本群 指定 "
        "改为仅指定成员）\n"
        f"成员：自动读取本群成员列表（{ACL_COMMAND} 成员 1 3 或 "
        f"{ACL_COMMAND} 成员 @某人）\n"
        f"群：自动读取最近的群聊会话（{ACL_COMMAND} 群 2 把第 2 个群加白名单）\n"
        f"我：把你自己加入当前 QQ 账号的用户白名单\n"
        f"列表：查看当前授权配置\n"
        f"移除 本群 / 移除 我 / 移除 群 <序号>：撤销授权"
    )


def build_session_summary(
    *,
    platform_name: str,
    platform_id: str,
    group_id: str,
    sender_id: str,
    sender_name: str,
    decision: AccessDecision,
    group_entry: GroupEntry | None,
    admins: bool,
) -> str:
    """裸 ``/生图授权`` 的当前会话摘要：把自动读到的会话 ID 直接回显。"""

    lines = ["当前会话："]
    lines.append(f"平台：{platform_name or '未知'}；适配器 ID：{platform_id or '未知'}")
    lines.append(
        f"群号/群 OpenID：{group_id}" if group_id else "私聊会话：无群号"
    )
    lines.append(
        f"发送者：{sender_name}（{sender_id}）" if sender_name
        else f"发送者：{sender_id}"
    )
    if decision.allowed:
        source = {
            "group-all": "本群白名单（群内所有人可用）",
            "group-members": "本群白名单（指定成员）",
            "account-user": "当前 QQ 账号的用户白名单",
            "user": "全局 QQ 白名单",
        }.get(decision.source, decision.source or "已授权")
        lines.append(f"当前授权：可用（{source}）")
    else:
        lines.append(f"当前授权：不可用（{decision.message}）")
    if group_entry is not None:
        lines.append(
            f"本群配置：{group_entry.mode_label}，名单 {len(group_entry.members)} 人"
        )
    lines.append(f"管理员：{'是' if admins else '否'}")
    lines.append("")
    lines.append(build_acl_usage())
    return "\n".join(lines)


def build_member_list_text(
    *,
    group_label: str,
    mode: str,
    rows: Sequence[tuple[str, str]],
    members: frozenset[str],
    auto: bool,
    pending: Sequence[tuple[str, str]] = (),
) -> str:
    """``/生图授权 成员`` 的成员列表：序号、昵称、是否已在名单内。

    能自动拉取成员时以自动列表为准（序号即该列表）；不能拉取时退回「最近尝试
    使用但被拒绝的成员」，并明确说明序号来源，避免把两种列表搞混。
    """

    mode = normalize_group_mode(mode) or GROUP_MODE_MEMBERS
    lines = [f"本群成员（{group_label}）：{GROUP_MODE_LABELS[mode]}"]
    if auto:
        listed = list(rows)[:MAX_LISTED_MEMBERS]
        lines.append("自动读取的群成员：")
        for index, (user_id, nickname) in enumerate(listed, start=1):
            name = " ".join(str(nickname or "").split()) or "未知名"
            mark = "✓ 已在名单" if user_id in members else "—"
            lines.append(f"{index}. {name}（{user_id}）{mark}")
        if len(rows) > len(listed):
            lines.append(f"…还有 {len(rows) - len(listed)} 人未显示")
        if pending:
            names = "、".join(
                f"{' '.join(str(name or '').split()) or '未知名'}"
                for _uid, name in list(pending)[:5]
            )
            lines.append(f"最近被拒绝的成员：{names}")
    else:
        lines.append(
            "当前平台无法自动读取成员列表；下面是最近尝试使用但未授权的成员。"
        )
        listed = list(pending)[:MAX_LISTED_MEMBERS]
        for index, (user_id, nickname) in enumerate(listed, start=1):
            name = " ".join(str(nickname or "").split()) or "未知名"
            lines.append(f"{index}. {name}（{user_id}）")
        if not listed:
            lines.append("暂无记录；让成员先在群里发一次 /文生图 后再看。")
        elif len(pending) > len(listed):
            lines.append(f"…还有 {len(pending) - len(listed)} 人未显示")
    lines.append(
        f"添加：{ACL_COMMAND} 成员 <序号或ID>（可一次写多个，最多 "
        f"{MAX_APPLY_MEMBERS} 个）"
    )
    lines.append(f"改为群内所有人可用：{ACL_COMMAND} 本群 全部")
    return "\n".join(lines)


def build_group_session_text(*, rows: Sequence[GroupSession]) -> str:
    """``/生图授权 群`` 的会话列表，序号可直接用于加白名单。"""

    lines = ["最近的群聊会话（自动读取）："]
    listed = list(rows)[:MAX_LISTED_GROUPS]
    for index, session in enumerate(listed, start=1):
        mark = "✓ 已在白名单" if session.configured else "—"
        lines.append(
            f"{index}. [{session.platform_name}] {session.label} {mark}"
        )
    if len(rows) > len(listed):
        lines.append(f"…还有 {len(rows) - len(listed)} 个群未显示")
    if not rows:
        lines.append("没有读到群聊会话；请先在该群里发一次消息再试。")
    lines.append(f"添加：{ACL_COMMAND} 群 <序号>（加「指定」表示仅指定成员）")
    return "\n".join(lines)


def build_acl_overview(
    *,
    account_rows: Sequence[tuple[str, str, int]],
    group_entries: Sequence[dict],
    admins: frozenset[str],
    legacy_users: int,
) -> str:
    """``/生图授权 列表``：账号独立白名单、群白名单与管理员汇总。

    ``group_entries`` 用原始配置条目（而不是解析结果），保证列表里的序号与
    ``移除 群 <序号>`` 完全对应，解析失败的条目也能看见并删除。
    """

    lines = ["当前生图授权："]
    if account_rows:
        lines.append("账号独立白名单（按适配器 ID）：")
        for index, (label, platform_id, count) in enumerate(
            list(account_rows)[:MAX_LISTED_ACL_ENTRIES], start=1
        ):
            lines.append(f"{index}. {label} {platform_id}：{count} 人")
    else:
        lines.append(f"账号独立白名单：未配置，沿用全局白名单（{legacy_users} 人）")
    if group_entries:
        lines.append("群白名单：")
        for index, item in enumerate(
            list(group_entries)[:MAX_LISTED_ACL_ENTRIES], start=1
        ):
            lines.append(f"{index}. {describe_group_entry(item)}")
        if len(group_entries) > MAX_LISTED_ACL_ENTRIES:
            lines.append(
                f"…还有 {len(group_entries) - MAX_LISTED_ACL_ENTRIES} 个群未显示"
            )
    else:
        lines.append("群白名单：未配置（群聊按用户白名单判定）")
    if admins:
        lines.append(f"额外授权管理员：{len(admins)} 个")
    else:
        lines.append("额外授权管理员：未配置（仅 AstrBot 管理员可用）")
    lines.append(f"删除群：{ACL_COMMAND} 移除 群 <序号>")
    return "\n".join(lines)


def build_acl_change_text(
    *,
    action: str,
    group_label: str = "",
    edit: GroupEdit | None = None,
    detail: str = "",
) -> str:
    """一次授权写入后的简短回执；数字只说明改了多少，不回显用户标识。"""

    if detail:
        return detail
    if edit is None:
        return "已更新授权配置。"
    suffix = "" if edit.changed else "（配置未变化）"
    if edit.truncated:
        suffix += "；成员过多已截断"
    mode_label = GROUP_MODE_LABELS.get(edit.mode, edit.mode)
    if action == ACTION_GROUP:
        return (
            f"已加入本群白名单：{group_label}；{mode_label}{suffix}"
        )
    if action == ACTION_MEMBERS:
        return (
            f"已更新本群成员白名单：{group_label}；"
            f"当前 {edit.members} 人（本次新增 {edit.added}）"
            f"，{mode_label}{suffix}"
        )
    return f"已更新授权：{group_label}；{mode_label}{suffix}"
