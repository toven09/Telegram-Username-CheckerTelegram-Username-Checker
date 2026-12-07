"""Exercise Telethon's real request loop with a simulated DC migration."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon import errors, functions, types

from config.settings import Config, DEFAULTS
from main import login
from mtproto.client import make_client


@pytest.mark.parametrize('for_login', [False, True])
def test_request_policy_preserves_worker_behavior(tmp_path, for_login):
    async def run():
        cfg = Config('123:test', frozenset({1}), tmp_path, DEFAULTS, 1,
                     api_id=12345, api_hash='a' * 32, check_method='api')
        client = make_client(cfg, for_login=for_login)
        sender = MagicMock()
        sends = 0

        def send(request, **kwargs):
            nonlocal sends
            sends += 1
            future = asyncio.get_running_loop().create_future()
            if sends == 1:
                future.set_exception(errors.PhoneMigrateError(request, capture=1))
            else:
                future.set_result(True)
            return future

        sender.send.side_effect = send
        request = functions.auth.SendCodeRequest('15550000000', 12345, 'a' * 32, types.CodeSettings())
        try:
            with patch.object(client, '_switch_dc', new_callable=AsyncMock) as switch, \
                    patch.object(client, 'is_user_authorized', new_callable=AsyncMock, return_value=False):
                if for_login:
                    assert await client._call(sender, request) is True
                    assert sends == 2
                else:
                    with pytest.raises(errors.PhoneMigrateError):
                        await client._call(sender, request)
                    assert sends == 1
                switch.assert_awaited_once_with(1)

            # Login retries must remain finite even if every response requests migration.
            sender.send.reset_mock()

            def migrate(request, **kwargs):
                future = asyncio.get_running_loop().create_future()
                future.set_exception(errors.PhoneMigrateError(request, capture=1))
                return future

            sender.send.side_effect = migrate
            with patch.object(client, '_switch_dc', new_callable=AsyncMock), \
                    patch.object(client, 'is_user_authorized', new_callable=AsyncMock, return_value=False):
                with pytest.raises(errors.PhoneMigrateError):
                    await client._call(sender, request)
            assert sender.send.call_count == (4 if for_login else 1)

            # FloodWait remains visible to the caller rather than being retried.
            sender.send.reset_mock()

            def flood(request, **kwargs):
                future = asyncio.get_running_loop().create_future()
                future.set_exception(errors.FloodWaitError(request, capture=120))
                return future

            sender.send.side_effect = flood
            with pytest.raises(errors.FloodWaitError) as caught:
                await client._call(sender, request)
            assert caught.value.seconds == 120
            assert sender.send.call_count == 1
        finally:
            await client.disconnect()
    asyncio.run(run())


def test_login_uses_migration_budget_and_disconnects(tmp_path):
    async def run():
        cfg = Config('123:test', frozenset({1}), tmp_path, DEFAULTS, 1,
                     api_id=12345, api_hash='a' * 32, check_method='api')
        for fail in (False, True):
            client = AsyncMock()
            client.get_me.return_value = type('User', (), {'bot': False})()
            if fail:
                client.start.side_effect = OSError('Simulated connection failure')
            with patch('mtproto.client.make_client', return_value=client) as factory:
                if fail:
                    with pytest.raises(OSError):
                        await login(cfg)
                else:
                    await login(cfg)
                factory.assert_called_once_with(cfg, for_login=True)
                client.disconnect.assert_awaited_once()
    asyncio.run(run())
