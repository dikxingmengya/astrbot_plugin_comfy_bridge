"""QQ 受理消息内置状态网页：进程内只读授权、数据投影与静态资源。

安全边界：

* 只注册有限的 ``/v1/ui/`` 路由；页面与静态资源不含任何任务数据，API 和结果
  二进制都要求独立的 ``Authorization: Bearer <网页授权>``，不接受工作器 bearer，
  也不接受客户端传入的 owner/scope/task 参数。
* 授权码由 :func:`secrets.token_urlsafe` 生成，只放在 URL fragment 中；浏览器
  不会把 fragment 发给服务器，页面脚本读取后立即用 ``history.replaceState`` 从
  地址栏移除，并存入 sessionStorage 供刷新使用。
* 私聊授权绑定 ``owner_scope + sender``，可查看本人任务列表与服务聚合状态；
  群聊授权只绑定受理时的一条任务，页面只显示这一条任务与服务聚合状态，链接可
  在群内分享，但不接受客户端扩大范围。
* 数据投影只输出短 ID、状态、排队名次、真实采样百分比、耗时和有限图片提示；
  不输出提示词、负面词、OpenID/用户标识、worker ID、文件路径、完整任务名或
  错误原文。
* 结果预览走同源二进制 API，复用队列的 ``resolve_download`` 与
  ``result_for_link`` 门禁：待审、驳回、未完成、过期和越权任务一律拿不到图片。
* 临时授权只存在内存中，默认 30 分钟，有数量上限并按过期/最旧回收；插件重载
  或关闭后旧链接立即失效。
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable

from .comfy_bridge_listing import (
    format_duration,
    format_task_state,
    progress_percent,
)
from .comfy_bridge_queue import (
    DONE,
    EXPIRED,
    FAILED,
    QUEUED,
    REVIEW_PENDING,
    REVIEW_REJECTED,
    RUNNING,
    UserTaskView,
)

UI_INDEX_PATH = "/v1/ui/"
UI_CSS_PATH = "/v1/ui/static/app.css"
UI_JS_PATH = "/v1/ui/static/app.js"
UI_VIEW_PATH = "/v1/ui/api/view"
UI_RESULT_PREFIX = "/v1/ui/api/result/"
UI_TOKEN_TTL_SECONDS = 1800.0
UI_MAX_GRANTS = 512

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_PRIVATE = "private"
_GROUP = "group"


@dataclass(frozen=True, slots=True)
class UiGrant:
    """一枚只读网页授权；不包含任何可直接用于工作器 API 的凭据。"""

    token: str
    kind: str
    owner_scope: str
    sender_id: str
    task_id: str
    expires_at: float


@dataclass(frozen=True, slots=True)
class UiAckLinks:
    """同一枚授权对应的两个视图地址；只出现在 QQ URL 按钮中。"""

    list_url: str
    status_url: str


class UiLinkStore:
    """有界、临时的网页授权存储。

    ``clock`` 可注入测试；生产使用 ``time.time``，因此过期时间与浏览器展示的
    剩余时间一致。授权码不是 HMAC 签名，而是随机不透明码，服务端每次请求都从
    内存记录重新解析授权范围，客户端无法通过修改 URL 参数改变 owner/scope。
    """

    def __init__(
        self,
        base_url: str = "",
        *,
        ttl_seconds: float = UI_TOKEN_TTL_SECONDS,
        max_entries: int = UI_MAX_GRANTS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.ttl_seconds = max(60.0, float(ttl_seconds))
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._grants: dict[str, UiGrant] = {}
        self._closed = False

    @property
    def enabled(self) -> bool:
        return bool(self.base_url) and not self._closed

    @property
    def closed(self) -> bool:
        return self._closed

    def set_base_url(self, base_url: object) -> None:
        """更新与 public_result_base_url 相同的 HTTPS 反代前缀。"""

        self.base_url = str(base_url or "").strip().rstrip("/")

    def close(self) -> None:
        """插件关闭/服务停止时作废全部授权。"""

        self._closed = True
        self._grants.clear()

    def _purge_locked(self, now: float) -> None:
        expired = [
            token
            for token, grant in self._grants.items()
            if grant.expires_at <= now
        ]
        for token in expired:
            self._grants.pop(token, None)

    def _ensure_capacity_locked(self) -> None:
        """只在签发时回收最旧授权；查询不会淘汰仍在有效期的条目。"""

        while len(self._grants) >= self.max_entries:
            oldest = next(iter(self._grants), None)
            if oldest is None:
                break
            self._grants.pop(oldest, None)

    def _issue(
        self,
        kind: str,
        *,
        owner_scope: object,
        sender_id: object,
        task_id: str = "",
    ) -> UiGrant | None:
        if not self.enabled:
            return None
        sender = str(sender_id or "").strip()
        if not sender:
            return None
        scope = str(owner_scope or "").strip()
        if kind == _GROUP:
            if not _TASK_ID_RE.fullmatch(str(task_id or "")):
                return None
        now = float(self._clock())
        self._purge_locked(now)
        self._ensure_capacity_locked()
        token = secrets.token_urlsafe(32)
        while token in self._grants:
            token = secrets.token_urlsafe(32)
        grant = UiGrant(
            token=token,
            kind=kind,
            owner_scope=scope,
            sender_id=sender,
            task_id=str(task_id or ""),
            expires_at=now + self.ttl_seconds,
        )
        self._grants[token] = grant
        return grant

    def issue_private(
        self, owner_scope: object, sender_id: object
    ) -> UiGrant | None:
        """私聊 ACK 专用：绑定 owner_scope + sender 的本人任务授权。"""

        return self._issue(
            _PRIVATE, owner_scope=owner_scope, sender_id=sender_id
        )

    def issue_group(
        self,
        owner_scope: object,
        sender_id: object,
        task_id: str,
    ) -> UiGrant | None:
        """群聊 ACK 专用：只绑定本次受理的任务 ID。"""

        return self._issue(
            _GROUP,
            owner_scope=owner_scope,
            sender_id=sender_id,
            task_id=task_id,
        )

    @staticmethod
    def _bearer(header_value: object) -> str:
        if not isinstance(header_value, str):
            return ""
        parts = header_value.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return ""
        candidate = parts[1].strip()
        return candidate if _TOKEN_RE.fullmatch(candidate) else ""

    def authenticate(self, header_value: object) -> UiGrant | None:
        """解析网页 bearer；无效、过期和已关闭一律返回 ``None``。"""

        if self._closed:
            return None
        candidate = self._bearer(header_value)
        if not candidate:
            return None
        now = float(self._clock())
        self._purge_locked(now)
        grant = self._grants.get(candidate)
        if grant is None:
            return None
        if grant.expires_at <= now:
            self._grants.pop(candidate, None)
            return None
        return grant

    def build_links(self, grant: UiGrant | None) -> UiAckLinks | None:
        """为同一枚授权生成列表/状态两个 fragment 地址。"""

        if grant is None or not self.enabled:
            return None
        if not _TOKEN_RE.fullmatch(grant.token):
            return None
        base = f"{self.base_url}{UI_INDEX_PATH}"
        fragment = f"#t={grant.token}"
        return UiAckLinks(
            list_url=f"{base}{fragment}",
            status_url=f"{base}{fragment}&v=status",
        )

    def remaining_seconds(
        self, grant: UiGrant, *, now: float | None = None
    ) -> int:
        current = float(self._clock()) if now is None else float(now)
        return max(0, int(grant.expires_at - current + 0.5))

    @staticmethod
    def is_ui_request_path(path: object) -> bool:
        """只放行已注册的 5 条 UI 路由，避免绕过工作器 bearer。

        结果路由的 ``{task_id}`` 由 handler 再校验；这里只判断固定的路径前缀，
        因此非法编号也会落到 UI handler 的通用 404，而不是被工作器鉴权截走。
        """

        if not isinstance(path, str):
            return False
        if path in {UI_INDEX_PATH, UI_CSS_PATH, UI_JS_PATH, UI_VIEW_PATH}:
            return True
        return path.startswith(UI_RESULT_PREFIX)


def _image_hint(view: UserTaskView) -> str:
    """只给出有限、非敏感的可预览状态提示。"""

    if view.image_available:
        return ""
    if view.review_state == REVIEW_PENDING:
        return "审核中，暂不可预览"
    if view.review_state == REVIEW_REJECTED:
        return "已驳回，图片已释放"
    if view.status == DONE:
        return "结果已过期或暂不可用"
    if view.status in (QUEUED, RUNNING):
        return "尚未完成，生成后可预览"
    if view.status in (FAILED, EXPIRED):
        return "未生成成功，没有可预览的图片"
    return "暂不可预览"


def _task_payload(view: UserTaskView) -> dict[str, Any]:
    progress: dict[str, Any] | None = None
    if view.status == RUNNING:
        if view.progress is not None:
            progress = {
                "percent": progress_percent(view.progress),
                "waiting": False,
            }
        else:
            progress = {"percent": None, "waiting": True}
    return {
        # 完整任务 ID 只是服务端查询引用，不是网页凭据；页面只展示短 ID。
        "ref": view.task_id,
        "short_id": view.task_id[:8],
        "status": str(view.status or ""),
        "state": format_task_state(view),
        "queue_rank": (
            view.queue_rank if view.status == QUEUED else None
        ),
        "progress": progress,
        "elapsed": (
            format_duration(view.elapsed_seconds or 0.0)
            if view.status == RUNNING
            else None
        ),
        "image_available": bool(view.image_available),
        "image_hint": _image_hint(view),
    }


async def build_ui_view(
    queue: Any,
    grant: UiGrant,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """按授权范围读取队列并投影成浏览器可用的最小 JSON。

    私聊：本人任务列 + 服务聚合状态 + 本人汇总；群聊：授权绑定的单条任务 +
    服务聚合状态，绝不返回该用户的其它任务或其它用户的任务内容。
    """

    stats = await queue.status()
    views = await queue.list_user_tasks(
        grant.sender_id, owner_scope=grant.owner_scope
    )
    if grant.kind == _GROUP:
        views = [view for view in views if view.task_id == grant.task_id]
        mine = None
    else:
        mine = await queue.status_for_user(
            grant.sender_id, owner_scope=grant.owner_scope
        )

    raw_counts = stats.get("counts") or {}
    if not isinstance(raw_counts, dict):
        raw_counts = {}
    workers = stats.get("workers") or []
    online_count = sum(
        1
        for worker in workers
        if isinstance(worker, dict) and worker.get("online")
    )
    service = {
        "worker_online": bool(stats.get("worker_online")),
        "worker_online_count": online_count,
        "queue_size": int(stats.get("queue_size", 0) or 0),
        "max_queue_size": int(stats.get("max_queue_size", 0) or 0),
        "queued": int(raw_counts.get(QUEUED, 0) or 0),
        "running": int(raw_counts.get(RUNNING, 0) or 0),
        "done": int(raw_counts.get(DONE, 0) or 0),
        "failed": int(raw_counts.get(FAILED, 0) or 0),
        "expired": int(raw_counts.get(EXPIRED, 0) or 0),
        "single_concurrency": bool(stats.get("single_concurrency")),
        "task_timeout_seconds": int(
            stats.get("task_timeout_seconds", 0) or 0
        ),
    }
    if mine is not None:
        mine = {
            key: int(value or 0)
            for key, value in mine.items()
            if key
            in {
                "queued",
                "running",
                "done",
                "failed",
                "expired",
                "reviewing",
                "rejected",
                "awaiting_claim",
            }
        }

    current = time.time() if now is None else float(now)
    return {
        "kind": grant.kind,
        "expires_in": max(0, int(grant.expires_at - current + 0.5)),
        "server_time": int(current),
        "service": service,
        "mine": mine,
        "task_unavailable": (
            grant.kind == _GROUP and not views
        ),
        "tasks": [_task_payload(view) for view in views],
    }


UI_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="robots" content="noindex,nofollow">
<title>Comfy Bridge 生图状态</title>
<link rel="stylesheet" href="./static/app.css">
</head>
<body>
<main class="page" id="app">
  <header class="page-header">
    <div class="header-row">
      <div>
        <p class="eyebrow">Comfy Bridge</p>
        <h1>生图状态</h1>
      </div>
      <button class="refresh" id="refresh-button" type="button">刷新</button>
    </div>
    <p class="scope" id="scope-note">正在加载查看范围…</p>
  </header>

  <div class="notice" id="notice" role="status" aria-live="polite" hidden></div>

  <nav class="tabs" role="tablist" aria-label="状态视图">
    <button class="tab" id="tab-list" type="button" role="tab"
      aria-selected="true" aria-controls="panel-list" tabindex="0">任务列表</button>
    <button class="tab" id="tab-status" type="button" role="tab"
      aria-selected="false" aria-controls="panel-status" tabindex="-1">服务状态</button>
  </nav>

  <section class="panel" id="panel-list" role="tabpanel"
    aria-labelledby="tab-list" tabindex="0">
    <div class="panel-heading">
      <h2 id="list-heading">任务</h2>
      <p class="muted" id="list-summary"></p>
    </div>
    <div class="task-list" id="task-list" aria-live="polite">
      <p class="empty">正在加载…</p>
    </div>
  </section>

  <section class="panel" id="panel-status" role="tabpanel"
    aria-labelledby="tab-status" tabindex="0" hidden>
    <div class="panel-heading">
      <h2>服务状态</h2>
      <p class="muted">队列与工作器的聚合信息，不包含个人信息。</p>
    </div>
    <dl class="stats" id="service-stats"></dl>
    <div class="mine-section" id="mine-section" hidden>
      <h3>我的任务汇总</h3>
      <dl class="stats" id="mine-stats"></dl>
    </div>
  </section>

  <footer class="page-footer">
    <p>只显示任务短 ID、状态与进度。预览图片需要当前页面凭证，经同源鉴权后加载。</p>
  </footer>
</main>
<script src="./static/app.js" defer></script>
</body>
</html>
"""


UI_APP_CSS = """\
:root {
  --bg: #f5f7fa;
  --surface: #ffffff;
  --surface-soft: #eef3f8;
  --text: #1f2933;
  --muted: #64748b;
  --line: #dbe4ee;
  --accent: #2563eb;
  --accent-soft: #e8efff;
  --ok: #147a55;
  --ok-soft: #e6f6ee;
  --warn: #9a5b00;
  --warn-soft: #fff4df;
  --bad: #a12828;
  --bad-soft: #fdecec;
  --radius: 14px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei",
    "Noto Sans SC", sans-serif;
}

* { box-sizing: border-box; }
[hidden] { display: none !important; }

html { color-scheme: light; }

body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-size: 16px;
  line-height: 1.6;
  -webkit-text-size-adjust: 100%;
}

.page {
  width: min(100% - 32px, 760px);
  margin: 0 auto;
  padding: 28px 0 48px;
}

.page-header { margin-bottom: 18px; }
.header-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}
.eyebrow {
  margin: 0 0 4px;
  color: var(--accent);
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}
h1 { margin: 0; font-size: clamp(26px, 5vw, 34px); line-height: 1.25; }
.scope { margin: 10px 0 0; color: var(--muted); font-size: 14px; }

.refresh {
  flex: none;
  min-height: 40px;
  padding: 0 16px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
  color: var(--text);
  font: inherit;
  font-size: 14px;
  cursor: pointer;
}
.refresh:hover { border-color: var(--accent); color: var(--accent); }
.refresh:disabled { opacity: 0.55; cursor: default; }

.notice {
  margin: 0 0 16px;
  padding: 11px 14px;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface-soft);
  color: var(--text);
  font-size: 14px;
}
.notice[data-kind="warn"] {
  border-color: #efd29b;
  background: var(--warn-soft);
  color: var(--warn);
}
.notice[data-kind="error"] {
  border-color: #f0bcbc;
  background: var(--bad-soft);
  color: var(--bad);
}

.tabs {
  display: flex;
  gap: 6px;
  margin-bottom: 16px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--surface);
}
.tab {
  flex: 1;
  min-height: 42px;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--muted);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}
.tab:hover { color: var(--text); background: var(--surface-soft); }
.tab[aria-selected="true"] {
  background: var(--accent-soft);
  color: var(--accent);
}

.panel {
  padding: 20px;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
.panel:focus-visible { outline: 3px solid var(--accent-soft); outline-offset: 2px; }

.panel-heading {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 6px 14px;
  margin-bottom: 14px;
}
.panel-heading h2 { margin: 0; font-size: 20px; }
.panel-heading .muted { margin: 0; font-size: 14px; }
.muted { color: var(--muted); }

.task-list { display: grid; gap: 12px; }
.empty {
  margin: 0;
  padding: 22px 14px;
  border: 1px dashed var(--line);
  border-radius: 10px;
  color: var(--muted);
  text-align: center;
}

.task-card {
  padding: 15px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--surface);
}
.task-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}
.task-id {
  font-family: "Cascadia Mono", Consolas, "Liberation Mono", monospace;
  font-size: 15px;
  font-weight: 700;
  letter-spacing: 0.02em;
}
.badge {
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--surface-soft);
  color: var(--muted);
  font-size: 13px;
  font-weight: 600;
}
.task-card[data-status="running"] .badge { background: var(--accent-soft); color: var(--accent); }
.task-card[data-status="done"] .badge { background: var(--ok-soft); color: var(--ok); }
.task-card[data-status="failed"] .badge,
.task-card[data-status="expired"] .badge { background: var(--bad-soft); color: var(--bad); }

.task-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 18px;
  margin: 10px 0 0;
  color: var(--muted);
  font-size: 14px;
}
.task-meta span { white-space: nowrap; }

.progress-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 10px;
  color: var(--muted);
  font-size: 14px;
}
.progress-row progress {
  flex: 1;
  height: 8px;
  accent-color: var(--accent);
}
.task-hint { margin: 10px 0 0; color: var(--muted); font-size: 14px; }

.preview-button {
  min-height: 38px;
  margin-top: 10px;
  padding: 0 14px;
  border: 1px solid var(--accent);
  border-radius: 9px;
  background: var(--surface);
  color: var(--accent);
  font: inherit;
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
}
.preview-button:hover { background: var(--accent-soft); }
.preview-button:disabled { opacity: 0.55; cursor: default; }
.preview {
  margin-top: 12px;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface-soft);
}
.preview img { display: block; width: 100%; height: auto; }

.stats {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin: 0;
}
.stats > div {
  padding: 11px 12px;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface-soft);
}
.stats dt { color: var(--muted); font-size: 13px; }
.stats dd { margin: 2px 0 0; font-size: 16px; font-weight: 600; }

.mine-section { margin-top: 20px; }
.mine-section h3 { margin: 0 0 10px; font-size: 16px; }

.page-footer {
  margin-top: 18px;
  color: var(--muted);
  font-size: 13px;
}
.page-footer p { margin: 0; }

button:focus-visible,
.tab:focus-visible {
  outline: 3px solid var(--accent-soft);
  outline-offset: 2px;
}

@media (max-width: 520px) {
  .page { width: min(100% - 20px, 760px); padding-top: 18px; }
  .panel { padding: 15px; }
  .stats { grid-template-columns: 1fr; }
  .refresh { min-height: 36px; padding: 0 13px; }
}
"""


UI_APP_JS = """\
(function () {
  'use strict';

  var TOKEN_KEY = 'comfy_bridge_ui_token';
  var VIEW_KEY = 'comfy_bridge_ui_view';
  var POLL_MS = 5000;
  var RETRY_MS = 2000;
  var TOKEN_RE = /^[A-Za-z0-9_-]{43}$/;

  var state = {
    token: '',
    view: 'list',
    stopped: false,
    loading: false,
    timer: null,
    deadline: 0,
    data: null,
    previews: {}
  };

  var el = {};

  function $(id) {
    return document.getElementById(id);
  }

  function cacheElements() {
    [
      'scope-note', 'notice', 'refresh-button', 'tab-list', 'tab-status',
      'panel-list', 'panel-status', 'list-heading', 'list-summary',
      'task-list', 'service-stats', 'mine-section', 'mine-stats'
    ].forEach(function (id) {
      el[id] = $(id);
    });
  }

  function clearTimer() {
    if (state.timer !== null) {
      window.clearTimeout(state.timer);
      state.timer = null;
    }
  }

  function showNotice(text, kind) {
    if (!el.notice) { return; }
    el.notice.textContent = text;
    el.notice.setAttribute('data-kind', kind || 'info');
    el.notice.hidden = false;
  }

  function hideNotice() {
    if (!el.notice) { return; }
    el.notice.hidden = true;
    el.notice.textContent = '';
    el.notice.removeAttribute('data-kind');
  }

  function setScope(text) {
    if (el['scope-note']) { el['scope-note'].textContent = text; }
  }

  function stopExpired() {
    if (state.stopped) { return; }
    state.stopped = true;
    clearTimer();
    if (state.token) {
      try { sessionStorage.removeItem(TOKEN_KEY); } catch (err) { /* ignore */ }
    }
    if (el['refresh-button']) { el['refresh-button'].disabled = true; }
    showNotice('查看链接已失效或过期，请从 QQ 受理消息中的按钮重新打开。', 'error');
  }

  function stopMissingToken() {
    state.stopped = true;
    clearTimer();
    if (el['refresh-button']) { el['refresh-button'].disabled = true; }
    setScope('没有可用的查看凭证。');
    showNotice('缺少查看凭证，请从 QQ 受理消息中的按钮重新打开。', 'error');
    if (el['task-list']) {
      el['task-list'].replaceChildren(makeEmpty('没有可显示的任务。'));
    }
  }

  function parseLocation() {
    var raw = window.location.hash ? window.location.hash.slice(1) : '';
    var token = '';
    var view = '';
    if (raw) {
      var params = new URLSearchParams(raw);
      token = params.get('t') || '';
      view = params.get('v') || '';
      try {
        if (token) { sessionStorage.setItem(TOKEN_KEY, token); }
        if (view === 'list' || view === 'status') {
          sessionStorage.setItem(VIEW_KEY, view);
        }
      } catch (err) { /* private mode may reject storage */ }
      if (window.history && typeof window.history.replaceState === 'function') {
        try {
          window.history.replaceState(
            null, '', window.location.pathname + window.location.search
          );
        } catch (err) { /* ignore: some in-app browsers restrict history */ }
      }
    }
    try {
      if (!token) { token = sessionStorage.getItem(TOKEN_KEY) || ''; }
      if (!view) { view = sessionStorage.getItem(VIEW_KEY) || 'list'; }
    } catch (err) { /* ignore */ }
    state.token = token;
    state.view = view === 'status' ? 'status' : 'list';
  }

  function syncTabs() {
    var isList = state.view === 'list';
    if (el['tab-list']) {
      el['tab-list'].setAttribute('aria-selected', isList ? 'true' : 'false');
      el['tab-list'].tabIndex = isList ? 0 : -1;
    }
    if (el['tab-status']) {
      el['tab-status'].setAttribute('aria-selected', isList ? 'false' : 'true');
      el['tab-status'].tabIndex = isList ? -1 : 0;
    }
    if (el['panel-list']) { el['panel-list'].hidden = !isList; }
    if (el['panel-status']) { el['panel-status'].hidden = isList; }
  }

  function setView(next, moveFocus) {
    state.view = next === 'status' ? 'status' : 'list';
    try { sessionStorage.setItem(VIEW_KEY, state.view); } catch (err) { /* ignore */ }
    syncTabs();
    if (moveFocus) {
      var tab = state.view === 'status' ? el['tab-status'] : el['tab-list'];
      if (tab) { tab.focus(); }
    }
  }

  function attachTabs() {
    if (el['tab-list']) {
      el['tab-list'].addEventListener('click', function () {
        setView('list', false);
      });
    }
    if (el['tab-status']) {
      el['tab-status'].addEventListener('click', function () {
        setView('status', false);
      });
    }
    var nav = document.querySelector('.tabs');
    if (nav) {
      nav.addEventListener('keydown', function (event) {
        var key = event.key;
        if (key !== 'ArrowLeft' && key !== 'ArrowRight' &&
            key !== 'Home' && key !== 'End') {
          return;
        }
        event.preventDefault();
        if (key === 'Home') { setView('list', true); return; }
        if (key === 'End') { setView('status', true); return; }
        setView(state.view === 'list' ? 'status' : 'list', true);
      });
    }
  }

  function makeEmpty(text) {
    var p = document.createElement('p');
    p.className = 'empty';
    p.textContent = text;
    return p;
  }

  function addMeta(card, label, value) {
    var span = document.createElement('span');
    span.textContent = label + '：' + value;
    card.appendChild(span);
  }

  function buildTaskCard(task) {
    var card = document.createElement('article');
    card.className = 'task-card';
    card.setAttribute('data-status', String(task.status || ''));
    card.setAttribute('data-ref', String(task.ref || ''));

    var top = document.createElement('div');
    top.className = 'task-top';
    var id = document.createElement('span');
    id.className = 'task-id';
    id.textContent = '#' + String(task.short_id || '');
    var badge = document.createElement('span');
    badge.className = 'badge';
    badge.textContent = String(task.state || '');
    top.appendChild(id);
    top.appendChild(badge);
    card.appendChild(top);

    var meta = document.createElement('div');
    meta.className = 'task-meta';
    if (task.queue_rank !== null && task.queue_rank !== undefined) {
      var rank = document.createElement('span');
      rank.textContent = '全局第 ' + String(task.queue_rank) + ' 位';
      meta.appendChild(rank);
    }
    if (task.elapsed) {
      var elapsed = document.createElement('span');
      elapsed.textContent = '已耗时 ' + String(task.elapsed);
      meta.appendChild(elapsed);
    }
    if (meta.childNodes.length) { card.appendChild(meta); }

    if (task.progress) {
      var row = document.createElement('div');
      row.className = 'progress-row';
      if (task.progress.waiting || task.progress.percent === null) {
        var waiting = document.createElement('span');
        waiting.textContent = '等待采样';
        row.appendChild(waiting);
      } else {
        var bar = document.createElement('progress');
        bar.max = 100;
        bar.value = Number(task.progress.percent) || 0;
        var label = document.createElement('span');
        label.textContent = '采样 ' + String(task.progress.percent) + '%';
        row.appendChild(bar);
        row.appendChild(label);
      }
      card.appendChild(row);
    }

    var hint = document.createElement('p');
    hint.className = 'task-hint';
    hint.textContent = String(task.image_hint || '');
    if (task.image_available) {
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'preview-button';
      button.textContent = '查看结果预览';
      button.addEventListener('click', function () {
        loadPreview(task.ref, button, card, hint);
      });
      card.appendChild(button);
    }
    hint.hidden = !hint.textContent;
    card.appendChild(hint);

    var preview = document.createElement('div');
    preview.className = 'preview';
    preview.hidden = true;
    var image = document.createElement('img');
    image.className = 'preview-image';
    image.alt = '生图结果预览';
    preview.appendChild(image);
    card.appendChild(preview);
    applyStoredPreview(card, task);
    return card;
  }

  function applyStoredPreview(card, task) {
    if (!task.image_available) { return; }
    var key = String(task.ref || '');
    var url = state.previews[key];
    if (!url) { return; }
    var preview = card.querySelector('.preview');
    var image = card.querySelector('.preview-image');
    var button = card.querySelector('.preview-button');
    if (!preview || !image) { return; }
    image.onload = function () { preview.hidden = false; };
    image.src = url;
    if (button) { button.textContent = '刷新预览'; }
  }

  function prunePreviews(tasks) {
    var keep = {};
    (tasks || []).forEach(function (task) {
      if (task.image_available) {
        keep[String(task.ref || '')] = true;
      }
    });
    Object.keys(state.previews).forEach(function (key) {
      if (!keep[key]) {
        try { URL.revokeObjectURL(state.previews[key]); } catch (err) { /* ignore */ }
        delete state.previews[key];
      }
    });
  }

  function capturePreviewFocus() {
    var active = document.activeElement;
    if (!active || !active.classList ||
        !active.classList.contains('preview-button')) {
      return null;
    }
    var card = active.closest ? active.closest('.task-card') : null;
    var ref = card ? card.getAttribute('data-ref') : '';
    if (!ref) { return null; }
    return {ref: ref, button: active};
  }

  function focusWithPreventScroll(node) {
    if (!node) { return; }
    try {
      node.focus({preventScroll: true});
    } catch (err) {
      node.focus();
    }
  }

  function restorePreviewFocus(snapshot) {
    if (!snapshot) { return; }
    var active = document.activeElement;
    // 重建是同步的：只有原预览按钮被移除、焦点回落到 body（或仍停在已
    // 脱离文档的旧节点）时才恢复；若焦点已在别处，不抢。
    if (active && active !== document.body &&
        active !== document.documentElement &&
        active !== snapshot.button && document.contains(active)) {
      return;
    }
    var cards = el['task-list']
      ? el['task-list'].querySelectorAll('.task-card')
      : [];
    for (var i = 0; i < cards.length; i += 1) {
      if (cards[i].getAttribute('data-ref') === snapshot.ref) {
        var button = cards[i].querySelector('.preview-button');
        if (button) {
          focusWithPreventScroll(button);
          return;
        }
        break;
      }
    }
    // 任务已不可预览或已从列表移除：按当前可见页签回到对应面板，避免
    // 焦点掉到 body 后键盘用户失去位置。
    var panel = state.view === 'status' ? el['panel-status'] : el['panel-list'];
    focusWithPreventScroll(panel);
  }

  function renderTasks(tasks, kind, unavailable) {
    if (!el['task-list']) { return; }
    var focusSnapshot = capturePreviewFocus();
    prunePreviews(tasks);
    el['task-list'].replaceChildren();
    if (!Array.isArray(tasks) || tasks.length === 0) {
      el['task-list'].appendChild(makeEmpty(
        kind === 'group'
          ? (unavailable ? '任务已过期或暂不可用。' : '暂无可显示的任务。')
          : '暂无生图任务。发送 /生图 后，这里会显示进度。'
      ));
      restorePreviewFocus(focusSnapshot);
      return;
    }
    tasks.forEach(function (task) {
      el['task-list'].appendChild(buildTaskCard(task));
    });
    restorePreviewFocus(focusSnapshot);
  }

  function renderStats(container, rows) {
    if (!container) { return; }
    container.replaceChildren();
    rows.forEach(function (pair) {
      var item = document.createElement('div');
      var dt = document.createElement('dt');
      var dd = document.createElement('dd');
      dt.textContent = pair[0];
      dd.textContent = pair[1];
      item.appendChild(dt);
      item.appendChild(dd);
      container.appendChild(item);
    });
  }

  function renderService(service, mine, kind) {
    var worker = service.worker_online
      ? '在线' + (service.worker_online_count
        ? '（' + String(service.worker_online_count) + ' 个）'
        : '')
      : '离线';
    var rows = [
      ['工作器', worker],
      ['队列', '等待 ' + String(service.queued || 0) +
        ' / 生成中 ' + String(service.running || 0) +
        ' / 上限 ' + String(service.max_queue_size || 0)],
      ['队列占用', String(service.queue_size || 0) + ' / ' +
        String(service.max_queue_size || 0)],
      ['单并发', service.single_concurrency ? '是' : '否'],
      ['任务超时', String(service.task_timeout_seconds || 0) + ' 秒']
    ];
    renderStats(el['service-stats'], rows);

    if (el['mine-section']) {
      el['mine-section'].hidden = kind !== 'private' || !mine;
    }
    if (el['mine-stats'] && mine && kind === 'private') {
      renderStats(el['mine-stats'], [
        ['等待', String(mine.queued || 0)],
        ['生成中', String(mine.running || 0)],
        ['已完成', String(mine.done || 0)],
        ['审核中', String(mine.reviewing || 0)],
        ['待领取', String(mine.awaiting_claim || 0)],
        ['已驳回', String(mine.rejected || 0)],
        ['失败', String(mine.failed || 0)]
      ]);
    }
  }

  function render(data) {
    var kind = data.kind === 'group' ? 'group' : 'private';
    setScope(kind === 'group'
      ? '当前任务 · 只显示本次受理的消息任务与服务聚合状态；同群成员凭此链接均可查看。'
      : '仅显示你本人可访问的任务与生图服务状态。');
    if (el['list-heading']) {
      el['list-heading'].textContent = kind === 'group' ? '当前任务' : '我的任务';
    }
    if (el['list-summary']) {
      var count = Array.isArray(data.tasks) ? data.tasks.length : 0;
      el['list-summary'].textContent = kind === 'group'
        ? (count ? '本次受理的 1 个任务' : '当前任务不可用')
        : '共 ' + String(count) + ' 条任务';
    }
    renderTasks(data.tasks, kind, Boolean(data.task_unavailable));
    renderService(data.service || {}, data.mine || null, kind);
  }

  function apiGet(path, accept) {
    return fetch(path, {
      method: 'GET',
      headers: {
        'Authorization': 'Bearer ' + state.token,
        'Accept': accept
      },
      cache: 'no-store',
      credentials: 'omit',
      referrerPolicy: 'no-referrer'
    });
  }

  function schedule(delay) {
    clearTimer();
    if (state.stopped || document.hidden) { return; }
    if (state.deadline && Date.now() >= state.deadline) {
      stopExpired();
      return;
    }
    state.timer = window.setTimeout(refresh, delay || POLL_MS);
  }

  function refresh() {
    if (!state.token || state.stopped || state.loading) { return; }
    state.loading = true;
    clearTimer();
    if (el['refresh-button']) { el['refresh-button'].disabled = true; }
    apiGet('./api/view', 'application/json')
      .then(function (response) {
        if (response.status === 401 || response.status === 410) {
          stopExpired();
          return null;
        }
        if (!response.ok) { throw new Error('http'); }
        return response.json();
      })
      .then(function (data) {
        if (!data || state.stopped) { return; }
        if (data.kind !== 'private' && data.kind !== 'group') {
          throw new Error('bad payload');
        }
        state.data = data;
        var expiresIn = Number(data.expires_in);
        if (Number.isFinite(expiresIn)) {
          if (expiresIn <= 0) { stopExpired(); return; }
          state.deadline = Date.now() + expiresIn * 1000;
        }
        hideNotice();
        render(data);
        schedule(POLL_MS);
      })
      .catch(function () {
        if (state.stopped) { return; }
        showNotice('网络连接异常，正在重试…', 'warn');
        schedule(RETRY_MS);
      })
      .then(function () {
        state.loading = false;
        if (el['refresh-button'] && !state.stopped) {
          el['refresh-button'].disabled = false;
        }
      });
  }

  function loadPreview(ref, button, card, hint) {
    button.disabled = true;
    var oldText = button.textContent;
    button.textContent = '加载中…';
    hint.textContent = '';
    apiGet('./api/result/' + encodeURIComponent(String(ref || '')), 'image/*')
      .then(function (response) {
        if (response.status === 401 || response.status === 410) {
          stopExpired();
          return null;
        }
        if (!response.ok) { throw new Error('not ready'); }
        return response.blob();
      })
      .then(function (blob) {
        if (!blob) { return; }
        if (!blob.type || blob.type.indexOf('image/') !== 0) {
          throw new Error('not an image');
        }
        var previous = state.previews[String(ref || '')];
        if (previous) {
          try { URL.revokeObjectURL(previous); } catch (err) { /* ignore */ }
        }
        var url = URL.createObjectURL(blob);
        state.previews[String(ref || '')] = url;
        var preview = card.querySelector('.preview');
        var image = card.querySelector('.preview-image');
        if (!preview || !image) { throw new Error('missing preview node'); }
        image.onload = function () {
          preview.hidden = false;
          hint.hidden = true;
          hint.textContent = '';
          button.textContent = '刷新预览';
          button.disabled = false;
        };
        image.onerror = function () {
          preview.hidden = true;
          hint.hidden = false;
          hint.textContent = '图片加载失败，请稍后重试。';
          button.textContent = oldText;
          button.disabled = false;
        };
        image.src = url;
      })
      .catch(function () {
        hint.hidden = false;
        hint.textContent = '结果暂不可预览（可能审核中、尚未完成或已过期）。';
        button.textContent = oldText;
        button.disabled = false;
      });
  }

  function attachVisibility() {
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) {
        clearTimer();
        return;
      }
      if (!state.stopped) { refresh(); }
    });
    window.addEventListener('pagehide', function () {
      Object.keys(state.previews).forEach(function (key) {
        try { URL.revokeObjectURL(state.previews[key]); } catch (err) { /* ignore */ }
      });
      state.previews = {};
    });
  }

  function init() {
    cacheElements();
    parseLocation();
    syncTabs();
    attachTabs();
    attachVisibility();
    if (el['refresh-button']) {
      el['refresh-button'].addEventListener('click', function () {
        clearTimer();
        refresh();
      });
    }
    if (!state.token) {
      stopMissingToken();
      return;
    }
    if (!TOKEN_RE.test(state.token)) {
      stopExpired();
      return;
    }
    refresh();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
"""


__all__ = [
    "UI_APP_CSS",
    "UI_APP_JS",
    "UI_CSS_PATH",
    "UI_INDEX_HTML",
    "UI_INDEX_PATH",
    "UI_JS_PATH",
    "UI_MAX_GRANTS",
    "UI_RESULT_PREFIX",
    "UI_TOKEN_TTL_SECONDS",
    "UI_VIEW_PATH",
    "UiAckLinks",
    "UiGrant",
    "UiLinkStore",
    "build_ui_view",
]
