"""Command-line utilities for running Taza Khabari, polling, backups, and restore."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import uvicorn

from taza_khabari.config import get_settings
from taza_khabari.db.repository import Repository
from taza_khabari.monitoring.backup import create_encrypted_backup, restore_encrypted_backup
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.sources.catalogue import seed_initial_catalogue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="taza-khabari")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="Run FastAPI + background engine")
    sub.add_parser("poll-once", help="Run one poll cycle for sources and prices")
    sub.add_parser("backup", help="Create an encrypted DB+config backup")
    rst = sub.add_parser("restore", help="Restore DB from an encrypted backup file")
    rst.add_argument("backup_file", type=Path)
    pw_p = sub.add_parser("set-admin-password", help="Update admin user password in DB")
    pw_p.add_argument("password")

    args = parser.parse_args(argv)
    settings = get_settings()

    if args.command == "serve":
        uvicorn.run("taza_khabari.main:app", host=settings.app_host, port=settings.app_port)
        return 0

    passphrase = settings.backup_passphrase or settings.app_secret
    if args.command == "restore":
        restore_encrypted_backup(args.backup_file, target_db_path=settings.db_path, passphrase=passphrase)
        print(f"Restored database cleanly to {settings.db_path}")
        return 0

    repo = Repository(settings.db_path, settings.app_secret)
    seed_initial_catalogue(repo, settings)
    try:
        if args.command == "set-admin-password":
            repo.set_user_password(1, args.password, actor="cli")
            print("Admin password updated.")
            return 0
        if args.command == "backup":
            out = create_encrypted_backup(
                repo,
                backup_dir=settings.backup_dir,
                passphrase=passphrase,
                retention_days=settings.backup_retention_days,
            )
            print(f"Created encrypted backup: {out}")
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
