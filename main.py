"""Start the Telegram UI with an authenticated API or public-page resolver."""
import argparse
import asyncio
import logging
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from filelock import FileLock

from bot.ui import dispatcher, keyboard
from config.settings import Config
from services.web_resolver import Resolver
from repositories.store import Store
from worker.runner import Worker
from mtproto.login import LoginError, read_phone, read_code, read_password


@asynccontextmanager
async def resolver_session(cfg: Config):
    if cfg.check_method == 'api':
        from mtproto.client import Resolver as ApiResolver, make_client
        client = make_client(cfg)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError('Telegram login required. Run: python main.py --login')
            me = await client.get_me()
            if me is None or me.bot:
                raise RuntimeError('A user account is required, not a bot session')
            yield ApiResolver(client)
        finally:
            await client.disconnect()
    else:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30),
                                         cookie_jar=aiohttp.DummyCookieJar(),
                                         trust_env=False) as client:
            yield Resolver(client)


async def login(cfg: Config) -> None:
    from mtproto.client import make_client
    from telethon import errors
    client = make_client(cfg, for_login=True)
    try:
        print('Вход в Telegram. Номер, код и пароль вводятся только в этом окне.')
        await client.start(phone=read_phone, code_callback=read_code, password=read_password,
                           max_attempts=3)
        me = await client.get_me()
        if me is None or me.bot:
            raise RuntimeError('A user account is required. Remove the bot session and log in with a phone number.')
        print('Вход выполнен. Для запуска бота: python main.py')
    except errors.FloodWaitError as exc:
        raise LoginError(f'Telegram ограничил вход. Повторите через {exc.seconds} сек.') from None
    except errors.PasswordHashInvalidError:
        raise LoginError('Облачный пароль не подошёл после трёх попыток. Вход не выполнен.') from None
    except errors.PhoneNumberInvalidError:
        raise LoginError('Telegram отклонил номер. Проверьте номер и код страны.') from None
    except errors.ApiIdInvalidError:
        raise LoginError('Telegram отклонил API_ID/API_HASH. Проверьте локальный .env.') from None
    finally:
        await client.disconnect()


async def run(cfg: Config) -> None:
    async with resolver_session(cfg) as resolver:
        database = 'queue_api.sqlite' if cfg.check_method == 'api' else 'queue_web.sqlite'
        store = Store(cfg.data / database, cfg.defaults)
        try:
            if cfg.check_method == 'web':
                store.migrate_fragment_filter()
            store.migrate_readable_names()
            store.bind_access(cfg.owner, cfg.admins)  # CHANGED: DB is the access source.
            async with Bot(cfg.token).context(auto_close=True) as bot:
                async def notify(message: str) -> None:
                    for admin in (row["user_id"] for row in store.list_users() if row["role"] in {"owner", "admin"}):
                        try:
                            await bot.send_message(admin, message, request_timeout=8, parse_mode='HTML',
                                                   reply_markup=keyboard([[('Показать имена', 'results:show'),
                                                                           ('На главную', 'nav:home')]]))
                        except TelegramAPIError as exc:
                            logging.warning("Admin notice failed: %s", type(exc).__name__)

                runner = Worker(store, resolver, notify)
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(runner.run())
                    try:
                        await dispatcher(cfg, store).start_polling(bot, close_bot_session=False,
                                                                   handle_as_tasks=False, allowed_updates=["message", "callback_query"])
                    finally:
                        runner.closing.set()
        finally:
            store.db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description='Namecheck desktop application')
    parser.add_argument('--login', action='store_true', help='Authorize the Telegram user account locally')
    parser.add_argument('--bot', action='store_true', help='Run the legacy Bot API interface')
    args = parser.parse_args()
    if not args.login and not args.bot:
        from desktop_app import main
        main()
    else:
        config = Config.load()
        with FileLock(str(config.data / "instance.lock"), timeout=0):
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                                handlers=[logging.StreamHandler(), RotatingFileHandler(
                                    config.data / "service.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")])
            try:
                asyncio.run(login(config) if args.login else run(config))
            except LoginError as exc:
                print(str(exc))
                raise SystemExit(1)
            except (KeyboardInterrupt, EOFError):
                print('Остановлено.')
                raise SystemExit(1 if args.login else 0)
