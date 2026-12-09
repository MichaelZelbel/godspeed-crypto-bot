"""The candle archive (1-minute, 5-minute and 15-minute): closed candles kept in the state folder, one file per coin and interval.

The ICT book appends what it reads from the exchange every minute; the backtest of the ICT setup reads the same
files. A candle is identified by its open time (milliseconds since the epoch, UTC): appending a candle whose open
time is already stored changes nothing (a closed candle never changes), and a half-written last line left by a
crash is skipped when reading. Nothing here knows about an exchange: it takes and returns objects with ``t``
(open time), ``open``, ``high``, ``low`` and ``close`` (and ``volume`` when there is one), and reads back plain
``ict.Bar`` objects, which is what ``ict.find_setups`` takes.

Files: ``<folder>/candles/<COIN>-<interval>.csv``, a line per candle: ``t,open,high,low,close,volume``.
"""

from __future__ import annotations

import os
from pathlib import Path

from .ict import Bar

INTERVALS = ("1m", "5m", "15m")
DEFAULT_INTERVAL = "5m"  # the length the ICT book trades; a caller that wants another names it


class CandleArchive:
    def __init__(self, state_dir):
        self.root = Path(state_dir) / "candles"

    def path(self, coin: str, interval: str = DEFAULT_INTERVAL) -> Path:
        if interval not in INTERVALS:
            raise ValueError(f"interval must be one of {INTERVALS}, not {interval!r}")
        if not coin.isalnum():
            raise ValueError(f"not a coin name: {coin!r}")
        return self.root / f"{coin}-{interval}.csv"

    def _rows(self, path: Path):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        for line in text.splitlines():
            parts = line.split(",")
            if len(parts) != 6:
                continue  # a line cut short by a crash
            try:
                yield int(parts[0]), float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4]), float(parts[5])
            except ValueError:
                continue

    def append(self, coin: str, candles, interval: str = DEFAULT_INTERVAL) -> int:
        """Store the candles whose open time is not stored yet (oldest first). Returns how many were added."""
        path = self.path(coin, interval)
        have = {row[0] for row in self._rows(path)}
        fresh = {}
        for c in candles:
            if c.t not in have and c.t not in fresh:
                fresh[c.t] = c
        if not fresh:
            return 0
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(f"{c.t},{c.open!r},{c.high!r},{c.low!r},{c.close!r},{getattr(c, 'volume', 0.0)!r}\n"
                       for _t, c in sorted(fresh.items()))
        needs_break = path.exists() and path.stat().st_size and not path.read_bytes().endswith(b"\n")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(("\n" if needs_break else "") + text)
            fh.flush()
            os.fsync(fh.fileno())
        return len(fresh)

    def read(self, coin: str, start_ms: int | None = None, end_ms: int | None = None, interval: str = DEFAULT_INTERVAL) -> list:
        """The stored candles with open time in [start_ms, end_ms] (either end open), oldest first, as ``Bar``."""
        out = {}
        for t, o, h, lo, c, _v in self._rows(self.path(coin, interval)):
            if (start_ms is None or t >= start_ms) and (end_ms is None or t <= end_ms):
                out[t] = Bar(t, o, h, lo, c)
        return [out[t] for t in sorted(out)]

    def last_open(self, coin: str, interval: str = DEFAULT_INTERVAL) -> int | None:
        """The open time of the newest stored candle, or None when there is none."""
        return max((row[0] for row in self._rows(self.path(coin, interval))), default=None)
