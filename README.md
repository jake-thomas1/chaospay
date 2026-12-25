# ChaosPay

[![CI](https://github.com/jake-thomas1/chaospay/actions/workflows/ci.yml/badge.svg)](https://github.com/jake-thomas1/chaospay/actions/workflows/ci.yml)

A self-hosted fake payment gateway that misbehaves on purpose, so you can find
double-charge and lost-payment bugs before your customers do.

## The problem

Payment code usually works when everything goes right. Money goes missing when the
gateway charges the card but its response never arrives, or when a webhook comes twice,
late, in the wrong order, or not at all. Ordinary sandboxes rarely do these things, so
the bugs ship.

ChaosPay does them deliberately and repeatably. It puts your shop through nine scenarios,
then compares the shop's orders with a double-entry ledger and lists every disagreement.

## Demo

You need Docker with Compose. On Windows, run this inside WSL.

```bash
./scripts/demo.sh
```

This writes a `.env` with random secrets, starts everything, and tests two sample shops.
Part of the output for the buggy shop with seed 7:

```text
PASS   happy_path                 0.9s  no faults injected
FAIL   timeout_after_success     17.7s  timeout_after_success x24
         order-001: double_charge - the customer was charged 3 times
         order-007: double_charge - the customer was charged 2 times
...
FAIL: buggy-shop, seed 7: 1 passed, 8 failed, 0 errors
```

The buggy shop passes when nothing goes wrong, which is exactly the trap. The correct
shop passes all nine. Compare [`shops/buggy.py`](shops/buggy.py) with
[`shops/correct.py`](shops/correct.py): each `BUG` has a matching `FIX`.

Open <http://127.0.0.1:8000> and sign in with `CHAOSPAY_ADMIN_TOKEN` from `.env` to see
the reports, payment timelines, ledger and webhook attempts.

To show it to someone, follow the two-minute script in [docs/DEMO.md](docs/DEMO.md).

## How it works

```mermaid
flowchart LR
    runner[chaospay test] -->|places orders| shop[Shop under test]
    runner -->|creates a merchant with a seed| api
    shop -->|payments API| api[API and dashboard]
    api -->|payment, ledger, saved response and event<br/>in one transaction| db[(Postgres)]
    worker[Webhook worker] -->|leases deliveries| db
    worker -->|signed webhooks, some<br/>duplicated, late or lost| shop
    runner -->|compares the shop's orders with the ledger| api
```

| Scenario | What ChaosPay does |
|---|---|
| `happy_path` | Nothing unusual |
| `timeout_after_success` | Does the work, then never answers in time |
| `server_errors` | Returns 500, sometimes before doing the work and sometimes after |
| `duplicate_webhooks` | Sends the same event twice at once |
| `late_webhooks` | Sends events 4 seconds late |
| `out_of_order_webhooks` | Holds an event back until a later one has arrived |
| `lost_webhooks` | Never sends some events |
| `mayhem` | All of the above |
| `forged_webhooks` | Sends a badly signed event and a correctly signed but old one |

The reasons behind the design are in [docs/DESIGN.md](docs/DESIGN.md). To learn the code, start with
[docs/LEARN.md](docs/LEARN.md), which follows one request through it line by line.

## Test your own shop

Your shop needs four small endpoints besides its webhook handler. See
[`shops/common.py`](shops/common.py) for a working example.

| Endpoint | Purpose |
|---|---|
| `POST /chaospay/configure` | Start clean with the given `api_key` and `webhook_secret`. **Test builds only.** |
| `POST /checkout` | Pay for `{order_reference, amount, currency, payment_method}` |
| `POST /refund` | Refund `{order_reference, amount}` |
| `GET /orders` | `{"orders": [{order_reference, amount, currency, amount_paid, amount_refunded}]}` |
| `POST /webhooks/chaospay` | Receive events |

Allow webhooks to reach it by adding its host to `.env`, then restart and run:

```bash
echo 'CHAOSPAY_EXTRA_WEBHOOK_HOSTS=my-shop:3000' >> .env
docker compose up --detach --wait
docker compose run --rm runner test --shop-url http://my-shop:3000 --name my-shop --seed 1
```

The shop must be reachable from the Compose network under that name. The exit code is `0`
when every scenario passes, `1` when the shop has a bug, and `2` when the run could not be
judged. `POST /checkout` must answer 2xx once the order is recorded, even if the payment failed or
is still pending. Any other answer counts as "could not be judged".

`--junit` and `--json` write reports for CI. The container's own files disappear with it, so
mount a folder for them:

```bash
mkdir -p reports
docker compose run --rm --user "$(id -u)" --volume "$PWD/reports:/reports" runner \
  test --shop-url http://my-shop:3000 --name my-shop --junit /reports/junit.xml
```

## API

Create a merchant to get an API key. The key is shown only once.

```bash
source .env
curl --silent http://127.0.0.1:8000/admin/merchants \
  --header "Authorization: Bearer $CHAOSPAY_ADMIN_TOKEN" \
  --json '{"name": "my shop", "scenario": "server_errors", "seed": 1}'
```

`scenario` is any name from the table above except `forged_webhooks`. Leave it out for a gateway that
behaves. Add `webhook_url` to receive events.

Send `Authorization: Bearer <api key>` with every request, and an `Idempotency-Key` with
every `POST` to a payment. Amounts are integers in minor units. Interactive docs are at `/docs`.

| Request | Result |
|---|---|
| `POST /v1/payments` | `created` |
| `POST /v1/payments/{id}/authorise` | `authorised`, or `declined` for `tok_declined` |
| `POST /v1/payments/{id}/capture` | `captured` |
| `POST /v1/payments/{id}/refund` | `partially_refunded` or `refunded` |
| `GET /v1/payments?order_reference=...` | Payments for an order |
| `POST /v1/reconcile` | Every disagreement between your orders and the ledger |

To run that last check from the command line, put the shop's orders in a CSV file with the columns
`order_reference,amount,currency,amount_paid,amount_refunded`:

```bash
CHAOSPAY_API_KEY=... uv run chaospay reconcile --orders orders.csv
```

Payment methods are the fixed tokens `tok_success` and `tok_declined`. Anything that looks
like a real card number is refused.

## Configuration

Set these as environment variables. [`compose.yaml`](compose.yaml) sets them for you.

| Variable | Default | Meaning |
|---|---|---|
| `CHAOSPAY_DATABASE_URL` | required | Connection for the restricted application role |
| `CHAOSPAY_MIGRATION_DATABASE_URL` | same as above | Owner connection, used only by `chaospay migrate` |
| `CHAOSPAY_ADMIN_TOKEN` | required | Dashboard and admin API, at least 16 characters |
| `CHAOSPAY_WEBHOOK_ALLOWED_HOSTS` | none | Comma-separated `host` or `host:port` list |
| `CHAOSPAY_WEBHOOK_MAX_ATTEMPTS` | `8` | Tries before an event goes to the dead-letter list |
| `CHAOSPAY_SECURE_COOKIES` | `false` | Set to `true` when serving over HTTPS |

The rest are in [`config.py`](src/chaospay/config.py).

## Development

You need [uv](https://docs.astral.sh/uv/) and Docker. The tests use a real Postgres.

```bash
docker compose -f compose.test.yaml up --detach --wait
uv sync
uv run pytest -n 4 --dist worksteal
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

## Results

These are checked by the automated tests on every push:

| Claim | Test |
|---|---|
| 100 concurrent requests with one key create one payment | [`test_api.py`](tests/integration/test_api.py) |
| Killing the worker mid-delivery four times loses none of 30 events | [`test_webhooks.py`](tests/integration/test_webhooks.py) |
| The database refuses unbalanced or edited ledger entries, even from a superuser | [`test_database_rules.py`](tests/integration/test_database_rules.py) |
| The ledger balances after every scenario, for both shops | [`test_runner.py`](tests/e2e/test_runner.py) |
| The buggy shop fails all 8 fault scenarios; the correct shop passes all 9 | [`test_runner.py`](tests/e2e/test_runner.py) |

### Load test

Latency with 8 concurrent clients, as the median of three rounds:

| Request | p50 | p95 | p99 |
|---|---:|---:|---:|
| Create | 13 ms | 18 ms | 23 ms |
| Authorise | 14 ms | 20 ms | 25 ms |
| Capture | 14 ms | 20 ms | 29 ms |
| Repeat with the same key | 8 ms | 12 ms | 16 ms |

That is about 629 payment requests per second from one API process, with no errors and a
balanced ledger. At 32 clients it is overloaded: throughput falls to about 387 per second and p99
is around 400 ms.

Measured on an Intel Core Ultra 9 285H laptop on mains power, in Docker under WSL2, with the load
generator on the same machine. [docs/LOADTEST.md](docs/LOADTEST.md) has the method, every level
and the raw output. To run it yourself:

```bash
./scripts/loadtest.sh
```

## Limitations

- This is a testing tool. It never moves real money and must not face the internet.
- Webhooks are delivered at least once, so receivers must handle repeats.
- A seed repeats ChaosPay's decisions. If your shop itself behaves differently between
  runs, for example by retrying a different number of times, it will meet different faults.
- Captures are always for the full amount. Voids, disputes and payouts are not modelled.
- Webhook signing secrets are stored unencrypted, because signing needs the original value.
- The dashboard has one shared admin token and no login rate limit.
- One API process is overloaded somewhere between 8 and 32 busy clients on the hardware above.
- The ledger check reads every entry, so it slows down as the ledger grows.

## License

[MIT](LICENSE)
