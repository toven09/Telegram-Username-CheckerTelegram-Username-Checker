"""SQLite access/audit tests with no Telegram runtime dependency."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from repositories.store import Store


class AccessStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "queue.sqlite"
        self.store = Store(self.path, {})
        self.store.bind_access(1, (1, 2))

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_owner_protected(self):
        self.assertEqual(self.store.get_role(1), "owner")
        with self.assertRaises(PermissionError):
            self.store.remove_user(1)
        with self.assertRaises(PermissionError):
            self.store.add_user(1, "viewer", 1)
        with self.assertRaises(ValueError):
            self.store.add_user(3, "owner", 1)
        self.assertEqual(self.store.get_role(1), "owner")

    def test_bootstrap_and_revocation_persist(self):
        self.assertEqual(self.store.get_role(2), "admin")
        self.store.add_user(3, "viewer", 1)
        self.assertTrue(self.store.remove_user(2))
        self.store.db.close()
        self.store = Store(self.path, {})
        self.store.bind_access(1, (1, 2))
        self.assertIsNone(self.store.get_role(2))
        self.assertEqual(self.store.get_role(3), "viewer")
        self.assertEqual([r["user_id"] for r in self.store.list_users()], [1, 3])

    def test_role_changes(self):
        self.store.add_user(3, "viewer", 1)
        with self.assertRaises(PermissionError):
            self.store.add_user(3, "admin", 2)
        self.store.add_user(3, "admin", 1)
        self.assertEqual(self.store.get_role(3), "admin")
        with self.assertRaises(ValueError):
            self.store.add_user(2**100, "viewer", 1)

    def test_configured_owner_replacement(self):
        self.store.bind_access(4, (1, 2, 4))
        self.assertIsNone(self.store.get_role(1))
        self.assertEqual(self.store.get_role(4), "owner")
        self.assertEqual(self.store.get_role(2), "admin")

    def test_audit_persisted(self):
        self.store.audit(2, "dashboard:stop", '{"phase":"attempt"}')
        self.store.audit(1, "/settings", '{}')
        self.store.db.close()
        self.store = Store(self.path, {})
        rows = self.store.audit_recent(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["user_id"], rows[0]["action"]), (1, "/settings"))
        self.assertGreater(rows[0]["created_at"], 0)

    def test_schema_rejects_second_owner(self):
        with self.assertRaises(sqlite3.IntegrityError), self.store.db:
            self.store.db.execute("INSERT INTO users VALUES(5,'owner',0,1)")
