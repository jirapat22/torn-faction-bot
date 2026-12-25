"""
What the bot knows about events, for "@ApexPunk" answers and announcements.

Two kinds, both FACTS rather than AI memory (an announcement once called
World Diabetes Day a charity day: "Join the cause and show support"):

1. Torn's calendar events, from Torn's own API (v2 torn/calendar): exact
   start/end in TCT and Torn's one-line effect, e.g. World Diabetes Day =
   "Candy effects are tripled". Saved to data/torn_calendar.json and
   refreshed once a day; if Torn can't be reached the saved copy is used.
   (The Torn wiki refuses automated reads, the API does not.)
2. The faction's own weekly events, as Pat described them (07/11/2026):
   ranked war (a week at most; Torn matchmakes enlisted factions every
   Tuesday), chain, and happy jump (24 hours). Edit FACTION_EVENTS to change.
"""

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

from utils import torn_api
from utils.helpers import load_json, save_json

logger = logging.getLogger(__name__)

CALENDAR_FILE = 'data/torn_calendar.json'
REFRESH_EVERY_S = 24 * 3600
DAY = 86400

# How Torn's calendar works for players (Pat, 07/11/2026): each player picks
# their own start time in the calendar (seen: 10:00 to 16:00 TCT in 15-minute
# steps; Pat isn't sure every event uses that window), and the event then ends
# at that same time of day after its normal length (a one-day event picked at
# 16:00 runs 16:00 to 16:00 the next day).
PICK_START_NOTE = ('Players pick their own start time in the Torn calendar (10:00 to 16:00 TCT for at least some '
                   'events); it then ends at that same time of day after its normal length.')

# Pat's own descriptions. Only facts he gave: no durations or rules made up.
FACTION_EVENTS = [
    ('Ranked war', 'A weekly faction event. Enlistment starts on Tuesday (Torn matchmakes enlisted factions '
                   'every Tuesday) and we war on the weekend. A war lasts a week at most. We alternate war weeks '
                   'and training weeks.'),
    ('Chain', 'A weekly faction event. Normally runs 24 hours.'),
    ('Happy jump', 'A weekly faction event that lasts 24 hours.'),
]

# Channels the detail lines link to (IDs from the rulebook posts).
WAR_AVAILABILITY = '<#1559499530385235978>'
HAPPY_JUMP_GUIDE = '<#1560218041751437405>'
WAR_GUIDE = '<#1559868505044815892>'

# Emoji per event for announcement headings (Pat's pick: event emojis).
EVENT_EMOJI = {
    'Ranked war': '⚔️', 'Chain': '⛓️', 'Happy jump': '🦘', 'World Diabetes Day': '🍭',
    'Christmas town': '🎄', 'Trick or Treat': '🎃', 'Easter Egg Hunt': '🥚', "Valentine's Day": '💘',
    'Black Friday': '🛍️', 'Slash Wednesday': '🏥', 'Torn Anniversary': '🎂', 'Elimination': '🏆',
    "St Patrick's Day": '🍀', 'Weekend Road Trip': '🏎️', 'Tourism Day': '✈️', 'World Blood Donor Day': '🩸',
}


async def refresh(path=CALENDAR_FILE, force=False, now=None):
    """Fetch Torn's calendar if the saved copy is over a day old. Never wipes the
    saved copy on a failed fetch (None-vs-empty, as everywhere in this repo)."""
    now = now or time.time()
    saved = load_json(path, default={}) or {}
    if not force and now - saved.get('fetched_at', 0) < REFRESH_EVERY_S:
        return False
    data = await torn_api._make_api_request('v2/torn', {'selections': 'calendar'})
    cal = (data or {}).get('calendar')
    if not cal or not (cal.get('events') or cal.get('competitions')):
        logger.warning('Torn calendar: could not fetch, keeping the saved copy')
        return False
    save_json(path, {'fetched_at': now, 'events': cal.get('events') or [],
                     'competitions': cal.get('competitions') or []})
    logger.info(f'Torn calendar: saved {len(cal.get("events") or [])} events, '
                f'{len(cal.get("competitions") or [])} competitions')
    return True


def _fmt(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%A %d/%m/%Y %H:%M') if ts else 'unknown'


def _duration(start, end):
    if not start or not end:
        return 'unknown length'
    secs = end - start + 60          # Torn ends at 23:59, so add the last minute back
    days = secs / DAY
    if days >= 1.5:
        return f'{round(days)} days'
    return f'{round(secs / 3600)} hours'


# Single-date events that are NOT staggered over two days (the wiki calendar
# lists them as one date).
SINGLE_DATE_EVENTS = {'torn anniversary', 'black friday'}
# Staggered over two days but starting ON the API date, not the day before:
# the wiki listed Slash Wednesday as starting on the Wednesday itself (10/12
# in 2025). Not confirmed for 2026; Pat to check the in-game calendar.
STARTS_ON_THE_DAY = {'slash wednesday'}
# Events WITHOUT an event time slot: the same start for everyone, 12:00 TCT
# (the time all events began before slots, patch 20/02/2024). From the wiki
# Calendar page Pat pasted on 28/11/2026: "Events without event time slot:
# Awareness Awareness Week, Weekend Road Trip, Employee Appreciation Day,
# Torn Anniversary, Black Friday". Elimination's API times also say 12:00.
# A one-day one runs 12:00 to 12:00 next day (Pat: Black Friday "was 12:00
# to 12:00"); a longer one ends at 12:00 on its last date. Every other event
# has a time slot: the player's start is between 10:00 and 16:00, 48 hours.
FIXED_START_HOURS = {'black friday': 12, 'torn anniversary': 12, 'awareness week': 12,
                     'weekend road trip': 12, 'employee appreciation': 12, 'elimination': 12}


def fixed_hour(title):
    """The fixed TCT start hour for an event everyone starts together, or None."""
    t = (title or '').lower()
    return next((h for k, h in FIXED_START_HOURS.items() if k in t), None)


def api_window(e):
    """
    (start, end, players_pick) for one API calendar entry: the window players
    actually play it in. Torn's API gives one-day events as 00:00 to 23:59 on
    the day, but players get them from the day BEFORE, each picking a start
    between 10:00 and 16:00 TCT, for about two days: Pat's Diabetes Day window
    (13/11 10:00 to 15/11 16:00) and the wiki calendar both say so. Datetimes
    are the EARLIEST start and its end. Competitions keep Torn's fixed times.
    """
    s_ts, e_ts = int(e.get('start') or 0), int(e.get('end') or 0)
    start = datetime.fromtimestamp(s_ts, timezone.utc)
    end = datetime.fromtimestamp(e_ts, timezone.utc)
    title = (e.get('title') or '').lower()
    staggered = start.hour == 0 and start.minute == 0 and e.get('kind') != 'Torn competition'
    if not staggered:
        return start, end, False
    if fixed_hour(title) is not None:
        fixed = start.replace(hour=fixed_hour(title), minute=0, second=0)
        if e_ts - s_ts < DAY:
            return fixed, fixed + timedelta(days=1), False
        return fixed, end.replace(hour=fixed_hour(title), minute=0, second=0), False
    first_day = start.replace(hour=10, minute=0)
    if e_ts - s_ts < DAY and not any(t in title for t in SINGLE_DATE_EVENTS):
        if not any(t in title for t in STARTS_ON_THE_DAY):
            first_day -= timedelta(days=1)                # one-day events open the day before
        return first_day, first_day + timedelta(days=2), True
    if e_ts - s_ts < DAY:
        return first_day, first_day + timedelta(days=1), True
    return first_day, end.replace(hour=10, minute=0, second=0), True


def _norm(name):
    return re.sub(r'[^a-z]', '', (name or '').format(year='').lower())


def _calendar_name_match(cal_name, api_title):
    cal, key = _norm(cal_name), _norm(api_title)
    # Exact, or the calendar name inside the API title ("Awareness Awareness
    # Week"). Short leftovers never match: "420 Day" minus digits is "day".
    return bool(cal) and (cal == key or (len(cal) >= 8 and cal in key))


def player_window(title, now, path=CALENDAR_FILE):
    """(start, end) players play the event in, from Torn's saved calendar."""
    saved = load_json(path, default={}) or {}
    for kind, items in (('Torn event', saved.get('events') or []), ('Torn competition', saved.get('competitions') or [])):
        for e in items:
            if (e.get('title') or '').lower() == (title or '').lower():
                start, end, _ = api_window(dict(e, kind=kind))
                return start, end
    return None


def effective_calendar_events(now=None, path=CALENDAR_FILE):
    """
    The reminders' and Events tab's (name, month, day) list, with this year's
    dates taken from Torn's API where it has them. The hand-kept list is stale
    for events that move each year (2026: Black Friday 27/11 not 29/11, Slash
    Wednesday 09/12 not 10/12, Awareness Week 19/01 not 15/01) and stays only
    as the fallback for events Torn's calendar doesn't list. One Torn lists
    that is already over this year is left out (its old hand date is wrong).
    """
    from features.event_reminders import CALENDAR_EVENTS
    now = time.time() if now is None else now
    saved = load_json(path, default={}) or {}
    api = [dict(e, kind='Torn event') for e in saved.get('events') or []] + \
          [dict(e, kind='Torn competition') for e in saved.get('competitions') or []]
    out = []
    for name, month, day in CALENDAR_EVENTS:
        match = next((e for e in api if _calendar_name_match(name, e.get('title'))), None)
        if match:
            start, end, _ = api_window(match)
            if end.timestamp() >= now:
                out.append((name, start.month, start.day))
            # Already over this year: leave it out until Torn publishes next
            # year's date. Falling back to the hand list here is how 2024's
            # 29/11 came back the day after the real Black Friday (27/11/2026)
            # ended: a fake "Black Friday" was created in the Events tab for
            # Sunday 29/11 (audit 29/11/2026).
            continue
        out.append((name, month, day))
    return out


def _event_line(e, now):
    """One event as a fact line, with a ready-to-copy DISPLAY line for answers."""
    title = e.get('title') or 'Unknown event'
    effect = (e.get('description') or 'not stated').strip().rstrip('.')
    effect = re.split(r'(?<=[.!])\s', effect)[0].rstrip('.!')   # long ones (Christmas Town): first sentence
    emoji = next((v for k, v in EVENT_EMOJI.items() if k.lower() == title.lower()), '🎉')
    start, end, picks = api_window(e)
    if picks:
        s_ts, e_ts = int(start.timestamp()), int(end.timestamp())
        days = round((e_ts - s_ts) / DAY)
        state = 'on now' if s_ts <= now <= e_ts + 6 * 3600 else 'finished' if e_ts < now else 'upcoming'
        when = (f'starts {start:%A %d/%m/%Y}; each player picks their start between 10:00 and 16:00 TCT, '
                f'and it lasts about {days} day{"s" if days != 1 else ""}')
        display = (f'{emoji} **{title}** · starts {start:%a %d/%m} (<t:{s_ts}:D>, <t:{s_ts}:R>), '
                   f'pick 10:00 to 16:00 TCT, about {days} day{"s" if days != 1 else ""} · Torn: {effect}.')
    else:
        # api_window's times, not the raw API ones: Black Friday (12:00 to
        # 12:00 for everyone) was told as "Friday 00:00 TCT" in chat (audit
        # 28/11/2026). Competitions come back unchanged.
        s_ts, e_ts = int(start.timestamp()), int(end.timestamp())
        state = 'on now' if s_ts <= now <= e_ts else 'finished' if e_ts < now else 'upcoming'
        when = f'{_fmt(s_ts)} to {_fmt(e_ts)} TCT, {_duration(s_ts, e_ts)}'
        display = (f'{emoji} **{title}** · {_fmt(s_ts)} TCT (<t:{s_ts}:f>, <t:{s_ts}:R>) to {_fmt(e_ts)} TCT '
                   f'(<t:{e_ts}:f>) · Torn: {effect}.')
    return (f'- {title} ({e["kind"]}, {state}): {when}. Effect, in Torn\'s words: "{effect}". '
            f'DISPLAY: {display}')


def _matches(words, title):
    """Whole-word match, so "war" doesn't match "Awareness" and "worlds" still
    matches "World"."""
    tokens = re.findall(r'[a-z0-9]+', (title or '').lower())
    for w in words:
        for t in tokens:
            if t == w or (len(w) >= 4 and len(t) >= 4 and (t.startswith(w) or w.startswith(t))):
                return True
    return False


# "What's on this week?" (audit 30/11/2026): the AI listed events 9+ days
# away as if they were this week. The window is worked out here, and an
# empty one is said plainly with what comes next.
WINDOW_WORDS = [
    (re.compile(r'\btoday\b|\btonight\b|\brn\b|\bright now\b', re.I), 'today', 0),
    (re.compile(r'\btomorrow\b', re.I), 'tomorrow', 1),
    (re.compile(r'\bthis weekend\b|\bweekend\b', re.I), 'this weekend', None),
    (re.compile(r'\bthis week\b|\bnext (?:few|7) days\b', re.I), 'this week', 7),
    (re.compile(r'\bthis month\b|\bnext (?:few weeks|30 days)\b', re.I), 'this month', 30),
]


def asked_window(text, now):
    """(label, start, end) for a time window in the question, or None."""
    from datetime import datetime, timezone, timedelta
    day0 = datetime.fromtimestamp(now, tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for rx, label, days in WINDOW_WORDS:
        if not rx.search(text or ''):
            continue
        if label == 'today':
            return label, now, (day0 + timedelta(days=1)).timestamp()
        if label == 'tomorrow':
            return label, (day0 + timedelta(days=1)).timestamp(), (day0 + timedelta(days=2)).timestamp()
        if label == 'this weekend':
            sat = day0 + timedelta(days=(5 - day0.weekday()) % 7)
            return label, max(now, sat.timestamp()), (sat + timedelta(days=2)).timestamp()
        return label, now, now + days * 86400
    return None


def events_text(query='', path=CALENDAR_FILE, now=None, limit=8, tab_path=None, asked=''):
    """
    Plain-English event facts for the AI. A query matches event names (and
    "next"/"upcoming"/empty lists what's coming up). Faction events are
    included when the query mentions them, or always for an empty query.
    """
    now = time.time() if now is None else now      # now=0 means "every event, past ones too"
    saved = load_json(path, default={}) or {}
    torn = [dict(e, kind='Torn event') for e in saved.get('events') or []] + \
           [dict(e, kind='Torn competition') for e in saved.get('competitions') or []]
    q = (query or '').lower().strip()
    # Time words are not event names: "what's on this week" matched January's
    # Awareness Week and listed finished events (audit 29/11/2026).
    words = [w for w in re.findall(r'[a-z0-9]+', q) if w not in {
        'the', 'day', 'event', 'events', 'when', 'is', 'what', 'does', 'next', 'upcoming', 'torn', 'of',
        'this', 'week', 'weeks', 'month', 'today', 'tomorrow', 'tonight', 'soon', 'coming', 'up', 'on', 'whats',
        's', 'happening', 'any', 'are', 'there', 'in', 'a', 'for', 'time', 'start', 'starts', 'it', 'weekend'}]
    out = []
    if not torn:
        out.append("Torn's calendar is not saved yet, so official event dates are unknown right now.")
    else:
        if words:
            picked = [e for e in torn if _matches(words, e.get('title'))]
        else:
            picked = [e for e in torn if (e.get('end') or 0) >= now]
        picked.sort(key=lambda e: e.get('start') or 0)
        win = asked_window(f'{query} {asked}', now) if not words and now else None
        if win:
            label, w0, w1 = win
            def _span(e):
                st, en, _ = api_window(e)
                return st.timestamp(), en.timestamp()
            inside = [e for e in picked if _span(e)[0] < w1 and _span(e)[1] >= w0]
            if inside:
                out.append(f'ON {label.upper()} ({len(inside)}):')
                picked = inside
            else:
                out.append(f'NOTHING FROM THE TORN CALENDAR IS ON {label.upper()}. Say exactly "Nothing on '
                           f'{label}." and then "Next up:" with the DISPLAY line(s) below.')
                picked = picked[:2]
        for e in picked[:limit]:
            out.append(_event_line(e, now))
        shown = {(e.get('title') or '').lower() for e in picked[:limit]}
        if torn and not picked and words:
            out.append(f'No Torn event matching "{query}" in this year\'s calendar.')
    faction = [f for f in FACTION_EVENTS if not words or _matches(words, f[0])]
    for name, desc in faction:
        out.append(f'- {name} (faction event): {desc}')
    out += events_tab_lines(words, tab_path, now, shown if torn else set())
    return 'EVENTS (official Torn calendar, plus our faction\'s own weekly events):\n' + '\n'.join(out)


TAB_STALE_SECONDS = 3 * 3600


def events_tab_lines(words, tab_path, now, shown=()):
    """What is actually scheduled in our Discord Events tab (saved hourly by
    the reminder loop). Matching events, or all upcoming ones for an empty
    query. Each carries a DISPLAY line, so a question only about events is
    answered with the real scheduled time instead of the weekly pattern."""
    if not tab_path:
        return []
    saved = load_json(tab_path, default=None)
    if not isinstance(saved, dict) or 'events' not in saved:
        return []        # no snapshot yet: say nothing rather than "nothing scheduled"
    rows = [r for r in saved.get('events') or [] if (r.get('end') or r.get('start') or 0) >= (now or 0) - 3600]
    if words:
        rows = [r for r in rows if _matches(words, r.get('name'))]
    # A Torn event the calendar lines above already give (with its effect)
    # is not repeated: "what's on" listed Slash Wednesday twice.
    bare = lambda n: re.sub(r'^[^\w]+|[^\w]+$', '', n or '').strip().lower()
    matched = bool(rows)
    rows = [r for r in rows if bare(r.get('name')) not in shown]
    head = 'ON OUR DISCORD EVENTS TAB (what management actually scheduled; use these times):'
    if (now or 0) - (saved.get('saved_at') or 0) > TAB_STALE_SECONDS and now:
        head += ' [this copy may be a few hours old]'
    if not rows:
        return [head, '- Nothing matching is scheduled there right now.'] if words and not matched else []
    out = [head]
    for r in rows[:6]:
        s_ts, e_ts = r.get('start'), r.get('end')
        live = r.get('status') == 'active' or (s_ts and s_ts <= (now or 0))
        when = f'{_fmt(s_ts)} TCT' + (f' to {_fmt(e_ts)} TCT' if e_ts else '')
        stamp = f' (<t:{s_ts}:f>, <t:{s_ts}:R>)' if s_ts else ''
        display = f'📅 **{r.get("name")}** · {"on now, " if live else ""}{_fmt(s_ts)} TCT{stamp}' + \
                  (f' to {_fmt(e_ts)} TCT' if e_ts else '')
        out.append(f'- {r.get("name")} (Discord event, {"on now" if live else "scheduled"}): {when}. '
                   f'DISPLAY: {display}')
    return out


# Words that say a faction weekly event is in the text.
_FACTION_CUES = {
    # A territory war is not a ranked war: its draft got "lasts a week at
    # most, matchmaking on Tuesdays, revives OFF" (audit 30/11/2026).
    'Ranked war': re.compile(r'\b(?<!territory )(?<!turf )(wars?|enlist\w*|ranked)\b', re.I),
    'Chain': re.compile(r'\bchain(s|ing)?\b', re.I),
    'Happy jump': re.compile(r'\bhappy\s*jump\w*\b', re.I),
}
_GENERIC_TITLE_WORDS = {'day', 'days', 'week', 'the', 'of', 'torn', 'town', 'awareness'}


def detect_events(text, path=CALENDAR_FILE):
    """
    Names of the events a piece of text talks about: a Torn event counts when
    every distinctive word of its title is there ("worlds diabetes day" ->
    World Diabetes Day; "next two weeks" does NOT pull in Awareness Week).
    """
    tokens = re.findall(r'[a-z0-9]+', (text or '').lower())
    def has(word):
        return any(t == word or (len(word) >= 4 and len(t) >= 4 and (t.startswith(word) or word.startswith(t)))
                   for t in tokens)
    saved = load_json(path, default={}) or {}
    found = []
    for e in (saved.get('events') or []) + (saved.get('competitions') or []):
        title = e.get('title') or ''
        words = [w for w in re.findall(r'[a-z0-9]+', title.lower())
                 if w not in _GENERIC_TITLE_WORDS and not w.isdigit()]
        if words and all(has(w) for w in words) and title not in found:
            found.append(title)
    for name, cue in _FACTION_CUES.items():
        if cue.search(text or ''):
            found.append(name)
    return found


def facts_for(names, path=CALENDAR_FILE, now=None):
    """
    The fact lines for exactly these events, or '' when there are none.
    Torn events are matched by their EXACT title: a word match on "World
    Diabetes Day" once picked World Blood Donor Day (the first "World ..."
    event of the year) and put its effect into Pat's announcement.
    """
    if not names:
        return ''
    parts = []
    full = events_text('', path=path, now=0, limit=100).split('\n')[1:]   # every event, past or not
    for n in names:
        line = next((l for l in full if l.startswith(f'- {n} (')), None)
        if line and line not in parts:
            parts.append(line)
    return 'EVENT FACTS for this announcement:\n' + '\n'.join(parts) if parts else ''


# Detail lines the bot adds under each event in an announcement (Pat's picks,
# 07/11/2026). Each has a pattern that shows the draft already says it, so a
# point is never made twice.
FACTION_DETAILS = {
    # Pat trimmed these (07/11/2026): war keeps only revives/turtle and
    # stack/scout/guide; the rest merged into fewer lines to keep posts short.
    'Ranked war': [
        ('Revives OFF for the whole war. Going offline? Turtle first.', r'revive'),
        (f'Stack for the start and scout the enemy with FFScouter. War guide: {WAR_GUIDE}', r'scout|war guide'),
    ],
    'Chain': [
        ('Normally runs 24 hours. Minimum 10 hits (5 if you are under level 15).', r'minimum|10 hits'),
        (f"Stack your energy before it starts. Can't make it? Post in {WAR_AVAILABILITY} 24 hours before.",
         r"can.?t make it|\bstack"),
    ],
    'Happy jump': [
        (f'Lasts 24 hours. Happy Jumping Guide: {HAPPY_JUMP_GUIDE}', r'jumping guide'),
    ],
}
_LINE_CUES = {
    'Ranked war': re.compile(r'\b(?<!territory )(?<!turf )(wars?|enlist\w*)\b', re.I),
    'Happy jump': re.compile(r'happy\s*jump', re.I),
    'Chain': re.compile(r'\bchain', re.I),
}


def _torn_detail(title, path):
    """[(line, already-said pattern)] for a Torn event: its effect in Torn's
    words, and the start-time pick for calendar events."""
    saved = load_json(path, default={}) or {}
    for e in (saved.get('events') or []) + (saved.get('competitions') or []):
        if e.get('title') == title:
            desc = (e.get('description') or '').strip().rstrip('.')
            out = []
            pick = ' Pick your start time in the Torn calendar.' \
                if e in (saved.get('events') or []) and fixed_hour(title) is None else ''
            if desc:
                # Long descriptions (Christmas Town, Easter) are cut to their first sentence.
                first = re.split(r'(?<=[.!])\s', desc)[0].rstrip('.!')   # we add the full stop ("traps!." once)
                out.append((f'Torn: {first}.{pick}', re.escape(first.split()[0]) if first else r'$^'))
            elif pick:
                out.append((pick.strip(), r'start time'))
            return out
    return []


def enrich_draft(text, names, path=CALENDAR_FILE):
    """
    Add each event's real details under its line in a draft. Done by the bot,
    not the AI: given the facts and told to include them, the AI left them out.
    A detail is skipped when the draft already says it.
    """
    lines = text.split('\n')
    for name in names:
        details = FACTION_DETAILS.get(name) or _torn_detail(name, path)
        cue = _LINE_CUES.get(name) or re.compile(
            '|'.join(re.escape(w) for w in re.findall(r'[A-Za-z]{4,}', name)
                     if w.lower() not in _GENERIC_TITLE_WORDS) or re.escape(name), re.I)
        # Only under an event's own HEADING (Pat, 07/11/2026): a passing "the
        # chain is after the war" in a happy-jump post gets no chain/war bullets.
        at = next((i for i, l in enumerate(lines) if l.lstrip().startswith(('**', '#')) and cue.search(l)), None)
        if at is None:
            continue
        # Insert after the event's heading and any bullets already under it.
        end = at + 1
        while end < len(lines) and lines[end].lstrip().startswith(('-', '•')):
            end += 1
        block = '\n'.join(lines[at:end])
        given_length = re.search(r'\b(?:for|lasts?|lasting)\s+\d+\s*(?:h|hrs?|hours?|d|days?)\b|\bEnds\b|'
                                 r'\(\d+\s*(?:h|hrs?|hours?|d|days?)\)', block, re.I)
        if given_length:
            # The AI copies the usual length from the facts too ("- Weekly
            # faction event, normally runs 24 hours" under a 3-hour chain,
            # audit 29/11/2026): drop that clause from the AI's own bullets.
            for i in range(at + 1, end):
                cut = re.sub(r'[,;]?\s*(?:a\s+)?(?:weekly faction event,?\s*(?:that\s+)?)?'
                             r'(?:normally|usually) (?:runs|lasts) \d+\s*\w+\.?', '', lines[i], flags=re.I)
                if cut != lines[i]:
                    lines[i] = cut if re.sub(r'[-•\s.]|weekly faction event', '', cut, flags=re.I) else None
            lines = [l for l in lines if l is not None]
            end = at + 1
            while end < len(lines) and lines[end].lstrip().startswith(('-', '•')):
                end += 1
            block = '\n'.join(lines[at:end])
        new = []
        for line, already in details:
            if re.search(already, block, re.I):
                continue
            # Drop the sentences the draft already says word for word: the AI
            # wrote "Normally runs 24 hours." and the chain line added it again
            # (re-audit 08/11/2026).
            low = re.sub(r'\s+', ' ', '\n'.join(lines).lower())   # the whole draft, not just this block
            parts = [p for p in re.split(r'(?<=[.!?])\s+', line) if p.strip().rstrip('.').lower() not in low]
            # The person gave a length ("for 3 hours", an Ends line): the usual
            # length would contradict it ("Sunday 6pm for 3 hours" got
            # "Normally runs 24 hours.", audit 28/11/2026).
            if given_length:
                parts = [p for p in parts if not re.match(r'\s*(?:Normally runs|Lasts) \d+ \w+\.?\s*$', p, re.I)]
            if parts:
                new.append('- ' + ' '.join(parts))
        lines[end:end] = new
    return '\n'.join(lines)
