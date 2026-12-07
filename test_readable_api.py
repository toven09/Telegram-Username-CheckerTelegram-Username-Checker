"""Offline checks for readable names, authenticated validation and inline results."""
import asyncio
import os
import random
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from telethon import errors, functions

from bot.ui import API_NOTICE, dispatcher, home_rows, dashboard
from config.settings import Config, DEFAULTS, parse_setting
from main import resolver_session
from mtproto.client import API_EVIDENCE, Resolver, SessionUnavailable
from repositories.store import Store
from services.names import generate, is_readable
from services.web_resolver import Result
from worker.runner import Worker


def test_readable_generation():
    state = random.getstate()
    try:
        random.seed(851)
        for length in (5, 6):
            names = {generate(length, True) for _ in range(2000)}
            assert len(names) > 1900
            assert all(len(n) == length and n.isascii() and n.islower()
                       and n.isalpha() and is_readable(n) for n in names)
        assert not is_readable('bhtwy')
        assert not is_readable('nav_ia')
        assert is_readable('naveli')
        for name in ('bravo', 'velta', 'alton'):
            assert is_readable(name)
        for name in ('brrav', 'aaxxx', 'zzzzz', 'vel_а'):
            assert not is_readable(name)
        five_patterns = {''.join('v' if c in 'aeiou' else 'c' for c in generate(5)) for _ in range(500)}
        assert {'cvcvc', 'vcvcv', 'ccvcv', 'cvccv', 'vccvc'} <= five_patterns
    finally:
        random.setstate(state)


def test_api_responses():
    async def run():
        client = AsyncMock(return_value=True)
        resolver = Resolver(client)
        assert await resolver.resolve('naveli') == Result('available', detail=API_EVIDENCE)
        request = client.await_args.args[0]
        assert isinstance(request, functions.account.CheckUsernameRequest)
        assert request.username == 'naveli'
        client.return_value = False
        assert (await resolver.resolve('naveli')).kind == 'taken'
        client.return_value = None
        assert (await resolver.resolve('naveli')).kind == 'error'
        for error, kind in [(errors.UsernameInvalidError(None), 'invalid'),
                            (errors.UsernameOccupiedError(None), 'taken'),
                            (errors.UsernamePurchaseAvailableError(None), 'taken'),
                            (errors.FloodWaitError(None, capture=240), 'flood'),
                            (OSError('private details'), 'error')]:
            client.side_effect = error
            result = await resolver.resolve('naveli')
            assert result.kind == kind
            assert 'private details' not in result.detail
            if kind == 'flood':
                assert result.wait == 240
        client.reset_mock()
        assert (await resolver.resolve('ab1cd')).kind == 'invalid'
        client.assert_not_called()
        client.side_effect = errors.AuthKeyUnregisteredError(None)
        with pytest.raises(SessionUnavailable):
            await resolver.resolve('naveli')
    asyncio.run(run())


def test_api_config_and_secret_repr(tmp_path):
    env = {'BOT_TOKEN': '123:test', 'OWNER_ID': '1', 'DATA_DIR': str(tmp_path),
           'API_ID': '12345', 'API_HASH': 'a' * 32}
    with patch.dict(os.environ, env, clear=True), patch('config.settings.load_dotenv'):
        cfg = Config.load()
        assert cfg.check_method == 'api'
        assert cfg.session == tmp_path / 'telegram_user'
        assert env['API_HASH'] not in repr(cfg)
        os.environ['API_HASH'] = ''
        with pytest.raises(ValueError):
            Config.load()
    with pytest.raises(ValueError):
        parse_setting('allow_underscore', '1')


def test_authentication_gate_and_cleanup(tmp_path):
    async def run():
        cfg = Config('123:test', frozenset({1}), tmp_path, DEFAULTS, 1,
                     api_id=12345, api_hash='a' * 32, check_method='api')
        for authorized, bot_account in [(False, False), (True, True), (True, False)]:
            client = AsyncMock()
            client.is_user_authorized.return_value = authorized
            client.get_me.return_value = SimpleNamespace(bot=bot_account)
            with patch('mtproto.client.make_client', return_value=client):
                if authorized and not bot_account:
                    async with resolver_session(cfg) as resolver:
                        assert resolver.client is client
                else:
                    with pytest.raises(RuntimeError):
                        async with resolver_session(cfg):
                            pytest.fail('Unauthorized resolver was yielded')
            client.disconnect.assert_awaited_once()
    asyncio.run(run())


def test_legacy_filter_keeps_history(tmp_path):
    store = Store(tmp_path / 'queue.sqlite', DEFAULTS | {'allow_underscore': 1})
    try:
        with store.db:
            for name in ('bhtwy', 'naveli', 'ab_cd'):
                store.db.execute('INSERT INTO usernames(username,length,status,created_at,allow_underscore) '
                                 "VALUES(?,?,'available',0,1)", (name, len(name)))
        assert store.migrate_readable_names() == 2
        assert [r[0] for r in store.available()] == ['naveli']
        assert store.counts() == {'available': 1, 'invalid': 2}
        assert store.settings()['allow_underscore'] == 0
        assert store.migrate_readable_names() == 0
    finally:
        store.db.close()


def test_api_result_is_delivered_after_one_positive_response(tmp_path):
    async def run():
        store = Store(tmp_path / 'queue.sqlite', DEFAULTS | {'delay_seconds': 1})
        try:
            store.start('6', 1)
            notify = AsyncMock()
            resolver = AsyncMock()
            resolver.resolve.return_value = Result('available', detail=API_EVIDENCE)
            worker = Worker(store, resolver, notify)
            job, _ = store.claim(1000)
            with patch('worker.runner.time.time', return_value=1000):
                await worker.check(job)
            assert len(notify.await_args_list) == 2
            assert f'@{job["username"]}' in notify.await_args_list[0].args[0]
            assert 'подтвердил доступность' in notify.await_args_list[0].args[0]
            assert 'завершена' in notify.await_args_list[1].args[0]
            assert store.candidate(job['username'])['error'] == API_EVIDENCE
            assert store.counts() == {'available': 1}
            assert store.candidate(job['username'])['first_checked_at'] == 1000
            assert store.candidate(job['username'])['checked_at'] == 1000
            resolver.resolve.assert_awaited_once_with(job['username'])
        finally:
            store.db.close()
    asyncio.run(run())


def test_names_in_message_and_page_navigation(tmp_path):
    async def run():
        store = Store(tmp_path / 'queue.sqlite', DEFAULTS)
        try:
            store.bind_access(1)
            store.add_user(2, 'viewer', 1)
            store.start('both', 12)
            with store.db:
                store.db.execute("UPDATE usernames SET status='available', first_checked_at=100, "
                                 "checked_at=200, error=?", (API_EVIDENCE,))
            cfg = Config('123:test', frozenset({1}), tmp_path, DEFAULTS, 12, check_method='api')
            dp = dispatcher(cfg, store)
            async with Bot(cfg.token).context() as bot:
                with patch.object(Bot, '__call__', new_callable=AsyncMock) as send:
                    async def click(action):
                        msg = Message(message_id=1, date=datetime.now(timezone.utc),
                                      chat=Chat(id=2, type='private'))
                        cb = CallbackQuery(id='test', chat_instance='test', data=action,
                                           message=msg, from_user=User(id=2, is_bot=False, first_name='User'))
                        await dp.feed_update(bot, Update(update_id=1, callback_query=cb))
                        return send.await_args.args[0]
                    first = await click('results:show')
                    data = store.available()
                    assert f'<code>@{data[0][0]}</code>' in first.text
                    assert API_NOTICE in first.text
                    assert first.text.count('<code>') == 8
                    assert 'export:zip' not in str(first.reply_markup)
                    second = await click('results:page:1')
                    assert second.text.count('<code>') == 4
                    assert f'@{data[8][0]}' in second.text
                    card = await click(f'results:open:{data[0][0]}')
                    assert API_NOTICE in card.text
                    assert 'results:reject:' not in str(card.reply_markup)
                    message = Message(message_id=1, date=datetime.now(timezone.utc), text='/results',
                                      chat=Chat(id=2, type='private'),
                                      from_user=User(id=2, is_bot=False, first_name='User'))
                    await dp.feed_update(bot, Update(update_id=2, message=message))
                    assert '<code>@' in send.await_args.args[0].text
            assert 'export:zip' not in str(home_rows('owner'))
        finally:
            store.db.close()
    asyncio.run(run())


def test_concurrent_notifications_complete_batch_once(tmp_path):
    async def run():
        store = Store(tmp_path / 'queue.sqlite', DEFAULTS | {'delay_seconds': 1})
        try:
            store.start('both', 2)
            with store.db:
                store.db.execute('UPDATE usernames SET first_checked_at=900')
            first, _ = store.claim(1000)
            second, _ = store.claim(1002)
            messages = []
            release = asyncio.Event()

            async def notify(message):
                messages.append(message)
                if message.startswith('<b>'):
                    await release.wait()

            resolver = AsyncMock()
            resolver.resolve.return_value = Result('available', detail=API_EVIDENCE)
            worker = Worker(store, resolver, notify)
            tasks = [asyncio.create_task(worker.check(job)) for job in (first, second)]
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(*tasks)
            assert sum('завершена' in m for m in messages) == 1
        finally:
            store.db.close()
    asyncio.run(run())


def test_dashboard_explains_pacing_and_does_not_claim_empty_results(tmp_path):
    store = Store(tmp_path / 'queue.sqlite', DEFAULTS)
    try:
        store.start('5', 1)
        with store.db:
            store.db.execute('UPDATE control SET next_slot=1008.1')
        with patch('bot.ui.time.time', return_value=1000):
            text = dashboard(store, method='api')
        assert 'Интервал запросов: 90 сек.' in text
        assert 'До следующей проверки: 9 сек.' in text
        assert 'Лимит: 30 в час, 200 в сутки' in text
        assert API_NOTICE not in text
        store.stop()
        assert 'До следующей проверки:' not in dashboard(store, method='api')
    finally:
        store.db.close()
