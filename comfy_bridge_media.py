"""QQ 官方 Markdown 图片素材（``qqbot-media://``）的安全上传、清理与直发。

背景：QQ 官方 Markdown 里的公网图片 URL 会由平台下载转存，反代/内网/自签证书
地址在真实手机上经常变成破图。官方素材接口允许机器人把图片直传到平台：

1. ``POST /v2/media-images/prepare``：提交文件名、大小、MIME、MD5、SHA1；
2. ``PUT <presigned_url>``：只向平台返回的腾讯 COS 预签名地址直传二进制；
3. ``POST /v2/media-images/complete``：用 PUT 返回的 ETag（去引号）确认；
4. 在 Markdown 中引用 ``![说明 #宽px #高px](qqbot-media://image/v1/...)``；
5. 发送完成后按 ``image_id`` 删除本次素材（已发送消息的转存副本不受影响）。

安全约束：

* 只使用发起事件的同一个 botpy 客户端（``event.bot.api._http``）调用素材接口，
  素材归属当前机器人账号，不跨账号复用；
* 预签名 PUT 只接受 HTTPS、443、腾讯 COS 的 ``*.cos.*.myqcloud.com`` 主机；
  拒绝账号密码、片段、显式非 443 端口、IP 字面量和重定向；不携带 QQ token、
  Cookie 或 Authorization，连接超时固定且较短；
* 不信任预签名 URL 之外的任何用户输入；图片字节只来自本插件重新编码的缩略图；
* Complete 返回的引用必须以 ``qqbot-media://image/v1/`` 开头，否则视为失败并
  清理本次已确认的素材；
* 清理只按本次 Complete 返回的 ``image_id`` 删除，绝不通配删除其它图片。

本模块不导入 botpy；``botpy.http.Route`` 在真正发送时才延迟导入，因此无
botpy 的单元测试环境也能导入。测试可注入 ``_route_factory`` 与
``_session_factory``。
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import yarl

try:  # 单元测试可以在没有 astrbot 的环境里直接导入本模块
    from astrbot.api import logger
except Exception:  # pragma: no cover - 只在脱离 AstrBot 的单测里走到
    import logging

    logger = logging.getLogger(__name__)

PREPARE_PATH = "/v2/media-images/prepare"
COMPLETE_PATH = "/v2/media-images/complete"
DELETE_PATH = "/v2/media-images/{image_id}/delete"
GROUP_MESSAGE_PATH = "/v2/groups/{group_openid}/messages"
C2C_MESSAGE_PATH = "/v2/users/{openid}/messages"

MEDIA_REFERENCE_PREFIX = "qqbot-media://image/v1/"
MAX_MEDIA_BYTES = 10 * 1024 * 1024
PUT_TIMEOUT_SECONDS = 20.0
MAX_ROUTE_TOKEN = 2048

_MD5_RE = re.compile(r"^[0-9a-f]{32}$")
_IMAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MEDIA_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]{1,2048}$")
_CONTENT_TYPE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

# 延迟导入/测试注入点：默认在首次使用时导入 botpy.http.Route。
_route_factory: Callable[..., Any] | None = None
_session_factory: Callable[[float], Any] | None = None


class MediaImageError(Exception):
    """素材接口不可用或返回不合法结果；调用方应回退原生图片消息。"""


class MediaImageUnavailable(MediaImageError):
    """当前平台/客户端没有可用的素材上传能力。"""


class MediaImageUploadError(MediaImageError):
    """上传或确认失败；只能记录异常类型，不记录 URL/token。"""


@dataclass(frozen=True, slots=True)
class MarkdownImage:
    """一次成功确认、可写入 Markdown 的 QQ 素材引用。"""

    image_id: str
    url: str
    ttl: int = 0


def is_markdown_media_reference(value: object) -> bool:
    """判断引用是否为合法的 ``qqbot-media://image/v1/`` 素材链接。"""

    if not isinstance(value, str):
        return False
    if not value.startswith(MEDIA_REFERENCE_PREFIX):
        return False
    token = value[len(MEDIA_REFERENCE_PREFIX) :]
    if not token or len(token) > MAX_ROUTE_TOKEN:
        return False
    return bool(_MEDIA_TOKEN_RE.fullmatch(token))


def build_markdown_image(
    url: str,
    *,
    alt: str,
    width: int,
    height: int,
) -> str:
    """生成带尺寸的 QQ Markdown 图片语法，只接受合法素材引用。"""

    if not is_markdown_media_reference(url):
        raise MediaImageError("不是合法的 qqbot-media 素材引用")
    if not isinstance(alt, str) or not alt.strip():
        raise MediaImageError("图片说明不能为空")
    if any(ch in alt for ch in "[]()<>\\\r\n"):
        raise MediaImageError("图片说明包含不安全的 Markdown 字符")
    try:
        preview_width = int(width)
        preview_height = int(height)
    except (TypeError, ValueError) as exc:
        raise MediaImageError("图片尺寸不合法") from exc
    if preview_width <= 0 or preview_height <= 0:
        raise MediaImageError("图片尺寸必须为正")
    return f"![{alt} #{preview_width}px #{preview_height}px]({url})"


def _content_type_extension(content_type: str) -> str:
    value = str(content_type or "").strip().lower()
    extension = _CONTENT_TYPE_EXT.get(value)
    if extension is None:
        raise MediaImageError("素材只支持 PNG/JPEG/GIF/WebP")
    return extension


def _validate_filename(file_name: str, content_type: str) -> str:
    name = str(file_name or "").strip()
    if not name or len(name) > 200:
        raise MediaImageError("素材文件名不合法")
    if any(ch in name for ch in "/\\\x00\r\n"):
        raise MediaImageError("素材文件名不合法")
    suffix = _content_type_extension(content_type)
    if not name.lower().endswith(suffix) and not (
        suffix == ".jpg" and name.lower().endswith(".jpeg")
    ):
        raise MediaImageError("素材扩展名与 Content-Type 不一致")
    return name


def validate_presigned_upload_url(url: object) -> str:
    """校验腾讯 COS 预签名 PUT 地址，返回原字符串。

    只允许 ``https``、默认/443 端口、``*.cos.*.myqcloud.com`` 主机；要求主机
    含独立的 ``cos`` 标签，拒绝 IP、账号密码、片段、控制字符和非 ASCII 主机。
    查询串保留（预签名签名本身就在查询串里），但不会把 URL 写入日志。
    """

    if not isinstance(url, str) or not url or len(url) > 4096:
        raise MediaImageUploadError("预签名地址不合法")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise MediaImageUploadError("预签名地址包含控制字符")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise MediaImageUploadError("预签名地址不合法") from exc

    if parsed.scheme.lower() != "https":
        raise MediaImageUploadError("预签名地址必须使用 https")
    if parsed.username is not None or parsed.password is not None:
        raise MediaImageUploadError("预签名地址不能携带账号或密码")
    if parsed.fragment:
        raise MediaImageUploadError("预签名地址不能携带片段")
    try:
        port = parsed.port
    except ValueError as exc:
        raise MediaImageUploadError("预签名地址端口不合法") from exc
    if port not in (None, 443):
        raise MediaImageUploadError("预签名地址只允许 443 端口")

    host = str(parsed.hostname or "").strip().lower()
    if not host or host.endswith(".") or not host.isascii():
        raise MediaImageUploadError("预签名地址主机不合法")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise MediaImageUploadError("预签名地址不能是 IP 字面量")

    labels = host.split(".")
    if "cos" not in labels or not host.endswith(".myqcloud.com"):
        raise MediaImageUploadError("预签名地址不是腾讯 COS 主机")
    if not parsed.path or not parsed.path.startswith("/"):
        raise MediaImageUploadError("预签名地址缺少对象路径")
    return url


def _get_route_factory() -> Callable[..., Any]:
    global _route_factory
    if _route_factory is None:
        try:
            from botpy.http import Route
        except Exception as exc:  # pragma: no cover - 真实 AstrBot 环境有 botpy
            raise MediaImageUnavailable("当前环境没有 botpy.http.Route") from exc
        _route_factory = Route
    return _route_factory


def _get_request_callable(api: Any) -> Callable[..., Any]:
    http = getattr(api, "_http", None)
    request = getattr(http, "request", None)
    if not callable(request):
        raise MediaImageUnavailable("QQ 官方客户端没有 botpy _http.request")
    return request


def _default_session_factory(timeout_seconds: float) -> Any:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=float(timeout_seconds)),
        # 不读取环境代理、不持久化 Cookie；同时显式关闭自动重定向。
        trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
    )


def _new_session(timeout_seconds: float) -> Any:
    factory = _session_factory or _default_session_factory
    return factory(float(timeout_seconds))


async def _mapping_result(value: Any) -> Mapping[str, Any]:
    """把 botpy 的返回值归一为 mapping；不把响应正文写日志。"""

    if isinstance(value, Mapping):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise MediaImageUploadError("素材接口响应不是 JSON 对象") from exc
        if isinstance(parsed, Mapping):
            return parsed
        raise MediaImageUploadError("素材接口响应不是 JSON 对象")
    data = getattr(value, "data", None)
    if isinstance(data, Mapping):
        return data
    json_method = getattr(value, "json", None)
    if callable(json_method):
        try:
            parsed = json_method()
            if asyncio.iscoroutine(parsed):
                parsed = await parsed
        except Exception as exc:
            raise MediaImageUploadError("素材接口响应无法解析") from exc
        if isinstance(parsed, Mapping):
            return parsed
    raise MediaImageUploadError("素材接口响应不是 JSON 对象")


def _required_str(payload: Mapping[str, Any], key: str, limit: int) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise MediaImageUploadError(f"素材接口缺少 {key}")
    text = value.strip()
    if not text or len(text) > limit:
        raise MediaImageUploadError(f"素材接口返回的 {key} 不合法")
    return text


def _strip_etag(value: object) -> str:
    text = str(value or "").strip()
    if text[:2].lower() == "w/":
        text = text[2:].strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1].strip()
    return text.lower()


async def _api_request(
    api: Any,
    method: str,
    path: str,
    *,
    route_params: Mapping[str, str] | None = None,
    payload: Mapping[str, Any] | None = None,
    allow_empty: bool = False,
) -> Mapping[str, Any]:
    request = _get_request_callable(api)
    route_factory = _get_route_factory()
    route = route_factory(method, path, **dict(route_params or {}))
    try:
        if payload is None:
            result = await request(route)
        else:
            result = await request(route, json=dict(payload))
    except asyncio.CancelledError:
        raise
    except MediaImageError:
        raise
    except Exception as exc:
        # 只暴露异常类型，避免把素材 URL/响应正文带入日志。
        raise MediaImageUploadError(
            f"素材接口调用失败（{type(exc).__name__}）"
        ) from exc
    if allow_empty and not result:
        return {}
    return await _mapping_result(result)


async def _put_bytes(
    presigned_url: str,
    data: bytes,
    content_type: str,
    *,
    timeout_seconds: float = PUT_TIMEOUT_SECONDS,
) -> str:
    """向预签名 COS 地址 PUT 图片，返回去引号后的 ETag（文件 MD5）。"""

    safe_url = validate_presigned_upload_url(presigned_url)
    if not data:
        raise MediaImageUploadError("缩略图为空")
    if len(data) > MAX_MEDIA_BYTES:
        raise MediaImageUploadError("缩略图超过素材大小上限")
    headers = {
        "Content-Type": content_type,
        # 明确不带 Cookie/Authorization；预签名地址自带短期签名。
        "Accept": "application/json",
    }
    # 预签名 URL 的签名覆盖原始编码；交给 aiohttp 前用 encoded=True 固定，
    # 避免默认 canonicalize 改写 %2F/%2B、重复参数或空值导致 COS 签名不匹配。
    request_url = yarl.URL(safe_url, encoded=True)
    session = _new_session(timeout_seconds)
    try:
        async with session:
            async with session.put(
                request_url,
                data=data,
                headers=headers,
                allow_redirects=False,
                skip_auto_headers=("Authorization", "Cookie"),
            ) as response:
                status = int(response.status)
                if 300 <= status < 400:
                    raise MediaImageUploadError("预签名上传返回重定向，已拒绝")
                if status not in (200, 201, 204):
                    raise MediaImageUploadError(
                        f"预签名上传失败（HTTP {status}）"
                    )
                etag = _strip_etag(response.headers.get("ETag"))
    except asyncio.CancelledError:
        raise
    except MediaImageError:
        raise
    except Exception as exc:
        raise MediaImageUploadError(
            f"预签名上传失败（{type(exc).__name__}）"
        ) from exc

    if not _MD5_RE.fullmatch(etag):
        raise MediaImageUploadError("预签名上传没有返回合法 ETag")
    return etag


async def delete_markdown_image(api: Any, image_id: str) -> None:
    """按本次确认得到的 ``image_id`` 删除素材，不触碰其它图片。"""

    text = str(image_id or "").strip()
    if not _IMAGE_ID_RE.fullmatch(text):
        raise MediaImageUploadError("素材 image_id 不合法")
    await _api_request(
        api,
        "DELETE",
        DELETE_PATH,
        route_params={"image_id": text},
        allow_empty=True,
    )


async def upload_markdown_image(
    api: Any,
    data: bytes,
    *,
    file_name: str,
    content_type: str,
    timeout_seconds: float = PUT_TIMEOUT_SECONDS,
) -> MarkdownImage:
    """完整执行 prepare → COS PUT → complete，返回素材引用。

    任何失败都只清理**本次**已经拿到 ``image_id`` 的素材；Prepare 之前或
    Complete 之前失败时没有可删除的图片，不会误删其它素材。
    """

    payload_bytes = bytes(data)
    if not payload_bytes:
        raise MediaImageUploadError("缩略图为空")
    if len(payload_bytes) > MAX_MEDIA_BYTES:
        raise MediaImageUploadError("缩略图超过素材大小上限")
    type_value = str(content_type or "").strip().lower()
    _content_type_extension(type_value)
    name = _validate_filename(file_name, type_value)
    md5 = hashlib.md5(payload_bytes).hexdigest()
    sha1 = hashlib.sha1(payload_bytes).hexdigest()

    prepare = await _api_request(
        api,
        "POST",
        PREPARE_PATH,
        payload={
            "file_name": name,
            "file_size": len(payload_bytes),
            "content_type": type_value,
            "md5": md5,
            "sha1": sha1,
        },
    )
    upload_id = _required_str(prepare, "upload_id", 512)
    presigned_url = _required_str(prepare, "presigned_url", 4096)
    validate_presigned_upload_url(presigned_url)

    etag = await _put_bytes(
        presigned_url,
        payload_bytes,
        type_value,
        timeout_seconds=timeout_seconds,
    )
    if etag != md5:
        raise MediaImageUploadError("COS ETag 与文件 MD5 不一致")

    image_id = ""
    try:
        complete = await _api_request(
            api,
            "POST",
            COMPLETE_PATH,
            payload={"upload_id": upload_id, "md5": etag},
        )
        image_id = _required_str(complete, "image_id", 128)
        if not _IMAGE_ID_RE.fullmatch(image_id):
            raise MediaImageUploadError("素材接口返回的 image_id 不合法")
        reference = _required_str(complete, "url", 4096)
        if not is_markdown_media_reference(reference):
            raise MediaImageUploadError("素材接口没有返回 qqbot-media 引用")
        try:
            ttl = int(complete.get("ttl") or 0)
        except (TypeError, ValueError):
            ttl = 0
        return MarkdownImage(
            image_id=image_id,
            url=reference,
            ttl=max(0, ttl),
        )
    except BaseException:
        # Complete 已经创建了素材但引用不可用时也要清理；只删本次 image_id。
        if image_id:
            await _best_effort_delete(api, image_id)
        raise


def _consume_task_result(task: asyncio.Future[Any]) -> None:
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


async def _best_effort_delete(api: Any, image_id: str) -> None:
    """删除本次素材；外层取消时让删除任务继续跑完再抛出取消。"""

    task = asyncio.ensure_future(delete_markdown_image(api, image_id))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_consume_task_result)
        raise
    except Exception as exc:
        logger.warning(
            "[comfy_bridge] 清理本次 QQ 素材失败（%s）", type(exc).__name__
        )


async def send_markdown_message(
    api: Any,
    *,
    kind: str,
    openid: str,
    payload: Mapping[str, Any],
) -> Any:
    """用 botpy ``_http.request(Route(...), json=payload)`` 直发 Markdown。

    结果卡片需要顶层 ``force_verify_image_resource``，而部分 BotAPI 包装不接受
    未知 kwargs，因此结果卡片单独走这条底层路径。群聊/C2C 的 ``Route`` 路径与
    AstrBot 现有发送入口一致；不替换或包装 botpy 的任何方法。
    """

    request = _get_request_callable(api)
    route_factory = _get_route_factory()
    target = str(openid or "").strip()
    if not target or len(target) > 512:
        raise MediaImageUploadError("被动回复目标不合法")
    if kind == "group":
        route = route_factory(
            "POST", GROUP_MESSAGE_PATH, group_openid=target
        )
    elif kind == "c2c":
        route = route_factory("POST", C2C_MESSAGE_PATH, openid=target)
    else:
        raise MediaImageUploadError("不支持的被动回复会话类型")
    # 保留原异常类型供调用方日志使用；调用方只记录类型，不记录正文。
    return await request(route, json=dict(payload))


__all__ = [
    "C2C_MESSAGE_PATH",
    "COMPLETE_PATH",
    "DELETE_PATH",
    "GROUP_MESSAGE_PATH",
    "MAX_MEDIA_BYTES",
    "MEDIA_REFERENCE_PREFIX",
    "MarkdownImage",
    "MediaImageError",
    "MediaImageUnavailable",
    "MediaImageUploadError",
    "PREPARE_PATH",
    "PUT_TIMEOUT_SECONDS",
    "build_markdown_image",
    "delete_markdown_image",
    "is_markdown_media_reference",
    "send_markdown_message",
    "upload_markdown_image",
    "validate_presigned_upload_url",
]
