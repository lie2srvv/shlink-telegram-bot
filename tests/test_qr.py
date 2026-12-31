import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from aiogram.types import Update
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendDocument, SendMessage

# Isolate imports from production credentials, files and Telegram requests.
with tempfile.TemporaryDirectory() as test_dir, patch.dict(os.environ, {
    "BOT_TOKEN": "123456:TEST_TOKEN",
    "SHLINK_API": "test-key",
    "SHLINK_DOMAIN": "https://short.example",
    "ADMIN_ID": "101",
    "FILES_DIR": test_dir,
}):
    import bot as app

SLUG = "abc123"
URL = f"https://short.example/{SLUG}"
INFO = {"shortUrl": URL, "meta": {"validUntil": None}}


def update(data, *, user=101, inline=False):
    callback = {
        "id": "test-callback", "from": {"id": user, "is_bot": False, "first_name": "Test"},
        "chat_instance": "test", "data": data,
    }
    if inline:
        callback["inline_message_id"] = "abc-inline"
    else:
        callback["message"] = {"message_id": 1, "date": 1, "chat": {"id": user, "type": "private"}, "text": "test"}
    return Update.model_validate({"update_id": 1, "callback_query": callback})


class QRTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []

        async def fake_request(bot, method, timeout=None):
            self.sent.append(method)
            return True

        self.session = patch.object(app.bot.session, "make_request", side_effect=fake_request)
        self.session.start()
        self.addCleanup(self.session.stop)
        self.addAsyncCleanup(app.bot.session.close)

    async def click(self, data=f"qr_{SLUG}", *, user=101, allowed=True, owner=101, info=INFO, inline=False):
        with patch.object(app, "is_allowed", return_value=allowed), patch.object(app, "get_slug_owner", return_value=owner), patch.object(app, "get_short_link_info", new_callable=AsyncMock) as lookup:
            if isinstance(info, Exception):
                lookup.side_effect = info
            else:
                lookup.return_value = info
            await app.dp.feed_update(app.bot, update(data, user=user, inline=inline))
            return lookup

    def documents(self):
        return [method for method in self.sent if isinstance(method, SendDocument)]

    def answers(self):
        return [method for method in self.sent if isinstance(method, AnswerCallbackQuery)]

    async def test_owner_gets_lossless_png(self):
        lookup = await self.click()
        lookup.assert_awaited_once_with(SLUG)
        doc, = self.documents()
        self.assertEqual(doc.chat_id, 101)
        self.assertEqual(doc.caption, URL)
        self.assertEqual(doc.document.filename, "qr-abc123.png")
        self.assertTrue(doc.document.data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(len(self.answers()), 1)

    async def test_inline_still_private(self):
        await self.click(inline=True)
        doc, = self.documents()
        self.assertEqual(doc.chat_id, 101)

    async def test_other_user_rejected_without_lookup(self):
        lookup = await self.click(user=202, owner=101)
        lookup.assert_not_awaited()
        self.assertFalse(self.documents())
        self.assertTrue(self.answers()[0].show_alert)

    async def test_disallowed_owner_rejected(self):
        lookup = await self.click(allowed=False)
        lookup.assert_not_awaited()
        self.assertFalse(self.documents())

    async def test_malformed_slug_rejected(self):
        lookup = await self.click("qr_../../secret")
        lookup.assert_not_awaited()
        self.assertFalse(self.documents())

    async def test_deleted_link_rejected(self):
        await self.click(info=None)
        self.assertFalse(self.documents())
        self.assertTrue(self.answers()[0].show_alert)

    async def test_expired_link_rejected(self):
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        await self.click(info={"shortUrl": URL, "meta": {"validUntil": past}})
        self.assertFalse(self.documents())
        self.assertTrue(self.answers()[0].show_alert)

    async def test_api_error_reported(self):
        await self.click(info=RuntimeError("test network failure"))
        self.assertFalse(self.documents())
        self.assertTrue(self.answers()[0].show_alert)

    async def test_new_url_and_file_show_button(self):
        for callback, pending, entry in [("exp_1", app.pending_url, "https://example.net"), ("fexp_1", app.pending_file, {"filename": "test.txt", "file_url": "https://short.example/files/test.txt"})]:
            self.sent.clear()
            pending[101] = entry
            with patch.object(app, "is_allowed", return_value=True), patch.object(app, "create_short_link", new_callable=AsyncMock, return_value=INFO), patch.object(app, "register_slug"), patch.object(app, "register_file"):
                await app.dp.feed_update(app.bot, update(callback))
            result = [m for m in self.sent if isinstance(m, EditMessageText)][-1]
            self.assertEqual(result.reply_markup.inline_keyboard[0][0].callback_data, f"qr_{SLUG}")

    async def test_inline_creation_shows_buttons(self):
        app.pending_inline["test"] = "https://example.net"
        with patch.object(app, "is_allowed", return_value=True), patch.object(app, "create_short_link", new_callable=AsyncMock, return_value=INFO), patch.object(app, "register_slug"):
            await app.dp.feed_update(app.bot, update("inexp_1_test", inline=True))
        for method_type in (EditMessageText, SendMessage):
            method, = [m for m in self.sent if isinstance(m, method_type)]
            self.assertEqual(method.reply_markup.inline_keyboard[0][0].callback_data, f"qr_{SLUG}")

if __name__ == "__main__":
    unittest.main()
