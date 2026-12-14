"""Missed @mentions while the bot was down (Pat 14/12/2026). Hand-rolled fakes, no mocking library."""
import asyncio

from features import missed_mentions as mm

BOT_ID = 4242


class Author:
    def __init__(self, bot=False):
        self.bot = bot


class Msg:
    def __init__(self, content, bot=False, roles=()):
        self.content, self.author, self.role_mentions = content, Author(bot), list(roles)
        self.replies = []

    async def reply(self, text, mention_author=True):
        self.replies.append(text)


class Channel:
    name = '🤖-ask-apexpunk'

    def __init__(self, msgs):
        self.msgs, self.asked_after = msgs, None

    def history(self, after=None, limit=100, oldest_first=True):
        self.asked_after = after

        async def gen():
            for m in self.msgs:
                yield m
        return gen()


class Guild:
    def __init__(self, ch):
        self.text_channels = [ch]


class User:
    id = BOT_ID


class Bot:
    user = User()


def test_heartbeat_round_trip(tmp_path):
    f = str(tmp_path / 'alive.json')
    assert mm.last_beat(f) is None                  # first run ever: nothing to compare
    mm.beat(f, now=1000.0)
    assert mm.last_beat(f) == 1000.0


def test_a_quick_redeploy_is_not_downtime():
    assert mm.downtime_start(None, 5000) is None
    assert mm.downtime_start(4800, 5000) is None    # 200 s gap: a deploy, say nothing
    assert mm.downtime_start(1000, 5000) == 1000    # 66 min gap: really down


def test_never_looks_back_more_than_a_day():
    now = 10 * 86400
    assert mm.downtime_start(0, now) == now - mm.LOOK_BACK_MAX_S


def test_only_typed_mentions_from_people_count_and_capped():
    msgs = [Msg(f'<@{BOT_ID}> what are my stats?'), Msg('just chatting'), Msg(f'<@{BOT_ID}> hi', bot=True)]
    msgs += [Msg(f'<@!{BOT_ID}> q{i}') for i in range(10)]
    got = mm.missed(msgs, BOT_ID)
    assert got[0] is msgs[0] and len(got) == mm.MAX_REPLIES
    assert all(not m.author.bot for m in got)


def test_catch_up_says_sorry_once_each_only_after_real_downtime():
    asked = Msg(f'<@{BOT_ID}> do you like me?')
    ch = Channel([asked, Msg('lol')])
    sent = asyncio.run(mm.catch_up(Bot(), Guild(ch), last=1000.0, now=1000.0 + 17 * 3600))
    assert sent == 1 and asked.replies == [mm.SORRY]
    # a normal restart: nothing read, nothing sent
    ch2 = Channel([Msg(f'<@{BOT_ID}> hey')])
    assert asyncio.run(mm.catch_up(Bot(), Guild(ch2), last=1000.0, now=1060.0)) == 0
    assert ch2.asked_after is None


def test_sorry_text_follows_house_style():
    assert '—' not in mm.SORRY
