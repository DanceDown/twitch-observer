from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.database.records import ChatPatternSeedRecord, PatternRecord, ThreadRecord
from src.entrypoints.twitch_irc.parser import build_chat_message_event, parse_irc_message
from src.events.twitch_events import TwitchChatMessageEvent, TwitchChatSendRequest
from src.localization import Localizer
from src.services.chat.matcher import ChatPatternMatcher
from src.services.replies.message_sender import AutoReplyMessageSender, DUPLICATE_MESSAGE_SUFFIX
from src.services.replies.pattern_auto_reply_service import AutoReplyService, _PatternAutoReplyDelivery
from src.services.replies.channel_event_auto_reply_service import ChannelEventAutoReplyService
from src.gateways.twitch_api import TwitchAPIError
from src.utils.discord_embeds import TrackingEmbedRequest, build_tracking_embed
from src.utils.pattern_matching import PatternCompileCache, matches_pattern_content


def _pattern(**changes) -> PatternRecord:
    return replace(
        PatternRecord(
            thread_id=1,
            pattern_id=1,
            regex="hello",
            channel_scope_mode="all_tracked",
            channel_scope_ids=(),
            user_scope_mode="all_users",
            user_scope_ids=(),
            sub_state="all",
            offline_state="both",
            is_regex=False,
            case_sensitive=False,
            color=None,
            disabled=False,
            priority=0,
        ),
        **changes,
    )


def _event(text="hello", **changes) -> TwitchChatMessageEvent:
    return TwitchChatMessageEvent(
        channel_login="example", author_login="alice", author_id="7", broadcaster_id="42", content=text, **changes
    )


@pytest.mark.parametrize(
    ("expression", "regex", "case", "content", "expected"),
    [
        ("hello", False, False, "HELLO", True),
        ("hello", False, True, "HELLO", False),
        ("hello", False, False, "say hello", False),
        ("hello", False, False, "hello world", False),
        ("!hello", False, False, "!hello", True),
        (r"hello|bye", True, False, "hello world", False),
        (r"hello|bye", True, False, "BYE", True),
        (r"hello.*", True, False, "hello world", True),
        ("a+b", False, False, "a+b", True),
        ("hello", False, False, "hello\nworld", False),
    ],
)
def test_exact_match_requires_the_whole_message(expression, regex, case, content, expected) -> None:
    pattern = _pattern(regex=expression, is_regex=regex, case_sensitive=case, exact_match=True)
    for cache in (None, PatternCompileCache()):
        assert matches_pattern_content(pattern, _event(content), compile_cache=cache) is expected


@pytest.mark.parametrize("suffix", ["\u034f", " \u034f", "\u200b", " \u2060", "\U000e0000", " \u034f\u034f"])
@pytest.mark.parametrize("regex", [False, True])
def test_duplicate_suffix_does_not_break_exact_or_anchored_matches(suffix: str, regex: bool) -> None:
    pattern = _pattern(regex="^hello$" if regex else "hello", is_regex=regex, exact_match=True)
    assert matches_pattern_content(pattern, _event("hello" + suffix))
    assert not matches_pattern_content(pattern, _event("hello\u034fworld"))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["normal", "subscription", "both"])
@pytest.mark.parametrize("notice", [None, "sub", "resub"])
async def test_message_type_filter_is_independent_from_subscriber_badges(kind, notice) -> None:
    seed = ChatPatternSeedRecord(1, 1, "hello", False, False, 9, False, message_type=kind)
    fallback = replace(seed, pattern_id=2, priority=0, message_type="both")
    repository = SimpleNamespace(
        list_chat_match_seeds=AsyncMock(return_value=[seed, fallback]), hydrate_chat_match_candidates=AsyncMock(return_value=[])
    )
    event = _event(message_kind="usernotice" if notice else "privmsg", notice_type=notice, raw_tags={"badges": "subscriber/6"})
    await ChatPatternMatcher(repository).find_matches(event)
    selected = repository.hydrate_chat_match_candidates.await_args.kwargs["seeds"]
    allowed = kind == "both" or ((kind == "subscription") == bool(notice))
    assert selected[0].pattern_id == (1 if allowed else 2)
    assert repository.list_chat_match_seeds.await_args.kwargs["sender_is_sub"] is True


@pytest.mark.parametrize("notice", ["sub", "resub"])
@pytest.mark.parametrize("language", ["english", "german"])
def test_subscription_embed_has_only_personal_text_and_localized_month_header(notice, language) -> None:
    raw = f"@login=alice;display-name=Alice;msg-id={notice};msg-param-cumulative-months=6;room-id=42;user-id=7;system-msg=SYSTEM_PREFIX :tmi.twitch.tv USERNOTICE #example :hello"
    event = build_chat_message_event(parse_irc_message(raw))
    assert event is not None and event.content == "hello"
    thread = ThreadRecord(1, 1, 1, True, None, language)
    embed = build_tracking_embed(TrackingEmbedRequest(event, _pattern(), thread, Localizer.from_directory(), None))
    assert "SYSTEM_PREFIX" not in embed.description
    assert embed.description.endswith("hello")
    assert "6" in embed.description
    assert "sub" in embed.description.lower()


@pytest.mark.parametrize("notice", ["sub", "resub", "subgift", "submysterygift", "raid"])
def test_subscription_notices_without_personal_text_do_not_enter_chat_pipeline(notice) -> None:
    raw = f"@login=alice;msg-id={notice};room-id=42;user-id=7;system-msg=SYSTEM :tmi.twitch.tv USERNOTICE #example"
    assert build_chat_message_event(parse_irc_message(raw)) is None
    assert build_chat_message_event(parse_irc_message(raw + " :   ")) is None


def _request(message="hello", sender="7", channel="42") -> TwitchChatSendRequest:
    return TwitchChatSendRequest("token", "client", sender, channel, message, "parent")


@pytest.mark.asyncio
async def test_duplicate_sender_alternates_only_consecutive_identical_wire_messages() -> None:
    sender = AutoReplyMessageSender()
    gateway = SimpleNamespace(send_chat_message=AsyncMock(return_value="sent"))
    for text in ("hello", "hello", "hello", "other", "hello"):
        await sender.send(gateway, _request(text), bypass_duplicates=True)
    requests = [call.args[0] for call in gateway.send_chat_message.await_args_list]
    assert [request.message for request in requests] == ["hello", "hello" + DUPLICATE_MESSAGE_SUFFIX, "hello", "other", "hello"]
    assert all(request.reply_parent_message_id == "parent" for request in requests)


@pytest.mark.asyncio
async def test_duplicate_sender_isolated_by_sender_and_channel_and_option() -> None:
    sender = AutoReplyMessageSender()
    gateway = SimpleNamespace(send_chat_message=AsyncMock(return_value="sent"))
    for request in (_request(), _request(sender="8"), _request(channel="43")):
        await sender.send(gateway, request, bypass_duplicates=True)
    await sender.send(gateway, _request(), bypass_duplicates=False)
    await sender.send(gateway, _request(), bypass_duplicates=True)
    assert [call.args[0].message for call in gateway.send_chat_message.await_args_list] == ["hello"] * 4 + [
        "hello" + DUPLICATE_MESSAGE_SUFFIX
    ]


@pytest.mark.asyncio
async def test_duplicate_sender_does_not_advance_after_failed_send() -> None:
    sender = AutoReplyMessageSender()
    gateway = SimpleNamespace(send_chat_message=AsyncMock(side_effect=["id", RuntimeError("failed"), "id"]))
    await sender.send(gateway, _request(), bypass_duplicates=True)
    with pytest.raises(RuntimeError):
        await sender.send(gateway, _request(), bypass_duplicates=True)
    await sender.send(gateway, _request(), bypass_duplicates=True)
    assert [call.args[0].message for call in gateway.send_chat_message.await_args_list] == [
        "hello",
        "hello" + DUPLICATE_MESSAGE_SUFFIX,
        "hello" + DUPLICATE_MESSAGE_SUFFIX,
    ]


@pytest.mark.asyncio
async def test_duplicate_sender_serializes_parallel_sends_for_same_pair_and_bounds_cache() -> None:
    sender = AutoReplyMessageSender(cache_size=2)

    async def send(request):
        await asyncio.sleep(0)
        return "sent"

    gateway = SimpleNamespace(send_chat_message=AsyncMock(side_effect=send))
    await asyncio.gather(*(sender.send(gateway, _request(), bypass_duplicates=True) for _ in range(4)))
    assert [call.args[0].message for call in gateway.send_chat_message.await_args_list] == ["hello", "hello" + DUPLICATE_MESSAGE_SUFFIX] * 2
    await sender.send(gateway, _request(channel="43"), bypass_duplicates=True)
    await sender.send(gateway, _request(channel="44"), bypass_duplicates=True)
    assert len(sender._states) == 2
    assert ("7", "42") not in sender._states


@pytest.mark.asyncio
async def test_duplicate_suffix_never_sends_a_payload_over_twitch_limit() -> None:
    sender = AutoReplyMessageSender()
    gateway = SimpleNamespace(send_chat_message=AsyncMock(return_value="sent"))
    request = _request("x" * 500)
    await sender.send(gateway, request, bypass_duplicates=True)
    with pytest.raises(TwitchAPIError):
        await sender.send(gateway, request, bypass_duplicates=True)
    gateway.send_chat_message.assert_awaited_once()
    short_request = _request("x" * 498)
    await sender.send(gateway, short_request, bypass_duplicates=True)
    await sender.send(gateway, short_request, bypass_duplicates=True)
    assert len(gateway.send_chat_message.await_args.args[0].message) == 500


@pytest.mark.asyncio
async def test_pattern_and_event_replies_share_duplicate_state_and_store_actual_wire_text(monkeypatch) -> None:
    sender = AutoReplyMessageSender()
    gateway = SimpleNamespace(send_chat_message=AsyncMock(return_value="sent"))
    thread = ThreadRecord(1, 1, 1, True, None)
    repository = SimpleNamespace(get_by_thread_id=AsyncMock(return_value=thread))
    messages = SimpleNamespace(save_bot_twitch_message=AsyncMock())
    account = SimpleNamespace(access_token="token", client_id="client", twitch_user_id="7", twitch_login="bot")
    pattern_service = AutoReplyService(
        thread_repository=repository,
        channel_repository=None,
        pattern_repository=None,
        message_repository=messages,
        account_repository=None,
        twitch_api=gateway,
        token_refresh_skew_seconds=0,
        tracking_notifier=None,
        account_notifier=None,
        message_sender=sender,
    )
    event_service = ChannelEventAutoReplyService(
        thread_repository=repository,
        channel_repository=None,
        adapter_event_repository=None,
        adapter_event_action_repository=None,
        message_repository=messages,
        account_repository=None,
        twitch_api=gateway,
        tracking_notifier=None,
        token_refresh_skew_seconds=0,
        message_sender=sender,
    )
    for cls in (AutoReplyService, ChannelEventAutoReplyService):
        monkeypatch.setattr(cls, "_resolve_account_display_name", AsyncMock(return_value="Bot"))
        monkeypatch.setattr(cls, "_notify_auto_reply", AsyncMock())
    monkeypatch.setattr("src.services.replies.pattern_auto_reply_service.safe_get_twitch_user_by_login", AsyncMock(return_value=None))
    reply = SimpleNamespace(bypass_duplicates=True, reply_as_reply=False)
    delivery = _PatternAutoReplyDelivery(
        event=_event(),
        match=SimpleNamespace(thread=thread, pattern=_pattern()),
        matching_reply=reply,
        rendered_message="hello",
        account=account,
        channel_user=None,
    )
    await pattern_service._send_reply_and_notify(delivery)
    result = await event_service._send_channel_event_auto_reply(
        configured_event=SimpleNamespace(event_id=1),
        context=SimpleNamespace(thread=thread, reply=reply, source_channel=None, notify_action=None),
        account=account,
        metadata=SimpleNamespace(event=SimpleNamespace(twitch_channel_id="42"), channel_login="example"),
        rendered_message="hello",
    )
    assert result == (1, 1)
    assert [call.args[0].message for call in gateway.send_chat_message.await_args_list] == ["hello", "hello" + DUPLICATE_MESSAGE_SUFFIX]
    assert [call.args[0].content for call in messages.save_bot_twitch_message.await_args_list] == [
        "hello",
        "hello" + DUPLICATE_MESSAGE_SUFFIX,
    ]
    assert event_service._notify_auto_reply.await_args.kwargs["reply_message"] == "hello"
