"""Headless deployment entry point; no Tkinter or Bot API token is required."""
import argparse
import asyncio
import json
import os
import signal
import threading
import time
from contextlib import AsyncExitStack
from dataclasses import replace

from filelock import FileLock

from desktop.engine import SalesEngine, Stopped, authorize, connected, pause
from desktop.journal import Journal
from desktop.settings import Settings, api_config, data_dir
from services.funpay import FunPayClient
from services.network import diagnose


def configuration(data):
    cfg = api_config(os.getenv('API_ID', '').strip(), os.getenv('API_HASH', '').strip(), data)
    settings = Settings.load(data)
    # Server searches remain five-letter unless explicitly configured otherwise.
    settings.lengths = os.getenv('SEARCH_LENGTHS', '5')
    for variable, field, parser in [('SEARCH_COUNT', 'count', int), ('SEARCH_DELAY', 'delay', float),
                                     ('CHANNEL_LIMIT', 'channel_limit', int)]:
        if variable in os.environ:
            setattr(settings, field, parser(os.environ[variable]))
    if 'FUNPAY_FIELDS_JSON' in os.environ:
        fields = json.loads(os.environ['FUNPAY_FIELDS_JSON'])
        if not isinstance(fields, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in fields.items()):
            raise ValueError('FUNPAY_FIELDS_JSON должен быть объектом строковых значений.')
        settings.funpay_fields = fields
    settings.price = os.getenv('LOT_PRICE', '100.00')
    settings.validate()
    return cfg, settings


def emitter():
    last_status = 0
    def emit(kind, value):
        nonlocal last_status
        if kind == 'row':
            print(f'@{value["username"]}: {value["status"]}. {value["note"]}', flush=True)
        elif kind == 'log':
            print(value, flush=True)
        elif kind == 'status' and (not value.startswith('Следующая попытка') or time.monotonic() - last_status >= 30):
            print(value, flush=True)
            last_status = time.monotonic()
    return emit


async def terminal_prompt(title, text, secret):
    if secret:
        from getpass import getpass
        return getpass(text + ' (ввод скрыт) ')
    return input(text + ' ')


async def configure_funpay(data, key, settings):
    async with FunPayClient(key) as publisher:
        await publisher.find('naveli')
        form = await publisher.form()
        for choice in form.choices:
            print(choice['label'])
            if choice['options'] is None:
                value = input('Значение: ').strip()
            else:
                options = [(v, label) for v, label in choice['options'] if v]
                for index, (_, label) in enumerate(options, 1):
                    print(f'{index}. {label}')
                index = int(input('Номер варианта: ')) - 1
                if not 0 <= index < len(options):
                    raise ValueError('Неверный номер варианта.')
                value = options[index][0]
            settings.funpay_fields[choice['name']] = value
        from services.funpay import build_payload
        build_payload(form, 'naveli', settings.price, settings.funpay_fields)
        settings.save(data)
        print('Поля сохранены. Лот не отправлялся.')


async def run(cfg, settings, key, stop, *, loop=False, resume=None, reconcile=False):
    if settings.publish_lots and not key.strip():
        raise ValueError('Задайте FUNPAY_GOLDEN_KEY на сервере. Не добавляйте его в исходники.')
    journal = Journal(cfg.data / 'desktop.sqlite')
    try:
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(connected(cfg))
            publisher = await stack.enter_async_context(FunPayClient(key)) if settings.publish_lots else None
            engine = SalesEngine(client, journal, emitter(), stop, publisher)
            if resume:
                await engine.resume(resume.lstrip('@').lower(), settings, reconcile_only=reconcile)
                return
            baseline = journal.db.execute('SELECT count(DISTINCT channel_id) FROM sales WHERE channel_id IS NOT NULL').fetchone()[0]
            while not stop.is_set():
                rows_before = journal.db.execute('SELECT count(*) FROM sales').fetchone()[0]
                current = journal.db.execute('SELECT count(DISTINCT channel_id) FROM sales WHERE channel_id IS NOT NULL').fetchone()[0]
                remaining = settings.channel_limit - (current - baseline)
                if settings.create_channels and remaining <= 0:
                    print('Достигнут общий лимит новых каналов за запуск. Серверный процесс завершён.', flush=True)
                    return
                await engine.scan(replace(settings, channel_limit=max(1, remaining)))
                if not loop:
                    return
                if journal.db.execute('SELECT count(*) FROM sales').fetchone()[0] == rows_before:
                    print('Новых вариантов не создано. Цикл остановлен.', flush=True)
                    return
                await pause(settings.delay, stop, lambda *_: None)
    finally:
        journal.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Namecheck headless worker')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--login', action='store_true', help='Authorize locally in the terminal')
    mode.add_argument('--diagnose', action='store_true', help='Unauthenticated network probes')
    mode.add_argument('--check-config', action='store_true', help='Validate without network requests')
    mode.add_argument('--configure-funpay', action='store_true', help='Choose current category fields without publishing')
    parser.add_argument('--loop', action='store_true', help='Repeat batches, retaining the per-process channel limit')
    parser.add_argument('--resume', help='Continue one saved username')
    parser.add_argument('--reconcile', action='store_true', help='Check a saved publication without another POST')
    args = parser.parse_args(argv)
    if args.reconcile and not args.resume:
        parser.error('--reconcile requires --resume USERNAME')
    data = data_dir()
    if args.diagnose:
        for result in asyncio.run(diagnose(data)):
            print(result)
        print('Состояние VPN неизвестно. Для сравнения повторите команду с VPN и без него.')
        return
    cfg, settings = configuration(data)
    key = os.getenv('FUNPAY_GOLDEN_KEY', '')
    if args.check_config:
        print(f'Конфигурация корректна. Длина: {settings.lengths}; цена: {settings.price}; интервал: {settings.delay}; лимит каналов: {settings.channel_limit}.')
        print('FUNPAY_GOLDEN_KEY задан:', bool(key.strip()))
        return
    with FileLock(str(data / 'instance.lock'), timeout=0):
        if args.login:
            asyncio.run(authorize(cfg, terminal_prompt, emitter()))
        elif args.configure_funpay:
            asyncio.run(configure_funpay(data, key, settings))
        else:
            stop = threading.Event()
            for name in ('SIGTERM', 'SIGINT'):
                signal.signal(getattr(signal, name), lambda *_: stop.set())
            try:
                asyncio.run(run(cfg, settings, key, stop, loop=args.loop, resume=args.resume, reconcile=args.reconcile))
            except Stopped:
                print('Остановлено. Этапы сохранены.')


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print('Остановлено.')
        raise SystemExit(1)
    except Exception as exc:
        print(str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__)
        raise SystemExit(1)
