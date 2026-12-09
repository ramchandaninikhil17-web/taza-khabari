"""Unified ChannelAdapter protocol and delivery result types."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass
class DeliveryResult:
    """Outcome of dispatching a single message to a channel."""

    ok: bool
    status: str = "sent"  # sent | queued | failed | skipped
    external_id: str = ""
    error: str = ""


class ChannelAdapter(Protocol):
    """Unified interface implemented by Telegram, WhatsApp, Web Push, and Email channels."""

    name: str

    def is_enabled(self) -> bool:
        """Return True if this channel is configured and enabled."""
        ...

    async def send_alert(self, alert: dict[str, Any]) -> DeliveryResult:
        """Send a structured alert message (may include inline actions)."""
        ...

    async def send_text(self, text: str) -> DeliveryResult:
        """Send a plain/formatted text reply or self-monitoring notification."""
        ...

    async def send_test(self) -> DeliveryResult:
        """Send a connectivity verification message."""
        ...

    async def health_check(self) -> tuple[bool, str]:
        """Verify channel configuration / upstream reachability."""
        ...
