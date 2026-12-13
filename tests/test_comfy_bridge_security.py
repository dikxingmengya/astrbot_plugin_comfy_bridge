from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_comfy_bridge.comfy_bridge_security import (  # noqa: E402
    GENERATE_PARAM_HELP,
    GENERATE_USAGE,
    MAX_CAPABILITIES,
    USAGE_COMMAND,
    GenerateCommandError,
    bearer_token_matches,
    build_generate_error,
    build_usage_hint,
    build_usage_index,
    contains_cjk,
    detect_image_mime,
    extract_prompt,
    is_loopback_host,
    is_loopback_url,
    is_status_command,
    is_user_allowed,
    needs_prompt_rewrite,
    official_account_allowed,
    parse_capabilities,
    parse_generate_command,
    parse_list_page,
    parse_list_page_request,
    parse_official_accounts,
    parse_usage_request,
    parse_whitelist,
    validate_token,
)

TOKEN = "0123456789abcdef0123456789abcdef"


class PromptLanguageTests(unittest.TestCase):
    """底模只认英文：中文/长句必须先被识别出来再整理。"""

    def test_contains_cjk_detects_chinese_japanese_and_hangul(self) -> None:
        self.assertTrue(contains_cjk("一只白猫"))
        self.assertTrue(contains_cjk("blue-haired 少女"))
        self.assertTrue(contains_cjk("ねこ"))
        self.assertTrue(contains_cjk("고양이"))
        self.assertFalse(contains_cjk("1girl, white hair, playing piano"))
        self.assertFalse(contains_cjk(""))
        self.assertFalse(contains_cjk(None))
        # 全角标点不算文字，不需要翻译。
        self.assertFalse(contains_cjk("cat，dog"))

    def test_needs_prompt_rewrite_covers_cjk_and_long_prose(self) -> None:
        self.assertTrue(needs_prompt_rewrite("一只白猫"))
        self.assertTrue(
            needs_prompt_rewrite("a cat sitting on a windowsill looking outside")
        )
        self.assertFalse(needs_prompt_rewrite("1girl, white hair, smile"))
        self.assertFalse(needs_prompt_rewrite(""))
        self.assertFalse(needs_prompt_rewrite("   "))


class WhitelistTests(unittest.TestCase):
    def test_blank_whitelist_is_disabled_not_open(self) -> None:
        self.assertEqual(parse_whitelist(""), set())
        self.assertEqual(parse_whitelist("  \n,，;；\t"), set())
        self.assertFalse(is_user_allowed("12345", parse_whitelist("")))
        self.assertFalse(is_user_allowed("", set()))

    def test_mixed_separators(self) -> None:
        parsed = parse_whitelist("10001\n10002, 10003，10004;10005；10006")
        self.assertEqual(
            parsed, {"10001", "10002", "10003", "10004", "10005", "10006"}
        )

    def test_exact_match_only(self) -> None:
        allowed = parse_whitelist("10001")
        self.assertTrue(is_user_allowed("10001", allowed))
        self.assertTrue(is_user_allowed(10001, allowed))
        self.assertFalse(is_user_allowed("100010", allowed))
        self.assertFalse(is_user_allowed("1000", allowed))


class PromptTests(unittest.TestCase):
    def test_prompt_with_space_and_colon(self) -> None:
        self.assertEqual(extract_prompt("生图 一只猫"), "一只猫")
        self.assertEqual(extract_prompt("/生图 一只猫"), "一只猫")
        self.assertEqual(extract_prompt("／生图：一只猫"), "一只猫")
        self.assertEqual(extract_prompt("生图\n第一行\n第二行"), "第一行\n第二行")

    def test_status_is_not_a_generate_command(self) -> None:
        self.assertEqual(extract_prompt("/生图状态"), "")
        self.assertFalse(extract_prompt("生图状态"))
        self.assertTrue(is_status_command("/生图状态"))
        self.assertFalse(is_status_command("/生图 状态"))

    def test_command_without_prompt(self) -> None:
        self.assertEqual(extract_prompt("/生图"), "")
        self.assertEqual(extract_prompt("/生图   "), "")
        self.assertEqual(extract_prompt(""), "")
        self.assertEqual(extract_prompt(None), "")

    def test_list_page_parser(self) -> None:
        self.assertEqual(parse_list_page("/生图列表"), 1)
        self.assertEqual(parse_list_page("生图列表"), 1)
        self.assertEqual(parse_list_page("/生图列表 2"), 2)
        self.assertEqual(parse_list_page("生图列表\t12"), 12)
        self.assertEqual(parse_list_page("／生图列表 3"), 3)
        self.assertIsNone(parse_list_page("/生图列表 0"))
        self.assertIsNone(parse_list_page("/生图列表 -1"))
        self.assertIsNone(parse_list_page("/生图列表 abc"))
        self.assertIsNone(parse_list_page("/生图列表 2 3"))
        self.assertIsNone(parse_list_page("/生图列表2"))
        self.assertIsNone(parse_list_page("/生图 2"))
        self.assertIsNone(parse_list_page("/生图状态"))
        self.assertIsNone(parse_list_page(None))

    def test_list_page_request_reports_specific_errors(self) -> None:
        self.assertEqual(parse_list_page_request("/生图列表"), (1, None))
        self.assertEqual(parse_list_page_request("/生图列表 3"), (3, None))
        for message in (
            "/生图列表 0",
            "/生图列表 -1",
            "/生图列表 abc",
            "/生图列表 2 3",
            "/生图列表2",
        ):
            with self.subTest(message=message):
                page, error = parse_list_page_request(message)
                self.assertIsNone(page)
                self.assertIsNotNone(error)
                assert error is not None
                self.assertIn("页码不合法", error)
                # 只带出错片段，不回显完整指令/提示词。
                self.assertNotIn("/生图列表", error)

        _page, zero_error = parse_list_page_request("/生图列表 0")
        self.assertIn("页码从 1 开始", zero_error or "")
        _page, text_error = parse_list_page_request("/生图列表 abc")
        self.assertIn("abc", text_error or "")
        self.assertIn("从 1 开始的整数", text_error or "")

        # 超过 Python int() 十进制位数上限的全数字页码也必须走错误详情，
        # 不能抛 ValueError 穿透到 handler。
        huge = "9" * 5000
        page, huge_error = parse_list_page_request(f"/生图列表 {huge}")
        self.assertIsNone(page)
        self.assertIsNotNone(huge_error)
        assert huge_error is not None
        self.assertIn("需要从 1 开始的整数", huge_error)
        self.assertLessEqual(len(huge_error), 64)


class AuthTests(unittest.TestCase):
    def test_token_validation(self) -> None:
        self.assertEqual(validate_token(TOKEN), TOKEN)
        with self.assertRaises(ValueError):
            validate_token("too-short")
        with self.assertRaises(ValueError):
            validate_token(TOKEN + " ")
        with self.assertRaises(ValueError):
            validate_token(TOKEN + "\n")

    def test_bearer_matching(self) -> None:
        self.assertTrue(bearer_token_matches(f"Bearer {TOKEN}", TOKEN))
        self.assertTrue(bearer_token_matches(f"bearer   {TOKEN}", TOKEN))
        self.assertFalse(bearer_token_matches(f"Basic {TOKEN}", TOKEN))
        self.assertFalse(bearer_token_matches(f"Bearer {TOKEN}x", TOKEN))
        self.assertFalse(bearer_token_matches(f"Bearer {TOKEN[:-1]}", TOKEN))
        self.assertFalse(bearer_token_matches("Bearer ", TOKEN))
        self.assertFalse(bearer_token_matches(None, TOKEN))
        self.assertFalse(bearer_token_matches(f"Bearer {TOKEN}", ""))


class LoopbackTests(unittest.TestCase):
    def test_hosts(self) -> None:
        for host in ("127.0.0.1", "127.10.0.2", "::1", "[::1]", "localhost", "LOCALHOST."):
            self.assertTrue(is_loopback_host(host), host)
        for host in ("0.0.0.0", "192.168.1.2", "example.com", "localhost.example.com", ""):
            self.assertFalse(is_loopback_host(host), host)

    def test_urls(self) -> None:
        for url in (
            "http://127.0.0.1:8765",
            "https://localhost:8765",
            "https://[::1]:8765/",
        ):
            self.assertTrue(is_loopback_url(url), url)
        for url in (
            "http://example.com:8765",
            "https://10.0.0.2:8765",
            "ftp://127.0.0.1:8765",
            "not a url",
            "",
        ):
            self.assertFalse(is_loopback_url(url), url)


class ImageTests(unittest.TestCase):
    def test_png_and_jpeg(self) -> None:
        self.assertEqual(detect_image_mime(b"\x89PNG\r\n\x1a\nrest"), "image/png")
        self.assertEqual(detect_image_mime(b"\xff\xd8\xff\xe0rest"), "image/jpeg")
        self.assertIsNone(detect_image_mime(b"GIF89a"))
        self.assertIsNone(detect_image_mime(b"<html>"))


class GenerateCommandParserTests(unittest.TestCase):
    def parse(self, text: str):
        parsed = parse_generate_command(text)
        self.assertIsNotNone(parsed, text)
        assert parsed is not None
        return parsed

    def assert_usage_error(self, text: str, detail: str = "") -> None:
        with self.assertRaises(GenerateCommandError) as ctx:
            parse_generate_command(text)
        message = str(ctx.exception)
        self.assertIn(build_usage_hint("文生图"), message)
        self.assertIn(f"{USAGE_COMMAND} ? 文生图", message)
        # 只回具体错处，不再把整段 GENERATE_USAGE / 参数表塞进错误。
        self.assertNotIn(GENERATE_USAGE.splitlines()[0], message)
        self.assertNotIn("短开关：", message)
        if detail:
            self.assertIn(detail, message)

    def test_defaults_and_generate_alias(self) -> None:
        for text in (
            "/文生图 一只猫",
            "/生图 一只猫",
            "文生图 一只猫",
            "／文生图：一只猫",
        ):
            with self.subTest(text=text):
                parsed = self.parse(text)
                self.assertEqual(parsed.prompt, "一只猫")
                self.assertEqual(parsed.negative, "")
                self.assertEqual(parsed.model, "v4")
                self.assertEqual(parsed.profile, "fast-hands")
                self.assertTrue(parsed.system_prompt)

        self.assertEqual(self.parse("/生图 一只猫").command, "生图")
        self.assertEqual(self.parse("/文生图 一只猫").command, "文生图")

    def test_long_and_short_flags_combine(self) -> None:
        long_form = self.parse(
            "/文生图 --model v3.1 --profile hd-hands --no-system 少女"
        )
        short_form = self.parse("/文生图 -v31 -hd-hands -no-system 少女")
        for parsed in (long_form, short_form):
            self.assertEqual(parsed.prompt, "少女")
            self.assertEqual(parsed.model, "v3.1")
            self.assertEqual(parsed.profile, "hd-hands")
            self.assertFalse(parsed.system_prompt)

        combined = self.parse("/文生图 -v4 -fast -no-system 少女")
        self.assertEqual(combined.model, "v4")
        self.assertEqual(combined.profile, "fast")
        self.assertFalse(combined.system_prompt)

        self.assertEqual(self.parse("/文生图 -fast-hands x").profile, "fast-hands")
        self.assertEqual(self.parse("/文生图 -realvisxl x").profile, "fast")

    def test_realvisxl_defaults_fast_and_rejects_other_profiles(self) -> None:
        default = self.parse("/文生图 --model realvisxl 写实少女")
        self.assertEqual(default.model, "realvisxl")
        self.assertEqual(default.profile, "fast")
        self.assertEqual(default.prompt, "写实少女")

        explicit = self.parse("/文生图 -realvisxl -fast 写实")
        self.assertEqual(explicit.profile, "fast")
        explicit_long = self.parse(
            "/文生图 --model realvisxl --profile fast 写实"
        )
        self.assertEqual(explicit_long.profile, "fast")

        for text in (
            "/文生图 --model realvisxl --profile fast-hands x",
            "/文生图 --model realvisxl --profile hd-hands x",
            "/文生图 -realvisxl -fast-hands x",
            "/文生图 -realvisxl -hd-hands x",
            "/文生图 --profile hd-hands --model realvisxl x",
        ):
            with self.subTest(text=text):
                self.assert_usage_error(text, "realvisxl")

    def test_negative_separator_variants_and_raw_negative(self) -> None:
        for text in ("/文生图 少女 -模糊", "/文生图 少女 - 模糊"):
            with self.subTest(text=text):
                parsed = self.parse(text)
                self.assertEqual(parsed.prompt, "少女")
                self.assertEqual(parsed.negative, "模糊")

        for text in ("/文生图 -模糊", "/文生图 - 模糊"):
            with self.subTest(text=text):
                parsed = self.parse(text)
                self.assertEqual(parsed.prompt, "")
                self.assertEqual(parsed.negative, "模糊")

        # 负面文本原样保留，只做首尾空白清理，绝不二次解析。
        raw = self.parse("/文生图 少女 - 模糊 - 低质量,多余手指")
        self.assertEqual(raw.prompt, "少女")
        self.assertEqual(raw.negative, "模糊 - 低质量,多余手指")

        # 负面里即使出现像参数的 --token 也原样保留。
        raw_flag = self.parse("/文生图 少女 - --looks-like-flag")
        self.assertEqual(raw_flag.negative, "--looks-like-flag")

    def test_in_token_hyphen_is_not_a_negative_separator(self) -> None:
        parsed = self.parse("/文生图 blue-haired 少女")
        self.assertEqual(parsed.prompt, "blue-haired 少女")
        self.assertEqual(parsed.negative, "")

        # 没有空白的连字符仍是正文的一部分。
        attached = self.parse("/文生图 少女-fast")
        self.assertEqual(attached.prompt, "少女-fast")
        self.assertEqual(attached.negative, "")

        mixed = self.parse("/文生图 blue-haired 少女 -模糊")
        self.assertEqual(mixed.prompt, "blue-haired 少女")
        self.assertEqual(mixed.negative, "模糊")

    def test_only_exact_short_switches_before_body_are_flags(self) -> None:
        # 正文开始后，精确短开关名也按负面文本处理。
        after_body = self.parse("/文生图 少女 -fast")
        self.assertEqual(after_body.prompt, "少女")
        self.assertEqual(after_body.negative, "fast")
        self.assertEqual(after_body.profile, "fast-hands")

        # 正文前的 -fast 是档位参数。
        before_body = self.parse("/文生图 -fast 少女")
        self.assertEqual(before_body.prompt, "少女")
        self.assertEqual(before_body.profile, "fast")

        # 普通单连字符/中文不是参数，而是仅负面写法。
        chinese = self.parse("/文生图 -写实 少女")
        self.assertEqual(chinese.prompt, "")
        self.assertEqual(chinese.negative, "写实 少女")

    def test_duplicate_unknown_and_misplaced_flags_report_usage(self) -> None:
        for text in (
            "/文生图 --unknown 少女",
            "/文生图 --model v4 --model v3.1 少女",
            "/文生图 -v4 -v31 少女",
            "/文生图 --model v4 -v4 少女",
            "/文生图 --no-system --no-system 少女",
            "/文生图 --model 少女",  # 缺少取值
            "/文生图 --model 写实 少女",  # 中文取值不支持
            "/文生图 --profile 快速 少女",
            "/文生图 少女 --model v4",  # 参数放到正文后
            "/文生图 少女 --unknown",
            "/文生图 少女 -- 模糊",
        ):
            with self.subTest(text=text):
                self.assert_usage_error(text)

    def test_duplicate_and_invalid_value_messages_are_specific(self) -> None:
        cases = {
            "/文生图 --model v4 --model v3.1 少女": "参数重复：--model",
            "/文生图 --model v4 -v4 少女": "参数重复：-v4",
            "/文生图 --no-system --no-system 少女": "参数重复：--no-system",
            "/文生图 --model 写实 少女": "--model 取值不合法：写实",
            "/文生图 --profile 快速 少女": "--profile 取值不合法：快速",
            "/文生图 --unknown 少女": "未知参数：--unknown",
        }
        for message, detail in cases.items():
            with self.subTest(message=message):
                with self.assertRaises(GenerateCommandError) as ctx:
                    parse_generate_command(message)
                text = str(ctx.exception)
                self.assertTrue(ctx.exception.detail.startswith(detail))
                self.assertIn(detail, text)
                self.assertIn("/生图用法 ? 文生图", text)
                self.assertNotIn("少女", text)
                self.assertNotIn("完整", text)

    def test_missing_value_before_known_option_is_reported_as_missing(self) -> None:
        cases = (
            "/文生图 --model --no-system 少女",
            "/文生图 --model --model v4 少女",
            "/文生图 --profile -fast 少女",
            "/文生图 --profile --no-system 少女",
        )
        for message in cases:
            with self.subTest(message=message):
                with self.assertRaises(GenerateCommandError) as ctx:
                    parse_generate_command(message)
                detail = ctx.exception.detail
                self.assertIn("缺少取值", detail)
                self.assertNotIn("取值不合法", detail)
                self.assertNotIn("少女", detail)

        # 真正缺值、非法值和合法取值保持原行为。
        for message, expected in (
            ("/文生图 --model", "缺少取值"),
            ("/文生图 --model 写实 少女", "取值不合法：写实"),
            ("/文生图 --model v4 少女", ""),
        ):
            with self.subTest(message=message):
                if not expected:
                    self.assertEqual(
                        parse_generate_command(message).model, "v4"
                    )
                    continue
                with self.assertRaises(GenerateCommandError) as ctx:
                    parse_generate_command(message)
                self.assertIn(expected, ctx.exception.detail)

    def test_empty_prompt_and_non_generate_commands(self) -> None:
        for text in ("/文生图", "/生图", "/文生图 --model v4", "/文生图 --no-system"):
            with self.subTest(text=text):
                self.assert_usage_error(text)

        for text in (
            "/生图状态",
            "/生图列表",
            "/生图列表 2",
            "/生图菜单",
            "/生图参数",
            "/文生图参数",
            "/文生图状态",
            "生图列表",
            "",
            None,
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_generate_command(text))

    def test_extract_prompt_uses_new_parser(self) -> None:
        self.assertEqual(extract_prompt("/生图 一只猫"), "一只猫")
        self.assertEqual(extract_prompt("/文生图 --model v3.1 一只猫"), "一只猫")
        self.assertEqual(extract_prompt("/文生图 少女 -模糊"), "少女")
        self.assertEqual(extract_prompt("/文生图 -模糊"), "")
        self.assertEqual(extract_prompt("/文生图 --unknown 猫"), "")


class ParameterHelpTests(unittest.TestCase):
    def test_help_documents_defaults_flags_tiers_and_negative_forms(self) -> None:
        text = GENERATE_PARAM_HELP

        self.assertIn("默认 v4 + fast-hands + 系统质量词", text)
        self.assertIn("所有参数写在提示词前面", text)

        for token in (
            "--model",
            "--profile",
            "--no-system",
            "v4|v3.1|realvisxl",
            "fast|fast-hands|hd-hands",
            "-v4",
            "-v31",
            "-realvisxl",
            "-fast",
            "-fast-hands",
            "-hd-hands",
            "-no-system",
        ):
            self.assertIn(token, text)

        self.assertIn("v4、v3.1 均支持 fast / fast-hands / hd-hands 三档", text)
        self.assertIn("realvisxl 仅支持 fast", text)
        self.assertIn("正文后写 -模糊 或 - 模糊", text)
        self.assertIn("仅负面写 /文生图 -模糊 或 /文生图 - 模糊", text)
        self.assertIn("blue-haired 不会被拆开", text)

        # 至少一条短例 + 一条长例，且示例都把参数放在提示词前面。
        self.assertIn("短例：/文生图 -v31 -fast-hands 少女 -模糊", text)
        self.assertIn(
            "长例：/文生图 --model v3.1 --profile fast --no-system "
            "blue-haired 少女 - 模糊,低质量",
            text,
        )

    def test_usage_errors_point_to_usage_command_not_full_help(self) -> None:
        with self.assertRaises(GenerateCommandError) as ctx:
            parse_generate_command("/文生图 --unknown 少女")
        message = str(ctx.exception)
        self.assertIn("未知参数：--unknown", message)
        self.assertIn("/生图用法 ? 文生图", message)
        self.assertNotIn("少女", message)
        self.assertNotIn("--profile", message)
        self.assertNotIn("GENERATE", message)

    def test_generate_error_builder_is_concise_and_copyable(self) -> None:
        text = build_generate_error("提示词不能为空")
        self.assertEqual(
            text,
            "提示词不能为空\n查看用法：/生图用法 ? 文生图",
        )
        self.assertNotIn(GENERATE_PARAM_HELP, text)
        self.assertEqual(build_usage_hint("/生图列表"), "查看用法：/生图用法 ? 生图列表")


class UsageCommandTests(unittest.TestCase):
    def test_bare_index_lists_every_user_command(self) -> None:
        index = build_usage_index()
        for command in (
            "/文生图",
            "/生图",
            "/生图菜单",
            "/文生图菜单",
            "/生图列表",
            "/生图状态",
            "/生图参数",
            "/文生图参数",
            "/生图用法",
            "/文生图用法",
        ):
            self.assertIn(command, index)
        self.assertIn("提交文生图任务", index)
        self.assertIn("打开生图快捷菜单", index)
        self.assertIn("页码从 1 开始", index)
        self.assertIn(f"{USAGE_COMMAND} ?", index)

        for text in ("/生图用法", "生图用法", "/生图用法 ?", "/生图用法 ？"):
            with self.subTest(text=text):
                request = parse_usage_request(text)
                self.assertIsNotNone(request)
                assert request is not None
                self.assertTrue(request.is_index)
                self.assertEqual(request.reply_text(), index)
                self.assertEqual(request.command, "")

    def test_generate_detail_reuses_parameter_help(self) -> None:
        for text in (
            "/生图用法 文生图",
            "/生图用法 ? 文生图",
            "/生图用法 ?文生图",
            "/生图用法 /文生图",
            "/生图用法 生图",
            "/生图用法 ? /生图",
        ):
            with self.subTest(text=text):
                request = parse_usage_request(text)
                self.assertIsNotNone(request)
                assert request is not None
                self.assertEqual(request.command, "文生图")
                self.assertEqual(request.reply_text(), GENERATE_PARAM_HELP)

    def test_every_listed_command_resolves_to_detail(self) -> None:
        targets = {
            "生图菜单": "打开生图快捷菜单",
            "/文生图菜单": "打开生图快捷菜单",
            "生图列表": "页码",
            "/生图状态": "工作器在线情况",
            "生图参数": "完整文生图参数说明",
            "/文生图参数": "完整文生图参数说明",
            "生图用法": "列出全部用户指令",
            "/文生图用法": "列出全部用户指令",
        }
        for target, marker in targets.items():
            with self.subTest(target=target):
                request = parse_usage_request(f"/生图用法 ? {target}")
                self.assertIsNotNone(request)
                assert request is not None
                self.assertFalse(request.is_index)
                self.assertTrue(request.command)
                self.assertIn(marker, request.reply_text())

    def test_unknown_target_is_short_and_clipped(self) -> None:
        request = parse_usage_request("/生图用法 ? 不存在的指令")
        self.assertIsNotNone(request)
        assert request is not None
        self.assertTrue(request.unknown_target)
        self.assertEqual(
            request.error_detail, "未知的用法目标：不存在的指令。"
        )
        text = request.reply_text()
        self.assertTrue(text.startswith(request.error_detail or ""))
        self.assertIn(
            "查看用法：/生图用法 ? 生图用法", text
        )
        self.assertNotIn("发送 ", text)
        self.assertNotIn("--model", text)

        long_request = parse_usage_request("/生图用法 " + "x" * 100)
        assert long_request is not None
        self.assertLessEqual(len(long_request.unknown_target), 32)
        self.assertNotIn("x" * 33, long_request.reply_text())
        self.assertLessEqual(len(long_request.error_detail or ""), 64)

    def test_non_usage_messages_are_not_taken_over(self) -> None:
        for text in (
            "/生图 文生图",
            "/生图状态",
            "/生图用法abc",
            "/未知指令",
            "",
            None,
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_usage_request(text))


class CapabilityParserTests(unittest.TestCase):
    def test_capabilities_optional_and_deduplicated(self) -> None:
        self.assertEqual(parse_capabilities(None), ())
        self.assertEqual(parse_capabilities([]), ())
        self.assertEqual(
            parse_capabilities(
                ["anime_presets_v1", "future_thing", "anime_presets_v1"]
            ),
            ("anime_presets_v1", "future_thing"),
        )

    def test_capabilities_validation(self) -> None:
        invalid = [
            "anime_presets_v1",
            {},
            [1],
            [""],
            [" anime_presets_v1"],
            ["anime_presets_v1 "],
            ["line\nbreak"],
            ["x" * 65],
            ["anime_presets_v1"] * (MAX_CAPABILITIES + 1),
        ]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_capabilities(value)


class OfficialAccountConfigTests(unittest.TestCase):
    def test_empty_config_keeps_legacy_whitelist_mode(self) -> None:
        for raw in (None, "", [], ()):
            with self.subTest(raw=raw):
                parsed = parse_official_accounts(raw)
                self.assertIsNone(parsed.accounts)
                self.assertEqual(parsed.diagnostics, ())

    def test_valid_accounts_are_scoped_by_platform_id(self) -> None:
        parsed = parse_official_accounts(
            [
                {
                    "__template_key": "qq_official_account",
                    "platform_id": "QQBot",
                    "enable": True,
                    "user_openids": "OPENID-A\nOPENID-B",
                },
                {
                    "__template_key": "qq_official_account",
                    "platform_id": "DeepSeek",
                    "enable": True,
                    "user_openids": "OPENID-A",
                },
            ]
        )
        assert parsed.accounts is not None
        self.assertEqual(set(parsed.accounts), {"QQBot", "DeepSeek"})
        self.assertTrue(
            official_account_allowed(parsed, "QQBot", "OPENID-B")
        )
        self.assertFalse(
            official_account_allowed(parsed, "QQBot", "OPENID-C")
        )
        self.assertFalse(
            official_account_allowed(parsed, "DeepSeek", "OPENID-B")
        )
        self.assertFalse(
            official_account_allowed(parsed, "Unknown", "OPENID-A")
        )

    def test_duplicate_missing_disabled_and_empty_are_safely_rejected(self) -> None:
        cases = [
            (
                [
                    {"platform_id": "QQBot", "user_openids": "SECRET-OPENID-1"},
                    {"platform_id": "QQBot", "user_openids": "SECRET-OPENID-2"},
                ],
                "重复",
            ),
            (
                [
                    {"platform_id": "", "user_openids": "SECRET-OPENID-3"},
                ],
                "缺少合法适配器 ID",
            ),
            (
                [
                    {"platform_id": "QQBot", "enable": False, "user_openids": "SECRET-OPENID-4"},
                ],
                "已禁用",
            ),
            (
                [
                    {"platform_id": "QQBot", "user_openids": ""},
                ],
                "缺少 OpenID 白名单",
            ),
            (
                "not-a-list-SECRET-OPENID-5",
                "不是列表",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                parsed = parse_official_accounts(raw)
                assert parsed.accounts is not None
                self.assertEqual(parsed.accounts, {})
                self.assertTrue(
                    any(expected in item for item in parsed.diagnostics)
                )
                # 诊断不得回显 OpenID。
                joined = "\n".join(parsed.diagnostics)
                self.assertNotIn("SECRET-OPENID", joined)
                self.assertNotIn("OPENID-1", joined)

    def test_non_ascii_platform_id_is_rejected(self) -> None:
        parsed = parse_official_accounts(
            [
                {
                    "platform_id": "QQ\u200bBot",
                    "user_openids": "OPENID-A",
                }
            ]
        )
        assert parsed.accounts is not None
        self.assertEqual(parsed.accounts, {})
        self.assertTrue(parsed.diagnostics)


if __name__ == "__main__":
    unittest.main()
