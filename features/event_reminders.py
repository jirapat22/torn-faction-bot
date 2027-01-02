"""
Event Reminders Module
Posts 35-hour advance reminders for Discord scheduled events to appropriate channels.

Why 35 hours and not a round number: four Xanax at a 6 to 8 hour
cooldown each is about 32 hours, plus the last cooldown clearing before
the event starts. A reminder 24 hours out is already too late for
anybody to turn up on a full stack.

Event routing:
- "Happy Jump" events → GENERAL_CHANNEL_ID (punk-plaza)
- "Chain" events → CHAINING_CHANNEL_ID
- "War" events → WAR_CHANNEL_ID
- Other events → ANNOUNCEMENTS_CHANNEL_ID
- Torn calendar events (the 🎮 ones calendar_sync puts in the Events tab)
  → ANNOUNCEMENTS_CHANNEL_ID, twice: 35 hours out, and again when the
  event opens ("check your start time between 10:00 and 16:00 TCT").

Everything the bot posts in announcements pings the Ascended Punks role
(Pat, 13/11/2026), plus @everyone for MAJOR_EVENTS.
"""

import re
import discord
from datetime import datetime, date, timezone, timedelta
from utils.helpers import load_json, save_json, create_embed, when_tct
from utils.torn_api import fetch_user_messages
from features.event_ui import CreateEventPromptView
from config import (
    EMBED_COLOR_INFO,
    GENERAL_CHANNEL_ID,
    CHAINING_CHANNEL_ID,
    WAR_CHANNEL_ID,
    ANNOUNCEMENTS_CHANNEL_ID,
    EVENT_POSTING_CHANNEL_ID,
    GUILD_ID
)


import logging

logger = logging.getLogger(__name__)

# Torn's fixed/recurring annual events (not Discord Scheduled Events).
# (name, month, day) - day=None means "first Friday of month".
# Source: https://wiki.torn.com/wiki/Current_Events - update by hand if Torn changes dates.
# Sentinel for a date that has to be computed rather than looked up.
EASTER = 'easter'


def easter_sunday(year):
    """
    Gregorian Easter (Meeus/Jones/Butcher). Pure arithmetic, no table to go
    stale, correct for any year this bot will ever see.
    """
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ll = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ll) // 451
    month, day = divmod(h + ll - 7 * m + 114, 31)
    return date(year, month, day + 1)


def resolve_calendar_date(year, month, day):
    """
    One implementation of "when is this event", shared by the reminders and
    the Events tab so they can never disagree about a date.

    day=None is the first Friday of that month. day=EASTER is Easter Sunday.
    """
    if day == EASTER:
        return easter_sunday(year)
    if day is not None:
        return date(year, month, day)
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7)


CALENDAR_EVENTS = [
    ('Awareness Week', 1, 15),
    ('Weekend Road Trip', 1, 31),
    ("Valentine's Day", 2, 13),
    ('Employee Appreciation Day', 3, None),
    ("St Patrick's Day", 3, 16),
    ('420 Day', 4, 19),
    ('Museum Day', 5, 17),
    ('World Blood Donor Day', 6, 13),
    ('World Population Day', 7, 10),
    ('World Tiger Day', 7, 28),
    ('International Beer Day', 8, None),
    # Sep 5 to 18 from 2026 onward, per the wiki calendar. Was missing
    # entirely, and the faction's own event guide calls it a big four.
    ('Elimination', 9, 5),
    ('Tourism Day', 9, 26),
    ('CaffeineCon {year}', 10, 14),
    ('Trick or Treat', 10, 25),
    ('World Diabetes Day', 11, 13),
    ('Torn Anniversary', 11, 15),
    ('Black Friday', 11, 29),
    ('Slash Wednesday', 12, 10),
    ('Christmas Town', 12, 19),
    # Easter moves with the lunar calendar, so it cannot be a fixed day.
    # EASTER resolves it per year. It was missing entirely before this, which
    # meant one of the faction's own "big four" never got a reminder.
    ('Easter Egg Hunt', 4, EASTER),
]

# Pinged with @everyone. Wars and chain events are always pinged separately:
# both carry a strike, so missing one has a consequence. These are the Torn
# events worth interrupting people for.
MAJOR_EVENTS = {'Trick or Treat', 'Christmas Town', 'Easter Egg Hunt'}

# Events where turning up on a full energy bar actually pays, so the Xanax
# line is worth saying. Christmas Town is collecting and Easter is searching
# pages; neither is helped by energy, and telling people to stack for them
# would be noise that makes the line easier to ignore where it matters.
STACKING_EVENTS = {'Trick or Treat'}


TORN_EVENT_PREFIX = '\U0001f3ae '   # how calendar_sync names Torn events in the Events tab


def torn_event_name(event_name):
    """'🎮 Trick or Treat' -> 'Trick or Treat'; '' for any other event."""
    name = event_name or ''
    return name[len(TORN_EVENT_PREFIX):] if name.startswith(TORN_EVENT_PREFIX) else ''


# Torn opens most calendar events for a window and each player picks their own
# start inside it (features/calendar_sync.py TORN_EVENT_START_HOUR).
START_WINDOW = '10:00 and 16:00 TCT'
# A start post is only made this soon after the start: after a long outage,
# "it's on!" for something half over is noise.
START_POST_WITHIN_HOURS = 3


EVENTS_TAB_FILE = 'data/discord_events.json'


def events_tab_rows(events):
    """The Events tab as plain rows for the chat (scheduled or live only).
    Saved hourly by the reminder loop, so the AI can answer "what time is
    happy jump?" from what management actually scheduled; before this it said
    "not in the records" and once invented a channel to look in (audit
    28/11/2026)."""
    rows = []
    for e in events:
        status = getattr(getattr(e, 'status', None), 'name', str(getattr(e, 'status', '')))
        if status not in ('scheduled', 'active'):
            continue
        start, end = getattr(e, 'start_time', None), getattr(e, 'end_time', None)
        rows.append({'name': e.name, 'status': status,
                     'start': int(start.timestamp()) if start else None,
                     'end': int(end.timestamp()) if end else None})
    rows.sort(key=lambda r: r['start'] or 0)
    return rows


def save_events_tab(events, path=EVENTS_TAB_FILE):
    try:
        save_json(path, {'saved_at': int(datetime.now(timezone.utc).timestamp()),
                         'events': events_tab_rows(events)})
    except Exception as e:      # a snapshot for chat must never break reminders
        logger.warning(f'Event reminders: could not save the Events tab snapshot: {e!r}')


def members_role_id(path='data/verification_config.json'):
    """The Ascended Punks role (what /register gives), or None if unset."""
    rid = (load_json(path, default={}) or {}).get('verified_role_id')
    return int(rid) if rid else None


def announcement_ping(major, role_id):
    """(text, AllowedMentions) for a post in #announcements: the members
    role always, @everyone too for the big events. The allowed mentions are
    explicit so only what the text shows can ping."""
    bits = ([f'<@&{role_id}>'] if role_id else []) + (['@everyone'] if major else [])
    allowed = discord.AllowedMentions(everyone=bool(major),
                                      roles=[discord.Object(role_id)] if role_id else False,
                                      users=False)
    return ' '.join(bits), allowed


def torn_effect(title, path='data/torn_calendar.json'):
    """Torn's own one-line effect text for a calendar event, or ''."""
    saved = load_json(path, default={}) or {}
    for e in (saved.get('events') or []):
        if (e.get('title') or '').lower() == (title or '').lower():
            desc = (e.get('description') or '').strip()
            # Callers add their own full stop, so drop Torn's "!" too: the
            # Christmas Town post on 19/12/2026 ended "avoid traps!."
            return re.split(r'(?<=[.!])\s', desc)[0].rstrip('.!') if desc else ''
    return ''


def start_post_text(name, effect=''):
    """The "it's on" message for a Torn event. Pure, for tests."""
    from features.torn_events import fixed_hour
    out = (f"\U0001f3ae **{name}** has started!" if fixed_hour(name) is not None   # same time for everyone
           else f"\U0001f3ae **{name}** has started! Check your start time between {START_WINDOW}.")
    if effect:
        out += f"\n-# Torn: {effect}."
    return out


def _synced_torn_event(name, year, state_file=None):
    """True when calendar_sync has a Discord event for this Torn event."""
    from features import calendar_sync
    state = load_json(state_file or calendar_sync.STATE_FILE, default={}) or {}
    return any((state.get(f'torn:{name}:{y}') or {}).get('id') for y in (year - 1, year, year + 1))


def is_newsletter_reply(title):
    """True for a reply to a newsletter ("Re: ...", "RE:", "Fwd: ..."): Torn
    files those under the same 'Faction newsletter' type as the real one."""
    return bool(re.match(r'\s*(?:re|fwd?)\s*:', title or '', re.I))


class EventReminderManager:
    """Manages 35-hour advance event reminders"""

    def __init__(self, bot):
        self.bot = bot
        self.data_file = 'data/event_reminders.json'
        self.announced_events = set()  # Discord scheduled event IDs that have been announced
        self.announced_calendar = set()  # 'calendar:{name}:{year}' keys already announced
        self.announced_starts = set()  # Discord event IDs whose "has started" post went out
        self.last_newsletter_id = 0  # highest Faction Newsletter message ID seen (kept for the record only)
        # Newest newsletter SEND TIME already posted. Torn's message IDs are not
        # stable: GDawng's newsletter of 20/12/2026 was 293922081 when posted and
        # 293922082 after the next restart (Pat's "WE WON" one shifted the same
        # way), so the ID check posted it twice. The send time does not move.
        self.last_newsletter_ts = 0

    async def load_data(self):
        """Load announced event IDs from JSON"""
        data = load_json(self.data_file, default={'announced': [], 'announced_calendar': [], 'last_newsletter_id': 0})
        self.announced_events = set(data.get('announced', []))
        self.announced_calendar = set(data.get('announced_calendar', []))
        self.announced_starts = set(data.get('announced_starts', []))
        self.last_newsletter_id = data.get('last_newsletter_id', 0)
        self.last_newsletter_ts = data.get('last_newsletter_ts', 0)
        logger.info(f'Loaded {len(self.announced_events)} announced event IDs, '
                    f'{len(self.announced_calendar)} announced calendar events, '
                    f'last newsletter ID {self.last_newsletter_id}')

    async def save_data(self):
        """Save announced event IDs to JSON"""
        save_json(self.data_file, {
            'announced': list(self.announced_events),
            'announced_calendar': list(self.announced_calendar),
            'announced_starts': list(self.announced_starts),
            'last_newsletter_id': self.last_newsletter_id,
            'last_newsletter_ts': self.last_newsletter_ts,
        })

    def _resolve_calendar_date(self, year: int, month: int, day):
        """Delegates, so reminders and the Events tab share one rule."""
        return resolve_calendar_date(year, month, day)

    def _next_calendar_start(self, month: int, day, now: datetime) -> datetime:
        """This year's (or next year's, if already passed) noon-TCT start."""
        d = self._resolve_calendar_date(now.year, month, day)
        start = datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc)
        if start < now - timedelta(hours=48):
            d = self._resolve_calendar_date(now.year + 1, month, day)
            start = datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc)
        return start

    async def check_calendar_events(self):
        """Post a 35h advance reminder for Torn's fixed annual calendar events."""
        now = datetime.now(timezone.utc)

        # Torn's own calendar where it has this year's date; the hand-kept
        # list was stale for events that move (Black Friday, Slash Wednesday).
        from features.torn_events import effective_calendar_events
        for name, month, day in effective_calendar_events(now.timestamp()):
            start = self._next_calendar_start(month, day, now)
            hours_until = (start - now).total_seconds() / 3600
            key = f'calendar:{name}:{start.year}'

            if key in self.announced_calendar or not (33 <= hours_until <= 37):
                continue
            # The Events tab (features/calendar_sync.py) already holds this
            # event, and check_and_announce_events reminds people about it,
            # with the right window (players get it from the day before) and
            # an Interested button. This path then posted a SECOND reminder
            # two hours later with a start a day late (World Diabetes Day,
            # 11/11/2026). It now only runs when there is no such event.
            if _synced_torn_event(name, start.year):
                self.announced_calendar.add(key)
                await self.save_data()
                continue

            display_name = name.format(year=start.year)
            # The big ones interrupt people, in the channel where faction
            # wide notices already go. Everything else stays where it was.
            major = name in MAJOR_EVENTS
            channel = self.bot.get_channel(ANNOUNCEMENTS_CHANNEL_ID)
            if channel:
                embed = create_embed(
                    title='📅 Torn Event Reminder',
                    description=(
                        f"**{display_name}** starts {when_tct(start.timestamp())}.\n"
                        f"_Exact start may shift a few hours. Torn staggers some events per-player._"
                    ),
                    color=EMBED_COLOR_INFO
                )
                content, allowed = announcement_ping(major, members_role_id())
                if name in STACKING_EVENTS:
                    embed.add_field(
                        name='⏱️ Stack now',
                        value='Start stacking your Xanax so you go in full.',
                        inline=False)
                await channel.send(content=content or None, embed=embed, allowed_mentions=allowed)
                logger.info(f'Calendar event reminder posted for '
                            f'"{display_name}"{" (@everyone)" if major else ""}')
            else:
                logger.warning(f'Calendar event reminder: could not find channel (ID: {GENERAL_CHANNEL_ID})')

            self.announced_calendar.add(key)
            await self.save_data()

    async def check_newsletters(self):
        """
        Surface new in-game 'Faction Newsletter' mail to Discord. Torn's API
        only exposes title/sender/timestamp, not the body - members still
        need to check Torn mail for the actual details (dates, etc.).
        """
        messages = await fetch_user_messages()
        newsletters = {int(mid): m for mid, m in messages.items()
                       if m.get('type') == 'Faction newsletter'}
        if not newsletters:
            return

        def sent_at(mid):
            return int(newsletters[mid].get('timestamp') or 0)

        if self.last_newsletter_ts == 0:
            # First run (or first run after switching from IDs to send times):
            # baseline to the newest so nothing already posted goes out again.
            self.last_newsletter_ts = max(sent_at(mid) for mid in newsletters)
            self.last_newsletter_id = max(newsletters)
            await self.save_data()
            return

        # New = sent after the newest one already posted, oldest first.
        new_ids = sorted((mid for mid in newsletters if sent_at(mid) > self.last_newsletter_ts),
                         key=sent_at)
        if not new_ids:
            return

        for mid in new_ids:
            m = newsletters[mid]
            title = (m.get('title') or 'Faction Newsletter').strip()
            if is_newsletter_reply(title):
                # A member answering the newsletter ("Re: Faction Newsletter:
                # TERMED WAR vs Primeval", 04/12/2026) is not a new one: it
                # was posted as a second nudge right under the real one.
                logger.info(f'Newsletter reply skipped: "{title}"')
                continue
            sender = m.get('name', 'Unknown')
            channel = self.bot.get_channel(EVENT_POSTING_CHANNEL_ID)
            if channel:
                embed = create_embed(
                    title='📰 Faction Newsletter',
                    description=(
                        f"**{sender}** sent: **{title}**\n"
                        f"Sent <t:{m['timestamp']}:R>. Check your Torn mail for full details.\n\n"
                        f"If this schedules something, hit **Create Event** below "
                        f"(or use `/createevent`) so Discord reminds everyone."
                    ),
                    color=EMBED_COLOR_INFO
                )
                await channel.send(embed=embed, view=CreateEventPromptView())
                logger.info(f'Newsletter nudge posted: "{title}"')

        self.last_newsletter_ts = max(sent_at(mid) for mid in new_ids)
        self.last_newsletter_id = max(self.last_newsletter_id, max(new_ids))
        await self.save_data()

    def _get_channel_for_event(self, event_name: str) -> int:
        """
        Determine which channel to post the reminder based on event name.

        Returns channel ID based on event type keywords.
        """
        name_lower = event_name.lower()

        if 'happy' in name_lower or 'jump' in name_lower:
            return GENERAL_CHANNEL_ID  # punk-plaza
        elif 'chain' in name_lower:
            return CHAINING_CHANNEL_ID
        elif 'war' in name_lower:
            return WAR_CHANNEL_ID
        else:
            return ANNOUNCEMENTS_CHANNEL_ID

    def _get_reminder_message(self, event_name: str, start_ts: int) -> str:
        """
        Get the reminder message based on event type.

        Returns a motivational message for the event.
        """
        name_lower = event_name.lower()
        # Discord timestamps, not a typed "36.4 hours": the message stays in
        # the channel, and a frozen number read "starts in 36.4 hours" right
        # above "(in 2 hours)" by the time people looked (Pat, 13/11/2026).
        # <t:..:R> counts down live and <t:..:F> shows each reader's own time.
        head = f"**{event_name}** starts {when_tct(start_ts)}."
        if 'happy' in name_lower or 'jump' in name_lower:
            head += " Let's get stacking!!"
        elif 'chain' in name_lower:
            head += " Get ready to hit!"
        elif 'war' in name_lower:
            head += " Prepare for battle!"
        else:
            return head

        # Anything you turn up to with stacked energy gets the same line, and
        # this is WHY the window is 35 hours rather than a round 24 or 48:
        # four Xanax at a 6 to 8 hour cooldown each is about 32 hours, plus
        # the last cooldown clearing before the event. Reminding somebody 24
        # hours out is already too late to go in full.
        return (f"{head}\n\n⏱️ **Start stacking your Xanax now** "
                f"so you go in on a full bar.")

    async def check_and_announce_events(self):
        """
        Check all scheduled events and post reminders for those starting in ~35 hours.

        Called by background task.

        Returns:
            dict with 'checked' (total events), 'announced' (reminders posted this run),
            'upcoming' (list of (name, hours_until) for all scheduled events).
        """
        guild = self.bot.get_guild(GUILD_ID)
        if not guild:
            logger.warning(f'Event reminders: Could not find guild (ID: {GUILD_ID})')
            return {'checked': 0, 'announced': 0, 'upcoming': [],
                    'error': 'Could not find the Discord server.'}

        now = datetime.now(timezone.utc)

        # Get all scheduled events
        try:
            events = await guild.fetch_scheduled_events()
        except Exception as e:
            logger.error(f'Event reminders: Failed to fetch events: {e}')
            # 'error' so /test events can say so: it used to show "0 events,
            # none in window" in success colour when Discord didn't answer.
            return {'checked': 0, 'announced': 0, 'upcoming': [],
                    'error': "Discord didn't return the Events tab, so nothing was checked."}

        save_events_tab(events)

        from features.calendar_sync import quiet_event_ids
        quiet = quiet_event_ids()
        checked = 0
        announced = 0
        upcoming = []

        for event in events:
            await self._maybe_post_start(event, now)
            if event.status != discord.EventStatus.scheduled:
                continue

            time_until = event.start_time - now
            hours_until = time_until.total_seconds() / 3600
            checked += 1
            upcoming.append((event.name, hours_until))

            # Skip if already announced
            if event.id in self.announced_events or str(event.id) in quiet:
                continue

            # Check if within the announcement window (33-37 hours)
            if 33 <= hours_until <= 37:
                await self._announce_event(event, hours_until)
                self.announced_events.add(event.id)
                await self.save_data()
                announced += 1

        # Clean up old event IDs (events that no longer exist)
        await self._cleanup_old_events(events)

        return {'checked': checked, 'announced': announced, 'upcoming': upcoming}

    async def _announce_event(self, event: discord.ScheduledEvent, hours_until: float):
        """Post the reminder message for an event."""
        channel_id = self._get_channel_for_event(event.name)
        # A Torn calendar event the bot put in the Events tab carries what the
        # old calendar reminder had: the big ones go to announcements with
        # @everyone, the rest to general, and stacking events get the Xanax line.
        torn_name = torn_event_name(event.name)
        major = torn_name in MAJOR_EVENTS
        if torn_name:
            channel_id = ANNOUNCEMENTS_CHANNEL_ID
        channel = self.bot.get_channel(channel_id)

        if not channel:
            logger.warning(f'Event reminders: Could not find channel (ID: {channel_id}) for event "{event.name}"')
            return

        # Build the message. The 🎮 prefix is for the Events tab; in bold
        # text it rendered as a broken glyph.
        start_ts = int(event.start_time.timestamp())
        message = self._get_reminder_message(torn_name or event.name, start_ts)

        # Create embed
        embed = create_embed(
            title='⏰ Event Reminder',
            description=message,
            color=EMBED_COLOR_INFO
        )

        if torn_name in STACKING_EVENTS:
            embed.add_field(name='⏱️ Stack now',
                            value='Start stacking your Xanax so you go in full.', inline=False)

        # No Start Time or Details fields: the event card the link renders
        # right above already shows both, so the reminder said everything twice.

        # The raw event URL in the content is what makes Discord render the
        # event card with its Interested button. Without it the reminder is
        # just text, and a member who wants their own alert has to go and
        # find the event in a sidebar that only says "2 Events".
        link = f'https://discord.com/events/{event.guild_id}/{event.id}'
        try:
            ping, allowed = (announcement_ping(major, members_role_id())
                             if channel_id == ANNOUNCEMENTS_CHANNEL_ID else ('', None))
            await channel.send(
                content=(ping + '\n' if ping else '') + f'{link}\n-# Click **Interested** above and Discord '
                        f'will remind you itself.',
                allowed_mentions=allowed or discord.AllowedMentions.none(),
                embed=embed)
            logger.info(f'Event reminder posted for "{event.name}" in channel {channel_id}')
        except Exception as e:
            logger.error(f'Event reminders: Failed to post reminder for "{event.name}": {e}')

    async def _maybe_post_start(self, event, now):
        """
        "World Diabetes Day has started!" when a Torn event opens (Pat,
        13/11/2026). Only Torn calendar events: chain and war events already
        announce themselves. The loop is hourly, so this lands within an hour
        of the start, inside the window players pick their start from anyway.
        """
        name = torn_event_name(event.name)
        if not name or event.id in self.announced_starts:
            return
        if event.status not in (discord.EventStatus.scheduled, discord.EventStatus.active):
            return
        since = (now - event.start_time).total_seconds() / 3600
        if not (0 <= since <= START_POST_WITHIN_HOURS):
            return
        channel = self.bot.get_channel(ANNOUNCEMENTS_CHANNEL_ID)
        if not channel:
            logger.warning(f'Event start: announcements channel {ANNOUNCEMENTS_CHANNEL_ID} not found')
            return
        ping, allowed = announcement_ping(name in MAJOR_EVENTS, members_role_id())
        try:
            await channel.send(content=(ping + '\n' if ping else '') + start_post_text(name, torn_effect(name)),
                               allowed_mentions=allowed)
            logger.info(f'Event start posted for "{name}"')
        except Exception as e:
            logger.error(f'Event start: could not post for "{name}": {e}')
            return
        self.announced_starts.add(event.id)
        await self.save_data()

    async def _cleanup_old_events(self, current_events: list):
        """Remove event IDs that no longer exist in Discord."""
        current_ids = {event.id for event in current_events}
        old_ids = self.announced_events - current_ids

        old_starts = self.announced_starts - current_ids
        if old_starts:
            self.announced_starts -= old_starts
            await self.save_data()
        if old_ids:
            self.announced_events -= old_ids
            await self.save_data()
            logger.info(f'Event reminders: Cleaned up {len(old_ids)} old event IDs')
