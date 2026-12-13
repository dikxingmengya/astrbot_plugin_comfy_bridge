from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_comfy_bridge.comfy_bridge_queue import (  # noqa: E402
    CAPABILITY_ANIME_PRESETS_V1,
    CAPABILITY_ASSET_HISTORY_V1,
    CAPABILITY_SIZES_V1,
    GENERATION_MODEL_ANIMAGINE_V4,
    GENERATION_MODEL_ANIMAGINE_V31,
    GENERATION_MODEL_REALVISXL,
    GENERATION_PROFILE_FAST,
    GENERATION_PROFILE_FAST_HANDS,
    GENERATION_PROFILE_HD_HANDS,
    MAX_PROGRESS_MAX,
    MAX_PROGRESS_NODE_CHARS,
    MAX_REQUESTER_ID_CHARS,
    MAX_REQUESTER_NAME_CHARS,
    BridgeTaskQueue,
    Generation,
    InvalidTask,
    QueueFull,
    ResultTimeout,
    SamplingProgress,
    StaleLease,
    TaskExpired,
    TaskNotFound,
    UserLimit,
    WorkerOffline,
    build_requester,
    parse_generation,
    parse_sampling_progress,
)


class FakeClock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _queue(clock: FakeClock, **kwargs) -> BridgeTaskQueue:
    defaults = dict(
        max_queue_size=4,
        max_pending_per_user=2,
        max_prompt_chars=50,
        task_timeout_seconds=100.0,
        lease_seconds=20.0,
        max_attempts=2,
        result_ttl_seconds=3600.0,
        worker_online_seconds=35.0,
        clock=clock,
        wall_clock=clock,
    )
    defaults.update(kwargs)
    return BridgeTaskQueue(**defaults)


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.clock = FakeClock()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.queue = _queue(self.clock)

    async def asyncTearDown(self) -> None:
        await self.queue.close()
        self.tmp.cleanup()

    def _png(self, name: str = "result.png") -> Path:
        path = self.tmp_path / name
        path.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-data")
        return path

    async def _wait_result(self, task_id: str, timeout: float = 0.0):
        """给固定时钟测试加真实时间兜底，避免遗留的等待把套件挂死。"""

        return await asyncio.wait_for(
            self.queue.wait_result(task_id, timeout), timeout=2.0
        )

    async def test_single_concurrency_and_lease(self) -> None:
        first = await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        self.assertIsNotNone(claim)
        assert claim is not None
        self.assertEqual(claim.task_id, first.task_id)
        self.assertTrue(claim.lease_id)
        self.assertIsNone(await self.queue.claim("worker-b", 0))

        second = await self.queue.enqueue("10002", "dog")
        self.assertNotEqual(first.task_id, second.task_id)
        path = self._png()
        done = await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        self.assertFalse(done.duplicate)

        next_claim = await self.queue.claim("worker-b", 0)
        self.assertIsNotNone(next_claim)
        assert next_claim is not None
        self.assertEqual(next_claim.task_id, second.task_id)
        state = await self.queue.status()
        self.assertTrue(state["single_concurrency"])
        self.assertEqual(state["counts"]["done"], 1)
        self.assertEqual(state["counts"]["running"], 1)

    async def test_duplicate_result_is_idempotent_but_other_lease_is_not(self) -> None:
        submitted = await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png()

        first = await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        self.assertFalse(first.duplicate)
        second = await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        self.assertTrue(second.duplicate)
        with self.assertRaises(StaleLease):
            await self.queue.complete(
                claim.task_id,
                "not-the-lease",
                "worker-a",
                path,
                path.stat().st_size,
                "image/png",
            )

    async def test_lease_expiry_requeues_then_fails(self) -> None:
        await self.queue.enqueue("10001", "cat")
        first = await self.queue.claim("worker-a", 0)
        assert first is not None
        self.clock.advance(21)
        second = await self.queue.claim("worker-b", 0)
        assert second is not None
        self.assertEqual(second.task_id, first.task_id)
        self.assertNotEqual(second.lease_id, first.lease_id)

        stale = await self.queue.heartbeat(
            "worker-a", first.task_id, first.lease_id
        )
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["reason"], "stale_lease")

        self.clock.advance(21)
        self.assertIsNone(await self.queue.claim("worker-c", 0))
        # 此时任务已经是终态；固定时钟下不要用正超时等待仍在运行的任务。
        result = await self._wait_result(first.task_id, 0.0)
        self.assertEqual(result.status, "failed")

    async def test_stale_heartbeat_returns_reason_without_raising(self) -> None:
        await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        heartbeat = await self.queue.heartbeat(
            "worker-a", claim.task_id, "wrong-lease"
        )
        self.assertEqual(heartbeat["reason"], "stale_lease")
        ok = await self.queue.heartbeat(
            "worker-a", claim.task_id, claim.lease_id
        )
        self.assertTrue(ok["ok"])
        self.assertGreater(ok["lease_expires_in"], 0)

    async def test_heartbeat_progress_is_monotonic_within_a_node(self) -> None:
        await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None

        first = await self.queue.heartbeat(
            "worker-a",
            claim.task_id,
            claim.lease_id,
            {"value": 10, "max": 30, "node": "3"},
        )
        self.assertTrue(first["ok"])
        self.assertTrue(first["progress_accepted"])
        self.assertEqual(
            first["progress"], {"value": 10, "max": 30, "node": "3"}
        )

        # 同节点等值重发是幂等的。
        same = await self.queue.heartbeat(
            "worker-a",
            claim.task_id,
            claim.lease_id,
            {"value": 10, "max": 30, "node": "3"},
        )
        self.assertTrue(same["progress_accepted"])

        # 乱序迟到的低值不能倒退，但心跳仍然成功续租。
        late = await self.queue.heartbeat(
            "worker-a",
            claim.task_id,
            claim.lease_id,
            {"value": 4, "max": 30, "node": "3"},
        )
        self.assertTrue(late["ok"])
        self.assertFalse(late["progress_accepted"])
        self.assertEqual(late["progress_reason"], "stale_progress")
        views = await self.queue.list_user_tasks("10001")
        self.assertEqual(views[0].progress, SamplingProgress(10, 30, "3"))

        # 节点变化是新的采样阶段，允许从头计数。
        switched = await self.queue.heartbeat(
            "worker-a",
            claim.task_id,
            claim.lease_id,
            {"value": 1, "max": 8, "node": "9"},
        )
        self.assertTrue(switched["progress_accepted"])
        views = await self.queue.list_user_tasks("10001")
        self.assertEqual(views[0].progress, SamplingProgress(1, 8, "9"))

    async def test_progress_cannot_forge_other_task_or_lease(self) -> None:
        await self.queue.enqueue("10001", "first")
        await self.queue.enqueue("10001", "second")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None

        # 另一个同用户、仍在排队的任务是当前任务无法伪造的目标。
        queued_id = next(
            task.task_id
            for task in self.queue._tasks.values()
            if task.status == "queued"
        )
        forged = await self.queue.heartbeat(
            "worker-a",
            queued_id,
            claim.lease_id,
            {"value": 5, "max": 10, "node": "3"},
        )
        self.assertFalse(forged["ok"])
        self.assertFalse(forged["progress_accepted"])
        self.assertEqual(forged["reason"], "queued")
        queued_task = self.queue._tasks[queued_id]
        self.assertIsNone(queued_task.progress_value)

        # 错误 lease / 错误 worker 都不能写入当前任务的进度。
        for worker, lease in (("worker-b", claim.lease_id), ("worker-a", "wrong")):
            denied = await self.queue.heartbeat(
                worker,
                claim.task_id,
                lease,
                {"value": 5, "max": 10, "node": "3"},
            )
            self.assertFalse(denied["ok"])
            self.assertFalse(denied["progress_accepted"])
            self.assertEqual(denied["reason"], "stale_lease")
        task = self.queue._tasks[claim.task_id]
        self.assertIsNone(task.progress_value)

        # 不存在的任务同样只返回失败，不产生任何进度记录。
        missing = await self.queue.heartbeat(
            "worker-a",
            "f" * 32,
            claim.lease_id,
            {"value": 1, "max": 2, "node": "3"},
        )
        self.assertEqual(missing["reason"], "unknown_task")
        self.assertFalse(missing["progress_accepted"])

        # 带 progress 却不带 task/lease 是协议错误，不能静默续租。
        with self.assertRaises(InvalidTask):
            await self.queue.heartbeat(
                "worker-a", None, None, {"value": 1, "max": 2, "node": "3"}
            )

    async def test_progress_is_cleared_on_requeue_and_reclaim(self) -> None:
        await self.queue.enqueue("10001", "cat")
        first = await self.queue.claim("worker-a", 0)
        assert first is not None
        accepted = await self.queue.heartbeat(
            "worker-a",
            first.task_id,
            first.lease_id,
            {"value": 15, "max": 20, "node": "3"},
        )
        self.assertTrue(accepted["progress_accepted"])

        # 租约过期 -> 重新排队，旧进度必须立即清空。
        self.clock.advance(21)
        await self.queue.reap_expired()
        requeued = await self.queue.list_user_tasks("10001")
        self.assertEqual(requeued[0].status, "queued")
        self.assertIsNone(requeued[0].progress)

        # 新租约重新领取，仍从空进度开始；即使节点名相同也允许低值。
        second = await self.queue.claim("worker-b", 0)
        assert second is not None
        reclaimed = await self.queue.list_user_tasks("10001")
        self.assertEqual(reclaimed[0].status, "running")
        self.assertIsNone(reclaimed[0].progress)
        fresh = await self.queue.heartbeat(
            "worker-b",
            second.task_id,
            second.lease_id,
            {"value": 2, "max": 20, "node": "3"},
        )
        self.assertTrue(fresh["progress_accepted"])
        self.assertEqual(fresh["progress"]["value"], 2)

    async def test_progress_is_cleared_on_terminal_states(self) -> None:
        done_task = await self.queue.enqueue("10001", "done")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        await self.queue.heartbeat(
            "worker-a",
            claim.task_id,
            claim.lease_id,
            {"value": 5, "max": 10, "node": "3"},
        )
        path = self._png()
        await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        done_view = (await self.queue.list_user_tasks("10001"))[0]
        self.assertEqual(done_view.status, "done")
        self.assertIsNone(done_view.progress)
        self.assertIsNone((await self._wait_result(done_task.task_id, 0)).progress)

        failed_task = await self.queue.enqueue("10001", "failed")
        fail_claim = await self.queue.claim("worker-a", 0)
        assert fail_claim is not None
        await self.queue.heartbeat(
            "worker-a",
            fail_claim.task_id,
            fail_claim.lease_id,
            {"value": 7, "max": 10, "node": "4"},
        )
        await self.queue.fail(
            fail_claim.task_id, fail_claim.lease_id, "worker-a", "boom"
        )
        failed_view = next(
            view
            for view in await self.queue.list_user_tasks("10001")
            if view.status == "failed"
        )
        self.assertIsNone(failed_view.progress)
        self.assertIsNone(
            (await self._wait_result(failed_task.task_id, 0)).progress
        )

    async def test_progress_field_validation_boundaries(self) -> None:
        self.assertEqual(
            parse_sampling_progress({"value": 0, "max": 1, "node": "3"}),
            SamplingProgress(0, 1, "3"),
        )
        self.assertEqual(
            parse_sampling_progress(
                {"value": MAX_PROGRESS_MAX, "max": MAX_PROGRESS_MAX, "node": " 3 "}
            ),
            SamplingProgress(MAX_PROGRESS_MAX, MAX_PROGRESS_MAX, "3"),
        )
        node_max = "n" * MAX_PROGRESS_NODE_CHARS
        self.assertEqual(
            parse_sampling_progress({"value": 1, "max": 2, "node": node_max}).node,
            node_max,
        )

        invalid_payloads = [
            None,
            [],
            "progress",
            {},
            {"value": 1, "max": 10},
            {"value": 1, "max": 10, "node": None},
            {"value": True, "max": 10, "node": "3"},
            {"value": 1.0, "max": 10, "node": "3"},
            {"value": -1, "max": 10, "node": "3"},
            {"value": 11, "max": 10, "node": "3"},
            {"value": 1, "max": 0, "node": "3"},
            {"value": 1, "max": True, "node": "3"},
            {"value": 1, "max": MAX_PROGRESS_MAX + 1, "node": "3"},
            {"value": 1, "max": 10.0, "node": "3"},
            {"value": 1, "max": 10, "node": ""},
            {"value": 1, "max": 10, "node": "   "},
            {"value": 1, "max": 10, "node": 3},
            {
                "value": 1,
                "max": 10,
                "node": "n" * (MAX_PROGRESS_NODE_CHARS + 1),
            },
            {"value": 1, "max": 10, "node": "3\n4"},
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(InvalidTask) as ctx:
                    parse_sampling_progress(payload)
                self.assertIn("progress", str(ctx.exception))

    async def test_task_timeout_and_late_result(self) -> None:
        submitted = await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png()
        self.clock.advance(101)
        with self.assertRaises(TaskExpired):
            await self.queue.complete(
                claim.task_id,
                claim.lease_id,
                "worker-a",
                path,
                path.stat().st_size,
                "image/png",
            )
        result = await self._wait_result(submitted.task_id, 0.0)
        self.assertEqual(result.status, "expired")

    async def test_queue_bounds(self) -> None:
        limited = _queue(self.clock, max_queue_size=1, max_pending_per_user=1)
        try:
            await limited.enqueue("10001", "cat")
            with self.assertRaises(QueueFull):
                await limited.enqueue("10002", "dog")
        finally:
            await limited.close()

        per_user = _queue(self.clock, max_queue_size=4, max_pending_per_user=1)
        try:
            await per_user.enqueue("10001", "cat")
            with self.assertRaises(UserLimit):
                await per_user.enqueue("10001", "dog")
            await per_user.enqueue("10002", "bird")
        finally:
            await per_user.close()

    async def test_require_online_worker_rejects_without_creating_task(self) -> None:
        with self.assertRaises(WorkerOffline):
            await self.queue.enqueue(
                "10001", "cat", require_online_worker=True
            )
        self.assertEqual(self.queue._tasks, {})
        self.assertEqual(self.queue._counter, 0)
        state = await self.queue.status()
        self.assertEqual(state["queue_size"], 0)
        self.assertFalse(state["worker_online"])

    async def test_require_online_worker_accepts_recent_heartbeat(self) -> None:
        await self.queue.heartbeat("worker-a")
        task = await self.queue.enqueue(
            "10001", "cat", require_online_worker=True
        )
        self.assertEqual(task.prompt, "cat")
        self.assertEqual(len(self.queue._tasks), 1)

    async def test_claim_registers_online_worker_for_enqueue(self) -> None:
        # 空队列的 claim 也会刷新工作器活跃窗口，随后可满足在线入队要求。
        self.assertIsNone(await self.queue.claim("worker-a", 0))
        task = await self.queue.enqueue(
            "10001", "cat", require_online_worker=True
        )
        self.assertEqual(task.prompt, "cat")
        state = await self.queue.status()
        self.assertTrue(state["worker_online"])

    async def test_require_online_worker_rejects_expired_worker(self) -> None:
        await self.queue.heartbeat("worker-a")
        self.clock.advance(self.queue.worker_online_seconds + 1)
        with self.assertRaises(WorkerOffline):
            await self.queue.enqueue(
                "10001", "cat", require_online_worker=True
            )
        self.assertEqual(self.queue._tasks, {})
        state = await self.queue.status()
        self.assertFalse(state["worker_online"])

    async def test_require_online_worker_allows_queueing_while_busy(self) -> None:
        await self.queue.heartbeat("worker-a")
        first = await self.queue.enqueue(
            "10001", "cat", require_online_worker=True
        )
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        self.assertEqual(claim.task_id, first.task_id)

        # 工作器在线但正在生成，新任务仍可排队（不是“必须空闲”）。
        second = await self.queue.enqueue(
            "10002", "dog", require_online_worker=True
        )
        self.assertNotEqual(second.task_id, first.task_id)
        self.assertEqual(
            sorted(task.status for task in self.queue._tasks.values()),
            ["queued", "running"],
        )

    async def test_default_enqueue_without_worker_keeps_legacy_behavior(self) -> None:
        task = await self.queue.enqueue("10001", "cat")
        self.assertEqual(task.prompt, "cat")
        self.assertEqual(len(self.queue._tasks), 1)

    async def test_failure_and_cleanup(self) -> None:
        submitted = await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        await self.queue.fail(
            claim.task_id, claim.lease_id, "worker-a", "boom\nwith\nnewlines"
        )
        failed = await self._wait_result(submitted.task_id, 0.0)
        self.assertEqual(failed.status, "failed")
        self.assertIn("boom", failed.error)

        path = self._png()
        done = await self.queue.enqueue("10002", "dog")
        claim2 = await self.queue.claim("worker-a", 0)
        assert claim2 is not None
        await self.queue.complete(
            claim2.task_id,
            claim2.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        self.assertTrue(path.exists())
        await self.queue.release_result(done.task_id)
        self.assertFalse(path.exists())
        self.clock.advance(4000)
        with self.assertRaises(TaskNotFound):
            await self._wait_result(submitted.task_id, 0.0)

    async def test_wait_result_timeout_raises_instead_of_returning_running_snapshot(
        self,
    ) -> None:
        # 固定时钟不会随时间前进，若对非终态任务调用 wait_result 会永远等下去。
        # 这里改用真实 monotonic 时钟验证生产约定：超时抛 ResultTimeout。
        real_queue = BridgeTaskQueue(
            max_queue_size=2,
            max_pending_per_user=1,
            max_prompt_chars=50,
            task_timeout_seconds=100.0,
            lease_seconds=20.0,
            result_ttl_seconds=3600.0,
            clock=time.monotonic,
            wall_clock=time.time,
        )
        try:
            submitted = await real_queue.enqueue("10001", "cat")
            with self.assertRaises(ResultTimeout):
                await asyncio.wait_for(
                    real_queue.wait_result(submitted.task_id, 0.02),
                    timeout=2.0,
                )
            state = await real_queue.status()
            self.assertEqual(state["counts"]["queued"], 1)
        finally:
            await real_queue.close()

    async def test_list_user_tasks_prefers_active_then_newest_terminal(self) -> None:
        old = await self.queue.enqueue("10001", "old-done")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        old_path = self._png("old.png")
        self.clock.advance(10)
        await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            old_path,
            old_path.stat().st_size,
            "image/png",
        )

        self.clock.advance(10)
        new = await self.queue.enqueue("10001", "new-done")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        new_path = self._png("new.png")
        self.clock.advance(10)
        await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            new_path,
            new_path.stat().st_size,
            "image/png",
        )

        self.clock.advance(10)
        running = await self.queue.enqueue("10001", "running")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        self.clock.advance(10)
        waiting = await self.queue.enqueue("10001", "waiting")
        self.clock.advance(5)

        views = await self.queue.list_user_tasks("10001")
        self.assertEqual(
            [view.status for view in views],
            ["running", "queued", "done", "done"],
        )
        self.assertEqual(
            [view.prompt for view in views],
            ["running", "waiting", "new-done", "old-done"],
        )
        self.assertEqual([view.task_id for view in views][0], running.task_id)
        self.assertEqual([view.task_id for view in views][1], waiting.task_id)
        self.assertEqual([view.task_id for view in views][2], new.task_id)
        self.assertEqual([view.task_id for view in views][3], old.task_id)

        # 单并发全局名次：生成中第 1 位，等待任务紧随其后。
        self.assertEqual(views[0].queue_rank, 1)
        self.assertEqual(views[1].queue_rank, 2)
        self.assertIsNone(views[2].queue_rank)
        self.assertIsNone(views[3].queue_rank)
        self.assertEqual(views[0].elapsed_seconds, 15)
        self.assertEqual(views[1].wait_seconds, 5)
        self.assertEqual(views[2].elapsed_seconds, 10)
        self.assertEqual(views[3].elapsed_seconds, 10)

    async def test_owner_scope_isolates_same_sender_and_limits(self) -> None:
        self.queue.max_pending_per_user = 1
        first = await self.queue.enqueue(
            "SAME-OPENID",
            "account-a",
            owner_scope="qq_official:QQBot",
        )
        self.assertEqual(first.owner_scope, "qq_official:QQBot")
        second = await self.queue.enqueue(
            "SAME-OPENID",
            "account-b",
            owner_scope="qq_official:DeepSeek",
        )
        self.assertEqual(second.owner_scope, "qq_official:DeepSeek")

        # 同一 sender 在不同适配器账号下各有独立并发额度。
        with self.assertRaises(UserLimit):
            await self.queue.enqueue(
                "SAME-OPENID",
                "account-a-again",
                owner_scope="qq_official:QQBot",
            )

        mine_a = await self.queue.list_user_tasks(
            "SAME-OPENID", owner_scope="qq_official:QQBot"
        )
        mine_b = await self.queue.list_user_tasks(
            "SAME-OPENID", owner_scope="qq_official:DeepSeek"
        )
        self.assertEqual([view.prompt for view in mine_a], ["account-a"])
        self.assertEqual([view.prompt for view in mine_b], ["account-b"])

        counts_a = await self.queue.status_for_user(
            "SAME-OPENID", owner_scope="qq_official:QQBot"
        )
        counts_b = await self.queue.status_for_user(
            "SAME-OPENID", owner_scope="qq_official:DeepSeek"
        )
        self.assertEqual(counts_a["queued"], 1)
        self.assertEqual(counts_b["queued"], 1)
        self.assertEqual(counts_a["running"], 0)

        # 旧调用不传 owner_scope 仍能看到该 sender 的全部任务。
        legacy = await self.queue.list_user_tasks("SAME-OPENID")
        self.assertEqual(len(legacy), 2)

    async def test_review_item_carries_requester_and_group_context(self) -> None:
        """待审条目要带生成人昵称/ID 与群号/群名，但仍不含提示词与路径。"""

        task = await self.queue.enqueue(
            "10001",
            "cat",
            requester_name="小明",
            needs_review=True,
            review_umo="qq_official:FriendMessage:REVIEWER",
            origin_umo="qq_official:GroupMessage:778899",
            origin_platform="qq_official",
            chat_type="group",
            group_id="778899",
            group_name="  测试群  ",
        )
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png("review-context.png")
        await self.queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        await self.queue.mark_review_notice_sent(task.task_id)
        await self.queue.finish_review_notice(task.task_id)

        items = await self.queue.list_pending_reviews()
        item = next(entry for entry in items if entry.task_id == task.task_id)
        self.assertEqual(item.requester_id, "10001")
        self.assertEqual(item.requester_name, "小明")
        self.assertTrue(item.is_group)
        self.assertEqual(item.chat_type, "group")
        self.assertEqual(item.group_id, "778899")
        self.assertEqual(item.group_name, "测试群")
        self.assertNotIn("cat", repr(item))

    async def test_review_item_private_chat_clears_group_fields(self) -> None:
        task = await self.queue.enqueue(
            "10001",
            "cat",
            needs_review=True,
            chat_type="private",
            group_id="should-be-dropped",
            group_name="不该保留",
        )
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png("review-private.png")
        await self.queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        await self.queue.mark_review_notice_sent(task.task_id)
        await self.queue.finish_review_notice(task.task_id)
        item = (await self.queue.list_pending_reviews())[0]
        self.assertFalse(item.is_group)
        self.assertEqual(item.chat_type, "private")
        self.assertEqual(item.group_id, "")
        self.assertEqual(item.group_name, "")

    async def test_review_context_fields_are_trimmed_and_bounded(self) -> None:
        task = await self.queue.enqueue(
            "10001",
            "cat",
            needs_review=True,
            group_id="  778899  ",
            group_name="群" * (MAX_REQUESTER_NAME_CHARS + 20),
        )
        snapshot = task
        self.assertEqual(snapshot.chat_type, "group")
        self.assertEqual(snapshot.origin_group_id, "778899")
        self.assertLessEqual(
            len(snapshot.origin_group_name), MAX_REQUESTER_NAME_CHARS
        )

    async def test_scoped_task_keeps_original_requester_id(self) -> None:
        task = await self.queue.enqueue(
            "ORIGINAL-OPENID",
            "cat",
            requester_name="小明",
            owner_scope="qq_official:QQBot",
        )
        claim = await self.queue.claim(
            "worker-a", 0, [CAPABILITY_ASSET_HISTORY_V1]
        )
        assert claim is not None
        self.assertEqual(claim.task_id, task.task_id)
        assert claim.requester is not None
        self.assertEqual(claim.requester.id, "ORIGINAL-OPENID")
        self.assertEqual(claim.requester.name, "小明")

    async def test_download_resolution_is_owner_scope_bound(self) -> None:
        self.queue.max_pending_per_user = 2
        task = await self.queue.enqueue(
            "SAME-OPENID",
            "mine",
            owner_scope="qq_official:QQBot",
        )
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png("scoped.png")
        await self.queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )

        with self.assertRaises(TaskNotFound):
            await self.queue.resolve_download(
                "SAME-OPENID",
                task.task_id,
                owner_scope="qq_official:DeepSeek",
            )
        resolved = await self.queue.resolve_download(
            "SAME-OPENID",
            task.task_id[:8],
            owner_scope="qq_official:QQBot",
        )
        self.assertEqual(resolved.task_id, task.task_id)

    async def test_list_user_tasks_is_isolated_by_exact_sender(self) -> None:
        await self.queue.enqueue("10001", "alpha")
        self.clock.advance(1)
        await self.queue.enqueue("100010", "beta")
        self.clock.advance(1)
        await self.queue.enqueue("10001", "alpha-two")
        self.clock.advance(1)
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None

        mine = await self.queue.list_user_tasks("10001")
        self.assertEqual(
            [(view.prompt, view.status) for view in mine],
            [("alpha", "running"), ("alpha-two", "queued")],
        )
        # beta 排在 alpha 之后、alpha-two 之前，所以 alpha-two 的全局名次是 3。
        self.assertEqual([view.queue_rank for view in mine], [1, 3])
        self.assertNotIn("beta", [view.prompt for view in mine])

        other = await self.queue.list_user_tasks("100010")
        self.assertEqual([view.prompt for view in other], ["beta"])
        self.assertEqual([view.queue_rank for view in other], [2])
        self.assertNotIn("alpha", [view.prompt for view in other])

        # 精确匹配：前缀相同的另一个发送者不会混入。
        self.assertEqual(await self.queue.list_user_tasks("1000"), [])

    async def test_list_user_tasks_reports_failed_and_expired_reasons(self) -> None:
        failed = await self.queue.enqueue("10001", "fail-me")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        self.clock.advance(10)
        await self.queue.fail(
            claim.task_id, claim.lease_id, "worker-a", "boom\nwith\nnewlines"
        )

        expired = await self.queue.enqueue("10001", "expire-me")
        self.clock.advance(101)
        views = await self.queue.list_user_tasks("10001")

        by_prompt = {view.prompt: view for view in views}
        self.assertEqual(by_prompt["fail-me"].status, "failed")
        self.assertIn("boom", by_prompt["fail-me"].error)
        self.assertEqual(by_prompt["expire-me"].status, "expired")
        self.assertIn("expired", by_prompt["expire-me"].error)
        self.assertIsNone(by_prompt["fail-me"].queue_rank)
        self.assertIsNone(by_prompt["expire-me"].queue_rank)
        self.assertEqual([view.task_id for view in views][0], expired.task_id)
        self.assertEqual([view.task_id for view in views][1], failed.task_id)

    async def test_list_user_tasks_respects_ttl_retention(self) -> None:
        submitted = await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png("retained.png")
        self.clock.advance(10)
        await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        views = await self.queue.list_user_tasks("10001")
        self.assertEqual([view.task_id for view in views], [submitted.task_id])
        self.assertEqual(views[0].status, "done")
        self.assertTrue(path.exists())

        self.clock.advance(4000)
        self.assertEqual(await self.queue.list_user_tasks("10001"), [])
        self.assertFalse(path.exists())

    async def test_reap_expired_deletes_finished_result_files(self) -> None:
        submitted = await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png("expired.png")
        await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        self.assertTrue(path.exists())

        self.clock.advance(4000)
        await self.queue.reap_expired()
        self.assertFalse(path.exists())
        with self.assertRaises(TaskNotFound):
            await self._wait_result(submitted.task_id, 0.0)

    async def test_close_deletes_result_files(self) -> None:
        await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png("close.png")
        await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )
        self.assertTrue(path.exists())

        await self.queue.close()
        self.assertFalse(path.exists())
        self.assertTrue(self.queue.closed)

    async def test_structured_enqueue_and_capability_claim(self) -> None:
        generation = Generation(
            model=GENERATION_MODEL_ANIMAGINE_V31,
            profile=GENERATION_PROFILE_HD_HANDS,
            negative="模糊, 低质量",
            system_prompt=False,
        )
        submitted = await self.queue.enqueue(
            "10001", "blue-haired 少女", generation
        )
        self.assertEqual(submitted.prompt, "blue-haired 少女")
        self.assertEqual(submitted.generation, generation)
        self.assertEqual(submitted.generation.negative, "模糊, 低质量")

        # 队列内部不传 capabilities 的旧调用仍可领取（兼容旧测试/旧内嵌调用）。
        claim = await self.queue.claim("worker-compatible", 0)
        assert claim is not None
        self.assertEqual(claim.task_id, submitted.task_id)
        self.assertEqual(claim.prompt, "blue-haired 少女")
        self.assertEqual(claim.generation, generation)
        self.assertEqual(claim.generation.as_dict(), generation.as_dict())

    async def test_legacy_worker_cannot_take_structured_head_and_fifo_is_kept(
        self,
    ) -> None:
        structured = await self.queue.enqueue(
            "10001",
            "structured",
            {
                "model": GENERATION_MODEL_ANIMAGINE_V4,
                "profile": GENERATION_PROFILE_FAST_HANDS,
                "negative": "模糊",
                "system_prompt": True,
            },
        )
        traditional = await self.queue.enqueue("10002", "traditional")

        # 队首是结构化任务：无能力的旧客户端立即无任务，不能跳过它。
        self.assertIsNone(
            await self.queue.claim("legacy-worker", 0, capabilities=())
        )
        self.assertIsNone(
            await self.queue.claim(
                "legacy-worker", 0, capabilities={"some_unknown_capability"}
            )
        )
        # 老客户端没有把队首领走，JSON 任务仍在 queued。
        self.assertEqual(
            self.queue._tasks[structured.task_id].status, "queued"
        )

        capable = await self.queue.claim(
            "new-worker",
            0,
            capabilities=[CAPABILITY_ANIME_PRESETS_V1, "future_capability"],
        )
        assert capable is not None
        self.assertEqual(capable.task_id, structured.task_id)
        self.assertIsNotNone(capable.generation)

        path = self._png("structured.png")
        await self.queue.complete(
            capable.task_id,
            capable.lease_id,
            "new-worker",
            path,
            path.stat().st_size,
            "image/png",
        )

        # 结构化任务完成后，旧客户端才能领到后面的传统任务。
        legacy = await self.queue.claim("legacy-worker", 0, capabilities=())
        assert legacy is not None
        self.assertEqual(legacy.task_id, traditional.task_id)
        self.assertIsNone(legacy.generation)
        self.assertEqual(legacy.prompt, "traditional")

    async def test_capable_worker_can_claim_traditional_task_without_generation(
        self,
    ) -> None:
        submitted = await self.queue.enqueue("10001", "cat")
        claim = await self.queue.claim(
            "new-worker", 0, capabilities=[CAPABILITY_ANIME_PRESETS_V1]
        )
        assert claim is not None
        self.assertEqual(claim.task_id, submitted.task_id)
        self.assertIsNone(claim.generation)

    async def test_generation_carries_optional_size_only_when_set(self) -> None:
        structured = Generation(
            model=GENERATION_MODEL_ANIMAGINE_V4,
            profile=GENERATION_PROFILE_FAST_HANDS,
            negative="",
            width=832,
            height=1216,
        )
        payload = structured.as_dict()
        self.assertEqual((payload["width"], payload["height"]), (832, 1216))
        self.assertTrue(structured.has_size)

        default = Generation(
            model=GENERATION_MODEL_ANIMAGINE_V4,
            profile=GENERATION_PROFILE_FAST_HANDS,
        )
        self.assertFalse(default.has_size)
        self.assertNotIn("width", default.as_dict())
        self.assertNotIn("height", default.as_dict())

    async def test_parse_generation_validates_size_pair_and_bounds(self) -> None:
        base = {
            "model": GENERATION_MODEL_ANIMAGINE_V4,
            "profile": GENERATION_PROFILE_FAST_HANDS,
        }
        parsed = parse_generation({**base, "width": 1024, "height": 768})
        self.assertEqual((parsed.width, parsed.height), (1024, 768))

        for bad, reason in (
            ({"width": 1024}, "together"),
            ({"height": 1024}, "together"),
            # 协议层只要求 8 的倍数；64 的倍数限制属于命令层策略。
            ({"width": 1004, "height": 1004}, "multiple"),
            ({"width": 64, "height": 1024}, "in 128..4096"),
            ({"width": 8192, "height": 1024}, "in 128..4096"),
            ({"width": "1024", "height": 1024}, "in 128..4096"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(InvalidTask) as ctx:
                    parse_generation({**base, **bad})
                self.assertIn(reason, str(ctx.exception))

    async def test_sized_task_requires_sizes_capability_and_keeps_fifo(self) -> None:
        sized = await self.queue.enqueue(
            "10001",
            "sized",
            Generation(
                model=GENERATION_MODEL_ANIMAGINE_V4,
                profile=GENERATION_PROFILE_FAST_HANDS,
                width=832,
                height=1216,
            ),
        )
        plain = await self.queue.enqueue("10002", "plain")

        # 不声明 sizes_v1 的客户端领不到带尺寸的任务，也不能跳过它。
        self.assertIsNone(
            await self.queue.claim(
                "old-worker", 0, capabilities=[CAPABILITY_ANIME_PRESETS_V1]
            )
        )
        self.assertEqual(self.queue._tasks[sized.task_id].status, "queued")

        capable = await self.queue.claim(
            "new-worker",
            0,
            capabilities=[CAPABILITY_ANIME_PRESETS_V1, CAPABILITY_SIZES_V1],
        )
        assert capable is not None
        self.assertEqual(capable.task_id, sized.task_id)
        assert capable.generation is not None
        self.assertEqual((capable.generation.width, capable.generation.height), (832, 1216))

        path = self._png("sized.png")
        await self.queue.complete(
            capable.task_id,
            capable.lease_id,
            "new-worker",
            path,
            path.stat().st_size,
            "image/png",
        )
        legacy = await self.queue.claim(
            "old-worker", 0, capabilities=[CAPABILITY_ANIME_PRESETS_V1]
        )
        assert legacy is not None
        self.assertEqual(legacy.task_id, plain.task_id)

    async def test_requester_only_for_asset_history_capability(self) -> None:
        submitted = await self.queue.enqueue(
            "10001", "cat", requester_name="小明"
        )
        claim = await self.queue.claim(
            "asset-worker", 0, capabilities=[CAPABILITY_ASSET_HISTORY_V1]
        )
        assert claim is not None
        self.assertEqual(claim.task_id, submitted.task_id)
        self.assertIsNotNone(claim.requester)
        assert claim.requester is not None
        self.assertEqual(claim.requester.as_dict(), {"id": "10001", "name": "小明"})

        # 传统查询/快照不携带 requester。
        views = await self.queue.list_user_tasks("10001")
        self.assertFalse(hasattr(views[0], "requester"))

    async def test_requester_hidden_from_other_capabilities(self) -> None:
        await self.queue.enqueue("10001", "cat", requester_name="小明")
        claim = await self.queue.claim(
            "legacy-worker", 0, capabilities=[CAPABILITY_ANIME_PRESETS_V1]
        )
        assert claim is not None
        self.assertIsNone(claim.requester)

    async def test_requester_name_can_be_null(self) -> None:
        await self.queue.enqueue("10001", "cat", requester_name="  \x01 ")
        claim = await self.queue.claim(
            "asset-worker", 0, capabilities=[CAPABILITY_ASSET_HISTORY_V1]
        )
        assert claim is not None
        self.assertIsNotNone(claim.requester)
        assert claim.requester is not None
        self.assertEqual(claim.requester.id, "10001")
        self.assertIsNone(claim.requester.name)

    def test_requester_fields_are_bounded_and_sanitized(self) -> None:
        requester = build_requester(
            "x" * (MAX_REQUESTER_ID_CHARS + 20),
            "\x01  " + "名" * (MAX_REQUESTER_NAME_CHARS + 20),
        )
        assert requester is not None
        self.assertEqual(len(requester.id), MAX_REQUESTER_ID_CHARS)
        self.assertEqual(len(requester.name or ""), MAX_REQUESTER_NAME_CHARS)
        self.assertNotIn("\x01", requester.name or "")
        self.assertEqual(requester.name, "名" * MAX_REQUESTER_NAME_CHARS)

        self.assertIsNone(build_requester("", "name"))
        blank_name = build_requester("10001", " \x7f ")
        assert blank_name is not None
        self.assertIsNone(blank_name.name)

    async def test_task_status_snapshot(self) -> None:
        submitted = await self.queue.enqueue("10001", "cat")
        self.assertEqual(
            await self.queue.task_status(submitted.task_id), "queued"
        )
        claim = await self.queue.claim("worker-status", 0)
        assert claim is not None
        self.assertEqual(
            await self.queue.task_status(submitted.task_id), "running"
        )
        self.assertIsNone(await self.queue.task_status("0" * 32))

    async def test_negative_only_allows_empty_positive_and_combined_length(
        self,
    ) -> None:
        submitted = await self.queue.enqueue(
            "10001",
            "",
            Generation(
                model=GENERATION_MODEL_ANIMAGINE_V4,
                profile=GENERATION_PROFILE_FAST_HANDS,
                negative="模糊,低质量",
                system_prompt=True,
            ),
        )
        self.assertEqual(submitted.prompt, "")
        self.assertEqual(submitted.generation.negative, "模糊,低质量")

        views = await self.queue.list_user_tasks("10001")
        self.assertEqual(views[0].prompt, "")
        self.assertEqual(views[0].negative, "模糊,低质量")

        with self.assertRaises(InvalidTask):
            await self.queue.enqueue(
                "10001",
                "",
                Generation(
                    model=GENERATION_MODEL_ANIMAGINE_V4,
                    profile=GENERATION_PROFILE_FAST_HANDS,
                    negative="",
                    system_prompt=True,
                ),
            )

        # 正负合计超过 max_prompt_chars=50 时拒绝；只看正面会漏掉超长负面。
        with self.assertRaises(InvalidTask):
            await self.queue.enqueue(
                "10001",
                "a" * 50,
                Generation(
                    model=GENERATION_MODEL_ANIMAGINE_V4,
                    profile=GENERATION_PROFILE_FAST_HANDS,
                    negative="b",
                    system_prompt=True,
                ),
            )
        with self.assertRaises(InvalidTask):
            await self.queue.enqueue("10001", "a" * 51)

    async def test_generation_validation_rejects_wrong_presets(self) -> None:
        valid = parse_generation(
            {
                "model": GENERATION_MODEL_REALVISXL,
                "profile": GENERATION_PROFILE_FAST,
                "negative": "模糊",
                "system_prompt": False,
            }
        )
        self.assertEqual(valid.model, GENERATION_MODEL_REALVISXL)
        self.assertEqual(valid.profile, GENERATION_PROFILE_FAST)

        invalid_payloads = [
            None,
            "generation",
            {},
            {"model": "sd15", "profile": GENERATION_PROFILE_FAST},
            {"model": GENERATION_MODEL_ANIMAGINE_V4, "profile": "slow"},
            {
                "model": GENERATION_MODEL_REALVISXL,
                "profile": GENERATION_PROFILE_FAST_HANDS,
            },
            {
                "model": GENERATION_MODEL_REALVISXL,
                "profile": GENERATION_PROFILE_HD_HANDS,
            },
            {
                "model": GENERATION_MODEL_ANIMAGINE_V4,
                "profile": GENERATION_PROFILE_FAST,
                "negative": 1,
            },
            {
                "model": GENERATION_MODEL_ANIMAGINE_V4,
                "profile": GENERATION_PROFILE_FAST,
                "system_prompt": "true",
            },
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(InvalidTask):
                    parse_generation(payload)


if __name__ == "__main__":
    unittest.main()
