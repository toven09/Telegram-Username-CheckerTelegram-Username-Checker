import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
import pytest
from config.settings import DEFAULTS
from repositories.store import Store
from services.web_resolver import Resolver, Result, classify
from services.fragment import classify_fragment


def test_channel_without_subscribers():
    page = '''<meta property="og:title" content="Родная суета 😂"><meta property="og:description" content="You can view and join @otdlb right away."><meta property="al:android:url" content="tg://resolve?domain=otdlb"><div class="tgme_page_title">Родная суета 😂</div><div class="tgme_page_extra">no subscribers</div>'''
    assert classify('otdlb',page).kind == 'taken'
    assert classify('other',page).kind == 'error'


def test_fragment_listing():
    page = '<div class="tm-section-header-title">@abcde</div><span class="tm-status-avail">For sale</span>'
    assert classify_fragment('abcde',page) == 'for sale'
    assert classify_fragment('other',page) is None
    assert classify_fragment('abcde','<h1>Access denied</h1>') is None


def test_migration():
    with tempfile.TemporaryDirectory() as d:
        store = Store(Path(d)/'queue.sqlite',DEFAULTS)
        try:
            store.start('5',1)
            with store.db:
                store.db.execute("UPDATE usernames SET status='available', checked_at=1, first_checked_at=1")
            assert len(store.available()) == 1
            assert store.migrate_fragment_filter() == 1
            assert store.available() == []
            assert store.counts() == {'new':1}
            assert store.migrate_fragment_filter() == 0
        finally: store.db.close()


def test_resolver_gate():
    import asyncio
    async def run():
        r = Resolver(MagicMock()); r._telegram = AsyncMock(return_value=Result('missing')); r._fragment = AsyncMock(return_value=Result('taken',detail='Fragment: sold'))
        assert (await r.resolve('abcde')).kind == 'taken'
        r._telegram.return_value = Result('taken'); r._fragment.reset_mock()
        assert (await r.resolve('abcde')).kind == 'taken'; r._fragment.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize('status,location,expected',[(302,'/?query=abcde','missing'),(302,'https://other.example/?query=abcde','error'),(302,'/?query=other','error'),(429,'','flood'),(404,'','error')])
def test_fragment_http(status,location,expected):
    import asyncio
    session=MagicMock(); response=session.get.return_value.__aenter__.return_value
    response.status=status; response.headers={'Location':location}; response.content_type='text/html'
    assert asyncio.run(Resolver(session)._fragment('abcde')).kind == expected
    assert session.get.call_args.kwargs['allow_redirects'] is False
