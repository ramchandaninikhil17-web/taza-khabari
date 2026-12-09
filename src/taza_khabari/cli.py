"""Command-line utilities for running Taza Khabari, checking sources, and managing admin password."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

import uvicorn

from taza_khabari.config import get_settings
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.sources.catalogue import seed_initial_catalogue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="taza-khabari")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="Run FastAPI + background engine")
    sub.add_parser("poll-once", help="Run one poll cycle for sources and prices")
    pw_p = sub.add_parser("set-admin-password", help="Update admin user password in DB")
    pw_p.add_argument("password")

    args = parser.parse_args(argv)
    settings = get_settings()

    if args.command == "serve":
        uvicorn.run("taza_khabari.main:app", host=settings.app_host, port=settings.app_port)
        return 0

    repo = Repository(settings.db_path, settings.app_secret)
    seed_initial_catalogue(repo, settings)
    try:
        if args.command == "set-admin-password":
            repo.set_user_password(1, args.password, actor="cli")
            print("Admin password updated.")
            return 0
        if args.command == "poll-once":
            engine = PipelineEngine(repo, settings)
            p_res = asyncio.run(engine.poll_due_series())
            s_res = asyncio.run(engine.poll_due_sources())
            print(json.dumps({"prices": p_res, "sources": s_res}, indent=2))
            return 0
    finally:
        repo.close()
    return 1


if __name__ == "__main__":
    sys.exit(main())
