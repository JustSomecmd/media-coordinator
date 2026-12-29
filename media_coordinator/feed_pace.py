"""How often feeds are read once YouTube starts turning the feed reader away (0.34.0, 2026-12-29).

Up to 0.33.0 every feed kept to its own schedule whatever YouTube answered, so an address that was turned
away was asked again some hundreds of times an hour, and a new one got every failed feed at once.

- **What counts:** HTTP 403, 429 or (0.35.0) 503 for three channels' feeds in a row (`refused` in the feed
  reader's reports). Not a 404 or 500: YouTube gives those to everyone at times.
- **Then no feed is read** for 10 minutes, twice as long each time it's still so, 2 hours at most. A new
  VPN server ends the wait. Either way the feeds come round again spread out, not all at once.
- **And each is read half as often,** a quarter if it happens again. After 6 hours without it, that's
  halved again until it's as usual.
"""

from __future__ import annotations

import json

IN_A_ROW = 3
HOLD, HOLD_MOST = 600.0, 2 * 3600.0
SLOWEST = 4
EASE = 6 * 3600.0


class FeedPace:
    def __init__(self, db, clock):
        self.db = db
        self.clock = clock
        self.refused: set[str] = set()       # the channels turned away since a feed last worked
        try:
            kept = json.loads(db.get_meta("feeds_pace") or "{}")
        except ValueError:
            kept = {}
        self.slow, self.at, self.holds = kept.get("slow", 1), kept.get("at", 0.0), kept.get("holds", 0)

    def _keep(self) -> None:
        self.db.set_meta("feeds_pace", json.dumps({"slow": self.slow, "at": self.at, "holds": self.holds}))

    def factor(self) -> int:
        """How many times longer than usual between two reads of a feed: 1, 2 or 4."""
        if self.slow <= 1:
            return 1
        return max(1, self.slow >> min(8, max(0, int((self.clock() - self.at) // EASE))))

    def worked(self) -> None:
        self.refused.clear()
        if self.holds:
            self.holds = 0
            self._keep()

    def turned_away(self, channel_id: str, channels: int) -> float | None:
        """One more feed turned away. How long to leave them all alone, when it's time for that."""
        self.refused.add(channel_id)
        if len(self.refused) < min(IN_A_ROW, max(1, channels)):
            return None
        self.refused.clear()
        self.slow, self.at = min(self.factor() * 2, SLOWEST), self.clock()
        hold = min(HOLD * 2 ** min(self.holds, 8), HOLD_MOST)
        self.holds += 1
        self._keep()
        return hold

    def new_address(self) -> None:
        self.refused.clear()
        self.holds = 0
        self._keep()
