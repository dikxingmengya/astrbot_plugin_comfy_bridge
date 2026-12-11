"""AI 生图工具的原消息明确意图检测测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_comfy_bridge.comfy_bridge_intent import (  # noqa: E402
    has_explicit_image_request,
)


class ExplicitImageRequestTests(unittest.TestCase):
    def test_accepts_direct_chinese_requests(self) -> None:
        for message in (
            "帮我画一只猫",
            "请画一张赛博朋克城市",
            "生成一张写实少女",
            "来一张海边日落",
            "我想画一只蓝色头发的少女",
            "给我生成一幅水墨山水",
            "画只柴犬",
            "生图 一只猫",
            "生成图片",
            "画图",
            "能帮我画一只猫吗",
            "请帮我画一张雪地白狐",
            "请你画一张猫",
            "能给我画一张猫",
            "你好，请帮我画一张猫",
            "我想要画一只猫",
            "请画一只猫，谢谢",
            "请画这张图",
        ):
            with self.subTest(message=message):
                self.assertTrue(has_explicit_image_request(message))

    def test_accepts_direct_english_requests(self) -> None:
        for message in (
            "draw a cat",
            "Please draw me a cyberpunk city",
            "generate an image of a cat",
            "create a picture of a sunset",
            "make an illustration of a robot",
            "paint a landscape",
            "can you draw a cat?",
            "I want you to draw a blue-haired girl",
            "Please generate an image of a snow fox",
            "Can you draw a cat?",
            "Please help me draw a cat",
            "help me draw a cat",
            "I want to draw a cat",
            "Could you please kindly draw a cat?",
        ):
            with self.subTest(message=message):
                self.assertTrue(has_explicit_image_request(message))

    def test_rejects_usage_questions_and_discussion(self) -> None:
        for message in (
            "生图怎么用",
            "/生图用法",
            "文生图参数有哪些",
            "画图怎么画",
            "how to draw a cat",
            "explain image generation",
            "what is an image",
            "我们在讨论画图",
            "聊聊画图",
            "这张画好看吗",
            "他画了一只猫",
            "刚才那张图不错",
            "如果画一只猫会怎样",
            "比如画一只猫",
            "I like to draw cats",
            "we discussed drawing a cat",
            "I can draw cats.",
            "我计划周末，画一张小猫。",
            "我今天画了一张猫。",
            "我会画猫。",
            "This is a drawing of a cat.",
        ):
            with self.subTest(message=message):
                self.assertFalse(has_explicit_image_request(message))

    def test_rejects_quoted_and_negated_requests(self) -> None:
        for message in (
            "他说“帮我画一只猫”",
            "「画一只猫」",
            'someone said "draw a cat"',
            "Say 'draw a cat'.",
            "> draw a cat",
            "`帮我画一只猫`",
            "```\n画一只猫\n```",
            "不要画猫",
            "别帮我生成图片",
            "不用画了",
            "我不想画一只猫",
            "don't draw a cat",
            "do not generate an image",
            "no need to make a picture",
        ):
            with self.subTest(message=message):
                self.assertFalse(has_explicit_image_request(message))

    def test_rejects_implicit_or_empty_messages(self) -> None:
        for message in (
            "",
            "   ",
            "今天天气不错",
            "你觉得这张图怎么样",
            "帮我看看这张图",
            "画",
            "帮我画",
            "这张 画好看吗",
        ):
            with self.subTest(message=message):
                self.assertFalse(has_explicit_image_request(message))


class SkillFileTests(unittest.TestCase):
    def test_builtin_skill_has_required_frontmatter_and_guidance(self) -> None:
        path = (
            Path(__file__).resolve().parents[1]
            / "skills"
            / "comfy-bridge-image"
            / "SKILL.md"
        )
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        frontmatter = text.split("---", 2)[1]
        self.assertIn("name: comfy-bridge-image", frontmatter)
        description_line = next(
            line
            for line in frontmatter.splitlines()
            if line.startswith("description:")
        )
        self.assertGreater(len(description_line.split(":", 1)[1].strip()), 10)
        self.assertIn("comfy_bridge_generate_image", text)
        self.assertIn("异步", text)
        self.assertIn("明确", text)
        # 原始消息只授权触发；AI 可自主改写提示词、选模型档位并生成负面词。
        for token in (
            "自主",
            "重写",
            "翻译",
            "约束",
            "负面词",
            "realvisxl",
            "fast-hands",
            "动漫",
            "写实",
        ):
            self.assertIn(token, text)
        self.assertNotIn("/生图用法", frontmatter)


if __name__ == "__main__":
    unittest.main()
