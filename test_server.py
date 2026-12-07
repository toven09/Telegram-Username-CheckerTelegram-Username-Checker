"""Headless startup, network metadata and server loop limits without live writes."""
import asyncio
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

import server
from desktop.journal import Journal
from desktop.settings import Settings, api_config
from services.network import telegram_endpoint


def test_headless_import_has_no_tkinter_dependency():
    result = subprocess.run([sys.executable, '-c', "import server,sys; assert 'tkinter' not in sys.modules"],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_server_config_does_not_need_bot_credentials(tmp_path):
    with patch.dict(os.environ, {'API_ID': '12345', 'API_HASH': 'a' * 32}, clear=True):
        cfg, settings = server.configuration(tmp_path)
        assert cfg.token == '' and settings.lengths == '5'
        assert settings.price == '100.00'
    with patch.dict(os.environ, {'API_ID': '12345', 'API_HASH': 'a' * 32,
                                 'FUNPAY_FIELDS_JSON': '[]'}, clear=True):
        with pytest.raises(ValueError):
            server.configuration(tmp_path)


def test_reconcile_requires_username_before_loading_or_connecting():
    with patch('server.data_dir') as data, patch('server.run', new_callable=AsyncMock) as run:
        with pytest.raises(SystemExit) as exc:
            server.main(['--reconcile'])
        assert exc.value.code == 2
        data.assert_not_called()
        run.assert_not_called()


def test_network_probe_reads_only_endpoint_metadata(tmp_path):
    path = tmp_path / 'telegram_user.session'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE sessions(server_address TEXT, port INTEGER)')
        db.execute("INSERT INTO sessions VALUES('149.154.175.51',443)")
    assert telegram_endpoint(tmp_path) == ('149.154.175.51', 443)


@pytest.mark.parametrize('creates', [True, False])
def test_loop_does_not_reset_channel_budget_or_spin_when_exhausted(tmp_path, creates):
    async def run():
        cfg = api_config('12345', 'a' * 32, tmp_path)
        settings = Settings(count=1, channel_limit=2, publish_lots=False)
        observed = []

        @asynccontextmanager
        async def connected(_):
            yield object()

        class FakeEngine:
            def __init__(self, client, journal, emit, stop, publisher):
                self.journal = journal

            async def scan(self, settings):
                observed.append(settings.channel_limit)
                if creates:
                    name = f'name{len(observed)}'
                    self.journal.add(name)
                    self.journal.set(name, 'claimed', channel_id=len(observed), channel_hash='456')

        with patch('server.connected', connected), patch('server.SalesEngine', FakeEngine), \
                patch('server.pause', new_callable=AsyncMock):
            await server.run(cfg, settings, '', threading.Event(), loop=True)
        assert observed == ([2, 1] if creates else [2])
    asyncio.run(run())
