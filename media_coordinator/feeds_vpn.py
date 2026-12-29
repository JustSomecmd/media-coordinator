"""A new VPN server for the feed reader's own gluetun when YouTube turns it away (0.33.0, asked for by
the user on 2026-12-29: "do the same thing as TA").

The feed reader says in its reports when YouTube turned it away (`refused`): bot detection, or HTTP 429
or 403. The coordinator then has the feed reader's gluetun reconnect, as it does with TubeArchivist's
(`vpn.py`), and has what was turned away asked again at once rather than an hour later.

- **What counts:** one such answer about a channel's page, two different videos in a row (0.34.0: the bot
  check can be for one video alone), or three feeds in a row. Not a feed's 404 or 500: YouTube gives those to everyone, for
  hours at a time some days.
- **HTTP 503** (0.35.0) is given to an address that asks too fast, but to everyone too when YouTube's feeds are
  down. So feeds are first left alone for a while (`feed_pace.py`), and only when they still get it after
  that is there a new server. For a video or a channel's page it isn't counted.
- **How often:** at most `attempts` times (a setting of its own, 2 unless changed) for one spell. A spell
  ends 6 hours after its last new server, or once what was turned away has worked again more than 10
  minutes after it.
- **Meanwhile** the feed reader gets nothing to read, and a read that the switch itself cut off isn't
  counted against its feed.
- **Another address than TubeArchivist's:** the two have a VPN each so that YouTube doesn't see one
  visitor. Landing on TubeArchivist's address counts as landing on the old one: it tries again.
"""

from __future__ import annotations

import json
import threading
import time

from .vpn import GluetunError, VpnSwitcher, log

PARTS = ("feeds", "channels", "videos")
IN_A_ROW = {"feeds": 3, "videos": 2}       # different ones; a channel's page counts at once
SPELL = 6 * 3600.0
WORKS_AFTER = 600.0          # working this long after a switch ends the spell
CUT_OFF = 60.0               # a read that failed this soon after a switch was cut off by it
PAUSE_MOST = 600.0           # never hold the feed reader longer than this


class FeedsVpn(VpnSwitcher):
    WHOSE = "the feed reader"
    PREFIX = "feeds_vpn"
    EVENT = "feeds_vpn_changed"

    def __init__(self, *args, feeds=None, channels=None, videos=None,
                 holds=lambda: 2, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "feeds-vpn"
        self.asked = threading.Lock()
        self.pending: tuple[str, str] | None = None      # (why, by): a switch about to start
        self.pending_since = 0.0
        self.last_done = 0.0
        self.holds = holds                               # how often in a row the feeds were left alone
        self.refused_in_a_row: dict[str, set[str]] = {}  # part -> the channels or videos turned away
        self.again = [part for part in (feeds, channels, videos) if part is not None]

    def settings(self) -> dict | None:
        return self.connections.feeds_gluetun()

    def avoid(self) -> set[str]:
        """TubeArchivist's address, when its gluetun is set up too."""
        other = self.connections.gluetun()
        if not other:
            return set()
        try:
            return {self.gluetun_factory(other["url"], other["key"]).public_ip().get("public_ip")} - {None}
        except GluetunError:
            return set()

    # -- the feed reader's reports ---------------------------------------------------------------

    def paused(self) -> bool:
        """Whether the feed reader should wait: its VPN is, or is about to be, down."""
        return self.state["switching"] or (
            self.pending is not None and self.clock() - self.pending_since < PAUSE_MOST)

    def cut_off(self, report: dict) -> bool:
        """Whether a read failed because of a switch, so it says nothing about YouTube or the feed."""
        return report.get("status") == "error" and not report.get("refused") and (
            self.paused() or self.clock() - self.last_done < CUT_OFF)

    def heard_from(self, part: str, report: dict) -> None:
        """What the feed reader reported about one feed, channel's page or video."""
        if self.settings() is None or self.attempts() == 0 or self.paused():
            return
        with self.asked:
            if report.get("status") != "error":
                self.refused_in_a_row.pop(part, None)
                self.works(part)
                return
            why = report.get("refused")
            if not isinstance(why, str) or not why:
                return
            if why == "HTTP 503" and part != "feeds":
                return
            refused = self.refused_in_a_row.setdefault(part, set())
            refused.add(str(report.get("video_id") or report.get("channel_id")))
            needed = IN_A_ROW.get(part, 1)
            if part == "feeds":
                needed = min(needed, max(1, self.db.one("SELECT COUNT(DISTINCT channel_id) AS n FROM feeds")["n"]))
            if len(refused) < needed:
                return
            if why == "HTTP 503" and self.holds() < 2:      # it may pass by itself
                refused.clear()
                return
            self.blocked(part, " ".join(why.split())[:40])

    def spell(self) -> dict | None:
        spell = super().spell()
        return spell if spell and self.clock() - spell["last_switch"] <= SPELL else None

    def works(self, part: str) -> None:
        spell = self.spell()
        if not spell or part not in spell["parts"] or self.clock() - spell["last_switch"] < WORKS_AFTER:
            return
        spell["parts"].remove(part)
        self.db.set_meta("feeds_vpn_spell", json.dumps(spell) if spell["parts"] else None)

    def blocked(self, part: str, why: str) -> None:
        now, allowed = self.clock(), self.attempts()
        spell = self.spell()
        if spell is None:
            spell = {"started": now, "used": 0, "last_switch": now, "parts": [], "told": False}
        if part not in spell["parts"]:
            spell["parts"].append(part)
        if spell["used"] >= allowed:
            if not spell["told"]:
                spell["told"] = True
                self.say("warning", f"YouTube still turns the feed reader away after {allowed} new VPN "
                                    f"server{'s' if allowed != 1 else ''}; not switching again for now")
            self.db.set_meta("feeds_vpn_spell", json.dumps(spell))
            return
        spell["used"] += 1
        spell["last_switch"] = now
        self.db.set_meta("feeds_vpn_spell", json.dumps(spell))
        self.pending_since = now
        self.pending = (why, f"automatic, {spell['used']} of {allowed}")
        self.wake.set()

    # -- the switch --------------------------------------------------------------------------------

    def carry_on(self, why: str, detail: dict) -> None:
        """What was turned away is asked again now, not in an hour."""
        self.refused_in_a_row.clear()
        for again in self.again:
            again()

    def heard(self, event: dict) -> None:
        """TubeArchivist's own blocks are nothing to the feed reader."""

    def run_pending(self) -> None:
        waiting = self.pending
        if waiting is None:
            return
        try:
            self.switch(*waiting)
        except GluetunError:
            pass                                          # said already; the usual waits go on
        finally:
            self.pending = None

    def switch(self, why: str, by: str, detail: dict | None = None) -> dict:
        try:
            return super().switch(why, by, detail)
        finally:
            self.last_done = self.clock()

    def run(self) -> None:
        while not self.stopping.is_set():
            self.wake.wait(5)
            self.wake.clear()
            try:
                self.run_pending()
            except Exception:  # noqa: BLE001 - keep the thread going
                log.exception("Picking a new VPN server for the feed reader went wrong")

    def hold(self, wait: float) -> bool:
        """Waits up to `wait` seconds while the VPN is down. Whether it still is."""
        deadline = time.monotonic() + wait
        while self.paused() and time.monotonic() < deadline and not self.stopping.is_set():
            self.stopping.wait(0.25)
        return self.paused()
