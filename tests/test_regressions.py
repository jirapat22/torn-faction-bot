"""
Regression tests for logic that has failed silently before.

Both bugs guarded here produced no error - they just quietly did nothing,
which is why they survived so long. Keep these cheap and dependency-free.
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


# --- OC crimes parsing -------------------------------------------------------
# Torn's v2 faction/crimes uses executed_at + slots[].user.id. The original code
# looked for status == 'completed' and 'initiated_at', which never matched, so
# no completions were ever recorded and nobody was flagged for OC inactivity.

def _v2_crimes_payload():
    return {'crimes': [
        {   # concluded crime - has executed_at, participants under slots[].user.id
            'id': 1, 'name': 'Snow Blind', 'status': 'Successful',
            'executed_at': 1784005629, 'ready_at': 1784000000, 'planning_at': None,
            'slots': [
                {'position': 'Hustler', 'user': {'id': 3525640, 'outcome': 'Successful'}},
                {'position': 'Muscle', 'user': {'id': 3198618, 'outcome': 'Injured'}},
            ],
        },
        {   # still recruiting - no executed_at, empty slot
            'id': 2, 'name': 'Mob Mentality', 'status': 'Recruiting',
            'executed_at': None,
            'slots': [{'position': 'Looter', 'user': None}],
        },
    ]}


def test_oc_crimes_parse_completed_and_participants(monkeypatch):
    import utils.torn_api as api

    async def fake_v2(selections='crimes'):
        return _v2_crimes_payload()

    monkeypatch.setattr(api, 'fetch_faction_data_v2', fake_v2)
    result = asyncio.run(api.fetch_faction_crimes())

    done = [c for c in result if c['completed']]
    assert len(done) == 1, f'expected 1 completed crime, got {len(done)}'
    assert done[0]['completion_ts'] == 1784005629.0
    # participants must come from slots[].user.id, not the absent 'user_id'
    assert done[0]['participants'] == ['3525640', '3198618'], done[0]['participants']

    active = [c for c in result if not c['completed']]
    assert len(active) == 1
    assert active[0]['participants'] == []  # unfilled slot contributes nobody


# --- Unattended verification -------------------------------------------------
# A Discord nickname is user-set, so it is NOT proof of Torn account ownership.
# Only Torn's official Discord link may verify anyone unattended.

class _FakeMember:
    def __init__(self, mid):
        self.id = mid
        self.bot = False
        self.nick = None
        self.display_name = f'user{mid}'


class _FakeGuild:
    def __init__(self, member_ids):
        self._members = {m: _FakeMember(m) for m in member_ids}
        self.members = list(self._members.values())

    def get_member(self, mid):
        return self._members.get(mid)


def test_autoverify_only_accepts_torn_linked_accounts(monkeypatch, tmp_path):
    from features.verification import VerificationSystem
    import features.verification as vmod

    roster = {
        '111': {'name': 'LinkedGuy'},    # linked, and present in the server
        '222': {'name': 'UnlinkedGuy'},  # no Torn->Discord link at all
        '333': {'name': 'ElsewhereGuy'}, # linked, but not in this server
    }
    links = {'111': '900000000000000001', '222': '', '333': '900000000000000009'}

    async def fake_roster():
        return roster

    async def fake_link(tid):
        return links[str(tid)]

    monkeypatch.setattr('utils.torn_api.fetch_faction_members', fake_roster)
    monkeypatch.setattr('utils.torn_api.fetch_user_discord', fake_link)

    vs = VerificationSystem(bot=None)
    vs.verified_users_file = str(tmp_path / 'verified.json')
    vs.verified_users = {}
    vs.inactivity_tracker = None

    guild = _FakeGuild([900000000000000001])  # only the linked member is present
    result = asyncio.run(vs.autoverify_linked_members(guild))

    assert result['verified'] == 1, result
    assert '900000000000000001' in vs.verified_users
    assert vs.verified_users['900000000000000001']['torn_id'] == 111
    assert vs.verified_users['900000000000000001']['verified_by'] == 'torn-discord-link'
    # unlinked member must never be auto-verified
    assert result['unlinked'] == 1
    assert all(d['torn_id'] != 222 for d in vs.verified_users.values())
    # linked but absent from the server must not be verified either
    assert '900000000000000009' not in vs.verified_users


def test_bulksync_is_not_callable_unattended_with_nickname_trust():
    """bulksync matches on user-controlled nicknames, so it must stay manual.

    Guards against re-introducing an unattended caller: the daily cron must not
    reference it.
    """
    bot_src = (ROOT / 'bot.py').read_text(encoding='utf-8')
    assert 'bulksync_members' not in bot_src, (
        'bot.py must not call bulksync_members - nickname matching is not identity '
        'proof and must not run unattended'
    )


def test_dates_dont_let_made_up_numbers_through():
    """16/11/2026: the records said '16/11/2026', so an invented '16 hits' looked real. Dates now count
    as whole dates; a day written as '16th' or '16 Nov' still matches the record's date."""
    from features.ask_ai import unsupported_numbers
    facts = "War 7 vs Kids (16/11/2026): Bob attacks 12, defends 4"
    assert unsupported_numbers("Bob made 16 hits.", facts) == ["16"]
    assert unsupported_numbers("Bob made 12 hits on 16/11.", facts) == []
    assert unsupported_numbers("The war on the 16th: Bob made 12 hits.", facts) == []
    assert unsupported_numbers("On 16 Nov Bob defended 4 times.", facts) == []
    assert unsupported_numbers("On the 17th Bob made 12.", facts) == ["17th"]


# --- Stakeout: never ask Torn for another player's `travel` -------------------
# `selections=travel` only works for the key owner; for anyone else Torn answers
# error 7 ("Incorrect ID-entity relation"). Stakeout asked for 'profile,travel'
# on every target, failed every time (~165 errors a day, 04/12/2026) and retried.
# The destination comes from the profile's status line instead.

def test_stakeout_fetches_profile_only():
    src = (ROOT / 'features' / 'stakeout.py').read_text()
    assert "selections='profile,travel'" not in src


def test_travel_destination_from_status_line():
    from features.stakeout import travel_destination
    assert travel_destination('Traveling to Mexico') == 'Mexico'
    assert travel_destination('Returning to Torn from Japan') == 'Torn (from Japan)'
    assert travel_destination('Okay') is None
    assert travel_destination('') is None


# ── Daily check catch-up (note 05/12/2026: the Mac was down across 00:00 TCT
# on 01/12, the check never ran and nothing caught it up) ──
def test_daily_catchup_runs_after_a_missed_midnight():
    from datetime import datetime, timezone
    from features.daily_catchup import missed_daily
    utc = timezone.utc
    now = datetime(2026, 12, 1, 5, 16, tzinfo=utc)          # bot back at 05:16 TCT
    assert missed_daily(datetime(2026, 11, 30, 0, 0, 5, tzinfo=utc), now) is True
    # Already ran at today's midnight: no second run on a restart
    assert missed_daily(datetime(2026, 12, 1, 0, 0, 3, tzinfo=utc), now) is False
    # No record yet (first deploy): don't post a surprise report
    assert missed_daily(None, now) is False


def test_torn_api_errors_never_log_the_key():
    """Audit 07/12/2026: aiohttp errors (e.g. ContentTypeError when Torn
    answers 200 with an HTML page) carry the full URL, key included. The log
    line must blank the key out, and the caller's params dict must not be
    changed by the request."""
    import asyncio
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL
    from utils import torn_api

    url = URL('https://api.torn.com/v2/faction?selections=basic&key=SECRETX1&x=1')
    info = aiohttp.RequestInfo(url, 'GET', CIMultiDictProxy(CIMultiDict()), url)
    err = aiohttp.ContentTypeError(info, (), status=200, message='bad')
    text = torn_api._redact(err)
    assert 'SECRETX1' not in text
    assert 'key=***' in text and 'x=1' in text

    # The request path: a session that raises that error, and a log catcher.
    class BoomSession:
        def get(self, *a, **k):
            raise err

    logged = []

    class Catch:
        def error(self, msg, *a, **k): logged.append(msg)
        def __getattr__(self, name): return lambda *a, **k: None

    old = (torn_api._get_session, torn_api.logger, torn_api._wait_rate_limit, torn_api._blocked_until)

    async def fake_session():
        return BoomSession()

    async def no_wait():
        return None

    torn_api._get_session, torn_api.logger, torn_api._wait_rate_limit = fake_session, Catch(), no_wait
    torn_api._blocked_until = 0
    try:
        params = {'selections': 'basic'}
        assert asyncio.run(torn_api._make_api_request('faction', params, cache_seconds=0)) is None
        assert params == {'selections': 'basic'}   # caller's dict untouched
        assert logged and all('SECRETX1' not in m for m in logged)
    finally:
        torn_api._get_session, torn_api.logger, torn_api._wait_rate_limit, torn_api._blocked_until = old


def test_health_page_over_real_http():
    """Audit 07/12/2026: the health page is the bot's only web door and the
    thing Docker's healthcheck reads. Start it for real on a free port and ask
    it over HTTP: a bot that isn't logged in must answer 503 'degraded' with
    every field present, on both / and /health, and never leak settings."""
    import os, socket
    import aiohttp
    import bot

    with socket.socket() as s:          # a free port to listen on
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]

    async def run():
        old_port, old_runner = os.environ.get('PORT'), bot._healthcheck_runner
        os.environ['PORT'] = str(port)
        bot._healthcheck_runner = None
        try:
            await bot._start_healthcheck_server()
            runner = bot._healthcheck_runner
            await bot._start_healthcheck_server()          # second call is a no-op
            assert bot._healthcheck_runner is runner
            out = {}
            async with aiohttp.ClientSession() as http:
                for path in ('/', '/health'):
                    async with http.get(f'http://127.0.0.1:{port}{path}') as r:
                        out[path] = (r.status, await r.json(), await r.text())
            await runner.cleanup()
            return out
        finally:
            bot._healthcheck_runner = old_runner
            if old_port is None:
                os.environ.pop('PORT', None)
            else:
                os.environ['PORT'] = old_port

    out = asyncio.run(run())
    for path, (status, body, text) in out.items():
        assert status == 503, (path, status)
        assert body['status'] == 'degraded' and body['discord_ready'] is False
        assert body['loops_total'] == len(bot._background_loops()) and body['loops_running'] == 0
        assert set(body) == {'status', 'discord_ready', 'loops_running', 'loops_total',
                             'torn_api_last_ok_seconds_ago', 'discord_latency_ms'}
        assert 'key' not in text.lower() and 'token' not in text.lower()


def test_network_breaker_trips_after_timeouts_and_resets(monkeypatch):
    """Approved idea 4 (10/12/2026): on 07/12 the internet dropped for 8 minutes and
    every loop waited the full 10 s timeout on every Torn call (~60 TimeoutErrors).
    After 3 timeouts in a row Torn calls fail fast for 30 s (then 60, max 120 s),
    and one good answer closes the breaker."""
    from utils import torn_api

    calls = {'n': 0, 'mode': 'timeout'}

    class Resp:
        status = 200
        async def json(self): return {'ok': 1}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class Session:
        def get(self, *a, **k):
            calls['n'] += 1
            if calls['mode'] == 'timeout':
                raise asyncio.TimeoutError()
            return Resp()

    async def fake_session():
        return Session()

    async def no_wait():
        return None

    class Quiet:
        def __getattr__(self, name): return lambda *a, **k: None

    now = {'t': 1_000_000.0}
    monkeypatch.setattr(torn_api.time, 'time', lambda: now['t'])
    monkeypatch.setattr(torn_api, '_get_session', fake_session)
    monkeypatch.setattr(torn_api, '_wait_rate_limit', no_wait)
    monkeypatch.setattr(torn_api, 'logger', Quiet())
    for name, value in [('_blocked_until', 0.0), ('_net_paused_until', 0.0), ('_net_fails_in_a_row', 0),
                        ('_net_pause_seconds', 0), ('last_success_at', None), ('last_failure_at', None)]:
        monkeypatch.setattr(torn_api, name, value)

    ask = lambda: asyncio.run(torn_api._make_api_request('faction', {'selections': 'chain'}, cache_seconds=0))
    for _ in range(3):
        assert ask() is None
    assert calls['n'] == 3
    assert torn_api._net_pause_seconds == 30

    # Paused: fails fast, no call reaches Torn, and commands can still tell "Torn down"
    assert ask() is None and calls['n'] == 3
    assert torn_api.torn_unreachable_since(now['t'] - 1)

    # Pause over, still down: 3 more timeouts trip it again for twice as long
    now['t'] += 31
    for _ in range(3):
        ask()
    assert torn_api._net_pause_seconds == 60

    # Back up: a good answer closes it and resets the doubling
    now['t'] += 61
    calls['mode'] = 'ok'
    assert ask() == {'ok': 1}
    assert torn_api._net_pause_seconds == 0 and torn_api._net_fails_in_a_row == 0


def test_network_breaker_needs_failures_in_a_row(monkeypatch):
    """Two timeouts, then a good answer, then two more: never trips."""
    from utils import torn_api
    monkeypatch.setattr(torn_api, '_net_fails_in_a_row', 0)
    monkeypatch.setattr(torn_api, '_net_pause_seconds', 0)
    monkeypatch.setattr(torn_api, '_net_paused_until', 0.0)
    monkeypatch.setattr(torn_api, 'logger', type('Q', (), {'__getattr__': lambda s, n: (lambda *a, **k: None)})())
    torn_api._note_network_failure(); torn_api._note_network_failure()
    torn_api._note_success()
    torn_api._note_network_failure(); torn_api._note_network_failure()
    assert torn_api._net_paused_until == 0.0


def test_role_sync_follows_torn_rename():
    """Pie_man [3340684] renamed in Torn and stayed "3340684 [3340684]" on
    Discord (17/12/2026): role sync now refreshes bot-made nicknames only."""
    import asyncio
    from features.roles import RoleSyncManager, refreshed_nick

    assert refreshed_nick('3340684 [3340684]', '3340684', 'Pie_man') == 'Pie_man [3340684]'
    assert refreshed_nick('[AP] Old [5]', '5', 'New') == '[AP] New [5]'        # faction tag kept
    assert refreshed_nick('Pie_man [3340684]', '3340684', 'Pie_man') is None   # already right
    assert refreshed_nick('Pie the Great', '3340684', 'Pie_man') is None       # own nickname: leave it
    assert refreshed_nick(None, '3340684', 'Pie_man') is None
    assert len(refreshed_nick('x [1]', '1', 'A' * 40)) == 32

    class Member:
        id = 111
        nick = '3340684 [3340684]'
        async def edit(self, nick=None, reason=None):
            self.nick = nick

    class VS:
        config = {'change_name': True}
        verified_users = {'111': {'torn_id': 3340684, 'torn_name': '3340684'}}
        saved = 0
        async def save_verified_users(self):
            VS.saved += 1

    rs = RoleSyncManager.__new__(RoleSyncManager)
    rs.verification_system = VS()
    m = Member()
    assert asyncio.run(rs.sync_member_name(m, '3340684', 'Pie_man'))
    assert m.nick == 'Pie_man [3340684]'
    assert VS.verified_users['111']['torn_name'] == 'Pie_man' and VS.saved == 1
    assert not asyncio.run(rs.sync_member_name(m, '3340684', 'Pie_man'))     # nothing left to do
    assert VS.saved == 1

    VS.config = {'change_name': False}                                        # renaming switched off
    m.nick = 'Old [3340684]'
    assert not asyncio.run(rs.sync_member_name(m, '3340684', 'Pie_man'))
    assert m.nick == 'Old [3340684]'


def test_left_faction_role_is_not_given_back():
    """31/12/2026: the daily role fix re-added a leaver's role 4 seconds after
    the left-faction check removed it, and /register would have done the same."""
    import asyncio
    from types import SimpleNamespace as NS
    from config import TORN_FACTION_ID
    from features.verification import VerificationSystem
    import utils.torn_api as torn_api

    role = NS(id=9)

    class Member:
        def __init__(self, mid):
            self.id, self.roles, self.nick = mid, [], None

        async def add_roles(self, r):
            self.roles.append(r)

        async def edit(self, nick):
            self.nick = nick

    left, stays = Member(1), Member(2)
    guild = NS(get_role=lambda i: role, get_member=lambda i: {1: left, 2: stays}.get(i))
    vs = VerificationSystem.__new__(VerificationSystem)
    vs.config = {'verified_role_id': 9, 'require_faction': True}
    vs.verified_users = {'1': {'torn_id': 100}, '2': {'torn_id': 200}}
    rosters = [None, {'200': {}}]  # Torn down first, then a good read

    async def roster():
        return rosters.pop(0)
    real, torn_api.fetch_faction_members = torn_api.fetch_faction_members, roster
    try:
        assert asyncio.run(vs.fixrole_members(guild)) is None and stays.roles == []
        out = asyncio.run(vs.fixrole_members(guild))
    finally:
        torn_api.fetch_faction_members = real
    assert out['fixed'] == 1 and left.roles == [] and stays.roles == [role]

    faction = {'id': 0}

    async def verify(tid):
        return {'name': 'X', 'faction_id': faction['id'], 'faction_tag': ''}
    vs.verify_torn_id = verify
    ask = NS(user=left, guild=guild)
    ok, msg = asyncio.run(vs.register_user(ask, 100))
    assert not ok and 'not in Ascended Punks' in msg and left.roles == []

    faction['id'] = TORN_FACTION_ID  # rejoined
    ok, _ = asyncio.run(vs.register_user(ask, 100))
    assert ok and left.roles == [role]
