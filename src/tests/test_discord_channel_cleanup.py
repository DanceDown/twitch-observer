from __future__ import annotations

import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from src.config import AppConfig
from src.entrypoints.discord.client import ObserverDiscordClient
from src.events.discord_results import DiscordCommandResult
from src.localization import Localizer
from src.services.replies import AutoReplyService, ChannelEventAutoReplyService
from src.services.thread_lifecycle_service import ThreadLifecycleService
from src.tests.test_channel_command_service import (
    FakeIRCGateway,
    FakeTrackedChannelsNotifier,
    FakeTwitchAPI,
    InMemoryChannelRepository,
    InMemoryThreadRepository,
)


def _client() -> ObserverDiscordClient:
    client = ObserverDiscordClient(
        config=AppConfig(discord_application_id=None, discord_delivery_max_attempts=1),
        services=SimpleNamespace(
            thread=SimpleNamespace(
                handle_deleted_discord_channel=AsyncMock(),
            )
        ),
        ui_data_provider=None,
        localizer=Localizer.from_directory(),
    )
    client.is_ready = lambda: True
    return client


def _not_found(code: int = 10003) -> discord.NotFound:
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": code, "message": "missing"})


async def _deliver(client: ObserverDiscordClient, kind: str) -> None:
    if kind == "tracking":
        await client.send_tracking_embed(10, discord.Embed())
    else:
        await client.send_channel_result(10, DiscordCommandResult(title="test", message="test"))


def _mock_target(client: ObserverDiscordClient, *, cached: bool = False, error: Exception | None = None):
    target = MagicMock(spec=discord.TextChannel)
    target.id = 10
    target.send = AsyncMock(side_effect=error)
    client.get_channel = lambda channel_id: target if cached else None
    client.get_partial_messageable = lambda channel_id: target
    client.fetch_channel = AsyncMock(side_effect=AssertionError("Unexpected channel lookup"))
    return target


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tracking", "result"])
@pytest.mark.parametrize("cached", [False, True])
async def test_successful_delivery_sends_once_without_existence_requests(kind: str, cached: bool) -> None:
    client = _client()
    target = _mock_target(client, cached=cached)
    await _deliver(client, kind)
    target.send.assert_awaited_once()
    client.fetch_channel.assert_not_awaited()
    client._services.thread.handle_deleted_discord_channel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tracking", "result"])
@pytest.mark.parametrize(
    "error",
    [
        discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"code": 50001, "message": "missing access"}),
        discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "unavailable"),
        _not_found(10008),
        aiohttp.ServerDisconnectedError(),
        TimeoutError(),
    ],
)
async def test_failed_delivery_preserves_configuration_for_other_errors(kind: str, error: Exception) -> None:
    client = _client()
    target = _mock_target(client, error=error)
    if isinstance(error, discord.Forbidden | discord.NotFound):
        with pytest.raises(type(error)):
            await _deliver(client, kind)
    else:
        await _deliver(client, kind)
    target.send.assert_awaited_once()
    client.fetch_channel.assert_not_awaited()
    client._services.thread.handle_deleted_discord_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_preserves_unknown_channel_error_when_cleanup_fails() -> None:
    client = _client()
    _mock_target(client, error=_not_found())
    client._services.thread.handle_deleted_discord_channel.side_effect = RuntimeError("database down")
    with pytest.raises(discord.NotFound):
        await client.send_tracking_embed(10, discord.Embed())
    client._services.thread.handle_deleted_discord_channel.assert_awaited_once_with(10)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [socket.gaierror(-2, "DNS unavailable"), aiohttp.ServerDisconnectedError(), TimeoutError()])
async def test_persisted_delivery_propagates_network_errors_to_outbox(error: Exception) -> None:
    client = _client()
    target = _mock_target(client, error=error)
    with pytest.raises(type(error)):
        await client.send_persisted_embed(10, discord.Embed())
    target.send.assert_awaited_once()
    client.fetch_channel.assert_not_awaited()
    client._services.thread.handle_deleted_discord_channel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tracking", "result"])
@pytest.mark.parametrize("cached", [False, True])
async def test_failed_delivery_cleans_unknown_channel(kind: str, cached: bool) -> None:
    client = _client()
    target = _mock_target(client, cached=cached, error=_not_found())
    with pytest.raises(discord.NotFound):
        await _deliver(client, kind)
    target.send.assert_awaited_once()
    client.fetch_channel.assert_not_awaited()
    client._services.thread.handle_deleted_discord_channel.assert_awaited_once_with(10)


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_deleted_context_cleanup_is_idempotent_and_preserves_shared_irc_subscriptions(shared: bool) -> None:
    threads = InMemoryThreadRepository()
    thread = await threads.create(owner_id=1, discord_channel_id=10)
    channels = InMemoryChannelRepository()
    await channels.add_channel(thread.thread_id, "42")
    if shared:
        other = await threads.create(owner_id=2, discord_channel_id=20)
        await channels.add_channel(other.thread_id, "42")
    irc = FakeIRCGateway()
    notifier = FakeTrackedChannelsNotifier()
    twitch = FakeTwitchAPI()
    twitch.get_channel_by_id = AsyncMock(return_value=SimpleNamespace(login="example"))
    service = ThreadLifecycleService(
        thread_repository=threads,
        channel_repository=channels,
        twitch_api=twitch,
        irc_gateway=irc,
        tracked_channels_notifier=notifier,
    )
    await service.handle_deleted_discord_channel(10)
    await service.handle_deleted_discord_channel(10)
    assert await threads.get_by_discord_channel_id(10) is None
    assert irc.left == ([] if shared else ["example"])
    assert notifier.notifications == 1
    if shared:
        assert await threads.get_by_discord_channel_id(20) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("current_thread", [None, SimpleNamespace(enabled=False)])
async def test_prepared_auto_replies_are_skipped_when_context_is_removed_or_disabled(current_thread) -> None:
    repository = SimpleNamespace(get_by_thread_id=AsyncMock(return_value=current_thread))
    twitch = SimpleNamespace(send_chat_message=AsyncMock())
    pattern_service = object.__new__(AutoReplyService)
    pattern_service.thread_repository = repository
    pattern_service.twitch_api = twitch
    await pattern_service._send_reply_and_notify(SimpleNamespace(match=SimpleNamespace(thread=SimpleNamespace(thread_id=1))))
    event_service = object.__new__(ChannelEventAutoReplyService)
    event_service.thread_repository = repository
    event_service.twitch_api = twitch
    result = await event_service._send_channel_event_auto_reply(
        configured_event=None,
        context=SimpleNamespace(thread=SimpleNamespace(thread_id=1)),
        account=None,
        metadata=None,
        rendered_message="hello",
    )
    assert result is None
    twitch.send_chat_message.assert_not_awaited()
