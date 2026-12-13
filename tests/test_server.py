import os
import unittest
from unittest import mock

import httpx

os.environ.setdefault("META_ACCESS_TOKEN", "test-token")
os.environ.setdefault("META_DEFAULT_AD_ACCOUNT_ID", "123")

import server  # noqa: E402

_RealClient = httpx.Client


def _client_with(handler):
    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _RealClient(*args, **kwargs)
    return factory


class ErrorTests(unittest.TestCase):
    def test_token_invalidated_is_explained(self):
        def handler(request):
            return httpx.Response(400, json={"error": {"code": 190, "error_subcode": 460, "message": "Session invalidated"}})
        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            with self.assertRaises(server.GraphApiError) as ctx:
                server._request("GET", "/me")
        self.assertEqual(ctx.exception.kind, "TOKEN_INVALIDATED")
        self.assertFalse(ctx.exception.retryable)
        self.assertIn("system-user", str(ctx.exception))
        # Still a RuntimeError, as before, for existing callers.
        self.assertIsInstance(ctx.exception, RuntimeError)

    def test_rate_limit_is_retryable(self):
        def handler(request):
            return httpx.Response(400, json={"error": {"code": 17, "message": "User request limit reached"}})
        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            with self.assertRaises(server.GraphApiError) as ctx:
                server._request("GET", "/me")
        self.assertEqual(ctx.exception.kind, "RATE_LIMIT")
        self.assertTrue(ctx.exception.retryable)


class UploadTests(unittest.TestCase):
    def test_upload_image_from_url_downloads_and_uploads_bytes(self):
        seen = {}

        def handler(request):
            if request.url.host == "cdn.example.com":
                return httpx.Response(200, content=b"\x89PNGfake")
            seen["path"] = request.url.path
            seen["body"] = request.read()
            return httpx.Response(200, json={"images": {"slide.png": {"hash": "abc"}}})

        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            out = server.upload_ad_image(image_url="https://cdn.example.com/media/slide.png?sig=1")
        self.assertEqual(out["images"]["slide.png"]["hash"], "abc")
        self.assertTrue(seen["path"].endswith("/act_123/adimages"))
        self.assertIn(b"\x89PNGfake", seen["body"])
        self.assertIn(b'filename="slide.png"', seen["body"])

    def test_upload_video_by_url_passes_file_url_to_meta(self):
        seen = {}

        def handler(request):
            seen["body"] = request.read().decode()
            return httpx.Response(200, json={"id": "vid1"})

        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            out = server.upload_ad_video(file_url="https://cdn.example.com/reel.mp4", title="Reel")
        self.assertEqual(out["id"], "vid1")
        self.assertIn("file_url=https%3A%2F%2Fcdn.example.com%2Freel.mp4", seen["body"])

    def test_upload_requires_exactly_one_source(self):
        with self.assertRaises(ValueError):
            server.upload_ad_image()
        with self.assertRaises(ValueError):
            server.upload_ad_image(filename="a.png", base64_content="AA==", image_url="https://x/a.png")
        with self.assertRaises(ValueError):
            server.upload_ad_video(file_url="https://x/v.mp4", base64_content="AA==")

    def test_download_rejects_non_http(self):
        with self.assertRaises(ValueError):
            server._download("file:///etc/passwd")


if __name__ == "__main__":
    unittest.main()
