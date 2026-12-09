"""One-command encrypted backup restore helper."""

from __future__ import annotations

import argparse
from pathlib import Path

from taza_khabari.config import get_settings
from taza_khabari.monitoring.backup import restore_encrypted_backup


def main() -> int:
    parser = argparse.ArgumentParser(description="Restore Taza Khabari from an encrypted backup")
    parser.add_argument("backup_file", type=Path, help="Path to .db.gz.enc backup file")
    parser.add_argument("--target-db", type=Path, default=None, help="Override DB target path")
    parser.add_argument("--passphrase", type=str, default=None, help="Override backup passphrase")
    args = parser.parse_args()

    settings = get_settings()
    target = args.target_db or settings.db_path
    passphrase = args.passphrase or settings.backup_passphrase or settings.app_secret
    restore_encrypted_backup(args.backup_file, target_db_path=target, passphrase=passphrase)
    print(f"Successfully restored database to {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
