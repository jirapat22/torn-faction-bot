"""
Strike Ledger

The bot already detected every rule break it can see; what it never did was
*record* one. Every alert was a message, so "how many strikes does X have?"
could only be answered by scrolling a channel. This module is the missing
half: a durable per-member ledger, and a candidate -> human click -> strike
flow so nothing is ever recorded without someone deciding it.

A candidate offers three mutually exclusive choices, and whoever clicked is
shown on the resolved message:

  Strike, bot tells them   - recorded, DM sent, and the DM's exact text is
                             echoed into the channel so management can see
                             what the member was actually told
  Strike, I'll tell them   - recorded and flagged AWAITING NOTICE, so a strike
                             cannot quietly exist that nobody ever delivered.
                             The message keeps a "Mark as told" button.
  Dismiss                  - no strike, remembered so the same daily detection
                             stops re-raising it every morning

Three stores, all in data/strikes.json:

  strikes   - issued strikes, the ledger itself
  pending   - candidates posted but not yet actioned, keyed so the button can
              find its details after a restart (a Discord custom_id is capped
              at 100 chars and cannot carry a reason string)
  dismissed - candidates management said no to
"""

import time
import uuid
import logging

import discord

from utils.helpers import load_json, save_json, create_embed, plural, verb
from config import (
    STRIKE_EXPIRY_DAYS,
    STRIKE_DIGEST_WEEKDAY,
    STRIKES_CHANNEL_ID,
    EMBED_COLOR_WARNING,
    EMBED_COLOR_SUCCESS,
    EMBED_COLOR_CRITICAL,
)

logger = logging.getLogger(__name__)

STRIKE_TYPES = {
    'inactive': 'Offline with no notice',
    'war_offline': 'Offline during a war',
    'war_nohits': 'No hits in a war',
    'war_farmed': 'Farmed while offline, not turtled',
    'war_bleeding': 'Kept bleeding points after a warning',
    'prewar_offline': 'Offline before a war started',
    'oc': 'Not in an organised crime',
    'bonus': 'Bonus hit on a non-enemy',
    'mug_faction': 'Mugged a faction mate',
    'mug_opp': 'Mugged the opponent',
    'trial': 'Missed the level 15 deadline',
    'chain': 'Missed the chain minimum',
    'conduct': 'Conduct',
    'other': 'Other',
}


# What #faction-edicts promises a struck member, word for word: strike 1 is a
# warning, 2 is the final warning, 3 puts removal to a management vote. The DM
# used to say none of that, so somebody on their second strike had no way to
# tell they were one away from a vote - which is the whole point of writing a
# ladder down.
STRIKE_LADDER = {
    1: 'This is **strike 1 of 3** - a warning.',
    2: 'This is **strike 2 of 3** - your final warning.',
}
STRIKE_LADDER_LAST = ('This is **strike 3**. Management now votes on whether '
                      'you stay in the faction.')


# A candidate nobody has clicked in this long is dropped so it can be raised
# afresh; a dismissal is remembered this long, then forgotten.
PENDING_DAYS = 14
DISMISSED_DAYS = 180


# How the clearing rule reads wherever a strike is shown. One place, so the
# DM, the issued message and /strikes cannot drift apart again.
CLEARS_NOTE = (f'Strikes clear after {STRIKE_EXPIRY_DAYS} days with no new '
               f'strikes.')


def dm_text(stype, reason, total=None):
    """
    The message a struck member receives. Built in one place because the
    channel echoes it verbatim - management should see exactly what was sent,
    not a paraphrase that could drift from it.

    total is how many strikes they hold INCLUDING this one. Left as None the
    ladder line is omitted rather than guessed: a wrong position here is worse
    than no position, because the member would plan around it.
    """
    ladder = ''
    if total:
        ladder = (STRIKE_LADDER.get(total) or STRIKE_LADDER_LAST) + '\n\n'
    return (f'**{STRIKE_TYPES.get(stype, stype)}**\n\n{reason}\n\n'
            f'{ladder}'
            f'{CLEARS_NOTE} Think this one is unfair? Appeal to the leader.')


class StrikeManager:
    def __init__(self, bot=None):
        self.bot = bot
        self.file = 'data/strikes.json'
        self.strikes = []
        self.pending = {}
        self.dismissed = {}
        # Torn ids currently in the faction, refreshed by the daily check.
        # None until then: unknown, so nobody is tagged as having left.
        self.roster_ids = None

    # ---------- persistence ----------

    async def load(self):
        data = load_json(self.file, default={})
        if not isinstance(data, dict):
            data = {}
        self.strikes = data.get('strikes', []) or []
        self.pending = data.get('pending', {}) or {}
        self.dismissed = data.get('dismissed', {}) or {}
        if self._prune():
            await self.save()
        logger.info(f'Strikes: {len(self.active())} active, '
                    f'{len(self.awaiting_notice())} awaiting notice, '
                    f'{len(self.pending)} pending, {len(self.dismissed)} dismissed')

    def _prune(self, now=None):
        """
        Forget candidates nobody will ever act on. Returns True if anything
        went.

        A pending candidate blocks the same thing being raised again, so one
        whose message was deleted or simply ignored for PENDING_DAYS used to
        silence that member's check for good. Dropping it lets the next daily
        run post a fresh one. Dismissals are kept far longer (they are the
        record of a decision) but not forever.
        """
        now = time.time() if now is None else now
        gone = 0
        for k in [k for k, v in self.pending.items()
                  if now - (v or {}).get('created', now) > PENDING_DAYS * 86400]:
            del self.pending[k]
            gone += 1
        for k in [k for k, ts in self.dismissed.items()
                  if not k.startswith('_') and isinstance(ts, (int, float))
                  and now - ts > DISMISSED_DAYS * 86400]:
            del self.dismissed[k]
            gone += 1
        if gone:
            logger.info(f'Strikes: pruned {gone} stale candidate/dismissal record(s)')
        return bool(gone)

    async def save(self):
        save_json(self.file, {
            'strikes': self.strikes,
            'pending': self.pending,
            'dismissed': self.dismissed,
        })

    # ---------- the ledger ----------

    def active(self, torn_id=None, now=None):
        """
        Strikes that still count. Expiry is computed on READ rather than by
        deleting rows, so a strike that aged out is still in the file and the
        history stays auditable.

        The rule is "strikes clear after 60 days with NO NEW STRIKES", so the
        clock is per member, not per strike: a second strike on day 50 keeps
        the first one alive too, and both clear together 60 days after the
        last. Each strike used to expire on its own 60 days after it was
        issued, which let a strike 1 vanish under a fresh strike 2 and put
        somebody on their "final warning" back to a "warning".
        """
        now = time.time() if now is None else now
        window = STRIKE_EXPIRY_DAYS * 86400
        by_member = {}
        for s in self.strikes:
            if s.get('status') != 'active':
                continue  # removed strikes never count, nor keep others alive
            if torn_id is not None and str(s.get('torn_id')) != str(torn_id):
                continue
            by_member.setdefault(str(s.get('torn_id')), []).append(s)
        out = []
        for recs in by_member.values():
            recs.sort(key=lambda r: r.get('issued_at', 0))
            if now - recs[-1].get('issued_at', 0) >= window:
                continue  # 60 clean days since their latest: all cleared
            # Walk back from the latest; a clean 60-day gap between two
            # strikes means everything before it had already cleared.
            keep = [recs[-1]]
            for older, newer in zip(reversed(recs[:-1]), reversed(recs[1:])):
                if newer.get('issued_at', 0) - older.get('issued_at', 0) >= window:
                    break
                keep.append(older)
            out.extend(keep)
        return sorted(out, key=lambda r: r.get('issued_at', 0))

    def clears_at(self, torn_id):
        """When this member's strikes all clear, or None with none active."""
        act = self.active(torn_id)
        if not act:
            return None
        return max(s.get('issued_at', 0) for s in act) + STRIKE_EXPIRY_DAYS * 86400

    def history(self, torn_id):
        return [s for s in self.strikes if str(s.get('torn_id')) == str(torn_id)]

    def awaiting_notice(self):
        """
        Active strikes someone took on to deliver personally and has not yet
        marked as told. Without this a "I'll message them" click would be
        indistinguishable from a member who was never actually informed.
        """
        return [s for s in self.active() if s.get('notified') == 'pending']

    def add(self, torn_id, torn_name, stype, reason, issued_by='bot',
            context='', notified='bot'):
        rec = {
            'id': uuid.uuid4().hex[:8],
            'torn_id': str(torn_id),
            'torn_name': torn_name,
            'type': stype,
            'reason': reason,
            'context': str(context),
            'issued_at': time.time(),
            'issued_by': issued_by,
            'notified': notified,      # 'bot' | 'pending' | 'done'
            'status': 'active',
        }
        self.strikes.append(rec)
        return rec

    def get(self, strike_id):
        for s in self.strikes:
            if s.get('id') == strike_id:
                return s
        return None

    def remove(self, strike_id, removed_by):
        for s in self.strikes:
            if s.get('id') == strike_id and s.get('status') == 'active':
                s['status'] = 'removed'
                s['removed_by'] = removed_by
                s['removed_at'] = time.time()
                # Removing is a decision about this case, like a dismissal.
                # Without remembering it the daily check raised the very same
                # thing again the next morning.
                self.dismissed[self.key_for(s.get('type'), s.get('torn_id'),
                                            s.get('context', ''))] = time.time()
                return s
        return None

    def clear_left(self, roster_ids, now=None):
        """
        Clear every active strike held by someone no longer in the faction,
        and drop their open candidates. Returns the cleared strikes.

        Pat, 06/11/2026: "if they are removed from faction, clear them".
        Marked removed (not deleted), so the record of what happened stays.
        Not remembered as a dismissal: leaving is not a decision about the
        case, and a returning member starts clean anyway.

        roster_ids must come from a SUCCESSFUL roster read. An empty set is
        refused outright, because "Torn returned nobody" clearing the whole
        ledger is the None-vs-empty trap in its most expensive form.
        """
        if not roster_ids:
            return []
        now = now or time.time()
        cleared = []
        for s in self.strikes:
            if s.get('status') != 'active' or str(s.get('torn_id')) in roster_ids:
                continue
            s['status'] = 'removed'
            s['removed_by'] = 'left the faction (auto)'
            s['removed_at'] = now
            cleared.append(s)
        for key in [k for k, c in self.pending.items()
                    if str((c or {}).get('torn_id')) not in roster_ids]:
            del self.pending[key]
        return cleared

    def mark_told(self, strike_id, by):
        s = self.get(strike_id)
        if not s or s.get('notified') != 'pending':
            return None
        s['notified'] = 'done'
        s['notified_by'] = by
        s['notified_at'] = time.time()
        return s

    def follow_renames(self, names):
        """
        Put members' current Torn names on their strike records and candidates.
        names: {torn_id: current name} from a SUCCESSFUL roster read.
        Returns how many records changed (the caller saves when > 0).

        Records keep the name from the day they were written, so a renamed
        member stayed on the old one in the digest and /strikes: Pie_man
        [3340684] showed as "3340684" in the 12/12/2026 digest. The torn_id is
        the real key; the name is only for display, so updating it is safe.
        A blank name never overwrites a real one.
        """
        changed = 0
        recs = list(self.strikes) + [c for c in self.pending.values() if isinstance(c, dict)]
        for rec in recs:
            name = (names.get(str(rec.get('torn_id'))) or '').strip()
            if name and rec.get('torn_name') != name:
                rec['torn_name'] = name
                changed += 1
        return changed

    def counts(self):
        out = {}
        for s in self.active():
            tid = str(s['torn_id'])
            name, n = out.get(tid, (s.get('torn_name', tid), 0))
            out[tid] = (s.get('torn_name', name), n + 1)
        return out

    # ---------- candidates ----------

    @staticmethod
    def key_for(stype, torn_id, context=''):
        """
        Identity of a candidate. The context separates things that can
        legitimately recur: a war candidate is per war, so the same member can
        be raised again next war, but a daily one uses a stable context and
        therefore stays dismissed.
        """
        return f'{stype}:{torn_id}:{context}'

    def is_open(self, stype, torn_id, context=''):
        key = self.key_for(stype, torn_id, context)
        if key.startswith('_'):
            return False  # bookkeeping keys are not candidates
        if key in self.pending or key in self.dismissed:
            return False
        for s in self.active(torn_id):
            if s.get('type') == stype and str(s.get('context', '')) == str(context):
                return False
        return True

    def discord_id_for(self, torn_id):
        vs = getattr(self, 'verification_system', None)
        for discord_id, rec in (getattr(vs, 'verified_users', None) or {}).items():
            if str((rec or {}).get('torn_id')) == str(torn_id):
                return str(discord_id)
        return None

    async def post_candidate(self, torn_id, torn_name, stype, reason,
                             context='', channel=None):
        """
        Post one candidate with its three choices. Returns True if posted.

        One message per candidate rather than a list embed, because each needs
        its own decision - and an actioned message edits itself into its
        outcome, so the channel is a worklist that empties rather than a log
        that only grows.
        """
        if not self.bot:
            return False
        if not self.is_open(stype, torn_id, context):
            return False

        channel = channel or self.bot.get_channel(STRIKES_CHANNEL_ID)
        if not channel:
            logger.warning('Strikes: no channel configured for candidates')
            return False

        key = self.key_for(stype, torn_id, context)
        self.pending[key] = {
            'torn_id': str(torn_id),
            'torn_name': torn_name,
            'type': stype,
            'reason': reason,
            'context': str(context),
            'created': time.time(),
        }
        await self.save()

        prior = len(self.active(torn_id))
        # Only worth saying when there IS a record. "0 active strike(s)
        # already" is noise on what is usually a first offence, and it buries
        # the line that matters when somebody genuinely is a repeat.
        history = (f'{plural(prior, "active strike")} already. ' if prior else '')
        embed = create_embed(
            title=f'⚖️ {STRIKE_TYPES.get(stype, stype)}',
            description=(f'**{torn_name}** '
                         f'[profile](<https://www.torn.com/profiles.php?XID={torn_id}>)\n\n'
                         f'{reason}\n\n'
                         f'-# {history}Pick one: nothing is recorded '
                         f'until you do.'),
            color=EMBED_COLOR_WARNING,
        )
        try:
            await channel.send(embed=embed, view=StrikeActionView(self, key))
            return True
        except Exception as e:
            logger.error(f'Strikes: failed to post candidate {key}: {e}')
            self.pending.pop(key, None)
            await self.save()
            return False

    async def send_dm(self, torn_id, stype, reason):
        """
        DM the member. Returns (sent, text).

        A failed DM is ordinary - plenty of people block DMs from servers - so
        it is reported to the channel and never raised.
        """
        # Counted here, not passed in: the caller records the strike before
        # sending, so this read already includes the new one.
        text = dm_text(stype, reason, total=len(self.active(torn_id)))
        discord_id = self.discord_id_for(torn_id)
        if not discord_id:
            return False, text
        try:
            user = await self.bot.fetch_user(int(discord_id))
            await user.send(embed=create_embed(
                title='⚖️ You have received a strike',
                description=text,
                color=EMBED_COLOR_CRITICAL))
            return True, text
        except Exception as e:
            logger.info(f'Strikes: could not DM {torn_id}: {e}')
            return False, text


    async def post_weekly_digest(self, channel=None, force=False):
        """
        Once a week: who holds strikes, and what for.

        Weekly rather than daily on purpose. Strikes clear after 60 clean
        days and move slowly, so a daily post would mostly repeat itself and become
        wallpaper - the thing that made the old alerts unreadable.

        Guarded by ISO week number rather than "has 7 days passed", so a
        restart cannot make it fire twice in the same week, and a week the
        bot was down is simply skipped instead of firing late.
        """
        import datetime as _dt
        if not self.bot:
            return False
        now = _dt.datetime.now(_dt.timezone.utc)
        year, week, weekday = now.isocalendar()
        stamp = f'{year}-W{week:02d}'

        if not force:
            if weekday - 1 != STRIKE_DIGEST_WEEKDAY:
                return False
            if self.dismissed.get('_digest') == stamp:
                return False

        channel = channel or self.bot.get_channel(STRIKES_CHANNEL_ID)
        if not channel:
            return False

        counts = self.counts()
        by_member = {}
        for s in self.active():
            by_member.setdefault(str(s['torn_id']), []).append(s)

        if counts:
            rows = []
            for tid, recs in sorted(by_member.items(),
                                    key=lambda kv: -len(kv[1])):
                name = recs[0].get('torn_name', tid)
                kinds = {}
                for r in recs:
                    k = STRIKE_TYPES.get(r['type'], r['type'])
                    kinds[k] = kinds.get(k, 0) + 1
                detail = ', '.join(f'{v}x {k}' if v > 1 else k
                                   for k, v in sorted(kinds.items()))
                rows.append(f'**{name}**{left_tag(tid, self.roster_ids)} '
                            f'\u00b7 {len(recs)}\n-# {detail}')
            body = '\n'.join(rows)
            desc = (f'{plural(len(counts), "member")} {verb(len(counts), "holds", "hold")} '
                    f'{plural(len(self.active()), "active strike")}.\n\n{body}')
            pend = len(self.pending)
            wait = len(self.awaiting_notice())
            if pend or wait:
                desc += (f'\n\n-# {plural(pend, "candidate")} waiting on a decision, '
                         f'{plural(wait, "strike")} nobody has told the member about.')
            colour = EMBED_COLOR_WARNING
        else:
            # Nothing to report, so report nothing. A weekly "nobody has a
            # strike" post is a message that is never worth opening, and the
            # week is still stamped so this does not retry all day.
            self.dismissed['_digest'] = stamp
            await self.save()
            logger.info(f'Weekly strike digest {stamp}: nothing active, '
                        f'staying quiet')
            return False

        try:
            await channel.send(embed=create_embed(
                title=f'\u2696\ufe0f Weekly strike digest \u00b7 {stamp}',
                description=desc[:4000], color=colour))
        except Exception as e:
            logger.error(f'Strike digest failed: {e}')
            return False

        # Stored alongside dismissals so it shares their persistence; the
        # underscore key cannot collide with a real candidate key, which is
        # always "type:torn_id:context".
        self.dismissed['_digest'] = stamp
        await self.save()
        logger.info(f'Posted weekly strike digest {stamp}')
        return True


def left_tag(tid, roster_ids):
    """' (left the faction)' when we KNOW they are gone, else ''."""
    if roster_ids is None or str(tid) in roster_ids:
        return ''
    return ' (left the faction)'


def ledger_summary(manager, reason_len=70, roster_ids=None):
    """
    The /strikes All body: who holds strikes, WHAT FOR, and when they clear.
    Pure (reads the manager only), so it can be tested without Discord.

    It used to list names and counts only, so "what did they do?" meant
    opening each member one by one.
    """
    by_member = {}
    for st in manager.active():
        by_member.setdefault(str(st['torn_id']), []).append(st)
    blocks = []
    for tid, recs in sorted(by_member.items(), key=lambda kv: (-len(kv[1]), kv[1][-1].get('torn_name', ''))):
        name = recs[-1].get('torn_name', tid)
        clears = manager.clears_at(tid)
        roster = manager.roster_ids if roster_ids is None else roster_ids
        head = (f'**{name}**{left_tag(tid, roster)} \u00b7 {len(recs)} active'
                + (f' \u00b7 clears <t:{int(clears)}:R>' if clears else ''))
        rows = []
        for st in recs:
            reason = (st.get('reason') or '').strip().replace('\n', ' ')
            if len(reason) > reason_len:
                reason = reason[:reason_len - 1].rstrip() + '\u2026'
            told = ' \u23f3 not told yet' if st.get('notified') == 'pending' else ''
            rows.append(f'`{st["id"]}` {STRIKE_TYPES.get(st["type"], st["type"])} '
                        f'<t:{int(st.get("issued_at", 0))}:d>{told}\n-# {reason}')
        blocks.append(head + '\n' + '\n'.join(rows))
    return '\n\n'.join(blocks)


def find_torn_id(manager, text):
    """
    A Torn id from what management typed: an id, or a name already in the
    ledger (case-insensitive). Lets /strikes look up someone who has left
    Discord or never registered, which a Discord member picker cannot.
    """
    text = (text or '').strip()
    if not text:
        return None
    digits = text.strip('[]')
    if digits.isdigit():
        return digits
    for st in reversed(manager.strikes):
        if (st.get('torn_name') or '').lower() == text.lower():
            return str(st.get('torn_id'))
    return None


class StrikeActionView(discord.ui.View):
    """
    The three choices on a candidate.

    Persistent (timeout=None) and keyed entirely by custom_id, because after a
    restart Discord hands back only that string - the candidate's details are
    looked up from `pending` rather than carried in the id, which could not
    hold them anyway inside 100 characters.
    """

    def __init__(self, manager, key=None):
        super().__init__(timeout=None)
        self.manager = manager
        if key is not None:
            self.add_item(StrikeChoice(manager, key, 'bot'))
            self.add_item(StrikeChoice(manager, key, 'self'))
            self.add_item(StrikeChoice(manager, key, 'dismiss'))


class StrikeChoice(discord.ui.Button):
    LABELS = {
        'bot': ('Strike · bot tells them', discord.ButtonStyle.danger),
        'self': ("Strike · I'll tell them", discord.ButtonStyle.primary),
        'dismiss': ('Dismiss', discord.ButtonStyle.secondary),
    }
    CODES = {'bot': 'b', 'self': 's', 'dismiss': 'd'}

    def __init__(self, manager, key, choice):
        label, style = self.LABELS[choice]
        super().__init__(label=label, style=style,
                         custom_id=f'st:{self.CODES[choice]}:{key}'[:100])
        self.manager = manager
        self.key = key
        self.choice = choice

    async def callback(self, interaction: discord.Interaction):
        from utils.helpers import is_management
        if not is_management(interaction):
            await interaction.response.send_message(
                'Only management can action a strike.', ephemeral=True)
            return

        m = self.manager
        cand = m.pending.pop(self.key, None)
        if cand is None:
            await interaction.response.send_message(
                'This one was already actioned.', ephemeral=True)
            return

        actor = interaction.user.display_name
        label = STRIKE_TYPES.get(cand['type'], cand['type'])

        if self.choice == 'dismiss':
            m.dismissed[self.key] = time.time()
            await m.save()
            await interaction.response.edit_message(embed=create_embed(
                title=f'✅ Dismissed · {label}',
                description=(f'**{cand["torn_name"]}**\n\n{cand["reason"]}\n\n'
                             f'-# Dismissed by **{actor}**. Not recorded, and '
                             f'will not be raised again for this.'),
                color=EMBED_COLOR_SUCCESS), view=None)
            return

        notified = 'bot' if self.choice == 'bot' else 'pending'
        rec = m.add(cand['torn_id'], cand['torn_name'], cand['type'],
                    cand['reason'], issued_by=actor,
                    context=cand.get('context', ''), notified=notified)
        await m.save()
        total = len(m.active(cand['torn_id']))

        if self.choice == 'bot':
            # Answer Discord first: it allows 3 seconds, and fetching the user
            # plus sending a DM can take longer. The strike was already
            # recorded, so a timeout here showed "interaction failed" on a
            # strike that had in fact gone through.
            await interaction.response.defer()
            sent, text = await m.send_dm(cand['torn_id'], cand['type'],
                                         cand['reason'])
            mention = m.discord_id_for(cand['torn_id'])
            who = f'<@{mention}>' if mention else f'**{cand["torn_name"]}**'
            if sent:
                await interaction.edit_original_response(embed=create_embed(
                    title=f'\U0001f534 Strike issued \u00b7 {label}',
                    description=(f'**{cand["torn_name"]}** \u00b7 `{rec["id"]}`\n\n'
                                 f'{cand["reason"]}\n\n'
                                 f'-# Issued by **{actor}**, bot notified. '
                                 f'{plural(total, "active strike")}. {CLEARS_NOTE}'),
                    color=EMBED_COLOR_CRITICAL), view=None)
                head = f'\U0001f4e8 DM sent to {who}:'
            else:
                # Nobody has told them, so it must show as outstanding. It
                # used to stay marked "bot notified" while the message itself
                # said they still needed telling, so it never reached the
                # Awaiting list and could be forgotten.
                rec['notified'] = 'pending'
                await m.save()
                await interaction.edit_original_response(embed=create_embed(
                    title=f'\U0001f534 Strike issued \u00b7 {label}',
                    description=(f'**{cand["torn_name"]}** \u00b7 `{rec["id"]}`\n\n'
                                 f'{cand["reason"]}\n\n'
                                 f'**The DM did not go through, so somebody has '
                                 f'to tell them.**\n'
                                 f'-# Issued by **{actor}**. {plural(total, "active strike")}. '
                                 f'Click below once they know.'),
                    color=EMBED_COLOR_CRITICAL),
                    view=StrikeDeliveredView(m, rec['id']))
                head = (f'\u26a0\ufe0f Could not DM {who} (blocked, or not '
                        f'registered). This is what would have been sent:')
            # Echo the DM verbatim so management can see what was actually
            # said, not a summary of it.
            try:
                await interaction.channel.send(
                    f'{head}\n>>> {text}',
                    allowed_mentions=discord.AllowedMentions.none())
            except Exception as e:
                logger.error(f'Strikes: could not echo DM: {e}')
            return

        # 'self' - recorded, but nobody has told them yet
        await interaction.response.edit_message(embed=create_embed(
            title=f'\U0001f534 Strike issued \u00b7 {label}',
            description=(f'**{cand["torn_name"]}** \u00b7 `{rec["id"]}`\n\n'
                         f'{cand["reason"]}\n\n'
                         f'**{actor} is telling them personally.**\n'
                         f'-# Recorded and awaiting notice. {plural(total, "active strike")}. '
                         f'Click below once you have told them, so '
                         f'it stops showing as outstanding.'),
            color=EMBED_COLOR_CRITICAL),
            view=StrikeDeliveredView(m, rec['id']))


class StrikeDeliveredView(discord.ui.View):
    """One button, on a strike somebody took on to deliver personally."""

    def __init__(self, manager, strike_id=None):
        super().__init__(timeout=None)
        if strike_id is not None:
            self.add_item(MarkToldButton(manager, strike_id))


class MarkToldButton(discord.ui.Button):
    def __init__(self, manager, strike_id):
        super().__init__(label='Mark as told',
                         style=discord.ButtonStyle.success,
                         custom_id=f'st:t:{strike_id}'[:100])
        self.manager = manager
        self.strike_id = strike_id

    async def callback(self, interaction: discord.Interaction):
        from utils.helpers import is_management
        if not is_management(interaction):
            await interaction.response.send_message(
                'Management only.', ephemeral=True)
            return
        m = self.manager
        rec = m.mark_told(self.strike_id, interaction.user.display_name)
        if rec is None:
            await interaction.response.send_message(
                'Already marked, or no longer outstanding.', ephemeral=True)
            return
        await m.save()
        label = STRIKE_TYPES.get(rec['type'], rec['type'])
        await interaction.response.edit_message(embed=create_embed(
            title=f'\U0001f534 Strike issued · {label}',
            description=(f'**{rec["torn_name"]}** · `{rec["id"]}`\n\n'
                         f'{rec["reason"]}\n\n'
                         f'-# Issued by **{rec.get("issued_by")}**, told by '
                         f'**{interaction.user.display_name}**. '
                         f'{plural(len(m.active(rec["torn_id"])), "active strike")}.'),
            color=EMBED_COLOR_CRITICAL), view=None)
