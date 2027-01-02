"""
Fill Discord's own Events tab, so "what is coming up" has an answer.

The bot already posted a 35 hour reminder for each event, but a reminder is
a single message that scrolls away. Anyone asking "what is on this week" had
nowhere to look. Discord has a built in Events tab for exactly this, members
already know it, and marking Interested gets them their own notification
without the bot pinging anybody.

It manages ONLY the events it created, tracked by key in its own state file.
An event somebody made by hand is never edited or deleted, because the tab is
shared and silently removing a person's event is worse than a missing one.

The reminders still run. event_reminders.py reads scheduled events and posts
35 hours out, routed by name, so anything created here is announced by that
with no extra wiring: the board is where you look, the reminder is what
reaches you.
"""

import logging

import discord
from datetime import datetime, date, timedelta, timezone

from utils.helpers import load_json, save_json
from config import (
    CHAINING_CHANNEL_ID,
    WAR_CHANNEL_ID,
    GENERAL_CHANNEL_ID,
)

logger = logging.getLogger(__name__)

STATE_FILE = 'data/calendar_sync.json'

# How far ahead to fill the tab. Far enough to plan a chain or a trip around,
# short enough that everything on it is still worth reading.
HORIZON_DAYS = 14

# Torn staggers most events per player between 10:00 and 16:00 TCT, so there
# is no single true start. The earliest is used, and the description says so,
# because a tab that looks precise about an approximate thing is worse than
# one that admits it.
TORN_EVENT_START_HOUR = 10

# Durations from the wiki calendar at https://wiki.torn.com/wiki/Calendar.
# The wiki writes inclusive date RANGES, so "13 to 15 February" is a 48 hour
# event: it starts on the 13th and ends on the 15th. Days here is the gap
# between those two dates, which is what gets added to the start, so the
# number is always one less than the count of dates listed.
TORN_EVENT_DAYS = {
    'Awareness Week': 6,        # 15 to 21 January
    'Elimination': 13,          # 5 to 18 September
    'Trick or Treat': 7,        # 25 October to 1 November
    'Christmas Town': 12,       # 19 to 31 December
    'Torn Anniversary': 1,      # 15 November, single date
    'Black Friday': 1,          # 29 November, single date
}
DEFAULT_TORN_EVENT_DAYS = 2

# The faction newsletter's schedule (Pat, 03/01/2027). Listed quietly: no post
# when created and no 35 hour reminder ("no reminder need").
PLAN_PREFIX = 'plan:'
PLANNED_WARS = ('2027-01-15', '2027-01-29', '2027-02-12', '2027-02-19', '2027-02-26')
PLANNED_JUMPS = ('2027-01-05', '2027-01-09', '2027-01-20', '2027-01-24')   # from 18:00 TCT, 24h
# Torn's own events from the same newsletter, listed now instead of 14 days ahead.
LISTED_EARLY = {'torn:Awareness Week:2027', 'torn:Weekend Road Trip:2027', "torn:Valentine's Day:2027"}


def planned(now, war_starts=()):
    """
    The newsletter's wars and happy jumps. A planned war is a placeholder: it
    goes once Torn has a real war for that weekend (the normal war event takes
    over), or once its own start passes, because a started event with "war" in
    its name switches the enemy and chain alerts on.
    """
    out = {}
    for d in PLANNED_WARS:
        start = datetime.fromisoformat(f'{d}T12:00+00:00')
        real = any(start - timedelta(days=2) <= datetime.fromtimestamp(s, timezone.utc)
                   <= start + timedelta(days=3) for s in war_starts)
        if real or start <= now:
            continue
        out[f'{PLAN_PREFIX}war:{d}'] = {
            'name': '⚔️ Ranked war (exact time to come)',
            'start': int(start.timestamp()),
            'end': int((start + timedelta(days=2, hours=12)).timestamp()),
            'description': ('Planned war weekend from the faction newsletter. The real start '
                            'time replaces this once Torn has matched us.'),
        }
    for d in PLANNED_JUMPS:
        start = datetime.fromisoformat(f'{d}T18:00+00:00')
        end = start + timedelta(hours=24)
        if end <= now:
            continue
        out[f'{PLAN_PREFIX}jump:{d}'] = {
            'name': '💊 Happy Jump boost (24h)',
            'start': int(start.timestamp()),
            'end': int(end.timestamp()),
            'description': ('Faction Happy Jump boost for 24 hours from 18:00 TCT. '
                            'Mostly worth it for a stat below 1m.'),
        }
    return out


def quiet_event_ids(state_file=None):
    """Discord ids of the newsletter's own events, which get no reminder."""
    state = load_json(state_file or STATE_FILE, default={}) or {}
    return {str(v.get('id')) for k, v in state.items() if k.startswith(PLAN_PREFIX)}


def resolve_date(year, month, day):
    """
    Delegates to the reminders module so there is exactly one answer to
    "when is this event". Two copies of this rule would eventually disagree,
    and then the Events tab and the reminder would name different days for
    the same thing.
    """
    from features.event_reminders import resolve_calendar_date
    return resolve_calendar_date(year, month, day)


def torn_event_window(name, month, day, now):
    """(start, end) for this year's occurrence, or next year's if passed."""
    d = resolve_date(now.year, month, day)
    # Black Friday & co. start at a fixed hour for everyone (torn_events.FIXED_START_HOURS).
    from features.torn_events import fixed_hour
    hour = fixed_hour(name) if fixed_hour(name) is not None else TORN_EVENT_START_HOUR
    start = datetime(d.year, d.month, d.day, hour, 0, tzinfo=timezone.utc)
    days = TORN_EVENT_DAYS.get(name, DEFAULT_TORN_EVENT_DAYS)
    if start + timedelta(days=days) < now:
        d = resolve_date(now.year + 1, month, day)
        start = datetime(d.year, d.month, d.day, hour, 0, tzinfo=timezone.utc)
    return start, start + timedelta(days=days)


def desired(now, calendar_events, chain_event=None, upcoming_war=None,
            horizon_days=HORIZON_DAYS, war_starts=()):
    """
    What the Events tab should contain. Pure, so the whole decision is
    testable without Discord.

    Returns {key: {'name', 'start', 'end', 'description'}} with epoch
    seconds. Keys are stable across runs so the same event is recognised
    rather than recreated: recreating would drop everybody's Interested mark
    every time the bot restarted.
    """
    out = planned(now, war_starts)
    horizon = now + timedelta(days=horizon_days)

    for name, month, day in (calendar_events or []):
        start, end = torn_event_window(name, month, day, now)
        # No "already finished" check here on purpose: torn_event_window
        # rolls an occurrence that has ended forward to next year under
        # exactly that condition, so the window it returns always ends in the
        # future. A second check would be dead code pretending to be a guard.
        key = f'torn:{name}:{start.year}'
        if start > horizon and key not in LISTED_EARLY:
            continue
        from features.torn_events import fixed_hour
        label = name.format(year=start.year)
        out[key] = {
            'name': f'\U0001f3ae {label}',
            'start': int(start.timestamp()),
            'end': int(end.timestamp()),
            'description': (
                'Torn event, 12:00 TCT for everyone.'
                if fixed_hour(name) is not None else
                'Torn event. Start and end are approximate: Torn lets each '
                'player choose their own start between 10:00 and 16:00 TCT, '
                'so check the Torn calendar for yours.'),
        }

    if chain_event and chain_event.get('status') in ('running', 'scheduled'):
        start = int(chain_event['start'])
        if start <= int(horizon.timestamp()):
            mn = chain_event.get('minimum')
            target = chain_event.get('target')
            desc = (f"Minimum {mn} chain hits each for the whole window. "
                    f"Type /chain and pick Event to see your own total.")
            if target:
                desc += f" Faction goal: a chain of {target}."
            out[f"chain:{chain_event['id']}"] = {
                'name': f"⛓️ {chain_event['name']}",
                'start': start,
                'end': int(chain_event['end']),
                'description': desc,
            }

    if upcoming_war and upcoming_war.get('start'):
        start = int(upcoming_war['start'])
        if start <= int(horizon.timestamp()):
            # Wars have no published end, so the tab shows a 24 hour block
            # rather than claiming to know when it finishes.
            out[f"war:{upcoming_war['war_id']}"] = {
                'name': '⚔️ Ranked war',
                'start': start,
                'end': start + 86400,
                'description': ('Ranked war starts. Answer the availability '
                                'poll before it closes, 24 hours ahead.'),
            }

    return out


def channel_for(key):
    """Where a newly created event gets announced, by key prefix."""
    if key.startswith('chain:'):
        return CHAINING_CHANNEL_ID
    if key.startswith('war:'):
        return WAR_CHANNEL_ID
    return GENERAL_CHANNEL_ID


def changed(existing, want):
    """Does a tracked event need editing? Compared on what we set."""
    return (existing.get('name') != want['name']
            or int(existing.get('start', 0)) != int(want['start'])
            or int(existing.get('end', 0)) != int(want['end'])
            or existing.get('description') != want['description'])


async def sync(bot, guild, chain_event_manager=None, war_tracker=None,
               state_file=STATE_FILE):
    """
    Reconcile the Events tab with what should be on it.

    Returns a small summary dict, or None when it could not run. Each source
    is wrapped on its own: a war lookup failing must not stop Torn's annual
    events from appearing.
    """
    if not guild:
        return None

    from features.event_reminders import CALENDAR_EVENTS
    now = datetime.now(timezone.utc)

    chain_event = None
    if chain_event_manager:
        try:
            chain_event = (chain_event_manager.active()
                           or chain_event_manager.pending())
        except Exception as e:
            logger.error(f'Calendar sync: chain event lookup failed: {e}')

    war = None
    war_starts = []
    if war_tracker:
        try:
            war = await war_tracker.get_upcoming_war()
            latest = await war_tracker.get_latest_war()
            war_starts = [s for s in ((war or {}).get('start'),
                                      ((latest or {}).get('data') or {}).get('war', {}).get('start')) if s]
        except Exception as e:
            logger.error(f'Calendar sync: upcoming war lookup failed: {e}')

    from features.torn_events import effective_calendar_events
    want = desired(now, effective_calendar_events(now.timestamp()), chain_event, war,
                   war_starts=war_starts)
    state = load_json(state_file, default={}) or {}

    try:
        live = {str(e.id): e for e in await guild.fetch_scheduled_events()}
    except Exception as e:
        logger.error(f'Calendar sync: could not read scheduled events: {e}')
        return None

    import discord
    created = updated = removed = 0
    new_state = {}

    for key, w in want.items():
        tracked = state.get(key)
        event = live.get(str(tracked.get('id'))) if tracked else None
        if event is None:
            try:
                event = await guild.create_scheduled_event(
                    name=w['name'][:100],
                    description=w['description'][:1000],
                    start_time=datetime.fromtimestamp(w['start'], timezone.utc),
                    end_time=datetime.fromtimestamp(w['end'], timezone.utc),
                    entity_type=discord.EntityType.external,
                    location='Torn',
                    privacy_level=discord.PrivacyLevel.guild_only,
                    reason='Faction calendar')
                created += 1
                # Say it once, with the link. Creating an event is otherwise
                # completely silent, and the 35 hour reminder only fires in a
                # 33 to 37 hour window, so anything set up the night before
                # would never be announced at all.
                try:
                    quiet = key.startswith(PLAN_PREFIX) or key in LISTED_EARLY
                    ch = None if quiet else bot.get_channel(channel_for(key))
                    if ch:
                        link = (f'https://discord.com/events/'
                                f'{guild.id}/{event.id}')
                        # Our event names already start with an emoji
                        # (🎮 ⛓️ ⚔️); a 📅 in front read as two icons.
                        icon = '' if not w['name'][:1].isalnum() else '\U0001f4c5 '
                        await ch.send(
                            f"{icon}**{w['name']}** is on the calendar."
                            + '\n' + link + '\n'
                            + '-# Click **Interested** and Discord will '
                              'remind you when it starts.')
                except Exception as e:
                    logger.error(f'Calendar sync: created but could not '
                                 f'announce "{w["name"]}": {e}')
            except Exception as e:
                logger.error(f'Calendar sync: could not create "{w["name"]}": {e}')
                continue
        elif changed(tracked, w):
            try:
                fields = dict(name=w['name'][:100], description=w['description'][:1000],
                              start_time=datetime.fromtimestamp(w['start'], timezone.utc),
                              end_time=datetime.fromtimestamp(w['end'], timezone.utc))
                # Discord refuses a new start on an event that has already
                # started (400 "Invalid Form Body", Black Friday 27/11/2026,
                # retried every sync): fix the rest, leave the start alone.
                if getattr(event, 'status', None) == discord.EventStatus.active:
                    fields.pop('start_time')
                await event.edit(**fields, reason='Faction calendar')
                updated += 1
            except Exception as e:
                logger.error(f'Calendar sync: could not edit "{w["name"]}": {e}')
                # Keep what is really on Discord, so the next sync tries
                # again (saving the wanted times here hid a failed edit).
                new_state[key] = tracked
                continue
        new_state[key] = {'id': str(event.id), 'name': w['name'],
                          'start': w['start'], 'end': w['end'],
                          'description': w['description']}

    # Anything we created that is no longer wanted, such as a cancelled chain
    # event. Only ever our own keys; a human's event is never touched.
    for key, tracked in state.items():
        if key in want:
            continue
        event = live.get(str(tracked.get('id')))
        if event is None:
            continue
        try:
            await event.delete(reason='Faction calendar: no longer scheduled')
            removed += 1
        except Exception as e:
            logger.error(f'Calendar sync: could not remove "{key}": {e}')
            new_state[key] = tracked

    if new_state != state:
        save_json(state_file, new_state)
    if created or updated or removed:
        logger.info(f'Calendar sync: {created} created, {updated} updated, '
                    f'{removed} removed')
    return {'created': created, 'updated': updated, 'removed': removed,
            'tracked': len(new_state)}

def event_link(guild_id, key, state_file=STATE_FILE):
    """
    The Discord event URL for one of our keys, or None.

    Posting this raw URL is what makes Discord render the event card with
    its Interested button, which is the only way a member gets their own
    reminder without the bot pinging everybody.
    """
    if not guild_id:
        return None
    state = load_json(state_file, default={}) or {}
    tracked = state.get(key)
    if not tracked or not tracked.get('id'):
        return None
    return f"https://discord.com/events/{guild_id}/{tracked['id']}"
