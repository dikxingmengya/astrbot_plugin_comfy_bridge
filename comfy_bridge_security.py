"""纯函数安全工具：鉴权、白名单、QQ 官方账号模板、指令/下载 ID 解析与图片检查。

这个模块刻意不导入 astrbot / aiohttp，方便直接用 unittest 覆盖消息边界。
"""

from __future__ import annotations

import hmac
import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

# QQ 指令长度按字符限制；协议层的上限在队列里再检查一次，防止其他客户端绕过。
MAX_PROMPT_CHARS = 400
MIN_TOKEN_LENGTH = 24
MAX_TOKEN_LENGTH = 512

# 用户可见指令名统一放在这里，用法索引与菜单按钮共用同一份拼写。
GENERATE_COMMAND = "/文生图"
GENERATE_ALIAS = "/生图"
MENU_COMMAND = "/生图菜单"
LIST_COMMAND = "/生图列表"
DOWNLOAD_COMMAND = "/生图下载"
STATUS_COMMAND = "/生图状态"
PARAMS_COMMAND = "/生图参数"
USAGE_COMMAND = "/生图用法"

# 命令层用可读值；协议层的 animagine_v4 / fast_hands 等由 main 映射，服务端不
# 参与任何提示词拼接。
DEFAULT_GENERATION_MODEL = "v4"
DEFAULT_GENERATION_PROFILE = "fast-hands"
GENERATION_MODELS = frozenset({"v4", "v3.1", "realvisxl"})
GENERATION_PROFILES = frozenset({"fast", "fast-hands", "hd-hands"})
REALVISXL_MODEL = "realvisxl"
REALVISXL_PROFILE = "fast"

GENERATE_USAGE = (
    "默认 v4 + fast-hands + 系统质量词；参数必须写在正文前。\n"
    "用法：/文生图 [--model v4|v3.1|realvisxl] "
    "[--profile fast|fast-hands|hd-hands] [--no-system] <提示词> [-负面词]\n"
    "短开关：-v4 -v31 -realvisxl -fast -fast-hands -hd-hands -no-system"
    "（可组合，必须写在正文前）；realvisxl 仅支持 fast。\n"
    "负面：正文后写「 -模糊」或「- 模糊」；只写「-模糊」表示仅负面。"
    "完整说明：/生图参数；指令索引：/生图用法"
)

# ``/生图参数`` 的正文；菜单不再重复这些内容。参数名/取值/短开关保持英文，
# 只把必要说明写成中文。至少给出短、长各一条示例，并明确参数写在正文前。
GENERATE_PARAM_HELP = (
    "文生图参数（默认 v4 + fast-hands + 系统质量词）\n"
    "用法：/文生图 [参数] <提示词> [-负面词]\n"
    "所有参数写在提示词前面，可组合。\n"
    "长参数：--model v4|v3.1|realvisxl；"
    "--profile fast|fast-hands|hd-hands；--no-system（关闭系统质量词）；--visible-text（保留画面文字）。\n"
    "短开关：-v4 / -v31 / -realvisxl；"
    "-fast / -fast-hands / -hd-hands；-no-system。\n"
    "v4、v3.1 均支持 fast / fast-hands / hd-hands 三档；"
    "realvisxl 仅支持 fast。\n"
    "负面：正文后写 -模糊 或 - 模糊；"
    "仅负面写 /文生图 -模糊 或 /文生图 - 模糊。\n"
    "词内连字符保持：blue-haired 不会被拆开。\n"
    "短例：/文生图 -v31 -fast-hands 少女 -模糊\n"
    "长例：/文生图 --model v3.1 --profile fast --no-system "
    "blue-haired 少女 - 模糊,低质量"
)


def _short_user_text(value: object, limit: int = 32) -> str:
    """把用户提供的短片段压成一行并限长，避免错误提示回显整段正文。"""

    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


# 动漫/写实底模只认英文标签：中文留在提示词里等于噪声，会画出与描述无关的图。
# 这里只做「有没有中文」的判断，真正的翻译由调用方交给会话模型完成。
_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"
)


def contains_cjk(value: object) -> bool:
    """文本里是否含中日韩字符（含全角标点之外的表意文字与假名/谚文）。"""

    return bool(_CJK_RE.search(str(value or "")))


def needs_prompt_rewrite(value: object) -> bool:
    """该字段是否需要改写成英文标签：含 CJK，或某个逗号分段超过 4 个词。"""

    text = str(value or "")
    if not text.strip():
        return False
    if contains_cjk(text):
        return True
    return any(len(part.split()) >= 5 for part in text.split(","))



def build_usage_hint(command: str) -> str:
    """返回可手动发送的用法指令，例如 ``/生图用法 ? 文生图``。"""

    target = str(command or "").strip().lstrip("/／").strip() or "文生图"
    return f"查看用法：{USAGE_COMMAND} ? {target}"


@dataclass(frozen=True, slots=True)
class UsageTopic:
    """一条用户可见指令的索引行与详细用法。"""

    key: str
    aliases: tuple[str, ...]
    index_line: str
    detail: str


USAGE_TOPICS: tuple[UsageTopic, ...] = (
    UsageTopic(
        key="文生图",
        aliases=("文生图", "生图"),
        index_line=(
            "/文生图 [参数] <提示词> [-负面词]（别名 /生图）："
            "提交文生图任务"
        ),
        # 文生图详情直接复用参数指令的完整说明，保持历史文案不变。
        detail=GENERATE_PARAM_HELP,
    ),
    UsageTopic(
        key="生图菜单",
        aliases=("生图菜单", "文生图菜单", "菜单"),
        index_line="/生图菜单（别名 /文生图菜单）：打开生图快捷菜单",
        detail=(
            "生图菜单：/生图菜单（别名 /文生图菜单）\n"
            "用途：打开生图快捷菜单；QQ 官方发 Markdown + 按钮，"
            "其他平台或发送失败时发纯文本。\n"
            "预设按钮只填入英文参数模板，需补提示词后发送；"
            "导航按钮点击即发送。"
        ),
    ),
    UsageTopic(
        key="生图列表",
        aliases=("生图列表", "列表"),
        index_line="/生图列表 [页码]：查看本人生图任务，页码从 1 开始",
        detail=(
            "生图列表：/生图列表 [页码]\n"
            "用途：查看本人在保留期内的任务，活动任务优先。\n"
            "页码：从 1 开始的正整数；省略时查看第 1 页。"
        ),
    ),
    UsageTopic(
        key="生图下载",
        aliases=("生图下载", "下载"),
        index_line=(
            "/生图下载 <任务ID>：获取本人原图短时下载链接"
            "（8 位短 ID 或完整编号）"
        ),
        detail=(
            "生图下载：/生图下载 <任务ID>\n"
            "用途：下载本人生成的原始 PNG/JPEG 图片，不缩放、不重编码。\n"
            "任务 ID：/生图列表 里的 8 位短 ID，或完整 32 位编号；"
            "短 ID 命中多个本人任务时会提示改用完整编号。\n"
            "限制：只能下载本人已完成且在保留期内的任务；"
            "下载链接 5 分钟内有效。需要管理员配置 public_result_base_url。"
        ),
    ),
    UsageTopic(
        key="生图领取",
        aliases=("生图领取", "领取"),
        index_line=(
            "/生图领取 <任务ID>：审核通过且自动发送失败后，"
            "本人在原会话补领图片"
        ),
        detail=(
            "生图领取：/生图领取 <任务ID>\n"
            "用途：审核通过后自动发送失败时，由原用户在同一会话补领图片。\n"
            "限制：只能领取本人、同一会话、审核已通过且尚未成功发送的任务；"
            "待审或已驳回的任务不能领取。"
        ),
    ),
    UsageTopic(
        key="生图待审",
        aliases=("生图待审", "待审"),
        index_line=(
            "/生图待审 [任务ID]：审核人私聊查看待审列表，"
            "或按任务获取照片和通过/驳回按钮"
        ),
        detail=(
            "生图待审：/生图待审 [短ID或完整ID]\n"
            "用途：裸命令只列出已就绪的待审任务和用法；"
            "带任务 ID 时用审核人自己的真实私聊事件发送该任务的照片和"
            "通过/驳回按钮，每张图需逐个获取。\n"
            "限制：只允许配置的审核私聊 UMO 使用；其他人发送会被拒绝。"
        ),
    ),
    UsageTopic(
        key="生图审核",
        aliases=("生图审核", "审核"),
        index_line=(
            "/生图审核 <任务ID> approve|reject："
            "审核人通过或驳回待审图片"
        ),
        detail=(
            "生图审核：/生图审核 <完整ID或唯一短ID> approve|reject\n"
            "用途：审核私聊收件人通过或驳回一张待审图片。\n"
            "任务 ID 可填 /生图待审 显示的短 ID 或完整 32 位编号；"
            "同一任务只会被决定一次。"
        ),
    ),
    UsageTopic(
        key="生图状态",
        aliases=("生图状态", "状态"),
        index_line="/生图状态：查看服务、工作器与本人队列状态",
        detail=(
            "生图状态：/生图状态\n"
            "用途：查看生图服务、工作器在线情况和本人任务汇总。"
        ),
    ),
    UsageTopic(
        key="生图参数",
        aliases=("生图参数", "文生图参数", "参数"),
        index_line="/生图参数（别名 /文生图参数）：查看完整文生图参数说明",
        detail=(
            "生图参数：/生图参数（别名 /文生图参数）\n"
            "用途：查看完整文生图参数说明，包括默认档位、英文长短参数、"
            "正负词写法和示例。\n"
            "与 /生图用法 ? 文生图 返回同一份参数说明。"
        ),
    ),
    UsageTopic(
        key="生图用法",
        aliases=("生图用法", "文生图用法", "用法"),
        index_line=(
            "/生图用法 [指令|?]（别名 /文生图用法）："
            "列出全部指令或查看指定指令用法"
        ),
        detail=(
            "生图用法：/生图用法 [指令|?]（别名 /文生图用法）\n"
            "用途：不带参数或只写 ? 时列出全部用户指令；"
            "指定指令名时返回该指令的具体用法。\n"
            "指令名可带前导 /，例如 /生图用法 ? 文生图 或 "
            "/生图用法 /生图列表。"
        ),
    ),
    UsageTopic(
        key="生图授权",
        aliases=("生图授权", "授权"),
        index_line=(
            "/生图授权 [本群|成员|群|我|列表|移除]（别名 /生图权限）："
            "管理员把群/成员/账号加入白名单"
        ),
        detail=(
            "生图授权：/生图授权 [子指令]（别名 /生图权限）\n"
            "用途：管理员在群里直接授权，自动读取适配器 ID、群号、群成员与"
            "群聊会话，不需要手填 UID。\n"
            "本群 [全部|指定]：把当前群加入白名单，群内所有人可用，或改为仅"
            "指定成员可用。\n"
            "成员 [序号|@某人|ID]：自动读取本群成员；带参数时写入本群成员"
            "名单。\n"
            "群 [序号]：从会话记录自动列出群聊，指定序号即加入白名单。\n"
            "我：把你自己加入当前 QQ 账号的用户白名单；"
            "列表：查看当前授权；\n"
            "移除 本群 / 移除 我 / 移除 群 <序号>：撤销授权。\n"
            "限制：只允许 AstrBot 管理员或插件配置里「额外授权管理员」使用。"
        ),
    ),
)

_USAGE_TOPIC_BY_ALIAS = {
    alias: topic
    for topic in USAGE_TOPICS
    for alias in (topic.key, *topic.aliases)
}

_WHITELIST_SEPARATORS = re.compile(r"[\s,，;；]+")
_NEW_GENERATE_RE = re.compile(
    r"^\s*[/／]?\s*(?P<command>文生图|生图)(?=$|[\s:：])"
    r"[\s:：]*(?P<rest>.*)$",
    re.DOTALL,
)
_STATUS_RE = re.compile(r"^\s*[/／]?\s*生图状态\s*$")
_LIST_RE = re.compile(
    r"^\s*[/／]?\s*生图列表(?:\s+(?P<page>[0-9]+))?\s*$"
)
_LIST_COMMAND_RE = re.compile(
    r"^\s*[/／]?\s*生图列表(?P<rest>.*)$", re.DOTALL
)
_DOWNLOAD_RE = re.compile(
    r"^\s*[/／]?\s*生图下载(?=$|[\s:：])(?P<rest>.*)$", re.DOTALL
)
_DOWNLOAD_REF_RE = re.compile(r"^(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{32})$")
_USAGE_RE = re.compile(
    r"^\s*[/／]?\s*(?P<command>生图用法|文生图用法)"
    r"(?=$|[\s:：])(?P<rest>.*)$",
    re.DOTALL,
)
_TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")

# 正文后的第一个单连字符是正负分隔；排除「--」开头的参数 token，避免把误放到
# 正文后面的双横线参数当成负面词。连字符前必须是行首或空白，因此 blue-haired
# 这类词内连字符不会被拆开。
_NEGATIVE_SEPARATOR_RE = re.compile(
    r"(?:^|\s)-(?!-)\s*(?P<negative>\S.*)", re.DOTALL
)
# 双横线参数只允许出现在正文前；正文/正面部分里的独立 --token 是误用。
_MISPLACED_LONG_FLAG_RE = re.compile(r"(?:^|\s)--")

_SHORT_FLAGS: dict[str, tuple[str, object]] = {
    "-v4": ("model", "v4"),
    "-v31": ("model", "v3.1"),
    "-realvisxl": ("model", "realvisxl"),
    "-fast": ("profile", "fast"),
    "-fast-hands": ("profile", "fast-hands"),
    "-hd-hands": ("profile", "hd-hands"),
    "-no-system": ("system_prompt", False),
}
_LONG_VALUE_FLAGS = {
    "--model": ("model", GENERATION_MODELS),
    "--profile": ("profile", GENERATION_PROFILES),
}


class GenerateCommandError(ValueError):
    """``/文生图`` 参数错误。

    ``detail`` 只保存具体错处；``str(exc)`` 仍带可复制用法指令，兼容历史调用。
    富消息发送方使用 ``detail``，自行附加「查看用法/菜单」按钮和纯文本兜底入口。
    """

    def __init__(self, detail: str) -> None:
        self.detail = str(detail)
        super().__init__(build_generate_error(self.detail))


@dataclass(slots=True, frozen=True)
class GenerateCommand:
    """一条已解析、尚未映射到协议字段的文生图指令。"""

    command: str
    prompt: str
    negative: str
    model: str
    profile: str
    system_prompt: bool
    visible_text: bool = False


def build_generate_error(detail: str) -> str:
    """拼出生成指令的错误回复：具体错处 + 可手动发送的用法命令。"""

    return f"{detail}\n{build_usage_hint('文生图')}"


def _usage_error(detail: str) -> GenerateCommandError:
    return GenerateCommandError(detail)


def _first_token(text: str) -> tuple[str | None, str]:
    """取一个以空白分隔的 token 和去前导空白的剩余文本。"""

    match = re.match(r"\S+", text)
    if not match:
        return None, ""
    return match.group(0), text[match.end() :].lstrip()


def _split_negative(body: str) -> tuple[str, str]:
    """按正文后的第一个「 -」拆出正面与负面；负面文本不二次解析。"""

    match = _NEGATIVE_SEPARATOR_RE.search(body)
    if not match:
        return body.strip(), ""
    positive = body[: match.start()].strip()
    negative = match.group("negative").strip()
    return positive, negative


def parse_generate_command(message_str: object) -> GenerateCommand | None:
    """解析 ``/文生图`` 或兼容别名 ``/生图``。

    不是生图指令时返回 ``None``；是生图指令但参数/取值不合法时抛出
    :class:`GenerateCommandError`，其文本是简短用法。只把**正文前**的精确短开关
    当作参数，正文里的单连字符按正负分隔或普通文本处理；双横线参数放错位置会
    直接报用法，不会静默混进提示词。
    """

    if not isinstance(message_str, str):
        return None
    match = _NEW_GENERATE_RE.match(message_str)
    if not match:
        return None

    values: dict[str, object] = {
        "model": DEFAULT_GENERATION_MODEL,
        "profile": DEFAULT_GENERATION_PROFILE,
        "system_prompt": True,
    }
    seen: set[str] = set()
    body = match.group("rest").lstrip()

    def set_value(key: str, value: object, token: str) -> None:
        if key in seen:
            raise _usage_error(f"参数重复：{_short_user_text(token)}")
        seen.add(key)
        values[key] = value

    while body:
        if body.startswith("--"):
            token, remainder = _first_token(body)
            assert token is not None
            if token == "--visible-text":
                set_value("visible_text", True, token)
                body = remainder
                continue
            if token == "--no-system":
                set_value("system_prompt", False, token)
                body = remainder
                continue
            if token in _LONG_VALUE_FLAGS:
                key, allowed = _LONG_VALUE_FLAGS[token]
                value, remainder = _first_token(remainder)
                if (
                    value is None
                    or value in {"--no-system", "--visible-text"}
                    or value in _LONG_VALUE_FLAGS
                    or value in _SHORT_FLAGS
                ):
                    raise _usage_error(f"{token} 缺少取值")
                if value not in allowed:
                    choices = "|".join(sorted(allowed))
                    raise _usage_error(
                        f"{token} 取值不合法：{_short_user_text(value)}；"
                        f"只支持 {choices}"
                    )
                set_value(key, value, token)
                body = remainder
                continue
            raise _usage_error(f"未知参数：{_short_user_text(token)}")

        token, remainder = _first_token(body)
        assert token is not None
        if token in _SHORT_FLAGS:
            key, value = _SHORT_FLAGS[token]
            set_value(key, value, token)
            body = remainder
            continue
        # 不是精确已知短开关：正文开始（可能是「-模糊」这种仅负面写法）。
        break

    positive, negative = _split_negative(body)
    if _MISPLACED_LONG_FLAG_RE.search(positive):
        raise _usage_error("双横线参数必须写在正文前")
    if not positive and not negative:
        raise _usage_error("提示词不能为空")

    model = str(values["model"])
    profile = str(values["profile"])
    if model == REALVISXL_MODEL:
        if "profile" not in seen:
            profile = REALVISXL_PROFILE
        elif profile != REALVISXL_PROFILE:
            raise _usage_error("realvisxl 仅支持 --profile fast / -fast")
    return GenerateCommand(
        command=match.group("command"),
        prompt=positive,
        negative=negative,
        model=model,
        profile=profile,
        system_prompt=bool(values["system_prompt"]),
        visible_text=bool(values.get("visible_text")),
    )


MAX_CAPABILITIES = 16
MAX_CAPABILITY_CHARS = 64


def parse_capabilities(raw: object) -> tuple[str, ...]:
    """校验 claim 里可选的 ``capabilities`` 字符串数组。

    缺省（``None``）返回空元组，表示老客户端；未知能力值保留但会被队列忽略。
    非数组、非字符串、空值、超长或含控制字符都抛 ``ValueError``，由服务端转成
    400，避免把畸形能力声明悄悄当成“支持”。
    """

    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("capabilities must be an array of strings")
    if len(raw) > MAX_CAPABILITIES:
        raise ValueError(
            f"capabilities must contain at most {MAX_CAPABILITIES} values"
        )
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("capabilities must be an array of strings")
        if not item or item.strip() != item:
            raise ValueError("capabilities values must be non-empty strings")
        if len(item) > MAX_CAPABILITY_CHARS:
            raise ValueError(
                f"capabilities values must be at most {MAX_CAPABILITY_CHARS} characters"
            )
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in item):
            raise ValueError("capabilities values must not contain control characters")
        if item not in result:
            result.append(item)
    return tuple(result)


def parse_whitelist(raw: object) -> set[str]:
    """把配置里的白名单拆成 QQ 用户 ID 集合。

    空白名单返回空集合，调用方必须把它解释为“功能禁用”，而不是“允许所有人”。
    支持换行、逗号、中文逗号、分号和空白分隔。
    """

    if raw is None:
        return set()
    if isinstance(raw, (list, tuple, set)):
        text = "\n".join(str(item) for item in raw)
    else:
        text = str(raw)
    return {
        item.strip()
        for item in _WHITELIST_SEPARATORS.split(text)
        if item and item.strip()
    }


def is_user_allowed(sender_id: object, whitelist: set[str]) -> bool:
    """空白名单默认禁用；非空时只允许精确匹配的 QQ 用户。"""

    if not whitelist:
        return False
    return str(sender_id or "").strip() in whitelist


@dataclass(frozen=True, slots=True)
class OfficialAccount:
    """一个 QQ 官方适配器账号的独立启用状态与用户 OpenID 白名单。"""

    platform_id: str
    enable: bool
    whitelist: frozenset[str]


@dataclass(frozen=True, slots=True)
class OfficialAccountConfig:
    """``qq_official_accounts`` 的解析结果。

    ``accounts is None`` 表示没有配置账号条目，应沿用旧的 ``qq_whitelist``；
    否则（包括空字典）表示已进入账号独立模式，官方只允许明确匹配的账号。
    """

    accounts: dict[str, OfficialAccount] | None
    diagnostics: tuple[str, ...] = ()


def _account_bool(value: object, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


_PLATFORM_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")


def _valid_platform_id(value: object) -> str:
    """适配器 ID 只接受可见 ASCII 标识符；空/控制/Unicode 伪装一律拒绝。"""

    text = str(value or "").strip()
    if not _PLATFORM_ID_RE.fullmatch(text):
        return ""
    return text


def parse_official_accounts(raw: object) -> OfficialAccountConfig:
    """解析 ``template_list`` 形式的 QQ 官方账号配置。

    - ``None`` 或空列表：返回 ``accounts=None``，沿用旧 ``qq_whitelist``。
    - 非空列表：进入账号独立模式。缺少/非法 ``platform_id``、重复 ID、被禁用
      或缺少 OpenID 白名单的条目一律不加入映射，并由诊断信息说明原因。
    - 诊断只包含条目序号和原因，不包含任何 OpenID（也不回显 platform_id），
      避免把用户身份写进日志。
    """

    if raw is None or raw == "" or (
        isinstance(raw, (list, tuple)) and len(raw) == 0
    ):
        return OfficialAccountConfig(accounts=None)

    diagnostics: list[str] = []
    if not isinstance(raw, (list, tuple)):
        return OfficialAccountConfig(
            accounts={},
            diagnostics=("QQ 官方账号配置不是列表，已按“无可用账号”处理",),
        )

    entries = list(raw)
    parsed_ids: list[str] = []
    for index, item in enumerate(entries, start=1):
        if not isinstance(item, dict):
            diagnostics.append(f"第 {index} 个 QQ 官方账号条目格式不合法，已忽略")
            parsed_ids.append("")
            continue
        platform_id = _valid_platform_id(item.get("platform_id"))
        if not platform_id:
            diagnostics.append(f"第 {index} 个 QQ 官方账号缺少合法适配器 ID，已忽略")
            parsed_ids.append("")
            continue
        parsed_ids.append(platform_id)

    counts: dict[str, int] = {}
    for platform_id in parsed_ids:
        if platform_id:
            counts[platform_id] = counts.get(platform_id, 0) + 1

    accounts: dict[str, OfficialAccount] = {}
    for index, item in enumerate(entries, start=1):
        if not isinstance(item, dict):
            continue
        platform_id = _valid_platform_id(item.get("platform_id"))
        if not platform_id:
            continue
        if counts.get(platform_id, 0) > 1:
            diagnostics.append(
                f"第 {index} 个 QQ 官方账号适配器 ID 重复，已安全拒绝"
            )
            continue
        if not _account_bool(item.get("enable", True), True):
            diagnostics.append(f"第 {index} 个 QQ 官方账号已禁用，已忽略")
            continue
        raw_openids = item.get("user_openids", "")
        if raw_openids is None:
            raw_openids = ""
        if not isinstance(raw_openids, (str, list, tuple, set)):
            diagnostics.append(
                f"第 {index} 个 QQ 官方账号 OpenID 白名单格式不合法，已忽略"
            )
            continue
        whitelist = parse_whitelist(raw_openids)
        if not whitelist:
            diagnostics.append(
                f"第 {index} 个 QQ 官方账号缺少 OpenID 白名单，已忽略"
            )
            continue
        accounts[platform_id] = OfficialAccount(
            platform_id=platform_id,
            enable=True,
            whitelist=frozenset(whitelist),
        )

    # 去重诊断：重复 ID 的每个条目都会命中，保留一条即可；不输出 ID。
    unique_diagnostics: list[str] = []
    for message in diagnostics:
        if message not in unique_diagnostics:
            unique_diagnostics.append(message)
    return OfficialAccountConfig(
        accounts=accounts,
        diagnostics=tuple(unique_diagnostics),
    )


def official_account_allowed(
    config: OfficialAccountConfig,
    platform_id: object,
    sender_id: object,
) -> bool:
    """账号独立模式下，判断 platform_id + sender 是否被明确允许。"""

    if config.accounts is None:
        return False
    account = config.accounts.get(str(platform_id or "").strip())
    if account is None or not account.enable:
        return False
    return is_user_allowed(sender_id, set(account.whitelist))


def extract_prompt(message_str: object) -> str:
    """兼容旧调用：返回 ``/生图`` / ``/文生图`` 的正面提示词（不含参数/负面词）。

    这里不使用 ``startswith`` 截断，避免把 ``生图状态`` 误判成生图命令。参数
    解析失败时返回空串；新代码应使用 :func:`parse_generate_command` 取得错误
    与完整字段。
    """

    try:
        parsed = parse_generate_command(message_str)
    except GenerateCommandError:
        return ""
    return parsed.prompt if parsed is not None else ""


def is_status_command(message_str: object) -> bool:
    return isinstance(message_str, str) and bool(_STATUS_RE.match(message_str))


def parse_list_page_request(
    message_str: object,
) -> tuple[int | None, str | None]:
    """解析 ``/生图列表 [页码]``，返回 ``(页码, 错误详情)``。

    合法时错误为 ``None``，省略页码默认第 1 页。非法页码返回具体错处
    （0、负数、非数字、额外参数等），由调用方补上用法指令；这样列表错误也能
    只回复出错的位置，而不是整段用法。与 ``/生图`` 一样兼容可选的半角/全角
    斜杠。
    """

    if not isinstance(message_str, str):
        return None, "列表指令格式不合法"
    match = _LIST_COMMAND_RE.match(message_str)
    if not match:
        return None, "列表指令格式不合法"
    raw_rest = match.group("rest")
    if raw_rest and not raw_rest[0].isspace():
        return (
            None,
            f"页码不合法：{_short_user_text(raw_rest, 24)}；"
            "页码前需要空格",
        )
    rest = raw_rest.strip()
    if not rest:
        return 1, None
    if not re.fullmatch(r"[0-9]+", rest):
        return (
            None,
            f"页码不合法：{_short_user_text(rest, 24)}；"
            "需要从 1 开始的整数",
        )
    try:
        page = int(rest)
    except (ValueError, OverflowError):
        # Python 对超长十进制字符串会拒绝 int()；这仍属于页码格式错误，
        # 不能让异常穿透到 handler 之外。
        return (
            None,
            f"页码不合法：{_short_user_text(rest, 24)}；"
            "需要从 1 开始的整数",
        )
    if page < 1:
        return None, f"页码不合法：{page}；页码从 1 开始"
    return page, None


def parse_list_page(message_str: object) -> int | None:
    """兼容旧调用：只返回合法页码，非法/非列表指令返回 ``None``。"""

    page, error = parse_list_page_request(message_str)
    return page if error is None else None


class DownloadCommandError(ValueError):
    """``/生图下载`` 参数错误；``detail`` 只含具体错处。"""

    def __init__(self, detail: str) -> None:
        self.detail = str(detail)
        super().__init__(self.detail)


@dataclass(frozen=True, slots=True)
class DownloadRequest:
    """一次合法的下载指令解析结果。"""

    task_id: str
    short: bool


def parse_download_request(message_str: object) -> DownloadRequest | None:
    """解析 ``/生图下载 <任务ID>``。

    不是下载指令时返回 ``None``；缺少/多个/非法任务 ID 时抛
    :class:`DownloadCommandError`。任务 ID 仅接受列表展示的 8 位短 ID 或完整
    32 位十六进制编号，统一转小写；提示词等其它输入不会进入链接。
    """

    if not isinstance(message_str, str):
        return None
    match = _DOWNLOAD_RE.match(message_str)
    if not match:
        return None
    # 允许 ``/生图下载：<id>`` 这种全角/半角冒号分隔；它不属于任务 ID。
    rest = match.group("rest").lstrip(":：").strip()
    if not rest:
        raise DownloadCommandError("缺少任务 ID")
    parts = rest.split()
    if len(parts) != 1:
        raise DownloadCommandError("任务 ID 后不要附带其它参数")
    reference = parts[0]
    if not _DOWNLOAD_REF_RE.fullmatch(reference):
        raise DownloadCommandError(
            f"任务 ID 不合法：{_short_user_text(reference, 40)}；"
            "需要 8 位短 ID 或 32 位完整编号"
        )
    normalized = reference.lower()
    return DownloadRequest(task_id=normalized, short=len(normalized) == 8)


@dataclass(frozen=True, slots=True)
class UsageRequest:
    """一次 ``/生图用法`` 解析结果。"""

    topic: UsageTopic | None = None
    unknown_target: str = ""

    @property
    def is_index(self) -> bool:
        return self.topic is None and not self.unknown_target

    @property
    def command(self) -> str:
        return self.topic.key if self.topic is not None else ""

    @property
    def error_detail(self) -> str | None:
        """未知目标时只返回错处；富消息用它，不能把用法入口塞进去。"""

        if not self.unknown_target:
            return None
        return f"未知的用法目标：{self.unknown_target}。"

    def reply_text(self) -> str:
        detail = self.error_detail
        if detail is not None:
            return f"{detail}\n{build_usage_hint('生图用法')}"
        if self.topic is None:
            return build_usage_index()
        return self.topic.detail


def build_usage_index() -> str:
    """裸 ``/生图用法`` 或 ``?`` 的简短指令索引。"""

    lines = [f"生图指令用法（发送 {USAGE_COMMAND} ? 指令名 查看具体用法）："]
    lines.extend(topic.index_line for topic in USAGE_TOPICS)
    return "\n".join(lines)


def parse_usage_request(message_str: object) -> UsageRequest | None:
    """解析 ``/生图用法 [指令|?]``。

    不是用法指令返回 ``None``；裸命令或只写 ``?`` 返回索引；``? 指令名``、
    直接指令名、带前导 ``/`` 的指令名都解析到对应详情。未知目标只保留一段
    限长文本，由调用方简短报错。
    """

    if not isinstance(message_str, str):
        return None
    match = _USAGE_RE.match(message_str)
    if not match:
        return None
    rest = match.group("rest").strip()
    if not rest or rest in {"?", "？"}:
        return UsageRequest()
    if rest[0] in "?？":
        rest = rest[1:].strip()
        if not rest:
            return UsageRequest()
    target = rest
    normalized = target.lstrip("/／").strip()
    topic = _USAGE_TOPIC_BY_ALIAS.get(normalized)
    if topic is None:
        return UsageRequest(unknown_target=_short_user_text(target))
    return UsageRequest(topic=topic)


def validate_token(token: object) -> str:
    """校验共享 bearer token。

    不记录、不回显、不返回 token 本身。生成方式见 README。
    """

    value = "" if token is None else str(token)
    if not (MIN_TOKEN_LENGTH <= len(value) <= MAX_TOKEN_LENGTH):
        raise ValueError(
            f"bearer_token 长度必须在 {MIN_TOKEN_LENGTH}..{MAX_TOKEN_LENGTH} 之间"
        )
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError("bearer_token 不能包含空白或控制字符")
    return value


def bearer_token_matches(header_value: object, expected: str) -> bool:
    """常量时间比较 ``Authorization: Bearer ...``。

    scheme 大小写不敏感；token 部分必须精确匹配。
    """

    if not expected or not isinstance(header_value, str):
        return False
    parts = header_value.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    candidate = parts[1].strip()
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def is_loopback_host(host: object) -> bool:
    """判断绑定/目标主机是否为本机回环。

    ``localhost`` 只有在 DNS 被本机正确配置时才安全；这里仍接受它，但客户端在
    发请求前会用 ``urlsplit`` + 同样的判断，不允许用户把 HTTP 目标写成远端域名。
    """

    value = "" if host is None else str(host).strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    value = value.rstrip(".").lower()
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def is_loopback_url(url: object) -> bool:
    """URL 必须是 http(s)，且 hostname 是回环地址或 localhost。"""

    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if not parsed.hostname:
        return False
    return is_loopback_host(parsed.hostname)


def detect_image_mime(data: bytes) -> str | None:
    """仅接受 PNG / JPEG 的魔数，返回标准 MIME。"""

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return None


def is_task_id(value: object) -> bool:
    return isinstance(value, str) and bool(_TASK_ID_RE.fullmatch(value))


def is_worker_id(value: object) -> bool:
    return isinstance(value, str) and bool(_WORKER_ID_RE.fullmatch(value))


def clean_error_text(value: object, limit: int = 500) -> str:
    """把工作器上报的错误裁剪成一行可展示文本，不保留换行/控制字符。"""

    text = "" if value is None else str(value)
    text = " ".join(text.replace("\x00", " ").split())
    return text[:limit]
