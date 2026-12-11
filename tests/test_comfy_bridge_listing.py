from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_comfy_bridge.comfy_bridge_listing import (  # noqa: E402
    MAX_LIST_MESSAGE_CHARS,
    format_duration,
    format_task_list,
    progress_percent,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_queue import (  # noqa: E402
    SamplingProgress,
    UserTaskView,
)

_ITEM_RE = re.compile(r"^\[[0-9a-f]{8}\] ")


def _view(
    index: int,
    *,
    status: str = "done",
    prompt: str | None = None,
    queue_rank: int | None = None,
    wait_seconds: float = 0.0,
    elapsed_seconds: float | None = 10.0,
    error: str = "",
    progress: SamplingProgress | None = None,
    negative: str = "",
) -> UserTaskView:
    return UserTaskView(
        task_id=f"{index:08x}" + "0" * 24,
        prompt=prompt if prompt is not None else f"prompt-{index}",
        status=status,
        error=error,
        queue_rank=queue_rank,
        wait_seconds=wait_seconds,
        elapsed_seconds=elapsed_seconds,
        progress=progress,
        negative=negative,
    )


class DurationTests(unittest.TestCase):
    def test_duration_format(self) -> None:
        self.assertEqual(format_duration(-5), "0s")
        self.assertEqual(format_duration(0), "0s")
        self.assertEqual(format_duration(59.9), "59s")
        self.assertEqual(format_duration(60), "1m00s")
        self.assertEqual(format_duration(125), "2m05s")
        self.assertEqual(format_duration(3600), "1h00m")
        self.assertEqual(format_duration(3725), "1h02m")


class ListingFormatTests(unittest.TestCase):
    def test_single_page_title_and_one_task_per_line(self) -> None:
        views = [
            _view(
                1,
                status="running",
                prompt="生成中的猫",
                elapsed_seconds=45,
            ),
            _view(
                2,
                status="queued",
                prompt="等待中的狗",
                queue_rank=2,
                wait_seconds=75,
            ),
            _view(3, prompt="最新完成", elapsed_seconds=88),
            _view(
                4,
                status="failed",
                prompt="失败任务",
                error="boom\nwith\nnewlines",
                elapsed_seconds=30,
            ),
            _view(
                5,
                status="expired",
                prompt="超时任务",
                error="task timed out",
                elapsed_seconds=300,
            ),
        ]

        text = format_task_list(views, page=1, page_size=6)
        lines = text.splitlines()
        self.assertEqual(lines[0], "生图任务")
        self.assertNotIn("第 1/1 页", text)
        self.assertEqual(len(lines), 1 + len(views))
        self.assertTrue(all(_ITEM_RE.match(line) for line in lines[1:]))
        self.assertIn("[00000001] 生成中（已 45s，等待采样）", text)
        self.assertIn("[00000002] 排队中（全局第 2 位）", text)
        self.assertIn("[00000003] 已完成", text)
        self.assertIn("[00000004] 失败", text)
        self.assertIn("[00000005] 超时", text)

        # 不显示提示词、负面词、等待时长、终态耗时、原因、序号或阶段前缀。
        for forbidden in (
            "生成中的猫",
            "等待中的狗",
            "最新完成",
            "失败任务",
            "超时任务",
            "prompt-",
            "已等",
            "1m15s",
            "1m28s",
            "30s",
            "5m00s",
            "boom",
            "阶段：",
            "共 ",
            "仅本人",
            "活动任务优先",
            "保留期",
        ):
            self.assertNotIn(forbidden, text)
        self.assertNotRegex(text, r"(?m)^\d+\. ")

    def test_terminal_states_show_only_status_without_prompt_or_reason(self) -> None:
        views = [
            _view(
                1,
                status="done",
                prompt="已完成里的私密提示词",
                elapsed_seconds=88,
                progress=SamplingProgress(10, 10, "3"),
            ),
            _view(
                2,
                status="failed",
                prompt="失败里的私密提示词",
                error="worker error: 私密提示词 SECRET-REASON",
                elapsed_seconds=30,
                progress=SamplingProgress(5, 10, "3"),
            ),
            _view(
                3,
                status="expired",
                prompt="超时里的私密提示词",
                error="task timed out: 私密提示词 SECRET-REASON",
                elapsed_seconds=300,
                progress=SamplingProgress(5, 10, "3"),
            ),
        ]

        text = format_task_list(views, page=1, page_size=6)
        self.assertIn("[00000001] 已完成", text)
        self.assertIn("[00000002] 失败", text)
        self.assertIn("[00000003] 超时", text)
        for forbidden in (
            "私密提示词",
            "SECRET-REASON",
            "耗时",
            "1m28s",
            "30s",
            "5m00s",
            "生成超时",
            "采样",
        ):
            self.assertNotIn(forbidden, text)

    def test_empty_list_is_concise(self) -> None:
        text = format_task_list([], page=1, page_size=6)
        self.assertEqual(text, "生图任务\n暂无生图任务。")
        for forbidden in ("共 0 个", "仅本人", "保留期", "/生图 <提示词>"):
            self.assertNotIn(forbidden, text)

    def test_multi_page_keeps_page_number_and_next_command(self) -> None:
        # 队列已按活动优先/终态完成时间倒序传入；formatter 不再重排。
        views = [_view(index) for index in (5, 4, 3, 2, 1)]
        page1 = format_task_list(views, page=1, page_size=2)
        page2 = format_task_list(views, page=2, page_size=2)
        page3 = format_task_list(views, page=3, page_size=2)

        self.assertTrue(page1.startswith("生图任务（第 1/3 页）\n"))
        self.assertIn("[00000005] 已完成", page1)
        self.assertIn("[00000004] 已完成", page1)
        self.assertNotIn("[00000003]", page1)
        self.assertIn("下一页：/生图列表 2", page1)
        self.assertNotIn("活动任务优先", page1)

        self.assertTrue(page2.startswith("生图任务（第 2/3 页）\n"))
        self.assertIn("[00000003]", page2)
        self.assertIn("[00000002]", page2)
        self.assertNotIn("[00000004]", page2)
        self.assertIn("下一页：/生图列表 3", page2)

        self.assertTrue(page3.startswith("生图任务（第 3/3 页）\n"))
        self.assertIn("[00000001]", page3)
        self.assertNotIn("下一页", page3)
        self.assertNotIn("已到最后一页", page3)
        for text in (page1, page2, page3):
            self.assertNotIn("共 ", text)
            self.assertNotIn("仅本人", text)

    def test_out_of_range_page_reports_correct_page(self) -> None:
        views = [_view(index) for index in range(1, 4)]
        text = format_task_list(views, page=9, page_size=2)
        self.assertTrue(text.startswith("生图任务（第 9/2 页）\n"))
        self.assertIn("没有第 9 页；请发送 /生图列表 2。", text)
        self.assertNotIn("本页没有任务；共", text)
        self.assertNotIn("prompt-1", text)

    def test_page_size_is_capped_at_eight_items(self) -> None:
        views = [_view(index) for index in range(1, 11)]
        page1 = format_task_list(views, page=1, page_size=99)
        items = [line for line in page1.splitlines() if _ITEM_RE.match(line)]
        self.assertEqual(len(items), 8)
        self.assertTrue(page1.startswith("生图任务（第 1/2 页）\n"))
        self.assertIn("下一页：/生图列表 2", page1)

    def test_progress_percent_rounds_down_and_never_fakes_100(self) -> None:
        self.assertEqual(progress_percent(SamplingProgress(0, 1, "3")), 0)
        self.assertEqual(progress_percent(SamplingProgress(1, 3, "3")), 33)
        self.assertEqual(progress_percent(SamplingProgress(2, 3, "3")), 66)
        self.assertEqual(progress_percent(SamplingProgress(999, 1000, "3")), 99)
        self.assertEqual(progress_percent(SamplingProgress(1000, 1000, "3")), 100)
        # 防御异常快照：负值/超界/零上限都不能产生越界百分比。
        self.assertEqual(progress_percent(SamplingProgress(-5, 10, "3")), 0)
        self.assertEqual(progress_percent(SamplingProgress(99, 10, "3")), 100)
        self.assertEqual(progress_percent(SamplingProgress(1, 0, "3")), 0)

    def test_running_without_progress_shows_waiting_then_real_sampling(self) -> None:
        # 真实 ComfyUI 日志：22:42:43 开始读取模型，22:43:06 才到首个采样
        # 事件。20s 时列表必须明确说“等待采样”，不能按时间编百分比。
        waiting = _view(
            1,
            status="running",
            prompt="模型加载中的猫",
            elapsed_seconds=20,
        )
        text = format_task_list([waiting], page=1, page_size=6)
        self.assertIn("[00000001] 生成中（已 20s，等待采样）", text)
        self.assertNotIn("%", text)

        # 首个真实采样事件到达后显示当前节点百分比。
        first_sample = _view(
            1,
            status="running",
            prompt="模型加载中的猫",
            elapsed_seconds=20,
            progress=SamplingProgress(3, 10, "3"),
        )
        text = format_task_list([first_sample], page=1, page_size=6)
        self.assertIn("[00000001] 生成中（已 20s，采样 30%）", text)

        # 工作器切到下一个采样节点后，显示新节点的真实进度，不保留旧百分比。
        switched = _view(
            1,
            status="running",
            prompt="模型加载中的猫",
            elapsed_seconds=25,
            progress=SamplingProgress(1, 8, "9"),
        )
        text = format_task_list([switched], page=1, page_size=6)
        self.assertIn("[00000001] 生成中（已 25s，采样 12%）", text)
        self.assertNotIn("采样 30%", text)

    def test_running_with_sampling_progress_shows_percent(self) -> None:
        views = [
            _view(
                1,
                status="running",
                prompt="采样中的猫",
                elapsed_seconds=45,
                progress=SamplingProgress(3, 10, "3"),
            ),
            _view(
                2,
                status="running",
                prompt="接近完成的狗",
                elapsed_seconds=60,
                progress=SamplingProgress(999, 1000, "4"),
            ),
        ]
        text = format_task_list(views, page=1, page_size=6)
        self.assertIn("[00000001] 生成中（已 45s，采样 30%）", text)
        self.assertIn("[00000002] 生成中（已 1m00s，采样 99%）", text)
        self.assertNotIn("采样 100%", text)
        self.assertNotIn("已完成", text)

    def test_sampling_100_still_reads_as_generating(self) -> None:
        view = _view(
            1,
            status="running",
            prompt="最后一步",
            elapsed_seconds=75,
            progress=SamplingProgress(10, 10, "3"),
        )
        text = format_task_list([view], page=1, page_size=6)
        self.assertIn("[00000001] 生成中（已 1m15s，采样 100%）", text)
        self.assertNotIn("已完成", text)

    def test_prompt_negative_and_error_are_not_rendered(self) -> None:
        raw = "很长的提示词或错误原因" * 100
        views = [
            _view(
                1,
                status="running",
                prompt=raw,
                negative=raw,
                elapsed_seconds=20,
            ),
            _view(
                2,
                status="failed",
                prompt=raw,
                negative=raw,
                error=raw,
                elapsed_seconds=20,
            ),
        ]
        text = format_task_list(views, page=1, page_size=6)
        self.assertIn("[00000001] 生成中（已 20s，等待采样）", text)
        self.assertIn("[00000002] 失败", text)
        for forbidden in ("提示词", "负面", "错误原因", "…"):
            self.assertNotIn(forbidden, text)
        self.assertLessEqual(len(text), MAX_LIST_MESSAGE_CHARS)

    def test_char_limit_still_truncates(self) -> None:
        views = [_view(index, status="failed") for index in range(1, 9)]
        text = format_task_list(views, page=1, page_size=8, max_chars=40)
        self.assertLessEqual(len(text), 40)
        self.assertTrue(text.endswith("…"))


if __name__ == "__main__":
    unittest.main()
