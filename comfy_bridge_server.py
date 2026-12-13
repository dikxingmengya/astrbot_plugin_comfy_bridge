"""独立的 aiohttp TLS 服务，面向持有共享 token 的本机工作器与桌面审核端。

安全边界：
- 除 ``/v1/health``、两条带短时签名的 ``/v1/public/preview|download``
  GET/HEAD 路由和三条在 handler 内单独校验独立审核 bearer 的
  ``/v1/review/`` 路由外，所有接口都要求工作器
  ``Authorization: Bearer <token>``；
- 公开路由只返回已保留的结果：预览生成无元数据有界缩略图，下载以附件返回
  原始 PNG/JPEG 字节；读取与解码共用小并发闸门并以 ``max_upload_bytes`` 限制
  单次读取；无效/过期签名不返回路径或任务信息；
- 默认必须提供证书链与私钥；只有显式允许且绑定回环时才接受明文 HTTP；
- 服务不打印 token、请求头或提示词，日志只出现方法、路径和状态码；
- 结果上传大小有硬上限，且只接受 PNG/JPEG 魔数；
- claim 通过可选 ``capabilities`` 做结构化任务协商，传统客户端响应保持旧字段；
- 只有同时声明 ``asset_history_v1`` 的已认证 claim 才附带可选的 ``requester``。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import os
import re
import ssl
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web

from .comfy_bridge_queue import (
    CAPABILITY_ASSET_HISTORY_V1,
    BridgeTaskQueue,
    InvalidTask,
    QueueError,
    ResultUnavailable,
    ReviewNoticePending,
    ReviewNotPending,
    TaskExpired,
    TaskNotFound,
    parse_sampling_progress,
)
from .comfy_bridge_review import (
    DesktopReviewService,
    ReviewDecisionOutcome,
    ReviewImage,
)
from .comfy_bridge_public import (
    DOWNLOAD_PURPOSE,
    PREVIEW_PURPOSE,
    PreviewUnavailable,
    PublicLinkSigner,
    build_preview_thumbnail,
)
from .comfy_bridge_ui import (
    UI_APP_CSS,
    UI_APP_JS,
    UI_CSS_PATH,
    UI_INDEX_HTML,
    UI_INDEX_PATH,
    UI_JS_PATH,
    UI_RESULT_PREFIX,
    UI_VIEW_PATH,
    UiLinkStore,
    build_ui_view,
)
from .comfy_bridge_security import (
    bearer_token_matches,
    clean_error_text,
    detect_image_mime,
    is_loopback_host,
    is_task_id,
    is_worker_id,
    parse_capabilities,
    validate_token,
)

LOGGER = logging.getLogger("astrbot_plugin_comfy_bridge")
MAX_JSON_BYTES = 64 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024
RESULT_REAP_INTERVAL_SECONDS = 30.0
# 桌面审核 API 的精确路径/方法契约。只读列表与图片是 GET；决定是 POST。
REVIEW_PENDING_PATH = "/v1/review/pending"
REVIEW_IMAGE_PATH = "/v1/review/pending/{task_id}/image"
REVIEW_DECISION_PATH = "/v1/review/pending/{task_id}/decision"
_REVIEW_PATH_RE = re.compile(
    r"^/v1/review/pending(?:/[^/]+/(?:image|decision))?$"
)
UI_CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' blob:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)
UI_JSON_CSP = "default-src 'none'; frame-ancestors 'none'"


class _UploadTooLarge(Exception):
    pass


class _UnsupportedMedia(Exception):
    pass


def _json_error(
    message: str,
    status: int,
    *,
    headers: dict[str, str] | None = None,
    **extra: object,
) -> web.Response:
    payload: dict[str, object] = {"error": message}
    payload.update(extra)
    return web.json_response(payload, status=status, headers=headers)


class BridgeServer:
    def __init__(
        self,
        *,
        queue: BridgeTaskQueue,
        result_dir: Path,
        token: str,
        bind_host: str = "127.0.0.1",
        port: int = 8765,
        tls_cert_path: str = "",
        tls_key_path: str = "",
        allow_http_localhost: bool = False,
        max_upload_bytes: int = 15 * 1024 * 1024,
        max_concurrent_uploads: int = 2,
        max_concurrent_public_reads: int = 2,
        public_links: PublicLinkSigner | None = None,
        ui_links: UiLinkStore | None = None,
        review_enabled: bool = False,
        review_key: str = "",
        review_service: DesktopReviewService | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.queue = queue
        self.result_dir = Path(result_dir)
        self.token = validate_token(token)
        # 未注入时保持禁用：不生成任何公开链接，旧投递/旧 bear 鉴权完全不变。
        self.public_links = public_links or PublicLinkSigner()
        # 状态网页使用独立授权；默认禁用，不改变工作器 bearer 边界。
        self.ui_links = ui_links or UiLinkStore()
        # 桌面审核是独立的授权面：只有总开关开启、独立密钥有效且注入了
        # 异步决定回调时才可用。绝不复用工作器 bearer 或网页 token。
        self.review_enabled = bool(review_enabled)
        self.review_key = str(review_key or "")
        self.review_key_error = ""
        self.review_service = review_service
        if self.review_key:
            try:
                validate_token(self.review_key)
            except ValueError:
                self.review_key = ""
                self.review_key_error = "review key has an invalid format"
            if self.review_key and hmac.compare_digest(
                self.review_key.encode("utf-8"), self.token.encode("utf-8")
            ):
                self.review_key = ""
                self.review_key_error = (
                    "review key must differ from the worker bearer token"
                )
        self.bind_host = str(bind_host or "127.0.0.1").strip()
        self.port = int(port)
        self.tls_cert_path = str(tls_cert_path or "").strip()
        self.tls_key_path = str(tls_key_path or "").strip()
        self.allow_http_localhost = bool(allow_http_localhost)
        self.max_upload_bytes = max(64 * 1024, int(max_upload_bytes))
        self.max_concurrent_uploads = max(1, int(max_concurrent_uploads))
        # 公开链接可重放：读取/缩略图解码单独限流，避免同一签名被并发放大；
        # 单次读取仍以 max_upload_bytes 为硬上限。
        self.max_concurrent_public_reads = max(
            1, min(16, int(max_concurrent_public_reads))
        )
        self._public_read_semaphore = asyncio.Semaphore(
            self.max_concurrent_public_reads
        )
        self.log = logger or LOGGER

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._ssl: ssl.SSLContext | None = None
        self._bound_port: int | None = None
        self._started_wall = time.time()
        self._upload_semaphore = asyncio.Semaphore(self.max_concurrent_uploads)
        self._temp_paths: set[Path] = set()
        self._reaper_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ SSL

    def _build_ssl(self) -> ssl.SSLContext | None:
        cert = self.tls_cert_path
        key = self.tls_key_path
        if cert or key:
            if not cert or not key:
                raise ValueError("TLS 证书链和私钥必须同时配置")
            if not os.path.isfile(cert):
                raise ValueError(f"TLS 证书链不存在: {cert}")
            if not os.path.isfile(key):
                raise ValueError(f"TLS 私钥不存在: {key}")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(cert, key)
            return context

        if not self.allow_http_localhost:
            raise ValueError(
                "未配置 TLS 证书/私钥，且 allow_http_localhost=false；"
                "拒绝启动明文服务"
            )
        if not is_loopback_host(self.bind_host):
            raise ValueError(
                "明文 HTTP 只允许绑定回环地址；请配置 TLS 证书/私钥"
            )
        self.log.warning(
            "[comfy_bridge] 使用明文 HTTP 仅限本机测试（%s），生产环境必须配置 TLS",
            self.bind_host,
        )
        return None

    # ------------------------------------------------------------------ start/stop

    async def start(self) -> int:
        if self._runner is not None:
            raise RuntimeError("server already started")
        self.result_dir.mkdir(parents=True, exist_ok=True)
        self._ssl = self._build_ssl()

        app = web.Application(
            client_max_size=self.max_upload_bytes + MAX_JSON_BYTES,
            middlewares=[self._error_middleware, self._auth_middleware],
        )
        app.router.add_get("/v1/health", self._health)
        app.router.add_get("/v1/status", self._status)
        # 状态网页只注册这 5 条有限路由；页面/静态资源无数据，API 和结果二进制
        # 各自校验独立网页 bearer，不能借网页授权访问工作器 API。
        app.router.add_get(UI_INDEX_PATH, self._ui_shell)
        app.router.add_get(UI_CSS_PATH, self._ui_css)
        app.router.add_get(UI_JS_PATH, self._ui_js)
        app.router.add_get(UI_VIEW_PATH, self._ui_view)
        app.router.add_get(
            UI_RESULT_PREFIX + "{task_id}", self._ui_result
        )
        # 只注册 GET；aiohttp 会同时接受 HEAD。签名与用途在 handler 内校验，
        # 未签名/过期的公开请求不会触达队列或磁盘。
        app.router.add_get(
            "/v1/public/preview/{task_id}", self._public_preview
        )
        app.router.add_get(
            "/v1/public/download/{task_id}", self._public_download
        )
        app.router.add_post("/v1/worker/heartbeat", self._heartbeat)
        app.router.add_post("/v1/worker/claim", self._claim)
        app.router.add_post("/v1/tasks/{task_id}/result", self._result)
        app.router.add_post("/v1/tasks/{task_id}/fail", self._fail)
        # 桌面审核固定 3 条路由；handler 内部再校验独立审核 bearer，不能
        # 借工作器 bearer 或网页 token 进入。总开关关闭时 handler 返回 404。
        app.router.add_get(REVIEW_PENDING_PATH, self._review_pending)
        app.router.add_get(REVIEW_IMAGE_PATH, self._review_image)
        app.router.add_post(REVIEW_DECISION_PATH, self._review_decision)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(
            runner,
            host=self.bind_host,
            port=self.port,
            ssl_context=self._ssl,
            shutdown_timeout=5.0,
        )
        try:
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise

        self._runner = runner
        self._site = site
        servers = getattr(site, "_server", None)
        sockets = getattr(servers, "sockets", None) if servers else None
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        else:
            self._bound_port = self.port
        self._started_wall = time.time()
        self._reaper_task = asyncio.create_task(
            self._reap_loop(), name="comfy-bridge-result-reaper"
        )
        self.log.info(
            "[comfy_bridge] %s 服务已启动：%s://%s:%s",
            "HTTPS" if self._ssl else "HTTP",
            "https" if self._ssl else "http",
            self.bind_host,
            self._bound_port,
        )
        return self._bound_port

    async def stop(self) -> None:
        reaper, self._reaper_task = self._reaper_task, None
        if reaper is not None:
            reaper.cancel()
            await asyncio.gather(reaper, return_exceptions=True)

        runner, self._runner = self._runner, None
        self._site = None
        try:
            if runner is not None:
                await runner.cleanup()
        finally:
            self._cleanup_temp_files()
        self.ui_links.close()
        if runner is not None:
            self.log.info("[comfy_bridge] 服务已停止")

    def _cleanup_temp_files(self) -> None:
        """删除未完成上传的临时文件；``stop()`` 与异常路径都走这里。"""

        paths = set(self._temp_paths)
        try:
            paths.update(self.result_dir.glob("*.part"))
        except OSError:
            pass
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                self.log.warning("[comfy_bridge] 无法删除临时结果文件：%s", path)
        self._temp_paths.clear()

    async def _reap_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(RESULT_REAP_INTERVAL_SECONDS)
                await self.queue.reap_expired()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("[comfy_bridge] 回收过期结果失败")

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    @property
    def tls_enabled(self) -> bool:
        return self._ssl is not None

    # ------------------------------------------------------------------ middlewares

    @web.middleware
    async def _auth_middleware(
        self, request: web.Request, handler: Any
    ) -> web.StreamResponse:
        if request.path == "/v1/health":
            return await handler(request)
        # 状态网页是独立的只读授权面：只放行精确注册的 UI 路径，并且仅在
        # GET/HEAD；API 与结果二进制在 handler 内验证自己的 bearer 存储。其它
        # /v1 API（包括 /v1/status、worker/claim、tasks/.../result）仍走下面的
        # 工作器 bearer，网页 token 不能替代它。
        if (
            request.method in {"GET", "HEAD"}
            and UiLinkStore.is_ui_request_path(request.path)
        ):
            return await handler(request)
        # 公开文件路由只允许 GET/HEAD，且路径必须精确匹配
        # /v1/public/{preview|download}/{32位任务编号}；其它 /v1 API 继续走
        # 原有 bearer 鉴权。
        if (
            request.method in {"GET", "HEAD"}
            and PublicLinkSigner.is_public_request_path(request.path)
        ):
            return await handler(request)
        # 桌面审核路由必须绕过工作器 bearer 中间件，由 handler 用独立审核
        # bearer 校验；这里只按精确结构放行，不能把任意 /v1/review 前缀都
        # 变成免鉴权入口。
        if _REVIEW_PATH_RE.fullmatch(request.path):
            return await handler(request)
        header = request.headers.get("Authorization")
        if not bearer_token_matches(header, self.token):
            return _json_error(
                "unauthorized",
                401,
                headers={"WWW-Authenticate": 'Bearer realm="comfy-bridge"'},
            )
        return await handler(request)

    @web.middleware
    async def _error_middleware(
        self, request: web.Request, handler: Any
    ) -> web.StreamResponse:
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except QueueError as exc:
            return _json_error(
                exc.code,
                exc.http_status,
                detail=exc.message,
                headers=(
                    self._ui_headers()
                    if UiLinkStore.is_ui_request_path(request.path)
                    else self._review_headers()
                    if _REVIEW_PATH_RE.fullmatch(request.path)
                    else None
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.log.exception(
                "[comfy_bridge] 请求处理异常：%s %s", request.method, request.path
            )
            return _json_error(
                "internal_error",
                500,
                headers=(
                    self._ui_headers()
                    if UiLinkStore.is_ui_request_path(request.path)
                    else self._review_headers()
                    if _REVIEW_PATH_RE.fullmatch(request.path)
                    else None
                ),
            )

    # ------------------------------------------------------------------ request helpers

    async def _read_json(self, request: web.Request) -> dict[str, Any]:
        if request.content_length and request.content_length > MAX_JSON_BYTES:
            raise InvalidTask("JSON body too large")
        try:
            data = await request.json()
        except Exception as exc:
            raise InvalidTask("invalid JSON body") from exc
        if not isinstance(data, dict):
            raise InvalidTask("JSON body must be an object")
        return data

    @staticmethod
    def _worker_id_from_body(body: dict[str, Any]) -> str:
        worker_id = body.get("worker_id")
        if not is_worker_id(worker_id):
            raise InvalidTask("invalid worker_id")
        return str(worker_id)

    async def _receive_image(
        self,
        request: web.Request,
        path: Path | None,
    ) -> tuple[int, str, str]:
        """按上限流式读取图片，必要时同步落盘，返回 ``(字节数, sha256, mime)``。

        ``path`` 为 ``None`` 时只计算摘要（幂等重传），不写磁盘。图片魔数在
        收满第一个 8 字节头后就校验，非图片请求会尽早中止，不再写完整个
        上传体。
        """

        total = 0
        hasher = hashlib.sha256()
        head = bytearray()
        mime: str | None = None
        handle = None
        if path is not None:
            handle = await asyncio.to_thread(open, path, "wb")
            self._temp_paths.add(path)

        try:
            async for chunk in request.content.iter_chunked(UPLOAD_CHUNK_BYTES):
                if not chunk:
                    continue
                total += len(chunk)
                if total > self.max_upload_bytes:
                    raise _UploadTooLarge
                hasher.update(chunk)
                if len(head) < 8:
                    head.extend(chunk[: 8 - len(head)])
                if mime is None and len(head) >= 8:
                    mime = detect_image_mime(bytes(head))
                    if mime is None:
                        raise _UnsupportedMedia
                if handle is not None:
                    await asyncio.to_thread(handle.write, chunk)
        finally:
            if handle is not None:
                await asyncio.to_thread(handle.close)

        if total == 0:
            raise InvalidTask("empty result body")
        if mime is None:
            mime = detect_image_mime(bytes(head))
        if mime is None:
            raise _UnsupportedMedia
        return total, hasher.hexdigest(), mime

    # ------------------------------------------------------------------ handlers

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "service": "comfy-bridge",
                "protocol": 1,
                "tls": self.tls_enabled,
            }
        )

    async def _status(self, request: web.Request) -> web.Response:
        queue_status = await self.queue.status()
        queue_status.update(
            {
                "protocol": 1,
                "tls": self.tls_enabled,
                "uptime_seconds": round(time.time() - self._started_wall, 1),
            }
        )
        return web.json_response({"ok": True, "status": queue_status})

    @staticmethod
    def _public_error(status: int, error: str) -> web.Response:
        """公开路由的统一错误：不返回任务编号、磁盘路径或签名细节。"""

        return _json_error(
            error,
            status,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _public_preview(self, request: web.Request) -> web.Response:
        return await self._serve_public(request, PREVIEW_PURPOSE)

    async def _public_download(self, request: web.Request) -> web.Response:
        return await self._serve_public(request, DOWNLOAD_PURPOSE)

    # ------------------------------------------------------------------ UI

    @staticmethod
    def _ui_headers(csp: str = UI_JSON_CSP) -> dict[str, str]:
        return {
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "Content-Security-Policy": csp,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Frame-Options": "DENY",
        }

    def _ui_error(
        self, status: int, error: str, *, authenticate: bool = False
    ) -> web.Response:
        headers = self._ui_headers()
        if authenticate:
            headers["WWW-Authenticate"] = (
                'Bearer realm="comfy-bridge-ui"'
            )
        return _json_error(error, status, headers=headers)

    async def _ui_shell(self, request: web.Request) -> web.Response:
        if not self.ui_links.enabled:
            return self._ui_error(404, "ui_unavailable")
        return web.Response(
            text=UI_INDEX_HTML,
            content_type="text/html",
            headers=self._ui_headers(UI_CSP),
        )

    async def _ui_css(self, request: web.Request) -> web.Response:
        if not self.ui_links.enabled:
            return self._ui_error(404, "ui_unavailable")
        return web.Response(
            text=UI_APP_CSS,
            content_type="text/css",
            headers=self._ui_headers(UI_CSP),
        )

    async def _ui_js(self, request: web.Request) -> web.Response:
        if not self.ui_links.enabled:
            return self._ui_error(404, "ui_unavailable")
        return web.Response(
            text=UI_APP_JS,
            content_type="application/javascript",
            headers=self._ui_headers(UI_CSP),
        )

    async def _ui_view(self, request: web.Request) -> web.Response:
        if not self.ui_links.enabled:
            return self._ui_error(404, "ui_unavailable")
        grant = self.ui_links.authenticate(
            request.headers.get("Authorization")
        )
        if grant is None:
            return self._ui_error(
                401, "invalid_or_expired_token", authenticate=True
            )
        try:
            payload = await build_ui_view(self.queue, grant)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.log.exception("[comfy_bridge] 状态网页数据生成失败")
            return self._ui_error(503, "ui_unavailable")
        return web.json_response(payload, headers=self._ui_headers())

    async def _ui_result(self, request: web.Request) -> web.Response:
        if not self.ui_links.enabled:
            return self._ui_error(404, "ui_unavailable")
        grant = self.ui_links.authenticate(
            request.headers.get("Authorization")
        )
        if grant is None:
            return self._ui_error(
                401, "invalid_or_expired_token", authenticate=True
            )
        task_id = request.match_info.get("task_id", "")
        if not is_task_id(task_id):
            return self._ui_error(404, "result_unavailable")
        # 群聊授权只对应受理时的单条任务；私聊授权可以是本人任务，但下面
        # resolve_download 仍会再次校验 owner_scope + sender，客户端不能传
        # 任何 owner/scope 参数扩大范围。
        if grant.kind == "group" and task_id != grant.task_id:
            return self._ui_error(404, "result_unavailable")
        try:
            await self.queue.resolve_download(
                grant.sender_id,
                task_id,
                owner_scope=grant.owner_scope,
            )
        except asyncio.CancelledError:
            raise
        except QueueError:
            # 待审、驳回、未完成、过期和越权统一返回不可用，不提供区分信息。
            return self._ui_error(404, "result_unavailable")
        except Exception:
            self.log.exception("[comfy_bridge] 状态网页结果查询失败")
            return self._ui_error(503, "ui_unavailable")

        result = await self.queue.result_for_link(task_id)
        if result is None:
            return self._ui_error(404, "result_unavailable")
        path, _stored_mime = result
        try:
            size = await asyncio.to_thread(lambda: path.stat().st_size)
        except OSError:
            return self._ui_error(404, "result_unavailable")
        if size <= 0 or size > self.max_upload_bytes:
            return self._ui_error(404, "result_unavailable")

        async with self._public_read_semaphore:
            try:
                data = await asyncio.to_thread(path.read_bytes)
            except OSError:
                return self._ui_error(404, "result_unavailable")
            if not data or len(data) != size:
                return self._ui_error(404, "result_unavailable")
            try:
                payload, _width, _height, preview_mime = (
                    await build_preview_thumbnail(data)
                )
            except PreviewUnavailable:
                return self._ui_error(404, "preview_unavailable")

        return web.Response(
            body=payload,
            content_type=preview_mime,
            headers=self._ui_headers(),
        )

    # ------------------------------------------------------------------ desktop review

    @staticmethod
    def _review_headers() -> dict[str, str]:
        return {
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin",
        }

    def _review_failure(self, request: web.Request) -> web.Response | None:
        """独立审核 bearer 校验；错误信息不包含配置值或 Python 异常。"""

        if not self.review_enabled:
            return _json_error(
                "desktop_review_disabled", 404, headers=self._review_headers()
            )
        if not self.review_key or self.review_service is None:
            return _json_error(
                "desktop_review_unconfigured",
                503,
                detail=(
                    "桌面审核未配置独立审核密钥"
                    if not self.review_key
                    else "桌面审核服务未就绪"
                ),
                headers=self._review_headers(),
            )
        if not bearer_token_matches(
            request.headers.get("Authorization"), self.review_key
        ):
            return _json_error(
                "unauthorized",
                401,
                headers={
                    **self._review_headers(),
                    "WWW-Authenticate": 'Bearer realm="comfy-bridge-review"',
                },
            )
        return None

    async def _review_pending(self, request: web.Request) -> web.Response:
        failure = self._review_failure(request)
        if failure is not None:
            return failure
        try:
            items = await self.review_service.list_pending()  # type: ignore[union-attr]
        except asyncio.CancelledError:
            raise
        except Exception:
            self.log.exception("[comfy_bridge] 桌面待审列表查询失败")
            return _json_error(
                "review_unavailable", 503, headers=self._review_headers()
            )

        payload: list[dict[str, object]] = []
        for item in items:
            task_id = str(getattr(item, "task_id", "") or "")
            if not is_task_id(task_id):
                continue
            try:
                wait = float(getattr(item, "wait_seconds", 0.0) or 0.0)
            except (TypeError, ValueError):
                wait = 0.0
            if not math.isfinite(wait) or wait < 0:
                wait = 0.0
            # 只暴露审核所需字段：返回裁剪过的生成人昵称/ID 与群号/群名，方便
            # 审核人判断是谁在哪个会话生成；提示词、原始消息、来源账号凭据和
            # 磁盘路径仍然不返回。
            payload.append(
                {
                    "task_id": task_id,
                    "wait_seconds": round(wait, 1),
                    "image_available": bool(
                        getattr(item, "result_path", None)
                    ),
                    "requester_id": str(
                        getattr(item, "requester_id", "") or ""
                    )[:128],
                    "requester_name": str(
                        getattr(item, "requester_name", "") or ""
                    )[:64],
                    "platform": str(
                        getattr(item, "origin_platform", "") or ""
                    )[:32],
                    "chat_type": str(getattr(item, "chat_type", "") or "")[:16],
                    "group_id": str(getattr(item, "group_id", "") or "")[:128],
                    "group_name": str(
                        getattr(item, "group_name", "") or ""
                    )[:64],
                }
            )
        return web.json_response(
            {"ok": True, "items": payload},
            headers=self._review_headers(),
        )

    async def _review_image(self, request: web.Request) -> web.Response:
        failure = self._review_failure(request)
        if failure is not None:
            return failure
        task_id = request.match_info.get("task_id", "")
        if not is_task_id(task_id):
            return _json_error(
                "invalid_task_id", 400, headers=self._review_headers()
            )
        try:
            image: ReviewImage = await self.review_service.pending_image(  # type: ignore[union-attr]
                task_id, self.max_upload_bytes
            )
        except asyncio.CancelledError:
            raise
        except ReviewNoticePending:
            return _json_error(
                "review_notice_pending",
                409,
                headers=self._review_headers(),
            )
        except (
            TaskNotFound,
            ReviewNotPending,
            ResultUnavailable,
            QueueError,
        ):
            # 待审、已决定、过期、文件缺失统一不可用；不返回路径或状态细节。
            return _json_error(
                "review_image_unavailable",
                404,
                headers=self._review_headers(),
            )
        except Exception:
            self.log.exception("[comfy_bridge] 桌面待审图片读取失败")
            return _json_error(
                "review_image_unavailable",
                503,
                headers=self._review_headers(),
            )

        if not isinstance(image, ReviewImage):
            return _json_error(
                "review_image_unavailable",
                503,
                headers=self._review_headers(),
            )
        extension = "png" if image.mime == "image/png" else "jpg"
        return web.Response(
            body=image.data,
            content_type=image.mime,
            headers={
                **self._review_headers(),
                "Content-Disposition": (
                    f'inline; filename="review-{task_id[:8]}.{extension}"'
                ),
            },
        )

    async def _review_decision(self, request: web.Request) -> web.Response:
        failure = self._review_failure(request)
        if failure is not None:
            return failure
        task_id = request.match_info.get("task_id", "")
        if not is_task_id(task_id):
            return _json_error(
                "invalid_task_id", 400, headers=self._review_headers()
            )
        # 非法 JSON / 非对象 / 超大 body 由 _read_json 抛 InvalidTask，错误
        # 中间件统一返回 400，不回显 Python 异常。
        body = await self._read_json(request)
        decision = body.get("decision")
        if not isinstance(decision, str) or decision.strip().lower() not in {
            "approve",
            "reject",
        }:
            raise InvalidTask("decision must be approve or reject")
        try:
            outcome: ReviewDecisionOutcome = await self.review_service.decide(  # type: ignore[union-attr]
                task_id, decision, reviewer_id="desktop"
            )
        except asyncio.CancelledError:
            raise
        except ReviewNoticePending:
            return _json_error(
                "review_notice_pending",
                409,
                headers=self._review_headers(),
            )
        except TaskNotFound:
            return _json_error(
                "review_not_found", 404, headers=self._review_headers()
            )
        except QueueError as exc:
            return _json_error(
                exc.code,
                exc.http_status,
                headers=self._review_headers(),
            )
        except Exception:
            self.log.exception("[comfy_bridge] 桌面审核决定失败")
            return _json_error(
                "review_unavailable", 503, headers=self._review_headers()
            )
        return web.json_response(
            {
                "ok": True,
                "task_id": outcome.task_id,
                "changed": outcome.changed,
                "review_state": outcome.review_state,
                "message": outcome.message,
            },
            headers=self._review_headers(),
        )

    async def _serve_public(
        self, request: web.Request, purpose: str
    ) -> web.Response:
        """校验短时签名后发送缩略图或原始 PNG/JPEG 字节。

        签名先于队列/磁盘访问；无效或过期链接统一 403，任务/文件不可用统一
        404。响应不包含路径，也不记录 URL/签名。
        """

        if not self.public_links.enabled:
            return self._public_error(404, "link_unavailable")

        parsed = PublicLinkSigner.parse_public_request_path(request.path)
        task_id = request.match_info.get("task_id", "")
        if parsed is None or parsed[0] != purpose or not is_task_id(task_id):
            return self._public_error(403, "invalid_or_expired_link")

        expires_at = request.query.get("exp", "")
        signature = request.query.get("sig", "")
        if not self.public_links.verify(
            purpose, task_id, expires_at, signature
        ):
            return self._public_error(403, "invalid_or_expired_link")

        result = await self.queue.result_for_link(task_id)
        if result is None:
            return self._public_error(404, "result_unavailable")
        path, stored_mime = result
        try:
            size = await asyncio.to_thread(lambda: path.stat().st_size)
        except OSError:
            return self._public_error(404, "result_unavailable")
        if size <= 0 or size > self.max_upload_bytes:
            return self._public_error(404, "result_unavailable")

        # 可重放链接：读取 + Pillow 解码都在同一小并发闸门内，避免一次签名
        # 被并发请求放大成无上限的内存/CPU 消耗。HEAD 也走同一路径，保持
        # 与 GET 相同的 Content-Length/Content-Type 行为。
        async with self._public_read_semaphore:
            try:
                data = await asyncio.to_thread(path.read_bytes)
            except OSError:
                # 链接有效但结果在读取前被 TTL 回收/删除：平稳返回 404。
                return self._public_error(404, "result_unavailable")
            if not data or len(data) != size:
                return self._public_error(404, "result_unavailable")
            if purpose == PREVIEW_PURPOSE:
                try:
                    payload, _width, _height, preview_mime = (
                        await build_preview_thumbnail(data)
                    )
                except PreviewUnavailable:
                    return self._public_error(404, "preview_unavailable")

        if purpose == DOWNLOAD_PURPOSE:
            actual_mime = detect_image_mime(data)
            if actual_mime is None or (
                stored_mime and stored_mime != actual_mime
            ):
                return self._public_error(404, "result_unavailable")
            extension = "png" if actual_mime == "image/png" else "jpg"
            return web.Response(
                body=data,
                content_type=actual_mime,
                headers={
                    "Content-Disposition": (
                        "attachment; "
                        f'filename="comfy-bridge-{task_id[:8]}.{extension}"'
                    ),
                    "Cache-Control": "no-store, max-age=0",
                    "Pragma": "no-cache",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                },
            )

        extension = "png" if preview_mime == "image/png" else "jpg"
        return web.Response(
            body=payload,
            content_type=preview_mime,
            headers={
                "Content-Disposition": (
                    "inline; "
                    f'filename="comfy-bridge-preview-{task_id[:8]}.{extension}"'
                ),
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    async def _heartbeat(self, request: web.Request) -> web.Response:
        body = await self._read_json(request)
        worker_id = self._worker_id_from_body(body)
        task_id = body.get("task_id")
        lease_id = body.get("lease_id")
        if task_id is not None and not is_task_id(task_id):
            raise InvalidTask("invalid task_id")
        if lease_id is not None and not isinstance(lease_id, str):
            raise InvalidTask("invalid lease_id")

        # 旧的桌面端不发送 progress，走下面同一路径时 progress=None，行为
        # 与之前完全一致：只续租，不产生任何额外字段或校验。
        raw_progress = body.get("progress")
        progress = None
        if raw_progress is not None:
            progress = parse_sampling_progress(raw_progress)
            if not task_id or not lease_id:
                raise InvalidTask(
                    "progress requires task_id and lease_id for the running task"
                )

        result = await self.queue.heartbeat(
            worker_id,
            str(task_id) if task_id else None,
            str(lease_id) if lease_id else None,
            progress,
        )
        return web.json_response({"ok": True, "heartbeat": result})

    async def _claim(self, request: web.Request) -> web.Response:
        body = await self._read_json(request)
        worker_id = self._worker_id_from_body(body)
        try:
            wait_seconds = float(body.get("wait_seconds", 0))
        except (TypeError, ValueError) as exc:
            raise InvalidTask("wait_seconds must be a number") from exc
        try:
            capabilities = parse_capabilities(body.get("capabilities"))
        except ValueError as exc:
            raise InvalidTask(str(exc)) from exc

        # 显式传入 capabilities（缺省为空元组），老客户端因此只能领传统任务；
        # 队列内部不传 capabilities 的旧调用仍保持兼容。
        claim = await self.queue.claim(worker_id, wait_seconds, capabilities)
        if claim is None:
            return web.Response(status=204)
        payload: dict[str, object] = {
            # 顶层 prompt 始终是正面文本，旧客户端可以直接继续使用。
            "prompt": claim.prompt,
            "task_id": claim.task_id,
            "lease_id": claim.lease_id,
            "task_expires_in": claim.task_expires_in,
            "lease_expires_in": claim.lease_expires_in,
        }
        if claim.generation is not None:
            # 只有结构化任务才出现 generation；传统任务的响应字段与旧协议一致。
            payload["generation"] = claim.generation.as_dict()
        if (
            CAPABILITY_ASSET_HISTORY_V1 in capabilities
            and claim.requester is not None
        ):
            # 只发给本次已认证领取者；其它工人、查询接口和日志都看不到。
            payload["requester"] = claim.requester.as_dict()
        return web.json_response(payload)

    async def _result(self, request: web.Request) -> web.Response:
        task_id = request.match_info.get("task_id", "")
        if not is_task_id(task_id):
            raise TaskNotFound("invalid task id")

        lease_id = request.headers.get("X-Lease-Id", "")
        worker_id = request.headers.get("X-Worker-Id", "")
        if not lease_id or not is_worker_id(worker_id):
            raise InvalidTask("X-Lease-Id and X-Worker-Id headers are required")

        preset_tags = None
        if "X-Preset-Positive" in request.headers and "X-Preset-Negative" in request.headers:
            preset_tags = (request.headers["X-Preset-Positive"], request.headers["X-Preset-Negative"])
            if any(len(tag) > 1024 or (tag and not tag.isprintable()) for tag in preset_tags):
                raise InvalidTask("invalid preset tags")
        seed_header = request.headers.get("X-Generation-Seed")
        rendered_seed = None
        if seed_header is not None:
            if not seed_header.isascii() or not seed_header.isdigit() or len(seed_header) > 10:
                raise InvalidTask("invalid generation seed")
            rendered_seed = int(seed_header)
            if rendered_seed > 0xffffffff:
                raise InvalidTask("invalid generation seed")

        content_length = request.content_length
        if content_length is not None and content_length > self.max_upload_bytes:
            return _json_error(
                "result_too_large",
                413,
                max_upload_bytes=self.max_upload_bytes,
            )

        # 在消费请求体之前先验证 task + lease + worker。并发/迟到请求不会
        # 先被完整缓冲并写入磁盘，只有合法租约才进入流式接收。
        duplicate = await self.queue.precheck_result(task_id, lease_id, worker_id)

        temp_path = self.result_dir / f"{task_id}-{uuid.uuid4().hex}.part"
        final_path: Path | None = None
        completed = False
        try:
            async with self._upload_semaphore:
                size, digest, mime = await self._receive_image(
                    request, None if duplicate else temp_path
                )

            declared = (request.content_type or "").split(";", 1)[0].strip().lower()
            if declared and declared != mime:
                return _json_error(
                    "content_type_mismatch",
                    415,
                    actual=mime,
                )

            if duplicate:
                return web.json_response(
                    {
                        "ok": True,
                        "task_id": task_id,
                        "duplicate": True,
                        "bytes": size,
                        "sha256": digest,
                    },
                    status=200,
                )

            suffix = ".png" if mime == "image/png" else ".jpg"
            final_path = temp_path.with_suffix(suffix)
            await asyncio.to_thread(os.replace, temp_path, final_path)
            self._temp_paths.discard(temp_path)

            completion = await self.queue.complete(
                task_id,
                lease_id,
                worker_id,
                final_path,
                size,
                mime,
                rendered_seed=rendered_seed,
                preset_tags=preset_tags,
            )
            completed = not completion.duplicate

            return web.json_response(
                {
                    "ok": True,
                    "task_id": task_id,
                    "duplicate": completion.duplicate,
                    "bytes": size,
                    "sha256": digest,
                },
                status=200,
            )
        except _UploadTooLarge:
            return _json_error(
                "result_too_large",
                413,
                max_upload_bytes=self.max_upload_bytes,
            )
        except _UnsupportedMedia:
            return _json_error("unsupported_media_type", 415)
        finally:
            if temp_path in self._temp_paths:
                self._temp_paths.discard(temp_path)
                try:
                    await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                except OSError:
                    pass
            if final_path is not None and not completed:
                try:
                    await asyncio.to_thread(final_path.unlink, missing_ok=True)
                except OSError:
                    pass

    async def _fail(self, request: web.Request) -> web.Response:
        task_id = request.match_info.get("task_id", "")
        if not is_task_id(task_id):
            raise TaskNotFound("invalid task id")
        body = await self._read_json(request)
        lease_id = body.get("lease_id")
        worker_id = body.get("worker_id")
        if not isinstance(lease_id, str) or not lease_id:
            raise InvalidTask("lease_id is required")
        if not is_worker_id(worker_id):
            raise InvalidTask("invalid worker_id")
        if "error" not in body:
            raise InvalidTask("error is required")
        error = clean_error_text(body.get("error"))
        if not error:
            raise InvalidTask("error is required")
        await self.queue.fail(task_id, lease_id, str(worker_id), error)
        return web.json_response({"ok": True, "task_id": task_id})
