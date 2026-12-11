"""公开结果链接、预览缩略图与下载访问控制的测试。

不连接 QQ、不访问外网：HTTP 部分只在 127.0.0.1 的临时 aiohttp 服务上运行，
公开 URL 前缀使用示例 HTTPS 域名，仅取 path/query 回本地服务验证签名与字节。
"""

from __future__ import annotations

import asyncio
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from aiohttp import ClientSession

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from PIL import Image, PngImagePlugin  # noqa: E402

from astrbot_plugin_comfy_bridge import comfy_bridge_public as public  # noqa: E402
from astrbot_plugin_comfy_bridge import comfy_bridge_queue as queue_module  # noqa: E402
from astrbot_plugin_comfy_bridge.comfy_bridge_public import (  # noqa: E402
    DOWNLOAD_PURPOSE,
    PREVIEW_PURPOSE,
    PreviewUnavailable,
    PublicLinkConfigError,
    PublicLinkSigner,
    build_preview_thumbnail,
    normalize_public_result_base_url,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_queue import (  # noqa: E402
    AmbiguousTaskId,
    BridgeTaskQueue,
    ResultUnavailable,
    TaskNotFound,
    TaskResultNotReady,
)
from astrbot_plugin_comfy_bridge.comfy_bridge_security import (  # noqa: E402
    DownloadCommandError,
    parse_download_request,
)
from astrbot_plugin_comfy_bridge import comfy_bridge_server as server_module  # noqa: E402
from astrbot_plugin_comfy_bridge.comfy_bridge_server import (  # noqa: E402
    BridgeServer,
)

TOKEN = "0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TASK_ID = "0123456789abcdef0123456789abcdef"


class FakeClock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def make_png(
    *,
    size: tuple[int, int] = (800, 400),
    color: str = "red",
    metadata: bool = False,
) -> bytes:
    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    info = None
    exif = None
    icc_profile = None
    if metadata:
        info = PngImagePlugin.PngInfo()
        info.add_text("secret-original-metadata", "should-not-leak")
        info.add_text("author", "original-owner")
        exif = Image.Exif()
        exif[0x010E] = "secret-exif-description"
        icc_profile = b"FAKE-ICC-PROFILE-MARKER"
    image.save(
        buffer,
        format="PNG",
        pnginfo=info,
        exif=exif,
        icc_profile=icc_profile,
    )
    return buffer.getvalue()


class PublicLinkConfigTests(unittest.TestCase):
    def test_normalizes_https_prefix(self) -> None:
        self.assertEqual(
            normalize_public_result_base_url(
                "  https://bot.example.com/comfy-bridge/  "
            ),
            "https://bot.example.com/comfy-bridge",
        )
        self.assertEqual(
            normalize_public_result_base_url("https://example.com"),
            "https://example.com",
        )
        self.assertEqual(normalize_public_result_base_url(""), "")
        self.assertEqual(normalize_public_result_base_url(None), "")

    def test_rejects_non_https_credentials_query_and_unsafe_paths(self) -> None:
        invalid = [
            "http://example.com/comfy",
            "ftp://example.com/comfy",
            "https://user:pass@example.com/comfy",
            "https://example.com/comfy?x=1",
            "https://example.com/comfy#frag",
            "https://example.com/a b",
            "https://example.com/..",
            "https://example.com/(x)",
            "https://example.com/\"x\"",
            "https:///missing-host",
        ]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(PublicLinkConfigError):
                    normalize_public_result_base_url(value)


class PublicLinkSignerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.signer = PublicLinkSigner(
            "https://bot.example.com/comfy-bridge",
            secret=b"s" * 32,
            clock=self.clock,
        )

    def _query(self, link) -> tuple[str, str]:
        parts = urlsplit(link.url)
        from urllib.parse import parse_qs

        query = parse_qs(parts.query)
        return query["exp"][0], query["sig"][0]

    def test_preview_and_download_are_purpose_bound(self) -> None:
        preview = self.signer.build_link(PREVIEW_PURPOSE, TASK_ID)
        download = self.signer.build_link(DOWNLOAD_PURPOSE, TASK_ID)
        assert preview is not None and download is not None
        self.assertIn("/v1/public/preview/", preview.url)
        self.assertIn("/v1/public/download/", download.url)

        preview_exp, preview_sig = self._query(preview)
        download_exp, download_sig = self._query(download)
        self.assertTrue(
            self.signer.verify(
                PREVIEW_PURPOSE, TASK_ID, preview_exp, preview_sig
            )
        )
        self.assertTrue(
            self.signer.verify(
                DOWNLOAD_PURPOSE, TASK_ID, download_exp, download_sig
            )
        )
        # 预览签名不能当下载签名，反之亦然。
        self.assertFalse(
            self.signer.verify(
                DOWNLOAD_PURPOSE, TASK_ID, preview_exp, preview_sig
            )
        )
        self.assertFalse(
            self.signer.verify(
                PREVIEW_PURPOSE, TASK_ID, download_exp, download_sig
            )
        )

    def test_expired_and_tampered_links_are_rejected(self) -> None:
        link = self.signer.build_link(PREVIEW_PURPOSE, TASK_ID)
        assert link is not None
        exp, sig = self._query(link)
        self.clock.advance(public.PREVIEW_TTL_SECONDS + 1)
        self.assertFalse(
            self.signer.verify(PREVIEW_PURPOSE, TASK_ID, exp, sig)
        )
        # 过期后即使签名正确也不再通过。
        self.clock = FakeClock()
        self.signer._clock = self.clock  # type: ignore[attr-defined]
        self.assertFalse(
            self.signer.verify(
                PREVIEW_PURPOSE, TASK_ID, exp, sig + "x"
            )
        )
        self.assertFalse(
            self.signer.verify(PREVIEW_PURPOSE, TASK_ID, str(int(exp) + 1), sig)
        )

    def test_unicode_and_wrong_length_signatures_never_raise(self) -> None:
        link = self.signer.build_link(PREVIEW_PURPOSE, TASK_ID)
        assert link is not None
        exp, sig = self._query(link)
        for bad_signature in (
            "签名",
            "é" * 43,
            sig[:-1],
            sig + "x",
            "x" * 43,
            "",
        ):
            with self.subTest(signature=bad_signature):
                # 未认证输入只能得到 False，不能把 hmac 的 TypeError 冒成 500。
                self.assertFalse(
                    self.signer.verify(
                        PREVIEW_PURPOSE, TASK_ID, exp, bad_signature
                    )
                )
        for bad_exp in (
            "١٢٣",
            "１２３",
            str(int(exp)) + "x",
            "9" * 13,
            "",
        ):
            with self.subTest(exp=bad_exp):
                self.assertFalse(
                    self.signer.verify(
                        PREVIEW_PURPOSE, TASK_ID, bad_exp, sig
                    )
                )

    def test_disabled_signer_never_builds_or_verifies(self) -> None:
        disabled = PublicLinkSigner(secret=b"s" * 32, clock=self.clock)
        self.assertFalse(disabled.enabled)
        self.assertIsNone(disabled.build_link(PREVIEW_PURPOSE, TASK_ID))
        self.assertFalse(
            disabled.verify(PREVIEW_PURPOSE, TASK_ID, "9999999999", "sig")
        )

    def test_public_path_match_is_exact(self) -> None:
        good = f"/v1/public/preview/{TASK_ID}"
        self.assertTrue(PublicLinkSigner.is_public_request_path(good))
        self.assertTrue(
            PublicLinkSigner.is_public_request_path(
                f"/v1/public/download/{TASK_ID}"
            )
        )
        for bad in (
            "/v1/status",
            f"/v1/public/other/{TASK_ID}",
            "/v1/public/preview/not-a-task",
            f"/v1/public/preview/{TASK_ID}/extra",
        ):
            with self.subTest(path=bad):
                self.assertFalse(PublicLinkSigner.is_public_request_path(bad))


class DownloadCommandParsingTests(unittest.TestCase):
    def test_short_and_full_ids_are_normalized(self) -> None:
        short = parse_download_request("/生图下载 0123ABCD")
        assert short is not None
        self.assertEqual(short.task_id, "0123abcd")
        self.assertTrue(short.short)

        full = parse_download_request(f"／生图下载：{TASK_ID.upper()}")
        assert full is not None
        self.assertEqual(full.task_id, TASK_ID)
        self.assertFalse(full.short)

    def test_invalid_or_extra_arguments_raise_friendly_detail(self) -> None:
        for message, expected in (
            ("/生图下载", "缺少任务 ID"),
            ("/生图下载 abc", "任务 ID 不合法"),
            ("/生图下载 0123abcd 4567", "不要附带其它参数"),
        ):
            with self.subTest(message=message):
                with self.assertRaises(DownloadCommandError) as caught:
                    parse_download_request(message)
                self.assertIn(expected, caught.exception.detail)
                self.assertNotIn("提示词", caught.exception.detail)

    def test_non_download_message_returns_none(self) -> None:
        self.assertIsNone(parse_download_request("/生图 一只猫"))
        self.assertIsNone(parse_download_request("/生图下载说明"))


class ThumbnailTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_is_bounded_and_strips_original_metadata(self) -> None:
        original = make_png(size=(800, 400), metadata=True)
        payload, width, height, mime = await build_preview_thumbnail(original)

        self.assertEqual((width, height), (512, 256))
        self.assertEqual(mime, "image/png")
        self.assertNotEqual(payload, original)
        # 确认原图确实带了这些元数据。
        self.assertIn(b"secret-original-metadata", original)
        self.assertIn(b"original-owner", original)
        self.assertIn(b"secret-exif-description", original)
        self.assertIn(b"iCCP", original)
        # 预览是全新像素图，不能继承 EXIF/ICC/PNG 文本。
        self.assertNotIn(b"secret-original-metadata", payload)
        self.assertNotIn(b"original-owner", payload)
        self.assertNotIn(b"secret-exif-description", payload)
        self.assertNotIn(b"iCCP", payload)
        self.assertNotIn(b"eXIf", payload)
        self.assertNotIn(b"tEXt", payload)
        with Image.open(io.BytesIO(payload)) as preview:
            self.assertEqual(preview.size, (512, 256))
            self.assertEqual(preview.format, "PNG")
            self.assertNotIn("exif", preview.info)
            self.assertNotIn("icc_profile", preview.info)

    async def test_missing_pillow_or_broken_image_degrades(self) -> None:
        with mock.patch.object(
            public, "_load_pillow", side_effect=ImportError("no pillow")
        ):
            with self.assertRaises(PreviewUnavailable):
                await build_preview_thumbnail(b"\x89PNG\r\n\x1a\nnot-real")

        with self.assertRaises(PreviewUnavailable):
            await build_preview_thumbnail(b"not-an-image")

        with self.assertRaises(PreviewUnavailable):
            await build_preview_thumbnail(b"")

        with self.assertRaises(PreviewUnavailable):
            await build_preview_thumbnail(Path(tempfile.gettempdir()) / "nope.png")


class QueueDownloadAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.clock = FakeClock(5000.0)
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.queue = BridgeTaskQueue(
            max_queue_size=4,
            max_pending_per_user=2,
            max_prompt_chars=50,
            task_timeout_seconds=100.0,
            lease_seconds=20.0,
            result_ttl_seconds=60.0,
            clock=self.clock,
            wall_clock=self.clock,
        )

    async def asyncTearDown(self) -> None:
        await self.queue.close()
        self.tmp.cleanup()

    def _png(self, name: str) -> Path:
        path = self.tmp_path / name
        path.write_bytes(b"\x89PNG\r\n\x1a\nqueue-image")
        return path

    async def _complete(self, user: str, prompt: str, name: str):
        task = await self.queue.enqueue(user, prompt)
        claim = await self.queue.claim(f"worker-{name}", 0)
        assert claim is not None
        path = self._png(name)
        await self.queue.complete(
            task.task_id,
            claim.lease_id,
            f"worker-{name}",
            path,
            path.stat().st_size,
            "image/png",
        )
        return task, path

    async def test_owner_short_id_full_id_and_other_user_isolation(self) -> None:
        task, _path = await self._complete("10001", "mine", "mine.png")

        by_full = await self.queue.resolve_download("10001", task.task_id)
        self.assertEqual(by_full.task_id, task.task_id)
        by_short = await self.queue.resolve_download(
            "10001", task.task_id[:8]
        )
        self.assertEqual(by_short.task_id, task.task_id)

        # 别人的完整编号/短编号都不能确认存在，更不能出现在错误里。
        for reference in (task.task_id, task.task_id[:8]):
            with self.subTest(reference=reference):
                with self.assertRaises(TaskNotFound):
                    await self.queue.resolve_download("10002", reference)
        with self.assertRaises(TaskNotFound):
            await self.queue.resolve_download("10001", "deadbeef")

    async def test_short_id_conflict_requires_full_id(self) -> None:
        first_uuid = mock.Mock(hex="abcdef12" + "0" * 24)
        second_uuid = mock.Mock(hex="abcdef12" + "1" * 24)
        with mock.patch.object(
            queue_module.uuid, "uuid4", side_effect=[first_uuid, second_uuid]
        ):
            await self.queue.enqueue("10001", "one")
            first_claim = await self.queue.claim("worker-a", 0)
            assert first_claim is not None
            first_path = self._png("one.png")
            await self.queue.complete(
                first_claim.task_id,
                first_claim.lease_id,
                "worker-a",
                first_path,
                first_path.stat().st_size,
                "image/png",
            )
            await self.queue.enqueue("10001", "two")

        with self.assertRaises(AmbiguousTaskId):
            await self.queue.resolve_download("10001", "abcdef12")

        # 其他人的同前缀任务不会造成冲突，也不会被解析到。
        with self.assertRaises(TaskNotFound):
            await self.queue.resolve_download("10002", "abcdef12")

    async def test_not_ready_missing_file_and_retention(self) -> None:
        pending = await self.queue.enqueue("10001", "pending")
        with self.assertRaises(TaskResultNotReady):
            await self.queue.resolve_download("10001", pending.task_id[:8])

        claim = await self.queue.claim("worker-a", 0)
        assert claim is not None
        path = self._png("now.png")
        await self.queue.complete(
            claim.task_id,
            claim.lease_id,
            "worker-a",
            path,
            path.stat().st_size,
            "image/png",
        )

        path.unlink()
        with self.assertRaises(ResultUnavailable):
            await self.queue.resolve_download("10001", claim.task_id)

        path.write_bytes(b"\x89PNG\r\n\x1a\nrestored")
        snapshot = await self.queue.resolve_download(
            "10001", claim.task_id[:8]
        )
        self.assertEqual(snapshot.status, "done")

        # 超过 result_ttl_seconds 后记录和原图一起回收，下载不可枚举。
        self.clock.advance(61)
        with self.assertRaises(TaskNotFound):
            await self.queue.resolve_download("10001", claim.task_id)
        self.assertFalse(path.exists())

    async def test_result_for_link_only_returns_retained_done_files(self) -> None:
        task, path = await self._complete("10001", "mine", "link.png")
        result = await self.queue.result_for_link(task.task_id)
        assert result is not None
        self.assertEqual(result[0], path)
        self.assertEqual(result[1], "image/png")

        self.assertIsNone(await self.queue.result_for_link("f" * 32))
        path.unlink()
        self.assertIsNone(await self.queue.result_for_link(task.task_id))


class PublicServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.result_dir = Path(self.tmp.name) / "results"
        self.queue = BridgeTaskQueue(
            max_queue_size=4,
            max_pending_per_user=2,
            max_prompt_chars=50,
            task_timeout_seconds=60,
            lease_seconds=20,
            result_ttl_seconds=3600,
        )
        self.clock = FakeClock(1_700_000_000.0)
        self.signer = PublicLinkSigner(
            "https://bot.example.com/comfy-bridge",
            secret=b"k" * 32,
            clock=self.clock,
        )
        self.server = BridgeServer(
            queue=self.queue,
            result_dir=self.result_dir,
            token=TOKEN,
            bind_host="127.0.0.1",
            port=0,
            allow_http_localhost=True,
            max_upload_bytes=1024 * 1024,
            public_links=self.signer,
        )
        self.port = await self.server.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.server.stop()
        await self.queue.close()
        self.tmp.cleanup()

    async def _complete(self, *, user: str = "10001") -> tuple[str, Path, bytes]:
        payload = make_png(size=(800, 400), metadata=True)
        task = await self.queue.enqueue(user, "cat")
        claim = await self.queue.claim("worker-test", 0)
        assert claim is not None
        path = self.result_dir / f"{task.task_id}.png"
        path.write_bytes(payload)
        await self.queue.complete(
            task.task_id,
            claim.lease_id,
            "worker-test",
            path,
            len(payload),
            "image/png",
        )
        return task.task_id, path, payload

    def _local(self, link_url: str) -> str:
        parts = urlsplit(link_url)
        # 线上由 Caddy handle_path /comfy-bridge/* 去掉前缀；本地服务直接挂
        # /v1/public/...，这里模拟同样的前缀剥离。
        path = parts.path
        if path.startswith("/comfy-bridge/"):
            path = path[len("/comfy-bridge") :]
        return self.base + path + (f"?{parts.query}" if parts.query else "")

    async def test_download_returns_raw_bytes_as_attachment(self) -> None:
        task_id, _path, payload = await self._complete()
        link = self.signer.build_link(DOWNLOAD_PURPOSE, task_id)
        assert link is not None

        response = await self.session.get(self._local(link.url))
        body = await response.read()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(body, payload)
        self.assertIn(
            "attachment", response.headers["Content-Disposition"].lower()
        )
        self.assertIn(
            task_id[:8], response.headers["Content-Disposition"]
        )
        self.assertEqual(response.headers["Content-Type"], "image/png")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

        head = await self.session.head(self._local(link.url))
        self.assertEqual(head.status, 200)
        self.assertEqual(await head.read(), b"")
        self.assertEqual(
            head.headers["Content-Length"], str(len(payload))
        )
        self.assertIn(
            "attachment", head.headers["Content-Disposition"].lower()
        )

    async def test_preview_is_reencoded_bounded_and_inline(self) -> None:
        task_id, _path, payload = await self._complete()
        link = self.signer.build_link(PREVIEW_PURPOSE, task_id)
        assert link is not None

        response = await self.session.get(self._local(link.url))
        body = await response.read()
        self.assertEqual(response.status, 200, body)
        self.assertNotEqual(body, payload)
        self.assertIn("inline", response.headers["Content-Disposition"].lower())
        self.assertIn("no-store", response.headers["Cache-Control"])
        with Image.open(io.BytesIO(body)) as preview:
            self.assertEqual(preview.size, (512, 256))
            self.assertEqual(preview.format, "PNG")
        self.assertNotIn(b"secret-original-metadata", body)

        head = await self.session.head(self._local(link.url))
        self.assertEqual(head.status, 200)
        self.assertEqual(await head.read(), b"")
        self.assertEqual(head.headers["Content-Type"], "image/png")
        self.assertEqual(head.headers["Content-Length"], str(len(body)))

    async def test_preview_reencode_does_not_change_original_download_bytes(
        self,
    ) -> None:
        task_id, _path, payload = await self._complete()
        preview = self.signer.build_link(PREVIEW_PURPOSE, task_id)
        download = self.signer.build_link(DOWNLOAD_PURPOSE, task_id)
        assert preview is not None and download is not None

        preview_response = await self.session.get(self._local(preview.url))
        self.assertEqual(preview_response.status, 200)
        preview_bytes = await preview_response.read()
        self.assertNotEqual(preview_bytes, payload)

        download_response = await self.session.get(self._local(download.url))
        self.assertEqual(download_response.status, 200)
        self.assertEqual(await download_response.read(), payload)

    async def test_preview_and_download_signatures_are_not_interchangeable(self) -> None:
        task_id, _path, _payload = await self._complete()
        preview = self.signer.build_link(PREVIEW_PURPOSE, task_id)
        download = self.signer.build_link(DOWNLOAD_PURPOSE, task_id)
        assert preview is not None and download is not None

        preview_parts = urlsplit(preview.url)
        download_parts = urlsplit(download.url)
        crossed_download = (
            self.base
            + f"/v1/public/download/{task_id}"
            + f"?{preview_parts.query}"
        )
        crossed_preview = (
            self.base
            + f"/v1/public/preview/{task_id}"
            + f"?{download_parts.query}"
        )
        for url in (crossed_download, crossed_preview):
            with self.subTest(url=url):
                response = await self.session.get(url)
                self.assertEqual(response.status, 403)
                text = await response.text()
                self.assertNotIn(task_id, text)
                self.assertNotIn(str(self.result_dir), text)
                await response.release()

    async def test_expired_tampered_and_unknown_links_leak_nothing(self) -> None:
        task_id, _path, _payload = await self._complete()
        link = self.signer.build_link(DOWNLOAD_PURPOSE, task_id)
        assert link is not None
        parts = urlsplit(link.url)
        from urllib.parse import parse_qs

        query = parse_qs(parts.query)

        self.clock.advance(public.DOWNLOAD_TTL_SECONDS + 1)
        expired = await self.session.get(self._local(link.url))
        self.assertEqual(expired.status, 403)
        expired_text = await expired.text()
        self.assertNotIn(task_id, expired_text)
        self.assertNotIn("exp=", expired_text)
        self.assertNotIn(str(self.result_dir), expired_text)

        tampered = await self.session.get(
            self.base
            + f"/v1/public/download/{task_id}"
            + f"?exp={query['exp'][0]}&sig={query['sig'][0]}x"
        )
        self.assertEqual(tampered.status, 403)

        # 自时钟恢复后，签名有效但任务不存在 -> 404 通用错误。
        self.clock.value = 1_700_000_000.0
        unknown = "f" * 32
        unknown_link = self.signer.build_link(DOWNLOAD_PURPOSE, unknown)
        assert unknown_link is not None
        missing = await self.session.get(self._local(unknown_link.url))
        self.assertEqual(missing.status, 404)
        missing_text = await missing.text()
        self.assertNotIn(unknown, missing_text)
        self.assertNotIn(str(self.result_dir), missing_text)

    async def test_results_are_cleaned_on_queue_close(self) -> None:
        _task_id, path, _payload = await self._complete()
        self.assertTrue(path.exists())
        await self.queue.close()
        self.assertFalse(path.exists())

    async def test_unicode_or_overlong_signature_returns_403_not_500(self) -> None:
        task_id, _path, _payload = await self._complete()
        link = self.signer.build_link(DOWNLOAD_PURPOSE, task_id)
        assert link is not None
        from urllib.parse import parse_qs

        query = parse_qs(urlsplit(link.url).query)
        exp = query["exp"][0]
        sig = query["sig"][0]
        for label, params in (
            ("unicode", f"exp={exp}&sig=%E7%AD%BE%E5%90%8D"),
            ("overlong", f"exp={exp}&sig={sig}x"),
            ("short", f"exp={exp}&sig={sig[:-1]}"),
            ("unicode-exp", f"exp=%D9%A1%D9%A2&sig={sig}"),
        ):
            with self.subTest(label=label):
                response = await self.session.get(
                    self.base
                    + f"/v1/public/download/{task_id}"
                    + f"?{params}"
                )
                self.assertEqual(response.status, 403)
                text = await response.text()
                self.assertNotIn(task_id, text)
                self.assertNotIn("Traceback", text)
                await response.release()

    async def test_deleted_file_after_link_is_graceful(self) -> None:
        task_id, path, _payload = await self._complete()
        link = self.signer.build_link(DOWNLOAD_PURPOSE, task_id)
        assert link is not None
        path.unlink()

        response = await self.session.get(self._local(link.url))
        self.assertEqual(response.status, 404)
        text = await response.text()
        self.assertNotIn(task_id, text)
        self.assertNotIn(str(self.result_dir), text)

    async def test_public_reads_are_bounded_and_oversized_files_rejected(
        self,
    ) -> None:
        task_id, path, _payload = await self._complete()
        # 超过 max_upload_bytes 的结果即使拿到签名也不再读取。
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * (1024 * 1024 + 1))
        download = self.signer.build_link(DOWNLOAD_PURPOSE, task_id)
        assert download is not None
        oversized = await self.session.get(self._local(download.url))
        self.assertEqual(oversized.status, 404)
        await oversized.release()

        # 恢复合法文件，并让预览解码变慢，观察并发读取不超过配置闸门。
        path.write_bytes(make_png(size=(800, 400)))
        preview = self.signer.build_link(PREVIEW_PURPOSE, task_id)
        assert preview is not None
        active = 0
        peak = 0
        lock = asyncio.Lock()

        async def fake_preview(_data):
            nonlocal active, peak
            async with lock:
                active += 1
                peak = max(peak, active)
            await asyncio.sleep(0.05)
            async with lock:
                active -= 1
            return b"preview", 1, 1, "image/png"

        with mock.patch.object(
            server_module, "build_preview_thumbnail", fake_preview
        ):
            responses = await asyncio.gather(
                *[
                    self.session.get(self._local(preview.url))
                    for _ in range(6)
                ]
            )
            for response in responses:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.read(), b"preview")
                await response.release()

        self.assertEqual(self.server.max_concurrent_public_reads, 2)
        self.assertLessEqual(peak, 2)

    async def test_other_v1_apis_still_require_bearer(self) -> None:
        unauth = await self.session.get(self.base + "/v1/status")
        self.assertEqual(unauth.status, 401)

        post_public = await self.session.post(
            self.base + f"/v1/public/download/{TASK_ID}"
        )
        self.assertEqual(post_public.status, 401)

        authed = await self.session.get(
            self.base + "/v1/status", headers=AUTH
        )
        self.assertEqual(authed.status, 200)

    async def test_public_routes_are_disabled_without_configuration(self) -> None:
        disabled_server = BridgeServer(
            queue=self.queue,
            result_dir=self.result_dir,
            token=TOKEN,
            bind_host="127.0.0.1",
            port=0,
            allow_http_localhost=True,
            max_upload_bytes=1024 * 1024,
        )
        port = await disabled_server.start()
        try:
            response = await self.session.get(
                f"http://127.0.0.1:{port}/v1/public/preview/{TASK_ID}"
                "?exp=9999999999&sig=whatever"
            )
            self.assertEqual(response.status, 404)
            self.assertEqual(
                (await response.json())["error"], "link_unavailable"
            )
        finally:
            await disabled_server.stop()


if __name__ == "__main__":
    unittest.main()
