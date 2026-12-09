"""Resilient async HTTP fetcher with per-host rate limits, conditional GET, and backoff."""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from dataclasses import dataclass

import httpx

from taza_khabari.config import parse_iso
from taza_khabari.sources.robots import RobotsChecker


@dataclass
class FetchResult:
    """Outcome of fetching a single source URL."""

    ok: bool
    status_code: int | None = None
    content: bytes = b""
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None
    latency_ms: int = 0
    error: str = ""
    skipped_reason: str = ""


class SourceFetcher:
    """Manages polite, resilient HTTP requests across independent sources."""

    def __init__(self, user_agent: str, min_host_delay_sec: float = 1.0) -> None:
        self.user_agent = user_agent
        self.min_host_delay_sec = min_host_delay_sec
        self.robots = RobotsChecker(user_agent)
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_last_req: dict[str, float] = {}

    def _lock_for(self, host: str) -> asyncio.Lock:
        if host not in self._host_locks:
            self._host_locks[host] = asyncio.Lock()
        return self._host_locks[host]

    async def fetch(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        etag: str = "",
        last_modified: str = "",
        timeout_sec: int = 12,
        circuit_open_until: str | None = None,
        ignore_circuit: bool = False,
        enforce_robots: bool = True,
        max_bytes: int = 2_000_000,
    ) -> FetchResult:
        """Fetch URL honoring circuit breaker, robots.txt, host rate limit, and conditional GET."""
        if not ignore_circuit and circuit_open_until:
            until_dt = parse_iso(circuit_open_until)
            from taza_khabari.config import now_utc

            if until_dt and until_dt > now_utc():
                return FetchResult(ok=False, skipped_reason=f"circuit_open_until:{circuit_open_until}")

        if enforce_robots:
            allowed, reason = await self.robots.is_allowed(client, url)
            if not allowed:
                return FetchResult(ok=False, error=f"Blocked by robots.txt ({reason})")

        host = urllib.parse.urlparse(url).netloc.lower()
        headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, application/json, text/html;q=0.9, */*;q=0.8",
        }
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        async with self._lock_for(host):
            elapsed = time.monotonic() - self._host_last_req.get(host, 0.0)
            if elapsed < self.min_host_delay_sec:
                await asyncio.sleep(self.min_host_delay_sec - elapsed)

            last_err = ""
            for attempt in range(3):
                t0 = time.monotonic()
                try:
                    resp = await client.get(
                        url,
                        headers=headers,
                        timeout=float(timeout_sec),
                        follow_redirects=True,
                    )
                    self._host_last_req[host] = time.monotonic()
                    latency_ms = int((time.monotonic() - t0) * 1000)

                    if resp.status_code == 304:
                        return FetchResult(
                            ok=True,
                            status_code=304,
                            not_modified=True,
                            latency_ms=latency_ms,
                            etag=resp.headers.get("ETag") or etag,
                            last_modified=resp.headers.get("Last-Modified") or last_modified,
                        )
                    if 200 <= resp.status_code < 300:
                        return FetchResult(
                            ok=True,
                            status_code=resp.status_code,
                            content=resp.content[:max_bytes],
                            latency_ms=latency_ms,
                            etag=resp.headers.get("ETag"),
                            last_modified=resp.headers.get("Last-Modified"),
                        )
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(0.5 * (2**attempt))
                        last_err = f"HTTP {resp.status_code}"
                        continue
                    return FetchResult(
                        ok=False,
                        status_code=resp.status_code,
                        latency_ms=latency_ms,
                        error=f"HTTP {resp.status_code}",
                    )
                except Exception as exc:
                    self._host_last_req[host] = time.monotonic()
                    last_err = f"{type(exc).__name__}: {exc}"
                    if attempt < 2:
                        await asyncio.sleep(0.5 * (2**attempt))
                        continue
                    return FetchResult(
                        ok=False,
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        error=last_err,
                    )
            return FetchResult(ok=False, error=last_err or "Fetch failed")
