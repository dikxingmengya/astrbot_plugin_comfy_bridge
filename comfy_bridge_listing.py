"""把队列里的本人任务格式化成适合 QQ 单条消息的紧凑列表。

列表只展示短任务 ID 和状态，不展示提示词、负面词或工作器错误原因（这些内容
可能很长，也可能包含用户原文）。排队任务显示全局名次；生成中任务显示已耗时，
并在收到真实心跳进度后显示当前采样节点百分比，没有进度时明确显示「等待采样」，
绝不按耗时估算。终态（已完成/失败/超时）只显示状态，不显示终态耗时或原因。

``format_task_list`` 仍只做纯函数展示，不导入 astrbot，也不访问队列内部；筛选、
排序、分页配置和真实采样语义仍由队列与调用方决定。
"""

from __future__ import annotations

from .comfy_bridge_queue import (
    DELIVERY_FAILED,
    DONE,
    EXPIRED,
    FAILED,
    QUEUED,
    REVIEW_APPROVED,
    REVIEW_PENDING,
    REVIEW_REJECTED,
    RUNNING,
    SamplingProgress,
    UserTaskView,
)

DEFAULT_LIST_PAGE_SIZE = 6
MAX_LIST_PAGE_SIZE = 8
MAX_LIST_MESSAGE_CHARS = 1000
LIST_COMMAND = "/生图列表"


def format_duration(seconds: float) -> str:
    """把秒数格式化为紧凑的 ``45s`` / ``2m05s`` / ``1h02m``。"""

    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def progress_percent(progress: SamplingProgress) -> int:
    """把节点步数换算成 0..100 的整数百分比。

    使用整数向下取整；只要 ``value < max`` 就强制不超过 99，避免 999/1000 被
    舍入成 100% 而让用户误以为图片已经生成完毕。``value == max`` 可以是 100%，
    但调用方必须继续显示「生成中」。
    """

    if progress.max <= 0:
        return 0
    value = max(0, min(progress.value, progress.max))
    percent = (value * 100) // progress.max
    if percent >= 100 and value < progress.max:
        return 99
    return max(0, min(100, percent))


def format_task_state(view: UserTaskView) -> str:
    """把单个任务视图格式化成状态文案，不包含短 ID。

    纯文本列表与状态网页共用这一份规则：审核状态优先于生成状态；排队只显示
    全局名次；生成中显示真实耗时与采样百分比（没有进度时明确「等待采样」）；
    终态只显示「已完成 / 失败 / 超时」。不显示提示词、负面词、原因或工作器
    标识，也不按时间估算百分比。
    """

    # 审核状态优先于生成状态展示，保持每条只有短 ID + 状态。
    if view.review_state == REVIEW_PENDING:
        return "审核中"
    if view.review_state == REVIEW_REJECTED:
        return "已驳回"
    if view.review_state == REVIEW_APPROVED and view.delivery_state == DELIVERY_FAILED:
        return "审核通过，待领取"
    if view.status == QUEUED:
        rank = str(view.queue_rank) if view.queue_rank else "?"
        return f"排队中（全局第 {rank} 位）"
    if view.status == RUNNING:
        elapsed = format_duration(view.elapsed_seconds or 0.0)
        if view.progress is not None:
            return (
                f"生成中（已 {elapsed}，采样 "
                f"{progress_percent(view.progress)}%）"
            )
        return f"生成中（已 {elapsed}，等待采样）"
    if view.status == DONE:
        return "已完成"
    if view.status == FAILED:
        return "失败"
    if view.status == EXPIRED:
        return "超时"
    return str(view.status or "未知")


def _format_item(view: UserTaskView) -> str:
    """只输出 ``[短ID] 状态``；终态不再附带提示词、原因或耗时。"""

    return f"[{view.task_id[:8]}] {format_task_state(view)}"


def format_task_list(
    tasks: list[UserTaskView],
    page: int = 1,
    page_size: int = DEFAULT_LIST_PAGE_SIZE,
    *,
    max_chars: int = MAX_LIST_MESSAGE_CHARS,
) -> str:
    """格式化一页本人任务。

    调用方（队列）已经按“活动任务优先、等待按入队顺序、终态按完成时间倒序”
    排好 ``tasks``；这里只负责切页、越界提示、下一页命令和长度兜底。
    """

    requested_page = max(1, int(page))
    size = max(1, min(MAX_LIST_PAGE_SIZE, int(page_size)))
    total = len(tasks)
    total_pages = max(1, (total + size - 1) // size)

    if total_pages == 1:
        lines = ["生图任务"]
    else:
        lines = [f"生图任务（第 {requested_page}/{total_pages} 页）"]

    if total == 0:
        lines.append("暂无生图任务。")
    else:
        start = (requested_page - 1) * size
        chunk = tasks[start : start + size] if start < total else []
        if not chunk:
            lines.append(
                f"没有第 {requested_page} 页；"
                f"请发送 {LIST_COMMAND} {total_pages}。"
            )
        else:
            lines.extend(_format_item(task) for task in chunk)
            if requested_page < total_pages:
                lines.append(
                    f"下一页：{LIST_COMMAND} {requested_page + 1}"
                )

    text = "\n".join(lines)
    if max_chars > 0 and len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text
