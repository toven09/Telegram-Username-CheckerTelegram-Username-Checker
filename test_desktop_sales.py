"""Offline acceptance checks for channel ownership, staged writes and offer creation."""
import asyncio
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
from telethon import functions, types

from desktop.engine import SalesEngine, Stopped
from desktop.journal import Journal
from desktop.settings import Settings, api_config
from services.funpay import FunPayError, PublicationUnknown, build_payload, lot_text, parse_form


FORM = '''<form class="form-offer-editor">
<input name="csrf_token" value="test-csrf"><input name="node_id" value="3701">
<input name="offer_id" value="0"><input name="price" value="100">
<input name="amount" value="9"><input type="checkbox" name="active" checked>
<textarea name="fields[summary][ru]"></textarea><textarea name="fields[desc][ru]"></textarea>
<textarea name="fields[summary][en]"></textarea><textarea name="fields[desc][en]"></textarea>
<div class="form-group"><label>Тип</label><select name="fields[type]">
<option value="">Выберите</option><option value="regular">Обычный</option></select></div>
<span class="form-control-feedback">₽</span></form>'''


def test_desktop_config_needs_no_bot_token(tmp_path):
    cfg = api_config('12345', 'a' * 32, tmp_path)
    assert cfg.token == '' and not cfg.admins
    assert cfg.api_id == 12345
    with pytest.raises(ValueError):
        api_config('bad', 'a' * 32, tmp_path)
    settings = Settings()
    assert settings.category == 3701 and settings.price == '100.00'
    settings.save(tmp_path)
    assert 'golden_key' not in (tmp_path / 'desktop_settings.json').read_text()
    assert Settings.load(tmp_path) == settings


def test_live_form_validation_and_safe_payload():
    form = parse_form(FORM)
    with pytest.raises(FunPayError, match='Выберите'):
        build_payload(form, 'naveli', '100', {})
    form.fields.update({'secrets': 'old-secret', 'images': 'old-image', 'deleted': '1'})
    payload = build_payload(form, 'naveli', '100', {'fields[type]': 'regular'})
    assert payload['price'] == '100' and payload['offer_id'] == '0'
    assert payload['amount'] == '1' and payload['deactivate_after_sale'] == 'on'
    assert payload['auto_delivery'] == '' and payload['active'] == 'on'
    assert not {'secrets', 'images', 'deleted'} & payload.keys()
    assert 'не коллекционный' in payload['fields[desc][ru]']
    assert 'https://t.me/naveli' in payload['fields[desc][ru]']
    for bad in (FORM.replace('3701', '9999'), FORM.replace('₽', '$'),
                FORM.replace('name="csrf_token"', 'name="unknown"'), FORM.replace('value="0"', 'value="123"')):
        with pytest.raises(FunPayError):
            parse_form(bad)
    with pytest.raises(ValueError):
        lot_text('bad_name')
    form.choices[0]['options'].append(('nft', 'Коллекционный NFT'))
    with pytest.raises(FunPayError, match='обычный'):
        build_payload(form, 'naveli', '100', {'fields[type]': 'nft'})


def test_journal_recovers_ambiguous_stages_without_repeating(tmp_path):
    path = tmp_path / 'test.sqlite'
    journal = Journal(path)
    for name, stage in [('naveli', 'creating'), ('milor', 'assigning'), ('kalora', 'publishing')]:
        journal.add(name)
        journal.set(name, stage, channel_id=123 if name != 'naveli' else None, channel_hash='456')
    journal.close()
    journal = Journal(path)
    try:
        assert journal.get('naveli')['status'] == 'create_unknown'
        assert journal.get('milor')['status'] == 'channel_ready'
        assert journal.get('milor')['channel_id'] == 123
        assert journal.get('kalora')['status'] == 'publish_unknown'
    finally:
        journal.close()


class Telegram:
    def __init__(self):
        self.requests = []
        self.channel = types.Channel(id=123, title='@naveli', photo=types.ChatPhotoEmpty(),
            date=datetime.now(timezone.utc), creator=True, broadcast=True, access_hash=456)
        self.available = True
        self.create_failure = None
        self.after_create = None

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.account.CheckUsernameRequest):
            return True
        if isinstance(request, functions.channels.CreateChannelRequest):
            if self.create_failure:
                raise self.create_failure
            if self.after_create:
                self.after_create()
            return SimpleNamespace(chats=[self.channel])
        if isinstance(request, functions.channels.GetChannelsRequest):
            return SimpleNamespace(chats=[self.channel])
        if isinstance(request, functions.channels.CheckUsernameRequest):
            return self.available
        if isinstance(request, functions.channels.UpdateUsernameRequest):
            self.channel.username = request.username
            return True
        raise AssertionError(type(request).__name__)


def publisher():
    result = AsyncMock()
    result.form.return_value = parse_form(FORM)
    result.find.return_value = None
    async def publish(name, price, selections, before_post):
        before_post()
        return 987
    result.publish.side_effect = publish
    return result


def setup(tmp_path):
    journal = Journal(tmp_path / 'test.sqlite')
    journal.add('naveli', 'found')
    telegram, market, stop, events = Telegram(), publisher(), threading.Event(), []
    engine = SalesEngine(telegram, journal, lambda *args: events.append(args), stop, market)
    settings = Settings(count=1, delay=1, channel_limit=1, funpay_fields={'fields[type]': 'regular'})
    return journal, telegram, market, stop, engine, settings


def test_complete_pipeline_and_no_duplicate_on_resume(tmp_path):
    async def run():
        journal, telegram, market, stop, engine, settings = setup(tmp_path)
        try:
            await engine.claim('naveli')
            await engine.publish('naveli', settings)
            row = journal.get('naveli')
            assert row['status'] == 'listed' and row['channel_id'] == 123 and row['offer_id'] == 987
            creates = [r for r in telegram.requests if isinstance(r, functions.channels.CreateChannelRequest)]
            updates = [r for r in telegram.requests if isinstance(r, functions.channels.UpdateUsernameRequest)]
            assert len(creates) == len(updates) == 1
            assert creates[0].broadcast is True and creates[0].megagroup is False
            assert updates[0].username == 'naveli'
            assert market.publish.await_args.args[:3] == ('naveli', '100.00', {'fields[type]': 'regular'})
            await engine.resume('naveli', settings)
            assert market.publish.await_count == 1
        finally:
            journal.close()
    asyncio.run(run())


def test_assignment_failure_keeps_private_channel_and_never_lists(tmp_path):
    async def run():
        journal, telegram, market, stop, engine, settings = setup(tmp_path)
        try:
            telegram.available = False
            with pytest.raises(ValueError):
                await engine.claim('naveli')
            assert journal.get('naveli')['status'] == 'channel_ready'
            assert journal.get('naveli')['channel_id'] == 123
            market.publish.assert_not_called()
            telegram.available = True
            await engine.claim('naveli')
            assert sum(isinstance(r, functions.channels.CreateChannelRequest) for r in telegram.requests) == 1
        finally:
            journal.close()
    asyncio.run(run())


def test_lost_create_response_is_not_retried(tmp_path):
    async def run():
        journal, telegram, market, stop, engine, settings = setup(tmp_path)
        try:
            telegram.create_failure = TimeoutError()
            with pytest.raises(TimeoutError):
                await engine.claim('naveli')
            assert journal.get('naveli')['status'] == 'create_unknown'
            with pytest.raises(ValueError, match='неизвестен'):
                await engine.claim('naveli')
            assert sum(isinstance(r, functions.channels.CreateChannelRequest) for r in telegram.requests) == 1
            market.publish.assert_not_called()
        finally:
            journal.close()
    asyncio.run(run())


def test_lost_publish_response_requires_read_only_reconciliation(tmp_path):
    async def run():
        journal, telegram, market, stop, engine, settings = setup(tmp_path)
        try:
            await engine.claim('naveli')
            async def fail(*args, before_post):
                before_post()
                raise PublicationUnknown('Simulated lost response')
            market.publish.side_effect = fail
            with pytest.raises(PublicationUnknown):
                await engine.publish('naveli', settings)
            assert journal.get('naveli')['status'] == 'publish_unknown'
            with pytest.raises(PublicationUnknown):
                await engine.resume('naveli', settings)
            assert market.publish.await_count == 1
            market.find.return_value = 987
            await engine.resume('naveli', settings)
            assert journal.get('naveli')['status'] == 'listed'
            market.verify.assert_awaited_once_with(987, 'naveli', '100.00')
            assert market.publish.await_count == 1
        finally:
            journal.close()
    asyncio.run(run())


def test_stop_after_create_prevents_assignment_and_publication(tmp_path):
    async def run():
        journal, telegram, market, stop, engine, settings = setup(tmp_path)
        try:
            telegram.after_create = stop.set
            with pytest.raises(Stopped):
                await engine.claim('naveli')
            assert journal.get('naveli')['status'] == 'channel_ready'
            assert not any(isinstance(r, functions.channels.UpdateUsernameRequest) for r in telegram.requests)
            market.publish.assert_not_called()
        finally:
            journal.close()
    asyncio.run(run())


def test_wrong_owner_never_gets_a_lot(tmp_path):
    async def run():
        journal, telegram, market, stop, engine, settings = setup(tmp_path)
        try:
            await engine.claim('naveli')
            telegram.channel.creator = False
            with pytest.raises(ValueError, match='владение'):
                await engine.publish('naveli', settings)
            market.publish.assert_not_called()
        finally:
            journal.close()
    asyncio.run(run())


def test_scan_runs_whole_pipeline_and_stops_at_channel_limit(tmp_path):
    async def run():
        journal, telegram, market, stop, engine, settings = setup(tmp_path)
        try:
            with journal.db:
                journal.db.execute('DELETE FROM sales')
            settings.count = 10
            with patch('desktop.engine.generate', return_value='naveli'):
                await engine.scan(settings)
            assert journal.get('naveli')['status'] == 'listed'
            assert market.publish.await_count == 1
            assert sum(isinstance(r, functions.account.CheckUsernameRequest) for r in telegram.requests) == 1
        finally:
            journal.close()
    asyncio.run(run())


def test_missing_funpay_fields_prevent_channel_creation(tmp_path):
    async def run():
        journal, telegram, market, stop, engine, settings = setup(tmp_path)
        try:
            settings.funpay_fields = {}
            with pytest.raises(FunPayError, match='Выберите'):
                await engine.scan(settings)
            assert not telegram.requests
            market.publish.assert_not_called()
        finally:
            journal.close()
    asyncio.run(run())
