"""Result-card permissions and manual exclusion through actual dispatch."""
import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from bot.export import render
from bot.ui import dashboard, dispatcher
from config.settings import Config, DEFAULTS
from repositories.store import Store


class ResultCards(unittest.IsolatedAsyncioTestCase):
    async def test_confirmation_permissions_and_persistence(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = Store(path / "test.sqlite", DEFAULTS)
        store.bind_access(1)
        store.add_user(2, "viewer", 1)
        store.start("5", 1)
        with store.db:
            store.db.execute("UPDATE usernames SET username='bhtwy', status='available', "
                             "first_checked_at=100, checked_at=200")
        dp = dispatcher(Config("123:test", frozenset({1}), path, DEFAULTS, 1), store)
        try:
            async with Bot("123:test").context() as bot:
                with patch.object(Bot, "__call__", new_callable=AsyncMock) as send:
                    async def click(uid, action):
                        message = Message(message_id=1, date=datetime.now(timezone.utc), text="Panel",
                                          chat=Chat(id=uid, type="private"))
                        callback = CallbackQuery(id="test", chat_instance="test", data=action,
                                                 message=message, from_user=User(
                                                     id=uid, is_bot=False, first_name="User"))
                        await dp.feed_update(bot, Update(update_id=1, callback_query=callback))

                    await click(2, "results:open:bhtwy")
                    card = send.await_args.args[0]
                    self.assertIn("не подтверждена", card.text)
                    self.assertEqual(card.reply_markup.inline_keyboard[0][0].url, "https://t.me/bhtwy")
                    self.assertNotIn("results:reject:", str(card.reply_markup))
                    await click(2, "results:confirm:bhtwy")
                    self.assertTrue(store.candidate("bhtwy"))
                    self.assertTrue(send.await_args.args[0].show_alert)

                    await click(1, "results:reject:bhtwy")
                    self.assertIn("Подтверди", send.await_args.args[0].text)
                    self.assertTrue(store.candidate("bhtwy"))
                    await click(1, "results:confirm:bhtwy")
                    self.assertIsNone(store.candidate("bhtwy"))
                    self.assertFalse(store.reject_candidate("bhtwy"))
                    with ZipFile(io.BytesIO(render(store.available()))) as archive:
                        self.assertEqual(archive.read("candidates_5.txt"), b"")
                        self.assertNotIn(b"bhtwy", archive.read("candidates.csv"))
            store.db.close()
            store = Store(path / "test.sqlite", DEFAULTS)
            self.assertIsNone(store.candidate("bhtwy"))
            row = store.db.execute("SELECT status,error FROM usernames").fetchone()
            self.assertEqual(tuple(row), ("invalid", "Manual: rejected in Telegram"))
            self.assertIn("Недопустимые / исключённые: 1", dashboard(store))
        finally:
            store.db.close()
