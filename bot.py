"""
Torn Faction Discord Bot - Main Entry Point
Full featured bot with war tracking, chain tracking, verification, and more
"""

import sys
# Force unbuffered output so `docker compose logs` shows lines as they happen
sys.stdout.reconfigure(line_buffering=True)

import discord
from discord.ext import commands, tasks
import asyncio
import os
import math
import time
import traceback
from datetime import datetime, timezone

# Import our modules
from config import (BOT_TOKEN, COMMAND_PREFIX, GUILD_ID, TORN_API_KEY, TORN_FACTION_ID,
                    VERIFIED_ROLE_NAME)
from features.inactivity import InactivityTracker
from features.chains import ChainTracker
from features.wars import WarTracker
from features.verification import VerificationSystem, setup_verification_commands
from features.roles import RoleSyncManager, setup_rolesync_commands
from features.activity_profile import ActivityProfileManager
from features.enemies import EnemyWatchlist, setup_enemy_commands
from features.availability import AvailabilityManager, setup_availability_commands, restore_availability_views
from features.event_reminders import EventReminderManager
from features.stakeout import StakeoutManager, setup_stakeout_commands
from features.flytrack import FlyTracker
from features.commands import setup_commands
from features.faction import setup_faction_commands
from utils.helpers import ensure_data_directories, TORN_LINK_HOW
from utils.torn_api import verify_api_key, close_session

import logging
from logging.handlers import RotatingFileHandler

# Configure root logger: timestamped, levelled output to stdout
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)-7s [%(name)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    stream=sys.stdout,
)
# Quieten noisy discord.py internals
logging.getLogger('discord').setLevel(logging.WARNING)
logging.getLogger('discord.http').setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


def _add_file_log():
    """
    Also write the log to data/logs/bot.log. On the Mac, data/ is a mounted
    folder, so this survives deploys; Docker's own log does not, because every
    deploy rebuilds the container and its log goes with it. That left a
    health check able to see only the 2 minutes since the last deploy.

    Rotates at 2 MB keeping 5 old files (~3 weeks, ~12 MB at most), and leaves
    out the once-a-minute health check requests, which were most of the noise.
    """
    try:
        os.makedirs('data/logs', exist_ok=True)
        handler = RotatingFileHandler('data/logs/bot.log', maxBytes=2_000_000,
                                      backupCount=5, encoding='utf-8')
        handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)-7s [%(name)s] %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S'))
        handler.addFilter(lambda record: record.name != 'aiohttp.access')
        logging.getLogger().addHandler(handler)
    except OSError as e:
        # A log file is a convenience; never the reason the bot won't start.
        logger.warning(f'File log disabled: {e}')


_add_file_log()

# Set up intents (permissions for what the bot can see)
intents = discord.Intents.default()
intents.members = True  # Required to see member info
intents.guilds = True  # Required to see server info
intents.guild_scheduled_events = True  # Required to see scheduled events
# Read the text of messages that don't @mention the bot: the rules posts in
# #faction-edicts (features/rules_sync.py) and pings of the bot's role.
# Privileged: it must be switched on in the Discord developer portal FIRST
# (it is, checked 07/11/2026, "limited" = under 100 servers), or Discord
# refuses the connection and the bot cannot start at all.
intents.message_content = True

# Create bot instance
bot = commands.Bot(command_prefix=COMMAND_PREFIX, intents=intents)


# Clean shutdown: release the shared aiohttp session before closing the bot.
_original_close = bot.close


async def _bot_close():
    try:
        if _healthcheck_runner is not None:
            await _healthcheck_runner.cleanup()
        await close_session()
    finally:
        await _original_close()


bot.close = _bot_close

# Initialize trackers (set in on_ready)
inactivity_tracker = None
chain_tracker = None
war_tracker = None
verification_system = None
strike_manager = None
role_sync_manager = None
activity_profile_manager = None
enemy_watchlist = None
availability_manager = None
event_reminder_manager = None
stakeout_manager = None
fly_tracker = None
territory_tracker = None   # territory wars (features/territory.py)
term_war_tracker = None    # termed ranked wars (features/term_war.py)
chain_event_manager = None
target_manager = None
chain_log = None
rules_store = None
incoming_attacks = None
_initialized = False  # Prevent re-initialization on reconnect


_healthcheck_runner = None


async def _start_healthcheck_server():
    """
    Spin up a tiny aiohttp server on $PORT for Docker's healthcheck probe.
    No-op if PORT isn't set (local development) or already running.
    """
    global _healthcheck_runner
    if _healthcheck_runner is not None:
        return
    port_str = os.getenv('PORT')
    if not port_str:
        return  # local run - skip
    try:
        port = int(port_str)
    except ValueError:
        logger.warning(f'PORT env var is not numeric: {port_str!r}; skipping healthcheck')
        return

    from aiohttp import web

    async def handle(request):
        # Healthy = bot logged in AND every background loop still running
        loops = list(_background_loops().values())
        all_running = bot.is_ready() and all(loop.is_running() for loop in loops)
        # How long since Torn last gave a usable answer. Informational, not
        # part of "healthy": a Torn outage is not something restarting the bot
        # can fix, but on 27/10/2026 an hour of HTTP 403s read as "healthy"
        # with nothing to show the bot was blind.
        from utils import torn_api
        last_ok = torn_api.last_success_at
        body = {
            'status': 'healthy' if all_running else 'degraded',
            'discord_ready': bot.is_ready(),
            'loops_running': sum(1 for loop in loops if loop.is_running()),
            'loops_total': len(loops),
            'torn_api_last_ok_seconds_ago': (
                None if last_ok is None else int(time.time() - last_ok)),
            # Gateway heartbeat round trip. Buttons must be answered within 3s
            # of the click, so a slow gateway shows up here first (05/12/2026).
            'discord_latency_ms': (int(bot.latency * 1000) if math.isfinite(bot.latency) else None),
        }
        return web.json_response(body, status=200 if all_running else 503)

    app = web.Application()
    app.router.add_get('/', handle)
    app.router.add_get('/health', handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', port)
    await site.start()
    _healthcheck_runner = runner
    logger.info(f'Healthcheck server listening on 0.0.0.0:{port}')


@bot.event
async def on_ready():
    """Called when the bot successfully connects to Discord"""
    global inactivity_tracker, chain_tracker, war_tracker, verification_system
    global role_sync_manager, activity_profile_manager, enemy_watchlist, availability_manager
    global event_reminder_manager, stakeout_manager, fly_tracker, territory_tracker, term_war_tracker, _initialized
    global strike_manager, chain_event_manager, target_manager, chain_log, rules_store, incoming_attacks

    try:
        logger.info(f'Bot logged in as {bot.user.name} (ID: {bot.user.id})')
        logger.info(f'Connected to {len(bot.guilds)} server(s)')
        logger.info('------')

        # Skip full initialization on reconnect to preserve in-memory state
        if _initialized:
            logger.info('Reconnected - skipping re-initialization')
            return

        # Mark initialized early so a mid-init crash doesn't cause duplicate
        # command registration on a subsequent reconnect. A crash here
        # requires a full process restart (Docker's restart policy handles that).
        _initialized = True
        bot.start_time = datetime.now(timezone.utc)

        # Ensure data directories exist
        ensure_data_directories()

        # Missed @mentions (Pat 14/12/2026): read the last heartbeat BEFORE the heartbeat loop writes a new one,
        # then say sorry in #ask-apexpunk to anyone who @'d the bot while it was down (features/missed_mentions.py).
        from features import missed_mentions
        _last_alive = missed_mentions.last_beat()
        missed_mentions.beat()

        async def _say_sorry():
            try:
                n = await missed_mentions.catch_up(bot, bot.get_guild(GUILD_ID), _last_alive)
                if n:
                    logger.info(f'Missed mentions: said sorry to {n} message(s) from while the bot was down')
            except Exception as e:
                logger.error(f'Missed mentions catch-up failed: {e!r}')
        asyncio.create_task(_say_sorry())

        # Register persistent views so their buttons survive restarts
        # (the newsletter nudge's "Create Event" button)
        from features.event_ui import CreateEventPromptView
        bot.add_view(CreateEventPromptView())

        # The timezone picker's two dropdowns. Fixed custom_ids, so one
        # registration here keeps every previously posted menu working.
        from features.timezones import TimezonePicker
        bot.add_view(TimezonePicker())

        # Verify Torn API key
        logger.info('Verifying Torn API key...')
        api_valid = await verify_api_key()
        if api_valid:
            logger.info('Torn API key verified successfully!')
        else:
            logger.warning('Torn API key is invalid or faction ID is wrong!')
            logger.info('Please check TORN_API_KEY and TORN_FACTION_ID in config.py')

        # Initialize inactivity tracker
        inactivity_tracker = InactivityTracker(bot)
        await inactivity_tracker.load_user_mapping()
        await inactivity_tracker.load_oc_data()
        await inactivity_tracker.load_trial_data()
        await inactivity_tracker.load_left_faction_data()
        # 👢 Kick on Left Faction alerts reads the tracker when pressed.
        from features.inactivity import LeftFactionKickView
        bot.inactivity_tracker = inactivity_tracker
        bot.add_view(LeftFactionKickView())

        # Strike ledger. Constructed early because the detections below hand
        # it candidates, and its buttons have to be re-registered on startup.
        from features.strikes import (StrikeManager, StrikeActionView,
                                      StrikeDeliveredView)
        strike_manager = StrikeManager(bot)
        await strike_manager.load()
        # Re-register a view per OPEN candidate, and per strike still awaiting
        # someone to deliver it. discord.py matches a persistent view by exact
        # custom_id, and ours carry the candidate key or strike id, so a
        # generic view would leave every pre-restart button dead.
        for _key in list(strike_manager.pending):
            bot.add_view(StrikeActionView(strike_manager, _key))
        _awaiting = strike_manager.awaiting_notice()
        for _s in _awaiting:
            bot.add_view(StrikeDeliveredView(strike_manager, _s['id']))
        logger.info(f'Strikes: restored {len(strike_manager.pending)} candidate '
                    f'view(s), {len(_awaiting)} awaiting notice')

        # Initialize chain tracker
        chain_tracker = ChainTracker(bot)
        await chain_tracker.load_chain_history()
        await chain_tracker.load_chain_session()

        # Initialize war tracker
        war_tracker = WarTracker(bot)
        await war_tracker.load_war_history()
        await war_tracker.load_war_member_stats()
        await war_tracker.load_pending_wars()

        # Chain events: a named window that many chains fall inside, so a
        # 5-day Halloween event is one per-member total instead of a dozen
        # separate chains nobody can add up. Takes war_tracker for its
        # hardened attacks paginator rather than growing a second one.
        from features.chain_events import ChainEventManager
        from config import TORN_FACTION_ID
        chain_event_manager = ChainEventManager(bot, war_tracker,
                                                TORN_FACTION_ID)
        # The shortfall list files candidates through the ledger; without it
        # the button says so rather than silently doing nothing.
        chain_event_manager.strike_manager = strike_manager

        # Initialize verification system
        verification_system = VerificationSystem(bot)
        verification_system.inactivity_tracker = inactivity_tracker  # Sync both databases
        # Reverse link: the daily left-faction check needs the configured
        # verified role id to revoke access once the grace period expires.
        inactivity_tracker.verification_system = verification_system
        # The strike ledger needs verification to map a Torn id to a Discord
        # user for the DM; the detections need the ledger to post candidates.
        strike_manager.verification_system = verification_system
        inactivity_tracker.strike_manager = strike_manager
        # Turns the Discord user running /chain into a Torn id, so the
        # member view can show them their own rank.
        chain_event_manager.verification_system = verification_system
        await verification_system.load_config()
        await setup_verification_commands(bot, verification_system)

        # Initialize role sync manager
        role_sync_manager = RoleSyncManager(bot)
        role_sync_manager.verification_system = verification_system   # follows Torn renames (17/12/2026)
        await role_sync_manager.load_config()
        await setup_rolesync_commands(bot, role_sync_manager)

        # Initialize activity profile manager (tracks typical online hours per
        # member, fed by the same hourly faction fetch role sync already makes)
        activity_profile_manager = ActivityProfileManager(bot)
        await activity_profile_manager.load_data()
        # Torn's days_in_faction was once 56 for a member who joined the day
        # before; the roster fetch now caps it at how long we've seen them.
        from utils import torn_api
        torn_api.first_seen_source = activity_profile_manager

        # Initialize enemy watchlist - builds the /enemy command group
        # (stakeout attaches to it below; added to the tree once, after)
        enemy_watchlist = EnemyWatchlist(bot)
        await enemy_watchlist.load_watchlist()
        enemy_group = await setup_enemy_commands(bot, enemy_watchlist)

        # Link enemy watchlist to war tracker for auto-clear
        war_tracker.enemy_watchlist = enemy_watchlist
        # Needed to @-mention a member who is being farmed during a war
        war_tracker.verification_system = verification_system
        war_tracker.strike_manager = strike_manager
        await war_tracker.load_turtle_alerts()
        await war_tracker.load_revive_checks()
        await war_tracker.load_bleed_streaks()

        # Initialize availability polling system
        from config import VERIFIED_ROLE_NAME
        availability_manager = AvailabilityManager(bot)
        await availability_manager.load_data()
        await setup_availability_commands(bot, availability_manager, VERIFIED_ROLE_NAME,
                                           activity_profile_manager=activity_profile_manager)
        await restore_availability_views(bot, availability_manager, VERIFIED_ROLE_NAME)
        # Assigned here, not up with the other war_tracker wiring: that runs
        # before AvailabilityManager exists, so it would have bound None and
        # every absent member would have looked like they never answered.
        war_tracker.availability_manager = availability_manager

        # Initialize event reminder manager (35-hour advance reminders)
        event_reminder_manager = EventReminderManager(bot)
        await event_reminder_manager.load_data()

        # Initialize stakeout manager (enemy behavior tracking) -
        # nests as /enemy stakeout under the group built above
        stakeout_manager = StakeoutManager(bot)
        await stakeout_manager.load_data()
        await setup_stakeout_commands(bot, stakeout_manager, enemy_group)
        # "👀 Watch all" on the war's stakeout suggestions (features/stakeout_suggest.py).
        bot.stakeout_manager = stakeout_manager
        from features.stakeout_suggest import ScoutView
        bot.add_view(ScoutView(stakeout_manager))

        # Register the fully-assembled /enemy group (watchlist + stakeout)
        bot.tree.add_command(enemy_group)

        # Initialize fly tracker (enemy flight tracking during ranked war)
        fly_tracker = FlyTracker(bot, war_tracker=war_tracker)
        # Needed to turn a Torn id into a Discord mention when warning a member
        # that an enemy is flying to the country they're sitting in.
        fly_tracker.verification_system = verification_system
        await fly_tracker.load_data()

        # Territory wars: alerts, pinned wall board, war-over summary and
        # racket changes in #territory-war (features/territory.py).
        from features.territory import TerritoryTracker
        territory_tracker = TerritoryTracker(bot)

        # Termed ranked wars (terms agreed between leaders, e.g. vs Primeval
        # 05/12/2026): enemy board, breach watch, win-score alert in
        # #war-tracker (features/term_war.py). Pings the Ascended Punks role.
        from features.term_war import TermWarTracker
        from config import WAR_TRACKER_CHANNEL_ID
        term_war_tracker = TermWarTracker(bot, WAR_TRACKER_CHANNEL_ID,
                                          verification_system.config.get('verified_role_id'))
        # The breach card's 🔎 Review button (management confirms "check this").
        from features.term_war import ReviewView, PauseView
        bot.term_war_tracker = term_war_tracker
        bot.add_view(ReviewView())
        bot.add_view(PauseView(False))   # both buttons are handled by custom_id
        bot.add_view(PauseView(True))

        # Target board and retals. Needs verification for the verified role
        # (who may add targets, and who can see the channel it creates).
        from features.targets import TargetManager, RetalView, setup_target_commands
        target_manager = TargetManager(bot)
        target_manager.verification_system = verification_system
        await target_manager.load()
        # One fixed custom_id, so this single registration keeps the
        # "Add to targets" button working on every retal posted before a restart.
        bot.add_view(RetalView(target_manager))
        await setup_target_commands(bot, target_manager)

        # The bot posts the rulebook in #faction-edicts itself, so /rules can
        # edit it (features/rules_posts.py).
        from features.rules_posts import RulesPosts, setup_rules_commands
        rules_store = RulesPosts(bot)
        await setup_rules_commands(bot, rules_store)

        # "@bot how active was X?": management asks in plain English and an AI
        # answers from the bot's own records, every number checked against
        # them (see features/ask_ai.py). add_listener, not @bot.event, so it
        # sits beside discord.py's own on_message instead of replacing it.
        from features.ask_ai import AskAI
        # Chain history (a year of per-member chain hits) for those questions.
        from features.chain_log import ChainLog
        chain_log = ChainLog()
        ask_ai = AskAI(bot, strike_manager=strike_manager)
        # The members switch needs the Ascended Punks role id (verification config).
        ask_ai.verification_system = verification_system
        # The launch loop needs it, and ask_ai is local to on_ready.
        bot.ask_ai = ask_ai
        # Hits ON our members, kept 90 days, for "who hit us?" (features/incoming_attacks.py).
        from features.incoming_attacks import IncomingAttacks
        incoming_attacks = IncomingAttacks()
        bot.add_listener(ask_ai.on_message, 'on_message')
        from features.ask_ai import ShowDataView
        bot.add_view(ShowDataView(ask_ai))   # keeps old 📎 buttons answering after a restart
        from features.announce import DraftView, PostedView
        bot.add_view(DraftView(ask_ai.drafts))   # draft buttons say "expired" after a restart
        bot.add_view(PostedView(ask_ai.drafts))  # same for "Also create event"
        # What @ApexPunk can look up live and act on (features/ask_live.py,
        # features/ask_actions.py): the same managers the slash commands use.
        from types import SimpleNamespace
        ask_ai.live = SimpleNamespace(
            bot=bot, war_tracker=war_tracker, chain_tracker=chain_tracker,
            chain_event_manager=chain_event_manager, availability_manager=availability_manager,
            fly_tracker=fly_tracker, target_manager=target_manager, enemy_watchlist=enemy_watchlist,
            territory_tracker=territory_tracker)
        from features.ask_actions import ActionView
        bot.add_view(ActionView(ask_ai.actions, ask_ai.live))   # ✅/❌ cards say "expired" after a restart

        # Initialize faction tools
        await setup_faction_commands(bot)

        # Register slash commands
        await setup_commands(
            bot, inactivity_tracker, chain_tracker, war_tracker, verification_system,
            event_reminder_manager=event_reminder_manager,
            role_sync_manager=role_sync_manager,
            enemy_watchlist=enemy_watchlist,
            stakeout_manager=stakeout_manager,
            fly_tracker=fly_tracker,
            strike_manager=strike_manager,
            chain_event_manager=chain_event_manager
        )

        # Sync slash commands with Discord (guild-specific for instant updates).
        # GUILD_ID comes from the top-of-file import: a local `from config import GUILD_ID`
        # here made it a local of all of on_ready, so the missed-mentions task (started
        # earlier) crashed with NameError reading it before this line ran (14/12/2026).
        try:
            guild = discord.Object(id=GUILD_ID)

            # Step 1: Copy commands to guild FIRST (before clearing)
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            logger.info(f'Synced {len(synced)} slash command(s) to guild {GUILD_ID}')

            # Step 2: Clear global commands (removes duplicates from other servers)
            bot.tree.clear_commands(guild=None)
            await bot.tree.sync()  # Sync empty global
            logger.info('Global commands cleared - no more duplicates')
        except Exception as e:
            logger.error(f'Failed to sync commands: {e}')

        # Start background tasks
        if not daily_inactivity_check.is_running():
            daily_inactivity_check.start()

        if not chain_update_check.is_running():
            chain_update_check.start()

        if not war_update_check.is_running():
            war_update_check.start()

        if not role_sync_check.is_running():
            role_sync_check.start()

        if not enemy_status_check.is_running():
            enemy_status_check.start()

        if not event_reminder_check.is_running():
            event_reminder_check.start()

        if not stakeout_check.is_running():
            stakeout_check.start()

        if not fly_check.is_running():
            fly_check.start()

        if not poll_end_check.is_running():
            poll_end_check.start()

        if not retal_check.is_running():
            retal_check.start()

        if not target_board_check.is_running():
            target_board_check.start()

        if not timezone_board_check.is_running():
            timezone_board_check.start()
        if not chain_log_check.is_running():
            chain_log_check.start()
        if not rules_sync_check.is_running():
            rules_sync_check.start()
        if not incoming_attacks_check.is_running():
            incoming_attacks_check.start()
        if not member_launch_check.is_running():
            member_launch_check.start()
        if not alive_beat.is_running():
            alive_beat.start()
        if not territory_check.is_running():
            territory_check.start()
        if not term_war_check.is_running():
            term_war_check.start()

        if not loop_watchdog.is_running():
            loop_watchdog.start()

        # Healthcheck HTTP endpoint for Docker (only starts if PORT is set,
        # so local runs aren't affected). Reports 200 if Discord is connected
        # AND every background loop is running; 503 otherwise.
        await _start_healthcheck_server()

        # Does every configured id still point at something real? Posted to
        # management rather than logged, because the failure it catches is
        # one that produces no error anywhere a human looks.
        try:
            from features.config_check import report as config_report
            outcome = await config_report(bot, bot.get_guild(GUILD_ID))
            if outcome and outcome != 'ok':
                logger.info(f'Config check: {outcome}')
        except Exception as e:
            logger.error(f'Config check failed: {e}')

        # Refresh the member command board. Runs last because it is the one
        # piece of startup that is purely cosmetic - it must never be the
        # reason the bot fails to come up, so it is both wrapped and silent
        # when the channel is not configured.
        try:
            from features.member_commands import refresh as refresh_commands
            result = await refresh_commands(bot)
            if result:
                logger.info(f'Member command board: {result}')

            # The pinned "how to get verified" post. Same pattern, different
            # audience: this one is the only instruction an UNVERIFIED member
            # can read, since the welcome pit is the only channel they see.
            from features.welcome_board import refresh as refresh_welcome
            result = await refresh_welcome(bot)
            if result:
                logger.info(f'Welcome board: {result}')

            # "How to ask @ApexPunk" guide in #commands-the-punk, posted once
            # and edited in place after (features/ask_help_post.py). After the
            # command board, which skips this message by its saved id.
            from features.ask_help_post import HelpPost, guide_text
            from config import ASK_AI_MEMBER_COOLDOWN_S, MEMBER_COMMANDS_CHANNEL_ID
            from features.member_launch import members_open
            ask_ai.help_post = HelpPost()
            result = await ask_ai.help_post.publish(bot.get_guild(GUILD_ID),
                                                    guide_text(members_open(), ASK_AI_MEMBER_COOLDOWN_S),
                                                    MEMBER_COMMANDS_CHANNEL_ID)
            logger.info(f'Ask guide post: {result}')

            from features.timezones import post_picker, refresh_board
            result = await post_picker(bot)
            if result:
                logger.info(f'Timezone picker: {result}')
            result = await refresh_board(bot, profile=activity_profile_manager)
            if result:
                logger.info(f'Timezone board: {result}')

            # Retal messages left over from before the restart, which the
            # store lost track of, would otherwise never be deleted.
            removed = await target_manager.sweep_stray_retals()
            if removed:
                logger.info(f'Targets: removed {removed} stray retal message(s)')
        except Exception as e:
            logger.error(f'Startup boards failed: {e}')

        logger.info('Bot is ready!')

    except Exception as e:
        logger.error(f'CRITICAL ERROR in on_ready: {e}')
        traceback.print_exc()


@tasks.loop(hours=24)
async def daily_inactivity_check():
    """Background task that runs every 24 hours to check for inactive members"""
    # Stamp the run first, so a crash halfway through doesn't make every
    # restart re-run it (see features/daily_catchup.py).
    try:
        from features.daily_catchup import save_last_run
        save_last_run(datetime.now(timezone.utc))
    except Exception as e:
        logger.error(f'Could not save daily check time: {e}')
    try:
        if inactivity_tracker:
            await inactivity_tracker.check_and_alert_inactive()
        # Weekly strike digest. Rides the daily loop and decides for itself
        # whether this is the day, so there is no second loop to keep alive.
        if strike_manager:
            await strike_manager.post_weekly_digest()

        # The Monday "who is quiet before we enlist" report. Rides the daily
        # loop and picks its own day, like the other weekly jobs.
        try:
            if war_tracker:
                await war_tracker.post_weekly_activity_check()
        except Exception as e:
            logger.error(f'Weekly activity check failed: {e}')

        # Torn-vs-Discord roster drift, weekly. Decides its own day, so
        # there is no extra loop to keep alive.
        try:
            from features.discord_roster import post_weekly_roster_check
            from config import ROSTER_CHECK_WEEKDAY, INACTIVITY_ALERTS_CHANNEL_ID
            await post_weekly_roster_check(
                bot, bot.get_guild(GUILD_ID), verification_system,
                INACTIVITY_ALERTS_CHANNEL_ID, ROSTER_CHECK_WEEKDAY)
        except Exception as e:
            logger.error(f'Weekly roster check failed: {e}')

        # Re-post the member command board if somebody deleted it. Cheap:
        # refresh() reads the channel and returns 'unchanged' unless the
        # board is actually missing or out of date.
        try:
            from features.member_commands import refresh as refresh_commands
            await refresh_commands(bot)
            from features.welcome_board import refresh as refresh_welcome
            await refresh_welcome(bot)
        except Exception as e:
            logger.error(f'Board refresh failed: {e}')

        # Channel cleanup. Rides the daily loop but sweeps WEEKLY - it
        # checks the weekday itself, so there is no second loop to keep
        # alive. Narrow by design: welcome pit and the war-tracker feed
        # only, never a channel you would cite in a dispute.
        try:
            from features.cleanup import CleanupManager
            swept = await CleanupManager(bot).sweep()
            if any(swept.values()):
                logger.info(f'Cleanup: {swept}')
        except Exception as e:
            logger.error(f'Cleanup failed: {e}')

        # Auto-verify using Torn's official Torn<->Discord account link, which the
        # player establishes through Torn itself and so proves ownership. A Discord
        # nickname does NOT - it's user-set, so anyone could claim another member's
        # Torn ID. Nickname matching stays manual/human-reviewed (/verify bulksync).
        # Unlinked members keep using /register as normal.
        if verification_system:
            guild = bot.get_guild(GUILD_ID)
            if guild:
                sync_result = await verification_system.autoverify_linked_members(guild)
                if sync_result:
                    logger.info(f"Daily auto-verify: {sync_result['verified']} verified via Torn link "
                                f"({sync_result['checked']} checked, "
                                f"{sync_result['unlinked']} not linked to Discord)")

                # Anyone still unregistered after auto-verify has not linked
                # their Torn account either, so the bot cannot find them on
                # its own - it has to ask them.
                try:
                    from features.lobby import run as lobby_run
                    await lobby_run(bot, guild, verification_system)
                except Exception as e:
                    logger.error(f'Lobby check failed: {e}')

                # Forum posts archive themselves after a week of quiet, and
                # an archived guide renders as "# unknown" everywhere the
                # index links to it. Pinning cannot hold them open: a forum
                # allows exactly one pinned post.
                try:
                    from features.guides import keep_unarchived
                    from config import GUIDES_HUB_CHANNEL_ID
                    n = await keep_unarchived(bot, GUIDES_HUB_CHANNEL_ID)
                    if n:
                        logger.info(f'Guides: un-archived {n} guide(s)')
                except Exception as e:
                    logger.error(f'Guides check failed: {e}')

                role_result = await verification_system.fixrole_members(guild)
                if role_result:
                    logger.info(f"Daily auto-verify: {role_result['fixed']} role(s) fixed, "
                                f"{role_result['failed']} failed")
    except Exception as e:
        logger.error(f'Error in daily inactivity check: {e}')


@daily_inactivity_check.before_loop
async def before_daily_check():
    """Wait until bot is ready before starting the daily check loop"""
    await bot.wait_until_ready()

    # Missed today's 00:00 TCT run (bot was down across midnight, e.g. the Mac
    # rebooted and sat locked)? Run it once now, then carry on as normal.
    try:
        from features.daily_catchup import load_last_run, missed_daily
        last = load_last_run()
        if missed_daily(last, datetime.now(timezone.utc)):
            logger.info(f'Daily inactivity check was missed (last ran {last}), running it now to catch up')
            await daily_inactivity_check()
    except Exception as e:
        logger.error(f'Daily check catch-up failed: {e}')

    # Wait until next 00:00 TCT (UTC) to start the loop
    now = datetime.now(timezone.utc)
    # Seconds elapsed since midnight UTC today
    seconds_since_midnight = now.hour * 3600 + now.minute * 60 + now.second
    # Seconds until next midnight UTC
    seconds_until_target = 86400 - seconds_since_midnight

    logger.info(f'Daily inactivity check will start in {seconds_until_target/3600:.1f} hours (at 00:00 TCT)')
    await asyncio.sleep(seconds_until_target)


@tasks.loop(minutes=1)
async def chain_update_check():
    """Background task that runs every minute to check chain updates"""
    try:
        if chain_tracker:
            await chain_tracker.check_chain_update()
    except Exception as e:
        logger.error(f'Error in chain update check: {e}')

    # A scheduled chain event begins here. Checked every minute so a 16:00
    # start is announced at 16:00 and not up to an hour late. A start the bot
    # slept through still fires, and still counts from its scheduled time -
    # the totals are derived from the window, not from when we woke up.
    try:
        if chain_event_manager:
            from features.chain_events import announce_text
            from config import CHAINING_CHANNEL_ID
            for ev in chain_event_manager.due():
                chain_event_manager.begin(ev)
                channel = bot.get_channel(CHAINING_CHANNEL_ID)
                if channel:
                    text = announce_text(ev)
                    # The Events tab only says "2 Events" in a sidebar, so
                    # the announcement carries the event's own link. Posting
                    # the raw URL is what renders the card with Interested,
                    # which is how a member gets their own reminder.
                    try:
                        from features.calendar_sync import event_link
                        from config import GUILD_ID as _g
                        link = event_link(_g, f"chain:{ev['id']}")
                        if link:
                            text += (
                                '\n\n' + link + '\n-# Click **Interested** '
                                'and Discord will remind you itself.')
                    except Exception as e:
                        logger.debug(f'Chain event link lookup failed: {e}')
                    await channel.send(text)
                else:
                    logger.warning('Chain event: chaining channel not found, '
                                   'started without announcing')
    except Exception as e:
        logger.error(f'Error starting scheduled chain event: {e}')


@chain_update_check.before_loop
async def before_chain_check():
    """Wait until bot is ready before starting the chain check loop"""
    await bot.wait_until_ready()
    logger.info('Chain update checker started (checks every minute)')


@tasks.loop(minutes=1)
async def war_update_check():
    """Background task that runs every minute to check war updates"""
    try:
        if war_tracker:
            await war_tracker.check_war_update()
        # Piggybacks on the same cached rankedwars fetch war_tracker just made,
        # so asking every minute costs no extra API call. It posts at most once
        # per war, roughly two days out.
        if availability_manager and war_tracker:
            await availability_manager.check_war_poll(war_tracker, VERIFIED_ROLE_NAME)
        # War end already auto-stops fly tracking; this is the missing other
        # half. Runs here rather than in the fly loop, because that one only
        # ticks while tracking is already on.
        if fly_tracker and war_tracker:
            await fly_tracker.auto_start_for_new_war()
        # Farming check. Reads one page of the attacks log, so it is cheap
        # enough to run on the same minute tick as everything else here.
        if war_tracker:
            await war_tracker.check_turtle_alerts()
        # Pre-war revive check. Reuses the same cached rankedwars fetch, so
        # quiet ticks cost nothing; the per-member profile calls only happen on
        # the tick that actually posts, at most twice per war.
        if war_tracker:
            await war_tracker.check_revive_status()
    except Exception as e:
        logger.error(f'Error in war update check: {e}')


@war_update_check.before_loop
async def before_war_check():
    """Wait until bot is ready before starting the war check loop"""
    await bot.wait_until_ready()
    logger.info('War update checker started (checks every minute)')


@tasks.loop(hours=1)
async def role_sync_check():
    """
    Background task that runs every hour to sync roles, and to record an
    activity-profile snapshot from the same faction fetch (avoids a second
    Torn API call for the activity profile feature).
    """
    try:
        faction_members = None
        if (role_sync_manager and role_sync_manager.config.get('enabled', True)
                and role_sync_manager.position_roles) or activity_profile_manager:
            from utils.torn_api import fetch_faction_members
            faction_members = await fetch_faction_members()

        if role_sync_manager:
            await role_sync_manager.sync_all_members(faction_members=faction_members)

        # Strike records keep the name from the day they were written; follow
        # Torn renames on the same roster read (the 12/12/2026 digest still
        # said "3340684" for Pie_man). Only on a good read: None = Torn down.
        if strike_manager and faction_members:
            try:
                names = {str(tid): (m or {}).get('name') for tid, m in faction_members.items()}
                n = strike_manager.follow_renames(names)
                if n:
                    await strike_manager.save()
                    logger.info(f'Strikes: updated {n} record name(s) after a Torn rename')
            except Exception as e:
                logger.error(f'Strike rename follow failed: {e}')

        # Discord's own Events tab, so "what is coming up" has an answer that
        # does not scroll away. Hourly rather than daily: an event scheduled
        # now should show up within the hour, not at the next midnight.
        try:
            from features.calendar_sync import sync as calendar_sync
            from config import GUILD_ID as _gid
            synced = await calendar_sync(bot, bot.get_guild(_gid),
                                         chain_event_manager, war_tracker)
            # The chat reads a saved copy of the Events tab (made hourly by the
            # reminder loop); refresh it when the sync changed the tab, or chat
            # kept quoting a removed event for up to an hour (audit 29/11/2026).
            if synced and (synced.get('created') or synced.get('updated') or synced.get('removed')):
                from features.event_reminders import save_events_tab
                save_events_tab(await bot.get_guild(_gid).fetch_scheduled_events())
        except Exception as e:
            logger.error(f'Calendar sync failed: {e}')
        if activity_profile_manager and faction_members:
            await activity_profile_manager.record_snapshot(faction_members)
        # The timezone board rides this tick too: the roster it needs for
        # "who is awake right now" was just fetched, so keeping the clocks
        # current costs no extra API call. Editing one embed, not posting.
        try:
            from features.timezones import refresh_board
            await refresh_board(bot, roster=faction_members,
                                profile=activity_profile_manager)
        except Exception as e:
            logger.error(f'Timezone board refresh failed: {e}')
    except Exception as e:
        logger.error(f'Error in role sync check: {e}')


@role_sync_check.before_loop
async def before_role_sync():
    """Wait until bot is ready before starting role sync"""
    await bot.wait_until_ready()
    logger.info('Role sync checker started (checks every hour)')


@tasks.loop(minutes=15)
async def enemy_status_check():
    """Background task that runs every 15 minutes to check enemy status"""
    try:
        if enemy_watchlist and enemy_watchlist.get_enemy_count() > 0:
            await enemy_watchlist.check_all_enemies(post_updates=True)
    except Exception as e:
        logger.error(f'Error in enemy status check: {e}')


@enemy_status_check.before_loop
async def before_enemy_check():
    """Wait until bot is ready before starting enemy check"""
    await bot.wait_until_ready()
    logger.info('Enemy status checker started (checks every 15 minutes)')


@tasks.loop(hours=1)
async def event_reminder_check():
    """Background task that runs every hour to check for events starting in ~35 hours"""
    try:
        if event_reminder_manager:
            await event_reminder_manager.check_and_announce_events()
            await event_reminder_manager.check_calendar_events()
            await event_reminder_manager.check_newsletters()
    except Exception as e:
        logger.error(f'Error in event reminder check: {e}')


@event_reminder_check.before_loop
async def before_event_reminder_check():
    """Wait until bot is ready before starting event reminder check"""
    await bot.wait_until_ready()
    logger.info('Event reminder checker started (checks every hour for 35h advance reminders)')


@tasks.loop(minutes=15)
async def stakeout_check():
    """Background task that runs every 15 minutes to check stakeout targets"""
    try:
        if stakeout_manager and stakeout_manager.get_stakeout_count() > 0:
            await stakeout_manager.check_all_stakeouts()
    except Exception as e:
        logger.error(f'Error in stakeout check: {e}')


@stakeout_check.before_loop
async def before_stakeout_check():
    """Wait until bot is ready before starting stakeout check"""
    await bot.wait_until_ready()
    logger.info('Stakeout checker started (checks every 15 minutes)')


@tasks.loop(seconds=60)
async def fly_check():
    """Background task that runs every 60 seconds to track enemy flights during war"""
    try:
        if fly_tracker and fly_tracker.enabled:
            await fly_tracker.check_flights()
    except Exception as e:
        logger.error(f'Error in fly check: {e}')


@fly_check.before_loop
async def before_fly_check():
    """Wait until bot is ready before starting fly check"""
    await bot.wait_until_ready()
    logger.info('Fly checker started (checks every 60 seconds while fly tracking is on)')


@tasks.loop(minutes=1)
async def poll_end_check():
    """Background task to check if any availability polls have ended"""
    try:
        if availability_manager:
            await availability_manager.check_poll_endings()
    except Exception as e:
        logger.error(f'Error in poll end check: {e}')


@poll_end_check.before_loop
async def before_poll_end_check():
    """Wait until bot is ready before starting poll end check"""
    await bot.wait_until_ready()
    logger.info('Poll end checker started (checks every minute)')


@tasks.loop(seconds=30)
async def retal_check():
    """Post, update and delete retal messages. 30s because the retal window is
    only 5 minutes, and Torn refreshes the attack log about that often anyway."""
    try:
        if target_manager:
            await target_manager.retal_tick()
    except Exception as e:
        logger.error(f'Error in retal check: {e}')


@retal_check.before_loop
async def before_retal_check():
    await bot.wait_until_ready()
    logger.info('Retal checker started (checks every 30 seconds)')


@tasks.loop(minutes=2)
async def target_board_check():
    """Refresh the pinned target board: statuses, stats, 7-day expiry."""
    try:
        if target_manager:
            await target_manager.refresh_board()
    except Exception as e:
        logger.error(f'Error in target board check: {e}')


@target_board_check.before_loop
async def before_target_board_check():
    await bot.wait_until_ready()
    logger.info('Target board started (refreshes every 2 minutes)')


@tasks.loop(minutes=5)
async def timezone_board_check():
    """Keep the timezone board's clocks current. It shows exact times
    ("6:44 pm"), and redrawn only hourly they were up to 59 minutes behind,
    which is the very "pinged at 4am" mistake the board exists to prevent.
    One cached roster lookup per redraw."""
    try:
        from features.timezones import refresh_board
        await refresh_board(bot, profile=activity_profile_manager)
    except Exception as e:
        logger.error(f'Error in timezone board check: {e}')


@timezone_board_check.before_loop
async def before_timezone_board_check():
    await bot.wait_until_ready()
    logger.info('Timezone board started (refreshes every 5 minutes)')


@tasks.loop(minutes=5)
async def chain_log_check():
    """Save every finished chain's per-member hits for a year (features/chain_log.py).
    Also walks back 60 days once, a page at a time, to backfill."""
    try:
        if chain_log is not None:
            await chain_log.tick()
    except Exception as e:
        logger.error(f'Error in chain log check: {e!r}')


@chain_log_check.before_loop
async def before_chain_log_check():
    await bot.wait_until_ready()
    logger.info('Chain log started (checks for finished chains every 5 minutes)')


@tasks.loop(minutes=30)
async def rules_sync_check():
    """Copy #faction-edicts into data/faction_rules_live.md so "@ApexPunk what's
    the OC rule?" quotes the rules as posted (features/rules_sync.py)."""
    try:
        # One-time handover of the rules posts from Pat to the bot.
        if rules_store is not None and rules_store.data.get('takeover_pending'):
            await rules_store.takeover()
        elif rules_store is not None and rules_store.data.get('message_ids'):
            # Keep Discord matching data/rules_posts.json: edits only what
            # differs, and reposts in order if a post was deleted by hand.
            summary = await rules_store.publish()
            if not summary.startswith('0 '):
                logger.info(f'Rules posts: {summary}')
        from features.rules_sync import refresh
        await refresh(bot)
        # Torn's event calendar for @ApexPunk (fetched at most once a day).
        from features.torn_events import refresh as refresh_calendar
        await refresh_calendar()
    except Exception as e:
        logger.error(f'Error in rules sync: {e!r}')


@rules_sync_check.before_loop
async def before_rules_sync_check():
    await bot.wait_until_ready()
    logger.info('Rules sync started (reads #faction-edicts every 30 minutes)')


@tasks.loop(minutes=10)
async def incoming_attacks_check():
    """Save hits ON our members (features/incoming_attacks.py). The first
    runs walk back 30 days, at most 20 pages a tick, 3 s apart."""
    try:
        if incoming_attacks is not None:
            await incoming_attacks.tick()
    except Exception as e:
        logger.error(f'Error in incoming attacks check: {e!r}')


@incoming_attacks_check.before_loop
async def before_incoming_attacks_check():
    await bot.wait_until_ready()


@tasks.loop(minutes=1)
async def member_launch_check():
    """Members go live at ASK_AI_MEMBERS_FROM: the guide is updated and the
    launch announcement posted, once (features/member_launch.py)."""
    try:
        from features.member_launch import launch_tick
        # bot.ask_ai, not ask_ai: that name only exists inside on_ready
        # (the first deploy logged NameError every minute).
        result = await launch_tick(bot, getattr(bot, 'ask_ai', None), GUILD_ID)
        if result:
            logger.info(f'Member launch: {result}')
    except Exception as e:
        logger.error(f'Error in member launch check: {e!r}')


@tasks.loop(minutes=2)
async def territory_check():
    """Territory wars we are in: alerts, the pinned board, summaries, and
    hourly racket changes (features/territory.py). One Torn call a tick."""
    try:
        if territory_tracker is not None:
            await territory_tracker.tick()
    except Exception as e:
        logger.error(f'Error in territory check: {e!r}')


@tasks.loop(minutes=1)
async def term_war_check():
    """Termed ranked wars only (features/term_war.py): the enemy board,
    breach watch and win-score alert. Does nothing for a normal war."""
    try:
        if term_war_tracker is not None:
            await term_war_tracker.tick()
    except Exception as e:
        logger.error(f'Error in term war check: {e!r}')


@term_war_check.before_loop
async def before_term_war_check():
    await bot.wait_until_ready()


@territory_check.before_loop
async def before_territory_check():
    await bot.wait_until_ready()


@tasks.loop(minutes=1)
async def alive_beat():
    """Heartbeat for missed_mentions: the time the bot was last up, so a restart can tell real downtime."""
    from features.missed_mentions import beat
    beat()


@alive_beat.before_loop
async def before_alive_beat():
    await bot.wait_until_ready()


@member_launch_check.before_loop
async def before_member_launch_check():
    await bot.wait_until_ready()
    logger.info('Incoming attacks log started (every 10 minutes)')


def _background_loops():
    """Every feature loop, by name. One list, shared by the health page and
    the watchdog, so a new loop cannot be added to one and forgotten in the other."""
    return {
        'daily_inactivity_check': daily_inactivity_check,
        'chain_update_check': chain_update_check,
        'war_update_check': war_update_check,
        'role_sync_check': role_sync_check,
        'enemy_status_check': enemy_status_check,
        'event_reminder_check': event_reminder_check,
        'stakeout_check': stakeout_check,
        'fly_check': fly_check,
        'poll_end_check': poll_end_check,
        'retal_check': retal_check,
        'target_board_check': target_board_check,
        'timezone_board_check': timezone_board_check,
        'chain_log_check': chain_log_check,
        'rules_sync_check': rules_sync_check,
        'incoming_attacks_check': incoming_attacks_check,
        'member_launch_check': member_launch_check,
        'alive_beat': alive_beat,
        'territory_check': territory_check,
        'term_war_check': term_war_check,
    }


# Consecutive watchdog ticks (5 min apart) that found the bot still broken
# AFTER trying to repair it. At the limit the process exits so Docker's
# restart policy starts a fresh one: Docker only LABELS a container unhealthy,
# it never restarts it, so without this a stuck bot stays stuck until a human
# notices.
WATCHDOG_EXIT_AFTER = 3
_unhealthy_ticks = 0


def _still_broken(loops):
    """What is wrong right now, or [] when everything is fine."""
    problems = [name for name, loop in loops.items() if not loop.is_running()]
    # latency is inf/nan while the gateway is disconnected. discord.py
    # reconnects by itself within seconds to minutes; 10+ minutes is stuck.
    if bot.is_closed() or not bot.is_ready() or not math.isfinite(bot.latency):
        problems.append('discord connection')
    return problems


@tasks.loop(minutes=5)
async def loop_watchdog():
    """Restart any background task loop that has stopped unexpectedly, and
    restart the whole bot if that does not fix it."""
    global _unhealthy_ticks
    loops = _background_loops()
    for name, loop in loops.items():
        if not loop.is_running():
            try:
                loop.start()
                logger.info(f'Watchdog: restarted dead loop {name}')
            except RuntimeError as e:
                logger.warning(f'Watchdog: could not restart {name}: {e}')

    problems = _still_broken(loops)
    if not problems:
        _unhealthy_ticks = 0
        return
    _unhealthy_ticks += 1
    logger.warning(f'Watchdog: still broken ({", ".join(problems)}), '
                   f'strike {_unhealthy_ticks}/{WATCHDOG_EXIT_AFTER}')
    if _unhealthy_ticks >= WATCHDOG_EXIT_AFTER:
        logger.critical('Watchdog: not recovering, exiting so Docker restarts the bot')
        logging.shutdown()  # flush bot.log before the process goes
        os._exit(1)


@loop_watchdog.before_loop
async def before_loop_watchdog():
    await bot.wait_until_ready()
    logger.info('Loop watchdog started (checks every 5 minutes)')


@bot.event
async def on_member_join(member):
    """Welcome new members when they join the server"""
    from config import WELCOME_CHANNEL_ID

    # Use plain text channel names (not <#ID> mentions) so unverified users can read them
    # Plain channel names, not <#ID> mentions: an unverified member cannot
    # see those channels, and Discord renders a mention they cannot resolve
    # as a dead "#unknown-channel".
    #
    # Step 1 leads with the Torn link rather than /register because it is the
    # one that cannot go wrong - no ID to mistype, no impersonating somebody
    # else, and it proves ownership from Torn's side. /register stays as the
    # fallback for anyone who has not linked.
    welcome_message = (
        f"🎉 Welcome to Ascended Punks, {member.mention}!\n\n"
        f"1️⃣ **Get verified** in **#welcome-pit**, either way:\n"
        f" • Link Torn to Discord ({TORN_LINK_HOW}), and the bot "
        f"picks you up automatically overnight.\n"
        f" • Or run `/register` with your Torn ID (the number in your "
        f"Torn profile URL).\n"
        f"2️⃣ Head to **#faction-edicts** and read the rules.\n"
        f"3️⃣ Once you're Verified, jump into **#punk-plaza** and say hi.\n\n"
        f"⚠️ Never paste an API key in Discord, here or anywhere else. "
        f"The bot never asks for one.\n"
        f"Stuck registering? Ask here, or message Ikaros22 [3571142] in Torn."
    )

    # Send to welcome channel
    if WELCOME_CHANNEL_ID:
        channel = bot.get_channel(WELCOME_CHANNEL_ID)
        if channel:
            try:
                await channel.send(welcome_message)
                logger.info(f'Welcomed new member: {member.name}')
                return
            except Exception as e:
                logger.error(f'Failed to send welcome message to channel: {e}')
        else:
            logger.info(f'Welcome channel {WELCOME_CHANNEL_ID} not found')

    # Fallback: DM the user only if channel send failed
    try:
        await member.send(welcome_message.replace(member.mention, member.name))
        logger.info(f'Welcomed new member via DM (channel unavailable): {member.name}')
    except Exception as e:
        logger.error(f'Failed to DM welcome message to {member.name}: {e}')


def command_log_line(name, options, user, channel):
    """One readable bot.log line per slash command (Pat, 26/11/2026: the
    weekly check reads these to see which commands get used and which fail;
    before this, a command left no trace unless it crashed). Option values
    are cut short so a long announcement text doesn't flood the log."""
    opts = ' '.join(f'{k}={" ".join(str(v).split())[:40]}' for k, v in (options or {}).items() if v is not None)
    return f'Command /{name}{" " + opts if opts else ""} by {user} in #{channel}'


def _command_bits(interaction, command):
    name = getattr(command, 'qualified_name', None) or getattr(interaction.command, 'qualified_name', '?')
    try:
        options = dict(iter(interaction.namespace))
    except Exception:
        options = {}
    return command_log_line(name, options, interaction.user, getattr(interaction.channel, 'name', '?'))


@bot.event
async def on_app_command_completion(interaction, command):
    """Fires after a slash command finished without raising."""
    logger.info(_command_bits(interaction, command))


@bot.tree.error
async def on_app_command_error(interaction, error):
    """A slash command raised: log it as an ERROR (the watch flags those) and
    tell the person, instead of Discord's silent "The application did not
    respond"."""
    logger.error(f'{_command_bits(interaction, interaction.command)} FAILED: {error!r}',
                 exc_info=getattr(error, 'original', error))
    msg = 'Something went wrong with that command. It has been logged.'
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
        pass


@bot.event
async def on_error(event, *args, **kwargs):
    """Global error handler"""
    logger.error(f'Error in {event}:')
    import traceback
    traceback.print_exc()


def _validate_config():
    """Check required environment variables are present and non-zero.

    Returns a list of human-readable errors (empty if the config is valid).
    """
    errors = []
    if not BOT_TOKEN:
        errors.append('DISCORD_TOKEN is not set')
    if not TORN_API_KEY:
        errors.append('TORN_API_KEY is not set')
    if not GUILD_ID:
        errors.append('GUILD_ID is not set (or is 0)')
    if not TORN_FACTION_ID:
        errors.append('TORN_FACTION_ID is not set (or is 0)')
    return errors


# Run the bot
if __name__ == '__main__':
    config_errors = _validate_config()
    if config_errors:
        logger.error('ERROR: Configuration is incomplete:')
        for e in config_errors:
            logger.info(f'  - {e}')
        logger.info('Check your environment variables (.env, or ~/Projects/mac-server/env/apexpunk.env on the Mac).')
        sys.exit(1)

    try:
        bot.run(BOT_TOKEN)
    except discord.LoginFailure:
        logger.error('ERROR: Invalid bot token!')
        logger.info('Please check your DISCORD_TOKEN env variable.')
    except Exception as e:
        logger.error(f'ERROR: Failed to start bot: {e}')
