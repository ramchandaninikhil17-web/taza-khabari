"""Polite async robots.txt checker with 24-hour per-host cache."""

from __future__ import annotations

import time
import urllib.parse
import urllib.robotparser

import httpx


class RobotsChecker:
    """Fetches and caches robots.txt rules per origin before polling."""

    def __init__(self, user_agent: str, ttl_sec: int = 86400) -> None:
        self.user_agent = user_agent
        self.ttl_sec = ttl_sec
        self._cache: dict[str, tuple[float, urllib.robotparser.RobotFileParser | None]] = {}

    async def is_allowed(self, client: httpx.AsyncClient, url: str) -> tuple[bool, str]:
        """Return (allowed, reason). Only blocks when robots.txt explicitly disallows."""
        parsed = urllib.parse.urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        now = time.monotonic()
        cached = self._cache.get(origin)
        if cached and (now - cached[0]) < self.ttl_sec:
            rp = cached[1]
            if rp is None:
                return True, "robots_unavailable"
            allowed = rp.can_fetch(self.user_agent, url)
            return allowed, "allowed" if allowed else "disallowed_by_robots"

        robots_url = f"{origin}/robots.txt"
        rp = urllib.robotparser.RobotFileParser()
        try:
            resp = await client.get(robots_url, timeout=6.0, follow_redirects=True)
            if resp.status_code == 200 and "disallow" in resp.text.lower() or "user-agent" in resp.text.lower():
                rp.parse(resp.text.splitlines())
                self._cache[origin] = (now, rp)
                allowed = rp.can_fetch(self.user_agent, url)
                return allowed, "allowed" if allowed else "disallowed_by_robots"
            self._cache[origin] = (now, None)
            return True, f"robots_http_{resp.status_code}"
        except Exception as exc:
            self._cache[origin] = (now, None)
            return True, f"robots_err:{type(exc).__name__}"
