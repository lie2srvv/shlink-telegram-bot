import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

# Never use production credentials or data.
with tempfile.TemporaryDirectory() as test_dir, patch.dict(os.environ, {
    "BOT_TOKEN": "123456:TEST_TOKEN",
    "SHLINK_API": "test-key",
    "SHLINK_DOMAIN": "https://short.example",
    "ADMIN_ID": "101",
    "FILES_DIR": test_dir,
}):
    import bot as app

SLUG = "abc123"
MISSING_TYPE = "https://shlink.io/api/error/short-url-not-found"
INFO = {"shortCode": SLUG, "shortUrl": f"https://short.example/{SLUG}",
        "longUrl": "https://example.net", "meta": {"validUntil": None}}
OWNER = {SLUG: {"owner_id": 101, "short_url": INFO["shortUrl"],
                "long_url": INFO["longUrl"]}}


class LookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "slugs.json"
        files = Path(self.temp.name) / "files.json"
        self.patches = patch.multiple(app, SLUGS_DB=str(self.path),
                                      FILES_DB=str(files), FILES_DIR=Path(self.temp.name),
                                      ADMIN_ID=101, SHLINK_API="test-key",
                                      SHLINK_DOMAIN="https://short.example")
        self.patches.start()
        self.addCleanup(self.patches.stop)
        self.response = lambda: web.json_response(INFO)
        self.requests = []
        self.delay = 0

        async def handler(request):
            self.assertEqual(request.headers["X-Api-Key"], "test-key")
            self.requests.append((request.method, request.match_info["slug"]))
            if self.delay:
                await asyncio.sleep(self.delay)
            return self.response()

        server_app = web.Application()
        server_app.router.add_route("*", "/rest/v3/short-urls/{slug}", handler)
        self.server = TestServer(server_app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        url_patch = patch.object(app, "SHLINK_URL", str(self.server.make_url("/")).rstrip("/"))
        url_patch.start()
        self.addCleanup(url_patch.stop)
        app.save_slugs_db(OWNER)

    def missing(self, **overrides):
        body = {"type": MISSING_TYPE, "status": 404, "shortCode": SLUG,
                "title": "Short URL not found", **overrides}
        return web.json_response(body, status=404, content_type="application/problem+json")

    async def list_links(self):
        wait_msg = SimpleNamespace(edit_text=AsyncMock())
        msg = SimpleNamespace(from_user=SimpleNamespace(id=101),
                              answer=AsyncMock(return_value=wait_msg))
        await app.cmd_list(msg)
        return wait_msg.edit_text.call_args.args[0]

    async def test_successful_lookup(self):
        self.assertEqual(await app.get_short_link_info(SLUG), INFO)
        self.assertEqual(await app.cleanup_expired_slugs(), [])
        self.assertEqual(app.load_slugs_db(), OWNER)

    async def test_confirmed_missing_removed(self):
        self.response = self.missing
        self.assertIsNone(await app.get_short_link_info(SLUG))
        self.assertEqual(await app.cleanup_expired_slugs(), [SLUG])
        self.assertEqual(app.load_slugs_db(), {})
        self.assertTrue(all(method == "GET" for method, _ in self.requests))

    async def test_other_http_errors_preserve_ownership(self):
        for status in (400, 401, 403, 404, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.response = lambda: web.json_response(
                    {"status": status, "type": "about:blank"}, status=status)
                app.save_slugs_db(OWNER)
                before = self.path.read_bytes()
                with self.assertRaises(RuntimeError):
                    await app.get_short_link_info(SLUG)
                self.assertEqual(await app.cleanup_expired_slugs(), [])
                self.assertEqual(self.path.read_bytes(), before)
                self.assertIn(SLUG, await self.list_links())
                self.assertEqual(self.path.read_bytes(), before)
        self.assertTrue(all(method == "GET" for method, _ in self.requests))

    async def test_proxy_404_and_wrong_problem_preserve_ownership(self):
        for response in (
            lambda: web.Response(status=404, text="<html>Not Found</html>", content_type="text/html"),
            lambda: web.Response(status=404, text="{bad", content_type="application/problem+json"),
            lambda: self.missing(shortCode="other1"),
            lambda: self.missing(status=503),
            lambda: web.json_response({"type": MISSING_TYPE}, status=404),
        ):
            with self.subTest(response=response):
                self.response = response
                app.save_slugs_db(OWNER)
                before = self.path.read_bytes()
                self.assertEqual(await app.cleanup_expired_slugs(), [])
                self.assertEqual(self.path.read_bytes(), before)
                self.assertIn(SLUG, await self.list_links())
                self.assertEqual(self.path.read_bytes(), before)

    async def test_invalid_success_response_does_not_remove(self):
        for payload in (None, [], {}, {"meta": None}):
            with self.subTest(payload=payload):
                self.response = lambda: web.json_response(payload)
                app.save_slugs_db(OWNER)
                before = self.path.read_bytes()
                self.assertEqual(await app.cleanup_expired_slugs(), [])
                self.assertEqual(self.path.read_bytes(), before)

    async def test_list_second_lookup_failure_preserves_legacy_owner(self):
        app.save_slugs_db({SLUG: 101})
        before = self.path.read_bytes()
        responses = iter([web.json_response(INFO),
                          web.json_response({"status": 503}, status=503)])
        self.response = lambda: next(responses)
        self.assertIn(SLUG, await self.list_links())
        self.assertEqual(self.path.read_bytes(), before)

    async def test_list_second_lookup_confirmed_missing_removes(self):
        responses = iter([web.json_response(INFO), self.missing()])
        self.response = lambda: next(responses)
        self.assertIn("нет активных ссылок", await self.list_links())
        self.assertEqual(app.load_slugs_db(), {})

    async def test_redirect_is_not_authoritative(self):
        self.response = lambda: web.Response(status=302, headers={"Location": "/rest/v3/short-urls/notown"})
        before = self.path.read_bytes()
        self.assertEqual(await app.cleanup_expired_slugs(), [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.requests, [("GET", SLUG)])

    async def test_connection_failure_preserves_owner(self):
        await self.server.close()
        before = self.path.read_bytes()
        with self.assertRaises(aiohttp.ClientError):
            await app.get_short_link_info(SLUG)
        self.assertEqual(await app.cleanup_expired_slugs(), [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIn(SLUG, await self.list_links())
        self.assertEqual(self.path.read_bytes(), before)

    async def test_timeout_preserves_owner(self):
        self.delay = 0.1
        real_session = aiohttp.ClientSession

        def short_timeout_session():
            return real_session(timeout=aiohttp.ClientTimeout(total=0.01))

        before = self.path.read_bytes()
        with patch.object(app.aiohttp, "ClientSession", side_effect=short_timeout_session):
            with self.assertRaises(asyncio.TimeoutError):
                await app.get_short_link_info(SLUG)
            self.assertEqual(await app.cleanup_expired_slugs(), [])
            self.assertIn(SLUG, await self.list_links())
        self.assertEqual(self.path.read_bytes(), before)

    async def test_qr_temporary_failure_not_reported_as_missing(self):
        self.response = lambda: web.json_response({"status": 503}, status=503)
        before = self.path.read_bytes()
        call = SimpleNamespace(from_user=SimpleNamespace(id=101),
                               data=f"qr_{SLUG}", answer=AsyncMock())
        with patch.object(app.bot, "send_document", new_callable=AsyncMock) as send:
            await app.cb_qr(call)
            send.assert_not_awaited()
        self.assertIn("попробуйте ещё раз", call.answer.call_args.args[0])
        self.assertEqual(self.path.read_bytes(), before)
