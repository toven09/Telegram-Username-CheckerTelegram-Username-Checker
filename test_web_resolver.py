import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from config.settings import Config
from services.web_resolver import Resolver, classify, retry_delay

GENERIC = '''<html><head><meta property="og:title" content="Telegram: Contact @abcde"></head>
<div class="tgme_page_description">If you have Telegram, you can contact <a>@abcde</a> right away.</div></html>'''
PROFILE = '''<div class="tgme_page_title"><span>Example</span></div><div class="tgme_page_extra">@abcde</div>'''


class PreviewTests(unittest.TestCase):
    def test_generic_candidate(self):
        self.assertEqual(classify('abcde', GENERIC).kind, 'missing')

    def test_matching_profile(self):
        self.assertEqual(classify('abcde', PROFILE).kind, 'taken')

    def test_unknown_not_candidate(self):
        for page in ('', '<h1>Access denied</h1>', GENERIC.replace('@abcde', '@other'),
                     '<div class="tgme_page_title">Some name</div>'):
            self.assertEqual(classify('abcde', page).kind, 'error')

    def test_retry_after(self):
        self.assertEqual(retry_delay(None), 900)
        self.assertEqual(retry_delay('1800'), 1800)
        self.assertEqual(retry_delay('oops'), 900)

    def test_config_without_mtproto(self):
        with tempfile.TemporaryDirectory() as path, patch.dict(os.environ, {
                'BOT_TOKEN':'123:test', 'OWNER_ID':'1', 'DATA_DIR':path}, clear=True), patch('config.settings.load_dotenv'):
            cfg = Config.load()
            self.assertEqual(cfg.owner, 1)
            self.assertEqual(cfg.admins, frozenset())


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, status, content=b'', headers=None, content_type='text/html'):
        async def chunks(size):
            yield content
        session = MagicMock()
        response = session.get.return_value.__aenter__.return_value
        response.status = status
        response.headers = headers or {}
        response.content_type = content_type
        response.content.iter_chunked = chunks
        result = await Resolver(session)._telegram('abcde')
        self.assertEqual(session.get.call_args.args[0], 'https://t.me/abcde')
        self.assertFalse(session.get.call_args.kwargs['allow_redirects'])
        return result

    async def test_good_response(self):
        self.assertEqual((await self.request(200, GENERIC.encode())).kind, 'missing')

    async def test_rate_limit(self):
        for status in (403,429,503):
            result = await self.request(status, headers={'Retry-After':'1800'})
            self.assertEqual((result.kind, result.wait), ('flood',1800))

    async def test_bad_response(self):
        for status in (302,404,500):
            self.assertEqual((await self.request(status)).kind, 'error')
        self.assertEqual((await self.request(200,b'x'*524289)).kind,'error')
        self.assertEqual((await self.request(200,GENERIC.encode(),content_type='application/json')).kind,'error')

    async def test_invalid_no_network(self):
        session = MagicMock()
        self.assertEqual((await Resolver(session).resolve('../bad')).kind,'invalid')
        session.get.assert_not_called()
