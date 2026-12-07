"""Offline contract tests. Telegram calls are mocked at the client boundary."""
import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile


from bot.export import render
from config.settings import Config, DEFAULTS
from services.web_resolver import Result
from repositories.store import Store
from services.names import generate, is_valid_username
from worker.runner import Worker


class Names(unittest.TestCase):
    def test_syntax(self):
        for name in ["_abc", "abc_", "ab__c", "abc1", "ab", "abcdefg", "_abcd",
                     "abcd_", "ab1cd", "абвгд", "a bcD", "abcde\n", "ábcde", ""]:
            with self.subTest(name=name):
                self.assertFalse(is_valid_username(name, True))
        for name in ["ABCDE", "abcdef", "aBcDe"]:
            self.assertTrue(is_valid_username(name, False))
        self.assertTrue(is_valid_username("a_b_c", True))
        self.assertFalse(is_valid_username("a_b_c", False))

    def test_generator(self):
        for length in (5, 6):
            for allow in (True, False):
                for _ in range(500):
                    name = generate(length, allow)
                    self.assertEqual(len(name), length)
                    self.assertTrue(is_valid_username(name, allow))


class Pipeline(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "queue.sqlite"
        self.defaults = DEFAULTS | {"delay_seconds": 1}
        self.store = Store(self.path, self.defaults)
        self.store.start("5", 1)
        self.api = AsyncMock()
        self.runner = Worker(self.store, self.api, AsyncMock())
        self.t = 100000.

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    async def lookup(self, at, response):
        job, _ = self.store.claim(at)
        self.assertIsNotNone(job)
        self.api.resolve.side_effect = [response]
        with patch("worker.runner.time.time", return_value=at):
            await self.runner.check(job)
        self.api.resolve.assert_awaited_with(job["username"])

    def reopen(self):
        self.store.db.close()
        self.store = Store(self.path, self.defaults)
        self.runner.store = self.store

    async def first_missing(self):
        await self.lookup(self.t, Result("missing"))
        self.assertEqual(self.store.available(), [])
        due = self.store.db.execute("SELECT due FROM usernames").fetchone()[0]
        self.assertTrue(self.t + 30 <= due <= self.t + 120)
        self.assertIsNone(self.store.claim(due - 0.1)[0])
        return due

    async def test_confirmation_after_restart(self):
        due = await self.first_missing()
        self.reopen()
        await self.lookup(due, Result("missing"))
        row, = self.store.available()
        self.assertEqual((row["first_checked_at"], row["checked_at"]), (self.t, due))
        self.assertIsNone(self.store.claim(due + 200)[0])
        with ZipFile(io.BytesIO(render([row]))) as z:
            self.assertEqual(z.read("candidates_5.txt").decode(), row[0] + "\n")
            self.assertEqual(z.read("candidates_6.txt"), b"")
            self.assertIn(row[0], z.read("candidates.csv").decode())

    async def test_invalid_confirmation(self):
        due = await self.first_missing()
        await self.lookup(due, Result("invalid"))
        self.assertEqual(self.store.counts(), {"invalid": 1})
        self.assertFalse(self.store.available())

    async def test_occupied_confirmation(self):
        await self.lookup(await self.first_missing(), Result("taken"))
        self.assertEqual(self.store.counts(), {"taken": 1})

    async def test_resolved(self):
        await self.lookup(self.t, Result("taken"))
        self.assertEqual(self.store.counts(), {"taken": 1})

    async def test_rpc_error(self):
        await self.lookup(self.t, Result("error", detail="offline"))
        self.assertGreater(self.store.control()["blocked_until"], self.t)
        self.assertEqual(self.store.counts(), {"error": 1})
        self.assertIn("offline", self.store.db.execute("SELECT error FROM usernames").fetchone()[0])

    async def test_flood_resume(self):
        due = await self.first_missing()
        await self.lookup(due, Result("flood", 240))
        self.reopen()
        self.assertEqual(self.store.control()["floods"], 1)
        self.assertIsNone(self.store.claim(due + 239)[0])
        await self.lookup(due + 240, Result("missing"))
        self.assertEqual(self.store.counts(), {"available": 1})

    def test_crash_and_manual_stop(self):
        row, _ = self.store.claim(self.t)
        self.store.stop()
        self.reopen()
        self.assertIsNone(self.store.claim(self.t + 20)[0])
        self.assertEqual(self.store.start("both", 20), 0)
        restored, _ = self.store.claim(self.t + 21)
        self.assertEqual(row["id"], restored["id"])

    async def test_rolling_limit(self):
        self.store.configure("hourly_limit", 1)
        await self.first_missing()
        self.assertEqual(self.store.claim(self.t + 121), (None, self.t + 3600))
        self.reopen()
        self.assertEqual(self.store.claim(self.t + 3599), (None, 0))
        await self.lookup(self.t + 3600, Result("invalid"))

    async def test_ui_access_and_menu(self):
        from aiogram import Bot
        from aiogram.types import Chat, Message, Update, User
        from bot.ui import DISCLAIMER, dispatcher
        cfg = Config("123:test", frozenset({1}), self.path.parent, self.defaults, 1)
        dp = dispatcher(cfg, self.store)
        async with Bot(cfg.token).context() as bot:
            with patch.object(Bot, "__call__", new_callable=AsyncMock) as send:
                for uid, text in [(1, "/start"), (2, "/stop"), (1, "/stop"), (1, "/search 6"),
                                  (1, "/settings daily_limit 7"), (1, "/stats"), (1, "/export")]:
                    msg = Message(message_id=1, date=datetime.now(timezone.utc), text=text,
                                  chat=Chat(id=uid, type="private"), from_user=User(id=uid, is_bot=False, first_name="A"))
                    await dp.feed_update(bot, Update(update_id=1, message=msg))
                    reply = send.await_args.args[0]
                    if text == "/start":
                        self.assertIn(DISCLAIMER, reply.text)
                        self.assertTrue(reply.reply_markup.inline_keyboard)
                    if text == "/stop":
                        self.assertEqual(self.store.control()["enabled"], int(uid == 2))
                    if text == "/export":
                        self.assertEqual(reply.document.filename, "candidates.zip")
                self.assertEqual(self.store.settings()["daily_limit"], 7)


# CHANGED: RBAC/middleware tests use actual aiogram dispatch with mocked transport.
class RoleMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_roles_and_audit(self):
        from aiogram import Bot
        from aiogram.types import Chat, Message, Update, User
        from bot.ui import dispatcher
        temp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(temp)
        store = Store(path / "queue.sqlite", DEFAULTS)
        self.addCleanup(store.db.close)
        cfg = Config("123:test", frozenset({2}), path, DEFAULTS, 1, owner_id=1)
        dp = dispatcher(cfg, store)
        store.add_user(3, "viewer", 1)
        store.start("5", 1)
        async with Bot(cfg.token).context() as bot:
            with patch.object(Bot, "__call__", new_callable=AsyncMock) as send:
                async def feed(uid, text):
                    msg = Message(message_id=1, date=datetime.now(timezone.utc), text=text,
                                  chat=Chat(id=uid, type="private"),
                                  from_user=User(id=uid, is_bot=False, first_name="A"))
                    await dp.feed_update(bot, Update(update_id=1, message=msg))
                    return send.await_args.args[0]

                for command in ("/stop", "/settings daily_limit 7", "/search 6"):
                    reply = await feed(3, command)
                    self.assertIn("Недостаточно прав", reply.text)
                self.assertTrue(store.control()["enabled"])
                self.assertEqual(store.settings()["daily_limit"], DEFAULTS["daily_limit"])
                self.assertFalse(store.audit_recent())
                self.assertIn("В очереди", (await feed(3, "/stats")).text)
                await feed(2, "/stop")
                self.assertFalse(store.control()["enabled"])
                await feed(2, "/settings daily_limit 7")
                self.assertEqual(store.settings()["daily_limit"], 7)
                await feed(2, "/search 6")
                self.assertTrue(store.control()["enabled"])
                self.assertEqual([r["action"] for r in store.audit_recent()],
                                 ["/search", "/settings", "/stop"])

    async def test_callback_audit_and_owner_only_sections(self):
        from aiogram.types import CallbackQuery, User
        from bot.middleware.audit import AuditMiddleware
        from bot.middleware.auth import allows

        self.assertFalse(allows("viewer", callback="dashboard:start"))
        self.assertFalse(allows("admin", callback="access:delete:3"))
        self.assertTrue(allows("owner", callback="access:delete:3"))
        temp = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(Path(temp) / "queue.sqlite", DEFAULTS)
        self.addCleanup(store.db.close)
        event = CallbackQuery(id="test", from_user=User(id=1, is_bot=False, first_name="A"),
                              chat_instance="test", data="dashboard:refresh")
        handler = AsyncMock()
        await AuditMiddleware(store)(handler, event, {"role": "owner", "user_id": 1})
        handler.assert_awaited_once()
        self.assertEqual(store.audit_recent()[0]["action"], "dashboard:refresh")
