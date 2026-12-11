"""状态网页的授权边界、数据投影与 HTTP 路由测试。

这些测试不启动 AstrBot，也不访问外网：只使用临时队列、本地 aiohttp 服务和
合成 PNG，验证私聊/群聊范围隔离、审核门禁、过期/非法 token、静态资源 CSP、
工作器 API 不受影响，以及网页只输出有限的非敏感字段。
"""

from __future__ import annotations

import io
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp import ClientSession

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_comfy_bridge import comfy_bridge_menu as menu  # noqa: E402
from astrbot_plugin_comfy_bridge import comfy_bridge_ui as ui  # noqa: E402
from astrbot_plugin_comfy_bridge.comfy_bridge_queue import (  # noqa: E402
    BridgeTaskQueue,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_server import (  # noqa: E402
    BridgeServer,
)

TOKEN = "0123456789abcdef0123456789abcdef"
WORKER_AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = "https://bot.example.com/comfy-bridge"


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def make_png(width: int = 320, height: int = 200) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "navy").save(buffer, format="PNG")
    return buffer.getvalue()


def buttons_of(keyboard: dict) -> list[dict]:
    return [
        button
        for row in keyboard["content"]["rows"]
        for button in row["buttons"]
    ]


def bearer(grant: ui.UiGrant) -> dict[str, str]:
    return {"Authorization": f"Bearer {grant.token}"}


class UiTokenStoreTests(unittest.TestCase):
    def test_links_use_one_fragment_token_for_both_views(self) -> None:
        store = ui.UiLinkStore(BASE, clock=FakeClock(1_700_000_000.0))
        grant = store.issue_private("qq_official:QQBot", "OPENID-1")
        assert grant is not None
        links = store.build_links(grant)
        assert links is not None
        self.assertIn("/v1/ui/#t=", links.list_url)
        self.assertNotIn("?t=", links.list_url)
        self.assertNotIn("?t=", links.status_url)
        self.assertTrue(links.status_url.endswith("&v=status"))
        token = links.list_url.split("#t=", 1)[1]
        self.assertEqual(len(token), 43)
        self.assertIn(f"#t={token}", links.status_url)
        self.assertEqual(grant.kind, "private")

        keyboard = menu.build_task_ack_keyboard(links)
        buttons = buttons_of(keyboard)
        self.assertEqual(
            [button["render_data"]["label"] for button in buttons],
            ["任务列表", "状态"],
        )
        self.assertEqual(
            [button["action"]["type"] for button in buttons], [0, 0]
        )
        self.assertEqual(buttons[0]["action"]["data"], links.list_url)
        self.assertEqual(buttons[1]["action"]["data"], links.status_url)
        for button in buttons:
            self.assertNotIn("enter", button["action"])

    def test_group_links_bind_one_task_and_private_binds_owner(self) -> None:
        clock = FakeClock(1_700_000_000.0)
        store = ui.UiLinkStore(BASE, clock=clock)
        private = store.issue_private("qq_official:QQBot", "OPENID-1")
        group = store.issue_group(
            "qq_official:QQBot", "OPENID-1", "a" * 32
        )
        assert private is not None and group is not None
        self.assertEqual(private.kind, "private")
        self.assertEqual(private.task_id, "")
        self.assertEqual(group.kind, "group")
        self.assertEqual(group.task_id, "a" * 32)
        self.assertIsNone(
            store.issue_group("qq_official:QQBot", "OPENID-1", "not-a-task")
        )
        self.assertIsNone(store.issue_private("qq_official:QQBot", ""))

    def test_expired_and_evicted_tokens_are_rejected(self) -> None:
        clock = FakeClock(1_700_000_000.0)
        store = ui.UiLinkStore(BASE, ttl_seconds=60, max_entries=2, clock=clock)
        first = store.issue_private("scope", "one")
        assert first is not None
        second = store.issue_private("scope", "two")
        third = store.issue_private("scope", "three")
        assert second is not None and third is not None
        self.assertIsNone(store.authenticate(f"Bearer {first.token}"))
        self.assertIsNotNone(store.authenticate(f"Bearer {second.token}"))
        clock.advance(61)
        self.assertIsNone(store.authenticate(f"Bearer {second.token}"))
        self.assertIsNone(store.authenticate(f"Bearer {third.token}"))
        self.assertIsNone(store.authenticate("Basic abc"))
        self.assertIsNone(store.authenticate("Bearer short"))

    def test_old_keyboard_without_links_stays_command_buttons(self) -> None:
        keyboard = menu.build_task_ack_keyboard()
        buttons = buttons_of(keyboard)
        self.assertEqual(
            [button["action"]["type"] for button in buttons], [2, 2]
        )
        self.assertEqual(
            [button["action"]["data"] for button in buttons],
            [menu.TASK_LIST_COMMAND, menu.STATUS_COMMAND],
        )

    def test_ui_route_allowlist_is_finite(self) -> None:
        allowed = [
            "/v1/ui/",
            "/v1/ui/static/app.css",
            "/v1/ui/static/app.js",
            "/v1/ui/api/view",
            f"/v1/ui/api/result/{'a' * 32}",
            "/v1/ui/api/result/not-a-task",
        ]
        for path in allowed:
            self.assertTrue(ui.UiLinkStore.is_ui_request_path(path), path)
        for path in (
            "/v1/ui",
            "/v1/ui/anything",
            "/v1/status",
        ):
            self.assertFalse(ui.UiLinkStore.is_ui_request_path(path), path)


class UiServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.result_dir = Path(self.tmp.name) / "results"
        self.queue = BridgeTaskQueue(
            max_queue_size=8,
            max_pending_per_user=4,
            max_prompt_chars=200,
            task_timeout_seconds=120,
            lease_seconds=30,
            result_ttl_seconds=3600,
        )
        self.clock = FakeClock(time.time())
        self.store = ui.UiLinkStore(BASE, clock=self.clock)
        self.server = BridgeServer(
            queue=self.queue,
            result_dir=self.result_dir,
            token=TOKEN,
            bind_host="127.0.0.1",
            port=0,
            allow_http_localhost=True,
            max_upload_bytes=2 * 1024 * 1024,
            ui_links=self.store,
        )
        self.port = await self.server.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.session = ClientSession()
        self.png = make_png()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.server.stop()
        await self.queue.close()
        self.tmp.cleanup()

    async def _complete(
        self,
        *,
        user: str = "OPENID-OWNER",
        scope: str = "qq_official:QQBot",
        prompt: str = "SECRET-PROMPT",
        needs_review: bool = False,
    ) -> tuple[str, str]:
        task = await self.queue.enqueue(
            user,
            prompt,
            owner_scope=scope,
            needs_review=needs_review,
            review_umo=(
                "qq_official:FriendMessage:reviewer" if needs_review else ""
            ),
        )
        claim = await self.queue.claim("worker-ui", 0)
        assert claim is not None and claim.task_id == task.task_id
        path = self.result_dir / f"{task.task_id}.png"
        path.write_bytes(self.png)
        await self.queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-ui",
            path,
            len(self.png),
            "image/png",
        )
        return task.task_id, str(path)

    async def _get(self, path: str, headers: dict | None = None):
        return await self.session.get(self.base + path, headers=headers)

    async def _view(self, grant: ui.UiGrant) -> tuple[int, dict]:
        response = await self._get(
            "/v1/ui/api/view", headers=bearer(grant)
        )
        payload = await response.json() if response.content_type == (
            "application/json"
        ) else {}
        return response.status, payload

    async def test_private_and_group_views_are_strictly_scoped(self) -> None:
        owner_task, _ = await self._complete(user="OPENID-OWNER", prompt="SECRET-A")
        other_task, _ = await self._complete(user="OPENID-OTHER", prompt="SECRET-B")
        other_scope_task, _ = await self._complete(
            user="OPENID-OWNER",
            scope="qq_official:DeepSeek",
            prompt="SECRET-C",
        )

        private = self.store.issue_private(
            "qq_official:QQBot", "OPENID-OWNER"
        )
        group = self.store.issue_group(
            "qq_official:QQBot", "OPENID-OWNER", owner_task
        )
        assert private is not None and group is not None

        status, payload = await self._view(private)
        self.assertEqual(status, 200)
        self.assertEqual(payload["kind"], "private")
        self.assertEqual(len(payload["tasks"]), 1)
        self.assertEqual(payload["tasks"][0]["short_id"], owner_task[:8])
        self.assertTrue(payload["tasks"][0]["image_available"])
        self.assertIsNotNone(payload["mine"])
        raw = str(payload)
        self.assertNotIn("SECRET-A", raw)
        self.assertNotIn("SECRET-B", raw)
        self.assertNotIn("SECRET-C", raw)
        self.assertNotIn("OPENID-", raw)
        self.assertNotIn("worker-ui", raw)
        self.assertNotIn(str(self.result_dir), raw)
        self.assertNotIn(other_task, raw)
        self.assertNotIn(other_scope_task, raw)

        status, payload = await self._view(group)
        self.assertEqual(status, 200)
        self.assertEqual(payload["kind"], "group")
        self.assertEqual(len(payload["tasks"]), 1)
        self.assertEqual(payload["tasks"][0]["short_id"], owner_task[:8])
        self.assertIsNone(payload["mine"])
        self.assertFalse(payload["task_unavailable"])
        raw = str(payload)
        self.assertNotIn("SECRET-A", raw)
        self.assertNotIn("OPENID-", raw)
        self.assertNotIn("worker-ui", raw)
        self.assertNotIn(other_task, raw)

        # 结果二进制也严格绑定授权范围，不接受客户端扩大任务范围。
        wrong = await self._get(
            f"/v1/ui/api/result/{other_task}", headers=bearer(private)
        )
        self.assertEqual(wrong.status, 404)
        wrong_group = await self._get(
            f"/v1/ui/api/result/{other_task}", headers=bearer(group)
        )
        self.assertEqual(wrong_group.status, 404)
        own = await self._get(
            f"/v1/ui/api/result/{owner_task}", headers=bearer(private)
        )
        self.assertEqual(own.status, 200)
        self.assertEqual(own.content_type, "image/png")
        self.assertNotIn("Content-Disposition", own.headers)
        self.assertIn("no-store", own.headers["Cache-Control"])
        body = await own.read()
        self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertNotEqual(body, self.png)

    async def test_review_pending_and_rejected_results_are_never_served(self) -> None:
        pending_task, _ = await self._complete(
            user="OPENID-OWNER", prompt="SECRET-PENDING", needs_review=True
        )
        await self.queue.finish_review_notice(pending_task)
        grant = self.store.issue_group(
            "qq_official:QQBot", "OPENID-OWNER", pending_task
        )
        assert grant is not None

        status, payload = await self._view(grant)
        self.assertEqual(status, 200)
        self.assertEqual(payload["tasks"][0]["status"], "done")
        self.assertEqual(payload["tasks"][0]["state"], "审核中")
        self.assertFalse(payload["tasks"][0]["image_available"])
        self.assertIn("审核中", payload["tasks"][0]["image_hint"])
        blocked = await self._get(
            f"/v1/ui/api/result/{pending_task}", headers=bearer(grant)
        )
        self.assertEqual(blocked.status, 404)

        decision = await self.queue.decide_review(
            pending_task, "approve", reviewer_id="reviewer"
        )
        self.assertTrue(decision.changed)
        status, payload = await self._view(grant)
        self.assertEqual(status, 200)
        self.assertTrue(payload["tasks"][0]["image_available"])
        approved = await self._get(
            f"/v1/ui/api/result/{pending_task}", headers=bearer(grant)
        )
        self.assertEqual(approved.status, 200)

        rejected_task, _ = await self._complete(
            user="OPENID-OWNER", prompt="SECRET-REJECTED", needs_review=True
        )
        await self.queue.finish_review_notice(rejected_task)
        rejected_grant = self.store.issue_group(
            "qq_official:QQBot", "OPENID-OWNER", rejected_task
        )
        assert rejected_grant is not None
        rejected = await self.queue.decide_review(
            rejected_task, "reject", reviewer_id="reviewer"
        )
        self.assertTrue(rejected.changed)
        status, payload = await self._view(rejected_grant)
        self.assertEqual(status, 200)
        self.assertEqual(payload["tasks"][0]["state"], "已驳回")
        self.assertFalse(payload["tasks"][0]["image_available"])
        blocked_rejected = await self._get(
            f"/v1/ui/api/result/{rejected_task}",
            headers=bearer(rejected_grant),
        )
        self.assertEqual(blocked_rejected.status, 404)

    async def test_not_completed_result_is_unavailable_but_view_works(self) -> None:
        task = await self.queue.enqueue(
            "OPENID-OWNER",
            "SECRET-RUNNING",
            owner_scope="qq_official:QQBot",
        )
        grant = self.store.issue_private(
            "qq_official:QQBot", "OPENID-OWNER"
        )
        assert grant is not None
        status, payload = await self._view(grant)
        self.assertEqual(status, 200)
        self.assertEqual(payload["tasks"][0]["state"], "排队中（全局第 1 位）")
        self.assertFalse(payload["tasks"][0]["image_available"])
        self.assertIn("尚未完成", payload["tasks"][0]["image_hint"])
        blocked = await self._get(
            f"/v1/ui/api/result/{task.task_id}", headers=bearer(grant)
        )
        self.assertEqual(blocked.status, 404)

    async def test_invalid_expired_and_worker_tokens_are_separate(self) -> None:
        private = self.store.issue_private(
            "qq_official:QQBot", "OPENID-OWNER"
        )
        assert private is not None

        no_auth = await self._get("/v1/ui/api/view")
        self.assertEqual(no_auth.status, 401)
        self.assertIn("Bearer", no_auth.headers.get("WWW-Authenticate", ""))

        invalid = await self._get(
            "/v1/ui/api/view",
            headers={"Authorization": "Bearer " + "x" * 43},
        )
        self.assertEqual(invalid.status, 401)

        worker_on_ui = await self._get(
            "/v1/ui/api/view", headers=WORKER_AUTH
        )
        self.assertEqual(worker_on_ui.status, 401)

        ui_on_worker = await self._get(
            "/v1/status", headers=bearer(private)
        )
        self.assertEqual(ui_on_worker.status, 401)
        ui_claim = await self.session.post(
            self.base + "/v1/worker/claim",
            json={"worker_id": "bad-ui-token", "wait_seconds": 0},
            headers=bearer(private),
        )
        self.assertEqual(ui_claim.status, 401)

        self.clock.advance(1801)
        expired = await self._get(
            "/v1/ui/api/view", headers=bearer(private)
        )
        self.assertEqual(expired.status, 401)
        expired_result = await self._get(
            f"/v1/ui/api/result/{'a' * 32}", headers=bearer(private)
        )
        self.assertEqual(expired_result.status, 401)
        self.assertIn("no-store", expired.headers["Cache-Control"])

    async def test_shell_assets_csp_and_relative_urls(self) -> None:
        shell = await self._get("/v1/ui/")
        self.assertEqual(shell.status, 200)
        self.assertIn("text/html", shell.content_type)
        self.assertIn("no-store", shell.headers["Cache-Control"])
        csp = shell.headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("style-src 'self'", csp)
        self.assertIn("img-src 'self' blob:", csp)
        self.assertNotIn("unsafe-inline", csp)
        html = await shell.text()
        self.assertIn('./static/app.css', html)
        self.assertIn('./static/app.js', html)
        self.assertNotIn("OPENID-", html)
        self.assertNotIn("SECRET-", html)

        css = await self._get("/v1/ui/static/app.css")
        self.assertEqual(css.status, 200)
        self.assertIn("text/css", css.content_type)
        self.assertIn("no-store", css.headers["Cache-Control"])
        js = await self._get("/v1/ui/static/app.js")
        self.assertEqual(js.status, 200)
        self.assertIn("javascript", js.content_type)
        source = await js.text()
        for needle in (
            "sessionStorage",
            "history.replaceState",
            "visibilitychange",
            "Authorization",
            "URL.createObjectURL",
            "setTimeout",
            "'./api/view'",
            "当前任务",
        ):
            self.assertIn(needle, source)
        self.assertNotIn("innerHTML", source)
        self.assertNotIn("unsafe-inline", csp)

    async def test_ui_routes_are_limited_and_disabled_when_not_configured(self) -> None:
        # 不在 allowlist 的 /v1/ui 子路径没有路由；带工作器 bearer 时由路由层
        # 返回 404，不会被 UI token 绕过，也不会变成某个工作器 API。结果路由的
        # 非法任务编号由 UI handler 在鉴权后统一 404。
        for path in (
            "/v1/ui/anything",
            "/v1/ui/api/unknown",
        ):
            response = await self._get(path, headers=WORKER_AUTH)
            self.assertEqual(response.status, 404, path)
        grant = self.store.issue_private("scope", "OPENID-1")
        assert grant is not None
        bad_result = await self._get(
            "/v1/ui/api/result/not-a-task", headers=bearer(grant)
        )
        self.assertEqual(bad_result.status, 404)

        disabled_dir = Path(self.tmp.name) / "disabled-results"
        disabled_server = BridgeServer(
            queue=self.queue,
            result_dir=disabled_dir,
            token=TOKEN,
            bind_host="127.0.0.1",
            port=0,
            allow_http_localhost=True,
            max_upload_bytes=1024 * 1024,
        )
        port = await disabled_server.start()
        try:
            async with ClientSession() as session:
                shell = await session.get(
                    f"http://127.0.0.1:{port}/v1/ui/"
                )
                self.assertEqual(shell.status, 404)
                view = await session.get(
                    f"http://127.0.0.1:{port}/v1/ui/api/view"
                )
                self.assertEqual(view.status, 404)
                result = await session.get(
                    f"http://127.0.0.1:{port}/v1/ui/api/result/{'a' * 32}"
                )
                self.assertEqual(result.status, 404)
        finally:
            await disabled_server.stop()


class UiViewProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = BridgeTaskQueue(
            max_queue_size=4,
            max_pending_per_user=2,
            max_prompt_chars=200,
            task_timeout_seconds=120,
            lease_seconds=30,
        )

    async def asyncTearDown(self) -> None:
        await self.queue.close()
        self.tmp.cleanup()

    async def test_private_view_has_no_prompt_or_identity_fields(self) -> None:
        await self.queue.enqueue(
            "OPENID-OWNER",
            "SECRET-MUST-NOT-LEAK",
            owner_scope="qq_official:QQBot",
        )
        grant = ui.UiGrant(
            token="t" * 43,
            kind="private",
            owner_scope="qq_official:QQBot",
            sender_id="OPENID-OWNER",
            task_id="",
            expires_at=1_700_001_800.0,
        )
        payload = await ui.build_ui_view(
            self.queue, grant, now=1_700_000_000.0
        )
        self.assertEqual(payload["expires_in"], 1800)
        self.assertEqual(len(payload["tasks"]), 1)
        raw = str(payload)
        self.assertNotIn("SECRET-MUST-NOT-LEAK", raw)
        self.assertNotIn("OPENID-OWNER", raw)
        self.assertNotIn("prompt", raw)
        self.assertNotIn("negative", raw)
        self.assertNotIn("error", raw)
        self.assertNotIn("result_path", raw)
        self.assertEqual(payload["tasks"][0]["state"], "排队中（全局第 1 位）")


__all__ = []
