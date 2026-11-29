"""
Bot Commands Module
Defines all slash commands for the bot
"""

import discord
from discord import app_commands
from datetime import datetime, timezone
from utils.helpers import create_embed, format_timestamp, format_timestamp_with_tct, get_days_since, is_management, plural, when_tct
import time
from utils.torn_api import fetch_faction_members
from utils import torn_api
from features.event_ui import EventTypeView
from features.ask_ai import stamp_times
from config import (
    EMBED_COLOR_INFO,
    EMBED_COLOR_SUCCESS,
    EMBED_COLOR_WARNING,
    EMBED_COLOR_CRITICAL,
    ANNOUNCEMENTS_CHANNEL_ID,
    INACTIVITY_WARNING_DAYS,
    INACTIVITY_CRITICAL_DAYS,
    OC_WARNING_DAYS,
    OC_CRITICAL_DAYS,
    BOT_VERSION,
    MEMBER_COMMANDS_CHANNEL_ID,
)


import logging

logger = logging.getLogger(__name__)


def torn_down_embed(what):
    """The reply when Torn didn't answer. The status helpers return None for
    both "nothing running" and "Torn down"; saying "No Active War" during an
    outage is a confident wrong answer (None-vs-empty rule, CLAUDE.md)."""
    return create_embed(
        title="Torn didn't answer",
        description=f"Couldn't read the {what} from Torn just now, so I can't say "
                    "whether anything is running. Try again in a minute.",
        color=EMBED_COLOR_WARNING,
    )


async def read_or_down(fetch, what):
    """Run a status fetch; return (data, embed_if_torn_was_down)."""
    t0 = time.time()
    data = await fetch()
    if data is None and torn_api.torn_unreachable_since(t0):
        return None, torn_down_embed(what)
    return data, None


async def _followup(interaction, ephemeral=False, **kwargs):
    """
    interaction.followup.send, with a way out when Discord has lost the reply.

    A slow answer (the first Event board after a deploy recounts every attack
    of the event, ~72s) came back "404 Unknown Message" on 30/10/2026: the
    command worked and nobody saw it. A public reply can still go straight into
    the channel; a private one cannot, since a channel post is public.
    """
    try:
        return await interaction.followup.send(ephemeral=ephemeral, **kwargs)
    except (discord.NotFound, discord.HTTPException) as e:
        if ephemeral or interaction.channel is None:
            logger.error(f'Follow-up lost for /{interaction.command.name if interaction.command else "?"} '
                         f'({e}); private, so not reposted')
            raise
        logger.warning(f'Follow-up lost ({e}); posting to the channel instead')
        content = kwargs.pop('content', None)
        lead = f'{interaction.user.mention} asked for this:'
        kwargs['content'] = f'{lead}\n{content}' if content else lead
        # A mention in a fallback post should not ping: they are already here.
        kwargs['allowed_mentions'] = discord.AllowedMentions.none()
        return await interaction.channel.send(**kwargs)


async def setup_commands(bot, inactivity_tracker, chain_tracker=None, war_tracker=None, verification_system=None,
                         event_reminder_manager=None, role_sync_manager=None,
                         enemy_watchlist=None, stakeout_manager=None,
                         fly_tracker=None, strike_manager=None,
                         chain_event_manager=None):
    """
    Register all slash commands with the bot

    Args:
        bot: Discord bot instance
        inactivity_tracker: InactivityTracker instance
        chain_tracker: ChainTracker instance (optional, for Phase 3)
        war_tracker: WarTracker instance (optional, for Phase 4)
        verification_system: VerificationSystem instance (for unregister sync)
    """

    @bot.tree.command(name='ping', description='Check if the bot is responding')
    async def ping(interaction: discord.Interaction):
        """Simple ping command to test bot responsiveness"""
        latency = round(bot.latency * 1000)  # Convert to milliseconds

        embed = create_embed(
            title='Pong!',
            description=f'Bot is online and responding.',
            color=EMBED_COLOR_SUCCESS,
            fields=[
                {'name': 'Latency', 'value': f'{latency}ms', 'inline': True},
                {'name': 'Status', 'value': 'Operational', 'inline': True}
            ]
        )

        await interaction.response.send_message(embed=embed)

    @bot.tree.command(name='version', description='Show bot version')
    async def version(interaction: discord.Interaction):
        """Show bot version"""
        embed = create_embed(
            title='Bot Version',
            description='Ascended Punks Faction Bot',
            color=EMBED_COLOR_INFO,
            fields=[
                {'name': 'Version', 'value': BOT_VERSION, 'inline': True},
            ]
        )
        await interaction.response.send_message(embed=embed)

    # Note: /register command moved to features/verification.py for better verification system

    @bot.tree.command(name='unregister', description='Unlink your Discord account from your Torn ID')
    async def unregister(interaction: discord.Interaction):
        """Unregister Discord user (remove Torn ID link from all databases)"""
        discord_id = str(interaction.user.id)
        # Removing the role is a Discord call that can be rate limited; answer
        # within Discord's 3 seconds first (audit 28/11/2026).
        await interaction.response.defer(ephemeral=True)

        # Remove from both databases and remove verified role
        if verification_system:
            success = await verification_system.unregister_user(discord_id, guild=interaction.guild)
        else:
            success = await inactivity_tracker.unregister_user(interaction.user.id)

        if success:
            embed = create_embed(
                title='Unregistered',
                description='Your Torn ID has been unlinked and your verified role has been removed.\n'
                           'You can use `/register` again with the correct Torn ID.',
                color=EMBED_COLOR_SUCCESS
            )
        else:
            embed = create_embed(
                title='Not Registered',
                description='You don\'t have a Torn ID linked to your account.',
                color=EMBED_COLOR_INFO
            )

        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(name='status', description='Show bot and inactivity tracking status')
    async def status(interaction: discord.Interaction):
        """Show current inactivity tracking statistics"""
        # Defer response since this might take a moment
        await interaction.response.defer()

        guild = interaction.guild

        if not guild:
            await interaction.followup.send('Error: Could not access server information')
            return

        # Count members
        total_members = len([m for m in guild.members if not m.bot])
        registered_members = inactivity_tracker.get_registered_count()
        unregistered_members = total_members - registered_members

        # Calculate uptime
        if hasattr(bot, 'start_time'):
            delta = datetime.now(timezone.utc) - bot.start_time
            uptime_str = str(delta).split('.')[0]  # Remove microseconds
        else:
            uptime_str = 'Unknown'

        # Build status message
        embed = create_embed(
            title='Bot Status',
            description='Torn faction inactivity tracking system',
            color=EMBED_COLOR_INFO,
            fields=[
                {'name': 'Version', 'value': BOT_VERSION, 'inline': True},
                {'name': 'Total Discord Members', 'value': str(total_members), 'inline': True},
                {'name': 'Registered Members', 'value': str(registered_members), 'inline': True},
                {'name': 'Unregistered Members', 'value': str(unregistered_members), 'inline': True},
                {'name': 'Uptime', 'value': uptime_str, 'inline': False},
                {'name': 'Tracking Method', 'value': 'Torn API (last_action)', 'inline': False},
                {'name': 'How to Register', 'value': 'Use `/register <torn_id>`', 'inline': False}
            ]
        )

        await interaction.followup.send(embed=embed)

    @bot.tree.command(name='help', description='Show bot commands and usage')
    async def help(interaction: discord.Interaction):
        """Show available commands and basic help"""
        embed = create_embed(
            title='Ascended Punks Bot - Commands',
            description=('Type `/` and pick a command from the menu. Members: the full list, with '
                         'which channel each one works in, is pinned in '
                         + (f'<#{MEMBER_COMMANDS_CHANNEL_ID}>' if MEMBER_COMMANDS_CHANNEL_ID else '#commands-the-punk')
                         + '. Commands marked Management only work for management.'),
            color=EMBED_COLOR_INFO,
            fields=[
                {
                    'name': 'Member',
                    'value': (
                        '`/ping` - Check bot status\n'
                        '`/register <id>` - Link Torn account\n'
                        '`/unregister` - Unlink account\n'
                        '`/whois <user>` - Look up Torn ID\n'
                        '`/myactivity` - Check your activity\n'
                        '`/status` - Bot stats\n'
                        '`/version` - Show bot version'
                    ),
                    'inline': False,
                },
                {
                    'name': 'Chain & War',
                    'value': (
                        '`/chain` - Chain status / report / board / event\n'
                        '`/war` - War status / board / xan / history / trends\n'
                        '`/avail` - Availability polls (setup / summary / mine / list / delete)\n'
                        '`/target` - Target board: add / remove / list\n'
                        '`/tct_now` - Torn City Time right now'
                    ),
                    'inline': False,
                },
                {
                    'name': 'Intel (Management)',
                    'value': (
                        '`/faction compare|stats <id>` - Compare / analyse a faction\n'
                        '`/enemy watchlist` - War enemy watchlist\n'
                        '`/enemy stakeout` - Track enemy activity / behavior\n'
                        ''
                    ),
                    'inline': False,
                },
                {
                    'name': 'Management',
                    'value': (
                        '`/strikes` - Strike ledger and decisions\n'
                        '`/rules` - Edit the rulebook posts\n'
                        '`/announce` - Post announcement\n'
                        '`/createevent` - Schedule event\n'
                        '`/verify` - Verification tools\n'
                        '`/rolesync` - Sync Torn positions to Discord roles\n'
                        '`/test <feature>` - Manually trigger a background check\n'
                        '`@bot <question>` - Ask about members in plain English, '
                        'e.g. "how active was X?" (any channel; answers are public)'
                    ),
                    'inline': False,
                },
            ]
        )
        # Only the asker sees it: a public /help pushed real chat up the
        # channel for everyone, and most of the list is management-only.
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name='myactivity', description='Check your Torn activity status')
    async def myactivity(interaction: discord.Interaction):
        """Show the user's own activity information from Torn"""
        await interaction.response.defer(ephemeral=True)

        # Check if user is registered
        torn_id = inactivity_tracker.get_torn_id(interaction.user.id)

        if not torn_id:
            embed = create_embed(
                title='Not Registered',
                description='You haven\'t linked your Torn ID yet!',
                color=EMBED_COLOR_WARNING,
                fields=[
                    {'name': 'How to Register', 'value': 'Use `/register <torn_id>` to link your account', 'inline': False}
                ]
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # Fetch Torn data
        members = await fetch_faction_members()

        if not members:
            embed = create_embed(
                title='API Error',
                description='Could not connect to Torn API. Please try again later.',
                color=EMBED_COLOR_CRITICAL
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # Get user's Torn data
        torn_member = members.get(torn_id)

        if not torn_member:
            embed = create_embed(
                title='Error',
                description=f'Torn ID {torn_id} not found in faction. You may have left the faction.',
                color=EMBED_COLOR_CRITICAL
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # Extract data
        torn_name = torn_member.get('name', 'Unknown')
        torn_level = torn_member.get('level', '?')
        last_action_data = torn_member.get('last_action', {})
        last_action_timestamp = last_action_data.get('timestamp')
        last_action_status = last_action_data.get('status', 'Unknown')

        if not last_action_timestamp:
            embed = create_embed(
                title='No Data',
                description='No activity data available for your Torn account.',
                color=EMBED_COLOR_WARNING
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # Calculate days inactive
        days_inactive = get_days_since(last_action_timestamp)

        # Choose appropriate color and status
        if days_inactive >= 5:
            color = EMBED_COLOR_CRITICAL
            status = f'Critical - {days_inactive} days inactive'
        elif days_inactive >= 3:
            color = EMBED_COLOR_WARNING
            status = f'Warning - {days_inactive} days inactive'
        else:
            color = EMBED_COLOR_SUCCESS
            status = 'Active'

        embed = create_embed(
            title=f'Your Torn Activity: {torn_name}',
            description=f'Level {torn_level} - [View Profile](https://www.torn.com/profiles.php?XID={torn_id})',
            color=color,
            fields=[
                {'name': 'Status', 'value': status, 'inline': False},
                {'name': 'Days Since Last Action', 'value': str(days_inactive), 'inline': True},
                {'name': 'Last Action', 'value': format_timestamp(last_action_timestamp, 'R'), 'inline': True},
                {'name': 'Last Action Status', 'value': last_action_status, 'inline': False}
            ]
        )

        await interaction.followup.send(embed=embed, ephemeral=True)

    # Note: /whois command moved to features/verification.py
    # Note: /registered command removed - use /verify stats instead

    # ===== CHAIN COMMAND (Phase 3) =====

    async def _chain_event(interaction, action, hours, minimum, target,
                           name, start='', started_ago=0):
        """
        The /chain event actions. Split out because the four of them need the
        event manager and the plain chain views do not.
        """
        from features.chain_events import (PresetView, ShortfallView,
                                           progress_embed, shortfall,
                                           DEFAULT_MINIMUM)
        import time as _time

        if not chain_event_manager:
            await interaction.response.send_message(
                'Chain events are not set up on this bot.', ephemeral=True)
            return

        mgmt_only = action in ('event_start', 'event_end', 'event_cancel',
                               'event_board')
        if mgmt_only and not is_management(interaction):
            await interaction.response.send_message(
                embed=create_embed(title='Permission Denied',
                                   description='Management only.',
                                   color=EMBED_COLOR_CRITICAL),
                ephemeral=True)
            return

        # ---- start ----
        if action == 'event_start':
            running = chain_event_manager.active() or chain_event_manager.pending()
            if running:
                word = ('is already running' if running.get('status') == 'running'
                        else 'is already scheduled')
                await interaction.response.send_message(
                    f'**{running["name"]}** {word}. End or cancel it first '
                    f'with `/chain view:"Event end"`.', ephemeral=True)
                return
            label = name.strip() or _time.strftime('%d %b chain event')
            mn = minimum or DEFAULT_MINIMUM

            # An explicit start time, in the future or the recent past.
            if start or started_ago:
                from features.chain_events import (parse_tct,
                                                   EVENT_EARLIEST_TCT_HOUR)
                if start:
                    when, err = parse_tct(start)
                    if err:
                        await interaction.response.send_message(
                            f'⚠️ {err}', ephemeral=True)
                        return
                else:
                    when = _time.time() - abs(int(started_ago)) * 3600
                ev, notes = chain_event_manager.start(
                    label, when, hours or 24, minimum=mn, target=target)
                if not ev:
                    await interaction.response.send_message(
                        '⚠️ ' + ' '.join(notes), ephemeral=True)
                    return
                from datetime import datetime, timezone
                s = datetime.fromtimestamp(int(ev['start']), timezone.utc)
                e = datetime.fromtimestamp(int(ev['end']), timezone.utc)
                when_word = ('Scheduled' if ev['status'] == 'scheduled'
                             else 'Started')
                msg = (f"⛓️ **{ev['name']}** {when_word.lower()}\n"
                       f"Counting {when_tct(ev['start'])}\nto {when_tct(ev['end'])}\n"
                       f" · minimum **{mn}** each")
                if ev['status'] == 'scheduled':
                    msg += (f"\nI will announce it in the chain channel when "
                            f"it begins.")
                # The one mistake that quietly costs members their hits.
                if s.hour > EVENT_EARLIEST_TCT_HOUR:
                    msg += (f"\n\n⚠️ Halloween events can start from "
                            f"**{EVENT_EARLIEST_TCT_HOUR:02d}:00 TCT**, and "
                            f"this window opens at **{s:%H:%M}**. Anyone who "
                            f"began earlier loses those hits off their total. "
                            f"Cancel and restart at "
                            f"`{s:%d-%m-%Y} {EVENT_EARLIEST_TCT_HOUR:02d}:00` "
                            f"if you want everyone's counted.")
                if notes:
                    msg += '\n-# ' + ' · '.join(notes)
                await interaction.response.send_message(msg, ephemeral=True)
                return

            if hours:
                ev, notes = chain_event_manager.start(
                    label, _time.time(), hours, minimum=mn, target=target)
                if not ev:
                    await interaction.response.send_message(
                        '⚠️ ' + ' '.join(notes), ephemeral=True)
                    return
                extra = ('\n-# ' + ' · '.join(notes)) if notes else ''
                await interaction.response.send_message(
                    f"⛓️ **{ev['name']}** started - running "
                    f"**{hours}h**, minimum **{mn}** hits each.{extra}")
                return
            # No hours given: offer the presets so nothing has to be typed.
            await interaction.response.send_message(
                f'Starting **{label}** · minimum **{mn}** hits each.',
                view=PresetView(chain_event_manager, label, mn, target),
                ephemeral=True)
            return

        # Everything else needs an event to talk about. A just-ended one still
        # counts, so `end` can be re-run after a restart.
        # Running, else scheduled, else the last one that finished. A
        # scheduled event was invisible here: Halloween could be set for
        # tomorrow and the bot would still answer "none has been run yet",
        # and Event cancel would cancel the wrong one.
        event = chain_event_manager.current()
        if not event:
            await interaction.response.send_message(
                'No chain event has been run yet. Start one with '
                '`/chain view:"Event start"`.', ephemeral=True)
            return

        if action == 'event_cancel':
            # current() falls back to the last FINISHED event: cancelling that
            # would rewrite an event whose strikes were already filed, and
            # each repeat would cancel the next older one (audit 28/11/2026).
            if event.get('status') not in ('running', 'scheduled'):
                await interaction.response.send_message(
                    f"No chain event is running or scheduled (**{event['name']}** already "
                    f"{event.get('status') or 'ended'}), so there is nothing to cancel.", ephemeral=True)
                return
            chain_event_manager.cancel(event)
            await interaction.response.send_message(
                f"⛓️ **{event['name']}** cancelled. No strikes, no "
                f"shortfall list.")
            return

        # The member view is private: 26 people checking should not fill the
        # channel, and their standing is not everyone else's business.
        if event.get('status') == 'scheduled' and action == 'event_end':
            await interaction.response.send_message(
                f'**{event["name"]}** has not started yet, so there is '
                f'nothing to finalise. Use `/chain` → **Event cancel** to '
                f'call it off.', ephemeral=True)
            return

        await interaction.response.defer(ephemeral=(action == 'event'))
        # Event end on an event that already ended (audit 28/11/2026): show
        # the SAVED final totals, no recount. A recount reads Torn's log
        # again, and a list that changes between two runs of the same
        # "final" result is how someone gets struck off a different number.
        # Strikes are safe either way: post_candidate skips anyone already
        # pending, dismissed or struck for this event id.
        already_ended = action == 'event_end' and event.get('status') == 'ended'
        full = (action == 'event_end') and not already_ended
        if already_ended:
            totals, ok = dict(event.get('totals') or {}), True
        else:
            totals, ok = await chain_event_manager.tally(event, full=full)
        roster = await chain_event_manager.roster_for(event)

        if action == 'event':
            from features.chain_events import member_embed
            torn_id = None
            vs = getattr(chain_event_manager, 'verification_system', None)
            rec = (getattr(vs, 'verified_users', None) or {}).get(
                str(interaction.user.id)) if vs else None
            if rec:
                torn_id = str(rec.get('torn_id'))
            await _followup(interaction,
                embed=member_embed(event, totals, roster, ok, torn_id),
                ephemeral=True)
            return

        embed = progress_embed(event, totals, roster, ok)
        if action != 'event_end':
            await _followup(interaction, embed=embed)
            return

        # ---- end ----
        # eligible(), not the raw roster: the late joiner exemption has to
        # apply where strikes are actually filed, not only on the board that
        # displays them. Passing the raw roster also fed dict-shaped names
        # into the sort.
        from features.chain_events import eligible as _eligible
        judged = _eligible(roster, event) if roster else None
        short = shortfall(totals, judged, event['minimum'])
        if not ok or short is None:
            # Refuse to close on numbers we could not verify: ending stamps
            # the totals the shortfall list is built from, and a strike filed
            # off a partial read is the exact failure this guards against.
            await _followup(interaction,
                embed=embed,
                content='⚠️ **Not ending it.** The counts could not '
                        'be verified, so nothing is final and no list is '
                        'offered. Try again in a few minutes.')
            return
        if already_ended:
            ended = event.get('ended_at')
            when = f' <t:{int(ended)}:R>' if ended else ''
            await _followup(interaction,
                embed=embed,
                content=f'⛓️ **{event["name"]}** already ended{when}. This is the same final '
                        f'list (saved totals, not recounted). '
                        + (f'**{len(short)}** below the minimum; anyone already filed is '
                           f'not filed again.' if short else 'Everyone met the minimum.'),
                **({'view': ShortfallView(chain_event_manager, event, short)} if short else {}))
            return
        chain_event_manager.finish(event)
        if not short:
            await _followup(interaction,
                embed=embed,
                content='✅ **Everyone met the minimum.** Nothing to action.')
            return
        await _followup(interaction,
            embed=embed,
            content=f'⛓️ **{event["name"]}** finished · '
                    f'**{len(short)}** below the minimum. Nothing is struck '
                    f'until somebody clicks.',
            view=ShortfallView(chain_event_manager, event, short))

    if chain_tracker:
        @bot.tree.command(name='chain', description='Chain status, report, or participation board')
        @app_commands.describe(
            view='What to show (default: current status)',
            hours='[Event start] Run for this many hours instead of picking a preset',
            minimum='[Event start] Hits each member must make (default: 10)',
            target='[Event start] Total chain hits you are aiming for',
            name='[Event start] What to call it (default: today\'s date)',
            start='[Event start] When it begins, TCT: DD-MM-YYYY HH:MM (e.g. 25-10-2026 10:00)',
            started_ago='[Event start] It actually began this many hours ago')
        @app_commands.choices(view=[
            app_commands.Choice(name='Status - Current chain info', value='status'),
            app_commands.Choice(name='Report - Last chain top contributors', value='report'),
            app_commands.Choice(name='Board - Full participation board (Management)', value='board'),
            app_commands.Choice(name='Event - Your hits, your rank, and the top 5', value='event'),
            app_commands.Choice(name='Event board - Everyone, and who is short (Management)', value='event_board'),
            app_commands.Choice(name='Event start - Begin a chain event (Management)', value='event_start'),
            app_commands.Choice(name='Event end - Finish and show who fell short (Management)', value='event_end'),
            app_commands.Choice(name='Event cancel - Stop it, no strikes (Management)', value='event_cancel'),
        ])
        async def chain(interaction: discord.Interaction,
                        view: app_commands.Choice[str] = None,
                        hours: int = 0, minimum: int = 0, target: int = 0,
                        name: str = '', start: str = '',
                        started_ago: int = 0):
            """Unified chain command with multiple views"""
            view_value = view.value if view else 'status'

            if view_value.startswith('event'):
                await _chain_event(interaction, view_value,
                                   hours, minimum, target, name,
                                   start, started_ago)
                return

            # Board view requires management
            if view_value == 'board' and not is_management(interaction):
                await interaction.response.send_message(
                    embed=create_embed(
                        title='Permission Denied',
                        description='You need Management permissions to view the chain board.',
                        color=EMBED_COLOR_CRITICAL
                    ),
                    ephemeral=True
                )
                return

            await interaction.response.defer()

            if view_value == 'report':
                report_data, down = await read_or_down(chain_tracker.get_chain_report, 'chain report')
                embed = down or await chain_tracker.format_chainreport_embed(report_data)
                await interaction.followup.send(embed=embed)

            elif view_value == 'board':
                aggregated = await chain_tracker.get_aggregated_chain_data()
                embeds = await chain_tracker.format_chainboard_embeds(aggregated)
                if isinstance(embeds, list):
                    for e in embeds:
                        await interaction.followup.send(embed=e)
                else:
                    await interaction.followup.send(embed=embeds)

            else:  # status (default)
                chain_data, down = await read_or_down(chain_tracker.get_current_chain, 'chain')
                embed = down or await chain_tracker.format_chain_embed(chain_data)
                await interaction.followup.send(embed=embed)

    # ===== STRIKES COMMAND =====

    if strike_manager:
        @app_commands.default_permissions(kick_members=True)   # management only: hidden from members' / menu
        @bot.tree.command(name='strikes', description='Strike ledger (Management)')
        @app_commands.describe(
            view='What to show (default: everyone with active strikes)',
            member='For Member view: whose record to show',
            torn='For Member view: Torn name or id instead (works for people who left Discord)',
            strike_id='For Remove: the 8-character id shown next to the strike'
        )
        @app_commands.choices(view=[
            app_commands.Choice(name='All - everyone with active strikes', value='all'),
            app_commands.Choice(name='Member - one person\'s full record', value='member'),
            app_commands.Choice(name='Awaiting - strikes nobody has told the member about', value='awaiting'),
            app_commands.Choice(name='Remove - clear a strike by id', value='remove'),
        ])
        async def strikes_cmd(interaction: discord.Interaction,
                              view: app_commands.Choice[str] = None,
                              member: discord.Member = None,
                              torn: str = None,
                              strike_id: str = None):
            if not is_management(interaction):
                await interaction.response.send_message(
                    'Management only.', ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)

            from features.strikes import STRIKE_TYPES
            import time as _time
            sm = strike_manager
            v = view.value if view else 'all'

            def when(ts):
                return f'<t:{int(ts)}:R>'

            if v == 'remove':
                if not strike_id:
                    await interaction.followup.send(
                        'Give the 8-character strike id (shown in the Member view).',
                        ephemeral=True)
                    return
                rec = sm.remove(strike_id.strip(), interaction.user.display_name)
                await sm.save()
                if not rec:
                    await interaction.followup.send(
                        f'No active strike with id `{strike_id}`.', ephemeral=True)
                    return
                await interaction.followup.send(
                    f'Removed `{strike_id}` from **{rec["torn_name"]}** '
                    f'({STRIKE_TYPES.get(rec["type"], rec["type"])}). '
                    f'They now have {len(sm.active(rec["torn_id"]))} active.',
                    ephemeral=True)
                return

            if v == 'awaiting':
                # A strike someone took on to deliver personally but never
                # marked as told is the one failure mode of the "I'll tell
                # them" option, so it gets its own view rather than hiding in
                # the list.
                out = sm.awaiting_notice()
                if not out:
                    await interaction.followup.send(embed=create_embed(
                        title='Nothing awaiting notice',
                        description='Every active strike has either been sent '
                                    'by the bot or marked as told.',
                        color=EMBED_COLOR_SUCCESS), ephemeral=True)
                    return
                body = '\n'.join(
                    f'`{s["id"]}` **{s["torn_name"]}** \u00b7 '
                    f'{STRIKE_TYPES.get(s["type"], s["type"])} \u00b7 '
                    f'{when(s["issued_at"])}\n  taken on by '
                    f'{s.get("issued_by", "?")}'
                    for s in sorted(out, key=lambda x: x.get('issued_at', 0)))
                await interaction.followup.send(embed=create_embed(
                    title=f'\u23f3 {plural(len(out), "strike")} awaiting notice',
                    description=(f'{body}\n\n-# Use the "Mark as told" button '
                                 f'on the original message once the member has '
                                 f'been spoken to.')[:4000],
                    color=EMBED_COLOR_WARNING), ephemeral=True)
                return

            if v == 'member':
                from features.strikes import find_torn_id
                if member:
                    torn_id = inactivity_tracker.get_torn_id(member.id) if inactivity_tracker else None
                    title_name = member.display_name
                    if not torn_id:
                        await interaction.followup.send(
                            f'{member.mention} is not registered, so there is no '
                            f'Torn id to look up. Try `torn:` with their Torn '
                            f'name or id instead.', ephemeral=True)
                        return
                elif torn:
                    torn_id = find_torn_id(sm, torn)
                    title_name = torn
                    if not torn_id:
                        await interaction.followup.send(
                            f'No strike record under the name "{torn}". Try '
                            f'their Torn id.', ephemeral=True)
                        return
                else:
                    await interaction.followup.send(
                        'Pick a `member`, or type their Torn name or id in `torn`.',
                        ephemeral=True)
                    return
                act = sm.active(torn_id)
                hist = sm.history(torn_id)
                lines = []
                for s in sorted(act, key=lambda x: -x.get('issued_at', 0)):
                    flag = {'pending': ' \u23f3 *not told yet*',
                            'done': '', 'bot': ''}.get(s.get('notified'), '')
                    lines.append(
                        f'`{s["id"]}` **{STRIKE_TYPES.get(s["type"], s["type"])}** '
                        f'{when(s["issued_at"])}{flag}\n  {s.get("reason", "")[:160]}')
                expired = len(hist) - len(act)
                body = '\n'.join(lines) if lines else 'No active strikes.'
                clears = sm.clears_at(torn_id)
                clear_line = (f' All clear <t:{int(clears)}:R> if nothing new.'
                              if clears else '')
                await interaction.followup.send(embed=create_embed(
                    title=f'Strikes \u00b7 {title_name}',
                    description=(f'**{len(act)} active**, {expired} cleared or '
                                 f'removed, {len(hist)} ever.{clear_line}'
                                 f'\n\n{body}'[:4000]),
                    color=EMBED_COLOR_WARNING if act else EMBED_COLOR_SUCCESS),
                    ephemeral=True)
                return

            from features.strikes import CLEARS_NOTE, ledger_summary
            counts = sm.counts()
            if not counts:
                await interaction.followup.send(embed=create_embed(
                    title='Strike ledger',
                    description=f'Nobody has an active strike. {CLEARS_NOTE}',
                    color=EMBED_COLOR_SUCCESS), ephemeral=True)
                return
            footer = (f'\n\n-# {CLEARS_NOTE} {plural(len(sm.pending), "candidate")} '
                      f'waiting on a decision, '
                      f'{plural(len(sm.awaiting_notice()), "strike")} awaiting notice. Full record: view Member.')
            # Fresh roster (cached ~30s) so people who left are tagged even
            # before the next daily check; None on failure tags nobody.
            members = await fetch_faction_members()
            roster = {str(t) for t in members} if members else None
            body = ledger_summary(sm, roster_ids=roster)
            head = f'{plural(len(counts), "member")} with active strikes.\n\n'
            if len(head) + len(body) + len(footer) > 4000:
                body = ledger_summary(sm, reason_len=30, roster_ids=roster)
            await interaction.followup.send(embed=create_embed(
                title='Strike ledger',
                description=(head + body)[:4000 - len(footer)] + footer,
                color=EMBED_COLOR_WARNING), ephemeral=True)

        logger.info('Strikes command registered (/strikes all/member/remove)')

    # ===== WAR COMMAND (Phase 4) =====

    if war_tracker:
        @bot.tree.command(name='war', description='War status, board, xan calc, or history')
        @app_commands.describe(
            view='What to show (default: current status)',
            member='For History view: check a specific member\'s war history'
        )
        @app_commands.choices(view=[
            app_commands.Choice(name='Status - Current war info', value='status'),
            app_commands.Choice(name='Board - War participation leaderboard (Management)', value='board'),
            app_commands.Choice(name='Xan - Xanax calculation (Management)', value='xan'),
            app_commands.Choice(name='History - War performance across wars (Management)', value='history'),
            app_commands.Choice(name='Trends - Faction W/L record and top contributors (Management)', value='trends'),
            app_commands.Choice(name='Fly - Toggle enemy flight tracking (Management)', value='fly'),
            app_commands.Choice(name='FlyStatus - Who\'s flying/abroad right now', value='flystatus'),
            app_commands.Choice(name='Revives - Who can still be revived (Management)', value='revives'),
        ])
        async def war(interaction: discord.Interaction, view: app_commands.Choice[str] = None, member: discord.Member = None):
            """Unified war command with multiple views"""
            view_value = view.value if view else 'status'

            # Board, xan, history, trends, fly views require management
            if view_value in ('board', 'xan', 'history', 'trends', 'fly', 'revives') and not is_management(interaction):
                await interaction.response.send_message(
                    embed=create_embed(
                        title='Permission Denied',
                        description='You need Management permissions for this view.',
                        color=EMBED_COLOR_CRITICAL
                    ),
                    ephemeral=True
                )
                return

            await interaction.response.defer()

            if view_value == 'board':
                war_info = await war_tracker.get_latest_war()
                embeds = await war_tracker.format_warboard_embed(war_info)
                if isinstance(embeds, list):
                    for embed in embeds:
                        await interaction.followup.send(embed=embed)
                else:
                    await interaction.followup.send(embed=embeds)

            elif view_value == 'revives':
                # One profile call per member, so this is deliberately manual
                # and management-only rather than something anyone can spam.
                sent = await war_tracker.post_revive_check(
                    interaction.channel, 'checked now')
                if not sent:
                    await interaction.followup.send(embed=create_embed(
                        title='Revive check unavailable',
                        description='Could not read the faction roster, so '
                                    'nothing is reported. Try again shortly.',
                        color=EMBED_COLOR_WARNING))
                else:
                    await interaction.followup.send('Posted above.', ephemeral=True)

            elif view_value == 'xan':
                war_info = await war_tracker.get_latest_war()
                embeds = await war_tracker.format_xan_embed(war_info)
                if isinstance(embeds, list):
                    for embed in embeds:
                        await interaction.followup.send(embed=embed)
                else:
                    await interaction.followup.send(embed=embeds)

            elif view_value == 'history':
                if member:
                    torn_id = inactivity_tracker.get_torn_id(member.id) if inactivity_tracker else None
                    if not torn_id:
                        await interaction.followup.send(embed=create_embed(
                            title='Member Not Found',
                            description=f'{member.mention} is not registered. They need to `/register` first.',
                            color=EMBED_COLOR_WARNING
                        ))
                        return
                    embed = await war_tracker.format_warstats_member_embed(torn_id, member.display_name)
                else:
                    embed = await war_tracker.format_warstats_overview_embed()
                await interaction.followup.send(embed=embed)

            elif view_value == 'trends':
                embed = await war_tracker.format_war_trends_embed()
                await interaction.followup.send(embed=embed)

            elif view_value == 'fly':
                if not fly_tracker:
                    await interaction.followup.send(embed=create_embed(
                        title='Fly Tracking Unavailable',
                        description='Fly tracker is not initialized.',
                        color=EMBED_COLOR_WARNING
                    ))
                    return
                if fly_tracker.enabled:
                    embed = await fly_tracker.disable(reason=f'Toggled off by {interaction.user.display_name}')
                else:
                    _, embed = await fly_tracker.enable()
                await interaction.followup.send(embed=embed)

            elif view_value == 'flystatus':
                if not fly_tracker:
                    await interaction.followup.send(embed=create_embed(
                        title='Fly Tracking Unavailable',
                        description='Fly tracker is not initialized.',
                        color=EMBED_COLOR_WARNING
                    ))
                    return
                embed = await fly_tracker.status_embed()
                await interaction.followup.send(embed=embed)

            else:  # status (default)
                war_info, down = await read_or_down(war_tracker.get_current_war, 'war status')
                embed = down or await war_tracker.format_war_embed(war_info)
                await interaction.followup.send(embed=embed)

        logger.info('War command registered (/war with status/board/xan/history/trends/fly/flystatus/revives views)')
    else:
        logger.warning('war_tracker is None, war command NOT registered')

    # ===== MANAGEMENT COMMANDS (Phase 5) =====

    # Create Modal for announcement (allows multi-line input)
    class AnnouncementModal(discord.ui.Modal, title='Create Announcement'):
        def __init__(self, ping_everyone: bool):
            super().__init__()
            self.ping_everyone = ping_everyone

        announcement_text = discord.ui.TextInput(
            label='Announcement Message',
            style=discord.TextStyle.paragraph,
            placeholder='Type your announcement here...\n\nYou can use multiple lines!',
            required=True,
            max_length=2000
        )

        async def on_submit(self, interaction: discord.Interaction):
            # Get announcements channel
            channel = bot.get_channel(ANNOUNCEMENTS_CHANNEL_ID)
            if not channel:
                embed = create_embed(
                    title='Error',
                    description=f'Could not find announcements channel (ID: {ANNOUNCEMENTS_CHANNEL_ID})',
                    color=EMBED_COLOR_CRITICAL
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

            # Create announcement embed
            announcement_embed = create_embed(
                title='📢 Faction Announcement',
                # Typed times get TCT + local time + countdown, like chat drafts.
                description=stamp_times(
                    self.announcement_text.value)[:4096],
                color=EMBED_COLOR_INFO
            )
            announcement_embed.set_footer(text=f'Posted by {interaction.user.display_name}')

            # Post announcement
            try:
                if self.ping_everyone:
                    await channel.send('@everyone', embed=announcement_embed)
                else:
                    await channel.send(embed=announcement_embed)

                # Confirm to user
                ping_text = ' (with @everyone ping)' if self.ping_everyone else ''
                confirm_embed = create_embed(
                    title='✅ Announcement Posted',
                    description=f'Your announcement has been posted to <#{ANNOUNCEMENTS_CHANNEL_ID}>{ping_text}',
                    color=EMBED_COLOR_SUCCESS
                )
                await interaction.response.send_message(embed=confirm_embed, ephemeral=True)

            except Exception as e:
                error_embed = create_embed(
                    title='Error',
                    description=f'Failed to post announcement: {str(e)}',
                    color=EMBED_COLOR_CRITICAL
                )
                await interaction.response.send_message(embed=error_embed, ephemeral=True)

    # View for selecting ping options
    class AnnouncementView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=60)

        @discord.ui.select(
            placeholder='Ping @everyone?',
            options=[
                discord.SelectOption(label='No - Regular announcement', value='no', emoji='📢', default=True),
                discord.SelectOption(label='Yes - Ping @everyone', value='yes', emoji='🔔')
            ]
        )
        async def select_ping(self, interaction: discord.Interaction, select: discord.ui.Select):
            ping_everyone = select.values[0] == 'yes'
            await interaction.response.send_modal(AnnouncementModal(ping_everyone))

    @app_commands.default_permissions(kick_members=True)   # management only: hidden from members' / menu
    @bot.tree.command(name='announce', description='[Management] Post an announcement to the announcements channel')
    async def announce(interaction: discord.Interaction):
        """Post an announcement to the announcements channel (Management only)"""
        # Check permissions
        if not is_management(interaction):
            embed = create_embed(
                title='Permission Denied',
                description='You do not have permission to use this command.',
                color=EMBED_COLOR_CRITICAL
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Show selection for ping option
        embed = create_embed(
            title='Create Announcement',
            description='Select whether to ping @everyone:',
            color=EMBED_COLOR_INFO
        )
        await interaction.response.send_message(embed=embed, view=AnnouncementView(), ephemeral=True)

    @app_commands.default_permissions(kick_members=True)   # management only: hidden from members' / menu
    @bot.tree.command(name='createevent', description='[Management] Create a Discord scheduled event')
    async def createevent(interaction: discord.Interaction):
        """Create a Discord scheduled event with TCT (UTC) time (Management only)"""
        # Check permissions
        if not is_management(interaction):
            embed = create_embed(
                title='Permission Denied',
                description='You do not have permission to use this command.',
                color=EMBED_COLOR_CRITICAL
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Show event type selection
        embed = create_embed(
            title='Create Event',
            description='Select an event type:',
            color=EMBED_COLOR_INFO
        )
        await interaction.response.send_message(embed=embed, view=EventTypeView(), ephemeral=True)

    @app_commands.default_permissions(kick_members=True)   # management only: hidden from members' / menu
    @bot.tree.command(name='test', description='[Management] Manually trigger a background feature check')
    @app_commands.describe(feature='Which feature to test')
    @app_commands.choices(feature=[
        app_commands.Choice(name='Inactivity + OC check', value='inactivity'),
        app_commands.Choice(name='Event reminders', value='events'),
        app_commands.Choice(name='Role sync', value='rolesync'),
        app_commands.Choice(name='Enemy watchlist', value='enemies'),
        app_commands.Choice(name='Stakeout check', value='stakeout'),
    ])
    async def test_feature(interaction: discord.Interaction, feature: str):
        """Manually trigger a background feature for testing (Management only)"""
        if not is_management(interaction):
            await interaction.response.send_message(
                embed=create_embed('Permission Denied', 'Management only.', color=EMBED_COLOR_CRITICAL),
                ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        label_map = {
            'inactivity': 'Inactivity + OC Check',
            'events':     'Event Reminders',
            'rolesync':   'Role Sync',
            'enemies':    'Enemy Watchlist',
            'stakeout':   'Stakeout Check',
        }
        label = label_map.get(feature, feature)

        try:
            if feature == 'inactivity':
                summary = await inactivity_tracker.test_run()
                if not summary:
                    await interaction.followup.send(
                        embed=create_embed('❌ Inactivity Check Failed', 'Could not fetch data from Torn API.', color=EMBED_COLOR_CRITICAL),
                        ephemeral=True
                    )
                    return

                ic = summary['inactivity_critical']
                iw = summary['inactivity_warning']
                oc_c = summary['oc_critical']
                oc_w = summary['oc_warning']
                lf = summary.get('left_faction', [])
                total = summary['total']

                lines = []

                if ic:
                    lines.append('**Inactive (Critical):**')
                    for m in ic:
                        lines.append(f'• {m["torn_name"]} · {m["days"]}d')
                if iw:
                    if lines: lines.append('')
                    lines.append('**Inactive (Warning):**')
                    for m in iw:
                        lines.append(f'• {m["torn_name"]} · {m["days"]}d')
                if oc_c:
                    if lines: lines.append('')
                    lines.append('**No OC (Critical):**')
                    for m in oc_c:
                        lines.append(f'• {m["torn_name"]} · {m["days"]:.0f}d')
                if oc_w:
                    if lines: lines.append('')
                    lines.append('**No OC (Warning):**')
                    for m in oc_w:
                        lines.append(f'• {m["torn_name"]} · {m["days"]:.0f}d')
                if lf:
                    if lines: lines.append('')
                    lines.append('**Left Faction (7+ days):**')
                    for m in lf:
                        lines.append(f'• {m["torn_name"]} · {m["days_gone"]:.0f}d gone')

                if summary.get('oc_unknown'):
                    # Crimes unreadable: never claim "no OC issues" (audit 28/11/2026).
                    if lines: lines.append('')
                    lines.append('⚠️ OC section skipped: Torn\'s crimes list could not be read.')
                if not lines:
                    lines.append(f'✅ All {total} members active. No inactivity, OC, or left-faction issues.')
                body = '\n'.join(lines)
                if len(body) > 4000:   # embed limit 4096: a long list used to fail the whole reply
                    body = body[:3990].rsplit('\n', 1)[0] + '\n...'

                await interaction.followup.send(
                    embed=create_embed('📋 Inactivity + OC Check', body, color=EMBED_COLOR_INFO),
                    ephemeral=True
                )
                return

            elif feature == 'events':
                if event_reminder_manager:
                    result = await event_reminder_manager.check_and_announce_events()
                    if result.get('error'):
                        await interaction.followup.send(embed=create_embed(
                            f"⚠️ {label_map.get(feature, feature)}", result['error'],
                            color=EMBED_COLOR_WARNING), ephemeral=True)
                        return
                    checked = result.get('checked', 0)
                    announced = result.get('announced', 0)
                    upcoming = result.get('upcoming', [])
                    lines = [f'**Scheduled events found:** {checked}']
                    if announced:
                        lines.append(f'**Reminders posted this run:** {announced}')
                    else:
                        lines.append('No events in the 33–37h reminder window.')
                    if upcoming:
                        lines.append('\n**Upcoming events:**')
                        for name, hrs in sorted(upcoming, key=lambda x: x[1])[:5]:
                            lines.append(f'• {name} · in {hrs:.1f}h')
                    note = '\n'.join(lines)
                    color = EMBED_COLOR_SUCCESS
                else:
                    note = 'Event reminder manager not available.'
                    color = EMBED_COLOR_WARNING

            elif feature == 'rolesync':
                if role_sync_manager:
                    ok, note = await role_sync_manager.sync_all_members()
                    color = EMBED_COLOR_SUCCESS if ok else EMBED_COLOR_WARNING
                else:
                    note = 'Role sync manager not available.'
                    color = EMBED_COLOR_WARNING

            elif feature == 'enemies':
                if enemy_watchlist:
                    count = enemy_watchlist.get_enemy_count()
                    if count > 0:
                        await enemy_watchlist.check_all_enemies(post_updates=True)
                        note = f'Checked **{count}** watched enemies. Any status changes posted to their channel.'
                    else:
                        note = 'No enemies on watchlist.'
                    color = EMBED_COLOR_SUCCESS
                else:
                    note = 'Enemy watchlist not available.'
                    color = EMBED_COLOR_WARNING

            elif feature == 'stakeout':
                if stakeout_manager:
                    count = stakeout_manager.get_stakeout_count()
                    if count > 0:
                        await stakeout_manager.check_all_stakeouts()
                        note = f'Checked **{plural(count, "stakeout target")}**. Any updates posted to their channel.'
                    else:
                        note = 'No stakeout targets active.'
                    color = EMBED_COLOR_SUCCESS
                else:
                    note = 'Stakeout manager not available.'
                    color = EMBED_COLOR_WARNING

            else:
                note = 'Unknown feature.'
                color = EMBED_COLOR_WARNING

            label = label_map.get(feature, feature)
            await interaction.followup.send(
                # ⚠️ when the test did not really pass: a green tick on a
                # warning read as "it worked" (role sync with sync turned off)
                embed=create_embed(f"{'✅' if color == EMBED_COLOR_SUCCESS else '⚠️'} {label}",
                                   note, color=color),
                ephemeral=True
            )
        except Exception as e:
            label = label_map.get(feature, feature)
            await interaction.followup.send(
                embed=create_embed(f'❌ {label} Failed', str(e), color=EMBED_COLOR_CRITICAL),
                ephemeral=True
            )

    logger.info('Management commands registered (/announce, /createevent, /test)')
    logger.info('Slash commands registered')
