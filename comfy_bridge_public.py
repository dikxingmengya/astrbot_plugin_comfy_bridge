"""公开结果链接的短时签名与安全缩略图。

设计约束：

* 公开文件路由只接受 ``GET`` / ``HEAD``，且只暴露 ``preview`` / ``download``
  两种用途；链接由进程内随机密钥做 HMAC-SHA256 签名，签名覆盖用途、完整任务
  编号与过期时间，预览链接不能当下载链接用。签名/exp 在比较前严格限制为 ASCII
  固定格式，避免未认证输入触发 ``hmac.compare_digest`` 的 TypeError/500。
* 链接前缀只来自 ``public_result_base_url`` 配置，不从 HTTP ``Host`` 拼；必须是
  无账号密码、无查询/片段的 HTTPS 地址，方便直接复用现有 Caddy 反代路径。
* URL 只包含任务编号、``exp`` 和 ``sig``，不包含用户输入、提示词、bearer token
  或密码；本模块不记录链接和签名。
* 预览按原图宽高比生成有界缩略图，并在新图上重新编码，避免把原图 EXIF/文本等
  元数据带给 QQ；原图下载仍由服务端直接发送原始 PNG/JPEG 字节，不缩放、不重编码。
* Pillow 解码失败、缺包或图片过大时抛 :class:`PreviewUnavailable`，调用方应回退
  到原有的“结果文字 + 原图”投递，不能只发完成文案而丢图。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlsplit

PREVIEW_PURPOSE = "preview"
DOWNLOAD_PURPOSE = "download"
PUBLIC_PURPOSES = frozenset({PREVIEW_PURPOSE, DOWNLOAD_PURPOSE})

# 预览 10 分钟、下载 5 分钟；两者独立签发，不能互相替代。
PREVIEW_TTL_SECONDS = 600.0
DOWNLOAD_TTL_SECONDS = 300.0

# 缩略图最长边与源图像素上限。输出仍限制在 MAX_PREVIEW_BYTES 内。
PREVIEW_MAX_EDGE = 512
MAX_PREVIEW_SOURCE_PIXELS = 25_000_000
MAX_PREVIEW_BYTES = 8 * 1024 * 1024

_TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_PUBLIC_PATH_RE = re.compile(
    r"^/v1/public/(?P<purpose>preview|download)/(?P<task_id>[0-9a-f]{32})$"
)
# HMAC-SHA256 的 urlsafe base64（无 padding）固定 43 个 ASCII 字符；到期值
# 只接受最多 12 位 ASCII 十进制数字。两者都必须先严格校验再比较，避免
# hmac.compare_digest(str, str) 遇到非 ASCII 抛 TypeError 变成 500。
_SIGNATURE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_EXP_RE = re.compile(r"^[0-9]{1,12}$")


class PublicLinkConfigError(ValueError):
    """``public_result_base_url`` 配置不合法；调用方应禁用公开链接。"""


class PreviewUnavailable(Exception):
    """预览缩略图无法安全生成；调用方应回退到原图投递。"""


def normalize_public_result_base_url(value: object) -> str:
    """校验并规范化公开结果链接前缀；空值表示禁用。

    只接受 ``https://``，拒绝账号密码、查询串、片段、空白、Markdown 会破坏的
    括号/引号以及 ``..`` 路径段。返回值去掉末尾 ``/``，供直接拼接
    ``/v1/public/...``。
    """

    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise PublicLinkConfigError("public_result_base_url 不能包含空白或控制字符")
    if any(ch in text for ch in '()[]<>"\'\\`'):
        raise PublicLinkConfigError(
            "public_result_base_url 不能包含括号、引号、反斜杠或反引号"
        )

    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise PublicLinkConfigError("public_result_base_url 不是合法 URL") from exc
    if parsed.scheme.lower() != "https":
        raise PublicLinkConfigError("public_result_base_url 必须使用 https://")
    if not parsed.hostname:
        raise PublicLinkConfigError("public_result_base_url 缺少主机名")
    if parsed.username is not None or parsed.password is not None:
        raise PublicLinkConfigError("public_result_base_url 不能携带账号或密码")
    if parsed.query or parsed.fragment:
        raise PublicLinkConfigError(
            "public_result_base_url 不能携带查询串或片段"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise PublicLinkConfigError("public_result_base_url 端口不合法") from exc
    if port is not None and not (1 <= port <= 65535):
        raise PublicLinkConfigError("public_result_base_url 端口不合法")

    path = parsed.path.rstrip("/")
    for segment in unquote(path).split("/"):
        if segment in {".", ".."}:
            raise PublicLinkConfigError(
                "public_result_base_url 路径不能包含 . 或 .."
            )
    return f"{parsed.scheme.lower()}://{parsed.netloc}{path}"


@dataclass(frozen=True, slots=True)
class PublicLink:
    """一条已签发的公开链接。"""

    purpose: str
    task_id: str
    url: str
    expires_at: float


class PublicLinkSigner:
    """进程内高熵密钥的短时签名器。

    密钥默认 32 字节随机值；没有 ``base_url`` 时视为禁用，``build_link`` 返回
    ``None``，``verify`` 返回 ``False``。签名不持久化，插件重启后旧链接自然失效。
    """

    def __init__(
        self,
        base_url: str = "",
        *,
        secret: bytes | None = None,
        clock: Callable[[], float] = time.time,
        preview_ttl_seconds: float = PREVIEW_TTL_SECONDS,
        download_ttl_seconds: float = DOWNLOAD_TTL_SECONDS,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self._secret = bytes(secret) if secret is not None else secrets.token_bytes(32)
        if len(self._secret) < 32:
            raise ValueError("public link secret must be at least 32 bytes")
        self._clock = clock
        self.preview_ttl_seconds = max(1.0, float(preview_ttl_seconds))
        self.download_ttl_seconds = max(1.0, float(download_ttl_seconds))

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def set_base_url(self, base_url: str) -> None:
        """热更新配置前缀；密钥保持不变，已签发链接仍按原过期时间校验。"""

        self.base_url = str(base_url or "").strip().rstrip("/")

    def ttl_for(self, purpose: str) -> float:
        if purpose == PREVIEW_PURPOSE:
            return self.preview_ttl_seconds
        if purpose == DOWNLOAD_PURPOSE:
            return self.download_ttl_seconds
        raise ValueError("unsupported public link purpose")

    @staticmethod
    def is_public_request_path(path: object) -> bool:
        """只匹配两条公开文件路由，避免其它 /v1 API 被无鉴权放行。"""

        return isinstance(path, str) and bool(_PUBLIC_PATH_RE.fullmatch(path))

    @staticmethod
    def parse_public_request_path(
        path: object,
    ) -> tuple[str, str] | None:
        """返回 ``(purpose, task_id)``；路径不是公开路由时返回 ``None``。"""

        if not isinstance(path, str):
            return None
        match = _PUBLIC_PATH_RE.fullmatch(path)
        if not match:
            return None
        return match.group("purpose"), match.group("task_id")

    def build_link(
        self,
        purpose: str,
        task_id: str,
        *,
        now: float | None = None,
    ) -> PublicLink | None:
        """签发一条公开链接；禁用、用途或任务编号非法时返回 ``None``。"""

        if not self.enabled:
            return None
        if not isinstance(purpose, str) or purpose not in PUBLIC_PURPOSES:
            return None
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            return None

        created = float(self._clock() if now is None else now)
        expires_at = int(created) + int(self.ttl_for(purpose))
        signature = self._signature(purpose, task_id, expires_at)
        url = (
            f"{self.base_url}/v1/public/{purpose}/{task_id}"
            f"?exp={expires_at}&sig={signature}"
        )
        return PublicLink(
            purpose=purpose,
            task_id=task_id,
            url=url,
            expires_at=float(expires_at),
        )

    def verify(
        self,
        purpose: str,
        task_id: str,
        expires_at: object,
        signature: object,
        *,
        now: float | None = None,
    ) -> bool:
        """校验用途、任务编号、有效期与 HMAC。

        只在有效期内且签名完全匹配时返回 ``True``；任何解析失败都返回
        ``False``，不向调用方区分具体原因，避免给公开路由额外的探测信息。
        """

        if (
            not self.enabled
            or not isinstance(purpose, str)
            or purpose not in PUBLIC_PURPOSES
        ):
            return False
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            return False
        if not isinstance(signature, str) or not _SIGNATURE_RE.fullmatch(signature):
            return False
        raw_exp = str(expires_at or "")
        if not _EXP_RE.fullmatch(raw_exp):
            return False

        try:
            expiry = int(raw_exp)
        except (TypeError, ValueError, OverflowError):
            return False
        current = int(self._clock() if now is None else now)
        if expiry <= current:
            return False
        # 防御性上限：正常情况下链接只会按配置的短 TTL 签发。
        max_ttl = int(max(self.preview_ttl_seconds, self.download_ttl_seconds))
        if expiry > current + max_ttl + 5:
            return False

        expected = self._signature(purpose, task_id, expiry)
        try:
            return hmac.compare_digest(signature, expected)
        except TypeError:
            # 双保险：理论上上面的 ASCII 正则已经排除非 ASCII；这里仍然
            # 不让未认证输入把异常冒到 500。
            return False

    def _signature(self, purpose: str, task_id: str, expires_at: int) -> str:
        message = f"comfy-bridge-public-v1\n{purpose}\n{task_id}\n{expires_at}"
        digest = hmac.new(
            self._secret, message.encode("ascii"), hashlib.sha256
        ).digest()
        return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _load_pillow():
    """延迟导入 Pillow；缺包时由调用方降级到原图投递。"""

    from PIL import Image, ImageOps

    return Image, ImageOps


def _make_thumbnail_sync(data: bytes) -> tuple[bytes, int, int, str]:
    """同步生成无原图元数据的缩略图，返回 ``(payload, width, height, mime)``。"""

    if not data:
        raise PreviewUnavailable("empty image")
    try:
        Image, ImageOps = _load_pillow()
    except Exception as exc:
        raise PreviewUnavailable("pillow unavailable") from exc

    try:
        with Image.open(io.BytesIO(data)) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0:
                raise PreviewUnavailable("invalid image size")
            if width * height > MAX_PREVIEW_SOURCE_PIXELS:
                raise PreviewUnavailable("source image too large")
            opened.load()
            image = ImageOps.exif_transpose(opened)
            if image is None:
                raise PreviewUnavailable("image decode failed")

            # 始终转成全新像素图再保存：convert() 只是换模式，仍可能带着
            # info（EXIF/ICC/PNG 文本），某些 encoder 会自行继承这些字段。
            image_info = getattr(image, "info", None) or {}
            has_alpha = (
                "A" in image.getbands() or "transparency" in image_info
            )
            converted = image.convert("RGBA" if has_alpha else "RGB")
            clean = Image.new(converted.mode, converted.size)
            clean.paste(converted)
            clean.info.clear()
            clean.thumbnail(
                (PREVIEW_MAX_EDGE, PREVIEW_MAX_EDGE), Image.Resampling.LANCZOS
            )
            clean.info.clear()
            image = clean
            out_width, out_height = image.size
            if out_width <= 0 or out_height <= 0:
                raise PreviewUnavailable("invalid thumbnail size")

            payload, mime = _encode_thumbnail(image, "PNG")
            if len(payload) > MAX_PREVIEW_BYTES:
                payload, mime = _encode_thumbnail(image.convert("RGB"), "JPEG")
            if len(payload) > MAX_PREVIEW_BYTES:
                raise PreviewUnavailable("thumbnail output too large")
            return payload, out_width, out_height, mime
    except PreviewUnavailable:
        raise
    except Exception as exc:  # Pillow 的解码错误类型很多，统一降级
        raise PreviewUnavailable("image decode failed") from exc


def _encode_thumbnail(image, fmt: str) -> tuple[bytes, str]:
    buffer = io.BytesIO()
    # 显式不传 icc/exif/pnginfo；info 已在调用方清空，这里再确保 encoder
    # 不会从对象状态里继承原图元数据。
    if fmt == "JPEG":
        image.save(
            buffer,
            format="JPEG",
            quality=85,
            optimize=True,
            exif=b"",
            icc_profile=None,
        )
        return buffer.getvalue(), "image/jpeg"
    image.save(
        buffer,
        format="PNG",
        optimize=True,
        icc_profile=None,
    )
    return buffer.getvalue(), "image/png"


async def build_preview_thumbnail(
    source: bytes | str | Path,
) -> tuple[bytes, int, int, str]:
    """异步 offload 生成缩略图，返回 ``(bytes, width, height, mime)``。

    ``source`` 可以是文件路径或已读取的字节；读文件、解码和重编码都在线程池里，
    不阻塞 AstrBot 事件循环。任何失败都抛 :class:`PreviewUnavailable`。
    """

    if isinstance(source, (str, Path)):
        try:
            data = await asyncio.to_thread(Path(source).read_bytes)
        except OSError as exc:
            raise PreviewUnavailable("result file unavailable") from exc
    else:
        data = bytes(source)
    return await asyncio.to_thread(_make_thumbnail_sync, data)


__all__ = [
    "DOWNLOAD_PURPOSE",
    "DOWNLOAD_TTL_SECONDS",
    "MAX_PREVIEW_BYTES",
    "MAX_PREVIEW_SOURCE_PIXELS",
    "PREVIEW_MAX_EDGE",
    "PREVIEW_PURPOSE",
    "PREVIEW_TTL_SECONDS",
    "PUBLIC_PURPOSES",
    "PreviewUnavailable",
    "PublicLink",
    "PublicLinkConfigError",
    "PublicLinkSigner",
    "build_preview_thumbnail",
    "normalize_public_result_base_url",
]
