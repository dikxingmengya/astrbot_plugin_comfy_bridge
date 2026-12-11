"""QQ 文生图菜单与「已受理」富消息：一条被动 Markdown + 键盘，以及纯文本兜底。

设计约束：

* 生成指令是 ``/文生图``；参数名、参数值和短预设开关只用英文。
* 菜单正文只保留标题、一句「选预设后补提示词」的操作说明和用法索引入口，
  不列参数、旗标、示例或负面规则；参数与各指令用法统一由 ``/生图用法`` 返回。
* 生成参数错误在 QQ 官方只回一条短 Markdown + 同一行两个按钮
  「查看用法」「菜单」，分别发送 ``/生图用法 ? 指令名``、``/生图菜单``；
  富消息失败时同一客户端/原消息 ID 改发纯文本错误和可手动发送的用法命令。
* 只使用事件上已有的 QQ 官方 botpy 客户端（``event.bot.api``）和收到消息的
  ``message_id``，走被动回复；不复用其它插件自己的应用凭据，也不自行申请令牌。
* 不替换或包装 AstrBot / botpy 的类方法，不改它们的发送路径。
* 群聊走 ``post_group_message``，C2C 走 ``post_c2c_message``；两者都带
  ``msg_type=2``、``markdown``、``keyboard`` 和原消息 ID。
* 菜单 10 个按钮（7 个预设 + 列表/状态/用法 3 个导航）最多 2 个/行、
  最多 5 行；预设按钮 ``enter=False``，只填入英文指令模板，必须补提示词后
  手动发送；导航按钮 ``enter=True``，点击即发送原指令。
* 「已受理」复用同一套目标解析/发送函数/``msg_seq``，正文按发送前快照只输出
  排队中或生成中两种统一文案；附列表/状态 2 个 ``enter=True`` 快捷按钮，最多
  2 个/行，不再提供菜单按钮。
* 公开结果配置可用时，完成结果优先把已重编码的缩略图上传为 QQ 官方
  ``qqbot-media://image/v1/`` 素材，再发一条「完成文案 + 带尺寸预览」Markdown；
  同一行附菜单/原图下载两个按钮。发送走 ``event.bot.api._http.request(Route,
  json=payload)``，以便携带顶层 ``force_verify_image_resource`` 并保留
  ``msg_seq`` 撞号重试；发送后（成功或失败）只删除本次素材。
* 素材上传不可用时，只有带 ``force_verify_image_resource`` 的平台侧校验外链才
  作为回退；仍失败则返回 ``False``，由主插件回退原有的文字 + 原图，避免破图。
* 富消息发送失败时，用同一客户端、同一原消息 ID 发 ``msg_type=0`` 的纯文本
  受理。纯文本文案与 Markdown 完全一致，不依赖按钮。
* :func:`send_menu` / :func:`send_task_ack` / :func:`send_usage_reply` 只返回
  是否已经发出；调用方据此 ``event.stop_event()``，避免 AstrBot 管线再发一遍。
  本模块不调用 ``stop_event``，也不处理权限。
"""

from __future__ import annotations

import asyncio
import inspect
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from . import comfy_bridge_media as media
from .comfy_bridge_security import USAGE_COMMAND, build_usage_hint

try:  # 单元测试可以在没有 astrbot 的环境里直接导入本模块
    from astrbot.api import logger
except Exception:  # pragma: no cover - 只在脱离 AstrBot 的单测里走到
    import logging

    logger = logging.getLogger(__name__)

GENERATE_COMMAND = "/文生图"
MENU_COMMAND = "/生图菜单"
PARAMS_COMMAND = "/生图参数"
TASK_LIST_COMMAND = "/生图列表"
STATUS_COMMAND = "/生图状态"
DOWNLOAD_COMMAND = "/生图下载"
RESULT_PREVIEW_ALT = "预览"

# 完成卡片只接受队列签发的完整 32 位编号；它同时用于预览 URL 和下载按钮参数。
_TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# 任务快照里的生成中状态；其余状态一律按“排队中”展示。
RUNNING_STATUS = "running"

DEFAULT_MODEL = "v4"
DEFAULT_PROFILE = "fast-hands"
DEFAULT_OPTION = "-v4 -fast-hands"

MODELS: tuple[str, ...] = ("v4", "v3.1", "realvisxl")
PROFILES: tuple[str, ...] = ("fast", "fast-hands", "hd-hands")
MODEL_PROFILES: dict[str, tuple[str, ...]] = {
    "v4": PROFILES,
    "v3.1": PROFILES,
    "realvisxl": ("fast",),
}
SHORT_SWITCHES: tuple[str, ...] = (
    "-v4",
    "-v31",
    "-realvisxl",
    "-fast",
    "-fast-hands",
    "-hd-hands",
)
LONG_OPTIONS: tuple[str, ...] = ("--model", "--profile", "--no-system")

STYLE_NORMAL = 1
STYLE_PRIMARY = 4
# QQ 官方按钮 ``render_data.style`` 只有四种：0 灰色线框、1 蓝色线框、3 白底红字、
# 4 蓝底白字（见 QQ 开放平台「消息按钮」文档）。审核的「驳回」用 3 让它在
# 客户端上明显是红色的危险操作，「通过」继续用蓝底白字。
STYLE_DANGER = 3
# QQ 手机端按钮更窄：按完整标签的最长宽度设为 14 个半角单位，未知宽度字符按 2 计。
MAX_LABEL_UNITS = 14
MAX_ROWS = 5
MAX_BUTTONS_PER_ROW = 2

# QQ 官方适配器自己发图片时用 random.randint(1, 10000) 作为 msg_seq；这里从
# 10001 起取，尽量避开同一 msg_id 下的撞号。撞了会在发送层换号重试一次。
_MIN_MSG_SEQ = 10001
_MAX_MSG_SEQ = 100000


@dataclass(frozen=True, slots=True)
class MenuOption:
    """一个生图预设。

    ``label`` 是键盘按钮上的中文可读名；``arguments`` 是按钮真正写入输入框的
    英文短预设，例如 ``-v4 -fast-hands``。两者都不含提示词。
    """

    label: str
    arguments: str
    description: str
    style: int = STYLE_NORMAL

    @property
    def command(self) -> str:
        """按钮写入的指令模板；末尾留一个空格给用户补提示词。"""

        return f"{GENERATE_COMMAND} {self.arguments} "


OPTIONS: tuple[MenuOption, ...] = (
    MenuOption(
        label="V4 快速+修手",
        arguments="-v4 -fast-hands",
        description="默认档",
        style=STYLE_PRIMARY,
    ),
    MenuOption(
        label="V4 高清+修手",
        arguments="-v4 -hd-hands",
        description="高清档",
    ),
    MenuOption(
        label="V3.1 快速+修手",
        arguments="-v31 -fast-hands",
        description="默认档",
    ),
    MenuOption(
        label="V3.1 高清+修手",
        arguments="-v31 -hd-hands",
        description="高清档",
    ),
    MenuOption(
        label="V4 快速",
        arguments="-v4 -fast",
        description="快速档",
    ),
    MenuOption(
        label="V3.1 快速",
        arguments="-v31 -fast",
        description="快速档",
    ),
    MenuOption(
        label="写实 快速",
        arguments="-realvisxl -fast",
        description="写实档",
    ),
)


def _units(text: str) -> int:
    """按 QQ 按钮文字的口径计宽：全角/宽字符算 2，其它算 1。"""

    import unicodedata

    return sum(
        2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text
    )


def _bold(text: str, markdown: bool) -> str:
    return f"**{text}**" if markdown else text


# QQ 官方 Markdown 仍是 Markdown：错误提示里可能带用户输入的 token/页码，
# 只转义会改变格式的字符，纯文本兜底保持原文，便于直接复制。
_MARKDOWN_SPECIAL_RE = re.compile(r"([\\`*_\[\]<>#|~])")


def escape_markdown(text: object) -> str:
    """转义富消息正文里的 Markdown 控制字符，不改变纯文本内容。"""

    return _MARKDOWN_SPECIAL_RE.sub(r"\\\1", str(text))


def build_menu(markdown: bool = True) -> str:
    """生成极简的文生图菜单正文。

    只保留标题、一句操作说明和用法索引入口；参数、短开关、示例、负面规则和
    模型档位说明全部移到 ``/生图用法``，避免菜单在手机上过长。

    Args:
        markdown: ``True`` 返回 QQ Markdown 正文；``False`` 返回不含 Markdown
            标记、可直接复制到输入框的纯文本。

    Returns:
        3 行短正文；纯文本兜底同样带 ``/生图用法`` 入口。
    """

    markdown = bool(markdown)
    lines: list[str] = [
        _bold("🎨 生图菜单", markdown),
        "选择预设后补提示词再发送。",
        f"用法：{USAGE_COMMAND}",
    ]
    return "\n".join(lines)


def _button(
    index: int,
    label: str,
    data: str,
    style: int = STYLE_NORMAL,
    *,
    enter: bool = False,
    action_type: int = 2,
) -> dict[str, Any]:
    if _units(label) > MAX_LABEL_UNITS:
        raise ValueError(f"按钮文字超过 {MAX_LABEL_UNITS} 个半角单位：{label!r}")
    action: dict[str, Any] = {
        "type": action_type,
        "permission": {"type": 2},  # 2 = 所有人可点
        "data": data,
        "unsupport_tips": (
            "当前 QQ 版本不支持按钮，请手动输入指令"
            if action_type == 2
            else "当前 QQ 版本不支持按钮，请手动打开链接"
        ),
    }
    if action_type == 2:
        # 2 = 指令按钮：点击后把 data 填进输入框。预设 False（补提示词）；
        # 快捷操作 True（点了就发）。
        action["enter"] = enter
    return {
        "id": f"comfy_menu_{index}",
        "render_data": {
            "label": label,
            "visited_label": label,
            "style": style,
        },
        "action": action,
    }


def _url_button(index: int, label: str, url: str) -> dict[str, Any]:
    """生成 ``type=0`` 的 URL 跳转按钮；data 必须是签名 HTTPS 地址。"""

    return _button(
        index,
        label,
        _public_url(url),
        action_type=0,
    )


def _keyboard(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """校验行数与每行按钮数后包成 QQ ``keyboard`` 结构。"""

    if len(rows) > MAX_ROWS:
        raise ValueError(f"按钮最多 {MAX_ROWS} 行，当前 {len(rows)} 行")
    for row in rows:
        buttons = row.get("buttons") or []
        if not buttons:
            raise ValueError("按钮行不能为空")
        if len(buttons) > MAX_BUTTONS_PER_ROW:
            raise ValueError(
                f"每行最多 {MAX_BUTTONS_PER_ROW} 个按钮，当前 {len(buttons)} 个"
            )
    return {"content": {"rows": rows}}


def build_keyboard() -> dict[str, Any]:
    """生成 QQ ``keyboard`` 结构：10 个按钮，2 个/行，共 5 行。

    7 个预设按模型/档位两两排布，然后接列表、状态、用法 3 个导航按钮。
    预设 ``enter=False``，只把英文短预设填入输入框；导航 ``enter=True``，
    点击直接发送原指令。本模块沿用 ``send_menu`` 的同一套发送路径，不额外
    发起调用。
    """

    option_buttons = [
        _button(index, option.label, option.command, option.style)
        for index, option in enumerate(OPTIONS)
    ]
    nav_buttons = [
        _button(len(OPTIONS), "任务列表", TASK_LIST_COMMAND, enter=True),
        _button(len(OPTIONS) + 1, "状态", STATUS_COMMAND, enter=True),
        _button(len(OPTIONS) + 2, "用法", USAGE_COMMAND, enter=True),
    ]
    entries = [*option_buttons, *nav_buttons]
    rows = [
        {"buttons": entries[index : index + MAX_BUTTONS_PER_ROW]}
        for index in range(0, len(entries), MAX_BUTTONS_PER_ROW)
    ]
    return _keyboard(rows)


def build_usage_keyboard(command: str) -> dict[str, Any]:
    """生成错误卡片的同一行两个快捷按钮。

    ``command`` 是用法目标（例如 ``文生图`` / ``生图列表``），第一个按钮数据为
    ``/生图用法 ? 指令名``，第二个固定发送 ``/生图菜单``。两个按钮都
    ``enter=True``，id 分别为 ``comfy_menu_0`` / ``comfy_menu_1``，同一行排布。
    """

    target = str(command or "").strip().lstrip("/／").strip()
    if not target or any(ch.isspace() for ch in target):
        raise ValueError("用法按钮需要单个指令名")
    buttons = [
        _button(
            0,
            "查看用法",
            f"{USAGE_COMMAND} ? {target}",
            enter=True,
        ),
        _button(1, "菜单", MENU_COMMAND, enter=True),
    ]
    return _keyboard([{"buttons": buttons}])


def _full_task_id(task_id: object) -> str:
    text = str(task_id or "").strip().lower()
    if not _TASK_ID_RE.fullmatch(text):
        raise ValueError("完成卡片需要完整 32 位任务编号")
    return text


def _public_url(url: object) -> str:
    """只接受本插件签发的 HTTPS 链接，避免把用户输入拼进 Markdown。"""

    text = str(url or "").strip()
    if not text.startswith("https://"):
        raise ValueError("公开结果链接必须是 https://")
    if any(ch.isspace() or ch in "()[]<>\"'\\`" for ch in text):
        raise ValueError("公开结果链接包含不安全的 Markdown 字符")
    return text


def _image_url(url: object) -> str:
    """完成卡片图片地址：QQ 素材引用或已校验的 HTTPS 外链。"""

    text = str(url or "").strip()
    if text.startswith(media.MEDIA_REFERENCE_PREFIX):
        if not media.is_markdown_media_reference(text):
            raise ValueError("qqbot-media 素材引用不合法")
        return text
    return _public_url(text)


def build_result_markdown(
    task_id: str,
    preview_url: str,
    width: int,
    height: int,
) -> str:
    """生成 QQ 官方完成卡片正文：完成文案 + 带尺寸的预览图。

    正文只保留两行：``生图完成（任务 短ID）`` 与
    ``![预览 #宽px #高px](图片地址)``。图片地址优先是
    ``qqbot-media://image/v1/`` 素材引用，回退时才是受校验的 HTTPS 外链。
    宽度/高度来自实际缩略图，保持原图宽高比，供 QQ Markdown 预留正确布局。
    """

    full_id = _full_task_id(task_id)
    preview_width = max(1, int(width))
    preview_height = max(1, int(height))
    return (
        f"生图完成（任务 {full_id[:8]}）\n"
        f"![{RESULT_PREVIEW_ALT} #{preview_width}px #{preview_height}px]"
        f"({_image_url(preview_url)})"
    )


def build_result_keyboard(
    task_id: str, download_url: str | None = None
) -> dict[str, Any]:
    """完成卡片的同一行两个按钮：菜单 / 原图下载。

    ``download_url`` 是主插件传入的可选签名 HTTPS 链接：有 URL 时统一用
    ``action.type=0`` 的「原图下载」跳转按钮，私聊/群聊都直接下载，不自动发送
    ``/生图下载``；没有 URL 或旧调用方仍沿用发送 ``/生图下载 <完整编号>`` 的
    授权指令按钮。
    """

    full_id = _full_task_id(task_id)
    if download_url:
        download_button = _url_button(1, "原图下载", download_url)
    else:
        download_button = _button(
            1,
            "原图下载",
            f"{DOWNLOAD_COMMAND} {full_id}",
            enter=True,
        )
    buttons = [
        _button(0, "菜单", MENU_COMMAND, enter=True),
        download_button,
    ]
    return _keyboard([{"buttons": buttons}])


def build_download_keyboard(download_url: str) -> dict[str, Any]:
    """``/生图下载`` 回复里的单个 URL 跳转按钮（action.type=0）。"""

    return _keyboard([{"buttons": [_url_button(0, "下载原图", download_url)]}])


def build_download_markdown(task_id: str, download_url: str) -> str:
    """QQ 官方原图下载富消息正文（下载链接仍由 HTTP 附件头发送原图）。"""

    full_id = _full_task_id(task_id)
    return (
        f"原图下载（任务 {full_id[:8]}）\n"
        f"[点击下载原图]({_public_url(download_url)})"
    )


def build_download_text(
    task_id: str,
    download_url: str,
    *,
    ttl_seconds: int = 300,
) -> str:
    """纯文本 / 非 QQ 平台的下载回复：直接给可点击 URL 与有效期。"""

    full_id = _full_task_id(task_id)
    minutes = max(1, int(round(max(1, int(ttl_seconds)) / 60)))
    return (
        f"原图下载（任务 {full_id[:8]}，{minutes} 分钟内有效）：\n"
        f"{_public_url(download_url)}"
    )


async def _cleanup_uploaded_image(api: Any, image_id: str) -> None:
    """清理本次完成上传的素材；取消时让删除任务继续，不掩盖原异常。"""

    if not image_id:
        return
    task = asyncio.ensure_future(media.delete_markdown_image(api, image_id))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # 外层任务被取消时 shield 会立刻抛出，但内部删除任务继续执行。
        task.add_done_callback(_consume_cleanup_result)
        raise
    except Exception as exc:  # noqa: BLE001 - 清理失败不应阻断回退
        logger.warning(
            "[comfy_bridge] 清理本次 QQ 素材失败（%s）", type(exc).__name__
        )


def _consume_cleanup_result(task: asyncio.Future[Any]) -> None:
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


async def send_result_card(
    event: Any,
    *,
    task_id: str,
    preview_url: str = "",
    width: int,
    height: int,
    image_bytes: bytes | None = None,
    image_mime: str = "",
    download_url: str | None = None,
) -> bool:
    """用 QQ 官方被动回复发一条完成卡片（Markdown + 预览 + 双按钮）。

    优先把 ``image_bytes``（现有 512px、已重编码的缩略图）上传为 QQ 官方
    素材，正文使用 ``qqbot-media://image/v1/`` 引用；平台发送时带顶层
    ``force_verify_image_resource=true``，转存失败会直接报错，不再出现“返回
    成功但手机端破图”。素材上传不可用且提供了 HTTPS ``preview_url`` 时，才
    把它作为平台侧强制校验的外链回退；仍失败则返回 ``False``。

    ``image_bytes`` 上传成功后，无论卡片发送成功、失败还是被取消，都只通过
    平台 API 删除**本次** ``image_id``；已发送消息的转存副本不受影响。

    只尝试富消息，不做纯文本兜底：调用方在返回 ``False`` 时必须改发原有的
    “结果文字 + 原图”消息，避免只发一条没有图片的完成文案。
    """

    target = _resolve_target(event)
    if target is None:
        logger.info(
            "[comfy_bridge] 生图完成卡片：当前事件没有可用的 QQ 官方被动回复目标"
        )
        return False
    try:
        _full_task_id(task_id)
    except ValueError as exc:
        logger.warning(
            "[comfy_bridge] 生图完成卡片任务编号不合法（%s），改发原图消息",
            type(exc).__name__,
        )
        return False

    uploaded: media.MarkdownImage | None = None
    image_url = ""
    try:
        try:
            content_type = str(image_mime or "").strip().lower()
            if image_bytes:
                extension = ".png" if content_type == "image/png" else ".jpg"
                uploaded = await media.upload_markdown_image(
                    target.api,
                    image_bytes,
                    file_name=f"comfy_preview_{str(task_id)[:8]}{extension}",
                    content_type=content_type,
                )
                image_url = uploaded.url
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 素材不可用时才考虑外链回退
            logger.warning(
                "[comfy_bridge] QQ 素材上传不可用（%s），尝试受校验的外链回退",
                type(exc).__name__,
            )

        if not image_url:
            if not preview_url:
                logger.warning(
                    "[comfy_bridge] 素材上传不可用且没有可校验外链，改发原图消息"
                )
                return False
            image_url = _image_url(preview_url)

        try:
            content = build_result_markdown(
                task_id, image_url, width, height
            )
        except (TypeError, ValueError) as exc:
            logger.warning(
                "[comfy_bridge] 生图完成卡片内容不合法（%s），改发原图消息",
                type(exc).__name__,
            )
            return False

        try:
            keyboard = build_result_keyboard(task_id, download_url)
        except (TypeError, ValueError) as exc:
            logger.warning(
                "[comfy_bridge] 下载按钮不合法（%s），改用下载指令按钮",
                type(exc).__name__,
            )
            try:
                keyboard = build_result_keyboard(task_id)
            except (TypeError, ValueError) as fallback_exc:
                logger.warning(
                    "[comfy_bridge] 生图完成卡片按钮不合法（%s），改发原图消息",
                    type(fallback_exc).__name__,
                )
                return False

        payload: dict[str, Any] = {
            "msg_type": 2,
            "markdown": {"content": content},
            "keyboard": keyboard,
            "msg_id": target.message_id,
            # 平台侧强制校验图片转存；失败时发送报错，调用方回退原图。
            "force_verify_image_resource": True,
        }
        try:
            result = await _send_with_retry(
                event, target, payload, direct=True
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[comfy_bridge] 生图完成卡片发送失败（%s），改发原图消息",
                type(exc).__name__,
            )
            return False
        if result:
            logger.info(
                "[comfy_bridge] 生图完成卡片已发送（%s）",
                "QQ 素材" if uploaded is not None else "校验外链",
            )
            return True
        logger.warning("[comfy_bridge] 生图完成卡片未返回结果，改发原图消息")
        return False
    finally:
        if uploaded is not None:
            await _cleanup_uploaded_image(target.api, uploaded.image_id)


async def send_download_link(
    event: Any,
    *,
    task_id: str,
    download_url: str,
) -> bool:
    """QQ 官方原图下载富消息；失败返回 ``False``，由调用方发纯文本 URL。"""

    target = _resolve_target(event)
    if target is None:
        return False
    try:
        content = build_download_markdown(task_id, download_url)
        keyboard = build_download_keyboard(download_url)
    except (TypeError, ValueError) as exc:
        logger.warning(
            "[comfy_bridge] 原图下载富消息内容不合法（%s），改发纯文本",
            type(exc).__name__,
        )
        return False

    payload: dict[str, Any] = {
        "msg_type": 2,
        "markdown": {"content": content},
        "keyboard": keyboard,
        "msg_id": target.message_id,
    }
    try:
        result = await _send_with_retry(event, target, payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "[comfy_bridge] 原图下载富消息发送失败（%s），改发纯文本",
            type(exc).__name__,
        )
        return False
    if result:
        logger.info("[comfy_bridge] 原图下载富消息已发送")
        return True
    logger.warning("[comfy_bridge] 原图下载富消息未返回结果，改发纯文本")
    return False


def build_task_ack(
    task_id: str,
    model_label: str = "",
    profile_label: str = "",
    *,
    system_prompt: bool = True,
    has_negative: bool = False,
    markdown: bool = True,
    status: str = "queued",
) -> str:
    """生成统一的“已受理”正文。

    正文只保留 8 位短任务号与当前状态，不再展示模型/档位/系统词等信息；QQ
    Markdown 与纯文本使用同一句话。``model_label`` / ``profile_label`` /
    ``system_prompt`` / ``has_negative`` / ``markdown`` 只为兼容旧调用保留，
    不再影响输出。

    只有发送前快照为 ``running`` 时使用“正在生成”，其余状态（含查询失败）按
    “正在排队”输出。
    """

    verb = (
        "正在生成"
        if str(status or "").strip().lower() == RUNNING_STATUS
        else "正在排队"
    )
    return (
        f"已受理任务 {task_id[:8]}，图片{verb}，"
        "可点击「任务列表」或「状态」按钮查看生成情况。"
    )


def build_task_ack_keyboard(ack_links: Any = None) -> dict[str, Any]:
    """“已受理”同一条消息里的 2 个快捷按钮。

    有可用的网页授权链接时，两个按钮都是 ``action.type=0`` 的 URL 跳转，分别
    打开同一枚授权下的列表/状态视图；链接缺失、非法或旧调用方没有传入时，保持
    原有的「点击发送 /生图列表、/生图状态」指令按钮。绝不在这里生成新授权，
    两视图始终复用调用方给的同一枚 token。
    """

    list_url = str(getattr(ack_links, "list_url", "") or "").strip()
    status_url = str(getattr(ack_links, "status_url", "") or "").strip()
    if list_url and status_url:
        try:
            buttons = [
                _url_button(0, "任务列表", list_url),
                _url_button(1, "状态", status_url),
            ]
            return _keyboard([{"buttons": buttons}])
        except ValueError:
            # 配置/链接异常时安全退回旧指令按钮，不影响已受理回复。
            pass
    buttons = [
        _button(0, "任务列表", TASK_LIST_COMMAND, enter=True),
        _button(1, "状态", STATUS_COMMAND, enter=True),
    ]
    return _keyboard([{"buttons": buttons}])



REVIEW_DECIDE_COMMAND = "/生图审核"


def build_review_decision_keyboard(task_id: str) -> dict[str, Any]:
    """单张待审图的同一行「通过 / 驳回」按钮。

    两个按钮颜色明确区分：``通过`` 是蓝底白字（style 4），``驳回`` 是白底红字
    （style 3），避免误点危险操作；文字前缀只占 2 个半角单位，仍远低于 14 的上限。
    """

    full_id = _full_task_id(task_id)
    return _keyboard(
        [
            {
                "buttons": [
                    _button(
                        0,
                        "✅ 通过",
                        f"{REVIEW_DECIDE_COMMAND} {full_id} approve",
                        STYLE_PRIMARY,
                        enter=True,
                    ),
                    _button(
                        1,
                        "🚫 驳回",
                        f"{REVIEW_DECIDE_COMMAND} {full_id} reject",
                        STYLE_DANGER,
                        enter=True,
                    ),
                ]
            }
        ]
    )


def build_review_card_content(
    task_id: str, subject_lines: list[str] | None = None
) -> str:
    """待审卡正文：标题 + 生成人/会话两行（转义 Markdown）。

    图片素材由调用方拼在后面；这里只负责文字部分，便于单测直接断言内容。
    """

    short = str(task_id or "")[:8]
    lines = [f"🛡️ 待审图片（任务 {short}）"]
    for line in subject_lines or []:
        text = str(line or "").strip()
        if text:
            lines.append(escape_markdown(text))
    return "\n".join(lines)



async def _send_review_card(
    api: Any,
    *,
    kind: str,
    openid: str,
    msg_id: str,
    task_id: str,
    image_path: object,
    subject_lines: list[str] | None = None,
) -> bool:
    """上传本次缩略图为 QQ 素材并直发待审 Markdown + 双按钮。

    只使用调用方传入的账号 ``api``；主动路径传审核人所在平台实例的
    ``client.api``，被动路径传审核人真实事件的 ``bot.api``。``msg_id`` 为空时
    走合法主动私聊消息，不伪造、不借用其它会话的 msg_id。发送成功后按本次
    ``image_id`` 清理素材。``subject_lines`` 是“生成人 / 会话”两行，用于让审核人
    一眼看出是谁在哪个群生成的。
    """

    from pathlib import Path

    from .comfy_bridge_public import PreviewUnavailable, build_preview_thumbnail

    try:
        full_id = _full_task_id(task_id)
    except ValueError:
        return False
    path = Path(str(image_path or ""))
    if not path.is_file():
        return False
    try:
        thumbnail, width, height, mime = await build_preview_thumbnail(path)
    except PreviewUnavailable as exc:
        logger.warning(
            "[comfy_bridge] 审核卡缩略图不可用（%s），改走原生图片兜底",
            type(exc).__name__,
        )
        return False

    uploaded: media.MarkdownImage | None = None
    try:
        content_type = str(mime or "").strip().lower()
        extension = ".png" if content_type == "image/png" else ".jpg"
        uploaded = await media.upload_markdown_image(
            api,
            thumbnail,
            file_name=f"comfy_review_{full_id[:8]}{extension}",
            content_type=content_type,
        )
        image_markdown = media.build_markdown_image(
            uploaded.url,
            alt="待审",
            width=width,
            height=height,
        )
        content = (
            f"{build_review_card_content(full_id, subject_lines)}"
            f"\n{image_markdown}"
        )
        payload: dict[str, Any] = {
            "msg_type": 2,
            "markdown": {"content": content},
            "keyboard": build_review_decision_keyboard(full_id),
            "force_verify_image_resource": True,
            "msg_seq": _new_seq(),
        }
        if msg_id:
            payload["msg_id"] = str(msg_id)
        result = await media.send_markdown_message(
            api, kind=kind, openid=openid, payload=payload
        )
        return bool(result)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[comfy_bridge] 审核卡发送失败（%s），改走原生图片兜底",
            type(exc).__name__,
        )
        return False
    finally:
        if uploaded is not None:
            await _cleanup_uploaded_image(api, uploaded.image_id)


def _reviewer_qq_api(
    context: Any, reviewer_umo: str
) -> tuple[Any, str] | None:
    """按 UMO 精确匹配审核人所在 qq_official 平台实例，返回 (api, openid)。

    必须同时匹配适配器实例 ``meta().id``（UMO 首段）和 ``meta().name ==
    qq_official``；Drest QQ 适配器通过 ``client.api`` 访问 botpy 客户端。绝不
    使用原生成事件的 bot 代表另一个审核账号发送。
    """

    text = str(reviewer_umo or "").strip()
    parts = text.split(":", 2)
    if len(parts) != 3 or parts[1] != "FriendMessage":
        return None
    platform_id, _message_type, openid = parts
    if not openid:
        return None
    manager = getattr(context, "platform_manager", None)
    insts = getattr(manager, "platform_insts", None) or []
    for inst in insts:
        try:
            meta = inst.meta()
        except Exception:  # noqa: BLE001 - 单个坏实例不影响其它实例
            continue
        if str(getattr(meta, "id", "") or "") != platform_id:
            continue
        if str(getattr(meta, "name", "") or "") != "qq_official":
            continue
        try:
            api = getattr(getattr(inst, "client", None), "api", None)
        except Exception:  # noqa: BLE001 - 只看精确匹配实例的 client.api
            api = None
        if api is not None:
            return api, openid
    return None


async def send_review_card_proactive(
    context: Any,
    *,
    reviewer_umo: str,
    task_id: str,
    image_path: object,
    subject_lines: list[str] | None = None,
) -> bool:
    """主动给审核人私聊发原生素材 Markdown 卡（图片 + 通过/驳回按钮）。

    没有真实被动 ``msg_id`` 时，按审核人所在 qq_official 实例的
    ``client.api`` 合法尝试 C2C 主动消息；失败返回 ``False``，由调用方退回
    已有照片/命令通知。
    """

    resolved = _reviewer_qq_api(context, reviewer_umo)
    if resolved is None:
        return False
    api, openid = resolved
    return await _send_review_card(
        api,
        kind="c2c",
        openid=openid,
        msg_id="",
        task_id=task_id,
        image_path=image_path,
        subject_lines=subject_lines,
    )


async def send_review_item_card(
    event: Any,
    *,
    task_id: str,
    image_path: object,
    subject_lines: list[str] | None = None,
) -> bool:
    """用审核人**真实私聊事件**被动回复单张审核卡（素材图 + 双按钮）。"""

    target = _resolve_target(event)
    if target is None:
        return False
    return await _send_review_card(
        target.api,
        kind=target.kind,
        openid=target.openid,
        msg_id=target.message_id,
        task_id=task_id,
        image_path=image_path,
        subject_lines=subject_lines,
    )


@dataclass(slots=True, frozen=True)
class _ReplyTarget:
    kind: str  # "group" / "c2c"
    openid: str
    message_id: str
    api: Any
    event: Any


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _platform_name(event: Any) -> str:
    getter = getattr(event, "get_platform_name", None)
    if callable(getter):
        try:
            return str(getter() or "")
        except Exception:
            return ""
    return str(getattr(event, "platform", "") or "")


def _resolve_target(event: Any) -> _ReplyTarget | None:
    """从事件里取出被动回复所需的 botpy 客户端、会话 OpenID 和原消息 ID。

    群聊和 C2C 都要求有原消息 ID；频道私信/频道消息不在本模块的“私聊 + 群聊”
    范围内，返回 ``None``，由调用方改发普通文本。
    """

    if _platform_name(event).strip().lower() not in {"qq_official", "qqofficial"}:
        return None

    message_obj = getattr(event, "message_obj", None)
    raw = _get(message_obj, "raw_message")
    message_id = str(
        _get(message_obj, "message_id") or _get(raw, "id") or ""
    ).strip()
    if not message_id:
        return None

    bot = getattr(event, "bot", None)
    api = getattr(bot, "api", None)
    if api is None:
        return None

    group_openid = str(_get(raw, "group_openid") or "").strip()
    author = _get(raw, "author")
    user_openid = str(_get(author, "user_openid") or "").strip()

    if group_openid:
        if not callable(getattr(api, "post_group_message", None)):
            return None
        return _ReplyTarget(
            kind="group",
            openid=group_openid,
            message_id=message_id,
            api=api,
            event=event,
        )

    if user_openid:
        api_sender = getattr(api, "post_c2c_message", None)
        event_sender = getattr(event, "post_c2c_message", None)
        if not callable(api_sender) and not callable(event_sender):
            return None
        return _ReplyTarget(
            kind="c2c",
            openid=user_openid,
            message_id=message_id,
            api=api,
            event=event,
        )

    return None


def resolve_reply_target(event: Any) -> Any:
    """公开的 QQ 官方被动回复目标解析；无可用目标时返回 ``None``。"""

    return _resolve_target(event)


async def _send_payload(
    event: Any, target: _ReplyTarget, payload: dict[str, Any]
) -> Any:
    if target.kind == "group":
        return await target.api.post_group_message(
            group_openid=target.openid, **payload
        )

    # botpy 不同小版本的 C2C 发送入口不一样：优先用 BotAPI 上的方法；老版本
    # 没有时退回 AstrBot 事件自己的 post_c2c_message（它仍然用 event.bot.api）。
    api_sender = getattr(target.api, "post_c2c_message", None)
    if callable(api_sender):
        return await api_sender(openid=target.openid, **payload)
    return await event.post_c2c_message(openid=target.openid, **payload)


def _new_seq() -> int:
    return random.randint(_MIN_MSG_SEQ, _MAX_MSG_SEQ)


def _looks_like_sequence_error(exc: BaseException) -> bool:
    """只用于判断“换一个 msg_seq 重试”是否安全；不记录异常正文。"""

    name = type(exc).__name__.lower()
    if "sequencenumber" in name or "seq" in name:
        return True
    text = str(exc).lower()
    return "msg_seq" in text or "sequence" in text


async def _send_with_retry(
    event: Any,
    target: _ReplyTarget,
    payload: dict[str, Any],
    *,
    direct: bool = False,
) -> Any:
    """发一次；只有明确的 msg_seq 撞号才换号重试，避免重复消息。

    ``direct=True`` 只用于结果卡片：走 ``event.bot.api._http.request(Route,
    json=payload)``，从而支持顶层 ``force_verify_image_resource``。其它菜单/
    受理/下载仍使用现有 BotAPI 方法，保持旧平台兼容。
    """

    last_exc: BaseException | None = None
    for attempt in range(2):
        body = dict(payload)
        body["msg_seq"] = _new_seq()
        try:
            if direct:
                result = await media.send_markdown_message(
                    target.api,
                    kind=target.kind,
                    openid=target.openid,
                    payload=body,
                )
            else:
                result = await _send_payload(event, target, body)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt == 0 and _looks_like_sequence_error(exc):
                continue
            raise
        if result:
            return result
        return None
    if last_exc is not None:
        raise last_exc
    return None


async def _send_rich_or_plain(
    event: Any,
    target: _ReplyTarget,
    rich_payload: dict[str, Any],
    plain_payload: dict[str, Any],
    label: str,
    *,
    plain_builder: Callable[[], Awaitable[dict[str, Any]]] | None = None,
) -> bool:
    """先发 Markdown + 按钮；失败时用同一目标/客户端发纯文本。

    ``plain_builder`` 可选，用于在真正降级发送前重新取一次内容（例如刷新受理
    回复里的任务状态）。它抛错时保留调用方传入的 ``plain_payload`` 兜底，不会
    放弃本次发送或让受理重复。

    返回 ``True`` 表示已经发出（无论富消息还是纯文本），调用方不要再走
    AstrBot 的普通回复，避免同一条内容重复发送。
    """

    try:
        result = await _send_with_retry(event, target, rich_payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "[comfy_bridge] %s富消息发送失败（%s），改发纯文本",
            label,
            type(exc).__name__,
        )
    else:
        if result:
            logger.info("[comfy_bridge] %s已发送（Markdown + 按钮）", label)
            return True
        logger.warning(
            "[comfy_bridge] %s富消息未返回结果，改发纯文本", label
        )

    if plain_builder is not None:
        try:
            plain_payload = await plain_builder()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[comfy_bridge] %s纯文本内容刷新失败（%s），沿用已生成内容",
                label,
                type(exc).__name__,
            )

    try:
        result = await _send_with_retry(event, target, plain_payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "[comfy_bridge] %s纯文本发送失败（%s）",
            label,
            type(exc).__name__,
        )
        return False

    if result:
        logger.info("[comfy_bridge] %s已发送（纯文本兜底）", label)
        return True
    logger.warning("[comfy_bridge] %s纯文本未返回结果", label)
    return False


async def send_menu(event: Any) -> bool:
    """用 QQ 官方被动回复发一条文生图菜单。

    首选 ``msg_type=2`` + Markdown + keyboard；发送失败时自动改用同一客户端、
    同一原消息 ID 发 ``msg_type=0`` 的纯文本菜单。返回 ``True`` 表示菜单已经
    发出，调用方应 ``event.stop_event()``；``False`` 表示没有发出，调用方可以
    自己 ``yield event.plain_result(build_menu(False))`` 兜底。

    本函数不调用 ``stop_event``，不检查白名单，也不打印任何 OpenID、消息 ID
    或异常正文。
    """

    target = _resolve_target(event)
    if target is None:
        logger.info(
            "[comfy_bridge] 文生图菜单：当前事件没有可用的 QQ 官方被动回复目标"
        )
        return False

    rich_payload: dict[str, Any] = {
        "msg_type": 2,
        "markdown": {"content": build_menu(True)},
        "keyboard": build_keyboard(),
        "msg_id": target.message_id,
    }
    plain_payload: dict[str, Any] = {
        "msg_type": 0,
        "content": build_menu(False),
        "msg_id": target.message_id,
    }
    return await _send_rich_or_plain(
        event, target, rich_payload, plain_payload, "文生图菜单"
    )


async def _resolve_ack_status(
    status_getter: Callable[[], Any] | None,
    fallback: str,
) -> str:
    """在真正构造 payload 前取一次任务状态；任何失败都退回 ``fallback``。"""

    if not callable(status_getter):
        return fallback
    try:
        value = status_getter()
        if inspect.isawaitable(value):
            value = await value
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "[comfy_bridge] 已受理状态查询失败（%s），沿用兜底状态",
            type(exc).__name__,
        )
        return fallback
    if isinstance(value, str) and value.strip():
        return value
    return fallback


async def send_task_ack(
    event: Any,
    *,
    task_id: str,
    model_label: str = "",
    profile_label: str = "",
    system_prompt: bool = True,
    has_negative: bool = False,
    status: str = "queued",
    status_getter: Callable[[], Any] | None = None,
    ack_links: Any = None,
) -> bool:
    """用 QQ 官方被动回复发同一条“已受理” Markdown + 2 个快捷按钮。

    正文统一为「已受理任务 {短id}，图片正在排队/正在生成，可点击…」，不再展示
    模型、档位或系统词；快捷按钮只有任务列表和状态。``ack_links`` 是可选的
    单枚网页授权对应的两个 URL；提供时按钮跳转只读网页视图，未提供/旧适配器
    继续发送原 ``/生图列表``、``/生图状态`` 指令。``status_getter`` 在构造
    payload 前调用，尽量贴近真实发送时刻取一次任务状态；富消息失败降级为纯文本
    时会再取一次。查询失败按“正在排队”处理，不影响发送，也不影响后续图片投递。

    富消息失败时用同一客户端、同一原消息 ID 发同样的纯文本，返回 ``True``
    表示已受理已经发出，调用方不应再 ``yield`` 一条受理文案。
    """

    target = _resolve_target(event)
    if target is None:
        logger.info(
            "[comfy_bridge] 已受理回复：当前事件没有可用的 QQ 官方被动回复目标"
        )
        return False

    resolved_status = await _resolve_ack_status(status_getter, status)

    def _ack(markdown: bool, current_status: str) -> str:
        return build_task_ack(
            task_id,
            model_label,
            profile_label,
            system_prompt=system_prompt,
            has_negative=has_negative,
            markdown=markdown,
            status=current_status,
        )

    rich_payload: dict[str, Any] = {
        "msg_type": 2,
        "markdown": {"content": _ack(True, resolved_status)},
        "keyboard": build_task_ack_keyboard(ack_links),
        "msg_id": target.message_id,
    }
    plain_payload: dict[str, Any] = {
        "msg_type": 0,
        "content": _ack(False, resolved_status),
        "msg_id": target.message_id,
    }

    async def _plain_payload() -> dict[str, Any]:
        current_status = await _resolve_ack_status(status_getter, status)
        return {
            "msg_type": 0,
            "content": _ack(False, current_status),
            "msg_id": target.message_id,
        }

    return await _send_rich_or_plain(
        event,
        target,
        rich_payload,
        plain_payload,
        "已受理回复",
        plain_builder=_plain_payload,
    )


async def send_usage_reply(
    event: Any,
    *,
    detail: str,
    command: str,
) -> bool:
    """用 QQ 官方被动回复发一条「错误详情 + 双按钮」提示。

    ``detail`` 只含具体错处：Markdown 正文经 :func:`escape_markdown` 转义后
    只放错处，不包含“查看用法”行；纯文本兜底才在错处后追加一条可手动发送的
    ``/生图用法 ? 指令名``。同一行附「查看用法」「菜单」两个 ``enter=True``
    按钮，后者发送 ``/生图菜单``。

    返回 ``True`` 表示已经发出（富消息或纯文本兜底），调用方应
    ``event.stop_event()`` 且不要再 yield 普通回复；``False`` 表示发送失败或
    当前事件没有 QQ 官方被动回复目标，调用方自行用 ``detail`` + 用法命令兜底。
    """

    target = _resolve_target(event)
    if target is None:
        logger.info(
            "[comfy_bridge] 用法提示：当前事件没有可用的 QQ 官方被动回复目标"
        )
        return False

    error_detail = str(detail)
    plain_text = f"{error_detail}\n{build_usage_hint(command)}"
    rich_payload: dict[str, Any] = {
        "msg_type": 2,
        "markdown": {"content": escape_markdown(error_detail)},
        "keyboard": build_usage_keyboard(command),
        "msg_id": target.message_id,
    }
    plain_payload: dict[str, Any] = {
        "msg_type": 0,
        "content": plain_text,
        "msg_id": target.message_id,
    }
    return await _send_rich_or_plain(
        event,
        target,
        rich_payload,
        plain_payload,
        "用法提示",
    )


__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_OPTION",
    "DEFAULT_PROFILE",
    "DOWNLOAD_COMMAND",
    "GENERATE_COMMAND",
    "LONG_OPTIONS",
    "MAX_BUTTONS_PER_ROW",
    "MAX_LABEL_UNITS",
    "MAX_ROWS",
    "MENU_COMMAND",
    "MODELS",
    "MODEL_PROFILES",
    "MenuOption",
    "OPTIONS",
    "PARAMS_COMMAND",
    "PROFILES",
    "RESULT_PREVIEW_ALT",
    "RUNNING_STATUS",
    "SHORT_SWITCHES",
    "STATUS_COMMAND",
    "STYLE_NORMAL",
    "STYLE_PRIMARY",
    "TASK_LIST_COMMAND",
    "USAGE_COMMAND",
    "build_download_keyboard",
    "build_download_markdown",
    "build_download_text",
    "build_keyboard",
    "build_menu",
    "build_result_keyboard",
    "build_result_markdown",
    "build_review_decision_keyboard",
    "build_task_ack",
    "build_task_ack_keyboard",
    "build_usage_keyboard",
    "escape_markdown",
    "resolve_reply_target",
    "send_download_link",
    "send_menu",
    "send_result_card",
    "send_review_card_proactive",
    "send_review_item_card",
    "send_task_ack",
    "send_usage_reply",
]
