"""QQ Markdown 素材接口的安全与协议测试（纯 mock，不访问网络）。

覆盖：prepare 的哈希/大小/MIME、腾讯 COS 预签名 URL 白名单、PUT 不带
Cookie/Authorization/不跟随重定向、ETag 去引号后用于 complete、
``qqbot-media://image/v1/`` 引用校验、失败时只删除本次 image_id，以及结果
卡片直发使用的群聊/C2C Route。
"""

from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path
from unittest import mock

import yarl

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_comfy_bridge import comfy_bridge_media as media  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"media-test-payload"
PNG_MD5 = hashlib.md5(PNG).hexdigest()
PNG_SHA1 = hashlib.sha1(PNG).hexdigest()
PRESIGNED = (
    "https://bucket-1250000000.cos.ap-guangzhou.myqcloud.com/"
    "robot_upload/obj.png?sign=abc"
)


class FakeRoute:
    def __init__(self, method: str, path: str, **params: str) -> None:
        self.method = method
        self.path = path
        self.params = dict(params)


class FakeHTTP:
    def __init__(self, results: dict[tuple[str, str], object]) -> None:
        self.results = results
        self.calls: list[dict] = []

    async def request(self, route: FakeRoute, json: dict | None = None) -> object:
        self.calls.append(
            {
                "method": route.method,
                "path": route.path,
                "params": dict(route.params),
                "json": dict(json or {}),
            }
        )
        return self.results[(route.method, route.path)]


class FakeAPI:
    def __init__(self, http: object) -> None:
        self._http = http


class FakeResponse:
    def __init__(self, status: int, etag: str | None) -> None:
        self.status = status
        self.headers = {} if etag is None else {"ETag": etag}

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc) -> None:
        return None


class FakeSession:
    def __init__(self, *, status: int = 200, etag: str = f'"{PNG_MD5}"') -> None:
        self.status = status
        self.etag = etag
        self.put_calls: list[dict] = []
        self.closed = False

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *exc) -> None:
        self.closed = True

    def put(self, url: str, **kwargs) -> FakeResponse:
        self.put_calls.append({"url": url, **kwargs})
        return FakeResponse(self.status, self.etag)


class PresignedUrlTests(unittest.TestCase):
    def test_accepts_tencent_cos_https_hosts(self) -> None:
        self.assertEqual(
            media.validate_presigned_upload_url(PRESIGNED), PRESIGNED
        )
        self.assertEqual(
            media.validate_presigned_upload_url(
                "https://cos.ap-shanghai.myqcloud.com/upload/obj"
            ),
            "https://cos.ap-shanghai.myqcloud.com/upload/obj",
        )
        self.assertEqual(
            media.validate_presigned_upload_url(
                "https://bucket.cos.accelerate.myqcloud.com/a/b"
            ),
            "https://bucket.cos.accelerate.myqcloud.com/a/b",
        )
        self.assertEqual(
            media.validate_presigned_upload_url(
                "https://bucket.cos.ap-guangzhou.myqcloud.com:443/upload/obj"
            ),
            "https://bucket.cos.ap-guangzhou.myqcloud.com:443/upload/obj",
        )

    def test_rejects_non_cos_or_insecure_urls(self) -> None:
        bad = [
            "",
            "http://bucket.cos.ap-guangzhou.myqcloud.com/obj",
            "https://evil.example.com/obj",
            "https://bucket.cos.ap-guangzhou.myqcloud.com.evil.example/obj",
            "https://evil-cos.myqcloud.com/obj",
            "https://cos.evil.example/obj",
            "https://user:pass@bucket.cos.ap-guangzhou.myqcloud.com/obj",
            "https://bucket.cos.ap-guangzhou.myqcloud.com:8443/obj",
            "https://bucket.cos.ap-guangzhou.myqcloud.com/obj#frag",
            "https://127.0.0.1/obj",
            "https://[::1]/obj",
            "https://bucket.cos.ap-guangzhou.myqcloud.com",
            "https://bucket.cos.ap-guangzhou.myqcloud.com/obj\x00",
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(media.MediaImageUploadError):
                    media.validate_presigned_upload_url(value)

    def test_media_reference_must_be_qqbot_media(self) -> None:
        self.assertTrue(
            media.is_markdown_media_reference(
                "qqbot-media://image/v1/6awbXUyjS27ckbHEMVNHr_ot0jW19fq"
            )
        )
        for value in (
            "",
            "https://bot.example.com/a.png",
            "qqbot-media://image/v2/token",
            "qqbot-media://image/v1/",
            "qqbot-media://image/v1/token with space",
            "qqbot-media://image/v1/token(1)",
        ):
            with self.subTest(value=value):
                self.assertFalse(media.is_markdown_media_reference(value))

    def test_build_markdown_image_has_dimensions(self) -> None:
        text = media.build_markdown_image(
            "qqbot-media://image/v1/token",
            alt="预览",
            width=512,
            height=384,
        )
        self.assertEqual(
            text,
            "![预览 #512px #384px](qqbot-media://image/v1/token)",
        )
        with self.assertRaises(media.MediaImageError):
            media.build_markdown_image(
                "https://example.com/x.png", alt="预览", width=1, height=1
            )


class UploadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.route_patch = mock.patch.object(
            media, "_route_factory", FakeRoute
        )
        self.route_patch.start()
        self.addCleanup(self.route_patch.stop)

    def _http(
        self,
        *,
        complete: dict | None = None,
        prepare: dict | None = None,
    ) -> FakeHTTP:
        prepare_result = prepare or {
            "upload_id": "upload-1",
            "presigned_url": PRESIGNED,
            "expires_in": 3600,
        }
        complete_result = complete or {
            "image_id": "102083127_3f9a1c4b7d2e8065",
            "url": "qqbot-media://image/v1/token_ok",
            "ttl": 7776000,
        }
        return FakeHTTP(
            {
                ("POST", media.PREPARE_PATH): prepare_result,
                ("POST", media.COMPLETE_PATH): complete_result,
                ("DELETE", media.DELETE_PATH): {},
            }
        )

    async def test_prepare_put_complete_use_hashes_and_etag(self) -> None:
        http = self._http()
        api = FakeAPI(http)
        session = FakeSession()
        session_factory = mock.Mock(return_value=session)
        with mock.patch.object(
            media, "_session_factory", session_factory
        ):
            image = await media.upload_markdown_image(
                api,
                PNG,
                file_name="preview_test.png",
                content_type="image/png",
                timeout_seconds=12.5,
            )

        self.assertEqual(image.image_id, "102083127_3f9a1c4b7d2e8065")
        self.assertEqual(image.url, "qqbot-media://image/v1/token_ok")
        self.assertEqual(image.ttl, 7776000)

        prepare = http.calls[0]
        self.assertEqual(prepare["method"], "POST")
        self.assertEqual(prepare["path"], media.PREPARE_PATH)
        self.assertEqual(
            prepare["json"],
            {
                "file_name": "preview_test.png",
                "file_size": len(PNG),
                "content_type": "image/png",
                "md5": PNG_MD5,
                "sha1": PNG_SHA1,
            },
        )

        session_factory.assert_called_once_with(12.5)
        self.assertEqual(len(session.put_calls), 1)
        put = session.put_calls[0]
        self.assertIsInstance(put["url"], yarl.URL)
        self.assertEqual(str(put["url"]), PRESIGNED)
        self.assertEqual(put["data"], PNG)
        self.assertEqual(put["headers"]["Content-Type"], "image/png")
        self.assertIs(put["allow_redirects"], False)
        self.assertNotIn("Authorization", put["headers"])
        self.assertNotIn("Cookie", put["headers"])
        self.assertIn("Authorization", put["skip_auto_headers"])
        self.assertIn("Cookie", put["skip_auto_headers"])
        self.assertTrue(session.closed)

        complete = http.calls[1]
        self.assertEqual(complete["method"], "POST")
        self.assertEqual(complete["path"], media.COMPLETE_PATH)
        self.assertEqual(
            complete["json"], {"upload_id": "upload-1", "md5": PNG_MD5}
        )

    async def test_presigned_url_encoding_is_not_canonicalized(self) -> None:
        encoded = (
            "https://bucket.cos.ap-guangzhou.myqcloud.com/"
            "robot_upload/a%2Fb+c.png"
            "?sign=a%2Bb%26c&x=1&x=2&empty="
        )
        http = self._http(
            prepare={
                "upload_id": "upload-encoded",
                "presigned_url": encoded,
                "expires_in": 3600,
            }
        )
        session = FakeSession()
        with mock.patch.object(
            media, "_session_factory", mock.Mock(return_value=session)
        ):
            await media.upload_markdown_image(
                FakeAPI(http),
                PNG,
                file_name="preview_test.png",
                content_type="image/png",
            )

        request_url = session.put_calls[0]["url"]
        self.assertIsInstance(request_url, yarl.URL)
        # encoded=True 必须原样保留 %2F/%2B、重复参数和空值，否则 COS 签名失效。
        self.assertEqual(str(request_url), encoded)
        self.assertEqual(
            request_url.raw_path_qs,
            "/robot_upload/a%2Fb+c.png?sign=a%2Bb%26c&x=1&x=2&empty=",
        )

    async def test_complete_uses_unquoted_etag_even_if_weak(self) -> None:
        http = self._http()
        api = FakeAPI(http)
        session = FakeSession(etag=f'W/"{PNG_MD5}"')
        with mock.patch.object(
            media, "_session_factory", mock.Mock(return_value=session)
        ):
            await media.upload_markdown_image(
                api,
                PNG,
                file_name="preview_test.png",
                content_type="image/png",
            )
        self.assertEqual(
            http.calls[1]["json"]["md5"], PNG_MD5
        )

    async def test_redirect_response_is_rejected_without_complete(self) -> None:
        http = self._http()
        session = FakeSession(status=307)
        with mock.patch.object(
            media, "_session_factory", mock.Mock(return_value=session)
        ):
            with self.assertRaises(media.MediaImageUploadError):
                await media.upload_markdown_image(
                    FakeAPI(http),
                    PNG,
                    file_name="preview_test.png",
                    content_type="image/png",
                )
        self.assertEqual(
            [call["path"] for call in http.calls], [media.PREPARE_PATH]
        )

    async def test_etag_mismatch_is_rejected_without_complete(self) -> None:
        http = self._http()
        session = FakeSession(etag=f'"{0 * 32}"')
        with mock.patch.object(
            media, "_session_factory", mock.Mock(return_value=session)
        ):
            with self.assertRaises(media.MediaImageUploadError):
                await media.upload_markdown_image(
                    FakeAPI(http),
                    PNG,
                    file_name="preview_test.png",
                    content_type="image/png",
                )
        self.assertEqual(
            [call["path"] for call in http.calls], [media.PREPARE_PATH]
        )

    async def test_invalid_complete_reference_cleans_only_this_image(self) -> None:
        http = self._http(
            complete={
                "image_id": "image_1",
                "url": "https://evil.example.com/not-media.png",
            }
        )
        session = FakeSession()
        with mock.patch.object(
            media, "_session_factory", mock.Mock(return_value=session)
        ):
            with self.assertRaises(media.MediaImageUploadError):
                await media.upload_markdown_image(
                    FakeAPI(http),
                    PNG,
                    file_name="preview_test.png",
                    content_type="image/png",
                )
        deletes = [
            call for call in http.calls if call["path"] == media.DELETE_PATH
        ]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]["params"], {"image_id": "image_1"})
        self.assertEqual(deletes[0]["method"], "DELETE")

    async def test_empty_or_oversize_bytes_do_not_call_platform(self) -> None:
        http = self._http()
        with self.assertRaises(media.MediaImageUploadError):
            await media.upload_markdown_image(
                FakeAPI(http),
                b"",
                file_name="preview.png",
                content_type="image/png",
            )
        with self.assertRaises(media.MediaImageUploadError):
            await media.upload_markdown_image(
                FakeAPI(http),
                b"x" * (media.MAX_MEDIA_BYTES + 1),
                file_name="preview.png",
                content_type="image/png",
            )
        self.assertEqual(http.calls, [])

    async def test_best_effort_delete_survives_cancellation(self) -> None:
        import asyncio

        started = asyncio.Event()
        finished = asyncio.Event()

        async def slow_delete(api, image_id):
            started.set()
            await asyncio.sleep(0.02)
            finished.set()
            return None

        with mock.patch.object(media, "delete_markdown_image", slow_delete):
            task = asyncio.create_task(
                media._best_effort_delete(FakeAPI(FakeHTTP({})), "image-1")
            )
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(finished.wait(), timeout=2)

    async def test_missing_botpy_http_is_unavailable(self) -> None:
        with self.assertRaises(media.MediaImageUnavailable):
            await media.upload_markdown_image(
                object(),
                PNG,
                file_name="preview.png",
                content_type="image/png",
            )


class SendDirectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.route_patch = mock.patch.object(
            media, "_route_factory", FakeRoute
        )
        self.route_patch.start()
        self.addCleanup(self.route_patch.stop)

    async def test_group_and_c2c_routes_keep_force_verify_field(self) -> None:
        http = FakeHTTP({})
        http.results = {
            ("POST", media.GROUP_MESSAGE_PATH): {"id": "g"},
            ("POST", media.C2C_MESSAGE_PATH): {"id": "c"},
        }
        api = FakeAPI(http)
        payload = {
            "msg_type": 2,
            "markdown": {"content": "x"},
            "msg_id": "MSG-1",
            "force_verify_image_resource": True,
            "msg_seq": 10001,
        }

        await media.send_markdown_message(
            api, kind="group", openid="GROUP-1", payload=payload
        )
        await media.send_markdown_message(
            api, kind="c2c", openid="USER-1", payload=payload
        )

        self.assertEqual(http.calls[0]["path"], media.GROUP_MESSAGE_PATH)
        self.assertEqual(http.calls[0]["params"], {"group_openid": "GROUP-1"})
        self.assertEqual(http.calls[1]["path"], media.C2C_MESSAGE_PATH)
        self.assertEqual(http.calls[1]["params"], {"openid": "USER-1"})
        for call in http.calls:
            self.assertIs(call["json"]["force_verify_image_resource"], True)

    async def test_missing_http_is_unavailable(self) -> None:
        with self.assertRaises(media.MediaImageUnavailable):
            await media.send_markdown_message(
                object(),
                kind="group",
                openid="GROUP-1",
                payload={"msg_type": 2},
            )

    async def test_invalid_session_kind_is_rejected(self) -> None:
        with self.assertRaises(media.MediaImageUploadError):
            await media.send_markdown_message(
                FakeAPI(FakeHTTP({})),
                kind="guild",
                openid="X",
                payload={"msg_type": 2},
            )


if __name__ == "__main__":
    unittest.main()
