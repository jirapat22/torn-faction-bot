"""
Who to stake out when a war is declared.

Adding stakeouts by hand means reading the enemy roster, deciding who matters
and typing an ID for each one - tedious enough that it mostly does not happen,
and the people worth watching are exactly the ones you find out about the
hard way.

So when a war posts, the bot names the handful worth watching and hands over
the commands ready to run. It deliberately stops at suggesting: a stakeout
costs API calls on a timer, and a bot that silently started watching eight
people would be spending that budget on its own authority.

Who is "worth watching": their strongest, measured against OUR roster rather
than in the abstract, because that is the only comparison that means
anything. The banding comes from faction.threat_bands so the watch list and
the war board can never disagree about the same enemy.
"""

import logging
import math
import os
import re
import time

import discord

from utils.helpers import create_embed, load_json, save_json, plural
from config import EMBED_COLOR_WARNING

logger = logging.getLogger(__name__)

# Enough to cover the people who actually decide a war, few enough that
# somebody will really add them. Past this it becomes a list to ignore.
SUGGEST_LIMIT = 6


def pick_targets(enemy_members, own_members, ff_data, has_ff,
                 limit=SUGGEST_LIMIT):
    """
    Pick the enemies worth a stakeout. Pure, so the choice is testable.

    Returns [(torn_id, name, level, bs_or_None, band)] worst-first, where
    band is 'AVOID' or 'CAUTION'. Soft targets are never suggested - knowing
    when somebody you can already beat wakes up is not worth an API call.

    An empty enemy roster returns [] rather than guessing. Note this reads
    the roster it is GIVEN: an unreadable one is the caller's problem to
    catch, because suggesting nobody and failing to fetch look identical
    from in here.
    """
    from features.faction import threat_bands

    if not enemy_members:
        return []

    label, _is_soft, _bench = threat_bands(own_members, ff_data, has_ff)

    rows = []
    for tid, m in enemy_members.items():
        if not isinstance(m, dict):
            continue
        name = m.get('name', f'ID:{tid}')
        lvl = m.get('level', 0) or 0
        p = (ff_data or {}).get(str(tid))
        bs = int(p['bs_estimate']) if p and p.get('bs_estimate') else None
        band = label(bs or 0, lvl)
        if band not in ('AVOID', 'CAUTION'):
            continue
        rows.append((str(tid), name, lvl, bs, band))

    # Worst first: AVOID above CAUTION, then by whatever measure we have.
    rows.sort(key=lambda r: (0 if r[4] == 'AVOID' else 1,
                             -(r[3] or 0), -r[2]))
    return rows[:limit]


def build_embed(targets, enemy_label, has_ff, war_start=None):
    """Render the suggestions. Returns None when there is nothing to say.
    The footer carries the war's start time ("starts 1795273200") so the
    buttons can still work out how long to watch after a restart."""
    if not targets:
        return None

    lines = []
    for tid, name, lvl, bs, band in targets:
        stat = f'{bs:,}' if bs else f'level {lvl}'
        lines.append(f'`{tid}` **{name}** - {band}, {stat}')

    note = ('' if has_ff else
            '\n-# No FFScouter data, so these are ranked by level. Treat the '
            'order as rough.')
    until = (f'until the war starts (<t:{int(war_start)}:R>)' if war_start else f'for {DEFAULT_WATCH_HOURS} hours')
    embed = create_embed(
        title=f'\U0001f575️ Worth watching · {enemy_label}',
        description=(
            f'The {len(targets)} enemies most likely to hurt us, measured '
            f'against our own roster.\n\n' + '\n'.join(lines) +
            f'\n\n**👀 Watch all**, or pick some in the list, to start '
            f'stakeouts {until} (management). **📊 Report** shows what we have '
            f'learned so far; the full report posts here 3 hours before the war.'
            f'\n-# A stakeout records when each one is online every 15 minutes, '
            f'which tells us their timezone, when they sleep (the time to hit '
            f'them) and when they are on.' + note),
        color=EMBED_COLOR_WARNING)
    if war_start:
        embed.set_footer(text=f'starts {int(war_start)}')
    return embed


async def post_suggestions(bot, channel_id, enemy_faction_id, enemy_label='', war_id=None, war_start=None):
    """
    Fetch both rosters, pick targets, post. Returns the number suggested,
    or None when it could not run - an unreadable enemy roster says nothing
    rather than posting an empty "nobody is dangerous".
    """
    if not bot or not channel_id or not enemy_faction_id:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None:
        logger.warning('Stakeout suggestions: channel not found')
        return None

    from utils.torn_api import (fetch_faction_members, fetch_any_faction_data,
                                fetch_ffscouter_stats)
    from config import FFSCOUTER_API_KEY

    enemy = await fetch_any_faction_data(enemy_faction_id, selections='basic')
    enemy_members = (enemy or {}).get('members') or {}
    own_members = await fetch_faction_members()
    if not enemy_members or not own_members:
        logger.warning('Stakeout suggestions: roster unreadable, skipping')
        return None

    # FFScouter is optional. Without it the bands fall back to level, which
    # is rough but still beats management picking names blind.
    ff_data = {}
    if FFSCOUTER_API_KEY:
        ff_data = await fetch_ffscouter_stats(
            list(own_members.keys()) + list(enemy_members.keys())) or {}
    has_ff = bool(ff_data)

    targets = pick_targets(enemy_members, own_members, ff_data, has_ff)
    embed = build_embed(targets, enemy_label or str(enemy_faction_id), has_ff, war_start)
    if embed is None:
        logger.info('Stakeout suggestions: nobody above our own average')
        return 0

    try:
        msg = await channel.send(embed=embed, view=ScoutView(getattr(bot, 'stakeout_manager', None), targets))
    except Exception as e:
        logger.error(f'Stakeout suggestions: post failed: {e}')
        return None
    # Remembered so the pre-war report knows which enemies and where to post.
    if war_id:
        cards = load_json(CARDS_FILE, default={}) or {}
        cards[str(war_id)] = {'channel_id': channel_id, 'message_id': getattr(msg, 'id', None),
                              'ids': [t[0] for t in targets], 'label': enemy_label, 'start': war_start}
        save_json(CARDS_FILE, cards)
    logger.info(f'Stakeout suggestions: posted {len(targets)} target(s)')
    return len(targets)


DEFAULT_WATCH_HOURS = 48
CARDS_FILE = os.path.join('data', 'scout_cards.json')


def ids_in_card(description):
    """The Torn ids listed on a suggestions card ("`123` **name** - ...")."""
    return re.findall(r'^`(\d+)`', description or '', re.M)


def watch_hours(war_start, now=None):
    """How long a stakeout from the card runs: until the war starts plus 6h
    (the opening hours matter most), at least a day, at most a week."""
    if not war_start:
        return DEFAULT_WATCH_HOURS
    from features.stakeout import MAX_HOURS_WAR
    now = now or time.time()
    return int(min(MAX_HOURS_WAR, max(24, math.ceil((int(war_start) - now) / 3600) + 6)))


def _card_start(embed):
    m = re.search(r'starts (\d+)', getattr(getattr(embed, 'footer', None), 'text', None) or '')
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------- the report

def best_hit_window(reports, span=3):
    """(start hour, end hour, how many usually offline) for the span-hour TCT
    window when the most of these enemies are usually offline, or None."""
    stats = [r['hour_stats'] for r in reports if r and r.get('hour_stats')]
    if not stats:
        return None
    off = [sum(1 for st in stats if (st.get(h) or {}).get('offline_p', 0) >= 0.6) for h in range(24)]
    best = max(range(24), key=lambda h: (sum(off[(h + k) % 24] for k in range(span)), -h))
    worst_in_window = min(off[(best + k) % 24] for k in range(span))
    return best, (best + span) % 24, worst_in_window


def enemy_lines(report, heat_row):
    """One enemy's report as short lines (an embed field value)."""
    from features.stakeout import next_occurrence_of_hour
    if not report or report.get('total_checks', 0) < 8:
        have = report.get('total_checks', 0) if report else 0
        return f'Not enough data yet ({plural(have, "check")}; needs a few hours of watching).'
    out = []
    seen = report.get('last_seen_ts')
    if report.get('inactive'):
        return ('😴 **Inactive:** offline on every check' + (f', last seen <t:{seen}:R>' if seen else '')
                + f" · {report['duration_hours']:.0f}h watched. Probably not playing right now.\n" + heat_row)
    if report.get('too_little'):
        out.append(f"⏳ Only {report.get('hours_covered', 0)}/24 hours seen so far, too early for a sleep pattern.")
    if seen:
        out.append(f'🕒 Last seen <t:{seen}:R>')
    if report.get('estimated_tz'):
        out.append(f"🌍 Likely **{report['estimated_tz']}**")
    sw = report.get('sleep_window')
    if sw:
        s, e, conf = sw
        out.append(f'💤 Usually off **{s:02d}:00-{e:02d}:00 TCT** (<t:{next_occurrence_of_hour(s)}:t> your time) '
                   f'· {conf * 100:.0f}% sure · best time to hit')
    pk = report.get('peak_online_window')
    if pk:
        s, e, conf = pk
        out.append(f'👀 Usually on **{s:02d}:00-{e:02d}:00 TCT** (<t:{next_occurrence_of_hour(s)}:t> your time)')
    out.append(f"📶 Online {report['online_pct']:.0f}% of checks · {report['duration_hours']:.0f}h of data "
               f"({report.get('hours_covered', 0)}/24 hours seen)")
    out.append(heat_row)
    return '\n'.join(out)


def report_embed(manager, ids, label):
    """The scouting report for the enemies on a card that have stakeout data,
    or None when none of them has any."""
    reports = [(tid, manager.generate_report(tid)) for tid in ids]
    reports = [(tid, r) for tid, r in reports if r]
    if not reports:
        return None
    embed = create_embed(title=f'📊 Scouting report · {label}',
                         description='', color=EMBED_COLOR_WARNING)
    usable = [r for _, r in reports if r.get('total_checks', 0) >= 8 and not r.get('inactive')
              and not r.get('too_little')]
    best = best_hit_window(usable)
    lines = []
    if best and usable:
        from features.stakeout import next_occurrence_of_hour
        s, e, n = best
        lines.append(f'🎯 **Best time to hit them:** {s:02d}:00-{e:02d}:00 TCT '
                     f'(<t:{next_occurrence_of_hour(s)}:t> your time) · '
                     f'{n} of {len(usable)} usually offline')
    lines.append(f'Watched: {plural(len(reports), "enemy", "enemies")} of {len(ids)} suggested.')
    embed.description = '\n'.join(lines)
    for tid, r in reports[:24]:
        heat = manager.format_heatmap_text(r).split('\n')[1]
        embed.add_field(name=f"{r['name']} [{tid}]", value=enemy_lines(r, heat)[:1024], inline=False)
    embed.set_footer(text='Heatmap: each square is one TCT hour, 00 to 23. 🟥 on 70%+ · 🟧 45%+ · 🟨 20%+ · '
                          '🟩 rarely · ⬛ no data. Timezones are guessed from when they sleep.')
    return embed


async def post_scout_report(bot, war_id):
    """The automatic pre-war report (wars.py calls it 3h before the start).
    True when posted, False when there was nothing to report."""
    manager = getattr(bot, 'stakeout_manager', None)
    card = (load_json(CARDS_FILE, default={}) or {}).get(str(war_id))
    if not manager or not card:
        return False
    channel = bot.get_channel(card.get('channel_id')) if bot else None
    embed = report_embed(manager, card.get('ids') or [], card.get('label') or 'enemy')
    if channel is None or embed is None:
        return False
    await channel.send(content='📊 **Scouting report** · the war starts soon', embed=embed)
    return True


# ------------------------------------------------------------------ the card

class ScoutView(discord.ui.View):
    """The buttons on a suggestions card (Pat, 01/12/2026: "watch all and some
    option to watch individual as well", and see the results before the
    war). Persistent (fixed custom_ids): the ids and the war start are read
    back from the card itself, so it still works after a restart. Watching is
    management only; the report anyone in the channel can open."""

    def __init__(self, manager=None, targets=None):
        super().__init__(timeout=None)
        self.manager = manager
        options = [discord.SelectOption(label=f'{name} ({band})'[:100], value=str(tid))
                   for tid, name, _lvl, _bs, band in (targets or [])[:25]]
        # Registered at start-up with a stand-in option: the real choices
        # come back in the interaction, whatever the stored list says.
        self.pick.options = options or [discord.SelectOption(label='-', value='0')]
        self.pick.max_values = len(self.pick.options)

    async def _watch(self, interaction, ids):
        from utils.helpers import is_management
        if not is_management(interaction):
            await interaction.response.send_message('Management only.', ephemeral=True)
            return
        if self.manager is None:
            await interaction.response.send_message('Stakeouts are not available right now.', ephemeral=True)
            return
        if not ids:
            await interaction.response.send_message('No enemies found on this card.', ephemeral=True)
            return
        await interaction.response.defer()
        from features.stakeout import MAX_HOURS_WAR
        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        hours = watch_hours(_card_start(embed))
        started, skipped = [], []
        for tid in ids:
            ok, msg, name = await self.manager.add_stakeout(tid, hours, interaction.user.id, max_hours=MAX_HOURS_WAR)
            if ok:
                started.append(name or tid)
            else:
                skipped.append(f'{tid}: {msg}')
        who = getattr(interaction.user, 'display_name', 'Someone')
        text = (f'👀 {who} started watching **{", ".join(started)}** for {hours}h.' if started
                else '👀 Nothing new started.')
        if skipped:
            text += '\n-# Skipped: ' + '; '.join(skipped)[:900]
        # Public, so the rest of management sees who is being watched.
        await interaction.followup.send(text)

    @discord.ui.button(label='Watch all', emoji='👀', style=discord.ButtonStyle.primary,
                       custom_id='stakeout:watch_all', row=0)
    async def watch_all(self, interaction, button):
        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else None
        await self._watch(interaction, ids_in_card(embed.description if embed else ''))

    @discord.ui.button(label='Report', emoji='📊', style=discord.ButtonStyle.secondary,
                       custom_id='stakeout:report', row=0)
    async def report(self, interaction, button):
        if self.manager is None:
            await interaction.response.send_message('Stakeouts are not available right now.', ephemeral=True)
            return
        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else None
        ids = ids_in_card(embed.description if embed else '')
        title = (embed.title or '').split('·', 1)[-1].strip() if embed else 'enemy'
        rep = report_embed(self.manager, ids, title)
        if rep is None:
            await interaction.response.send_message(
                'No data yet: nobody on this card is being watched. Press 👀 Watch all or pick some first.',
                ephemeral=True)
            return
        await interaction.response.send_message(embed=rep, ephemeral=True)

    @discord.ui.select(placeholder='Or pick who to watch…', custom_id='stakeout:pick', min_values=1, row=1,
                       options=[discord.SelectOption(label='-', value='0')])
    async def pick(self, interaction, select):
        await self._watch(interaction, [v for v in select.values if v != '0'])


# Old name, kept for anything that still imports it.
WatchAllView = ScoutView
