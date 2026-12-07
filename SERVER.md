# Headless server deployment

`server.py` reuses the desktop scanning/channel/offer pipeline without importing Tkinter or requiring a bot token. It is suitable for a Linux VM with Python 3.13 or Docker and persistent storage. This file prepares deployment; it does not provision a hosting account.

## Connectivity first

On the current computer, or inside a prepared server environment:

```sh
python server.py --diagnose
```

The probe opens an unauthenticated TCP connection to the Telegram DC recorded in the local session, then requests the public FunPay category page without cookies. It never reads Telegram auth keys, logs into an account or creates a channel/offer. A TCP connection or HTTP 200 does not prove that login and publication will work. VPN state is not detected. Compare results with VPN enabled and disabled manually.

The desktop Telegram tab also has a network-check button; results appear in the log tab.

## Docker on a Linux VM

Upload the source files to a directory on the VM. Do not publish the session or credentials in a public repository or image. Stop the desktop app before moving its session and journal.

```sh
cp server.env.example server.env
chmod 600 server.env
nano server.env
```

Set API_ID, API_HASH and FUNPAY_GOLDEN_KEY locally. The provided defaults search only five-letter names, set the seller's form price to 100 RUB and allow three new channels per server-process invocation.

```sh
docker compose -f docker-compose.server.yml build
docker compose -f docker-compose.server.yml run --rm app python server.py --check-config
docker compose -f docker-compose.server.yml run --rm app python server.py --diagnose
docker compose -f docker-compose.server.yml run --rm app python server.py --login
docker compose -f docker-compose.server.yml run --rm app python server.py --configure-funpay
```

Login prompts are interactive and local to the SSH terminal. The FunPay setup command reads the category's current form and asks for its extra field values; it never submits a lot. Existing desktop settings can alternatively provide FUNPAY_FIELDS_JSON values.

To move the existing desktop history instead of starting from a fresh journal, stop both app copies, checkpoint/backup the SQLite database consistently, and transfer `desktop.sqlite`, `desktop_settings.json` and `telegram_user.session` privately into the container's persistent `/app/data` volume. Preserve file ownership for the container's `app` user. Do not run independent desktop and server copies against the same Telegram session or separate copies of the same sale history at the same time.

```sh
docker compose -f docker-compose.server.yml up -d
docker compose -f docker-compose.server.yml logs -f app
docker compose -f docker-compose.server.yml stop
```

There are no inbound application ports to expose. The VM needs outbound access to Telegram and HTTPS access to FunPay. The data volume retains the session, journal, category fields and FloodWait deadline.

## Run behavior

Without `--loop`, the process runs one finite batch. With `--loop`, it repeats batches until stopped, a pipeline error occurs, or the configured number of new channels has been created. The channel budget spans all batches in that process; it does not reset at every batch. An exhausted generator stops instead of entering a tight loop.

The Compose service deliberately has `restart: "no"`: automatically restarting after reaching the channel limit would reset that limit. Starting a new process explicitly starts a new allowance.

SIGTERM/Ctrl+C request a stop, preserving completed stages. Current requests can finish before shutdown. Unknown create/publish outcomes are retained for reconciliation rather than blind retries. Continue a known row with:

```sh
python server.py --resume abcde
python server.py --resume abcde --reconcile
```

`--reconcile` requires a username and does not send another offer POST. It cannot be used to bypass an unknown channel-creation result.

## Free hosting constraints checked

- [Oracle Always Free](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) provides eligible VMs, subject to capacity and idle-instance reclamation. Its [signup FAQ](https://www.oracle.com/cloud/free/faq/) describes payment-card verification, so it is not a no-card solution.
- [Render Free](https://render.com/docs/free) supports free web services, not free background workers. Free services sleep after 15 minutes without inbound traffic and cannot attach a persistent disk. That does not fit this local-session/SQLite worker as currently implemented.
- [alwaysdata Free restrictions](https://help.alwaysdata.com/en/docs/admin-billing/profile/suspension/) prohibit unattended generic 24/7 services on free accounts; its paid service support is separate.

No no-card free VM has been provisioned or verified for this account. A foreign VM only avoids the current computer's network route if its own route to both services works; it does not guarantee account acceptance, FunPay access or absence of FloodWait.

## Verification

```sh
python -m pytest -q
```

Headless import, configuration without bot credentials, username requirements for reconciliation, metadata-only DC lookup, cross-batch channel limits and exhaustion behavior are covered offline. Docker image builds and actual deployment require Docker/a server and are not established by Python tests.
