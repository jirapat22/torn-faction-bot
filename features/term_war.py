"""
Termed war tracker (Pat, 05/12/2026, first used on the termed war vs Primeval).

A termed war is a ranked war where both leaders agreed extra rules (terms),
for example "only hit offline people, leave only, no flying". Torn does not
know about terms, so the bot watches them itself, every minute, in
#war-tracker:

- a pinned BOARD of the enemy faction: who is offline and hittable, who is
  idle/online (don't hit), who is in hospital/jail/flying, plus the score
  against the agreed win score and how many of ours are online;
- BREACH WATCH: an evidence post when they mug/hosp one of us, hit one of
  us who showed online, or fly anywhere but the allowed country;
- OUR SLIPS: the same checks on our own members, so management can sort it
  out before it becomes a fight;
- the WIN SCORE alert: once when a side gets close, then "STOP HITTING"
  with a role ping when a side reaches it.

Terms are a simple template in code (Pat: "save this as template for now,
don't think we use that much"): add the war id to TERMED_WARS with a copy
of the terms dict. A war that is not in TERMED_WARS is left alone.

Online checks use the bot's own snapshot of both rosters, taken every
minute. Torn's attacks log does not say whether the target was online, so
a hit on someone who "showed online" is always labelled "possible", never
proof, and hits from before the bot was watching can't be checked at all.
"""

import logging
import os
import time

import discord

from config import TORN_FACTION_ID
from utils.helpers import is_management, load_json, save_json
from utils.torn_api import _make_api_request, fetch_faction_attacks

logger = logging.getLogger(__name__)

TERM_WAR_FILE = os.path.join('data', 'term_war.json')

# The terms agreed with Primeval (04/12/2026). Copy this dict for another
# termed war and change what differs.
PRIMEVAL_TERMS = {
    'win_score': 2000,            # first faction to this score is allowed to win, then both stop
    'warn_at': 0.9,               # "getting close" post at 90% of win_score
    'idle_ok_after': 600,         # idle 10+ minutes may be hit (leaders, 05/12/2026); None = never
    'allowed_country': 'Switzerland',   # flying only to rehab
    'banned_results': ('Mugged', 'Hospitalized'),   # leave only
}
TERMED_WARS = {53951: PRIMEVAL_TERMS}

# How long a roster snapshot stays valid as "their status when the hit
# started". The bot checks every minute, so anything older is a guess.
SNAPSHOT_MAX_AGE = 90
SEEN_KEEP = 3000          # attack ids remembered (a war is a few thousand at most)
ATTACK_PAGES_PER_TICK = 10
RESULT_WORDS = {'Mugged': 'mugged', 'Hospitalized': 'hospitalized'}


def attack_log_link(code):
    return f'https://www.torn.com/loader.php?sid=attackLog&ID={code}'


def profile_link(pid, name):
    return f'[{name}](https://www.torn.com/profiles.php?XID={pid})'


def short_trip(desc):
    """'Traveling from Japan to Torn' -> 'Japan → Torn'; 'In Argentina' -> 'in Argentina'."""
    d = (desc or '').strip()
    if d.lower().startswith('traveling from ') and ' to ' in d:
        a, b = d[len('traveling from '):].split(' to ', 1)
        return f'{a} → {b}'
    if d.lower().startswith('traveling to '):
        return f'→ {d[len("traveling to "):]}'
    if d.startswith('In '):
        return 'in ' + d[3:]
    return d


def tct(ts):
    return time.strftime('%H:%M', time.gmtime(ts)) + ' TCT'


def classify(member, terms, now):
    """Which board section one enemy goes in, and the short text after the name."""
    st = member.get('status') or {}
    state = st.get('state') or ''
    act = (member.get('last_action') or {})
    online = act.get('status') or 'Offline'
    if state in ('Hospital', 'Jail', 'Federal'):
        until = st.get('until')
        return 'out', ((f'out <t:{int(until)}:R>' + ('' if state == 'Hospital' else ' (jail)')) if until else state)
    if state in ('Traveling', 'Abroad'):
        return 'away', short_trip(st.get('description') or state)
    if online == 'Online':
        return 'online', ''
    mins = max(0, int((now - (act.get('timestamp') or now)) // 60))
    if online == 'Idle':
        after = terms.get('idle_ok_after')
        if after is None or mins * 60 < after:
            return 'idle', f'idle {mins}m'
    word = 'idle' if online == 'Idle' else 'off'
    return 'hit', (f'{word} {mins // 60}h{mins % 60:02d}m' if mins >= 60 else f'{word} {mins}m')


def build_board(enemy_name, enemy, ours_online, ours_total, score_us, score_them, terms, now):
    """The pinned board's text (pure, tested). enemy = v2 members list."""
    sections = {'hit': [], 'idle': [], 'online': [], 'out': [], 'away': []}
    for m in enemy:
        where, extra = classify(m, terms, now)
        sections[where].append((m, extra))
    # Hittable: longest offline first (least likely to log in mid-fight).
    sections['hit'].sort(key=lambda p: (p[0].get('last_action') or {}).get('timestamp') or 0)
    # Hospital/jail: out soonest first, the next ones to become hittable.
    sections['out'].sort(key=lambda p: (p[0].get('status') or {}).get('until') or 0)
    win = terms['win_score']
    after = terms.get('idle_ok_after')

    def names(rows, attack=False):
        if not rows:
            return 'Nobody right now'
        out = []
        for m, extra in rows:
            name = m.get('name', '?')
            link = (f'[{name}](https://www.torn.com/loader.php?sid=attack&user2ID={m.get("id")})' if attack
                    else profile_link(m.get('id'), name))
            out.append(f'{link} · {extra}' if extra else link)
        return ('\n' if attack or any(e for _, e in rows) else ', ').join(out)

    lines = [f'**Score:** us **{score_us:,}** · {enemy_name} **{score_them:,}** · first to **{win:,}** wins'
             if score_us is not None and score_them is not None
             else "**Score:** Torn didn't answer, try again in a minute"]
    blocks = [((f'✅ **Offline or idle {after // 60}m+: OK to hit, leave only**' if after is not None
               else '✅ **Offline: OK to hit, leave only**') + f' ({len(sections["hit"])})', names(sections['hit'], attack=True))]
    idle_head = (f"🟡 **Idle under {after // 60} min: don't hit yet**" if after is not None
                 else "🟡 **Idle: don't hit**")
    blocks.append((f"{idle_head} ({len(sections['idle'])})", names(sections['idle'])))
    blocks += [(f"⛔ **Online: don't hit** ({len(sections['online'])})", names(sections['online'])),
               (f'🏥 **Hospital / jail** ({len(sections["out"])})', names(sections['out'])),
               (f'✈️ **Flying / abroad** ({len(sections["away"])})', names(sections['away']))]
    for head, body in blocks:
        lines += ['', head, body]
    text = '\n'.join(lines)
    foot = (f'Ours online: {ours_online} of {ours_total} · ' if ours_total else '') + \
        'Checked every minute: open their profile right before you hit.'
    return text[:4000], foot


def judge_attack(a, us, them, our_snap, their_snap, terms, paused_at=None, them_done_at=None):
    """Breaches in one attack, as (side, text) pairs. side 'them' = they broke
    the terms, 'us' = one of ours did. Pure, tested.
    paused_at: management pressed Pause (we let them catch up to the win
    score), so ANY hit of ours on them after it is a slip. them_done_at: they
    reached the win score and agreed to stop, so any hit of theirs after it
    is a breach (Pat 05/12/2026)."""
    out = []
    res = a.get('result')
    started = a.get('timestamp_started') or 0
    att, dfn = a.get('attacker_name') or 'Someone', a.get('defender_name') or '?'
    when = tct(started)
    link = attack_log_link(a.get('code')) if a.get('code') else None
    tail = f'\n└ {when}' + (f' · [attack log]({link})' if link else '')
    pair = (a.get('attacker_faction'), a.get('defender_faction'))
    if pair == (them, us):
        side, snap = 'them', our_snap
    elif pair == (us, them):
        side, snap = 'us', their_snap
    else:
        return out
    real_hit = res in ('Attacked', 'Mugged', 'Hospitalized')
    if side == 'us' and paused_at and started >= paused_at and real_hit:
        out.append(('us', f'❌ **{att}** hit **{dfn}** during the pause{tail}'))
        return out
    if side == 'them' and them_done_at and started >= them_done_at and real_hit:
        out.append(('them', f'❌ **{att}** hit **{dfn}** after they reached {terms["win_score"]:,}{tail}'))
        return out
    if res in terms['banned_results']:
        out.append((side, f'❌ **{att}** {RESULT_WORDS.get(res, res.lower())} **{dfn}**{tail}'))
    elif res in ('Attacked', 'Mugged', 'Hospitalized'):
        # Hit someone who wasn't offline? Only judged from a fresh snapshot.
        status, taken, last_ts = (tuple(snap.get(str(a.get('defender_id'))) or (None, 0)) + (None,))[:3]
        after = terms.get('idle_ok_after')
        fresh = 0 <= started - taken <= SNAPSHOT_MAX_AGE
        if status in ('Online', 'Idle') and fresh:
            if last_ts and after is not None:
                # Torn's own "last action" time from the check before the hit:
                # they DID something at last_ts, so at the hit they had been
                # inactive at most this long. Under the idle limit = a real
                # breach, not a guess (Pat 05/12/2026: auto-confirm).
                gap = started - last_ts
                if gap < after:
                    out.append((side, f'❌ **{att}** hit **{dfn}**, who was active {_dur(gap)} before the hit{tail}'))
            else:
                # No last action time (or no idle rule): only "possible" (Torn's log doesn't
                # record the target's status).
                out.append(('check', ('🙈 ' if side == 'us' else '') +
                            f'**{att}** hit **{dfn}** (showed **{status}** {int(started - taken)}s before){tail}'))
    return out


# Two cards (Pat 05/12/2026): attacks and flights apart.
ATTACK_BUCKETS = (('them', '❌ Theirs'),
                  ('check', '⚠️ Check this (possible, not proven)'),
                  ('us', '🙈 Ours'))
FLIGHT_BUCKETS = (('fly', '❌ Theirs'),
                  ('us_fly', '🙈 Ours'))
BUCKETS = ATTACK_BUCKETS + FLIGHT_BUCKETS


def rebucket(breaches):
    """Attacks and flights in their own sections (Pat 05/12/2026). Moves
    items saved before the split; safe to run every time."""
    b = {k: list(v) for k, v in (breaches or {}).items()}
    for key in ('them', 'check'):
        keep = []
        for item in b.get(key) or []:
            if '✈️' in item:
                if item.startswith('🙈'):
                    b.setdefault('us_fly', []).append(item.replace('🙈 ', '', 1))
                else:
                    b.setdefault('fly', []).append(item)
            else:
                keep.append(item)
        b[key] = keep
    keep = []
    for item in b.get('us') or []:
        (b.setdefault('us_fly', []) if '✈️' in item else keep).append(item)
    b['us'] = keep
    return b


def compact(item):
    """One line for a flight (Pat 05/12/2026: flights matter less, smaller card)."""
    return (item.replace('\n└ seen ', ' · ').replace(' · may have left before the war', '*')
            .replace('✈️ ', '', 1))


def build_log(breaches, limit=3900, buckets=ATTACK_BUCKETS, small=False):
    """The one breach card (pure, tested): three sections, oldest first.
    Over the embed limit, the oldest items are left out and counted."""
    items = {k: [compact(i) if small else i for i in breaches.get(k) or []] for k, _ in buckets}
    hidden = {k: 0 for k, _ in buckets}

    def render():
        parts = []
        for k, head in buckets:
            body = ('\n' if small else '\n\n').join(items[k]) or 'None so far'
            more = f'_+{hidden[k]} older not shown_\n\n' if hidden[k] else ''
            parts.append(f'**{head}** ({len(items[k]) + hidden[k]})\n{more}{body}')
        return ('\n' if small else '\n\n').join(parts)

    text = render()
    while len(text) > limit:
        k = max(items, key=lambda b: len(items[b]))
        if not items[k]:
            break
        items[k].pop(0)
        hidden[k] += 1
        text = render()
    return text


def _dur(sec):
    sec = max(0, int(sec))
    return f'{sec // 60}m {sec % 60:02d}s' if sec >= 60 else f'{sec}s'


def flight_breach(member, terms):
    """Text for a member flying/abroad somewhere not allowed, else None."""
    st = member.get('status') or {}
    if st.get('state') not in ('Traveling', 'Abroad'):
        return None
    desc = st.get('description') or st.get('state')
    allowed = terms.get('allowed_country')
    if allowed and allowed.lower() in desc.lower():
        return None
    return desc


class TermWarTracker:
    def __init__(self, bot, channel_id, ping_role_id=None):
        self.bot = bot
        self.channel_id = channel_id
        self.ping_role_id = ping_role_id
        self.state = load_json(TERM_WAR_FILE, {}) or {}
        self.our_snap = {}     # torn id -> (last_action status, when checked)
        self.their_snap = {}
        self.end_strikes = 0
        self._foot = None
        self.redrawn = False

    def _save(self):
        save_json(TERM_WAR_FILE, self.state)

    def _channel(self):
        return self.bot.get_channel(self.channel_id)

    async def _post(self, text, color, title, foot=None):
        ch = self._channel()
        if ch is None:
            return
        for i in range(0, len(text), 3800):    # embeds cap at 4096
            embed = discord.Embed(title=title, description=text[i:i + 3800], color=color)
            if foot:
                embed.set_footer(text=foot)
            await ch.send(embed=embed)

    async def tick(self):
        wars = await _make_api_request('v2/faction/wars', cache_seconds=0)
        if wars is None:
            return     # Torn down: change nothing
        ranked = (wars.get('wars') or {}).get('ranked') or {}
        war_id = ranked.get('war_id')
        terms = TERMED_WARS.get(war_id)
        live = bool(ranked) and not ranked.get('winner') and not ranked.get('end') \
            and (ranked.get('start') or 0) <= time.time()
        if not terms or not live:
            # Over (or never termed): only act on two reads in a row.
            if self.state.get('war_id'):
                self.end_strikes += 1
                if self.end_strikes >= 2:
                    await self._finish()
            return
        self.end_strikes = 0
        after = terms.get('idle_ok_after')
        who = f'offline (or idle {after // 60}m+)' if after is not None else 'offline'
        self._foot = (f'Terms: hit {who} only · leave only · fly only to {terms["allowed_country"]} (rehab). '
                      f'Check items: look at the attack log before raising them.')
        if self.state.get('war_id') != war_id:
            self.state = {'war_id': war_id, 'cursor': ranked['start'], 'seen': [], 'sent': [],
                          'flights': {}, 'board_id': None, 'breaches': {}, 'log_id': None}
            self._save()
        if 'breaches' not in self.state:
            await self._absorb_old_posts()
        elif not self.redrawn and self.state.get('log_id'):
            # Once after a restart: a layout change shows up straight away,
            # not only when the next breach arrives.
            await self._log()
        self.redrawn = True
        facs = ranked.get('factions') or []
        mine = next((f for f in facs if f.get('id') == TORN_FACTION_ID), {})
        enemy_f = next((f for f in facs if f.get('id') != TORN_FACTION_ID), {})
        them = enemy_f.get('id')

        now = time.time()
        enemy = await _make_api_request(f'v2/faction/{them}/members', cache_seconds=0)
        ours = await _make_api_request(f'v2/faction/{TORN_FACTION_ID}/members', cache_seconds=0)
        enemy = (enemy or {}).get('members') if enemy is not None else None
        ours = (ours or {}).get('members') if ours is not None else None
        # New hits are judged against the PREVIOUS minute's snapshot (taken
        # before they started); only then is the snapshot replaced.
        await self._attacks(TORN_FACTION_ID, them, terms)
        if enemy is not None:
            self.their_snap = {str(m['id']): ((m.get('last_action') or {}).get('status'), now,
                                              (m.get('last_action') or {}).get('timestamp')) for m in enemy}
        if ours is not None:
            self.our_snap = {str(m['id']): ((m.get('last_action') or {}).get('status'), now,
                                            (m.get('last_action') or {}).get('timestamp')) for m in ours}
        await self._flights(enemy, ours, enemy_f.get('name', 'Enemy'), terms)
        await self._score_alerts(mine.get('score'), enemy_f.get('score'), enemy_f.get('name', 'Enemy'), terms)
        if enemy is not None:
            online = sum(1 for m in ours or [] if (m.get('last_action') or {}).get('status') == 'Online')
            await self._board(enemy_f.get('name', 'Enemy'), enemy, online, len(ours or []),
                              mine.get('score'), enemy_f.get('score'), terms, now)

    async def _attacks(self, us, them, terms):
        """Read the attacks log from the cursor (from the war start on the
        first run, so the whole war is checked) and post any breaches."""
        seen = set(self.state.get('seen') or [])
        found = []
        cur = self.state.get('cursor') or 0
        for _ in range(ATTACK_PAGES_PER_TICK):
            page = await fetch_faction_attacks(from_ts=cur, sort='asc')
            if page is None:
                break     # unreadable: keep the cursor, try again next tick
            new = [(k, v) for k, v in page.items() if k not in seen]
            for k, a in sorted(new, key=lambda kv: kv[1].get('timestamp_started') or 0):
                seen.add(k)
                found += judge_attack(a, us, them, self.our_snap, self.their_snap, terms,
                                      self.state.get('paused_at'), self.state.get('them_done_at'))
            if page:
                # 'from' is inclusive: re-read the boundary second, ids dedupe.
                cur = max(cur, max(v.get('timestamp_started') or 0 for v in page.values()))
            if len(page) < 100 or not new:
                break
        self.state['cursor'] = cur
        self.state['seen'] = list(seen)[-SEEN_KEEP:]
        self._save()
        await self._report(found)

    async def _report(self, found):
        """New breaches go into the ONE breach card (Pat 05/12/2026: 'can the
        card be in one'), edited in place and pinned, kept after the war."""
        if not found:
            return
        b = self.state['breaches'] = rebucket(self.state.get('breaches'))
        for side, text in found:
            b.setdefault(side, []).append(text)
        self._save()
        await self._log()

    async def _log(self):
        ch = self._channel()
        if ch is None:
            return
        b = self.state['breaches'] = rebucket(self.state.get('breaches'))
        # One message, two cards; Discord caps all embeds in a message at
        # 6,000 characters together, so each card gets its own share.
        now = tct(time.time())
        attacks = discord.Embed(title=f'🚨 Attacks breaking the terms · updated {now}',
                                description=build_log(b, 3300, ATTACK_BUCKETS),
                                color=discord.Color.red() if b.get('them') else discord.Color.gold())
        if self._foot:
            attacks.set_footer(text=self._foot)
        flights = discord.Embed(description='**✈️ Flying (only Switzerland allowed)**\n' +
                                build_log(b, 1800, FLIGHT_BUCKETS, small=True), color=discord.Color.blue())
        if any('*' in compact(i) for k in ('fly', 'us_fly') for i in b.get(k) or []):
            flights.set_footer(text='* already away at the first check, may have left before the war')
        embeds = [attacks, flights]
        mid = self.state.get('log_id')
        if mid:
            try:
                msg = await ch.fetch_message(mid)
                await msg.edit(embeds=embeds, view=ReviewView())
                return
            except discord.NotFound:
                pass
        msg = await ch.send(embeds=embeds, view=ReviewView())
        self.state['log_id'] = msg.id
        self._save()
        try:
            await msg.pin()
        except discord.HTTPException as e:
            logger.warning(f'Term war breach card: could not pin: {e}')

    def set_pause(self, on, by):
        """Management's ⏸️ Pause / ▶️ Resume on the board."""
        if on:
            self.state['paused_at'] = time.time()
            self.state['paused_by'] = by
        else:
            self.state.pop('paused_at', None)
            self.state.pop('paused_by', None)
        self._save()

    def resolve(self, item, confirm, by):
        """Management's verdict on a 'Check this' item: confirmed moves it to
        Theirs or Ours (marked), dismissed takes it off. False when the item
        is no longer there (someone else already decided)."""
        b = self.state.get('breaches') or {}
        check = b.get('check') or []
        if item not in check:
            return False
        check.remove(item)
        if confirm:
            ours = item.startswith('🙈 ')
            text = ('❌ ' + item[2:].lstrip() if ours else '❌ ' + item) + f' · ✅ confirmed by {by}'
            b.setdefault('us' if ours else 'them', []).append(text)
        else:
            b.setdefault('dismissed', []).append(f'{item} · dismissed by {by}')
        self._save()
        return True

    async def _absorb_old_posts(self):
        """One-off: breaches posted as separate cards before the single card
        existed (05/12/2026) move into it, and the old cards are deleted."""
        self.state['breaches'] = b = {}
        ch = self._channel()
        if ch is None:
            return
        old = []
        try:
            async for msg in ch.history(limit=100):
                if msg.author.id != self.bot.user.id or not msg.embeds:
                    continue
                title = msg.embeds[0].title or ''
                if title.startswith(('🚨 Breach watch', '🙈 Our slip')):
                    old.append(msg)
        except discord.HTTPException as e:
            logger.warning(f'Term war: could not read old breach posts: {e}')
            return
        for msg in reversed(old):    # oldest first
            mine = msg.embeds[0].title.startswith('🙈')
            for item in (msg.embeds[0].description or '').split('\n\n'):
                item = item.strip()
                if not item:
                    continue
                if item.startswith('⚠️') or 'may have left before the war' in item:
                    side = 'check'
                    item = item.replace('⚠️ ', '', 1).replace('(possible: showed', '(showed')
                    if mine and not item.startswith('🙈'):
                        item = '🙈 ' + item
                else:
                    side = 'us' if mine else 'them'
                b.setdefault(side, []).append(item)
        self._save()
        if old:
            await self._log()
            for msg in old:
                try:
                    await msg.delete()
                except discord.HTTPException:
                    pass

    async def _flights(self, enemy, ours, enemy_name, terms):
        flagged = self.state.setdefault('flights', {})
        # Torn never says when a flight took off, so anyone already away at
        # the first check may have left before the war started.
        first = not self.state.get('flights_checked')
        note = ' · may have left before the war' if first else ''
        found = []
        for side, members in (('them', enemy), ('us', ours)):
            if members is None:
                continue     # unreadable roster: no news is not "nobody flying"
            for m in members:
                desc = flight_breach(m, terms)
                key = str(m.get('id'))
                if desc and flagged.get(key) != desc.split(' to ')[-1]:
                    flagged[key] = desc.split(' to ')[-1]
                    found.append(('fly' if side == 'them' else 'us_fly',
                                  f'✈️ {profile_link(m.get("id"), m.get("name", "?"))} · {short_trip(desc)}'
                                        f'\n└ seen {tct(time.time())}{note}'))
                elif not desc:
                    flagged.pop(key, None)
        if enemy is not None and ours is not None:
            self.state['flights_checked'] = True
        self._save()
        await self._report(found)

    async def _score_alerts(self, us_score, them_score, enemy_name, terms):
        if us_score is None or them_score is None:
            return
        win = terms['win_score']
        sent = self.state.setdefault('sent', [])
        ping = f'<@&{self.ping_role_id}> ' if self.ping_role_id else ''
        allowed = discord.AllowedMentions(roles=True)
        ch = self._channel()
        if ch is None:
            return
        warn = win * terms.get('warn_at', 0.9)

        async def once(key, text, pinged=False):
            if key in sent:
                return
            sent.append(key)
            self._save()
            await ch.send((ping if pinged else '') + text, allowed_mentions=allowed if pinged else None)

        # The plan (Pat 05/12/2026): our 2,000 counts as the win, but we keep
        # hitting and push the chain to 500; management then pauses so they can
        # reach 2,000; when they do, they stop and it's our turn to the end.
        if us_score >= win:
            await once('win:us', f'🏆 **We reached {us_score:,}!** That counts as our win. **Keep hitting** '
                                 f'(offline only, leave only) and push the chain to **500**. The 500th hit lands '
                                 f'on {enemy_name} only, never an outside target. Management will call the pause '
                                 f'in #war-room.', pinged=True)
        elif us_score >= warn:
            await once('warn:us', f'⏳ We are at **{us_score:,}** of {win:,}. Almost there!')
        if them_score >= win:
            if not self.state.get('them_done_at'):
                self.state['them_done_at'] = time.time()
            was_paused = bool(self.state.pop('paused_at', None))
            self.state.pop('paused_by', None)
            self._save()
            await once('free:them', f'🟢 **{enemy_name} reached {them_score:,}.** They stop hitting now. '
                                    f'**Our turn:** chain and hit until the war ends. Still **offline only** (idle 10m+ ok), **leave only**, no '
                                    f'mug, no hosp, and no flying except Switzerland rehab.'
                                    + (' The pause is over.' if was_paused else ''), pinged=True)
        elif them_score >= warn:
            await once('warn:them', f'⏳ {enemy_name} is at **{them_score:,}** of {win:,}. When they reach it, '
                                    f'they stop and it\'s our turn again.')

    async def _board(self, enemy_name, enemy, online, total, s_us, s_them, terms, now):
        ch = self._channel()
        if ch is None:
            return
        text, foot = build_board(enemy_name, enemy, online, total, s_us, s_them, terms, now)
        paused = self.state.get('paused_at')
        if paused:
            text = (f'⏸️ **PAUSED: don\'t hit {enemy_name}.** We\'re letting them reach {terms["win_score"]:,} '
                    f'(paused by {self.state.get("paused_by") or "management"} at {tct(paused)}).\n\n' + text)[:4000]
        embed = discord.Embed(title=f'⚔️ Termed war vs {enemy_name}: who can I hit?', description=text,
                              color=discord.Color.orange() if paused else discord.Color.dark_green())
        embed.set_footer(text=foot)
        mid = self.state.get('board_id')
        if mid:
            try:
                msg = await ch.fetch_message(mid)
                await msg.edit(embed=embed, view=PauseView(bool(paused)))
                return
            except discord.NotFound:
                pass
        msg = await ch.send(embed=embed, view=PauseView(bool(paused)))
        self.state['board_id'] = msg.id
        self._save()
        try:
            await msg.pin()
        except discord.HTTPException as e:
            logger.warning(f'Term war board: could not pin: {e}')

    async def _finish(self):
        """War over: the board goes, the breach card stays (Pat: keep them)."""
        ch = self._channel()
        mid = self.state.get('board_id')
        if ch is not None and mid:
            try:
                msg = await ch.fetch_message(mid)
                await msg.delete()
            except discord.HTTPException:
                pass
        logger.info(f'Term war {self.state.get("war_id")} over, board removed')
        self.state = {}
        self.end_strikes = 0
        self._save()


def _age(interaction):
    """Seconds since the click, as Discord stamped it. Discord drops an
    answer after 3s ('Unknown interaction'); this says whether the click
    reached us late or we were slow (logged on every press, 05/12/2026)."""
    try:
        return round(time.time() - interaction.created_at.timestamp(), 2)
    except Exception:
        return None


def _plain(item):
    """A breach line as plain text for a menu label (no markdown or links)."""
    import re
    t = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', item.split('\n')[0])
    return t.replace('**', '').replace('🙈 ', '(ours) ')[:100]


class ReviewView(discord.ui.View):
    """🔎 Review on the breach card (Pat 05/12/2026: 'for management to
    confirm'). Persistent: one fixed custom_id, the items are read from the
    tracker when pressed, so it keeps working after a restart."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label='Review "check this"', emoji='🔎', style=discord.ButtonStyle.secondary,
                       custom_id='termwar:review')
    async def review(self, interaction: discord.Interaction, button: discord.ui.Button):
        logger.info(f'Term war review pressed by {interaction.user}, click {_age(interaction)}s old')
        # Acknowledge first: the cheapest reply there is, so the 3s window
        # is met even on a slow moment; the real answer follows.
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not is_management(interaction):
            await interaction.followup.send('Only management can confirm breaches.', ephemeral=True)
            return
        tracker = getattr(interaction.client, 'term_war_tracker', None)
        items = ((tracker.state.get('breaches') or {}).get('check') or []) if tracker else []
        if not items:
            await interaction.followup.send('Nothing waiting in "Check this" 👍', ephemeral=True)
            return
        await interaction.followup.send('Pick one to decide:', view=_PickView(tracker, items[:25]), ephemeral=True)


class _PickView(discord.ui.View):
    def __init__(self, tracker, items):
        super().__init__(timeout=300)
        self.tracker = tracker
        self.items = items
        sel = discord.ui.Select(placeholder='Which one?', options=[
            discord.SelectOption(label=_plain(it), value=str(i)) for i, it in enumerate(items)])
        sel.callback = self.picked
        self.add_item(sel)

    async def picked(self, interaction: discord.Interaction):
        logger.info(f'Term war pick by {interaction.user}, click {_age(interaction)}s old')
        await interaction.response.defer()
        item = self.items[int(interaction.data['values'][0])]
        await interaction.edit_original_response(
            content=f'**{_plain(item)}**\n{item.split(chr(10))[-1]}\nWas this a breach? (check the attack log first)',
            view=_DecideView(self.tracker, item))


class _DecideView(discord.ui.View):
    def __init__(self, tracker, item):
        super().__init__(timeout=300)
        self.tracker = tracker
        self.item = item

    async def _do(self, interaction, confirm):
        logger.info(f'Term war decision by {interaction.user}, click {_age(interaction)}s old')
        await interaction.response.defer()
        ok = self.tracker.resolve(self.item, confirm, interaction.user.display_name)
        if ok:
            await self.tracker._log()
            logger.info(f'Term war: {interaction.user} {"confirmed" if confirm else "dismissed"}: {_plain(self.item)}')
        msg = ('✅ Marked as a breach.' if confirm else '🗑 Taken off the list.') if ok else \
            'Someone already decided that one.'
        await interaction.edit_original_response(content=msg, view=None)

    @discord.ui.button(label='Breach', emoji='✅', style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._do(interaction, True)

    @discord.ui.button(label='Not a breach', emoji='🗑', style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._do(interaction, False)


class PauseView(discord.ui.View):
    """⏸️ Pause / ▶️ Resume under the board (Pat 05/12/2026). Management says
    STOP in #war-room AND presses this, so the board shows the pause and our
    hits during it are flagged. Persistent: fixed custom_ids, state is read
    from the tracker when pressed."""

    def __init__(self, paused=False):
        super().__init__(timeout=None)
        self.remove_item(self.resume if not paused else self.pause)

    async def _set(self, interaction, on):
        logger.info(f'Term war {"pause" if on else "resume"} by {interaction.user}, click {_age(interaction)}s old')
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not is_management(interaction):
            await interaction.followup.send('Only management can pause or resume.', ephemeral=True)
            return
        tracker = getattr(interaction.client, 'term_war_tracker', None)
        if tracker is None or not tracker.state.get('war_id'):
            await interaction.followup.send('No termed war running right now.', ephemeral=True)
            return
        tracker.set_pause(on, interaction.user.display_name)
        ch = tracker._channel()
        if ch is not None:
            await ch.send(f'⏸️ **Paused by {interaction.user.display_name}:** stop hitting, we\'re letting them '
                          f'catch up.' if on else f'▶️ **Pause lifted by {interaction.user.display_name}.**')
        await interaction.followup.send('Done. The board updates within a minute.', ephemeral=True)

    @discord.ui.button(label='Pause (let them catch up)', emoji='⏸️', style=discord.ButtonStyle.secondary,
                       custom_id='termwar:pause')
    async def pause(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set(interaction, True)

    @discord.ui.button(label='Resume', emoji='▶️', style=discord.ButtonStyle.success, custom_id='termwar:resume')
    async def resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set(interaction, False)
