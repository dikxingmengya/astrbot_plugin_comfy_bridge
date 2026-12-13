"""有界任务队列、单并发租约与结果状态机。

设计约束：
- 同时最多一个 running 任务（单并发）；
- 队列长度有上限，每个用户还有在途上限，拒绝无限积压；可选要求在 claim/
  心跳活跃窗口内至少有一个在线工作器，离线时不创建任务；
- 领取任务时签发一次性 lease，结果/失败/心跳都必须匹配 task + lease + worker；
- 租约过期可重排队，最多重试 ``max_attempts`` 次；
- 任务总时长有上限，过期后的迟到结果返回 410；
- 同一任务、同一租约重复上传结果视为幂等成功，不重复生成；
- 心跳可携带当前采样节点进度，只有当前运行租约能更新；重新领取/排队会清空；
- 结构化任务用 ``generation`` 保存模型/档位/负面词/系统词 bool，顶层 prompt 仍是
  正面；只有声明 ``anime_presets_v1`` 的客户端能领结构化任务，队首不兼容时保留
  FIFO 并返回无任务；
- 只有声明 ``asset_history_v1`` 的领取者才会拿到本任务的 ``requester``（发送者 id
  与安全裁剪后的昵称）；其它 claim、列表、状态和日志都不出现该对象；
- 完成记录和结果文件只保留 ``result_ttl_seconds``，避免内存/磁盘无限增长；
- 可选 ``owner_scope`` 只用于服务端“适配器账号 + sender”的所有权与单用户并发
  隔离，不进入 claim 协议；旧调用不传时保持空串兼容；
- 下载解析只接受本人任务：8 位短 ID 命中多个本人任务时报歧义，其它用户/过期
  记录统一报不存在；公开签名链接只按完整任务编号取已保留的结果文件。
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
EXPIRED = "expired"
TERMINAL_STATUSES = frozenset({DONE, FAILED, EXPIRED})

# 审核是独立于生成状态机的字段：生成完成后 status 仍是 done，这样 wait_result、
# 下载解析、TTL 回收等旧语义全部保持；审核通过/驳回只改变 review_state。
REVIEW_NONE = ""
REVIEW_PENDING = "pending"
REVIEW_APPROVED = "approved"
REVIEW_REJECTED = "rejected"

# 审核通过后的投递占用状态。auto 投递与 /生图领取 共用同一把锁，确保图片只会
# 被成功发送一次；失败后保留结果，允许本人在同一 UMO 补领。
DELIVERY_NONE = ""
DELIVERY_SENDING = "sending"
DELIVERY_DELIVERED = "delivered"
DELIVERY_FAILED = "failed"

# 采样进度只用于展示，不接受任意大数：ComfyUI 单节点步数远小于这个上限。
MAX_PROGRESS_MAX = 1_000_000
MAX_PROGRESS_NODE_CHARS = 64

# ---------------------------------------------------------------------------
# 结构化生成参数（协议层）
#
# 这些是 claim 响应里 ``generation`` 的线上值，不是 QQ 指令里的 v4/fast-hands。
# 服务端只保存用户原文与 bool；系统质量词由桌面工作器（客户端）在提交 ComfyUI
# 前叠加，服务端不能替用户拼接，否则 ``--no-system`` 和负面词都无法可靠工作。
# ---------------------------------------------------------------------------

GENERATION_MODEL_ANIMAGINE_V4 = "animagine_v4"
GENERATION_MODEL_ANIMAGINE_V31 = "animagine_v31"
GENERATION_MODEL_REALVISXL = "realvisxl"
GENERATION_PROFILE_FAST = "fast"
GENERATION_PROFILE_FAST_HANDS = "fast_hands"
GENERATION_PROFILE_HD_HANDS = "hd_hands"

GENERATION_MODELS = frozenset(
    {
        GENERATION_MODEL_ANIMAGINE_V4,
        GENERATION_MODEL_ANIMAGINE_V31,
        GENERATION_MODEL_REALVISXL,
    }
)
GENERATION_PROFILES = frozenset(
    {
        GENERATION_PROFILE_FAST,
        GENERATION_PROFILE_FAST_HANDS,
        GENERATION_PROFILE_HD_HANDS,
    }
)
# 声明自己认识 generation 结构。
CAPABILITY_ANIME_PRESETS_V1 = "anime_presets_v1"
# 声明后，claim 响应可附带本任务的 requester，供资产库记录生成人。
CAPABILITY_ASSET_HISTORY_V1 = "asset_history_v1"
# 声明后，claim 响应里的 generation 才可能带 width/height（自定义尺寸）。
CAPABILITY_SIZES_V1 = "sizes_v1"

# 协议级尺寸边界：命令层按配置做更严的限制，这里只拦住明显越界/非法的值。
MIN_IMAGE_SIDE = 128
MAX_IMAGE_SIDE = 4096
MIN_IMAGE_STEP = 8

# requester 是可选展示字段：id 与名称都必须有硬上限，避免平台昵称把响应撑大。
MAX_REQUESTER_ID_CHARS = 128
MAX_REQUESTER_NAME_CHARS = 64

# 队列内部的旧调用（未显式传 capabilities）继续按“什么都能领”处理，保证旧
# 单元测试/旧内嵌调用不被破坏；HTTP 服务端总是显式传入 capabilities（缺省为空
# 元组），在协议层严格执行老工作器只领传统任务。
_CAPABILITIES_UNSET = object()


@dataclass(slots=True, frozen=True)
class SamplingProgress:
    """工作器上报的当前采样节点进度；``max`` 是该节点的总步数。"""

    value: int
    max: int
    node: str


@dataclass(slots=True, frozen=True)
class Generation:
    """结构化任务参数；负面词保持调用方原文，不在这里拼接系统词。"""

    model: str
    profile: str
    negative: str = ""
    system_prompt: bool = True

    visible_text: bool = False
    seed: int | None = None
    # 出图尺寸（基础 latent 宽高）。None = 沿用工作器自己的默认尺寸，旧客户端
    # 不声明 sizes_v1 时也不会收到带尺寸的任务。
    width: int | None = None
    height: int | None = None

    @property
    def has_size(self) -> bool:
        return self.width is not None and self.height is not None

    def as_dict(self) -> dict[str, object]:
        return {
            **({"visible_text": True} if self.visible_text else {}),
            **({"seed": self.seed} if self.seed is not None else {}),
            **(
                {"width": self.width, "height": self.height}
                if self.has_size
                else {}
            ),
            "model": self.model,
            "profile": self.profile,
            "negative": self.negative,
            "system_prompt": self.system_prompt,
        }


@dataclass(slots=True, frozen=True)
class Requester:
    """资产库所需的生成人信息；``name`` 可为 ``None``（平台没给昵称时）。"""

    id: str
    name: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {"id": self.id, "name": self.name}


def _clean_requester_text(value: object) -> str:
    """把平台昵称/发送者 id 压成单行，并去掉控制字符。"""

    text = "" if value is None else str(value)
    text = "".join(
        " " if ord(ch) < 0x20 or ord(ch) == 0x7F else ch for ch in text
    )
    return " ".join(text.split())


def build_requester(user_id: object, name: object = None) -> Requester | None:
    """构造 claim 用的 ``requester``；没有有效发送者 id 时不附带。

    ``id`` 截到 :data:`MAX_REQUESTER_ID_CHARS`，名称截到
    :data:`MAX_REQUESTER_NAME_CHARS`；空白/纯控制字符名称归一为 ``None``。
    这只影响展示副本，任务自己的 ``user_id`` 仍保持原值用于鉴权与查询。
    """

    requester_id = _clean_requester_text(user_id)[:MAX_REQUESTER_ID_CHARS]
    if not requester_id:
        return None
    requester_name = _clean_requester_text(name)[:MAX_REQUESTER_NAME_CHARS]
    return Requester(
        id=requester_id,
        name=requester_name.rstrip() or None,
    )


def parse_sampling_progress(raw: object) -> SamplingProgress:
    """校验心跳里的可选 ``progress`` 对象。

    非法字段抛出 :class:`InvalidTask`（HTTP 400），由服务端转成带 ``detail``
    的友好错误；合法字段返回不可变快照。这里同时用于服务端入参和队列防御。
    """

    if not isinstance(raw, dict):
        raise InvalidTask("progress must be a JSON object")
    for key in ("value", "max", "node"):
        if key not in raw:
            raise InvalidTask(f"progress.{key} is required")

    value = raw["value"]
    maximum = raw["max"]
    node = raw["node"]
    # bool 是 int 的子类，但 "true" 不是合法步数。
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidTask("progress.value must be an integer")
    if isinstance(maximum, bool) or not isinstance(maximum, int):
        raise InvalidTask("progress.max must be an integer")
    if not 1 <= maximum <= MAX_PROGRESS_MAX:
        raise InvalidTask(
            f"progress.max must be between 1 and {MAX_PROGRESS_MAX}"
        )
    if not 0 <= value <= maximum:
        raise InvalidTask("progress.value must be between 0 and progress.max")
    if not isinstance(node, str):
        raise InvalidTask("progress.node must be a string")
    node = node.strip()
    if not node:
        raise InvalidTask("progress.node must not be empty")
    if len(node) > MAX_PROGRESS_NODE_CHARS:
        raise InvalidTask(
            f"progress.node must be at most {MAX_PROGRESS_NODE_CHARS} characters"
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in node):
        raise InvalidTask("progress.node must not contain control characters")
    return SamplingProgress(value=value, max=maximum, node=node)


class QueueError(Exception):
    """队列操作失败；``code`` 会出现在 JSON 错误响应里。"""

    code = "queue_error"
    http_status = 400

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.code)
        self.message = message or self.code


class QueueDisabled(QueueError):
    code = "queue_disabled"
    http_status = 503


class WorkerOffline(QueueError):
    """要求在线工作器入队时，claim/心跳窗口内没有可用桌面端。"""

    code = "worker_offline"
    http_status = 503


class QueueFull(QueueError):
    code = "queue_full"
    http_status = 429


class UserLimit(QueueError):
    code = "user_task_limit"
    http_status = 429


class InvalidTask(QueueError):
    code = "invalid_task"
    http_status = 400


class TaskNotFound(QueueError):
    code = "task_not_found"
    http_status = 404


class TaskExpired(QueueError):
    code = "task_expired"
    http_status = 410


class StaleLease(QueueError):
    code = "stale_lease"
    http_status = 409


class TaskNotRunning(QueueError):
    code = "task_not_running"
    http_status = 409


class ResultTimeout(QueueError):
    code = "result_timeout"
    http_status = 504


class TaskResultNotReady(QueueError):
    """任务仍在排队/生成；只有已完成任务才允许取原图。"""

    code = "result_not_ready"
    http_status = 409


class AmbiguousTaskId(QueueError):
    """8 位短 ID 命中多个本人任务；调用方必须让用户改用完整编号。"""

    code = "ambiguous_task_id"
    http_status = 409


class ResultUnavailable(QueueError):
    """本人任务已完成，但结果文件缺失、已释放或已过保留期。"""

    code = "result_unavailable"
    http_status = 404


class ReviewUnavailable(QueueError):
    """审核已启用但收件人配置无效；调用方必须 fail closed，不创建任务。"""

    code = "review_unavailable"
    http_status = 503


class ReviewPending(QueueError):
    """任务结果仍在审核，审核通过前不能下载/领取/公开读取。"""

    code = "review_pending"
    http_status = 409


class ReviewNoticePending(QueueError):
    """原会话“正在审核”通知尚未尝试完成；审核人此刻不能拉取或决定。"""

    code = "review_notice_pending"
    http_status = 409


class ReviewNotPending(QueueError):
    """任务已经不在待审状态，不能作为待审图片拉取。"""

    code = "review_not_pending"
    http_status = 409


class ReviewRejected(QueueError):
    """任务已被驳回，结果图片已经释放。"""

    code = "review_rejected"
    http_status = 410


class DeliveryInProgress(QueueError):
    """审核通过的图片正在发送；避免自动投递与补领并发重复发送。"""

    code = "delivery_in_progress"
    http_status = 409


class AlreadyDelivered(QueueError):
    """审核通过的图片已经成功发送，不再重复补领。"""

    code = "already_delivered"
    http_status = 409


# 下载只接受列表展示的 8 位短 ID 或完整 32 位编号；大小写在入口层归一。
_TASK_REF_RE = re.compile(r"^(?:[0-9a-f]{8}|[0-9a-f]{32})$")


def parse_generation(raw: object) -> Generation:
    """校验结构化 ``generation``；非法字段一律抛 :class:`InvalidTask`。

    既接受 :class:`Generation` 也接受服务端/测试里常见的 dict。模型和档位使用
    线上值（animagine_v4/fast_hands 等）；realvisxl 只允许 fast，避免工作器用错
    写实预设。``negative`` 原样保存，不 strip、不二次解析。
    """

    if isinstance(raw, Generation):
        raw = raw.as_dict()
    if not isinstance(raw, dict):
        raise InvalidTask("generation must be a JSON object")
    model = raw.get("model")
    profile = raw.get("profile")
    negative = raw.get("negative", "")
    system_prompt = raw.get("system_prompt", True)
    visible_text = raw.get("visible_text", False)
    seed = raw.get("seed")
    width = raw.get("width")
    height = raw.get("height")
    if type(visible_text) is not bool:
        raise InvalidTask("generation.visible_text must be a boolean")
    if seed is not None and (type(seed) is not int or not 0 <= seed <= 0xffffffff):
        raise InvalidTask("generation.seed must be uint32")
    # 尺寸必须成对出现；这里只做协议级防御（正整数、1024..4096 量级的硬边界），
    # 具体上限/倍数策略由插件命令层按配置裁决。
    if (width is None) != (height is None):
        raise InvalidTask("generation.width and height must be provided together")
    for label, value in (("width", width), ("height", height)):
        if value is None:
            continue
        if type(value) is not int or not MIN_IMAGE_SIDE <= value <= MAX_IMAGE_SIDE:
            raise InvalidTask(
                f"generation.{label} must be an integer in "
                f"{MIN_IMAGE_SIDE}..{MAX_IMAGE_SIDE}"
            )
        if value % MIN_IMAGE_STEP:
            raise InvalidTask(
                f"generation.{label} must be a multiple of {MIN_IMAGE_STEP}"
            )

    if not isinstance(model, str) or model not in GENERATION_MODELS:
        raise InvalidTask("generation.model is not supported")
    if not isinstance(profile, str) or profile not in GENERATION_PROFILES:
        raise InvalidTask("generation.profile is not supported")
    if model == GENERATION_MODEL_REALVISXL and profile != GENERATION_PROFILE_FAST:
        raise InvalidTask("realvisxl only supports the fast profile")
    if not isinstance(negative, str):
        raise InvalidTask("generation.negative must be a string")
    if not isinstance(system_prompt, bool):
        raise InvalidTask("generation.system_prompt must be a boolean")
    return Generation(
        model=model,
        profile=profile,
        negative=negative,
        visible_text=visible_text,
        seed=seed,
        system_prompt=system_prompt,
        width=width,
        height=height,
    )


@dataclass(slots=True)
class Task:
    task_id: str
    prompt: str
    user_id: str
    created_at: float
    created_wall: float
    expires_at: float
    # 单调入队序号，仅用于同一时间戳下的稳定排序（FIFO / 列表 / 完成顺序）。
    sequence: int = 0
    status: str = QUEUED
    attempts: int = 0
    lease_id: str | None = None
    worker_id: str | None = None
    lease_expires_at: float | None = None
    started_wall: float | None = None
    completed_wall: float | None = None
    error: str = ""
    result_path: Path | None = None
    result_bytes: int = 0
    result_mime: str = ""
    result_lease_id: str | None = None
    result_worker_id: str | None = None
    # 当前租约最近一次上报的采样节点；重新领取/排队/终态都会清空。
    progress_value: int | None = None
    progress_max: int | None = None
    progress_node: str | None = None
    progress_updated_wall: float | None = None
    # 结构化任务才有 generation；传统任务保持 None，claim 响应里不出现该字段。
    generation: Generation | None = None
    # 资产库展示用；只在声明 asset_history_v1 的 claim 响应里出现。
    requester: Requester | None = None
    # 适配器作用域（例如 qq_official:QQBot）；旧调用默认空串，保持兼容。
    # 只用于服务端所有权/并发隔离，不进入 claim 响应。
    owner_scope: str = ""
    # 审核在入队时就落定，避免 worker 完成与审核状态写入之间的 TOCTOU。即使
    # 之后配置被关闭，已入队任务仍按当时的 needs_review 审核。
    needs_review: bool = False
    review_state: str = REVIEW_NONE
    review_umo: str = ""
    reviewed_wall: float | None = None
    review_decided_by: str = ""
    review_notice_sent: bool = False
    # 原会话“正在审核”通知尝试完成（成功或失败）前，审核人不能拉取/决定，
    # 避免原会话还没收到审核提示就被抢先出图。
    review_notice_ready: bool = False
    # 审核通过后自动投递与 /生图领取 的互斥状态；非审核任务保持空串。
    delivery_state: str = DELIVERY_NONE
    origin_umo: str = ""
    origin_platform: str = ""
    # 审核展示用的来源信息：chat_type=group 时带群号/群名，私聊两者为空。
    # 与 requester 一样只保存裁剪后的展示副本，不进入 claim 协议。
    chat_type: str = ""
    origin_group_id: str = ""
    origin_group_name: str = ""
    prompt_source: str = "原文"
    rendered_seed: int | None = None
    preset_tags: tuple[str, str] | None = None


@dataclass(slots=True)
class WorkerState:
    worker_id: str
    last_seen: float
    active_task_id: str | None = None
    first_seen_wall: float = 0.0


@dataclass(slots=True, frozen=True)
class TaskSnapshot:
    task_id: str
    prompt: str
    user_id: str
    status: str
    error: str
    result_path: str | None
    result_bytes: int
    result_mime: str
    created_wall: float
    completed_wall: float | None
    progress: SamplingProgress | None = None
    generation: Generation | None = None
    owner_scope: str = ""
    needs_review: bool = False
    review_state: str = REVIEW_NONE
    review_umo: str = ""
    reviewed_wall: float | None = None
    review_notice_ready: bool = False
    delivery_state: str = DELIVERY_NONE
    origin_umo: str = ""
    origin_platform: str = ""
    chat_type: str = ""
    origin_group_id: str = ""
    origin_group_name: str = ""
    prompt_source: str = "原文"
    rendered_seed: int | None = None
    preset_tags: tuple[str, str] | None = None
    # 审核展示用昵称：任务里的 requester 是 claim 专用对象，这里只带展示名。
    requester_name: str = ""


@dataclass(slots=True, frozen=True)
class UserTaskView:
    """某个用户可见的只读任务快照，不包含其他人的任何内容。"""

    task_id: str
    prompt: str
    status: str
    error: str
    queue_rank: int | None
    wait_seconds: float
    elapsed_seconds: float | None
    progress: SamplingProgress | None = None
    negative: str = ""
    review_state: str = REVIEW_NONE
    delivery_state: str = DELIVERY_NONE
    # 状态网页只读预览门禁：仅已完成、保留期内、文件存在且审核通过时为 True。
    # 它不包含路径或原始字节，JSON 输出也不携带任何文件信息。
    image_available: bool = False


@dataclass(slots=True, frozen=True)
class ReviewItem:
    """审核人可见的待审条目。

    仍然**不含提示词、负面词和文件路径**；为了让审核人能判断“谁在哪个会话里
    生图”，这里带上裁剪过的生成人昵称/ID 与群号/群名（私聊时群字段为空）。
    """

    task_id: str
    origin_platform: str
    wait_seconds: float
    result_path: str | None
    result_mime: str = ""
    requester_id: str = ""
    requester_name: str = ""
    chat_type: str = ""
    group_id: str = ""
    group_name: str = ""

    @property
    def is_group(self) -> bool:
        return self.chat_type == "group" or bool(self.group_id)


@dataclass(slots=True, frozen=True)
class ReviewDecisionResult:
    """一次审核决定的结果；``changed`` 只会对第一个决定为 True。"""

    task_id: str
    review_state: str
    changed: bool
    result_path: str | None


@dataclass(slots=True, frozen=True)
class Claim:
    task_id: str
    lease_id: str
    prompt: str
    task_expires_in: float
    lease_expires_in: float
    generation: Generation | None = None
    requester: Requester | None = None


@dataclass(slots=True, frozen=True)
class Completion:
    task_id: str
    duplicate: bool
    result_bytes: int


def _progress_snapshot(task: Task) -> SamplingProgress | None:
    if (
        task.progress_value is None
        or task.progress_max is None
        or task.progress_node is None
    ):
        return None
    return SamplingProgress(
        value=task.progress_value,
        max=task.progress_max,
        node=task.progress_node,
    )


def _snapshot(task: Task) -> TaskSnapshot:
    return TaskSnapshot(
        task_id=task.task_id,
        prompt=task.prompt,
        user_id=task.user_id,
        status=task.status,
        error=task.error,
        result_path=str(task.result_path) if task.result_path else None,
        result_bytes=task.result_bytes,
        result_mime=task.result_mime,
        created_wall=task.created_wall,
        completed_wall=task.completed_wall,
        progress=_progress_snapshot(task),
        generation=task.generation,
        owner_scope=task.owner_scope,
        needs_review=task.needs_review,
        review_state=task.review_state,
        review_umo=task.review_umo,
        reviewed_wall=task.reviewed_wall,
        review_notice_ready=task.review_notice_ready,
        delivery_state=task.delivery_state,
        origin_umo=task.origin_umo,
        origin_platform=task.origin_platform,
        chat_type=task.chat_type,
        origin_group_id=task.origin_group_id,
        origin_group_name=task.origin_group_name,
        prompt_source=task.prompt_source,
        rendered_seed=task.rendered_seed,
        preset_tags=task.preset_tags,
        requester_name=(
            (task.requester.name or "") if task.requester is not None else ""
        ),
    )


def _review_item(
    task: Task, now_wall: float, *, file_available: bool
) -> ReviewItem:
    """把任务压成审核人可见的条目。

    只带裁剪过的展示副本（昵称/ID/群号/群名）与是否存在可用结果文件；提示词、
    负面词、绝对路径、worker 信息都不出现在这里。
    """

    requester = task.requester
    requester_id = (
        requester.id
        if requester is not None
        else _clean_requester_text(task.user_id)[:MAX_REQUESTER_ID_CHARS]
    )
    return ReviewItem(
        task_id=task.task_id,
        origin_platform=task.origin_platform,
        wait_seconds=max(
            0.0, now_wall - (task.completed_wall or task.created_wall)
        ),
        result_path=(
            str(task.result_path)
            if file_available and task.result_path
            else None
        ),
        result_mime=task.result_mime if file_available else "",
        requester_id=requester_id,
        requester_name=(
            (requester.name or "") if requester is not None else ""
        ),
        chat_type=task.chat_type,
        group_id=task.origin_group_id,
        group_name=task.origin_group_name,
    )


class BridgeTaskQueue:
    def __init__(
        self,        *,
        max_queue_size: int = 20,
        max_pending_per_user: int = 2,
        max_prompt_chars: int = 400,
        task_timeout_seconds: float = 300.0,
        lease_seconds: float = 90.0,
        max_attempts: int = 2,
        result_ttl_seconds: float = 3600.0,
        worker_online_seconds: float = 35.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_queue_size = max(1, int(max_queue_size))
        self.max_pending_per_user = max(1, int(max_pending_per_user))
        self.max_prompt_chars = max(1, int(max_prompt_chars))
        self.task_timeout_seconds = max(5.0, float(task_timeout_seconds))
        self.lease_seconds = max(5.0, float(lease_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.result_ttl_seconds = max(60.0, float(result_ttl_seconds))
        self.worker_online_seconds = max(5.0, float(worker_online_seconds))
        self._clock = clock
        self._wall_clock = wall_clock
        self._tasks: dict[str, Task] = {}
        self._workers: dict[str, WorkerState] = {}
        self._condition = asyncio.Condition()
        self._closed = False
        self._counter = 0

    # ------------------------------------------------------------------ helpers

    def _active_locked(self) -> list[Task]:
        return [
            task
            for task in self._tasks.values()
            if task.status in (QUEUED, RUNNING)
        ]

    def _worker_online_locked(self, worker: WorkerState, now: float) -> bool:
        """沿用 status 的 claim/心跳活跃窗口判断单个工作器是否在线。"""

        return (now - worker.last_seen) <= self.worker_online_seconds

    def _has_online_worker_locked(self, now: float) -> bool:
        return any(
            self._worker_online_locked(worker, now)
            for worker in self._workers.values()
        )

    @staticmethod
    def _delete_file(path: Path | None) -> None:
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _clear_worker_task_locked(self, task: Task) -> None:
        if task.worker_id and task.worker_id in self._workers:
            worker = self._workers[task.worker_id]
            if worker.active_task_id == task.task_id:
                worker.active_task_id = None

    @staticmethod
    def _clear_progress_locked(task: Task) -> None:
        """丢弃上一个租约/上一次尝试的采样进度。"""

        task.progress_value = None
        task.progress_max = None
        task.progress_node = None
        task.progress_updated_wall = None

    def _expire_locked(self, task: Task, reason: str) -> None:
        task.status = EXPIRED
        task.error = reason
        task.completed_wall = self._wall_clock()
        task.lease_id = None
        task.lease_expires_at = None
        self._clear_progress_locked(task)
        self._clear_worker_task_locked(task)
        self._condition.notify_all()

    def _reap_locked(self, now: float) -> None:
        """处理任务超时、租约过期与记录清理。调用方必须持有 condition。"""

        for task in list(self._tasks.values()):
            if task.status == QUEUED:
                if now >= task.expires_at:
                    self._expire_locked(task, "task expired before a worker claimed it")
                continue
            if task.status != RUNNING:
                continue

            if now >= task.expires_at:
                self._expire_locked(task, "task timed out")
                continue

            lease_expired = (
                task.lease_expires_at is not None
                and now >= task.lease_expires_at
            )
            if lease_expired:
                self._clear_worker_task_locked(task)
                # 旧租约的采样进度既可能来自另一个工作器，也可能属于同一个
                # 工作器的上一次尝试；重排队后必须从零开始展示。
                self._clear_progress_locked(task)
                if task.attempts < self.max_attempts:
                    task.status = QUEUED
                    task.lease_id = None
                    task.worker_id = None
                    task.lease_expires_at = None
                    task.error = "lease expired; task requeued"
                else:
                    task.status = FAILED
                    task.error = "lease expired after the final attempt"
                    task.completed_wall = self._wall_clock()
                    task.lease_id = None
                    task.lease_expires_at = None
                self._condition.notify_all()

        self._purge_locked()

    def _purge_locked(self) -> None:
        now_wall = self._wall_clock()
        for task_id, task in list(self._tasks.items()):
            if task.status not in TERMINAL_STATUSES:
                continue
            completed = task.completed_wall or task.created_wall
            if now_wall - completed <= self.result_ttl_seconds:
                continue
            self._delete_file(task.result_path)
            self._tasks.pop(task_id, None)

        # 只清理长时间不出现的工作器，避免状态列表无限增长。
        cutoff = self._clock() - self.worker_online_seconds * 20
        for worker_id, worker in list(self._workers.items()):
            if worker.last_seen < cutoff and worker.active_task_id is None:
                self._workers.pop(worker_id, None)

    def _task_locked(self, task_id: str) -> Task:
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFound("task not found")
        return task

    async def _wait_locked(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._condition.wait(), timeout=max(0.01, timeout))
        except TimeoutError:
            pass

    # ------------------------------------------------------------------ submit

    async def enqueue(
        self,
        user_id: str,
        prompt: str,
        generation: Generation | dict[str, object] | None = None,
        *,
        requester_name: object = None,
        prompt_source: str = "原文",
        require_online_worker: bool = False,
        owner_scope: str = "",
        needs_review: bool = False,
        review_umo: str = "",
        origin_umo: str = "",
        origin_platform: str = "",
        chat_type: str = "",
        group_id: str = "",
        group_name: str = "",
    ) -> TaskSnapshot:
        """入队；``generation`` 为空时保持旧协议（prompt 即正面）。

        结构化任务的 ``prompt`` 仍是正面文本，负面词单独保存在 generation；
        正负合计受 ``max_prompt_chars`` 限制。仅负面任务允许正面为空，此时提示
        词列表展示负面摘要。

        ``requester_name`` 是可选的新增关键字参数：旧调用不传时行为不变；
        传入后只保存安全裁剪过的展示名，且只有在 claim 声明
        ``asset_history_v1`` 时才会随任务返回。

        ``require_online_worker=True`` 时在同一个 condition 锁内、创建任务前要求
        claim/心跳窗口内至少有一个在线工作器；否则抛 :class:`WorkerOffline`。
        默认 ``False`` 保持旧调用（含队列内部调用）可离线入队的行为。

        ``owner_scope`` 是可选适配器作用域（如 ``qq_official:QQBot``）。它只参与
        服务端的本人查询/并发计数隔离，不进入 claim 协议，也不改写 requester.id；
        旧调用不传时保持空串，行为不变。

        ``chat_type`` / ``group_id`` / ``group_name`` 也是可选的新增展示字段：只在
        审核界面用来显示“私聊 / 群聊 + 群号 + 群名”，同样经过裁剪与限长；旧调用
        不传时保持不变，claim 协议不受影响。
        """

        prompt = (prompt or "").strip()
        owner_scope = str(owner_scope or "").strip()
        chat_kind = _clean_requester_text(chat_type)[:16].lower()
        group_id_text = _clean_requester_text(group_id)[:MAX_REQUESTER_ID_CHARS]
        group_name_text = _clean_requester_text(group_name)[
            :MAX_REQUESTER_NAME_CHARS
        ]
        if chat_kind not in {"group", "private"}:
            chat_kind = "group" if group_id_text else ""
        if chat_kind != "group":
            group_id_text = ""
            group_name_text = ""
        parsed_generation = (
            parse_generation(generation) if generation is not None else None
        )
        negative = parsed_generation.negative if parsed_generation is not None else ""
        if not prompt and not negative.strip():
            raise InvalidTask("prompt is empty")
        total_chars = len(prompt) + len(negative)
        if total_chars > self.max_prompt_chars:
            raise InvalidTask(
                "positive + negative prompt is longer than "
                f"{self.max_prompt_chars} characters"
            )

        async with self._condition:
            if self._closed:
                raise QueueDisabled("bridge is shutting down")
            now = self._clock()
            self._reap_locked(now)
            if require_online_worker and not self._has_online_worker_locked(now):
                raise WorkerOffline("no online desktop worker")
            active = self._active_locked()
            if len(active) >= self.max_queue_size:
                raise QueueFull(
                    f"queue is full ({self.max_queue_size} queued/running tasks)"
                )
            pending_for_user = sum(
                1
                for task in active
                if task.user_id == str(user_id)
                and task.owner_scope == owner_scope
            )
            if pending_for_user >= self.max_pending_per_user:
                raise UserLimit(
                    f"user already has {self.max_pending_per_user} tasks in flight"
                )

            self._counter += 1
            task = Task(
                task_id=uuid.uuid4().hex,
                prompt=prompt,
                user_id=str(user_id),
                created_at=now,
                created_wall=self._wall_clock(),
                expires_at=now + self.task_timeout_seconds,
                # Windows 的 wall clock 只有约 15ms 精度，连续入队/完成的任务会
                # 撞同一时间戳；用单调序号做最终 tie-break，保证 FIFO 与列表顺序稳定。
                sequence=self._counter,
                generation=parsed_generation,
                prompt_source=prompt_source,
                requester=build_requester(user_id, requester_name),
                owner_scope=owner_scope,
                needs_review=bool(needs_review),
                review_state=REVIEW_NONE,
                review_umo=str(review_umo or "").strip() if needs_review else "",
                origin_umo=str(origin_umo or "").strip(),
                origin_platform=str(origin_platform or "").strip(),
                chat_type=chat_kind,
                origin_group_id=group_id_text,
                origin_group_name=group_name_text,
            )
            self._tasks[task.task_id] = task
            self._condition.notify_all()
            return _snapshot(task)

    # ------------------------------------------------------------------ worker

    async def claim(
        self,
        worker_id: str,
        wait_seconds: float,
        capabilities: Iterable[str] | str | None | object = _CAPABILITIES_UNSET,
    ) -> Claim | None:
        """领取队首任务；结构化任务只发给声明了 ``anime_presets_v1`` 的客户端。

        ``capabilities`` 省略（内部旧调用）时保持旧行为，任何任务都可领取；HTTP
        服务端总会显式传值（无能力时为空），从而保证老客户端不带 capabilities
        时只能领传统任务。队首是结构化任务而客户端无能力时立即返回 ``None``，
        不跳过队首，FIFO 不被打乱，也避免旧工作器用错预设。

        ``requester`` 只在声明 ``asset_history_v1`` 时随 :class:`Claim` 返回；
        未声明的旧调用拿到 ``None``，与旧协议一致。
        """

        worker_id = str(worker_id or "").strip()
        if not worker_id:
            raise InvalidTask("worker_id is required")
        internal = capabilities is _CAPABILITIES_UNSET
        caps = {capabilities} if isinstance(capabilities, str) else set(
            () if internal else (capabilities or ())
        )
        supports_structured = internal or CAPABILITY_ANIME_PRESETS_V1 in caps
        supports_asset_history = CAPABILITY_ASSET_HISTORY_V1 in caps
        supports_options = internal or "prompt_options_v1" in caps
        supports_sizes = internal or CAPABILITY_SIZES_V1 in caps
        deadline = self._clock() + max(0.0, min(float(wait_seconds), 25.0))

        async with self._condition:
            while True:
                if self._closed:
                    raise QueueDisabled("bridge is shutting down")
                now = self._clock()
                self._reap_locked(now)
                worker = self._workers.get(worker_id)
                if worker is None:
                    worker = WorkerState(
                        worker_id=worker_id,
                        last_seen=now,
                        first_seen_wall=self._wall_clock(),
                    )
                    self._workers[worker_id] = worker
                else:
                    worker.last_seen = now

                running = any(
                    task.status == RUNNING for task in self._tasks.values()
                )
                if not running:
                    available = sorted(
                        (
                            task
                            for task in self._tasks.values()
                            if task.status == QUEUED
                        ),
                        key=lambda item: (item.created_at, item.sequence),
                    )
                    if available:
                        task = available[0]
                        if task.generation is not None and not supports_structured:
                            # 队首是新版结构化任务：无能力的客户端无任务可领。
                            # 不能跳过它去领后面的传统任务，否则 FIFO 被破坏。
                            return None
                        g = task.generation
                        if g and (g.seed is not None or g.visible_text) and not supports_options:
                            return None
                        if g and g.has_size and not supports_sizes:
                            # 队首任务指定了尺寸：不会应用尺寸的客户端不能领，
                            # 也不跳过它去领后面的任务（FIFO 不变）。
                            return None
                        task.attempts += 1
                        task.status = RUNNING
                        # 每次签发新租约都从空进度开始；重领任务不能继承旧值。
                        self._clear_progress_locked(task)
                        task.worker_id = worker_id
                        task.lease_id = secrets.token_urlsafe(32)
                        task.started_wall = self._wall_clock()
                        task.lease_expires_at = min(
                            now + self.lease_seconds, task.expires_at
                        )
                        worker.active_task_id = task.task_id
                        self._condition.notify_all()
                        return Claim(
                            task_id=task.task_id,
                            lease_id=task.lease_id,
                            prompt=task.prompt,
                            task_expires_in=max(0.0, task.expires_at - now),
                            lease_expires_in=max(
                                0.0, (task.lease_expires_at or now) - now
                            ),
                            generation=task.generation,
                            requester=(
                                task.requester if supports_asset_history else None
                            ),
                        )

                remaining = deadline - self._clock()
                if remaining <= 0:
                    return None
                await self._wait_locked(remaining)

    @staticmethod
    def _heartbeat_denied(
        reason: str, progress: SamplingProgress | None
    ) -> dict[str, object]:
        payload: dict[str, object] = {"ok": False, "reason": reason}
        if progress is not None:
            # 明确告诉工作器“心跳收到了，但进度没有被接受”，避免它误以为
            # 可以借别人的 task/lease 更新进度。
            payload["progress_accepted"] = False
        return payload

    def _apply_progress_locked(
        self, task: Task, progress: SamplingProgress
    ) -> tuple[bool, str]:
        """把已通过字段校验的进度写入当前租约。

        同一节点内的进度必须单调不减：网络乱序导致的迟到包会被忽略，但心跳
        仍然成功续租。节点变化（例如切到第二个 KSampler）允许从头计数。
        """

        same_node = task.progress_node == progress.node
        if (
            same_node
            and task.progress_value is not None
            and progress.value < task.progress_value
        ):
            return False, "stale_progress"

        task.progress_value = progress.value
        task.progress_max = progress.max
        task.progress_node = progress.node
        task.progress_updated_wall = self._wall_clock()
        return True, ""

    async def heartbeat(
        self,
        worker_id: str,
        task_id: str | None = None,
        lease_id: str | None = None,
        progress: SamplingProgress | dict[str, object] | None = None,
    ) -> dict[str, object]:
        """续租；可选上报当前采样节点进度。

        ``progress`` 未提供时行为与旧协议完全一致（只续租）。提供时先校验字段，
        再要求 task/lease/worker 匹配当前 RUNNING 任务；不匹配只返回
        ``ok: false``，绝不写入进度。旧租约迟到的同节点进度会被忽略。
        """

        if progress is not None and not isinstance(progress, SamplingProgress):
            progress = parse_sampling_progress(progress)

        worker_id = str(worker_id or "").strip()
        if not worker_id:
            raise InvalidTask("worker_id is required")
        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            worker = self._workers.get(worker_id)
            if worker is None:
                worker = WorkerState(
                    worker_id=worker_id,
                    last_seen=now,
                    first_seen_wall=self._wall_clock(),
                )
                self._workers[worker_id] = worker
            worker.last_seen = now

            if not task_id:
                if progress is not None:
                    raise InvalidTask("progress requires task_id and lease_id")
                return {
                    "ok": True,
                    "lease_expires_in": None,
                    "task_expires_in": None,
                }

            task = self._tasks.get(task_id)
            if task is None:
                return self._heartbeat_denied("unknown_task", progress)
            if task.status != RUNNING:
                return self._heartbeat_denied(task.status, progress)
            if task.lease_id != lease_id or task.worker_id != worker_id:
                return self._heartbeat_denied("stale_lease", progress)
            if now >= task.expires_at:
                self._expire_locked(task, "task timed out")
                return self._heartbeat_denied("expired", progress)

            task.lease_expires_at = min(
                now + self.lease_seconds, task.expires_at
            )
            payload: dict[str, object] = {
                "ok": True,
                "lease_expires_in": max(
                    0.0, (task.lease_expires_at or now) - now
                ),
                "task_expires_in": max(0.0, task.expires_at - now),
            }
            if progress is not None:
                accepted, reason = self._apply_progress_locked(task, progress)
                payload["progress_accepted"] = accepted
                if accepted:
                    payload["progress"] = {
                        "value": task.progress_value,
                        "max": task.progress_max,
                        "node": task.progress_node,
                    }
                elif reason:
                    payload["progress_reason"] = reason
            return payload

    # ------------------------------------------------------------------ results

    async def precheck_result(
        self,
        task_id: str,
        lease_id: str,
        worker_id: str,
    ) -> bool:
        """在读取请求体之前确认任务与租约身份。

        返回 ``True`` 表示这是同一租约的幂等重传（任务已完成）；返回 ``False``
        表示租约有效、可以接收结果。任何不匹配都会在消费上传体之前抛出
        :class:`QueueError`，避免并发请求反复落盘。

        注意：这里只做预检，真正的状态迁移仍由 :meth:`complete` 在锁内完成，
        因此预检通过后租约仍然可能过期；``complete`` 会再次校验。
        """

        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            task = self._task_locked(task_id)

            if task.status == DONE:
                if (
                    task.result_lease_id == lease_id
                    and task.result_worker_id == worker_id
                ):
                    return True
                raise StaleLease("task already completed by another lease")
            if task.status == EXPIRED:
                raise TaskExpired("task expired")
            if task.status == FAILED:
                raise TaskNotRunning("task already failed")
            if task.status != RUNNING:
                raise TaskNotRunning("task is not running")
            if task.lease_id != lease_id or task.worker_id != worker_id:
                raise StaleLease("lease does not match the active task")
            if now >= task.expires_at:
                self._expire_locked(task, "task timed out")
                raise TaskExpired("task expired")
            return False

    async def complete(
        self,
        task_id: str,
        lease_id: str,
        worker_id: str,
        result_path: Path,
        result_size: int,
        mime: str,
        rendered_seed: int | None = None,
        preset_tags: tuple[str, str] | None = None,
    ) -> Completion:
        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            task = self._task_locked(task_id)

            if task.status == DONE:
                if (
                    task.result_lease_id == lease_id
                    and task.result_worker_id == worker_id
                ):
                    return Completion(
                        task_id=task.task_id,
                        duplicate=True,
                        result_bytes=task.result_bytes,
                    )
                raise StaleLease("task already completed by another lease")
            if task.status == EXPIRED:
                raise TaskExpired("task expired")
            if task.status == FAILED:
                raise TaskNotRunning("task already failed")
            if task.status != RUNNING:
                raise TaskNotRunning("task is not running")
            if task.lease_id != lease_id or task.worker_id != worker_id:
                raise StaleLease("lease does not match the active task")
            if now >= task.expires_at:
                self._expire_locked(task, "task timed out")
                raise TaskExpired("task expired")

            if not result_path.is_file():
                raise InvalidTask("result file is missing")
            actual_size = result_path.stat().st_size
            if actual_size != result_size:
                raise InvalidTask("result size changed while saving")

            task.status = DONE
            task.rendered_seed = rendered_seed
            task.preset_tags = preset_tags
            task.result_path = result_path
            task.result_bytes = result_size
            task.result_mime = mime
            task.result_lease_id = lease_id
            task.result_worker_id = worker_id
            task.completed_wall = self._wall_clock()
            task.error = ""
            task.lease_id = None
            task.lease_expires_at = None
            self._clear_progress_locked(task)
            self._clear_worker_task_locked(task)
            # 同一个 condition 锁内完成状态迁移：worker 上传成功的瞬间就进入
            # 待审，不存在“已完成但还没标记需审核”的空窗。
            if task.needs_review:
                task.review_state = REVIEW_PENDING
                task.delivery_state = DELIVERY_NONE
                task.review_notice_ready = False
            self._condition.notify_all()
            return Completion(
                task_id=task.task_id,
                duplicate=False,
                result_bytes=result_size,
            )

    # ------------------------------------------------------------------ review

    @staticmethod
    def _review_ref_matches(task: Task, reference: str) -> bool:
        return task.task_id == reference or task.task_id.startswith(reference)

    async def list_pending_reviews(self) -> list[ReviewItem]:
        """列出所有待审条目，供当前唯一审核私聊目标拉取。

        审核目标本身由插件入口按可信事件 UMO 校验；这里不按提示词、用户或来源
        账号过滤，跨生成账号统一到一个收件箱时也能看到全部待审。
        """

        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            now_wall = self._wall_clock()
            items: list[ReviewItem] = []
            for task in self._tasks.values():
                if task.review_state != REVIEW_PENDING:
                    continue
                if task.status != DONE:
                    continue
                # 原会话通知尝试完成前不暴露给审核人，避免抢先出图。
                if not task.review_notice_ready:
                    continue
                items.append(
                    _review_item(
                        task,
                        now_wall,
                        file_available=self._result_file_on_disk_locked(
                            task, now_wall
                        ),
                    )
                )
            items.sort(key=lambda item: item.task_id)
            return items

    async def resolve_review_ref(self, task_ref: object) -> TaskSnapshot:
        """把完整编号或唯一短编号解析为一条“需要审核”的任务。

        只用于审核命令的定位；真正的状态竞争在 :meth:`decide_review` 里用同一
        把锁裁决。未知/非审核任务抛 :class:`TaskNotFound`，短 ID 冲突抛
        :class:`AmbiguousTaskId`。
        """

        reference = str(task_ref or "").strip().lower()
        if not _TASK_REF_RE.fullmatch(reference):
            raise TaskNotFound("invalid task reference")
        async with self._condition:
            self._reap_locked(self._clock())
            if len(reference) == 32:
                task = self._tasks.get(reference)
                if task is None or not task.needs_review:
                    raise TaskNotFound("task not found")
                matches = [task]
            else:
                matches = [
                    task
                    for task in self._tasks.values()
                    if task.needs_review
                    and task.task_id.startswith(reference)
                ]
                if not matches:
                    raise TaskNotFound("task not found")
                if len(matches) > 1:
                    raise AmbiguousTaskId("short task id is ambiguous")
            task = matches[0]
            if task.review_state == REVIEW_PENDING and not task.review_notice_ready:
                raise ReviewNoticePending("review notice is still being sent")
            return _snapshot(task)

    async def resolve_pending_review(self, task_ref: object) -> ReviewItem:
        """解析一张**已就绪**的待审图片，供审核人按任务逐个拉取。

        未完成原会话通知的任务抛 :class:`ReviewNoticePending`；已通过/已驳回
        抛 :class:`ReviewNotPending`；未知/过期任务抛 :class:`TaskNotFound`。
        """

        reference = str(task_ref or "").strip().lower()
        if not _TASK_REF_RE.fullmatch(reference):
            raise TaskNotFound("invalid task reference")
        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            now_wall = self._wall_clock()
            if len(reference) == 32:
                task = self._tasks.get(reference)
                matches = [task] if task is not None else []
            else:
                matches = [
                    task
                    for task in self._tasks.values()
                    if task.needs_review
                    and task.task_id.startswith(reference)
                ]
            if not matches:
                raise TaskNotFound("task not found")
            if len(matches) > 1:
                raise AmbiguousTaskId("short task id is ambiguous")
            task = matches[0]
            if not task.needs_review or task.status != DONE:
                raise TaskNotFound("task not found")
            if task.review_state == REVIEW_PENDING:
                if not task.review_notice_ready:
                    raise ReviewNoticePending(
                        "review notice is still being sent"
                    )
            elif task.review_state == REVIEW_REJECTED:
                raise ReviewNotPending("task was rejected")
            else:
                raise ReviewNotPending("task is not pending review")
            return _review_item(
                task,
                now_wall,
                file_available=self._result_file_on_disk_locked(task, now_wall),
            )

    async def decide_review(
        self,
        task_id: str,
        decision: str,
        reviewer_id: str = "",
    ) -> ReviewDecisionResult:
        """原子地通过或驳回一次审核；重复/并发决定只有第一次生效。"""

        normalized = str(decision or "").strip().lower()
        if normalized not in {"approve", "reject"}:
            raise InvalidTask("review decision must be approve or reject")
        async with self._condition:
            self._reap_locked(self._clock())
            task = self._task_locked(task_id)
            if not task.needs_review or task.status != DONE:
                raise TaskNotFound("task not found")
            if task.review_state != REVIEW_PENDING:
                return ReviewDecisionResult(
                    task_id=task.task_id,
                    review_state=task.review_state,
                    changed=False,
                    result_path=(
                        str(task.result_path) if task.result_path else None
                    ),
                )
            if not task.review_notice_ready:
                raise ReviewNoticePending("review notice is still being sent")

            now_wall = self._wall_clock()
            task.reviewed_wall = now_wall
            task.review_decided_by = str(reviewer_id or "")[:128]
            if normalized == "reject":
                task.review_state = REVIEW_REJECTED
                task.delivery_state = DELIVERY_NONE
                # 驳回立即释放原图；列表仍保留一条“已驳回”记录，直到 TTL。
                path = task.result_path
                task.result_path = None
                task.result_bytes = 0
                task.result_mime = ""
                self._delete_file(path)
                result_path = None
            else:
                task.review_state = REVIEW_APPROVED
                task.delivery_state = DELIVERY_NONE
                result_path = (
                    str(task.result_path) if task.result_path else None
                )
            self._condition.notify_all()
            return ReviewDecisionResult(
                task_id=task.task_id,
                review_state=task.review_state,
                changed=True,
                result_path=result_path,
            )

    async def mark_review_notice_sent(self, task_id: str) -> bool:
        """只允许第一个调用者给原会话发“正在审核”；失败也不重复刷屏。"""

        async with self._condition:
            task = self._tasks.get(task_id)
            if task is None or task.review_notice_sent:
                return False
            task.review_notice_sent = True
            return True

    async def finish_review_notice(self, task_id: str) -> None:
        """标记原会话通知**尝试**完成（成功或失败），之后才开放审核人操作。"""

        async with self._condition:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task.review_notice_ready = True
            self._condition.notify_all()

    async def review_notice_pending_count(self) -> int:
        """仍在通知原会话、暂时不能拉取/决定的待审任务数。"""

        async with self._condition:
            self._reap_locked(self._clock())
            return sum(
                1
                for task in self._tasks.values()
                if task.review_state == REVIEW_PENDING
                and task.status == DONE
                and not task.review_notice_ready
            )

    async def begin_review_delivery(self, task_id: str) -> TaskSnapshot | None:
        """为审核通过的结果占用唯一一次自动投递机会。"""

        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            task = self._tasks.get(task_id)
            if task is None or not task.needs_review:
                return None
            if task.review_state != REVIEW_APPROVED:
                return None
            if task.delivery_state in (DELIVERY_SENDING, DELIVERY_DELIVERED):
                return None
            task.delivery_state = DELIVERY_SENDING
            return _snapshot(task)

    async def finish_review_delivery(
        self, task_id: str, success: bool
    ) -> None:
        """记录自动投递/补领结果；失败保留图片供本人在同 UMO 补领。"""

        async with self._condition:
            task = self._tasks.get(task_id)
            if task is None or not task.needs_review:
                return
            task.delivery_state = (
                DELIVERY_DELIVERED if success else DELIVERY_FAILED
            )
            self._condition.notify_all()

    async def begin_claim(
        self,
        user_id: str,
        task_ref: str,
        owner_scope: str | None = None,
        origin_umo: str | None = None,
    ) -> TaskSnapshot:
        """审核通过且自动投递失败后，原用户在同一 UMO 补领的唯一入口。

        未经审核通过的任务绝不能领取；自动投递成功（``delivered``）或正在发送
        （``sending``）时返回明确的“已发送/正在发送”，不会重复出图。
        """

        target_user = str(user_id)
        target_scope = None if owner_scope is None else str(owner_scope)
        target_umo = None if origin_umo is None else str(origin_umo)
        reference = str(task_ref or "").strip().lower()
        if not _TASK_REF_RE.fullmatch(reference):
            raise TaskNotFound("invalid task reference")

        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            now_wall = self._wall_clock()
            if len(reference) == 32:
                task = self._tasks.get(reference)
                if task is None:
                    raise TaskNotFound("task not found")
                matches = [task]
            else:
                # 先按本人 + 同账号 + 同 UMO 过滤，再做短 ID 歧义判断，避免
                # 他人任务的前缀影响结果或泄露存在性。
                matches = [
                    task
                    for task in self._tasks.values()
                    if task.user_id == target_user
                    and task.needs_review
                    and (
                        target_scope is None
                        or task.owner_scope == target_scope
                    )
                    and (
                        target_umo is None
                        or task.origin_umo == target_umo
                    )
                    and task.task_id.startswith(reference)
                ]
                if not matches:
                    raise TaskNotFound("task not found")
                if len(matches) > 1:
                    raise AmbiguousTaskId("short task id is ambiguous")

            task = matches[0]
            if (
                task.user_id != target_user
                or (
                    target_scope is not None
                    and task.owner_scope != target_scope
                )
                or (
                    target_umo is not None
                    and task.origin_umo != target_umo
                )
                or not task.needs_review
            ):
                # 未知、他人的、另一个适配器账号或另一个会话统一报不存在。
                raise TaskNotFound("task not found")
            if task.review_state == REVIEW_PENDING:
                raise ReviewPending("task is waiting for review")
            if task.review_state == REVIEW_REJECTED:
                raise ReviewRejected("task was rejected")
            if task.review_state != REVIEW_APPROVED:
                raise TaskNotFound("task not found")
            if task.status != DONE:
                raise TaskResultNotReady("task has not completed")
            if task.delivery_state == DELIVERY_DELIVERED:
                raise AlreadyDelivered("task was already delivered")
            if task.delivery_state == DELIVERY_SENDING:
                raise DeliveryInProgress("task delivery is in progress")
            if not self._result_file_available_locked(task, now_wall):
                raise ResultUnavailable("result file is unavailable")
            task.delivery_state = DELIVERY_SENDING
            self._condition.notify_all()
            return _snapshot(task)

    async def fail(
        self,
        task_id: str,
        lease_id: str,
        worker_id: str,
        error: str,
    ) -> None:
        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            task = self._task_locked(task_id)

            if task.status == FAILED:
                if task.result_lease_id == lease_id and task.result_worker_id == worker_id:
                    return
                raise StaleLease("task already failed by another lease")
            if task.status == EXPIRED:
                raise TaskExpired("task expired")
            if task.status == DONE:
                raise TaskNotRunning("task already completed")
            if task.status != RUNNING:
                raise TaskNotRunning("task is not running")
            if task.lease_id != lease_id or task.worker_id != worker_id:
                raise StaleLease("lease does not match the active task")
            if now >= task.expires_at:
                self._expire_locked(task, "task timed out")
                raise TaskExpired("task expired")

            task.status = FAILED
            task.error = str(error or "worker reported failure")[:500]
            task.completed_wall = self._wall_clock()
            task.result_lease_id = lease_id
            task.result_worker_id = worker_id
            task.lease_id = None
            task.lease_expires_at = None
            self._clear_progress_locked(task)
            self._clear_worker_task_locked(task)
            self._condition.notify_all()

    async def wait_result(
        self, task_id: str, timeout_seconds: float
    ) -> TaskSnapshot:
        deadline = self._clock() + max(0.0, float(timeout_seconds))
        async with self._condition:
            while True:
                now = self._clock()
                self._reap_locked(now)
                task = self._tasks.get(task_id)
                if task is None:
                    raise TaskNotFound("task not found")
                if task.status in TERMINAL_STATUSES:
                    return _snapshot(task)
                remaining = deadline - now
                if remaining <= 0:
                    raise ResultTimeout("timed out waiting for the worker result")
                await self._wait_locked(remaining)

    async def release_result(self, task_id: str) -> None:
        """结果发送给 QQ 后删除本地图片，保留轻量状态记录。

        审核任务只有在“已通过且已成功投递”后才允许释放；待审、已通过未投递
        或发送失败可补领时，即便调用方误调也必须保留图片。
        """

        async with self._condition:
            task = self._tasks.get(task_id)
            if task is None or task.result_path is None:
                return
            if task.needs_review:
                ready = (
                    task.review_state == REVIEW_APPROVED
                    and task.delivery_state == DELIVERY_DELIVERED
                )
                if not ready:
                    return
            path = task.result_path
            task.result_path = None
            self._delete_file(path)

    def _result_file_on_disk_locked(
        self, task: Task, now_wall: float
    ) -> bool:
        """只判断“已完成、保留期内、文件存在”，不看审核状态。"""

        if task.status != DONE or task.result_path is None:
            return False
        completed = task.completed_wall or task.created_wall
        if now_wall - completed > self.result_ttl_seconds:
            return False
        try:
            return task.result_path.is_file()
        except OSError:
            return False

    def _result_file_available_locked(self, task: Task, now_wall: float) -> bool:
        """在持有 condition 时确认结果仍在保留期且文件存在。

        审核任务必须审核通过；待审/驳回一律不可下载、不可公开读取、不可领取。
        """

        if task.needs_review and task.review_state != REVIEW_APPROVED:
            return False
        return self._result_file_on_disk_locked(task, now_wall)

    async def owner_prompt(
        self, user_id: str, owner_scope: str, reference: str, *, origin: str | None = None,
        completed_only: bool = False,
    ) -> TaskSnapshot:
        """读取保留期内的本人任务；续画还必须匹配会话及已可见的成图。"""
        ref = reference.lower()
        if ref != "latest" and not _TASK_REF_RE.fullmatch(ref):
            raise TaskNotFound("invalid task reference")
        async with self._condition:
            self._reap_locked(self._clock())
            matches = [
                task for task in reversed(self._tasks.values())
                if task.user_id == str(user_id) and task.owner_scope == owner_scope
                and (origin is None or task.origin_umo == origin)
                and (ref == "latest" or task.task_id.startswith(ref))
                and (not completed_only or (
                    task.status == DONE
                    and (not task.needs_review or task.review_state == REVIEW_APPROVED)
                ))
            ]
            if not matches:
                raise TaskNotFound("task not found")
            if ref != "latest" and len(matches) > 1:
                raise AmbiguousTaskId("short task id is ambiguous")
            return _snapshot(matches[0])

    async def resolve_download(
        self,
        user_id: str,
        task_ref: str,
        owner_scope: str | None = None,
    ) -> TaskSnapshot:
        """解析本人下载请求，返回可下载的已完成任务快照。

        支持 8 位短 ID 与完整 32 位编号：

        - 只在本人的任务里做短 ID 匹配。命中多个时报
          :class:`AmbiguousTaskId`，让用户改用完整编号；其他人即使有相同前缀，
          也不会影响结果，更不会出现在错误里。
        - 其他用户的任务、未知任务和已过保留期的任务统一抛
          :class:`TaskNotFound`，避免枚举。
        - 本人任务尚未完成抛 :class:`TaskResultNotReady`；已完成但文件已被
          释放/删除/过期抛 :class:`ResultUnavailable`。
        """

        target_user = str(user_id)
        target_scope = None if owner_scope is None else str(owner_scope)
        reference = str(task_ref or "").strip().lower()
        if not _TASK_REF_RE.fullmatch(reference):
            raise TaskNotFound("invalid task reference")

        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            now_wall = self._wall_clock()

            if len(reference) == 32:
                task = self._tasks.get(reference)
                if (
                    task is None
                    or task.user_id != target_user
                    or (
                        target_scope is not None
                        and task.owner_scope != target_scope
                    )
                ):
                    # 不区分“不存在”“别人的任务”和“另一个适配器账号的任务”。
                    raise TaskNotFound("task not found")
                matches = [task]
            else:
                matches = [
                    task
                    for task in self._tasks.values()
                    if task.user_id == target_user
                    and (
                        target_scope is None
                        or task.owner_scope == target_scope
                    )
                    and task.task_id.startswith(reference)
                ]
                if not matches:
                    raise TaskNotFound("task not found")
                if len(matches) > 1:
                    raise AmbiguousTaskId("short task id is ambiguous")

            task = matches[0]
            if task.needs_review:
                if task.review_state == REVIEW_PENDING:
                    raise ReviewPending("task is waiting for review")
                if task.review_state == REVIEW_REJECTED:
                    raise ReviewRejected("task was rejected")
                if task.review_state != REVIEW_APPROVED:
                    raise ResultUnavailable("task has no downloadable result")
            if task.status in (QUEUED, RUNNING):
                raise TaskResultNotReady("task has not completed")
            if task.status != DONE:
                raise ResultUnavailable("task has no downloadable result")
            if not self._result_file_available_locked(task, now_wall):
                raise ResultUnavailable("result file is unavailable")
            return _snapshot(task)

    async def result_for_link(
        self, task_id: str
    ) -> tuple[Path, str] | None:
        """给已通过签名校验的公开链接取结果文件；不存在/过期返回 ``None``。

        这里不校验用户身份，因为调用方已经验证了进程签发、短时有效的链接；
        仍然只返回完整任务编号对应、状态为 done、在保留期内且文件存在的记录。
        """

        if not isinstance(task_id, str) or not re.fullmatch(r"[0-9a-f]{32}", task_id):
            return None
        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            task = self._tasks.get(task_id)
            if task is None:
                return None
            if not self._result_file_available_locked(task, self._wall_clock()):
                return None
            assert task.result_path is not None
            return task.result_path, (task.result_mime or "")

    async def reap_expired(self) -> None:
        """主动回收过期任务与结果文件。

        服务端会周期性调用它，保证即使长时间没有新任务/心跳，过期成品也不会
        一直留在磁盘上。
        """

        async with self._condition:
            self._reap_locked(self._clock())

    # ------------------------------------------------------------------ status

    async def task_status(self, task_id: str) -> str | None:
        """返回单个任务的当前状态；不存在时返回 ``None``。

        只输出状态字符串，不暴露 prompt、发送者或结果路径，供受理回复在发送前
        取一次尽量新的快照。
        """

        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            task = self._tasks.get(task_id)
            return task.status if task is not None else None

    async def status(self) -> dict[str, object]:
        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            active = self._active_locked()
            counts = {QUEUED: 0, RUNNING: 0, DONE: 0, FAILED: 0, EXPIRED: 0}
            review_counts = {
                "pending": 0,
                "approved": 0,
                "rejected": 0,
                "awaiting_claim": 0,
            }
            for task in self._tasks.values():
                counts[task.status] = counts.get(task.status, 0) + 1
                if not task.needs_review:
                    continue
                if task.review_state in review_counts:
                    review_counts[task.review_state] += 1
                if task.delivery_state == DELIVERY_FAILED:
                    review_counts["awaiting_claim"] += 1
            workers = [
                {
                    "worker_id": worker.worker_id,
                    "online": self._worker_online_locked(worker, now),
                    "active_task_id": worker.active_task_id,
                    "last_seen_seconds_ago": round(now - worker.last_seen, 1),
                }
                for worker in self._workers.values()
            ]
            return {
                "queue_size": len(active),
                "max_queue_size": self.max_queue_size,
                "max_pending_per_user": self.max_pending_per_user,
                "single_concurrency": True,
                "counts": counts,
                "review_counts": review_counts,
                "workers": workers,
                "worker_online": self._has_online_worker_locked(now),
                "task_timeout_seconds": self.task_timeout_seconds,
                "lease_seconds": self.lease_seconds,
            }

    async def status_for_user(
        self, user_id: str, owner_scope: str | None = None
    ) -> dict[str, int]:
        target_user = str(user_id)
        target_scope = None if owner_scope is None else str(owner_scope)
        async with self._condition:
            self._reap_locked(self._clock())
            result = {
                "queued": 0,
                "running": 0,
                "done": 0,
                "failed": 0,
                "expired": 0,
                "reviewing": 0,
                "rejected": 0,
                "awaiting_claim": 0,
            }
            for task in self._tasks.values():
                if task.user_id != target_user:
                    continue
                if (
                    target_scope is not None
                    and task.owner_scope != target_scope
                ):
                    continue
                if task.status == DONE and task.needs_review:
                    if task.review_state == REVIEW_PENDING:
                        result["reviewing"] += 1
                    elif task.review_state == REVIEW_REJECTED:
                        result["rejected"] += 1
                    elif task.delivery_state == DELIVERY_FAILED:
                        result["awaiting_claim"] += 1
                    else:
                        result["done"] += 1
                    continue
                result[task.status] = result.get(task.status, 0) + 1
            return result

    async def list_user_tasks(
        self, user_id: str, owner_scope: str | None = None
    ) -> list[UserTaskView]:
        """返回某用户尚在保留期内的任务，活动任务优先。

        排序复用队列自身的规则：生成中的任务在前，等待任务按 ``created_at``
        排序（与 :meth:`claim` 的领取顺序一致）；终态任务按完成时间倒序。
        ``queue_rank`` 是全局活动队列名次：生成中的任务占第 1 位，等待任务
        依次排在后面。这里只返回名次，不暴露其他人的任务内容。

        ``_reap_locked`` 会执行既有的超时处理与 TTL 淘汰，因此调用方看到的
        就是当前仍被队列保留的任务。

        ``owner_scope`` 省略（``None``）时保持旧的“只看 user_id”行为；插件入口
        总会显式传入适配器作用域，从而隔离同 sender 的多个官方账号。
        """

        target_user = str(user_id)
        target_scope = None if owner_scope is None else str(owner_scope)
        async with self._condition:
            now = self._clock()
            self._reap_locked(now)
            now_wall = self._wall_clock()

            running = sorted(
                (
                    task
                    for task in self._tasks.values()
                    if task.status == RUNNING
                ),
                key=lambda item: (item.created_at, item.sequence),
            )
            queued = sorted(
                (
                    task
                    for task in self._tasks.values()
                    if task.status == QUEUED
                ),
                key=lambda item: (item.created_at, item.sequence),
            )
            ranks = {
                task.task_id: index
                for index, task in enumerate(running + queued, start=1)
            }

            mine = [
                task
                for task in self._tasks.values()
                if task.user_id == target_user
                and (
                    target_scope is None
                    or task.owner_scope == target_scope
                )
            ]
            active_mine = sorted(
                (
                    task
                    for task in mine
                    if task.status in (QUEUED, RUNNING)
                ),
                key=lambda item: ranks[item.task_id],
            )
            terminal_mine = sorted(
                (
                    task
                    for task in mine
                    if task.status in TERMINAL_STATUSES
                ),
                key=lambda item: (
                    item.completed_wall or item.created_wall,
                    item.created_wall,
                    item.sequence,
                ),
                reverse=True,
            )

            views: list[UserTaskView] = []
            for task in active_mine + terminal_mine:
                if task.status == RUNNING:
                    started = task.started_wall or task.created_wall
                    elapsed = max(0.0, now_wall - started)
                elif task.status in TERMINAL_STATUSES:
                    started = task.started_wall or task.created_wall
                    finished = task.completed_wall or now_wall
                    elapsed = max(0.0, finished - started)
                else:
                    elapsed = None
                views.append(
                    UserTaskView(
                        task_id=task.task_id,
                        prompt=task.prompt,
                        status=task.status,
                        error=task.error,
                        queue_rank=ranks.get(task.task_id),
                        wait_seconds=max(0.0, now_wall - task.created_wall),
                        elapsed_seconds=elapsed,
                        progress=_progress_snapshot(task),
                        negative=(
                            task.generation.negative
                            if task.generation is not None
                            else ""
                        ),
                        review_state=task.review_state,
                        delivery_state=task.delivery_state,
                        image_available=self._result_file_available_locked(
                            task, now_wall
                        ),
                    )
                )
            return views

    async def active_task_count(self) -> int:
        async with self._condition:
            return sum(
                1
                for task in self._tasks.values()
                if task.status in (QUEUED, RUNNING)
            )

    async def retained_task_ids(self) -> set[str]:
        """当前仍在内存/TTL 内的任务编号；供插件清理审核投递目标缓存。"""

        async with self._condition:
            self._reap_locked(self._clock())
            return set(self._tasks)

    # ------------------------------------------------------------------ shutdown

    async def close(self) -> None:
        """停止接收任务，并清理所有结果文件。

        队列状态只在内存中，服务关闭后不会恢复；若不在此时删除结果文件，
        已取消投递或未投递的图片就会永久遗留在 ``results/`` 目录。
        """

        async with self._condition:
            self._closed = True
            for task in self._tasks.values():
                self._delete_file(task.result_path)
                task.result_path = None
            self._tasks.clear()
            self._workers.clear()
            self._condition.notify_all()

    @property
    def closed(self) -> bool:
        return self._closed
