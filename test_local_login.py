"""Validate local authentication input without contacting Telegram."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telethon import errors

from config.settings import Config, DEFAULTS
from main import login
from mtproto.login import LoginError, read_code, read_password, read_phone


def test_empty_or_invalid_codes_are_not_sent(capsys):
    with patch('builtins.input', side_effect=['', '   ', '12x', ' 61 645 ']):
        assert read_code() == '61645'
    assert 'Пустой ввод не отправлен' in capsys.readouterr().out


def test_phone_prompt_rejects_bot_tokens():
    with patch('builtins.input', side_effect=['', '123:token', '+1 (555) 000-0000']):
        assert read_phone() == '15550000000'


def test_password_is_hidden_and_not_printed(capsys):
    secret = 'LocalTestSecret!'
    with patch('mtproto.login.getpass.getpass', side_effect=['', secret]):
        assert read_password() == secret
    output = capsys.readouterr().out
    assert 'Символы при вводе скрыты' in output
    assert secret not in output


def test_login_passes_local_prompts_and_preserves_session(tmp_path):
    async def run():
        cfg = Config('123:test', frozenset({1}), tmp_path, DEFAULTS, 1,
                     api_id=12345, api_hash='a' * 32, check_method='api')
        client = AsyncMock()
        client.get_me.return_value = SimpleNamespace(bot=False)
        with patch('mtproto.client.make_client', return_value=client):
            await login(cfg)
        client.start.assert_awaited_once_with(phone=read_phone, code_callback=read_code,
                                              password=read_password, max_attempts=3)
        client.disconnect.assert_awaited_once()
        client.log_out.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize('error,message', [
    (errors.FloodWaitError(None, capture=240), '240'),
    (errors.PasswordHashInvalidError(None), 'Облачный пароль'),
    (errors.PhoneNumberInvalidError(None), 'номер'),
    (errors.ApiIdInvalidError(None), 'API_ID/API_HASH'),
])
def test_login_failure_is_actionable_and_disconnects(tmp_path, error, message):
    async def run():
        cfg = Config('123:test', frozenset({1}), tmp_path, DEFAULTS, 1,
                     api_id=12345, api_hash='a' * 32, check_method='api')
        client = AsyncMock()
        client.start.side_effect = error
        with patch('mtproto.client.make_client', return_value=client):
            with pytest.raises(LoginError, match=message):
                await login(cfg)
        client.disconnect.assert_awaited_once()
    asyncio.run(run())
