"""Say sorry for @ApexPunk questions missed while the bot was down (Pat, 14/12/2026).

Why: on 05/12 the Mac slept for ~17 h. twiggstar asked @ApexPunk three things in #ask-apexpunk, got
nothing, and wrote "don't think ApexPunk likes me much!". Pat picked a short "sorry, I was offline,
ask again?" reply over answering old questions late (late answers to old questions can confuse).

How it works, like a shop's "back in 5 min" sign in reverse:
- Every minute the bot writes the time to data/alive.json (its heartbeat).
- On startup, if the last heartbeat is more than 10 minutes old, the bot WAS down. It reads
  #ask-apexpunk from that moment on and replies once to each @ApexPunk message it never saw.
- Only the downtime window is read, capped at 24 h and 5 replies, so a normal restart (a deploy,
  under a minute) never apologises for anything.
"""
import json
import time
from datetime import datetime, timezone

ALIVE_FILE = 'data/alive.json'
DOWN_AFTER_S = 10 * 60          # a gap longer than this = the bot was really down, not just redeployed
LOOK_BACK_MAX_S = 24 * 60 * 60  # never dig further back than a day
MAX_REPLIES = 5                 # a long outage must not turn into a wall of apologies
SORRY = "Sorry, I was offline for a while and missed this 🙏 Ask me again and I'll answer now."


def beat(path: str = ALIVE_FILE, now: float | None = None) -> None:
    """Write the heartbeat. Never raises: a full disk must not break the loop that calls it."""
    try:
        with open(path, 'w') as f:
            json.dump({'t': now if now is not None else time.time()}, f)
    except OSError:
        pass


def last_beat(path: str = ALIVE_FILE) -> float | None:
    """When the bot was last alive, or None (first run ever, or the file is broken)."""
    try:
        with open(path) as f:
            return float(json.load(f)['t'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def downtime_start(last: float | None, now: float) -> float | None:
    """The moment to read missed messages from, or None when the bot wasn't really down."""
    if last is None or now - last <= DOWN_AFTER_S:
        return None
    return max(last, now - LOOK_BACK_MAX_S)


def mentions_bot(message, bot_id: int) -> bool:
    """A real @ApexPunk typed by a person (the user mention or the bot's role), same rule as ask_ai."""
    if getattr(getattr(message, 'author', None), 'bot', False):
        return False
    text = getattr(message, 'content', '') or ''
    if f'<@{bot_id}>' in text or f'<@!{bot_id}>' in text:
        return True
    # The bot's managed role (its tag) counts too; its member id equals the bot id
    for role in getattr(message, 'role_mentions', None) or []:
        tags = getattr(role, 'tags', None)
        if tags is not None and getattr(tags, 'bot_id', None) == bot_id:
            return True
    return False


def missed(messages, bot_id: int) -> list:
    """The @ApexPunk messages to apologise to: oldest first, at most MAX_REPLIES."""
    return [m for m in messages if mentions_bot(m, bot_id)][:MAX_REPLIES]


async def catch_up(bot, guild, last: float | None, now: float | None = None) -> int:
    """Run once on startup. Returns how many sorry-replies were sent."""
    from features.ask_channels import find_channel
    now = now if now is not None else time.time()
    since = downtime_start(last, now)
    if since is None or guild is None or bot.user is None:
        return 0
    channel = find_channel(guild, 'home')
    if channel is None:
        return 0
    after = datetime.fromtimestamp(since, tz=timezone.utc)
    seen = [m async for m in channel.history(after=after, limit=100, oldest_first=True)]
    sent = 0
    for m in missed(seen, bot.user.id):
        try:
            await m.reply(SORRY, mention_author=True)
            sent += 1
        except Exception:
            pass                    # deleted meanwhile, or no permission: skip that one
    return sent
