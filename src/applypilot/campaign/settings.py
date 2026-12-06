"""Campaign settings, IST clock and campaign-window math."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

IST = timezone(timedelta(hours=5, minutes=30))  # India has no DST

REPO_ROOT = Path(os.environ.get("CAMPAIGN_REPO_ROOT", Path(__file__).resolve().parents[3]))
CAMPAIGN_DIR = REPO_ROOT / "campaign"
WORK_DIR = Path(os.environ.get("CAMPAIGN_WORK_DIR", REPO_ROOT / "campaign_work"))


def load_settings(path: Path | None = None) -> dict:
    path = path or Path(os.environ.get("CAMPAIGN_CONFIG", CAMPAIGN_DIR / "campaign.yaml"))
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def now_ist() -> datetime:
    return datetime.now(IST)


def ist_day_bounds_utc(d: date) -> tuple[str, str]:
    """UTC ISO bounds [start, end) of an IST calendar day (DB timestamps are UTC)."""
    start = datetime(d.year, d.month, d.day, tzinfo=IST)
    end = start + timedelta(days=1)
    return start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()


@dataclass
class Window:
    configured: bool
    active: bool
    ended: bool
    day: int | None          # 1-based campaign day when active
    start: date | None
    end: date | None         # exclusive

    def as_dict(self) -> dict:
        return {
            "configured": self.configured, "active": self.active, "ended": self.ended,
            "day": self.day, "start": str(self.start) if self.start else None,
            "end_exclusive": str(self.end) if self.end else None,
        }


def campaign_window(cfg: dict, today: date | None = None) -> Window:
    c = cfg.get("campaign", {})
    raw = c.get("start_date")
    if not raw:
        return Window(False, False, False, None, None, None)
    start = raw if isinstance(raw, date) else date.fromisoformat(str(raw))
    days = int(c.get("days", 7))
    end = start + timedelta(days=days)
    today = today or now_ist().date()
    active = start <= today < end
    return Window(True, active, today >= end, (today - start).days + 1 if active else None, start, end)
