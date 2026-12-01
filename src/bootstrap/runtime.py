"""Entrypoint and runtime worker assembly."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from src.database.postgres import PostgresDiscordOutboxRepository
from src.entrypoints.discord import DiscordEntrypoint
from src.entrypoints.discord.ui_data import DiscordUIDataProvider
from src.entrypoints.twitch_irc import TwitchIRCEntrypoint
from src.services.account_polling_service import DeviceFlowPollingService
from src.services.batched_message_repository import BatchedMessageRepository
from src.services.discord_presence_service import DiscordPresenceService
from src.services.irc_bootstrap_service import IRCBootstrapService
from src.services.tracking_delivery_queue import OrderedTrackingDeliveryService
from src.services.twitch_live_monitor_service import TwitchLiveMonitorService
from src.services.twitch_metadata_refresh_service import TwitchMetadataRefreshService

from .models import ApplicationCore, ApplicationEntrypoints, ApplicationGateways, ApplicationRuntime, ApplicationServices


def build_entrypoints(
    core: ApplicationCore,
    services: ApplicationServices,
    gateways: ApplicationGateways,
) -> ApplicationEntrypoints:
    """Create Discord and IRC entrypoints and bind Discord delivery relays."""
    discord_entrypoint = DiscordEntrypoint(
        config=core.config,
        services=services.discord,
        ui_data_provider=DiscordUIDataProvider(queries=services.ui_queries),
        localizer=core.localizer,
        outbox_repository=PostgresDiscordOutboxRepository(core.database),
    )
    services.runtime_coordinator.bind_discord(discord_entrypoint)
    twitch_irc_entrypoint = TwitchIRCEntrypoint(gateways.twitch_irc, message_processor=services.chat_pipeline)
    return ApplicationEntrypoints(twitch_irc=twitch_irc_entrypoint, discord=discord_entrypoint)


def build_runtime(
    core: ApplicationCore,
    services: ApplicationServices,
    gateways: ApplicationGateways,
) -> ApplicationRuntime:
    """Create background workers and connect ordered delivery to chat processing."""
    message_write_batcher = core.message_repository if isinstance(core.message_repository, BatchedMessageRepository) else None
    tracking_delivery_queue = OrderedTrackingDeliveryService(
        sender=services.runtime_coordinator.tracking.sender,
        stop_timeout_seconds=core.config.discord_tracking_delivery_stop_timeout_seconds,
        per_target_rate_per_second=core.config.discord_tracking_delivery_per_target_rate_per_second,
        per_target_burst=core.config.discord_tracking_delivery_per_target_burst,
        twitch_colors=core.twitch_directory,
    )
    services.runtime_coordinator.tracking.bind(tracking_delivery_queue)
    services.chat_pipeline.completion_notifier = tracking_delivery_queue
    services.chat_reactions.completion_notifier = tracking_delivery_queue
    live_monitor_service = TwitchLiveMonitorService(
        channel_repository=core.channel_repository,
        twitch_api=core.twitch_bundle,
        poll_interval_seconds=core.config.twitch_live_monitor_poll_interval_seconds,
        batch_size=core.config.twitch_live_monitor_batch_size,
        refresh_on_startup=core.config.twitch_live_monitor_refresh_on_startup,
        on_change=services.live_state_orchestrator,
    )
    services.runtime_coordinator.bind_tracked_channels_notifier(_LiveMonitorTrackedChannelsNotifier(live_monitor_service))

    irc_bootstrap_service = IRCBootstrapService(
        channel_repository=core.channel_repository,
        twitch_api=core.twitch_bundle,
        irc_gateway=gateways.twitch_irc,
        connect_timeout_seconds=core.config.irc_bootstrap_connect_timeout_seconds,
        resync_interval_seconds=core.config.irc_channel_resync_interval_seconds,
    )
    metadata_refresh_service = TwitchMetadataRefreshService(
        directory=core.twitch_directory,
        refresh_interval_seconds=float(max(1, core.config.twitch_metadata_refresh_interval_seconds)),
        request_spacing_seconds=max(0.0, core.config.twitch_metadata_refresh_request_spacing_seconds),
        batch_size=max(1, core.config.twitch_metadata_refresh_batch_size),
    )
    device_flow_poller = DeviceFlowPollingService(
        device_flow_repository=core.device_flow_repository,
        account_repository=core.account_repository,
        thread_repository=core.thread_repository,
        twitch_api=core.twitch_bundle,
        notifier=services.runtime_coordinator.accounts,
        poll_interval_seconds=core.config.twitch_device_flow_poll_interval_seconds,
        localizer=core.localizer,
    )
    presence_service = DiscordPresenceService(
        message_repository=core.message_repository,
        notifier=services.runtime_coordinator.presence,
        poll_interval_seconds=core.config.discord_presence_poll_interval_seconds,
        watchdog_interval_seconds=core.config.discord_presence_watchdog_interval_seconds,
        stale_after_seconds=core.config.discord_presence_stale_after_seconds,
        status_update_timeout_seconds=core.config.discord_presence_update_timeout_seconds,
        lookback_minutes=core.config.discord_presence_lookback_minutes,
        message_limit=core.config.discord_presence_message_limit,
        max_status_length=core.config.discord_presence_max_status_length,
    )
    return ApplicationRuntime(
        message_write_batcher=message_write_batcher,
        live_monitor_service=live_monitor_service,
        metadata_refresh_service=metadata_refresh_service,
        irc_bootstrap_service=irc_bootstrap_service,
        device_flow_poller=device_flow_poller,
        presence_service=presence_service,
        chat_pipeline=services.chat_pipeline,
        tracking_delivery_queue=tracking_delivery_queue,
    )


@dataclass(slots=True)
class _LiveMonitorTrackedChannelsNotifier:
    """Tiny adapter used by channel commands to wake the live monitor."""

    monitor: TwitchLiveMonitorService

    async def notify_tracked_channels_changed(self) -> None:
        """Signal that the set of tracked Twitch channels changed."""
        self.monitor.notify_tracked_channels_changed()


async def start_runtime(
    runtime: ApplicationRuntime,
    entrypoints: ApplicationEntrypoints,
    *,
    task_failure_callback: Callable[[asyncio.Task[object]], None] | None = None,
) -> None:
    """Start queues before entrypoints so incoming events always have consumers."""
    await runtime.tracking_delivery_queue.start()
    if runtime.message_write_batcher is not None:
        await runtime.message_write_batcher.start()
    await runtime.chat_pipeline.start()
    runtime.twitch_irc_task = asyncio.create_task(entrypoints.twitch_irc.start(), name="twitch-irc-entrypoint")
    runtime.discord_task = asyncio.create_task(entrypoints.discord.start(), name="discord-entrypoint")
    if task_failure_callback is not None:
        runtime.twitch_irc_task.add_done_callback(task_failure_callback)
        runtime.discord_task.add_done_callback(task_failure_callback)
    await runtime.live_monitor_service.start()
    await runtime.metadata_refresh_service.start()
    await runtime.irc_bootstrap_service.sync_persisted_channels()
    await runtime.irc_bootstrap_service.start_periodic_sync()
    await runtime.device_flow_poller.start()
    await runtime.presence_service.start()


async def stop_runtime(core: ApplicationCore, entrypoints: ApplicationEntrypoints, runtime: ApplicationRuntime) -> None:
    """Stop intake first, then drain queues and close external resources."""
    if runtime.twitch_irc_task is not None:
        runtime.twitch_irc_task.cancel()
        with suppress(asyncio.CancelledError):
            await runtime.twitch_irc_task
        runtime.twitch_irc_task = None
    await runtime.live_monitor_service.stop()
    await runtime.metadata_refresh_service.stop()
    await runtime.irc_bootstrap_service.stop_periodic_sync()
    await runtime.device_flow_poller.stop()
    await runtime.presence_service.stop()
    await runtime.chat_pipeline.stop()
    await runtime.tracking_delivery_queue.stop()
    if runtime.message_write_batcher is not None:
        await runtime.message_write_batcher.stop()
    await core.twitch_bundle.close()
    if runtime.discord_task is not None:
        runtime.discord_task.cancel()
        with suppress(asyncio.CancelledError):
            await runtime.discord_task
        runtime.discord_task = None
    await entrypoints.discord.stop()
    await entrypoints.twitch_irc.stop()
    await core.database.close()
