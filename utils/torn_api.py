"""
Torn API integration
Handles all API calls to Torn.com
"""

import aiohttp
import asyncio
import html
import re
from datetime import datetime, timezone
import time
from collections import deque
from config import (
    TORN_API_KEY,
    TORN_PERSONAL_API_KEY,
    TORN_FACTION_ID,
    TORN_API_CACHE_SECONDS,
    TORN_API_MAX_REQUESTS_PER_MINUTE,
)

import logging

logger = logging.getLogger(__name__)
# API cache to prevent rate limiting
# Format: {cache_key: {'data': data, 'timestamp': timestamp}}
api_cache = {}

# Separate FFScouter cache - keyed by sorted target ID list
# Format: {cache_key: {'data': data, 'timestamp': timestamp}}
_ffscouter_cache = {}
FFSCOUTER_CACHE_SECONDS = 900  # 15 minutes - estimates don't change fast

# How recent a v1 (legacy OC1) crime record must be for the fallback to be
# treated as live data. An OC2 faction's v1 feed keeps returning 200 with
# long-frozen history, which would otherwise masquerade as "no one is in a
# crime right now". See fetch_faction_crimes.
V1_CRIMES_MAX_AGE_SECONDS = 14 * 86400

# Torn API base URL
TORN_API_BASE = "https://api.torn.com"

# Reusable aiohttp session (created on first request)
_session = None

# Rolling-window rate limiter for Torn API
_rate_window = deque()
_rate_lock = asyncio.Lock()

# Backoff after Torn refuses us outright (HTTP 403/429, or API errors 5 "too
# many requests", 8 "IP block", 9 "API disabled"). On 27/10/2026 Torn answered
# 403 for an hour and every loop kept retrying ~13 times a minute, which is the
# behaviour most likely to extend a block. While the pause runs, requests fail
# fast as None (the normal "could not fetch" answer) without touching Torn.
BLOCK_ERROR_CODES = {5, 8, 9}
BACKOFF_FIRST_SECONDS = 60
BACKOFF_MAX_SECONDS = 600
_blocked_until = 0.0
_backoff_seconds = 0

# Network circuit breaker (10/12/2026, Pat's approved idea 4). When the Mac's
# internet or Torn itself stops answering, every call waits the full 10 s
# timeout: on 07/12 22:14-22:22 that was ~60 TimeoutErrors in 8 minutes from
# every loop at once. After NET_TRIP_AFTER timeouts/network errors in a row,
# Torn calls fail fast as None for a short pause that doubles each time it
# trips again (30 s, 60 s, 120 s at most). Any good answer closes it again.
# Kept short on purpose: unlike a refusal, nothing bad happens if we try.
NET_TRIP_AFTER = 3
NET_PAUSE_FIRST_SECONDS = 30
NET_PAUSE_MAX_SECONDS = 120
_net_fails_in_a_row = 0
_net_pause_seconds = 0
_net_paused_until = 0.0

# When Torn last answered with usable data. The health page shows its age, so
# an hour of failed calls is visible from outside instead of reading "healthy".
last_success_at = None
# When a Torn call last came back with nothing usable (refused, paused, timed
# out, error payload). Paired with last_success_at so a command that got None
# can tell "Torn didn't answer" apart from "there is genuinely nothing".
last_failure_at = None


def _note_blocked(reason):
    """Start (or double) the pause after Torn refuses a request."""
    global _blocked_until, _backoff_seconds
    # Already paused: this refusal is from a call that was in flight when the
    # pause started (28/11/2026: three loops hit error 5 in the same second
    # and the pause jumped 60 -> 120 -> 240s at once). One burst, one step.
    if time.time() < _blocked_until:
        return
    _backoff_seconds = min(BACKOFF_MAX_SECONDS,
                           _backoff_seconds * 2 if _backoff_seconds else BACKOFF_FIRST_SECONDS)
    _blocked_until = time.time() + _backoff_seconds
    logger.error(f'Torn API refused us ({reason}); pausing all Torn calls for '
                 f'{_backoff_seconds}s')


def _note_failure():
    """Remember that a call just failed (see torn_unreachable_since)."""
    global last_failure_at
    last_failure_at = time.time()


def _note_network_failure():
    """A timeout or network error (Torn didn't answer at all). Trips the
    network breaker after NET_TRIP_AFTER in a row."""
    global _net_fails_in_a_row, _net_pause_seconds, _net_paused_until
    _note_failure()
    if time.time() < _net_paused_until:      # a call that was in flight when it tripped
        return
    _net_fails_in_a_row += 1
    if _net_fails_in_a_row >= NET_TRIP_AFTER:
        _net_pause_seconds = min(NET_PAUSE_MAX_SECONDS,
                                 _net_pause_seconds * 2 if _net_pause_seconds else NET_PAUSE_FIRST_SECONDS)
        _net_paused_until = time.time() + _net_pause_seconds
        _net_fails_in_a_row = 0
        logger.warning(f'Torn API not answering ({NET_TRIP_AFTER} timeouts/network errors in a row); '
                       f'skipping Torn calls for {_net_pause_seconds}s')


def torn_unreachable_since(t0):
    """True when a Torn call failed at or after t0 and nothing has succeeded
    since. Commands use it after a None: their helpers return None for both
    "no chain/war" and "Torn down", and saying "No Active War" while Torn is
    down is the confident wrong answer the None-vs-empty rule forbids."""
    if last_failure_at is None or last_failure_at < t0:
        return False
    return last_success_at is None or last_success_at < last_failure_at


def _note_success():
    """A good answer ends any pause and resets the backoff."""
    global _backoff_seconds, last_success_at, _net_fails_in_a_row, _net_pause_seconds
    _backoff_seconds = 0
    _net_fails_in_a_row = 0
    _net_pause_seconds = 0
    last_success_at = time.time()


def _describe(endpoint, params):
    """Which request this was, for the log. Never includes the API key."""
    shown = {k: v for k, v in (params or {}).items() if k != 'key'}
    return f'{endpoint} {shown}' if shown else endpoint


# Matches "key=<value>" in a URL so it can be blanked out before logging.
_KEY_IN_URL = re.compile(r'(key=)[^&\s\'")]+')


def _redact(err):
    """
    The error, as text that is safe to log. aiohttp errors such as
    ContentTypeError (Torn or FFScouter answering 200 with an HTML page)
    carry the full request URL, and our API keys ride in that URL as
    ?key=..., so a plain {e!r} would write the key into bot.log.
    """
    return _KEY_IN_URL.sub(r'\1***', repr(err))


def _unescape(value):
    """
    Torn HTML-escapes text in its JSON: a faction called "The Devil's Rejects"
    arrives as "The Devil&#039;s Rejects", and that showed up raw on a chat
    card (08/11/2026). Decoded once here, for every Torn answer, so no
    feature has to remember to. Strings without entities come back unchanged.
    """
    if isinstance(value, str):
        return html.unescape(value) if '&' in value else value
    if isinstance(value, dict):
        return {k: _unescape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unescape(v) for v in value]
    return value


async def _get_session():
    """Get or create a reusable aiohttp session"""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    return _session


async def close_session():
    """Close the shared aiohttp session (called on bot shutdown)"""
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
        _session = None


async def _wait_rate_limit():
    """
    Block until a Torn API request slot is available within the configured
    per-minute budget. Uses a rolling 60s window.
    """
    if TORN_API_MAX_REQUESTS_PER_MINUTE <= 0:
        return
    async with _rate_lock:
        now = time.monotonic()
        # Drop entries older than 60s
        while _rate_window and now - _rate_window[0] >= 60:
            _rate_window.popleft()
        if len(_rate_window) >= TORN_API_MAX_REQUESTS_PER_MINUTE:
            sleep_for = 60 - (now - _rate_window[0])
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
            now = time.monotonic()
            while _rate_window and now - _rate_window[0] >= 60:
                _rate_window.popleft()
        _rate_window.append(now)


def _prune_cache():
    """Remove expired entries from API cache"""
    now = time.time()
    expired = [k for k, v in api_cache.items() if now - v['timestamp'] >= TORN_API_CACHE_SECONDS]
    for k in expired:
        del api_cache[k]


async def _make_api_request(endpoint, params=None, use_personal_key=False, cache_seconds=None):
    """
    Internal function to make API requests with caching and error handling

    Args:
        endpoint: API endpoint (e.g., 'faction', 'user')
        params: Dict of query parameters
        use_personal_key: If True, use TORN_PERSONAL_API_KEY instead of faction key
        cache_seconds: Override cache TTL for this request (0 = bypass cache).
                       None uses the global TORN_API_CACHE_SECONDS.

    Returns:
        Dict with API response or None if error
    """
    # A copy, so adding the key below never changes the caller's own dict
    # (a reused dict would otherwise carry the key into the next cache key).
    params = dict(params or {})

    # Create cache key before adding API key (avoid key in logs/cache strings)
    key_type = 'personal' if use_personal_key else 'faction'
    cache_key = f"{endpoint}_{key_type}_{str(params)}"

    # Add API key to params (use personal key for user lookups if configured)
    if use_personal_key:
        if TORN_PERSONAL_API_KEY:
            params['key'] = TORN_PERSONAL_API_KEY
        else:
            logger.warning(f'TORN_PERSONAL_API_KEY not set, falling back to faction key for {endpoint}')
            params['key'] = TORN_API_KEY
    else:
        params['key'] = TORN_API_KEY

    # Check cache
    ttl = TORN_API_CACHE_SECONDS if cache_seconds is None else cache_seconds
    if ttl > 0 and cache_key in api_cache:
        cached = api_cache[cache_key]
        age = time.time() - cached['timestamp']
        if age < ttl:
            # DEBUG, not INFO: this fires several times a minute and was
            # 496 of the 500 lines Railway retains, so a real failure was
            # pushed out of the log before anyone could read it.
            logger.debug(f'Using cached data for {endpoint} (age: {age:.1f}s)')
            return cached['data']

    # Periodically prune expired cache entries
    if len(api_cache) > 50:
        _prune_cache()

    # Make API request
    url = f"{TORN_API_BASE}/{endpoint}"
    what = _describe(endpoint, params)

    # Inside a backoff pause: fail fast, quietly (one line was logged when the
    # pause started; logging every skipped call is the spam this replaces).
    if time.time() < _blocked_until or time.time() < _net_paused_until:
        logger.debug(f'Torn API paused, skipping {what}')
        _note_failure()
        return None

    try:
        await _wait_rate_limit()
        session = await _get_session()
        async with session.get(url, params=params) as response:
            if response.status != 200:
                logger.error(f'Torn API error: HTTP {response.status} on {what}')
                if response.status in (403, 429):
                    _note_blocked(f'HTTP {response.status}')
                _note_failure()
                return None

            data = _unescape(await response.json())

            # Check for API errors
            if 'error' in data:
                error_code = data['error'].get('code', 'unknown')
                error_msg = data['error'].get('error', 'Unknown error')
                logger.error(f'Torn API error {error_code}: {error_msg} on {what}')
                if error_code in BLOCK_ERROR_CODES:
                    _note_blocked(f'error {error_code}')
                _note_failure()
                return None

            _note_success()

            # Cache the response
            api_cache[cache_key] = {
                'data': data,
                'timestamp': time.time()
            }

            return data

    except aiohttp.ClientError as e:
        logger.error(f'Network error accessing Torn API on {what}: {_redact(e)}')
        _note_network_failure()
        return None
    except asyncio.TimeoutError as e:
        # The 10 s session timeout (aiohttp raises asyncio.TimeoutError, not a ClientError)
        logger.error(f'Torn API timed out on {what}: {_redact(e)}')
        _note_network_failure()
        return None
    except Exception as e:
        # repr, not str: a timeout's str() is empty, which is why five of
        # these were logged as "Unexpected error with Torn API: " and nothing.
        logger.error(f'Unexpected error with Torn API on {what}: {_redact(e)}')
        _note_failure()
        return None


async def fetch_faction_members():
    """
    Fetch faction member data including last action timestamps

    Returns:
        Dict of {torn_id: member_data} or None if error
        member_data includes: name, level, last_action, status, etc.
    """
    data = await _make_api_request(
        f'faction/{TORN_FACTION_ID}',
        {'selections': 'basic'}
    )

    if not data:
        return None

    members = data.get('members', {})
    logger.info(f'Fetched data for {len(members)} faction members from Torn API')
    if first_seen_source is not None:
        try:
            members = cap_days_in_faction(members, getattr(first_seen_source, 'profiles', None) or {},
                                          datetime.now(timezone.utc).date())
        except Exception as e:   # a bad profile file must never cost the roster itself
            logger.error(f'Could not check days_in_faction against first-seen dates: {e}')
    return members


# Set by bot.py to the ActivityProfileManager: it records the day the bot
# first saw each member on the roster.
first_seen_source = None


def cap_days_in_faction(members, profiles, today):
    """
    Torn's days_in_faction, capped at how long the bot has actually watched
    them on the roster. Pure, so it is testable.

    13/11/2026: yoang joined on 12/11 and Torn said 56 days. The OC check
    took that at face value and asked management to strike him for "never
    joined an OC, eligible for 52 days" on his first day, and his 14-day
    trial was skipped as long over. Every feature reads this one roster, so
    the number is fixed here once.

    Only members the bot saw ARRIVE are capped (first seen after tracking
    began). Members already there on day one were first seen that day too,
    which says nothing about when they joined. A rejoin keeps the old first
    seen date, but Torn resets its count then, so the smaller number still
    wins. Returns copies; the cached Torn response is never changed.
    """
    dates = [p.get('first_seen') for p in (profiles or {}).values() if p.get('first_seen')]
    if not dates:
        return members
    tracking_start = min(dates)
    out = {}
    for tid, m in (members or {}).items():
        first = ((profiles or {}).get(str(tid)) or {}).get('first_seen')
        torn_days = m.get('days_in_faction') if isinstance(m, dict) else None
        if first and first > tracking_start and isinstance(torn_days, int):
            try:
                seen_days = (today - datetime.strptime(first, '%Y-%m-%d').date()).days
            except ValueError:
                seen_days = None
            if seen_days is not None and 0 <= seen_days < torn_days:
                m = dict(m, days_in_faction=seen_days)
        out[tid] = m
    return out


async def fetch_faction_data(selections='basic', cache_seconds=None):
    """
    Fetch general faction data from Torn API

    Args:
        selections: Comma-separated API selections (basic, chainreport, wars, etc.)
        cache_seconds: Override cache TTL (0 = always fetch fresh). The chain
                       dying re-check needs this: a 30s-old answer is useless
                       when the whole question is "did anyone hit in the
                       last 30 seconds".

    Returns:
        Dict with faction data or None if error
    """
    data = await _make_api_request(
        f'faction/{TORN_FACTION_ID}',
        {'selections': selections},
        cache_seconds=cache_seconds
    )

    return data


async def fetch_faction_data_v2(selections='wars', path_id=None):
    """
    Fetch faction data from Torn API v2 endpoint.
    Some selections (like 'wars') are only available in v2.

    Args:
        selections: Comma-separated API selections
        path_id: Overrides the id in the URL path. Defaults to our faction.
                 Not every v2 selection keys off a faction id -
                 `rankedwarreport` keys off a WAR id, and passing a faction id
                 there silently returns a different faction's war rather than
                 erroring. Callers must pass the id that selection expects.

    Returns:
        Dict with faction data or None if error
    """
    data = await _make_api_request(
        f'v2/faction/{path_id or TORN_FACTION_ID}',
        {'selections': selections}
    )

    return data




async def verify_api_key():
    """
    Verify that the Torn API key is valid

    Returns:
        True if valid, False if invalid
    """
    data = await _make_api_request(f'faction/{TORN_FACTION_ID}', {'selections': 'basic'})
    return data is not None



async def fetch_faction_attacks(from_ts=None, to_ts=None, sort=None):
    """
    Fetch faction attacks with optional time range and sort order.
    Used for paginating through large numbers of attacks.

    Args:
        from_ts: Unix timestamp to start from (inclusive)
        to_ts: Unix timestamp to end at (inclusive)
        sort: Sort order - 'asc' or 'desc' (default API behavior is desc)

    Returns:
        Dict of {attack_id: attack_data}, or None if the API could not be
        reached. The None/empty distinction matters more here than almost
        anywhere else: the only caller pages through this, and it stops when a
        page comes back empty. Returning {} on failure made one transient 504
        mid-pagination look like "end of attacks", silently truncating a war's
        history - which then got archived permanently.
    """
    params = {'selections': 'attacks'}
    if from_ts is not None:
        params['from'] = int(from_ts)
    if to_ts is not None:
        params['to'] = int(to_ts)
    if sort is not None:
        params['sort'] = sort

    data = await _make_api_request(
        f'faction/{TORN_FACTION_ID}',
        params
    )

    if data is None:
        return None

    attacks = data.get('attacks')
    if isinstance(attacks, dict):
        return attacks  # populated, or {} which Torn really does send for none
    if isinstance(attacks, list) and not attacks:
        return {}  # PHP-style empty collection, if Torn ever sends one
    # Anything else is a shape change, and the paginator stops on an empty
    # page - so degrading to {} here would truncate the war log silently, the
    # same failure as an outage arriving through a different door. Torn has
    # already turned dicts into lists once (rankedwarreport), so this is a
    # migration away from happening, not a hypothetical.
    logger.error('Torn attacks field is %s, not a dict - response shape changed; '
                 'reporting unreadable rather than "no attacks"',
                 type(attacks).__name__)
    return None


async def fetch_any_faction_data(faction_id, selections='basic', use_personal_key=True,
                                 cache_seconds=None):
    """
    Fetch data for any faction (not just the bot's own faction).
    Uses the shared session, caching, and rate-limit handling.

    Args:
        faction_id: Torn faction ID to query
        selections: API selections (e.g. 'basic', 'basic,rankedwars')
        use_personal_key: If True, use personal API key (default True)
        cache_seconds: Override cache TTL (0 = always fetch fresh, for fast polling)

    Returns:
        Dict with faction data or None if error
    """
    data = await _make_api_request(
        f'faction/{faction_id}',
        {'selections': selections},
        use_personal_key=use_personal_key,
        cache_seconds=cache_seconds
    )
    return data


async def fetch_player_data(torn_id, selections='profile', use_personal_key=True,
                            cache_seconds=None):
    """
    Fetch player data for any Torn player (for verification, stakeout, etc.)

    Args:
        torn_id: Torn user ID
        selections: API selections (default 'profile', can use 'profile,travel' etc.)
        use_personal_key: If True, use personal API key for user lookups (default True)
        cache_seconds: Override cache TTL (0 = always fetch fresh)

    Returns:
        Dict with player data or None if error
        Includes: player_id, name, level, faction info, last_action
    """
    data = await _make_api_request(
        f'user/{torn_id}',
        {'selections': selections},
        use_personal_key=use_personal_key,
        cache_seconds=cache_seconds
    )

    return data


async def fetch_user_discord(torn_id):
    """
    Fetch Torn's official Torn<->Discord account link for a player.

    Authoritative: the player establishes this link through Torn itself, so
    unlike a self-set Discord nickname it cannot be spoofed.

    Returns:
        Discord user ID as a string, '' if the player hasn't linked one, or
        None if Torn could not be asked. The difference matters: /register
        uses this as an anti-impersonation check, and reading an outage as
        "no link" let anyone register as someone else while the API was down.
    """
    data = await _make_api_request(f'user/{torn_id}', {'selections': 'discord'})
    if data is None:
        return None
    if not data:
        return ''
    return str((data.get('discord') or {}).get('discordID') or '')


async def fetch_user_messages():
    """
    Fetch the API key owner's last 100 personal messages (includes
    'Faction newsletter' type entries - title/sender/timestamp only, no body).

    Returns:
        Dict of {message_id: {timestamp, ID, name, type, title, seen, read}}
    """
    data = await _make_api_request('user', {'selections': 'messages'})
    if not data:
        return {}
    return data.get('messages', {})


async def fetch_faction_crimes():
    """
    Fetch and normalize faction organized crimes.

    v2 (OC2) is authoritative. The v1 fallback exists only for factions still
    on legacy OC1 and is accepted ONLY if it actually looks live - for an OC2
    faction, v1 keeps answering 200 with ancient OC1 records (measured: newest
    585 days old, zero in progress). Serving those as current would leave the
    "who is mid-crime" set empty and flag every participating member at once,
    which is the same failure as an outage but invisible, since the list comes
    back populated. Better to report None and skip the OC section.

    Returns:
        List of normalized crime dicts:
        - 'completed': bool
        - 'completion_ts': float (Unix timestamp, 0 if active)
        - 'participants': list of torn_id strings
        - 'open_slots': int, slots a member could actually JOIN right now
          (v2 only; -1 when the source cannot say, which is not the same as 0)
        - 'status': str, raw v2 status, '' when unknown
        - 'difficulty': int OC level, 0 when unknown (v2 only)

        The slot fields exist so callers can tell "did not join an OC" apart
        from "there was nothing to join". The faction rules only make the first
        one a strike.

        Or None if the API could not be reached at all. That is deliberately
        distinct from [] ("the API answered; there are no crimes"): callers
        must not read an outage as "nobody is currently in an OC", or every
        member mid-crime loses their in-progress protection at once.
    """
    normalized = []
    reached = False
    # Whether v2 answered in the shape we know how to read. An empty list is a
    # valid "no crimes right now"; a missing key or a different type is not, and
    # must not quietly degrade into "nobody is in a crime".
    v2_shape_ok = False

    # Try v2 first (Torn OC2 system - slots-based)
    data = await fetch_faction_data_v2('crimes')
    if data is not None:
        reached = True
        if isinstance(data.get('crimes'), list):
            v2_shape_ok = True
        else:
            logger.error('Torn v2 crimes field is %s, not a list - response shape changed; '
                         'treating as unusable rather than as "no crimes"',
                         type(data.get('crimes')).__name__)
    if data and isinstance(data.get('crimes'), list) and data['crimes']:
        for crime in data['crimes']:
            if not isinstance(crime, dict):
                continue
            executed_at = crime.get('executed_at')
            completed = executed_at is not None
            completion_ts = float(executed_at) if completed else 0.0
            # v2 uses 'slots', each with a nested 'user' object (or None if unfilled)
            slots = crime.get('slots', [])
            participants = [
                str(s['user']['id'])
                for s in (slots if isinstance(slots, list) else [])
                if isinstance(s, dict) and isinstance(s.get('user'), dict) and s['user'].get('id')
            ]
            # Slots a member could actually join. "Unfilled" is not the same
            # as "joinable": measured live, the faction had 16 empty slots on
            # Recruiting crimes and another 9 on EXPIRED ones that nobody can
            # ever join. Counting those 9 would keep the OC check running when
            # there was genuinely nothing to join.
            # Planning crimes are full and counting down, Successful/Failure
            # are done, Expired are dead. Only Recruiting accepts members.
            status = crime.get('status') or ''
            open_slots = 0
            if not completed and status == 'Recruiting':
                open_slots = sum(
                    1 for s in (slots if isinstance(slots, list) else [])
                    if isinstance(s, dict) and not s.get('user')
                )
            normalized.append({
                'completed': completed,
                'completion_ts': completion_ts,
                'participants': participants,
                'open_slots': open_slots,
                'status': status,
                'difficulty': crime.get('difficulty') or 0,
                # For the live "who is in an OC" answer (features/ask_live.py).
                'name': crime.get('name') or '',
                'ready_at': crime.get('ready_at') or 0,
                'open_total': sum(1 for s in (slots if isinstance(slots, list) else [])
                                  if isinstance(s, dict) and not s.get('user')),
                'slots_total': len(slots) if isinstance(slots, list) else 0,
            })
        if normalized:
            return normalized

    # Fall back to v1 (legacy OC1 system) - only trusted if it looks live
    v1_normalized = []
    data = await fetch_faction_data('crimes')
    if data:
        for crime_data in (data.get('crimes') or {}).values():
            if not isinstance(crime_data, dict):
                continue
            time_completed = crime_data.get('time_completed', 0)
            raw_parts = crime_data.get('participants', [])
            if isinstance(raw_parts, dict):
                raw_parts = [{k: v} for k, v in raw_parts.items()]
            participants = []
            for p in (raw_parts if isinstance(raw_parts, list) else []):
                if isinstance(p, dict):
                    participants.extend(str(tid) for tid in p.keys())
            v1_normalized.append({
                'completed': bool(time_completed),
                'completion_ts': float(time_completed) if time_completed else 0.0,
                'participants': participants,
                # v1 (OC1) has no slot model, so open slots are unknowable here.
                # -1 means unknown, which callers must not read as "none open".
                'open_slots': -1,
                'status': '',
                'difficulty': 0,
            })

    if v1_normalized:
        # Accept v1 only with evidence it reflects the present: an in-progress
        # crime, or a completion inside the staleness window. An OC2 faction's
        # v1 feed is frozen history and must never stand in for live data.
        newest = max((c['completion_ts'] for c in v1_normalized), default=0.0)
        has_in_progress = any(not c['completed'] for c in v1_normalized)
        if has_in_progress or (time.time() - newest) <= V1_CRIMES_MAX_AGE_SECONDS:
            return v1_normalized
        logger.error(
            'Ignoring v1 crimes fallback: newest record is %.0f days old with no crime in '
            'progress, so this is stale OC1 history, not live data. Reporting an outage '
            'instead of emptying the in-progress set.' % ((time.time() - newest) / 86400)
        )

    if not reached:
        logger.error('Torn crimes fetch failed on both v2 and v1 - returning None so callers '
                     'can tell an outage apart from "no active crimes"')
        return None

    if not v2_shape_ok:
        # v2 answered but not in a shape we could read, and v1 gave nothing
        # usable either. Returning [] here would read as "no one is in a crime".
        logger.error('No usable crimes data (v2 shape unreadable, no live v1 fallback) - '
                     'reporting an outage rather than an empty crime list')
        return None

    return normalized


async def fetch_ffscouter_stats(torn_ids: list) -> dict:
    """
    Fetch estimated battle stats for a list of Torn player IDs from FFScouter.

    Args:
        torn_ids: List of Torn player IDs (integers or strings). Max 205 per call.

    Returns:
        Dict of {torn_id_str: {'bs_estimate': int, 'bs_estimate_human': str,
                               'fair_fight': float, 'last_updated': int}}
        Empty dict if FFScouter key not configured or request fails.
    """
    from config import FFSCOUTER_API_KEY
    if not FFSCOUTER_API_KEY:
        logger.info('FFScouter: FFSCOUTER_API_KEY not set - skipping stat lookup')
        return {}

    if not torn_ids:
        return {}

    # Cap at 205 per request (API limit)
    capped_ids = torn_ids[:205]
    targets = ','.join(str(tid) for tid in capped_ids)

    # Check FFScouter cache (keyed by sorted target list)
    cache_key = ','.join(sorted(str(tid) for tid in capped_ids))
    cached = _ffscouter_cache.get(cache_key)
    if cached and time.time() - cached['timestamp'] < FFSCOUTER_CACHE_SECONDS:
        age = time.time() - cached['timestamp']
        logger.info(f'FFScouter: using cached data (age: {age:.1f}s, {len(cached["data"])} players)')
        return cached['data']

    try:
        session = await _get_session()
        url = 'https://ffscouter.com/api/v1/get-stats'
        params = {'key': FFSCOUTER_API_KEY, 'targets': targets}

        async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as response:
            if response.status != 200:
                logger.error(f'FFScouter API error: HTTP {response.status} '
                             f'({len(capped_ids)} players)')
                return {}

            data = await response.json()

            # Handle error responses
            if isinstance(data, dict) and 'error' in data:
                logger.error(f'FFScouter error: {data["error"]}')
                return {}

            # Normalise to {torn_id_str: player_obj}
            result = {}
            players = data if isinstance(data, list) else data.get('data', data.get('players', []))
            if isinstance(players, list):
                for p in players:
                    if not isinstance(p, dict):
                        continue
                    pid = str(p.get('player_id', ''))
                    if pid:
                        result[pid] = p
            elif isinstance(players, dict):
                for pid, p in players.items():
                    if isinstance(p, dict):
                        result[str(pid)] = p

            logger.info(f'FFScouter: fetched stats for {len(result)}/{len(torn_ids)} players')
            _ffscouter_cache[cache_key] = {'data': result, 'timestamp': time.time()}
            # Prune any cache entries older than 2x TTL
            cutoff = time.time() - (FFSCOUTER_CACHE_SECONDS * 2)
            for k in [k for k, v in _ffscouter_cache.items() if v['timestamp'] < cutoff]:
                del _ffscouter_cache[k]
            return result

    except Exception as e:
        logger.error(f'FFScouter request failed: {_redact(e)}')
        return {}
