"""Durable retry handling for prepared Discord channel notifications."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Protocol

from src.database.records import DiscordOutboxRecord
from src.database.repositories import DiscordOutboxRepository

logger = logging.getLogger(__name__)


class PermanentDiscordDeliveryError(Exception):
    """A malformed or deleted target cannot be fixed by retrying the same payload."""


class DiscordOutboxSender(Protocol):
    """Narrow runtime transport used by the durable notification queue."""

    def is_delivery_ready(self) -> bool:
        """Return whether Discord is currently available for sending."""
        ...

    async def deliver_discord_message(self, message: DiscordOutboxRecord) -> None:
        """Attempt one delivery, raising when it did not succeed."""
        ...


@dataclass(slots=True)
class DiscordOutboxService:
    """Persist before sending and retry each target independently in FIFO order."""

    repository: DiscordOutboxRepository
    sender: DiscordOutboxSender
    poll_interval_seconds: float
    retry_delay_seconds: float
    send_timeout_seconds: float
    batch_size: int
    _locks: dict[int, asyncio.Lock] = field(default_factory=dict, init=False)
    _task: asyncio.Task[None] | None = field(default=None, init=False)

    async def submit(self, discord_channel_id: int, embed: dict[str, object]) -> None:
        """Durably enqueue a notification, trying its first delivery immediately."""
        message = await self.repository.enqueue(discord_channel_id, embed)
        await self._attempt(message)

    async def start(self) -> None:
        """Start replaying notifications, including those from previous app runs."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="discord-outbox")

    async def stop(self) -> None:
        """Cancel in-flight work; all unacknowledged rows stay persisted."""
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def run_once(self) -> None:
        """Retry a bounded batch of due channel heads without blocking other targets."""
        if not self.sender.is_delivery_ready():
            return
        messages = await self.repository.list_due(limit=self.batch_size)
        results = await asyncio.gather(*(self._attempt(message) for message in messages), return_exceptions=True)
        for message, result in zip(messages, results, strict=True):
            if isinstance(result, BaseException):
                logger.error("Discord outbox processing failed message_id=%s: %s", message.message_id, result)

    async def _attempt(self, message: DiscordOutboxRecord) -> None:
        lock = self._locks.setdefault(message.discord_channel_id, asyncio.Lock())
        async with lock:
            if not self.sender.is_delivery_ready():
                return
            due = await self.repository.list_due(limit=1, discord_channel_id=message.discord_channel_id)
            if not due or due[0].message_id != message.message_id:
                return
            try:
                async with asyncio.timeout(self.send_timeout_seconds):
                    await self.sender.deliver_discord_message(message)
            except PermanentDiscordDeliveryError as error:
                await self.repository.postpone(message.message_id, delay_seconds=0, error=str(error), failed=True)
                logger.error("Discord outbox delivery requires intervention message_id=%s: %s", message.message_id, error)
            except Exception as error:
                await self.repository.postpone(message.message_id, delay_seconds=self.retry_delay_seconds, error=str(error))
                logger.warning(
                    "Discord notification retained for retry message_id=%s channel_id=%s: %s",
                    message.message_id,
                    message.discord_channel_id,
                    error,
                )
            else:
                await self.repository.acknowledge(message.message_id)

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.exception("Discord outbox retry pass failed; pending notifications remain in PostgreSQL.")
            await asyncio.sleep(self.poll_interval_seconds)
