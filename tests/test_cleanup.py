import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

with tempfile.TemporaryDirectory() as test_dir, patch.dict(os.environ, {
    'BOT_TOKEN': '123456:TEST_TOKEN', 'SHLINK_API': 'test-key',
    'SHLINK_DOMAIN': 'https://short.example', 'ADMIN_ID': '101',
    'FILES_DIR': test_dir,
}):
    import bot as app

SLUG = 'abc123'
MISSING = 'https://shlink.io/api/error/short-url-not-found'


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        p = patch.multiple(app, SLUGS_DB=str(self.root / 'slugs.json'),
                           FILES_DB=str(self.root / 'files.json'), FILES_DIR=self.root,
                           ADMIN_ID=101, SHLINK_API='test-key')
        p.start()
        self.addCleanup(p.stop)
        self.info = {'shortCode': SLUG, 'shortUrl': 'https://short.example/' + SLUG,
                     'longUrl': 'https://example.net', 'meta': {
                         'validUntil': (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}}
        self.owner = {'owner_id': 101, 'short_url': self.info['shortUrl'],
                      'long_url': self.info['longUrl']}
        app.save_slugs_db({SLUG: self.owner})
        self.delete_response = lambda: web.Response(status=204)
        self.get_response = lambda: web.json_response(self.info)
        self.requests = []

        async def handler(request):
            self.assertEqual(request.headers['X-Api-Key'], 'test-key')
            self.requests.append((request.method, request.match_info['slug']))
            return self.delete_response() if request.method == 'DELETE' else self.get_response()

        server_app = web.Application()
        server_app.router.add_route('*', '/rest/v3/short-urls/{slug}', handler)
        self.server = TestServer(server_app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        url = patch.object(app, 'SHLINK_URL', str(self.server.make_url('/')).rstrip('/'))
        url.start()
        self.addCleanup(url.stop)

    def missing(self, **overrides):
        return web.json_response({'status': 404, 'type': MISSING, 'shortCode': SLUG, **overrides},
                                 status=404, content_type='application/problem+json')

    async def test_delete_failures_keep_owner_then_retry(self):
        for status in (400, 401, 403, 404, 409, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.delete_response = lambda: web.json_response({'status': status}, status=status)
                self.assertEqual(await app.cleanup_expired_slugs(), [])
                self.assertEqual(app.load_slugs_db(), {SLUG: self.owner})
        self.delete_response = lambda: web.Response(status=204)
        self.assertEqual(await app.cleanup_expired_slugs(), [SLUG])
        self.assertEqual(app.load_slugs_db(), {})

    async def test_expired_delete_success(self):
        self.assertEqual(await app.cleanup_expired_slugs(), [SLUG])
        self.assertEqual(app.load_slugs_db(), {})
        self.assertEqual(self.requests, [('GET', SLUG), ('DELETE', SLUG)])

    async def test_concurrent_removal_confirmed_by_api(self):
        self.delete_response = self.missing
        self.assertEqual(await app.cleanup_expired_slugs(), [SLUG])
        self.assertEqual(app.load_slugs_db(), {})

    async def test_malformed_missing_keeps_owner(self):
        for reply in (lambda: self.missing(shortCode='other1'),
                      lambda: self.missing(status=503),
                      lambda: web.Response(status=404, text='Not found'),
                      lambda: web.Response(status=404, text='{bad', content_type='application/problem+json')):
            with self.subTest(reply=reply):
                self.delete_response = reply
                self.assertEqual(await app.cleanup_expired_slugs(), [])
                self.assertEqual(app.load_slugs_db(), {SLUG: self.owner})

    async def test_delete_redirect_not_followed(self):
        self.delete_response = lambda: web.Response(status=307, headers={'Location': '/rest/v3/short-urls/other1'})
        self.assertEqual(await app.cleanup_expired_slugs(), [])
        self.assertEqual(self.requests, [('GET', SLUG), ('DELETE', SLUG)])
        self.assertEqual(app.load_slugs_db(), {SLUG: self.owner})

    async def test_generic_http_200_does_not_confirm_deletion(self):
        self.delete_response = lambda: web.Response(status=200, text="OK")
        self.assertEqual(await app.cleanup_expired_slugs(), [])
        self.assertEqual(app.load_slugs_db(), {SLUG: self.owner})
        self.assertEqual(self.requests, [('GET', SLUG), ('DELETE', SLUG), ('GET', SLUG)])

    async def test_http_200_followed_by_confirmed_absence(self):
        self.delete_response = lambda: web.Response(status=200)
        replies = iter([web.json_response(self.info), self.missing()])
        self.get_response = lambda: next(replies)
        self.assertEqual(await app.cleanup_expired_slugs(), [SLUG])
        self.assertEqual(app.load_slugs_db(), {})

    async def test_delete_network_failure_preserves_legacy_owner(self):
        app.save_slugs_db({SLUG: 101})
        with patch.object(app, 'delete_short_link', new_callable=AsyncMock,
                          side_effect=TimeoutError('network')):
            self.assertEqual(await app.cleanup_expired_slugs(), [])
        self.assertEqual(app.load_slugs_db(), {SLUG: 101})

    def setup_file(self):
        filename = 'expired.txt'
        self.info['longUrl'] = 'https://short.example/files/' + filename
        self.info['meta']['validUntil'] = None
        self.owner['long_url'] = self.info['longUrl']
        app.save_slugs_db({SLUG: self.owner})
        app.register_file(filename, 1, 101)
        path = self.root / filename
        path.write_text('synthetic file')
        return filename, path

    async def test_deleted_file_retries_after_failed_lookup(self):
        filename, path = self.setup_file()
        self.get_response = lambda: web.Response(status=503)
        deleted = app.cleanup_expired_files()
        self.assertEqual(deleted, [filename])
        self.assertFalse(path.exists())
        self.assertEqual(await app.cleanup_expired_slugs(deleted), [])
        self.assertEqual(app.get_slug_owner(SLUG), 101)
        self.get_response = lambda: web.json_response(self.info)
        self.assertEqual(await app.cleanup_expired_slugs(), [SLUG])
        self.assertEqual(app.load_slugs_db(), {})

    async def test_deleted_file_retries_after_failed_delete(self):
        filename, _ = self.setup_file()
        self.delete_response = lambda: web.Response(status=503)
        self.assertEqual(await app.cleanup_expired_slugs(app.cleanup_expired_files()), [])
        self.assertEqual(app.get_slug_owner(SLUG), 101)
        self.delete_response = lambda: web.Response(status=204)
        self.assertEqual(await app.cleanup_expired_slugs(), [SLUG])

    async def test_file_marker_survives_restart_before_first_api_pass(self):
        _, path = self.setup_file()
        app.cleanup_expired_files()
        self.assertFalse(path.exists())
        self.assertEqual(app.cleanup_expired_files(), [])
        self.assertEqual(await app.cleanup_expired_slugs(), [SLUG])

    async def test_list_keeps_failed_expired_link(self):
        self.delete_response = lambda: web.Response(status=503)
        wait = SimpleNamespace(edit_text=AsyncMock())
        msg = SimpleNamespace(from_user=SimpleNamespace(id=101),
                              answer=AsyncMock(return_value=wait))
        await app.cmd_list(msg)
        self.assertEqual(app.get_slug_owner(SLUG), 101)
        self.assertIn(SLUG, wait.edit_text.call_args.args[0])

    async def test_expired_file_does_not_delete_retargeted_link(self):
        self.setup_file()
        # Shlink target now differs from the original stored URL.
        self.info['longUrl'] = 'https://example.net/new'
        self.assertEqual(await app.cleanup_expired_slugs(app.cleanup_expired_files()), [])
        self.assertEqual(app.get_slug_owner(SLUG), 101)
        self.assertEqual(self.requests, [('GET', SLUG)])

    async def test_manual_failed_delete_keeps_file_and_owner(self):
        _, path = self.setup_file()
        self.delete_response = lambda: web.Response(status=404, text='Proxy not found')
        wait = SimpleNamespace(edit_text=AsyncMock())
        msg = SimpleNamespace(from_user=SimpleNamespace(id=101),
                              text='/delete https://short.example/' + SLUG,
                              answer=AsyncMock(return_value=wait))
        await app.cmd_delete(msg)
        self.assertTrue(path.exists())
        self.assertEqual(app.get_slug_owner(SLUG), 101)
        self.assertIn('Ошибка', wait.edit_text.call_args.args[0])

    async def test_manual_confirmed_delete_removes_file_and_owner(self):
        _, path = self.setup_file()
        wait = SimpleNamespace(edit_text=AsyncMock())
        msg = SimpleNamespace(from_user=SimpleNamespace(id=101),
                              text='/delete https://short.example/' + SLUG,
                              answer=AsyncMock(return_value=wait))
        await app.cmd_delete(msg)
        self.assertFalse(path.exists())
        self.assertEqual(app.load_slugs_db(), {})
        self.assertIn('удалена', wait.edit_text.call_args.args[0])
