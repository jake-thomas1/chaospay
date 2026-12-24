"""Command-line entry point."""

import argparse
import asyncio
import sys

import uvicorn

from chaospay import db, worker
from chaospay.config import get_settings
from chaospay.logs import configure_logging


def _migrate(_: argparse.Namespace) -> int:
    settings = get_settings()
    app_url = settings.database_url.get_secret_value()
    owner = settings.migration_database_url
    applied = asyncio.run(db.migrate(owner.get_secret_value() if owner else app_url, app_url))
    print(f"applied {len(applied)} migration(s)")
    return 0


def _serve(args: argparse.Namespace) -> int:
    uvicorn.run(
        "chaospay.api.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        workers=args.workers,
        access_log=False,  # RequestContextMiddleware writes structured access logs
        log_config=None,
    )
    return 0


def _work(_: argparse.Namespace) -> int:
    asyncio.run(worker.run_forever(get_settings()))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chaospay", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    migrate = commands.add_parser("migrate", help="apply database migrations")
    migrate.set_defaults(run=_migrate)

    serve = commands.add_parser("serve", help="run the API and dashboard")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--workers", type=int, default=1)
    serve.set_defaults(run=_serve)

    work = commands.add_parser("worker", help="deliver webhooks")
    work.set_defaults(run=_work)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command != "serve":  # the app factory configures logging for `serve`
        configure_logging(get_settings().log_level)
    result: int = args.run(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
