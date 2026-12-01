"""Lifecycle wrapper around the Discord client implementation."""

from __future__ import annotations

import logging
from contextlib import suppress

import aiohttp
import discord

from src.config import AppConfig
from src.database.records import DiscordOutboxRecord
from src.database.repositories import DiscordOutboxRepository
from src.events.discord_results import DiscordCommandResult
from src.localization import Localizer
from src.services.discord_outbox_service import DiscordOutboxService, PermanentDiscordDeliveryError
from src.services.discord_presence_service import DiscordPresenceStatusSender
from src.services.patterns import TrackingNotificationSender
from src.utils.discord_embeds import build_result_embed

from .client import ObserverDiscordClient
from .service_bundle import DiscordServiceBundle
from .ui_data import DiscordUIDataProvider

logger = logging.getLogger(__name__)


class DiscordEntrypoint(TrackingNotificationSender, DiscordPresenceStatusSender):
    """Entrypoint managing the Discord client lifecycle."""

    def __init__(
        self,
        config: AppConfig,
        services: DiscordServiceBundle,
        *,
        ui_data_provider: DiscordUIDataProvider,
        localizer: Localizer,
        outbox_repository: DiscordOutboxRepository,
    ) -> None:
        """Create the entrypoint wrapper around the concrete Discord client."""
        self._config = config
        self._client = ObserverDiscordClient(
            config=config,
            services=services,
            ui_data_provider=ui_data_provider,
            localizer=localizer,
        )
        self._outbox = DiscordOutboxService(
            repository=outbox_repository,
            sender=self,
            poll_interval_seconds=config.discord_outbox_poll_interval_seconds,
            retry_delay_seconds=config.discord_outbox_retry_delay_seconds,
            send_timeout_seconds=config.discord_outbox_send_timeout_seconds,
            batch_size=config.discord_outbox_batch_size,
        )

    async def start(self) -> None:
        """Connect the Discord bot if a token is configured."""
        if not self._config.discord_bot_token:
            logger.info("No Discord bot token configured; the Discord entrypoint is disabled.")
            return
        await self._outbox.start()
        try:
            await self._client.start(self._config.discord_bot_token)
        finally:
            await self._outbox.stop()

    async def stop(self) -> None:
        """Close the Discord client."""
        await self._outbox.stop()
        if not self._client.is_closed():
            await self._client.close()

    async def send_tracking_embed(
        self,
        discord_channel_id: int,
        embed: discord.Embed,
        *,
        channel_login: str | None = None,
        thread_id: int | None = None,
    ) -> None:
        """Persist a prepared tracking embed before trying Discord delivery."""
        _ = thread_id, channel_login
        if not self._config.discord_bot_token:
            return
        await self._outbox.submit(discord_channel_id, embed.to_dict())

    def is_delivery_ready(self) -> bool:
        """Expose connection readiness without making an existence request."""
        return bool(self._config.discord_bot_token) and self._client.is_ready()

    async def deliver_discord_message(self, message: DiscordOutboxRecord) -> None:
        """Translate Discord transport failures for the durable queue."""
        if not self.is_delivery_ready():
            raise ConnectionError("Discord is reconnecting.")
        try:
            await self._client.send_persisted_embed(message.discord_channel_id, discord.Embed.from_dict(message.embed))
        except discord.NotFound as error:
            raise PermanentDiscordDeliveryError(str(error)) from error
        except discord.HTTPException as error:
            if error.status == 400:
                raise PermanentDiscordDeliveryError(str(error)) from error
            raise

    async def send_account_result(
        self,
        discord_user_id: int,
        discord_channel_id: int | None,
        result: DiscordCommandResult,
    ) -> None:
        """Queue account updates for their source channel, or DM when no channel exists."""
        if not self._config.discord_bot_token:
            return
        if discord_channel_id is not None:
            await self.send_channel_result(discord_channel_id, result)
            return
        with suppress(discord.HTTPException, discord.Forbidden):
            await self._client.send_user_result(discord_user_id, result)

    async def send_channel_result(self, discord_channel_id: int, result: DiscordCommandResult) -> None:
        """Persist a runtime result for immediate or later Discord delivery."""
        if not self._config.discord_bot_token:
            return
        await self._outbox.submit(discord_channel_id, build_result_embed(result).to_dict())

    async def set_status_text(self, text: str) -> None:
        """Update the bot's visible global Discord custom status."""
        if not self._config.discord_bot_token or not self._client.is_ready():
            return
        with suppress(discord.HTTPException, discord.ConnectionClosed, aiohttp.ClientConnectionError):
            await self._client.set_status_text(text)
