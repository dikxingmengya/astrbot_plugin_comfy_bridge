from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import ClientSession

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_comfy_bridge.comfy_bridge_queue import (  # noqa: E402
    CAPABILITY_ANIME_PRESETS_V1,
    CAPABILITY_ASSET_HISTORY_V1,
    GENERATION_MODEL_ANIMAGINE_V31,
    GENERATION_MODEL_ANIMAGINE_V4,
    GENERATION_PROFILE_FAST_HANDS,
    GENERATION_PROFILE_HD_HANDS,
    MAX_PROGRESS_MAX,
    MAX_PROGRESS_NODE_CHARS,
    BridgeTaskQueue,
    Generation,
    SamplingProgress,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_review import (  # noqa: E402
    DesktopReviewService,
    ReviewDelivery,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_server import (  # noqa: E402
    REVIEW_DECISION_PATH,
    REVIEW_IMAGE_PATH,
    REVIEW_PENDING_PATH,
    BridgeServer,
)

TOKEN = "0123456789abcdef0123456789abcdef"
REVIEW_KEY = "review_0123456789abcdefghijklmnopqrstuvwxyz"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
REVIEW_AUTH = {"Authorization": f"Bearer {REVIEW_KEY}"}
PNG = b"\x89PNG\r\n\x1a\n" + b"test-image-payload"


class ServerAuthAndBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.result_dir = Path(self.tmp.name) / "results"
        self.queue = BridgeTaskQueue(
            max_queue_size=2,
            max_pending_per_user=1,
            max_prompt_chars=50,
            task_timeout_seconds=60,
            lease_seconds=20,
        )
        self.server = BridgeServer(
            queue=self.queue,
            result_dir=self.result_dir,
            token=TOKEN,
            bind_host="127.0.0.1",
            port=0,
            allow_http_localhost=True,
            max_upload_bytes=64 * 1024,
        )
        self.port = await self.server.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.server.stop()
        await self.queue.close()
        self.tmp.cleanup()

    async def _post(self, path: str, **kwargs):
        return await self.session.post(self.base + path, **kwargs)

    async def _claim(self) -> dict:
        response = await self._post(
            "/v1/worker/claim",
            json={"worker_id": "worker-test", "wait_seconds": 0},
            headers=AUTH,
        )
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def _heartbeat(self, payload: dict):
        return await self._post(
            "/v1/worker/heartbeat", json=payload, headers=AUTH
        )

    async def test_health_is_public_but_status_requires_token(self) -> None:
        health = await self.session.get(self.base + "/v1/health")
        self.assertEqual(health.status, 200)
        payload = await health.json()
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["tls"])

        unauth = await self.session.get(self.base + "/v1/status")
        self.assertEqual(unauth.status, 401)
        self.assertEqual((await unauth.json())["error"], "unauthorized")

        wrong = await self.session.get(
            self.base + "/v1/status",
            headers={"Authorization": "Bearer " + "x" * 32},
        )
        self.assertEqual(wrong.status, 401)

        authed = await self.session.get(self.base + "/v1/status", headers=AUTH)
        self.assertEqual(authed.status, 200)
        body = await authed.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["status"]["single_concurrency"])

    async def test_claim_complete_and_duplicate_upload(self) -> None:
        submit = await self.queue.enqueue("10001", "cat")
        self.assertIsNotNone(submit)
        task = await self._claim()
        self.assertEqual(task["task_id"], submit.task_id)
        self.assertEqual(task["prompt"], "cat")
        lease = task["lease_id"]

        headers = {
            **AUTH,
            "X-Lease-Id": lease,
            "X-Worker-Id": "worker-test",
            "X-Generation-Seed": "0",
            "X-Preset-Positive": "quality",
            "X-Preset-Negative": "blurry",
            "Content-Type": "image/png",
        }
        response = await self._post(
            f"/v1/tasks/{task['task_id']}/result", data=PNG, headers=headers
        )
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertFalse(body["duplicate"])
        self.assertEqual(body["bytes"], len(PNG))

        headers["X-Generation-Seed"] = "8"
        duplicate = await self._post(
            f"/v1/tasks/{task['task_id']}/result", data=PNG, headers=headers
        )
        self.assertEqual(duplicate.status, 200, await duplicate.text())
        self.assertTrue((await duplicate.json())["duplicate"])

        status = await self.queue.wait_result(task["task_id"], 0)
        self.assertEqual(status.status, "done")
        self.assertEqual(status.rendered_seed, 0)
        self.assertEqual(status.preset_tags, ("quality", "blurry"))
        self.assertTrue(status.result_path)
        self.assertTrue(Path(status.result_path).exists())
        # 幂等重传在预检阶段就被识别，不应再写第二份结果或遗留 .part。
        self.assertEqual(len(list(self.result_dir.glob("*"))), 1)

    async def test_heartbeat_without_progress_is_fully_backward_compatible(
        self,
    ) -> None:
        await self.queue.enqueue("10001", "cat")
        task = await self._claim()

        plain = await self._heartbeat({"worker_id": "worker-test"})
        self.assertEqual(plain.status, 200, await plain.text())
        plain_body = await plain.json()
        self.assertTrue(plain_body["heartbeat"]["ok"])
        self.assertIsNone(plain_body["heartbeat"]["lease_expires_in"])
        self.assertNotIn("progress", plain_body["heartbeat"])
        self.assertNotIn("progress_accepted", plain_body["heartbeat"])

        renewed = await self._heartbeat(
            {
                "worker_id": "worker-test",
                "task_id": task["task_id"],
                "lease_id": task["lease_id"],
            }
        )
        self.assertEqual(renewed.status, 200, await renewed.text())
        heartbeat = (await renewed.json())["heartbeat"]
        self.assertTrue(heartbeat["ok"])
        self.assertGreater(heartbeat["lease_expires_in"], 0)
        self.assertNotIn("progress", heartbeat)
        self.assertNotIn("progress_accepted", heartbeat)

    async def test_heartbeat_accepts_progress_and_ignores_node_regression(
        self,
    ) -> None:
        await self.queue.enqueue("10001", "cat")
        task = await self._claim()
        base = {
            "worker_id": "worker-test",
            "task_id": task["task_id"],
            "lease_id": task["lease_id"],
        }

        accepted = await self._heartbeat(
            {**base, "progress": {"value": 5, "max": 10, "node": " 3 "}}
        )
        self.assertEqual(accepted.status, 200, await accepted.text())
        heartbeat = (await accepted.json())["heartbeat"]
        self.assertTrue(heartbeat["progress_accepted"])
        self.assertEqual(
            heartbeat["progress"], {"value": 5, "max": 10, "node": "3"}
        )
        view = (await self.queue.list_user_tasks("10001"))[0]
        self.assertEqual(view.progress, SamplingProgress(5, 10, "3"))

        late = await self._heartbeat(
            {**base, "progress": {"value": 2, "max": 10, "node": "3"}}
        )
        self.assertEqual(late.status, 200, await late.text())
        heartbeat = (await late.json())["heartbeat"]
        self.assertTrue(heartbeat["ok"])
        self.assertFalse(heartbeat["progress_accepted"])
        self.assertEqual(heartbeat["progress_reason"], "stale_progress")
        view = (await self.queue.list_user_tasks("10001"))[0]
        self.assertEqual(view.progress, SamplingProgress(5, 10, "3"))

        switched = await self._heartbeat(
            {**base, "progress": {"value": 1, "max": 4, "node": "9"}}
        )
        heartbeat = (await switched.json())["heartbeat"]
        self.assertTrue(heartbeat["progress_accepted"])
        self.assertEqual(
            heartbeat["progress"], {"value": 1, "max": 4, "node": "9"}
        )

    async def test_heartbeat_invalid_progress_returns_friendly_400(self) -> None:
        await self.queue.enqueue("10001", "cat")
        task = await self._claim()
        base = {
            "worker_id": "worker-test",
            "task_id": task["task_id"],
            "lease_id": task["lease_id"],
        }
        invalid_progress = [
            [],
            "progress",
            {},
            {"value": 1, "max": 10},
            {"value": True, "max": 10, "node": "3"},
            {"value": 1.0, "max": 10, "node": "3"},
            {"value": -1, "max": 10, "node": "3"},
            {"value": 11, "max": 10, "node": "3"},
            {"value": 1, "max": 0, "node": "3"},
            {"value": 1, "max": MAX_PROGRESS_MAX + 1, "node": "3"},
            {"value": 1, "max": 10, "node": 3},
            {"value": 1, "max": 10, "node": ""},
            {
                "value": 1,
                "max": 10,
                "node": "n" * (MAX_PROGRESS_NODE_CHARS + 1),
            },
        ]
        for progress in invalid_progress:
            with self.subTest(progress=progress):
                response = await self._heartbeat(
                    {**base, "progress": progress}
                )
                self.assertEqual(response.status, 400, await response.text())
                body = await response.json()
                self.assertEqual(body["error"], "invalid_task")
                self.assertIn("progress", body["detail"])
                await response.release()

        # 非法的 progress 不应写入任何值；随后正常心跳仍可续租。
        task_state = self.queue._tasks[task["task_id"]]
        self.assertIsNone(task_state.progress_value)
        still_ok = await self._heartbeat(base)
        self.assertEqual(still_ok.status, 200, await still_ok.text())
        self.assertTrue((await still_ok.json())["heartbeat"]["ok"])

    async def test_heartbeat_progress_requires_identity_and_cannot_forge(
        self,
    ) -> None:
        await self.queue.enqueue("10001", "first")
        await self.queue.enqueue("10002", "second")
        task = await self._claim()
        base = {
            "worker_id": "worker-test",
            "task_id": task["task_id"],
            "lease_id": task["lease_id"],
        }

        no_task = await self._heartbeat(
            {"worker_id": "worker-test", "progress": {"value": 1, "max": 2, "node": "3"}}
        )
        self.assertEqual(no_task.status, 400, await no_task.text())
        self.assertIn("progress requires", (await no_task.json())["detail"])

        queued_id = next(
            item.task_id
            for item in self.queue._tasks.values()
            if item.status == "queued"
        )
        forged = await self._heartbeat(
            {
                "worker_id": "worker-test",
                "task_id": queued_id,
                "lease_id": task["lease_id"],
                "progress": {"value": 1, "max": 2, "node": "3"},
            }
        )
        self.assertEqual(forged.status, 200, await forged.text())
        forged_heartbeat = (await forged.json())["heartbeat"]
        self.assertFalse(forged_heartbeat["ok"])
        self.assertFalse(forged_heartbeat["progress_accepted"])
        self.assertIsNone(self.queue._tasks[queued_id].progress_value)

        wrong_lease = await self._heartbeat(
            {**base, "lease_id": "not-the-right-lease",
             "progress": {"value": 1, "max": 2, "node": "3"}}
        )
        wrong_heartbeat = (await wrong_lease.json())["heartbeat"]
        self.assertFalse(wrong_heartbeat["ok"])
        self.assertFalse(wrong_heartbeat["progress_accepted"])
        self.assertIsNone(self.queue._tasks[task["task_id"]].progress_value)

        accepted = await self._heartbeat(
            {**base, "progress": {"value": 1, "max": 2, "node": "3"}}
        )
        self.assertTrue((await accepted.json())["heartbeat"]["progress_accepted"])

        # 任务完成后，旧租约迟到的进度只返回 done，不能复活进度。
        headers = {
            **AUTH,
            "X-Lease-Id": task["lease_id"],
            "X-Worker-Id": "worker-test",
            "Content-Type": "image/png",
        }
        uploaded = await self._post(
            f"/v1/tasks/{task['task_id']}/result", data=PNG, headers=headers
        )
        self.assertEqual(uploaded.status, 200, await uploaded.text())
        late = await self._heartbeat(
            {**base, "progress": {"value": 2, "max": 2, "node": "3"}}
        )
        late_heartbeat = (await late.json())["heartbeat"]
        self.assertFalse(late_heartbeat["ok"])
        self.assertEqual(late_heartbeat["reason"], "done")
        self.assertFalse(late_heartbeat["progress_accepted"])
        self.assertIsNone(self.queue._tasks[task["task_id"]].progress_value)

    async def test_concurrent_duplicate_uploads_do_not_leak_files(self) -> None:
        await self.queue.enqueue("10001", "cat")
        task = await self._claim()
        headers = {
            **AUTH,
            "X-Lease-Id": task["lease_id"],
            "X-Worker-Id": "worker-test",
            "Content-Type": "image/png",
        }
        first = await self._post(
            f"/v1/tasks/{task['task_id']}/result", data=PNG, headers=headers
        )
        self.assertEqual(first.status, 200, await first.text())
        await first.release()

        async def duplicate_upload() -> None:
            response = await self._post(
                f"/v1/tasks/{task['task_id']}/result", data=PNG, headers=headers
            )
            self.assertEqual(response.status, 200, await response.text())
            self.assertTrue((await response.json())["duplicate"])
            await response.release()

        await asyncio.gather(*(duplicate_upload() for _ in range(3)))
        self.assertEqual(len(list(self.result_dir.glob("*"))), 1)

    async def test_stale_lease_and_wrong_media_are_rejected(self) -> None:
        await self.queue.enqueue("10001", "cat")
        task = await self._claim()
        stale_headers = {
            **AUTH,
            "X-Lease-Id": "not-the-right-lease",
            "X-Worker-Id": "worker-test",
            "Content-Type": "image/png",
        }
        stale = await self._post(
            f"/v1/tasks/{task['task_id']}/result",
            data=PNG,
            headers=stale_headers,
        )
        self.assertEqual(stale.status, 409, await stale.text())
        self.assertEqual((await stale.json())["error"], "stale_lease")
        # 租约预检在读取/落盘之前完成；迟到上传不能留下任何临时文件。
        self.assertEqual(list(self.result_dir.glob("*")), [])

        headers = {
            **AUTH,
            "X-Lease-Id": task["lease_id"],
            "X-Worker-Id": "worker-test",
            "Content-Type": "image/png",
        }
        wrong_media = await self._post(
            f"/v1/tasks/{task['task_id']}/result",
            data=b"<html>nope</html>",
            headers=headers,
        )
        self.assertEqual(wrong_media.status, 415)

        mismatch = await self._post(
            f"/v1/tasks/{task['task_id']}/result",
            data=PNG,
            headers={**headers, "Content-Type": "image/jpeg"},
        )
        self.assertEqual(mismatch.status, 415)

    async def test_upload_size_limit(self) -> None:
        await self.queue.enqueue("10001", "cat")
        task = await self._claim()
        oversized = PNG + b"x" * (64 * 1024)
        response = await self._post(
            f"/v1/tasks/{task['task_id']}/result",
            data=oversized,
            headers={
                **AUTH,
                "X-Lease-Id": task["lease_id"],
                "X-Worker-Id": "worker-test",
                "Content-Type": "image/png",
            },
        )
        self.assertEqual(response.status, 413, await response.text())
        self.assertEqual((await response.json())["error"], "result_too_large")

    async def test_chunked_upload_is_bounded_and_leaves_no_partial_file(self) -> None:
        await self.queue.enqueue("10001", "cat")
        task = await self._claim()

        async def oversized_chunks():
            yield PNG
            for _ in range(40):
                yield b"x" * 4096

        response = await self._post(
            f"/v1/tasks/{task['task_id']}/result",
            data=oversized_chunks(),
            headers={
                **AUTH,
                "X-Lease-Id": task["lease_id"],
                "X-Worker-Id": "worker-test",
                "Content-Type": "image/png",
            },
        )
        self.assertEqual(response.status, 413, await response.text())
        self.assertEqual((await response.json())["error"], "result_too_large")
        self.assertEqual(list(self.result_dir.glob("*")), [])

    async def test_stop_removes_partial_upload_files(self) -> None:
        partial = self.result_dir / f"{'a' * 32}-deadbeef.part"
        partial.write_bytes(b"partial upload")
        await self.server.stop()
        self.assertFalse(partial.exists())

    async def test_failure_report_and_validation(self) -> None:
        await self.queue.enqueue("10001", "cat")
        task = await self._claim()
        missing = await self._post(
            f"/v1/tasks/{task['task_id']}/fail",
            json={"lease_id": task["lease_id"], "worker_id": "worker-test"},
            headers=AUTH,
        )
        self.assertEqual(missing.status, 400)

        failed = await self._post(
            f"/v1/tasks/{task['task_id']}/fail",
            json={
                "lease_id": task["lease_id"],
                "worker_id": "worker-test",
                "error": "CUDA out of memory\n" * 100,
            },
            headers=AUTH,
        )
        self.assertEqual(failed.status, 200, await failed.text())
        snapshot = await self.queue.wait_result(task["task_id"], 0)
        self.assertEqual(snapshot.status, "failed")
        self.assertLessEqual(len(snapshot.error), 500)

    async def test_plain_http_requires_loopback_and_explicit_opt_in(self) -> None:
        secure = BridgeServer(
            queue=self.queue,
            result_dir=self.result_dir,
            token=TOKEN,
            bind_host="127.0.0.1",
            port=0,
            allow_http_localhost=False,
        )
        with self.assertRaises(ValueError):
            await secure.start()

        remote = BridgeServer(
            queue=self.queue,
            result_dir=self.result_dir,
            token=TOKEN,
            bind_host="0.0.0.0",
            port=0,
            allow_http_localhost=True,
        )
        with self.assertRaises(ValueError):
            await remote.start()

    async def _claim_with(self, worker_id: str, capabilities=None):
        payload: dict[str, object] = {
            "worker_id": worker_id,
            "wait_seconds": 0,
        }
        if capabilities is not None:
            payload["capabilities"] = capabilities
        return await self._post(
            "/v1/worker/claim", json=payload, headers=AUTH
        )

    async def test_structured_claim_requires_capability_and_keeps_fifo(
        self,
    ) -> None:
        structured = await self.queue.enqueue(
            "10001",
            "structured 少女",
            Generation(
                model=GENERATION_MODEL_ANIMAGINE_V4,
                profile=GENERATION_PROFILE_FAST_HANDS,
                negative="模糊",
                system_prompt=True,
            ),
        )
        traditional = await self.queue.enqueue("10002", "traditional 猫")

        # 无 capabilities 的老客户端面对新版队首返回 204，不能跳过队首。
        legacy = await self._claim_with("legacy-worker")
        self.assertEqual(legacy.status, 204, await legacy.text())
        self.assertEqual(
            self.queue._tasks[structured.task_id].status, "queued"
        )
        unknown = await self._claim_with(
            "legacy-worker", ["some_other_capability"]
        )
        self.assertEqual(unknown.status, 204, await unknown.text())

        capable = await self._claim_with(
            "new-worker", [CAPABILITY_ANIME_PRESETS_V1, "future_capability"]
        )
        self.assertEqual(capable.status, 200, await capable.text())
        body = await capable.json()
        self.assertEqual(body["task_id"], structured.task_id)
        self.assertEqual(body["prompt"], "structured 少女")
        self.assertEqual(
            body["generation"],
            {
                "model": GENERATION_MODEL_ANIMAGINE_V4,
                "profile": GENERATION_PROFILE_FAST_HANDS,
                "negative": "模糊",
                "system_prompt": True,
            },
        )

        path = self.result_dir / "structured.png"
        path.write_bytes(PNG)
        await self.queue.complete(
            body["task_id"],
            body["lease_id"],
            "new-worker",
            path,
            len(PNG),
            "image/png",
        )

        # 队首结构化任务完成后，老客户端才能领后面的传统任务。
        later = await self._claim_with("legacy-worker")
        self.assertEqual(later.status, 200, await later.text())
        later_body = await later.json()
        self.assertEqual(later_body["task_id"], traditional.task_id)
        self.assertEqual(later_body["prompt"], "traditional 猫")
        self.assertNotIn("generation", later_body)

    async def test_structured_claim_wire_values_and_raw_negative(self) -> None:
        submitted = await self.queue.enqueue(
            "10001",
            "blue-haired 少女",
            Generation(
                model=GENERATION_MODEL_ANIMAGINE_V31,
                profile=GENERATION_PROFILE_HD_HANDS,
                negative="模糊, 低质量 - 多余手指",
                system_prompt=False,
            ),
        )
        response = await self._claim_with(
            "new-worker", [CAPABILITY_ANIME_PRESETS_V1]
        )
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual(body["task_id"], submitted.task_id)
        self.assertEqual(body["prompt"], "blue-haired 少女")
        self.assertEqual(
            body["generation"],
            {
                "model": GENERATION_MODEL_ANIMAGINE_V31,
                "profile": GENERATION_PROFILE_HD_HANDS,
                "negative": "模糊, 低质量 - 多余手指",
                "system_prompt": False,
            },
        )
        # 服务端只存原文与 bool，不能把系统词拼进 prompt/negative。
        self.assertNotIn("masterpiece", body["prompt"])
        self.assertNotIn("masterpiece", body["generation"]["negative"])

    async def test_traditional_claim_has_no_generation_for_new_worker(self) -> None:
        submitted = await self.queue.enqueue("10001", "cat")
        response = await self._claim_with(
            "new-worker", [CAPABILITY_ANIME_PRESETS_V1]
        )
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual(body["task_id"], submitted.task_id)
        self.assertEqual(body["prompt"], "cat")
        self.assertNotIn("generation", body)
        self.assertNotIn("requester", body)

    async def test_claim_requester_for_asset_history_capability(self) -> None:
        submitted = await self.queue.enqueue(
            "10001", "cat", requester_name="小明"
        )
        response = await self._claim_with(
            "asset-worker", [CAPABILITY_ASSET_HISTORY_V1]
        )
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual(body["task_id"], submitted.task_id)
        self.assertEqual(body["requester"], {"id": "10001", "name": "小明"})

        # 状态查询是全局视图，不能出现生成人名称。
        status = await self.session.get(self.base + "/v1/status", headers=AUTH)
        self.assertEqual(status.status, 200)
        self.assertNotIn("小明", await status.text())

    async def test_claim_requester_absent_without_asset_history(self) -> None:
        await self.queue.enqueue("10001", "cat", requester_name="小明")
        response = await self._claim_with(
            "legacy-worker", [CAPABILITY_ANIME_PRESETS_V1]
        )
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertNotIn("requester", body)

    async def test_claim_requester_name_null_when_platform_has_none(self) -> None:
        await self.queue.enqueue("10001", "cat")
        response = await self._claim_with(
            "asset-worker", [CAPABILITY_ASSET_HISTORY_V1]
        )
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual(body["requester"], {"id": "10001", "name": None})

    async def test_claim_capabilities_validation_returns_400(self) -> None:
        invalid = [
            "anime_presets_v1",
            {},
            [1],
            [""],
            [" anime_presets_v1"],
            ["line\nbreak"],
            ["x" * 65],
            ["unknown"] * 17,
        ]
        for capabilities in invalid:
            with self.subTest(capabilities=capabilities):
                response = await self._claim_with(
                    "worker-test", capabilities
                )
                self.assertEqual(response.status, 400, await response.text())
                body = await response.json()
                self.assertEqual(body["error"], "invalid_task")
                self.assertIn("capabilities", body["detail"])
                await response.release()


class _ReviewContext:
    def __init__(self) -> None:
        self.messages: list[tuple[str, object]] = []

    async def send_message(self, umo: str, chain: object) -> bool:
        self.messages.append((umo, chain))
        return True


class _ReviewPlugin:
    """桌面审核服务需要的最小插件钩子；投递只记录，不触网。"""

    def __init__(self, queue: BridgeTaskQueue) -> None:
        self._queue = queue
        self._delivery_targets: dict[str, object] = {}
        self._delivery_senders: dict[str, str] = {}
        self._review_flow = ReviewDelivery(self)
        self.context = _ReviewContext()
        self.scheduled: list[tuple[str, object, str]] = []
        self.sent: list[tuple[object, object]] = []

    def _schedule_review_delivery(
        self, task_id: str, target: object, sender_id: str
    ) -> None:
        self.scheduled.append((task_id, target, sender_id))

    def _forget_delivery_target(self, task_id: str) -> None:
        self._delivery_targets.pop(task_id, None)
        self._delivery_senders.pop(task_id, None)

    async def _send_chain(self, target: object, chain: object) -> bool:
        self.sent.append((target, chain))
        return True


class ServerDesktopReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.result_dir = Path(self.tmp.name) / "results"
        self.queue = BridgeTaskQueue(
            max_queue_size=4,
            max_pending_per_user=2,
            max_prompt_chars=80,
            task_timeout_seconds=60,
            lease_seconds=20,
            result_ttl_seconds=3600,
        )
        self.plugin = _ReviewPlugin(self.queue)
        self.service = DesktopReviewService(self.plugin)
        self.server = BridgeServer(
            queue=self.queue,
            result_dir=self.result_dir,
            token=TOKEN,
            bind_host="127.0.0.1",
            port=0,
            allow_http_localhost=True,
            max_upload_bytes=64 * 1024,
            review_enabled=True,
            review_key=REVIEW_KEY,
            review_service=self.service,
        )
        self.port = await self.server.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.server.stop()
        await self.queue.close()
        self.tmp.cleanup()

    async def _make_pending(
        self,
        *,
        prompt: str = "非常私密的提示词",
        origin_umo: str = "umo-origin",
        requester_name: str | None = None,
        chat_type: str = "",
        group_id: str = "",
        group_name: str = "",
    ) -> tuple[str, Path]:
        submit = await self.queue.enqueue(
            "10001",
            prompt,
            requester_name=requester_name,
            needs_review=True,
            origin_umo=origin_umo,
            origin_platform="qq_official",
            chat_type=chat_type,
            group_id=group_id,
            group_name=group_name,
        )
        claim = await self.queue.claim("worker-test", 0)
        assert claim is not None
        path = Path(self.tmp.name) / f"{submit.task_id}.png"
        path.write_bytes(PNG)
        await self.queue.complete(
            submit.task_id,
            claim.lease_id,
            "worker-test",
            path,
            len(PNG),
            "image/png",
        )
        await self.queue.mark_review_notice_sent(submit.task_id)
        await self.queue.finish_review_notice(submit.task_id)
        self.plugin._delivery_targets[submit.task_id] = object()
        self.plugin._delivery_senders[submit.task_id] = "10001"
        return submit.task_id, path

    async def _get(self, path: str, headers: dict[str, str]):
        return await self.session.get(self.base + path, headers=headers)

    async def _post_json(self, path: str, payload, headers: dict[str, str]):
        return await self.session.post(
            self.base + path, json=payload, headers=headers
        )

    async def test_review_api_requires_independent_review_key(self) -> None:
        task_id, _ = await self._make_pending()

        # 即使误把审核密钥配成工作器 bearer，构造时也会清空，不能成为凭证。
        collision = BridgeServer(
            queue=self.queue,
            result_dir=self.result_dir,
            token=TOKEN,
            bind_host="127.0.0.1",
            port=0,
            allow_http_localhost=True,
            review_enabled=True,
            review_key=TOKEN,
            review_service=self.service,
        )
        self.assertEqual(collision.review_key, "")
        self.assertTrue(collision.review_key_error)

        # 工作器 bearer 不能成为审核凭证；审核密钥也不能访问工作器 API。
        worker = await self._get(REVIEW_PENDING_PATH, AUTH)
        self.assertEqual(worker.status, 401)
        cross = await self._get("/v1/status", REVIEW_AUTH)
        self.assertEqual(cross.status, 401)
        wrong = await self._get(
            REVIEW_PENDING_PATH,
            {"Authorization": "Bearer " + "x" * 40},
        )
        self.assertEqual(wrong.status, 401)

        # 总开关关闭 -> 404；开启但未配置密钥 -> 503，且都不回显异常。
        saved_enabled, saved_key = self.server.review_enabled, self.server.review_key
        self.server.review_enabled = False
        disabled = await self._get(REVIEW_PENDING_PATH, REVIEW_AUTH)
        self.assertEqual(disabled.status, 404)
        self.server.review_enabled = True
        self.server.review_key = ""
        unconfigured = await self._get(REVIEW_PENDING_PATH, REVIEW_AUTH)
        self.assertEqual(unconfigured.status, 503)
        body = await unconfigured.json()
        self.assertEqual(body["error"], "desktop_review_unconfigured")
        self.assertNotIn("Traceback", await unconfigured.text())
        self.server.review_enabled = saved_enabled
        self.server.review_key = saved_key

        # 合法审核密钥能读取列表，且不会出现提示词/用户名/路径。
        ok = await self._get(REVIEW_PENDING_PATH, REVIEW_AUTH)
        self.assertEqual(ok.status, 200, await ok.text())
        text = await ok.text()
        self.assertNotIn("非常私密的提示词", text)
        self.assertNotIn("result_path", text)
        self.assertNotIn("user_id", text)
        self.assertNotIn(self.tmp.name, text)
        payload = await ok.json()
        self.assertEqual(payload["items"][0]["task_id"], task_id)
        self.assertTrue(payload["items"][0]["image_available"])

    async def test_review_pending_exposes_requester_and_group_context(
        self,
    ) -> None:
        """审核列表要能看出“谁在哪个群生成”，但依然不泄露提示词与路径。"""

        task_id, _ = await self._make_pending(
            requester_name="小明",
            chat_type="group",
            group_id="778899",
            group_name="测试群",
        )
        response = await self._get(REVIEW_PENDING_PATH, REVIEW_AUTH)
        self.assertEqual(response.status, 200, await response.text())
        item = (await response.json())["items"][0]
        self.assertEqual(item["task_id"], task_id)
        self.assertEqual(item["requester_name"], "小明")
        self.assertEqual(item["requester_id"], "10001")
        self.assertEqual(item["chat_type"], "group")
        self.assertEqual(item["group_id"], "778899")
        self.assertEqual(item["group_name"], "测试群")

        text = await response.text()
        self.assertNotIn("非常私密的提示词", text)
        self.assertNotIn("result_path", text)
        self.assertNotIn(self.tmp.name, text)

    async def test_review_pending_private_chat_has_empty_group_fields(
        self,
    ) -> None:
        await self._make_pending(requester_name="小明", chat_type="private")
        response = await self._get(REVIEW_PENDING_PATH, REVIEW_AUTH)
        item = (await response.json())["items"][0]
        self.assertEqual(item["chat_type"], "private")
        self.assertEqual(item["group_id"], "")
        self.assertEqual(item["group_name"], "")

    async def test_review_image_is_controlled_png_and_gated(self) -> None:
        task_id, path = await self._make_pending()
        response = await self._get(
            REVIEW_IMAGE_PATH.format(task_id=task_id), REVIEW_AUTH
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "image/png")
        self.assertEqual(await response.read(), PNG)
        self.assertNotIn(self.tmp.name, response.headers.get("Content-Disposition", ""))

        # 非法 ID 明确 400；未知/已决定的任务不可用。
        invalid = await self._get(
            REVIEW_IMAGE_PATH.format(task_id="not-a-task"), REVIEW_AUTH
        )
        self.assertEqual(invalid.status, 400)
        missing = await self._get(
            REVIEW_IMAGE_PATH.format(task_id="a" * 32), REVIEW_AUTH
        )
        self.assertEqual(missing.status, 404)

        # 待审期间原用户下载仍被队列门禁拒绝。
        from astrbot_plugin_comfy_bridge.comfy_bridge_queue import ReviewPending

        with self.assertRaises(ReviewPending):
            await self.queue.resolve_download("10001", task_id)

        with mock.patch.object(
            ReviewDelivery, "_chain", staticmethod(lambda text: text)
        ):
            rejected = await self._post_json(
                REVIEW_DECISION_PATH.format(task_id=task_id),
                {"decision": "reject"},
                REVIEW_AUTH,
            )
        self.assertEqual(rejected.status, 200, await rejected.text())
        self.assertTrue((await rejected.json())["changed"])
        self.assertFalse(path.exists())
        gone = await self._get(
            REVIEW_IMAGE_PATH.format(task_id=task_id), REVIEW_AUTH
        )
        self.assertEqual(gone.status, 404)

    async def test_review_decision_rejects_bad_json_and_races_once(self) -> None:
        task_id, _ = await self._make_pending()
        url = REVIEW_DECISION_PATH.format(task_id=task_id)

        bad_json = await self.session.post(
            self.base + url,
            data=b"{not-json",
            headers={**REVIEW_AUTH, "Content-Type": "application/json"},
        )
        self.assertEqual(bad_json.status, 400)
        self.assertEqual((await bad_json.json())["error"], "invalid_task")
        self.assertNotIn("Traceback", await bad_json.text())

        bad_decision = await self._post_json(
            url, {"decision": "maybe"}, REVIEW_AUTH
        )
        self.assertEqual(bad_decision.status, 400)
        bad_id = await self._post_json(
            REVIEW_DECISION_PATH.format(task_id="not-a-task"),
            {"decision": "approve"},
            REVIEW_AUTH,
        )
        self.assertEqual(bad_id.status, 400)

        # 该测试不加载 AstrBot stub；只替换消息链构造，驳回路径仍走真实
        # 共用决定方法并记录到 _send_chain。
        with mock.patch.object(
            ReviewDelivery, "_chain", staticmethod(lambda text: text)
        ):
            approve, reject = await asyncio.gather(
                self._post_json(url, {"decision": "approve"}, REVIEW_AUTH),
                self._post_json(url, {"decision": "reject"}, REVIEW_AUTH),
            )
        self.assertEqual(approve.status, 200, await approve.text())
        self.assertEqual(reject.status, 200, await reject.text())
        first = await approve.json()
        second = await reject.json()
        self.assertEqual(int(first["changed"]) + int(second["changed"]), 1)
        states = {first["review_state"], second["review_state"]}
        self.assertEqual(len(states), 1)
        self.assertIn(states.pop(), {"approved", "rejected"})

        # 只有获胜决定触发后续动作：通过 -> 一次自动投递调度；驳回 -> 一次
        # 原会话文本通知。不会两边都执行。
        total_follow_up = len(self.plugin.scheduled) + len(self.plugin.sent) + len(
            self.plugin.context.messages
        )
        self.assertEqual(total_follow_up, 1)

        again = await self._post_json(url, {"decision": "approve"}, REVIEW_AUTH)
        self.assertEqual(again.status, 200, await again.text())
        body = await again.json()
        self.assertFalse(body["changed"])
        self.assertIn("不能重复决定", body["message"])


if __name__ == "__main__":
    unittest.main()
