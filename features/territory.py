"""
Territory wars (Pat, 29/11/2026: "for territory war, what can the bot do to
help?" ... "do all"). Everything posts in #🏴-territory-war (found by name,
`CHANNEL_PIECE`, or TERRITORY_CHANNEL_ID) and pings the Wallbreakers role
(`ROLE_NAME`, or TERRITORY_ROLE_NAME).

What it does, every 2 minutes from one Torn call (v1 `torn?selections=territorywars`,
the live list of EVERY territory war in Torn, with the ids of who is on the wall):

- **Alerts**: a war involving us appears -> one ping. Defending matters most:
  a wall nobody joins is a territory lost. Then one ping each when the wall
  score passes 50 / 75 / 90% of what the assault needs.
- **Pinned board**: one message edited in place (like the flight board):
  wall score with a bar, time left, ours on the wall, and every enemy on the
  wall with can-I-hit-them status and FFScouter stats, attack link on the name.
- **Summary** when a war ends, from v1 `torn/<war id>?selections=territorywarreport`
  (result, both scores, our top wall scorers).
- **Rackets** (hourly): a racket appearing, levelling or vanishing on one of
  our territories or a neighbour of one. Names and levels only: the reward
  text can be money or Xanax, which Pat keeps out of bot posts.
- **Chat**: `status_text()` is what "@ApexPunk tw status" answers.

The checks Torn's API shape forced (probed live 29/11/2026):
- v1 gives factions as bare ids; names come from each faction's `basic`.
- `score` is the ASSAULTER's wall score, `required_score` what they need.
- A war vanishing from the list is only believed after `END_STRIKES` good
  reads in a row (the strike-counter rule: one odd read must never post
  "war over"). A failed read changes nothing.
"""

import logging
import os
import time
from typing import Dict, List, Optional

import discord

from config import TORN_FACTION_ID
from utils.helpers import load_json, save_json, when_tct, plural
from utils.torn_api import (_make_api_request, fetch_any_faction_data,
                            fetch_faction_members, fetch_ffscouter_stats)

logger = logging.getLogger(__name__)

CHANNEL_PIECE = 'territory-war'
ROLE_NAME = os.getenv('TERRITORY_ROLE_NAME', 'Wallbreakers')
CHANNEL_ID = int(os.getenv('TERRITORY_CHANNEL_ID', '0') or 0)
END_STRIKES = 2                  # good reads without the war before it counts as over
MILESTONES = (50, 75, 90)        # % of the required wall score, one ping each
RACKET_EVERY_S = 3600
FF_REFRESH_S = 3600
REPORT_GIVE_UP_S = 6 * 3600      # the report can lag the war's end; stop trying after this
BOARD_ROWS = 25                  # enemy rows per war on the board (embed size limit)

RESULTS = {
    'fail_assault': 'the assault failed',
    'success_assault': 'the assault broke the wall',
    'end_with_peace_treaty': 'it ended with a peace treaty',
    'end_with_stalemate': 'it ended in a stalemate',
}


def terr_link(code):
    """The territory on Torn's city map (where the wall is joined)."""
    return f'https://www.torn.com/city.php#terrName={code}'


def attack_link(tid):
    return f'https://www.torn.com/page.php?sid=attack&user2ID={tid}'


def our_wars(payload, our_id) -> Optional[Dict[str, dict]]:
    """The live territory wars we are in, {war_id: war}, from the v1 list.
    None when the payload is not the shape we know (so callers change
    nothing), {} when we are genuinely in none."""
    tw = payload.get('territorywars') if isinstance(payload, dict) else None
    # PHP sends an empty map as [] (a real "no wars at all"), so [] is {}.
    if tw == []:
        return {}
    if not isinstance(tw, dict):
        return None
    out = {}
    for code, w in tw.items():
        if not isinstance(w, dict):
            continue
        att, dfn = w.get('assaulting_faction'), w.get('defending_faction')
        if our_id not in (att, dfn):
            continue
        side = 'assault' if att == our_id else 'defend'
        out[str(w.get('territory_war_id'))] = {
            'territory': code, 'side': side, 'enemy_id': dfn if side == 'assault' else att,
            'score': int(w.get('score') or 0), 'required': int(w.get('required_score') or 0),
            'started': int(w.get('started') or 0), 'ends': int(w.get('ends') or 0),
            # Ours are on the wall on OUR side of it.
            'ours_ids': list(w.get('assaulters' if side == 'assault' else 'defenders') or []),
            'theirs_ids': list(w.get('defenders' if side == 'assault' else 'assaulters') or []),
        }
    return out


def percent(score, required):
    return min(100, int(100 * score / required)) if required else 0


def wall_pace(w, now):
    """How the wall is moving right now, as one line, or ''. MrCarnage's
    forum guide (pasted by Pat 29/11/2026): each second the score moves by
    (assaulters on the wall - defenders on it), up towards the goal or down
    towards 0. So from this tick's wall we can say whether, at this pace,
    the wall breaks before the 72h clock runs out: the thing a defender
    needs to know. A guess at the current pace, so worded as one."""
    att = len(w.get('ours_ids' if w['side'] == 'assault' else 'theirs_ids') or [])
    dfn = len(w.get('theirs_ids' if w['side'] == 'assault' else 'ours_ids') or [])
    rate, left = att - dfn, max(0, w['required'] - w['score'])
    if rate > 0:
        eta = int(now + left / rate)
        ends = w.get('ends') or 0
        if ends and eta > ends:
            verdict = 'too slow to finish before the end' + (' 👍' if w['side'] == 'defend' else ', fill the wall!')
        else:
            verdict = f'goal <t:{eta}:R>' + (' ⚠️ get on the wall!' if w['side'] == 'defend' else ' 🔥')
        return f'📈 +{rate}/sec ({att} attacking vs {dfn} defending) · at this pace: {verdict}'
    if rate < 0:
        return f'📉 {rate}/sec ({att} attacking vs {dfn} defending): the score is going down'
    return f'⏸️ Even wall ({att} vs {dfn}): the score is not moving'


def bar(pct, width=10):
    full = round(pct * width / 100)
    return '█' * full + '░' * (width - full)


def alert_text(war, role_mention=''):
    """The one ping when a war involving us starts."""
    t, enemy, req = war['territory'], war.get('enemy_name') or 'An enemy faction', war['required']
    ends = when_tct(war['ends']) if war.get('ends') else 'unknown'
    who = f'{role_mention} ' if role_mention else ''
    if war['side'] == 'defend':
        return (f'🚨 {who}**{enemy}** is assaulting our territory **{t}**!\n'
                f'They need **{req:,}** wall score to take it. Ends {ends}.\n'
                f'🛡️ Get on the wall: {terr_link(t)}')
    return (f'🏴 {who}We are assaulting **{t}** (held by **{enemy}**)!\n'
            f'We need **{req:,}** wall score to take it. Ends {ends}.\n'
            f'⚔️ Join the wall: {terr_link(t)}')


def milestone_text(war, pct, role_mention=''):
    t, enemy = war['territory'], war.get('enemy_name') or 'the enemy'
    left = max(0, war['required'] - war['score'])
    who = f'{role_mention} ' if role_mention else ''
    if war['side'] == 'defend':
        return f'⚠️ {who}The wall on **{t}** is at **{pct}%**: {enemy} needs {left:,} more to take it. Get on the wall! {terr_link(t)}'
    return f'🔥 {who}We are at **{pct}%** on **{t}**, {left:,} to go. Push! {terr_link(t)}'


def new_milestones(war):
    """Milestones passed and not yet announced (highest only, so a jump from
    40 to 95% sends one ping, not three)."""
    pct = percent(war['score'], war['required'])
    passed = [m for m in MILESTONES if pct >= m and m not in war.get('milestones', [])]
    return passed


def status_icon(live, now):
    """Can-I-hit-them for an enemy on the wall (same icons as the flight board)."""
    from features.flytrack import status_bits
    icon, bits = status_bits(live, now)
    return icon + (f' {bits[0]}' if bits else '')


def build_board(wars: List[dict], now: float) -> List[discord.Embed]:
    """The pinned board, one card per war we are in. Each war dict carries
    the usual fields plus 'ours' [names] and 'theirs' [(id, name, live, stats)]
    (live/stats may be None: shown as ❔ / '?', never guessed)."""
    embeds = []
    for w in wars[:10]:
        pct = percent(w['score'], w['required'])
        defend = w['side'] == 'defend'
        title = (f"🛡️ Defending {w['territory']} vs {w.get('enemy_name') or 'enemy'}" if defend else
                 f"🏴 Assaulting {w['territory']} (held by {w.get('enemy_name') or 'enemy'})")
        lines = [f"Wall score **{w['score']:,} / {w['required']:,}** ({pct}%)",
                 f'`{bar(pct)}` ' + ('they need' if defend else 'we need') +
                 f" {max(0, w['required'] - w['score']):,} more",
                 f"⏱️ Ends <t:{w['ends']}:R> (<t:{w['ends']}:f>)" if w.get('ends') else '⏱️ End time unknown',
                 wall_pace(w, now),
                 f"🗺️ [Open the wall]({terr_link(w['territory'])})", '']
        ours = w.get('ours')
        if ours is None:
            lines.append(f"**Ours on the wall:** {len(w.get('ours_ids', []))}")
        else:
            lines.append(f'**Ours on the wall ({len(ours)}):** ' + (', '.join(ours) if ours else 'nobody yet'))
        theirs = w.get('theirs') or []
        lines.append(f'**Theirs on the wall ({len(theirs)}):**' + ('' if theirs else ' nobody'))
        # Hittable first, then weakest first: the ones to clear off the wall.
        def key(row):
            _, _, live, st = row
            hittable = 0 if status_icon(live, now).startswith('✅') else 1
            return (hittable, (st or {}).get('bs_estimate') or 10 ** 15)
        for tid, name, live, st in sorted(theirs, key=key)[:BOARD_ROWS]:
            stats = (st or {}).get('bs_estimate_human') or '?'
            lines.append(f'{status_icon(live, now)} `{stats:>6}` [{name}]({attack_link(tid)})')
        if len(theirs) > BOARD_ROWS:
            lines.append(f'...and {len(theirs) - BOARD_ROWS} more')
        e = discord.Embed(title=title, description='\n'.join(lines)[:4096],
                          color=0xE74C3C if defend else 0xB5523B)
        e.set_footer(text='✅ can hit · 🏥 hosp · ⛓️ jail · ❔ unknown · stats are FFScouter estimates')
        embeds.append(e)
    return embeds


def summary_text(report, our_id, war_id=None):
    """The war-over post from a v1 territorywarreport payload, or None when
    it isn't the shape we know (then we try again later, never guess)."""
    r = (report or {}).get('territorywarreport') if isinstance(report, dict) else None
    if not isinstance(r, dict) or not isinstance(r.get('factions'), dict):
        return None
    war, factions = r.get('war') or {}, r['factions']
    ours = factions.get(str(our_id))
    if not isinstance(ours, dict):
        return None
    enemy = next((f for k, f in factions.items() if k != str(our_id) and isinstance(f, dict)), {})
    code = (r.get('territory') or {}).get('name') or '?'
    assault = ours.get('type') == 'aggressor'
    result = str(war.get('result') or '')
    won = war.get('winner') == our_id
    if 'peace' in result:
        head = '🤝 Ended with a peace treaty'
    elif won:
        head = f'✅ We took **{code}**!' if assault else f'✅ We held **{code}**!'
    else:
        head = f'❌ We did not take **{code}**' if assault else f'❌ We lost **{code}**'
    how = RESULTS.get(result, result.replace('_', ' ') or 'result unknown')
    lines = [f'🏴 **Territory war over: {code}** vs **{enemy.get("name") or "enemy"}**',
             head if 'peace' in result else f'{head} ({how})',
             f'📊 Wall score: us **{int(ours.get("score") or 0):,}**, them **{int(enemy.get("score") or 0):,}**',
             f'🧱 We joined the wall {plural(int(ours.get("joins") or 0), "time")}, '
             f'cleared {plural(int(ours.get("clears") or 0), "enemy", "enemies")} off it']
    members = [m for m in (ours.get('members') or {}).values()
               if isinstance(m, dict) and (m.get('points') or m.get('joins') or m.get('clears'))]
    members.sort(key=lambda m: (-(m.get('points') or 0), -(m.get('clears') or 0)))
    if members:
        lines += ['', '🏆 **Top on the wall**']
        for i, m in enumerate(members[:5], 1):
            lines.append(f"{i}. {m.get('name')}: {int(m.get('points') or 0):,} points, "
                         f"{plural(int(m.get('joins') or 0), 'join')}, {plural(int(m.get('clears') or 0), 'clear')}")
    else:
        lines.append('Nobody from us scored on the wall.')
    if war.get('start') is not None and war.get('end'):
        # The first real one (KAB, 30/11/2026) ended by treaty after 54
        # minutes and said "Lasted 0 hours".
        mins = max(0, int(war['end']) - int(war['start'])) // 60
        h, m = divmod(mins, 60)
        took = ' '.join(x for x in (plural(h, 'hour') if h else '', plural(m, 'minute') if m or not h else '') if x)
        lines.append(f'-# Lasted {took}')
    return '\n'.join(lines)


def racket_changes(old: Dict[str, dict], new: Dict[str, dict], watched: Dict[str, str]):
    """Lines for rackets that appeared, changed level or vanished on a
    watched territory. watched is {code: 'ours' | 'next to XYZ'}."""
    out = []
    for code, where in sorted(watched.items()):
        a, b = old.get(code), new.get(code)
        tag = 'our territory' if where == 'ours' else where
        if b and not a:
            out.append(f"🎰 New racket on **{code}** ({tag}): **{b['name']}** (level {b['level']})")
        elif a and not b:
            out.append(f"💨 The racket on **{code}** ({tag}) is gone (was {a['name']})")
        elif a and b and (a['name'], a['level']) != (b['name'], b['level']):
            out.append(f"📈 Racket on **{code}** ({tag}): {a['name']} → **{b['name']}** (level {b['level']})")
    return out


class TerritoryTracker:
    def __init__(self, bot, data_dir='data'):
        self.bot = bot
        self.file = os.path.join(data_dir, 'territory.json')
        d = load_json(self.file, default={})
        self.wars = d.get('wars', {})                 # war id -> what we know
        self.pending = d.get('pending_reports', {})   # ended, summary not posted yet
        self.board_message_id = d.get('board_message_id')
        self.rackets = d.get('rackets', {})           # watched code -> {name, level}
        self.watched = d.get('watched', {})           # code -> 'ours' | 'next to X'
        self.own = d.get('own')                       # our territory codes, None = never read
        self.last_war = d.get('last_war')             # newest finished war, for chat
        self.racket_at = d.get('racket_at', 0)
        self._board_text = None
        self._ff = {}                                  # torn id -> (ts, stats)
        self.live_view = []                            # last board's wars, for chat

    def save(self):
        save_json(self.file, {
            'wars': self.wars, 'pending_reports': self.pending, 'board_message_id': self.board_message_id,
            'rackets': self.rackets, 'watched': self.watched, 'own': self.own,
            'last_war': self.last_war, 'racket_at': self.racket_at})

    # ===== Discord bits =====

    def _guild(self):
        from config import GUILD_ID
        get = getattr(self.bot, 'get_guild', None)
        return get(GUILD_ID) if get else None

    def channel(self):
        get = getattr(self.bot, 'get_channel', None)
        if CHANNEL_ID and get and get(CHANNEL_ID):
            return get(CHANNEL_ID)
        for ch in getattr(self._guild(), 'text_channels', None) or []:
            if CHANNEL_PIECE in (ch.name or '').lower():
                return ch
        return None

    def role(self):
        for r in getattr(self._guild(), 'roles', None) or []:
            if r.name.lower() == ROLE_NAME.lower():
                return r
        return None

    async def _post(self, text, ping=True):
        ch = self.channel()
        if ch is None:
            logger.warning('Territory: no #territory-war channel found, post skipped')
            return None
        role = self.role() if ping else None
        body = text.replace('{ROLE}', role.mention if role else '').replace('  ', ' ')
        try:
            return await ch.send(body, allowed_mentions=discord.AllowedMentions(
                roles=[role] if role else False, users=False, everyone=False))
        except Exception as e:
            logger.error(f'Territory: could not post: {e!r}')
            return None

    # ===== The 2-minute tick =====

    async def tick(self, now=None):
        now = now or time.time()
        payload = await _make_api_request('torn/', {'selections': 'territorywars'}, cache_seconds=0)
        live = our_wars(payload, TORN_FACTION_ID)
        if live is not None:
            await self._update_wars(live, now)
            await self._refresh_board(live, now)
        await self._try_reports(now)
        if now - self.racket_at >= RACKET_EVERY_S:
            await self._check_rackets(now)
        self.save()

    async def _faction_name(self, fid):
        d = await fetch_any_faction_data(fid, 'basic')
        return (d or {}).get('name') or f'faction {fid}'

    async def _update_wars(self, live, now):
        for wid, w in live.items():
            known = self.wars.get(wid)
            if known is None:
                w['enemy_name'] = await self._faction_name(w['enemy_id'])
                # Already past a milestone when first seen (a restart, or
                # the war was found late): don't ping for those.
                w['milestones'] = [m for m in MILESTONES if percent(w['score'], w['required']) >= m]
                w['missing'] = 0
                self.wars[wid] = w
                await self._post(alert_text(w, '{ROLE}'))
                logger.info(f"Territory: new war {wid} on {w['territory']} ({w['side']}) vs {w['enemy_name']}")
                continue
            known.update({k: w[k] for k in ('score', 'required', 'ends', 'ours_ids', 'theirs_ids')})
            known['missing'] = 0
            passed = new_milestones(known)
            if passed:
                known.setdefault('milestones', []).extend(passed)
                await self._post(milestone_text(known, max(passed), '{ROLE}'))
        for wid in [k for k in self.wars if k not in live]:
            w = self.wars[wid]
            w['missing'] = w.get('missing', 0) + 1
            if w['missing'] >= END_STRIKES:
                self.pending[wid] = {'since': now, 'territory': w['territory'], 'side': w['side'],
                                     'enemy_name': w.get('enemy_name')}
                del self.wars[wid]
                logger.info(f'Territory: war {wid} has ended')

    async def _try_reports(self, now):
        for wid, p in list(self.pending.items()):
            if now - p.get('since', now) > REPORT_GIVE_UP_S:
                logger.warning(f'Territory: no report for war {wid} after 6h, giving up')
                del self.pending[wid]
                continue
            rep = await _make_api_request(f'torn/{wid}', {'selections': 'territorywarreport'})
            text = summary_text(rep, TORN_FACTION_ID, wid)
            if text is None:
                continue          # not ready or Torn down: next tick
            await self._post(text, ping=False)
            self.last_war = {'id': wid, 'territory': p['territory'], 'side': p['side'],
                             'enemy_name': p.get('enemy_name'), 'summary': text, 'at': now}
            del self.pending[wid]

    async def _stats_for(self, ids, now):
        """FFScouter estimates, each id refreshed at most hourly (the wall
        changes every tick, so the shared cache keyed by the whole list
        would miss every time)."""
        stale = [i for i in ids if now - self._ff.get(str(i), (0, None))[0] > FF_REFRESH_S]
        if stale:
            got = await fetch_ffscouter_stats(stale) or {}
            for i in stale:
                # A failed lookup is retried in 5 minutes, not an hour.
                self._ff[str(i)] = (now if str(i) in got else now - FF_REFRESH_S + 300, got.get(str(i)))
        return {str(i): self._ff.get(str(i), (0, None))[1] for i in ids}

    async def _refresh_board(self, live, now):
        ch = self.channel()
        if not live:
            self.live_view = []
            # Only once the war is really over (END_STRIKES reads without it,
            # self.wars emptied by _update_wars). One odd read used to delete
            # the board and the next tick re-posted and re-pinned it.
            if not self.wars:
                await self._remove_board(ch)
            return
        if ch is None:
            return
        own_roster = await fetch_faction_members()
        view = []
        for wid, base in live.items():
            w = dict(self.wars.get(wid) or base)
            enemy = await fetch_any_faction_data(w['enemy_id'], 'basic', cache_seconds=60)
            members = (enemy or {}).get('members') or {}
            stats = await self._stats_for(w['theirs_ids'], now)
            w['theirs'] = [(tid, (members.get(str(tid)) or {}).get('name') or f'#{tid}',
                            (members.get(str(tid)) or {}).get('status') if enemy else None, stats.get(str(tid)))
                           for tid in w['theirs_ids']]
            w['ours'] = (None if own_roster is None else
                         [(own_roster.get(str(t)) or {}).get('name') or f'#{t}' for t in w['ours_ids']])
            view.append(w)
        self.live_view = view
        embeds = build_board(view, now)
        text = '\n'.join(f'{e.title}|{e.description}' for e in embeds)
        if self.board_message_id and text == self._board_text:
            return
        try:
            if self.board_message_id:
                try:
                    await ch.get_partial_message(self.board_message_id).edit(content=None, embeds=embeds)
                    self._board_text = text
                    return
                except discord.NotFound:
                    self.board_message_id = None
            msg = await ch.send(embeds=embeds)
            try:
                await msg.pin()
            except discord.HTTPException as e:
                logger.warning(f'Territory: could not pin the board: {e}')
            self.board_message_id = msg.id
            self._board_text = text
        except Exception as e:
            logger.error(f'Territory: could not update the board: {e!r}')

    async def _remove_board(self, ch):
        if not self.board_message_id:
            return
        try:
            if ch is not None:
                await ch.get_partial_message(self.board_message_id).delete()
        except discord.NotFound:
            pass
        except Exception as e:
            logger.warning(f'Territory: could not delete the board: {e!r}')
            return        # try again next tick rather than forget it
        self.board_message_id = None
        self._board_text = None

    # ===== Rackets (hourly) =====

    async def _check_rackets(self, now):
        mine = await _make_api_request(f'v2/faction/{TORN_FACTION_ID}', {'selections': 'territory'})
        if not isinstance(mine, dict) or not isinstance(mine.get('territory'), list):
            return                  # Torn down: keep what we had, try next tick
        own = sorted(t.get('id') for t in mine['territory'] if isinstance(t, dict) and t.get('id'))
        watched = {c: 'ours' for c in own}
        if own:
            info = await _make_api_request('v2/torn/territory', {'ids': ','.join(own)})
            if not isinstance(info, dict) or not isinstance(info.get('territory'), list):
                return
            for t in info['territory']:
                for n in t.get('neighbors') or []:
                    watched.setdefault(n, f"next to our {t.get('id')}")
        rackets = {}
        if watched:
            all_r = await _make_api_request('torn/', {'selections': 'rackets'})
            if not isinstance(all_r, dict) or not isinstance(all_r.get('rackets'), dict):
                return
            rackets = {c: {'name': r.get('name'), 'level': r.get('level')}
                       for c, r in all_r['rackets'].items() if c in watched and isinstance(r, dict)}
        # Only territories watched last time too are compared: a newly
        # watched one (we just took territory) is seeded quietly.
        both = {c: w for c, w in watched.items() if c in self.watched}
        lines = racket_changes(self.rackets, rackets, both)
        if self.own is not None:
            gained, lost = set(own) - set(self.own), set(self.own) - set(own)
            lines = [f'🏴 We now hold **{c}**' for c in sorted(gained)] + \
                    [f'🏳️ We no longer hold **{c}**' for c in sorted(lost)] + lines
        if lines:
            await self._post('\n'.join(lines[:15]), ping=False)
        self.own, self.watched, self.rackets, self.racket_at = own, watched, rackets, now

    # ===== Chat =====

    def status_text(self, now=None):
        """What "@ApexPunk tw status" answers: the live wars, else what we hold."""
        now = now or time.time()
        if self.wars:
            out = []
            for w in self.wars.values():
                pct = percent(w['score'], w['required'])
                head = (f"🛡️ **{w.get('enemy_name')}** is assaulting our **{w['territory']}**" if w['side'] == 'defend'
                        else f"🏴 We are assaulting **{w['territory']}** (held by **{w.get('enemy_name')}**)")
                out.append(f"{head}\nWall score {w['score']:,} / {w['required']:,} ({pct}%) `{bar(pct)}`\n"
                           f"{wall_pace(w, now)}\n"
                           f"Ours on the wall: {len(w.get('ours_ids', []))} · theirs: {len(w.get('theirs_ids', []))}\n"
                           + (f"Ends <t:{w['ends']}:R>" if w.get('ends') else 'End time unknown')
                           + f" · wall: {terr_link(w['territory'])}")
            return '\n\n'.join(out)
        if self.own is None:
            held = ''
        elif self.own:
            held = f" We hold {plural(len(self.own), 'territory', 'territories')}: {', '.join(self.own)}."
            # "what rackets do we have?" (audit 30/11/2026: got the OC list).
            # Names and levels only, like the racket posts.
            ours = [f"**{r.get('name')}** (level {r.get('level')}) on {c}" for c, r in sorted(self.rackets.items())
                    if c in self.own and isinstance(r, dict)]
            held += (' Rackets on it: ' + ', '.join(ours) + '.') if ours else ' No rackets on it.'
        else:
            held = ' We hold no territory right now, so no rackets either.'
        last = ''
        if self.last_war:
            lw = self.last_war
            last = f"\nLast one: **{lw['territory']}** vs {lw.get('enemy_name') or 'enemy'} (<t:{int(lw['at'])}:R>)."
        return f'No territory war on right now 🏴{held}{last}'
