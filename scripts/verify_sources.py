"""Live verification script auditing every starter source and numeric price series."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import httpx

from taza_khabari.config import Settings, now_utc, parse_iso
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.sources.catalogue import seed_initial_catalogue
from taza_khabari.sources.parsers import parse_json_api, parse_page_watch, parse_rss_or_atom


async def audit_live_sources() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Settings(db_path=Path(tmp) / "audit.db", enable_background_workers=False)
        repo = Repository(cfg.db_path, cfg.app_secret)
        seed_initial_catalogue(repo, cfg)
        engine = PipelineEngine(repo, cfg)
        sources = repo.list_sources()
        now = now_utc()
        sem = asyncio.Semaphore(8)

        async def _probe_one(client: httpx.AsyncClient, src: dict) -> dict:
            async with sem:
                res = await engine.fetcher.fetch(client, src["url"], timeout_sec=src["timeout_sec"])
                items = []
                err = res.error
                if res.ok and res.content:
                    try:
                        if src["kind"] == "rss":
                            items = parse_rss_or_atom(res.content, src["url"])
                        elif src["kind"] == "json_api":
                            items = parse_json_api(res.content, src["config"], src["url"])
                        elif src["kind"] == "page_watch":
                            items = parse_page_watch(res.content, src["config"], src["url"])
                    except Exception as exc:
                        err = f"ParseError: {exc}"
                newest_age = "N/A"
                dts = [parse_iso(it.published_at) for it in items if parse_iso(it.published_at)]
                if dts:
                    age_h = (now - max(dts)).total_seconds() / 3600.0
                    newest_age = f"{age_h:.1f}h"
                ok = res.ok and len(items) > 0 and not err
                return {
                    "tier": src["tier"],
                    "name": src["name"],
                    "kind": src["kind"],
                    "http": str(res.status_code or "-"),
                    "items": len(items),
                    "age": newest_age,
                    "ok": ok,
                    "status": "OK" if ok else f"FAIL ({err or '0 items'})",
                }

        async with httpx.AsyncClient() as client:
            rows = await asyncio.gather(*[_probe_one(client, s) for s in sources])

        print(f"Auditing {len(sources)} starter sources...\n")
        print(f"{'Tier':<4} | {'Name':<28} | {'Kind':<10} | {'HTTP':<5} | {'Items':<5} | {'Newest Age':<11} | Status")
        print("-" * 92)
        dead = 0
        for r in rows:
            if not r["ok"]:
                dead += 1
            print(
                f"T{r['tier']:<3} | {r['name'][:28]:<28} | {r['kind']:<10} | {r['http']:<5} | {r['items']:<5} | {r['age']:<11} | {r['status']}"
            )

        print("\nAuditing numeric price series...")
        series_res = await engine.poll_due_series()
        print(json.dumps(series_res, indent=2))
        repo.close()
        return 1 if dead > 0 else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(audit_live_sources()))
