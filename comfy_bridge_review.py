"""生图审核：配置校验、审核指令解析、QQ/桌面共用决定与待审/补领投递策略。

审核功能默认关闭。启用后，非管理员任务在**入队时**就记录 ``needs_review``，
生成完成后队列直接在同一个锁内把结果置为 ``pending``。审核通过前，原会话、
下载命令、公开预览/下载路由都拿不到图片；只有审核通过后才会走原投递路径。

本模块把两个容易变化、需要单独调整的策略集中在一起，便于等用户确认后再改：

* **待审回退**：自动给审核人私聊推送照片失败时，保持图片待审，审核人可发送
  ``/生图待审`` 用真实私聊事件拉取列表和通过/驳回按钮。
* **补领**：审核通过后自动投递失败，原用户可在相同 UMO 发送
  ``/生图领取 <任务ID>``；未通过审核绝不能领取。自动投递与补领共用队列里的
  ``delivery_state``，只有一个路径能成功发送一次。

这里不读取任何模型输出，也不把 AstrBot 管理员白名单当作审核权限；管理员免审
只认可信事件上的 ``is_admin()``。
"""

from __future__ import annotations

import asyncio
import hmac
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .comfy_bridge_queue import (
    AlreadyDelivered,
    AmbiguousTaskId,
    DeliveryInProgress,
    InvalidTask,
    ResultUnavailable,
    ReviewItem,
    ReviewPending,
    ReviewRejected,
    TaskNotFound,
    TaskResultNotReady,
)
from .comfy_bridge_security import detect_image_mime, validate_token

REVIEW_COMMAND = "/生图审核"
PENDING_COMMAND = "/生图待审"
CLAIM_COMMAND = "/生图领取"

_PRIVATE_MESSAGE_TYPE = "FriendMessage"
_MAX_UMO_CHARS = 512
_UMO_PLATFORM_ID_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,128}$")
_TASK_REF_RE = re.compile(r"^(?:[0-9a-f]{8}|[0-9a-f]{32})$")
_REVIEW_RE = re.compile(
    r"^\s*[/／]?\s*生图审核(?=$|[\s:：])(?P<rest>.*)$", re.DOTALL
)
_CLAIM_RE = re.compile(
    r"^\s*[/／]?\s*生图领取(?=$|[\s:：])(?P<rest>.*)$", re.DOTALL
)
_PENDING_RE = re.compile(r"^\s*[/／]?\s*生图待审(?P<rest>.*)$", re.DOTALL)


@dataclass(frozen=True, slots=True)
class ReviewConfig:
    """解析后的审核配置。

    ``qq_ready`` / ``desktop_ready`` 分别表示 QQ 审核链路和桌面审核 API 是否
    可用。混合模式下任一方可用即可受理任务；仅软件审核模式只认桌面密钥。
    ``review_key`` 不进入 repr，避免配置对象被调试输出时泄露完整密钥。
    """

    enabled: bool
    desktop_review_only: bool = False
    primary_umo: str = ""
    inbox_umo: str = ""
    target_umo: str = ""
    review_key: str = field(default="", repr=False)
    error: str = ""
    key_error: str = ""
    umo_error: str = ""
    qq_ready: bool = False
    desktop_ready: bool = False

    @property
    def ready(self) -> bool:
        return bool(
            self.enabled
            and not self.error
            and (self.qq_ready or self.desktop_ready)
        )


def _review_key_error(raw: object, worker_token: object = "") -> str:
    """校验独立审核密钥；错误信息只描述格式，绝不回显密钥本身。"""

    text = "" if raw is None else str(raw)
    if not text:
        # 混合模式允许完全没有新密钥（升级兼容，只走 QQ）；是否必须配置由
        # 调用方按 desktop_review_only 决定。
        return ""
    try:
        validate_token(text)
    except ValueError as exc:
        return str(exc).replace("bearer_token", "桌面审核密钥")
    worker = "" if worker_token is None else str(worker_token)
    if worker and hmac.compare_digest(
        text.encode("utf-8"), worker.encode("utf-8")
    ):
        # 同一个值不能同时代表工作器凭证和审核凭证。
        return "桌面审核密钥不能与工作器 Bearer Token 相同"
    return ""


def normalize_private_umo(value: object) -> str:
    """校验 ``/sid`` 的完整 UMO，只接受受支持平台的私聊会话。

    UMO 形如 ``<适配器实例ID>:<MessageType>:<会话ID>``。注意首段是 AstrBot 的
    适配器实例 ID（例如 ``aiocqhttp``、``qq_official``，也可能是自定义的
    ``QQBot`` / ``DeepSeek``），不是平台类型；因此这里只校验安全的实例 ID
    结构，平台类型在审核指令的真实事件上再校验。群聊/频道等非私聊 UMO 一律
    拒绝。
    """

    text = str(value or "").strip()
    if not text:
        raise ValueError("审核私聊目标为空")
    if len(text) > _MAX_UMO_CHARS:
        raise ValueError("审核私聊目标过长")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise ValueError("审核私聊目标包含空白或控制字符")
    parts = text.split(":", 2)
    if len(parts) != 3:
        raise ValueError("审核目标必须是 /sid 返回的完整 UMO")
    platform_id, message_type, session_id = parts
    if not _UMO_PLATFORM_ID_RE.fullmatch(platform_id):
        raise ValueError("审核目标的适配器实例 ID 不合法")
    if message_type != _PRIVATE_MESSAGE_TYPE:
        raise ValueError("审核目标必须是私聊 UMO（FriendMessage）")
    if not session_id:
        raise ValueError("审核目标的会话 ID 为空")
    return text


def parse_review_config(
    enabled: object,
    primary_umo: object,
    inbox_umo: object,
    *,
    desktop_review_only: object = False,
    review_key: object = "",
    worker_token: object = "",
) -> ReviewConfig:
    """解析审核开关、QQ 收件人与独立桌面审核密钥。

    兼容三种部署：

    * 总开关关闭：没有任何审核义务，桌面审核 API 也不可用；
    * 混合模式（``desktop_review_only=false``）：QQ 审核和桌面审核都可用，
      只要求至少一方配置有效。没有新密钥的旧部署继续只使用 QQ 审核；
    * 仅软件审核（``desktop_review_only=true``）：不需要 QQ 收件箱，但必须有
      有效的独立审核密钥；密钥无效时 ``error`` 非空，调用方必须 fail closed。

    ``inbox_umo`` 非空时覆盖 ``primary_umo``。任一被显式填写的 QQ 目标不合法
    时保留 ``umo_error``；混合模式只要桌面密钥有效仍可受理（QQ 审核链路关闭），
    两者都不可用时才写入 ``error``。
    """

    is_enabled = bool(enabled)
    only_desktop = bool(desktop_review_only)
    primary = str(primary_umo or "").strip()
    inbox = str(inbox_umo or "").strip()
    if not is_enabled:
        return ReviewConfig(
            enabled=False,
            desktop_review_only=only_desktop,
            primary_umo=primary,
            inbox_umo=inbox,
        )

    key_error = _review_key_error(review_key, worker_token)
    key = ""
    if not key_error:
        key = str(review_key or "")
    desktop_ready = bool(key and not key_error)

    target = ""
    umo_error = ""
    # 仅软件审核不需要、也不校验 QQ 收件箱，避免遗留的旧 UMO 阻止部署。
    if not only_desktop:
        if inbox:
            try:
                target = normalize_private_umo(inbox)
            except ValueError as exc:
                umo_error = str(exc)
        elif primary:
            try:
                target = normalize_private_umo(primary)
            except ValueError as exc:
                umo_error = str(exc)
        # 独立收件箱存在时也校验主目标，避免配置里留着一个明显错误、等切换后
        # 才发现无法使用；错误只返回通用字段名，不回显会话 ID。
        if inbox and primary:
            try:
                normalize_private_umo(primary)
            except ValueError:
                umo_error = "image_review_umo 不是合法的私聊 UMO"
    qq_ready = bool(target and not umo_error)

    error = ""
    if only_desktop:
        if not desktop_ready:
            error = key_error or "仅软件审核已开启，但未配置桌面审核密钥"
    elif not qq_ready and not desktop_ready:
        if umo_error:
            error = umo_error
        elif key_error:
            error = key_error
        else:
            error = "审核已开启，但未配置审核私聊目标或桌面审核密钥"

    return ReviewConfig(
        enabled=True,
        desktop_review_only=only_desktop,
        primary_umo=primary,
        inbox_umo=inbox,
        target_umo=target,
        review_key=key,
        error=error,
        key_error=key_error,
        umo_error=umo_error,
        qq_ready=qq_ready,
        desktop_ready=desktop_ready,
    )


def is_event_admin(event: object) -> bool:
    """只信任 AstrBot 事件上的 ``is_admin()``；无该 API 时按非管理员处理。"""

    getter = getattr(event, "is_admin", None)
    if not callable(getter):
        return False
    try:
        return bool(getter())
    except Exception:  # noqa: BLE001 - 权限判断失败必须 fail closed
        return False


class ReviewCommandError(ValueError):
    """``/生图审核`` / ``/生图领取`` 参数错误；``detail`` 只含具体错处。"""

    def __init__(self, detail: str) -> None:
        self.detail = str(detail)
        super().__init__(self.detail)


@dataclass(frozen=True, slots=True)
class ReviewRequest:
    task_id: str
    decision: str
    short: bool


@dataclass(frozen=True, slots=True)
class ClaimRequest:
    task_id: str
    short: bool


def _short_user_text(value: object, limit: int = 40) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def parse_review_request(message_str: object) -> ReviewRequest | None:
    """解析 ``/生图审核 <完整ID或唯一短ID> approve|reject``。"""

    if not isinstance(message_str, str):
        return None
    match = _REVIEW_RE.match(message_str)
    if not match:
        return None
    rest = match.group("rest").lstrip(":：").strip()
    if not rest:
        raise ReviewCommandError("缺少任务 ID 和决定")
    parts = rest.split()
    if len(parts) != 2:
        raise ReviewCommandError("格式：/生图审核 <任务ID> approve|reject")
    reference, decision = parts[0], parts[1].strip().lower()
    if not _TASK_REF_RE.fullmatch(reference):
        raise ReviewCommandError(
            f"任务 ID 不合法：{_short_user_text(reference)}；"
            "需要 8 位短 ID 或 32 位完整编号"
        )
    if decision in {"通过", "同意"}:
        decision = "approve"
    elif decision in {"驳回", "拒绝"}:
        decision = "reject"
    if decision not in {"approve", "reject"}:
        raise ReviewCommandError("决定只支持 approve 或 reject")
    normalized = reference.lower()
    return ReviewRequest(
        task_id=normalized,
        decision=decision,
        short=len(normalized) == 8,
    )


def parse_claim_request(message_str: object) -> ClaimRequest | None:
    """解析 ``/生图领取 <完整ID或唯一短ID>``。"""

    if not isinstance(message_str, str):
        return None
    match = _CLAIM_RE.match(message_str)
    if not match:
        return None
    rest = match.group("rest").lstrip(":：").strip()
    if not rest:
        raise ReviewCommandError("缺少任务 ID")
    parts = rest.split()
    if len(parts) != 1:
        raise ReviewCommandError("任务 ID 后不要附带其它参数")
    reference = parts[0]
    if not _TASK_REF_RE.fullmatch(reference):
        raise ReviewCommandError(
            f"任务 ID 不合法：{_short_user_text(reference)}；"
            "需要 8 位短 ID 或 32 位完整编号"
        )
    normalized = reference.lower()
    return ClaimRequest(task_id=normalized, short=len(normalized) == 8)


def is_pending_review_command(message_str: object) -> bool:
    return isinstance(message_str, str) and bool(_PENDING_RE.match(message_str))


def parse_pending_request(message_str: object) -> str | None:
    """解析 ``/生图待审 [任务ID]``；省略 ID 返回空串，非法时抛参数错误。

    不是待审指令时返回 ``None``。带 ID 时只接受 8 位短 ID 或完整 32 位编号，
    由队列再校验唯一性/权限；列表本身不接受额外参数。
    """

    if not isinstance(message_str, str):
        return None
    match = _PENDING_RE.match(message_str)
    if not match:
        return None
    rest = match.group("rest").lstrip(":：").strip()
    if not rest:
        return ""
    parts = rest.split()
    if len(parts) != 1:
        raise ReviewCommandError("格式：/生图待审 [短ID或完整ID]")
    reference = parts[0].lower()
    if not _TASK_REF_RE.fullmatch(reference):
        raise ReviewCommandError(
            f"任务 ID 不合法：{_short_user_text(reference)}；"
            "需要 8 位短 ID 或 32 位完整编号"
        )
    return reference


def _short_id(task_id: object) -> str:
    text = str(task_id or "")
    return text[:8]


def build_pending_origin_text(task_id: str) -> str:
    """原会话只收到“正在审核”，不含任何附件或图片地址。"""

    return (
        f"图片已生成（任务 {_short_id(task_id)}），正在审核；"
        "审核通过后会发送到本会话。"
    )


def build_review_unavailable_origin_text(task_id: str) -> str:
    """审核通知不可达时给原会话的合理提示（仍然不发图）。"""

    return (
        f"图片已生成（任务 {_short_id(task_id)}），但审核通知暂时不可用；"
        "图片已安全保留待审，请联系管理员。"
    )


def build_reviewer_notification_text(
    task_id: str, subject_lines: list[str] | None = None
) -> str:
    short = _short_id(task_id)
    lines = [f"🛡️ 待审图片（任务 {short}）"]
    for line in subject_lines or []:
        text = str(line or "").strip()
        if text:
            lines.append(text)
    lines.extend(
        [
            f"通过：{REVIEW_COMMAND} {short} approve",
            f"驳回：{REVIEW_COMMAND} {short} reject",
            f"列表：{PENDING_COMMAND}",
        ]
    )
    return "\n".join(lines)


# 审核展示用的身份字段上限：昵称/群名 64、ID 128，与队列的 requester 一致。
MAX_SUBJECT_NAME_CHARS = 64
MAX_SUBJECT_ID_CHARS = 128
_GROUP_CHAT = "group"


@dataclass(frozen=True, slots=True)
class ReviewSubject:
    """审核界面展示的“谁在哪个会话生成”。

    只保留展示副本：昵称、发送者 id、会话类型、群号与群名；不含提示词、路径、
    原始消息或账号凭据。``platform`` 用来决定 id 的称呼（aiocqhttp 是 QQ 号，
    qq_official 是 OpenID）。
    """

    platform: str = ""
    requester_id: str = ""
    requester_name: str = ""
    chat_type: str = ""
    group_id: str = ""
    group_name: str = ""

    @property
    def is_group(self) -> bool:
        return self.chat_type == _GROUP_CHAT or bool(self.group_id)

    @property
    def is_official(self) -> bool:
        return self.platform.strip().lower() in {"qq_official", "qqofficial"}

    @property
    def id_label(self) -> str:
        return "OpenID" if self.is_official else "QQ 号"

    @property
    def group_id_label(self) -> str:
        return "群 OpenID" if self.is_official else "群号"


def _clip(value: object, limit: int) -> str:
    text = "".join(
        " " if ord(ch) < 0x20 or ord(ch) == 0x7F else ch for ch in str(value or "")
    )
    text = " ".join(text.split())
    return text[:limit]


def _field(source: Any, *names: str) -> Any:
    for name in names:
        if isinstance(source, dict):
            if name in source and source[name] not in (None, ""):
                return source[name]
            continue
        value = getattr(source, name, None)
        if value not in (None, ""):
            return value
    return None


def build_review_subject(source: Any) -> ReviewSubject:
    """从 ``TaskSnapshot`` / ``ReviewItem`` / 字典里取出审核展示信息。

    字段缺失时返回空白字符串，绝不抛异常：旧任务只有 sender id 时也照样显示。
    """

    requester_id = _clip(
        _field(source, "requester_id", "user_id"), MAX_SUBJECT_ID_CHARS
    )
    requester_name = _clip(
        _field(source, "requester_name"), MAX_SUBJECT_NAME_CHARS
    )
    chat_type = _clip(_field(source, "chat_type"), 16).lower()
    group_id = _clip(
        _field(source, "group_id", "origin_group_id"), MAX_SUBJECT_ID_CHARS
    )
    group_name = _clip(
        _field(source, "group_name", "origin_group_name"), MAX_SUBJECT_NAME_CHARS
    )
    if not chat_type:
        chat_type = _GROUP_CHAT if group_id else ""
    return ReviewSubject(
        platform=_clip(_field(source, "origin_platform", "platform"), 32),
        requester_id=requester_id,
        requester_name=requester_name,
        chat_type=chat_type,
        group_id=group_id,
        group_name=group_name,
    )


def format_review_subject_lines(subject: ReviewSubject) -> list[str]:
    """把身份信息压成两行纯文本：生成人 + 会话。

    纯文本由调用方按需转义（QQ Markdown 卡片会转义特殊字符，纯文本回复不转义），
    这里不引入任何 Markdown 标记。
    """

    name = subject.requester_name or "未知昵称"
    if subject.requester_id:
        who = f"{name}（{subject.id_label} {subject.requester_id}）"
    else:
        who = name

    if subject.is_group:
        if subject.group_name and subject.group_id:
            where = (
                f"群聊 {subject.group_name}"
                f"（{subject.group_id_label} {subject.group_id}）"
            )
        elif subject.group_id:
            where = f"群聊（{subject.group_id_label} {subject.group_id}）"
        else:
            where = "群聊"
    else:
        where = "私聊"
    return [f"生成人：{who}", f"会话：{where}"]


def build_review_subject_text(subject: ReviewSubject) -> str:
    """两行身份的纯文本版本，供列表行内拼接使用。"""

    return " · ".join(format_review_subject_lines(subject))


def build_claim_hint_text(task_id: str, *, file_available: bool = True) -> str:
    if not file_available:
        return (
            f"审核已通过（任务 {_short_id(task_id)}），但结果文件已不可用，"
            "无法补领，请重新生成。"
        )
    return (
        f"审核已通过（任务 {_short_id(task_id)}），但图片自动发送失败。"
        f"请在本会话发送 {CLAIM_COMMAND} {task_id} 补领。"
    )


def build_rejected_origin_text(task_id: str) -> str:
    return (
        f"生图任务 {_short_id(task_id)} 未通过审核，图片已释放。"
    )


def format_wait_seconds(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def build_pending_list_text(items: list[Any], *, limit: int = 5) -> str:
    """审核人纯文本列表；按钮发送失败时仍可直接复制命令。

    每条除了任务短 ID 与等待时间，还给出生成人会话语（昵称 + id + 群号/群名），
    让审核人不必先逐条拉图才知道是谁在哪个群生成的。仍不含提示词。
    """

    lines = [f"生图待审（{len(items)}）"]
    if not items:
        lines.append("暂无待审图片。")
        return "\n".join(lines)
    for item in items[:limit]:
        platform = str(getattr(item, "origin_platform", "") or "未知")
        wait = format_wait_seconds(
            float(getattr(item, "wait_seconds", 0.0) or 0.0)
        )
        lines.append(
            f"[{_short_id(getattr(item, 'task_id', ''))}] "
            f"{platform} · 已等待 {wait}"
        )
        subject_text = build_review_subject_text(build_review_subject(item))
        if subject_text:
            lines.append(f"    {subject_text}")
    if len(items) > limit:
        lines.append(f"另有 {len(items) - limit} 条，处理后可再次发送。")
    lines.append(
        f"逐条获取照片和通过/驳回按钮：{PENDING_COMMAND} <短ID或完整ID>"
    )
    lines.append(
        f"获取后可用 {REVIEW_COMMAND} <短ID或完整ID> approve|reject 决定。"
    )
    return "\n".join(lines)


def build_decision_reply(
    task_id: str,
    decision: str,
    *,
    changed: bool,
    current_state: str = "",
) -> str:
    short = _short_id(task_id)
    if not changed:
        if current_state == "approved":
            return f"任务 {short} 已经通过审核，不能重复决定。"
        if current_state == "rejected":
            return f"任务 {short} 已经驳回，不能重复决定。"
        return f"任务 {short} 当前不在待审状态。"
    if decision == "reject":
        return f"已驳回任务 {short}，图片已释放，并已通知原会话。"
    return f"已通过任务 {short}，正在把图片发回原会话。"


@dataclass(frozen=True, slots=True)
class ReviewImage:
    """桌面审核图片；只含受控二进制与 MIME，不包含任何磁盘路径。"""

    data: bytes
    mime: str


@dataclass(frozen=True, slots=True)
class ReviewDecisionOutcome:
    """QQ 与桌面共用的决定结果；``message`` 可直接展示且不含提示词/用户名。"""

    task_id: str
    changed: bool
    decision: str
    review_state: str
    message: str


class ReviewDelivery:
    """审核待审回退与补领策略；只通过少量插件钩子访问发送能力。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    @property
    def queue(self) -> Any:
        return getattr(self.plugin, "_queue", None)

    async def notify_pending_review(
        self, task_id: str, snapshot: Any, target: Any
    ) -> None:
        """先通知原会话“正在审核”，再尝试把照片主动推给审核人。

        原会话这里永远只收到文字。审核人推送失败时不改状态、不发原图，审核人
        可用 ``/生图待审`` 从真实私聊事件重新拉取。
        """

        queue = self.queue
        if queue is None:
            return
        if not await queue.mark_review_notice_sent(task_id):
            # 已通知过（例如投递任务被重排/重试）：不重复刷原会话或审核人。
            return
        try:
            try:
                await self.plugin._send_chain(
                    target,
                    self._chain(build_pending_origin_text(task_id)),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._warn("原会话待审通知失败", exc)
        finally:
            # readiness 只覆盖“原会话审核文字”这一段 await：前者未结束时审核
            # 命令提示稍后；文字通知尝试成功/失败/取消后立即放开。审核人的主动
            # 卡片/素材 cleanup 即使悬挂，也不阻塞审核人逐项取图与决定。
            await asyncio.shield(queue.finish_review_notice(task_id))

        config = getattr(self.plugin, "_review_config", None)
        if bool(getattr(config, "desktop_review_only", False)):
            # 仅软件审核：原会话文字已发出，readiness 已放开；不向任何 QQ
            # 审核收件箱推送图片或卡片，也不生成 QQ 审核窗口。
            return
        if not bool(getattr(config, "qq_ready", True)):
            # 混合模式下 QQ 目标无效但桌面密钥可用：只开放桌面审核。
            return

        reviewer_umo = (
            str(getattr(snapshot, "review_umo", "") or "")
            or str(getattr(self.plugin, "_review_target_umo", "") or "")
        )
        if not reviewer_umo:
            if not bool(getattr(config, "desktop_ready", False)):
                await self._notify_origin_unavailable(task_id, target)
            return

        image_path = self._result_path(snapshot)
        subject_lines = format_review_subject_lines(
            build_review_subject(snapshot)
        )
        card_sent = False
        try:
            from . import comfy_bridge_menu

            card_sent = bool(
                await comfy_bridge_menu.send_review_card_proactive(
                    self.plugin.context,
                    reviewer_umo=reviewer_umo,
                    task_id=task_id,
                    image_path=image_path,
                    subject_lines=subject_lines,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("审核人主动审核卡发送失败", exc)

        if card_sent:
            return
        # 主动 Markdown/键盘失败后，退回已有的照片 + 命令通知。
        sent = await self._send_reviewer(
            reviewer_umo,
            build_reviewer_notification_text(task_id, subject_lines),
            image_path,
        )
        if not sent:
            await self._notify_origin_unavailable(task_id, target)

    async def decide_and_deliver(
        self,
        task_id: str,
        decision: str,
        reviewer_id: str = "",
    ) -> ReviewDecisionOutcome:
        """原子决定并执行后续投递；QQ 命令与桌面 API 共用这一条路径。

        队列的 ``decide_review`` 在同一把锁里裁决并发决定，只有第一个调用者
        得到 ``changed=True``，因此后续通知/投递也只会触发一次。桌面审核不会
        只改 DB 标记：通过后按原投递目标自动发回原会话，失败则保留图片并提示
        原用户 ``/生图领取``。
        """

        queue = self.queue
        if queue is None:
            raise TaskNotFound("review queue is not ready")
        normalized = str(decision or "").strip().lower()
        if normalized not in {"approve", "reject"}:
            raise InvalidTask("review decision must be approve or reject")

        # 先取快照，供驳回回退到 origin_umo；真正的状态竞争仍由 decide_review
        # 的同一把 condition 锁裁决。
        snapshot = await queue.resolve_review_ref(task_id)
        result = await queue.decide_review(
            snapshot.task_id, normalized, reviewer_id=reviewer_id
        )
        message = build_decision_reply(
            snapshot.task_id,
            normalized,
            changed=result.changed,
            current_state=result.review_state,
        )
        if not result.changed:
            return ReviewDecisionOutcome(
                task_id=snapshot.task_id,
                changed=False,
                decision=normalized,
                review_state=result.review_state,
                message=message,
            )

        target = self.plugin._delivery_targets.get(snapshot.task_id)
        if normalized == "reject":
            await self.notify_rejected(snapshot, target)
            self.plugin._forget_delivery_target(snapshot.task_id)
            return ReviewDecisionOutcome(
                task_id=snapshot.task_id,
                changed=True,
                decision=normalized,
                review_state=result.review_state,
                message=message,
            )

        if not result.result_path:
            message = (
                f"已通过任务 {_short_id(snapshot.task_id)}，"
                "但结果文件已不可用，无法补领。"
            )
            self.plugin._forget_delivery_target(snapshot.task_id)
            return ReviewDecisionOutcome(
                task_id=snapshot.task_id,
                changed=True,
                decision=normalized,
                review_state=result.review_state,
                message=message,
            )

        if target is not None:
            self.plugin._schedule_review_delivery(
                snapshot.task_id,
                target,
                self.plugin._delivery_senders.get(
                    snapshot.task_id, snapshot.user_id
                ),
            )
            return ReviewDecisionOutcome(
                task_id=snapshot.task_id,
                changed=True,
                decision=normalized,
                review_state=result.review_state,
                message=message,
            )

        # 没有可用的原投递目标（例如插件重载前入队）：保留图片，让原用户在
        # 自己的会话里补领。审核端仍只知道短 ID。
        claim_text = (
            f"审核已通过（任务 {_short_id(snapshot.task_id)}），"
            f"图片已保留；请在原会话发送 {CLAIM_COMMAND} "
            f"{snapshot.task_id} 领取。"
        )
        origin_umo = str(getattr(snapshot, "origin_umo", "") or "")
        if origin_umo:
            try:
                await self.plugin.context.send_message(
                    origin_umo, self._chain(claim_text)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._warn("审核通过补领提示发送失败", exc)
        return ReviewDecisionOutcome(
            task_id=snapshot.task_id,
            changed=True,
            decision=normalized,
            review_state=result.review_state,
            message=claim_text,
        )

    async def deliver_approved(
        self, task_id: str, target: Any, *, sender_id: str = ""
    ) -> str:
        """审核通过后的自动投递；返回 ``delivered`` / ``failed`` / ``skipped``。"""

        queue = self.queue
        if queue is None or target is None:
            return "skipped"
        snapshot = await queue.begin_review_delivery(task_id)
        if snapshot is None:
            return "skipped"

        success = False
        try:
            image_path = self._result_path(snapshot)
            if image_path is None or not Path(image_path).is_file():
                success = False
            else:
                success = bool(
                    await self.plugin._deliver_done_result(
                        task_id, snapshot, target
                    )
                )
        except asyncio.CancelledError:
            # 取消发生在发送前/发送中：成功标记此时仍为 False，安全地允许补领；
            # 若恰好已在发送后取消，则保留真实 success，避免补领重复出图。
            await asyncio.shield(self._finish(queue, task_id, success))
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("审核通过后的自动投递异常", exc)
            success = False
        try:
            await self._finish(queue, task_id, success)
        except asyncio.CancelledError:
            await asyncio.shield(self._finish(queue, task_id, success))
            raise

        if success:
            if not getattr(self.plugin._public_links, "enabled", False):
                await self._release(queue, task_id)
            self.plugin._forget_delivery_target(task_id)
            return "delivered"

        # 自动发送失败：保留结果到 TTL，原会话收到可补领提示；提示发送失败也
        # 不影响 /生图列表 的“审核通过，待领取”状态。
        file_available = self._result_path(snapshot) is not None
        try:
            await self.plugin._send_chain(
                target,
                self._chain(
                    build_claim_hint_text(
                        task_id, file_available=file_available
                    )
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("补领提示发送失败", exc)
        return "failed"

    async def notify_rejected(self, snapshot: Any, target: Any = None) -> bool:
        """驳回后通知原会话；只发文字，不附带任何图片/链接。"""

        task_id = str(getattr(snapshot, "task_id", "") or "")
        if not task_id:
            return False
        chain = self._chain(build_rejected_origin_text(task_id))
        try:
            if target is not None:
                return bool(await self.plugin._send_chain(target, chain))
            origin_umo = str(getattr(snapshot, "origin_umo", "") or "")
            if not origin_umo:
                return False
            return bool(
                await self.plugin.context.send_message(origin_umo, chain)
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("驳回通知发送失败", exc)
            return False

    async def claim(self, event: Any, request: ClaimRequest) -> str | None:
        """``/生图领取``：仅在审核通过且自动投递失败/未投递后补发一次。

        返回 ``None`` 表示图片已直接发出（调用方应停止事件）；返回字符串表示
        未发送及原因，由调用方作为普通回复发出。
        """

        queue = self.queue
        if queue is None:
            return "生图服务未就绪。"
        try:
            snapshot = await queue.begin_claim(
                event.get_sender_id(),
                request.task_id,
                owner_scope=self.plugin._owner_scope(event),
                origin_umo=event.unified_msg_origin,
            )
        except ReviewPending:
            return "任务正在审核，审核通过后才能领取。"
        except ReviewRejected:
            return "任务已被驳回，图片已释放。"
        except AlreadyDelivered:
            return "任务图片已经发送，无需补领。"
        except DeliveryInProgress:
            return "图片正在发送，请稍后再试。"
        except AmbiguousTaskId:
            return (
                "短 ID 有冲突：多个本人任务使用相同前缀，"
                "请发送 /生图列表 查看并使用完整任务 ID。"
            )
        except TaskResultNotReady:
            return "任务尚未完成，请稍后再试。"
        except ResultUnavailable:
            return "任务结果已过期或不可用，无法补领。"
        except TaskNotFound:
            return "任务不存在、已过期或无权访问。"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("补领查询失败", exc)
            return "补领暂不可用，请稍后再试。"

        image_path = self._result_path(snapshot)
        if image_path is None:
            await self._finish(queue, snapshot.task_id, False)
            return "任务结果已过期或不可用，无法补领。"

        target = self.plugin._make_delivery_target(event)
        success = False
        try:
            if (
                target.platform == "qq_official"
                and target.reply_event is not None
            ):
                # 补领必须使用**本次真实领取事件**的 bot.api/目标，不能拿自动
                # 投递的旧事件或其它账号代替；只有 QQ 返回响应才算成功并锁定。
                success = bool(
                    await self.plugin._send_review_qq_native_result(
                        event=target.reply_event,
                        task_id=snapshot.task_id,
                        image_path=image_path,
                    )
                )
            else:
                chain = self._chain(
                    f"生图完成（任务 {snapshot.task_id[:8]}）。"
                )
                chain.file_image(image_path)
                success = bool(await self.plugin._send_chain(target, chain))
        except asyncio.CancelledError:
            await asyncio.shield(
                self._finish(queue, snapshot.task_id, success)
            )
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("补领发送失败", exc)
            success = False
        try:
            await self._finish(queue, snapshot.task_id, success)
        except asyncio.CancelledError:
            await asyncio.shield(
                self._finish(queue, snapshot.task_id, success)
            )
            raise

        if not success:
            return "图片发送失败，请稍后再试。"
        if not getattr(self.plugin._public_links, "enabled", False):
            await self._release(queue, snapshot.task_id)
        self.plugin._forget_delivery_target(snapshot.task_id)
        self.plugin._stop_event(event)
        return None

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _chain(text: str) -> Any:
        # 延迟导入，方便不加载 AstrBot 的纯函数测试只使用本模块的解析/格式部分。
        from astrbot.api.event import MessageChain

        return MessageChain().message(text)

    @staticmethod
    def _result_path(snapshot: Any) -> str | None:
        raw = getattr(snapshot, "result_path", None)
        if not raw:
            return None
        return str(raw)

    async def _finish(self, queue: Any, task_id: str, success: bool) -> None:
        try:
            await queue.finish_review_delivery(task_id, success)
        except Exception as exc:  # noqa: BLE001
            self._warn("记录审核投递状态失败", exc)

    async def _release(self, queue: Any, task_id: str) -> None:
        try:
            await queue.release_result(task_id)
        except Exception as exc:  # noqa: BLE001
            self._warn("释放审核结果失败", exc)

    async def _send_reviewer(
        self, reviewer_umo: str, text: str, image_path: str | None
    ) -> bool:
        """主动私聊审核人：优先文字 + 受控本机图片，失败只发命令文字。"""

        chain = self._chain(text)
        if image_path and Path(image_path).is_file():
            chain.file_image(image_path)
        try:
            if await self.plugin.context.send_message(reviewer_umo, chain):
                return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("审核人照片推送失败", exc)

        # 照片推送受限时退回纯文字；仍然不生成任何公网预览链接。
        fallback = (
            f"{text}\n照片推送受限，请发送 {PENDING_COMMAND} 拉取。"
        )
        try:
            return bool(
                await self.plugin.context.send_message(
                    reviewer_umo, self._chain(fallback)
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("审核人文字通知失败", exc)
            return False

    async def _notify_origin_unavailable(
        self, task_id: str, target: Any
    ) -> None:
        try:
            await self.plugin._send_chain(
                target,
                self._chain(build_review_unavailable_origin_text(task_id)),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("审核不可达提示发送失败", exc)

    @staticmethod
    def _warn(label: str, exc: BaseException) -> None:
        try:
            from astrbot.api import logger
        except Exception:  # pragma: no cover
            return
        logger.warning(
            "[comfy_bridge] %s（%s）", label, type(exc).__name__
        )


class DesktopReviewService:
    """桌面审核服务端适配层；只暴露列表、受控图片和共用决定能力。

    服务器初始化时注入该对象即可获得异步回调，不依赖 AstrBot 事件。所有方法
    都复用队列里的审核状态、readiness、TTL 与竞争锁，不复制状态机。
    """

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    @property
    def queue(self) -> Any:
        return getattr(self.plugin, "_queue", None)

    async def list_pending(self) -> list[ReviewItem]:
        queue = self.queue
        if queue is None:
            return []
        return await queue.list_pending_reviews()

    async def pending_image(self, task_ref: object, max_bytes: int) -> ReviewImage:
        """读取一张已就绪的待审图；只返回字节和 MIME，不返回路径。"""

        queue = self.queue
        if queue is None:
            raise ResultUnavailable("review queue is not ready")
        item = await queue.resolve_pending_review(task_ref)
        raw_path = getattr(item, "result_path", None)
        if not raw_path:
            raise ResultUnavailable("review image is unavailable")
        path = Path(str(raw_path))
        limit = max(1, int(max_bytes))
        try:
            size = await asyncio.to_thread(lambda: path.stat().st_size)
        except OSError as exc:
            raise ResultUnavailable("review image is unavailable") from exc
        if size <= 0 or size > limit:
            raise ResultUnavailable("review image is unavailable")
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            raise ResultUnavailable("review image is unavailable") from exc
        if len(data) != size:
            raise ResultUnavailable("review image is unavailable")
        mime = detect_image_mime(data)
        stored_mime = str(getattr(item, "result_mime", "") or "")
        if mime is None or (stored_mime and stored_mime != mime):
            raise ResultUnavailable("review image is unavailable")
        return ReviewImage(data=data, mime=mime)

    async def decide(
        self, task_id: str, decision: str, reviewer_id: str = "desktop"
    ) -> ReviewDecisionOutcome:
        flow = getattr(self.plugin, "_review_flow", None)
        if flow is None:
            raise TaskNotFound("review flow is not ready")
        return await flow.decide_and_deliver(
            task_id, decision, reviewer_id=reviewer_id
        )


__all__ = [
    "CLAIM_COMMAND",
    "ClaimRequest",
    "DesktopReviewService",
    "PENDING_COMMAND",
    "REVIEW_COMMAND",
    "ReviewCommandError",
    "ReviewConfig",
    "ReviewDecisionOutcome",
    "ReviewDelivery",
    "ReviewImage",
    "ReviewRequest",
    "ReviewSubject",
    "build_claim_hint_text",
    "build_decision_reply",
    "build_pending_list_text",
    "build_pending_origin_text",
    "build_rejected_origin_text",
    "build_review_subject",
    "build_review_subject_text",
    "build_review_unavailable_origin_text",
    "build_reviewer_notification_text",
    "format_review_subject_lines",
    "format_wait_seconds",
    "is_event_admin",
    "is_pending_review_command",
    "normalize_private_umo",
    "parse_claim_request",
    "parse_pending_request",
    "parse_review_config",
    "parse_review_request",
]
