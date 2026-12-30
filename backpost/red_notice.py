"""The red notice over the game: the journal reminder's place, size and three lines (the overlay host's lobby window),
in dark red (RedNotice.tsx).

This part knows no replay and no word. Its rules, in order, say which card stands; the first one with a card wins. A
rule has three methods, and the overlay thread calls each of them:

- `rl_check(up)`: about once a second, whether Rocket League runs (an unknown answer counts as running).
- `card(phase, now)`: each tick, the Card that stands in this phase of the game, or None. It must not block.
- `pending(now)`: a card of this rule may come within a moment, so the journal reminder does not open before it.

One window holds the lobby card, this notice and the journal reminder. The lobby card always wins. This notice comes
before the journal reminder and steps aside for it once, after ASIDE_S on screen: the reminder is due once in a play
session, and a match start spends it, seen or not."""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass

from backpost.logutil import warn

ASIDE_S = 10.0


@dataclass(frozen=True)
class Card:
    kind: str
    title: str
    line: str
    hint: str


class RedNotice:
    """Shows the card of `rules` through the overlay host. Overlay thread only; never raises."""

    def __init__(self, rules):
        self.rules = list(rules)
        self.shown: Card | None = None  # On screen now
        self._on_s = 0.0  # Seconds on screen since a card stands
        self._at: float | None = None
        self._aside = False  # The journal reminder has its turn

    def rl_check(self, up: bool) -> None:
        for rule in self.rules:
            try:
                rule.rl_check(up)
            except Exception as exc:
                warn("overlay", exc, "red notice check", once="overlay-red-notice-check")

    def card(self, phase: str, now: float) -> Card | None:
        """The card that stands now. Every rule is asked, also after one gave a card: each follows the phases."""
        found = None
        for rule in self.rules:
            try:
                card = rule.card(phase, now)
            except Exception as exc:
                warn("overlay", exc, "red notice rule", once="overlay-red-notice-rule")
                continue
            found = found or card
        return found

    def pending(self, now: float) -> bool:
        return any(rule.pending(now) for rule in self.rules)

    def show(self, card: Card | None, send, *, front: bool, taken: bool, waits: bool, now: float | None = None) -> bool:
        """Show, change or take away the notice; True while it is on screen. `send(op)`: the overlay host, or None with
        no host. `front`: the game is in front. `taken`: the lobby card has the window, so its close is not ours.
        `waits`: a journal reminder is due and was not seen yet."""
        at = time.monotonic() if now is None else now
        if self.shown is not None and self._at is not None:
            self._on_s += max(0.0, at - self._at)
        self._at = at
        if card is None:
            self._on_s = 0.0
        self._aside = card is not None and waits and (self._aside or self._on_s >= ASIDE_S)
        want = card if front and not taken and not self._aside and send is not None else None
        if want == self.shown:
            return want is not None
        if want is not None:
            sent = self._send(send, {"op": "lobby", "open": True, "data": {"red": asdict(want)}})
            self.shown = want if sent else None
        else:
            if not taken and send is not None:
                self._send(send, {"op": "lobby", "open": False})
            self.shown = None
        return self.shown is not None

    @staticmethod
    def _send(send, op) -> bool:
        try:
            return send(op) is not False
        except Exception as exc:
            warn("overlay", exc, "red notice", once="overlay-red-notice")
            return False
