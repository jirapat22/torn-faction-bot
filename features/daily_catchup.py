"""Catch up a missed daily check after the bot was down (note 05/12/2026).

The daily inactivity loop only ever schedules the NEXT 00:00 TCT when it
starts. On 01/12 the Mac rebooted and sat locked by FileVault for ~8 hours
across midnight TCT, so that day's check (OC nudges, strike candidates) never
ran, and nothing noticed: the next start just waited for the following midnight.

Fix: remember when the check last ran (data/daily_check.json). On start, if the
last run is from before the most recent 00:00 TCT, that day was missed, so run
it once now, then go back to the normal midnight schedule.

The decision is a pure function so it can be tested without Discord.
"""
from datetime import datetime, timezone
from typing import Optional

from utils.helpers import load_json, save_json

STATE_FILE = 'data/daily_check.json'


def last_midnight_utc(now: datetime) -> datetime:
    """The most recent 00:00 TCT (Torn time = UTC) at or before `now`."""
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def missed_daily(last_run: Optional[datetime], now: datetime) -> bool:
    """True when today's 00:00 TCT check has not run yet.

    No record at all (first deploy of this fix) counts as NOT missed: we can't
    tell, and running a surprise check on every fresh install would post an
    unexpected inactivity report.
    """
    if last_run is None:
        return False
    return last_run < last_midnight_utc(now)


def load_last_run() -> Optional[datetime]:
    raw = load_json(STATE_FILE, {}).get('last_run')
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None   # a garbled file is the same as no record


def save_last_run(when: datetime) -> None:
    save_json(STATE_FILE, {'last_run': when.astimezone(timezone.utc).isoformat()})
