"""Command-line entry point."""

import argparse
import asyncio
import csv
import json
import os
import sys
import traceback
from dataclasses import asdict
from pathlib import Path

import asyncpg
import httpx
import uvicorn
from pydantic import ValidationError

from chaospay import db, loadtest, worker
from chaospay.config import get_settings
from chaospay.logs import configure_logging
from chaospay.runner import report
from chaospay.runner.suite import ALL_SCENARIOS, Options, RunnerError, run_suite

EXIT_OK, EXIT_PROBLEMS, EXIT_ERROR = 0, 1, 2


def _migrate(_: argparse.Namespace) -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    app_url = settings.database_url.get_secret_value()
    owner = settings.migration_database_url
    applied = asyncio.run(db.migrate(owner.get_secret_value() if owner else app_url, app_url))
    print(f"applied {len(applied)} migration(s)")
    return EXIT_OK


def _serve(args: argparse.Namespace) -> int:
    get_settings()  # report a bad setting here, before any server process starts
    uvicorn.run(
        "chaospay.api.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        workers=args.workers,
        access_log=False,  # RequestContextMiddleware writes structured access logs
        log_config=None,
    )
    return EXIT_OK


def _work(_: argparse.Namespace) -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    asyncio.run(worker.run_forever(settings))
    return EXIT_OK


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RunnerError(f"set the {name} environment variable")
    return value


def _test(args: argparse.Namespace) -> int:
    configure_logging(os.environ.get("CHAOSPAY_LOG_LEVEL", "WARNING"))
    options = Options(
        gateway_url=args.gateway_url,
        admin_token=_required_env("CHAOSPAY_ADMIN_TOKEN"),
        shop_url=args.shop_url,
        webhook_base_url=args.webhook_base_url or args.shop_url,
        shop_name=args.name,
        seed=args.seed,
        orders=args.orders,
        request_timeout_ms=args.request_timeout_ms,
        order_timeout_ms=args.order_timeout_ms,
    )
    outputs = ((args.json, report.to_json), (args.junit, report.to_junit))
    for path, _ in outputs:
        if path is not None:  # find out now, not after a long run
            path.parent.mkdir(parents=True, exist_ok=True)
    print(f"Testing {options.shop_name} at {options.shop_url} with seed {options.seed}\n")
    suite = asyncio.run(
        run_suite(
            options,
            tuple(args.scenario or ALL_SCENARIOS),
            on_result=lambda result: print(report.line(result), flush=True),
        )
    )
    print(f"\n{report.summary(suite)}")
    # Inside Docker the gateway's address is not one a person can open.
    public_url = os.environ.get("CHAOSPAY_PUBLIC_URL") or options.gateway_url
    print(f"Report: {public_url.rstrip('/')}/runs/{suite.id}")
    for path, render in outputs:
        if path is not None:
            path.write_text(render(suite), encoding="utf-8")
    return suite.exit_code


def _reconcile(args: argparse.Namespace) -> int:
    with args.orders.open(newline="", encoding="utf-8-sig") as file:
        try:
            orders = [
                {
                    "order_reference": row["order_reference"],
                    "amount": int(row["amount"]),
                    "currency": row["currency"],
                    "amount_paid": int(row["amount_paid"]),
                    "amount_refunded": int(row.get("amount_refunded") or 0),
                }
                for row in csv.DictReader(file)
            ]
        except (KeyError, TypeError, ValueError, csv.Error) as error:
            raise RunnerError(f"{args.orders} is not a valid orders file: {error!r}") from error
    headers = {"Authorization": f"Bearer {_required_env('CHAOSPAY_API_KEY')}"}
    url = args.gateway_url.rstrip("/") + "/v1/reconcile"
    response = httpx.post(url, json={"orders": orders}, headers=headers, timeout=60)
    if not response.is_success:
        raise RunnerError(f"{url} answered {response.status_code}: {response.text[:500]}")
    result = response.json()
    for finding in result["findings"]:
        print(f"{finding['order_reference']}: {finding['problem']} - {finding['explanation']}")
    print(f"{result['orders_checked']} orders checked, {len(result['findings'])} problem(s)")
    return EXIT_OK if result["ok"] else EXIT_PROBLEMS


def _loadtest(args: argparse.Namespace) -> int:
    configure_logging(os.environ.get("CHAOSPAY_LOG_LEVEL", "WARNING"))
    options = loadtest.LoadOptions(
        gateway_url=args.gateway_url,
        admin_token=_required_env("CHAOSPAY_ADMIN_TOKEN"),
        concurrency=args.concurrency,
        duration_s=args.duration,
        warmup_s=args.warmup,
    )
    result = asyncio.run(loadtest.run(options))
    print(json.dumps(asdict(result)) if args.json else loadtest.to_text(result))
    return EXIT_OK if result.ok else EXIT_PROBLEMS


def _seconds(value: str) -> float:
    number = float(value)
    if not 0 < number <= 3600:
        raise argparse.ArgumentTypeError("must be more than 0 and at most 3600")
    return number


def _count(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 900:
        raise argparse.ArgumentTypeError("must be between 1 and 900")
    return number


def _milliseconds(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 600_000:
        raise argparse.ArgumentTypeError("must be between 1 and 600000")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chaospay", description="A payment gateway for testing.")
    commands = parser.add_subparsers(dest="command", required=True)
    gateway = os.environ.get("CHAOSPAY_URL", "http://127.0.0.1:8000")

    migrate = commands.add_parser("migrate", help="apply database migrations")
    migrate.set_defaults(run=_migrate)

    serve = commands.add_parser("serve", help="run the API and dashboard")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--workers", type=int, default=1)
    serve.set_defaults(run=_serve)

    work = commands.add_parser("worker", help="deliver webhooks")
    work.set_defaults(run=_work)

    test = commands.add_parser(
        "test",
        help="put a shop through every failure scenario",
        epilog="Exit codes: 0 all passed, 1 the shop has a bug, 2 the test could not be judged.",
    )
    test.add_argument("--shop-url", required=True)
    test.add_argument("--webhook-base-url", help="shop address as seen by the ChaosPay worker")
    test.add_argument("--gateway-url", default=gateway)
    test.add_argument("--name", default="shop", help="label for the report")
    test.add_argument("--seed", type=int, default=1, help="same seed, same faults")
    test.add_argument("--orders", type=_count, default=10, help="orders per scenario")
    test.add_argument(
        "--request-timeout-ms",
        type=_milliseconds,
        default=Options.request_timeout_ms,
        help="how long the shop waits for the gateway (default: %(default)s)",
    )
    test.add_argument(
        "--order-timeout-ms",
        type=_milliseconds,
        default=Options.order_timeout_ms,
        help="how long an order may stay unpaid; raise it on slow machines (default: %(default)s)",
    )
    test.add_argument("--scenario", action="append", choices=ALL_SCENARIOS, help="repeatable")
    test.add_argument("--json", type=Path, help="write the report as JSON")
    test.add_argument("--junit", type=Path, help="write the report as JUnit XML")
    test.set_defaults(run=_test)

    load = commands.add_parser("loadtest", help="measure API latency and throughput")
    load.add_argument("--gateway-url", default=gateway)
    load.add_argument("--concurrency", type=_count, default=8, help="clients (default: 8)")
    load.add_argument("--duration", type=_seconds, default=10.0, help="seconds (default: 10)")
    load.add_argument("--warmup", type=_seconds, default=2.0, help="seconds (default: 2)")
    load.add_argument("--json", action="store_true", help="print JSON instead of a table")
    load.set_defaults(run=_loadtest)

    reconcile = commands.add_parser(
        "reconcile", help="compare a CSV of a shop's orders with the ledger"
    )
    reconcile.add_argument("--orders", type=Path, required=True)
    reconcile.add_argument("--gateway-url", default=gateway)
    reconcile.set_defaults(run=_reconcile)
    return parser


def _explain(error: ValidationError) -> str:
    """Name each bad setting, without its value."""
    problems = (
        f"CHAOSPAY_{'_'.join(str(part) for part in e['loc']).upper()}: {e['msg']}"
        for e in error.errors(include_input=False, include_url=False)
    )
    return "bad configuration: " + "; ".join(problems)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result: int = args.run(args)
    except ValidationError as error:
        print(f"error: {_explain(error)}", file=sys.stderr)
        return EXIT_ERROR
    except (
        RunnerError,
        loadtest.LoadTestError,
        db.MigrationError,
        asyncpg.PostgresError,
        httpx.InvalidURL,
        httpx.TransportError,
        OSError,
    ) as error:
        print(f"error: {error or repr(error)}", file=sys.stderr)
        return EXIT_ERROR
    except Exception:
        # Python would exit with 1, which here means "the shop has a bug".
        traceback.print_exc()
        return EXIT_ERROR
    return result


if __name__ == "__main__":
    sys.exit(main())
