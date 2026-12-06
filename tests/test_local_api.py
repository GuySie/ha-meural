"""Unit tests for transient local Canvas connection failures."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from typing import Any, Self

import aiohttp

COMPONENT_PATH = Path(__file__).parents[1] / "custom_components" / "meural"
PACKAGE_NAME = "meural_local_api_tests"

package = types.ModuleType(PACKAGE_NAME)
package.__path__ = [str(COMPONENT_PATH)]
sys.modules[PACKAGE_NAME] = package

try:
    from homeassistant.exceptions import HomeAssistantError
except ImportError:
    homeassistant = types.ModuleType("homeassistant")
    exceptions = types.ModuleType("homeassistant.exceptions")

    class HomeAssistantError(Exception):
        """Minimal Home Assistant error stub for isolated client tests."""

    exceptions.HomeAssistantError = HomeAssistantError
    homeassistant.exceptions = exceptions
    sys.modules.setdefault("homeassistant", homeassistant)
    sys.modules.setdefault("homeassistant.exceptions", exceptions)

MODULE_PATH = COMPONENT_PATH / "pymeural.py"
SPEC = importlib.util.spec_from_file_location(f"{PACKAGE_NAME}.pymeural", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
pymeural = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = pymeural
SPEC.loader.exec_module(pymeural)


class FakeResponse:
    """Minimal aiohttp response context manager."""

    def __init__(self, body: Any) -> None:
        self.body = body

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None

    async def json(self, content_type=None) -> Any:
        return self.body


class RaisingRequest:
    """Request context manager that fails while connecting."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __aenter__(self) -> None:
        raise self.error

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None


class FakeSession:
    """Queue request contexts and capture outgoing options."""

    def __init__(self, *outcomes: FakeResponse | RaisingRequest) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self.requests.append({"method": method, "url": url, **kwargs})
        if not self.outcomes:
            raise AssertionError(f"Unexpected request: {method} {url}")
        return self.outcomes.pop(0)


class LocalMeuralRequestTest(unittest.IsolatedAsyncioTestCase):
    """Exercise retry and connection handling for the local Canvas API."""

    def setUp(self) -> None:
        pymeural.LOCAL_RETRY_DELAY = 0

    async def test_safe_read_retries_after_server_disconnect(self) -> None:
        session = FakeSession(
            RaisingRequest(aiohttp.ServerDisconnectedError()),
            FakeResponse({"response": False}),
        )
        client = pymeural.LocalMeural(
            {"localIp": "192.0.2.10", "alias": "Test Canvas"}, session
        )

        sleeping = await client.send_get_sleep()

        self.assertFalse(sleeping)
        self.assertEqual(2, len(session.requests))
        self.assertNotIn("Connection", session.requests[0]["headers"])
        self.assertEqual("close", session.requests[1]["headers"]["Connection"])

    async def test_safe_read_raises_after_second_interruption(self) -> None:
        session = FakeSession(
            RaisingRequest(aiohttp.ServerDisconnectedError()),
            RaisingRequest(aiohttp.ClientOSError(104, "Connection reset by peer")),
        )
        client = pymeural.LocalMeural(
            {"localIp": "192.0.2.10", "alias": "Test Canvas"}, session
        )

        with self.assertRaises(aiohttp.ClientOSError):
            await client.send_get_system()

        self.assertEqual(2, len(session.requests))

    async def test_control_command_is_not_retried(self) -> None:
        session = FakeSession(RaisingRequest(aiohttp.ServerDisconnectedError()))
        client = pymeural.LocalMeural(
            {"localIp": "192.0.2.10", "alias": "Test Canvas"}, session
        )

        with self.assertRaises(aiohttp.ServerDisconnectedError):
            await client.send_key_right()

        self.assertEqual(1, len(session.requests))

    async def test_device_update_uses_new_cloud_ip(self) -> None:
        session = FakeSession(FakeResponse({"response": True}))
        client = pymeural.LocalMeural(
            {"localIp": "192.0.2.10", "alias": "Test Canvas"}, session
        )

        changed = client.update_device(
            {"localIp": "192.0.2.25", "alias": "Test Canvas"}
        )
        sleeping = await client.send_get_sleep()

        self.assertTrue(changed)
        self.assertTrue(sleeping)
        self.assertEqual("192.0.2.25", client.ip)
        self.assertIn("http://192.0.2.25/", session.requests[0]["url"])

    async def test_device_update_reports_unchanged_ip(self) -> None:
        session = FakeSession()
        client = pymeural.LocalMeural(
            {"localIp": "192.0.2.10", "alias": "Test Canvas"}, session
        )

        changed = client.update_device(
            {"localIp": "192.0.2.10", "alias": "Renamed Canvas"}
        )

        self.assertFalse(changed)
        self.assertEqual("Renamed Canvas", client.device["alias"])

    async def test_failed_command_status_raises(self) -> None:
        session = FakeSession(
            FakeResponse({"status": "fail", "response": "unknown gallery"})
        )
        client = pymeural.LocalMeural(
            {"localIp": "192.0.2.10", "alias": "Test Canvas"}, session
        )

        with self.assertRaises(pymeural.LocalCommandError):
            await client.send_change_gallery(123)

    async def test_passed_command_status_returns_response(self) -> None:
        session = FakeSession(FakeResponse({"status": "pass", "response": "ok"}))
        client = pymeural.LocalMeural(
            {"localIp": "192.0.2.10", "alias": "Test Canvas"}, session
        )

        self.assertEqual("ok", await client.send_key_right())

    async def test_answer_without_response_key_is_not_a_canvas(self) -> None:
        session = FakeSession(FakeResponse({"hello": "from a router"}))
        client = pymeural.LocalMeural(
            {"localIp": "192.0.2.10", "alias": "Test Canvas"}, session
        )

        with self.assertRaises(pymeural.LocalResponseError):
            await client.send_get_sleep()

    def test_device_without_local_ip_does_not_break_setup(self) -> None:
        client = pymeural.LocalMeural({"alias": "Never Online"}, FakeSession())

        self.assertEqual("", client.ip)


class PostcardResponse:
    """Minimal download/upload response for postcard tests."""

    def __init__(self, status: int = 200, body: bytes = b"", text: str = "") -> None:
        self.status = status
        self._body = body
        self._text = text

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None

    @property
    def content(self) -> Self:
        return self

    async def iter_chunked(self, size: int):
        for start in range(0, len(self._body), size):
            yield self._body[start : start + size]

    async def text(self) -> str:
        return self._text


class PostcardSession:
    """Serve one image download and capture the upload to the Canvas."""

    def __init__(self, download: PostcardResponse, upload: PostcardResponse) -> None:
        self.download = download
        self.upload = upload
        self.posts: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> PostcardResponse:
        return self.download

    def post(self, url: str, **kwargs: Any) -> PostcardResponse:
        self.posts.append({"url": url, **kwargs})
        return self.upload


class LocalMeuralPostcardTest(unittest.IsolatedAsyncioTestCase):
    """A preview that cannot be shown must fail instead of reporting success."""

    DEVICE = {"localIp": "192.0.2.10", "alias": "Test Canvas"}

    async def test_postcard_uploads_downloaded_image(self) -> None:
        session = PostcardSession(
            PostcardResponse(body=b"image-bytes"),
            PostcardResponse(text='{"status": "pass", "response": "ok"}'),
        )
        client = pymeural.LocalMeural(self.DEVICE, session)

        await client.send_postcard("https://example.test/a.jpg?sig=secret", "image/jpg")

        self.assertEqual(1, len(session.posts))
        self.assertEqual("http://192.0.2.10/remote/postcard", session.posts[0]["url"])
        self.assertEqual("close", session.posts[0]["headers"]["Connection"])

    async def test_postcard_download_error_is_not_uploaded(self) -> None:
        session = PostcardSession(
            PostcardResponse(status=404, body=b"<html>Not found</html>"),
            PostcardResponse(text='{"status": "pass", "response": "ok"}'),
        )
        client = pymeural.LocalMeural(self.DEVICE, session)

        with self.assertRaises(pymeural.LocalCommandError) as raised:
            await client.send_postcard(
                "https://example.test/a.jpg?sig=secret", "image/jpeg"
            )

        self.assertEqual([], session.posts)
        self.assertNotIn("secret", str(raised.exception))

    async def test_postcard_error_hides_url_credentials(self) -> None:
        session = PostcardSession(
            PostcardResponse(status=404),
            PostcardResponse(text='{"status": "pass", "response": "ok"}'),
        )
        client = pymeural.LocalMeural(self.DEVICE, session)

        with self.assertRaises(pymeural.LocalCommandError) as raised:
            await client.send_postcard(
                "http://admin:s3cret@camera.test/snap.jpg?token=abc", "image/jpeg"
            )

        message = str(raised.exception)
        self.assertNotIn("s3cret", message)
        self.assertNotIn("abc", message)
        self.assertIn("camera.test/snap.jpg", message)

    async def test_postcard_refuses_oversized_download(self) -> None:
        session = PostcardSession(
            PostcardResponse(body=b"x" * 2048),
            PostcardResponse(text='{"status": "pass", "response": "ok"}'),
        )
        client = pymeural.LocalMeural(self.DEVICE, session)
        original = pymeural.POSTCARD_MAX_BYTES
        pymeural.POSTCARD_MAX_BYTES = 1024
        try:
            with self.assertRaises(pymeural.LocalCommandError):
                await client.send_postcard("https://example.test/a.png", "image/png")
        finally:
            pymeural.POSTCARD_MAX_BYTES = original

        self.assertEqual([], session.posts)

    async def test_postcard_rejected_by_canvas_raises(self) -> None:
        session = PostcardSession(
            PostcardResponse(body=b"image-bytes"),
            PostcardResponse(text='{"status": "fail", "response": "bad image"}'),
        )
        client = pymeural.LocalMeural(self.DEVICE, session)

        with self.assertRaises(pymeural.LocalCommandError):
            await client.send_postcard("https://example.test/a.png", "image/png")


if __name__ == "__main__":
    unittest.main()
