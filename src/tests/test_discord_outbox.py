from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from src.database.postgres.discord_outbox import PostgresDiscordOutboxRepository
from src.database.postgres.threads import PostgresThreadRepository
from src.database.records import DiscordOutboxRecord
from src.entrypoints.discord.entrypoint import DiscordEntrypoint
from src.events.discord_results import DiscordCommandResult
from src.services.discord_outbox_service import DiscordOutboxService, PermanentDiscordDeliveryError
from src.tests.test_postgres_channel_cleanup import cleanup_database  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("cleanup_database")]


def _service(repository, sender):
    return DiscordOutboxService(
        repository, sender, poll_interval_seconds=0.1, retry_delay_seconds=30, send_timeout_seconds=1, batch_size=20
    )


def _sender():
    return SimpleNamespace(is_delivery_ready=lambda: True, deliver_discord_message=AsyncMock())


async def _rows(db):
    async with db.read_cursor() as cursor:
        await cursor.execute("SELECT message_id, discord_channel_id, embed, attempts, failed FROM discord_outbox ORDER BY message_id")
        return await cursor.fetchall()


async def test_dns_failure_survives_restart_and_retries_only_when_due(request):
    db = request.getfixturevalue("cleanup_database")
    repository = PostgresDiscordOutboxRepository(db)
    sender = _sender()
    sender.deliver_discord_message.side_effect = socket.gaierror(-2, "Name or service not known")
    service = _service(repository, sender)
    embed = discord.Embed(description="persist me", color=0x123456)
    embed.add_field(name="field", value="value")
    await service.submit(10, embed.to_dict())
    rows = await _rows(db)
    assert len(rows) == 1 and rows[0][2] == embed.to_dict() and rows[0][3:] == (1, False)
    await service.run_once()
    sender.deliver_discord_message.assert_awaited_once()
    async with db.async_cursor() as cursor:
        await cursor.execute("UPDATE discord_outbox SET next_attempt_at = NOW()")
    restarted_sender = _sender()
    restarted = _service(PostgresDiscordOutboxRepository(db), restarted_sender)
    await restarted.run_once()
    assert await _rows(db) == []
    assert restarted_sender.deliver_discord_message.await_args.args[0].embed == embed.to_dict()


async def test_disconnected_notifications_are_kept_and_delivered_in_channel_order(request):
    db = request.getfixturevalue("cleanup_database")
    sender = _sender()
    sender.is_delivery_ready = lambda: False
    service = _service(PostgresDiscordOutboxRepository(db), sender)
    await service.submit(10, {"description": "first"})
    await service.submit(10, {"description": "second"})
    await service.run_once()
    sender.deliver_discord_message.assert_not_awaited()
    assert len(await _rows(db)) == 2
    sender.is_delivery_ready = lambda: True
    await service.run_once()
    assert len(await _rows(db)) == 1
    await service.run_once()
    assert [call.args[0].embed["description"] for call in sender.deliver_discord_message.await_args_list] == ["first", "second"]
    assert await _rows(db) == []


async def test_failed_channel_does_not_block_another_channel_or_allow_overtaking(request):
    db = request.getfixturevalue("cleanup_database")
    sender = _sender()

    async def deliver(message):
        if message.discord_channel_id == 10:
            raise OSError("network unavailable")

    sender.deliver_discord_message.side_effect = deliver
    service = _service(PostgresDiscordOutboxRepository(db), sender)
    await service.submit(10, {"description": "blocked head"})
    await service.submit(10, {"description": "must wait"})
    await service.submit(20, {"description": "delivered"})
    await service.run_once()
    assert [row[1] for row in await _rows(db)] == [10, 10]
    assert [call.args[0].discord_channel_id for call in sender.deliver_discord_message.await_args_list] == [10, 20]


async def test_permanent_failure_is_retained_for_inspection_without_infinite_retries(request):
    db = request.getfixturevalue("cleanup_database")
    sender = _sender()
    sender.deliver_discord_message.side_effect = PermanentDiscordDeliveryError("invalid embed")
    service = _service(PostgresDiscordOutboxRepository(db), sender)
    await service.submit(10, {"description": "invalid"})
    await service.run_once()
    sender.deliver_discord_message.assert_awaited_once()
    assert (await _rows(db))[0][4] is True


async def test_worker_shutdown_during_send_preserves_unacknowledged_row(request):
    db = request.getfixturevalue("cleanup_database")
    repository = PostgresDiscordOutboxRepository(db)
    await repository.enqueue(10, {"description": "in flight"})
    started = asyncio.Event()

    async def deliver(message):
        started.set()
        await asyncio.Event().wait()

    sender = _sender()
    sender.deliver_discord_message.side_effect = deliver
    service = _service(repository, sender)
    await service.start()
    await asyncio.wait_for(started.wait(), timeout=1)
    await service.stop()
    assert len(await _rows(db)) == 1


async def test_send_timeout_leaves_message_pending(request):
    db = request.getfixturevalue("cleanup_database")
    sender = _sender()

    async def deliver(message):
        await asyncio.Event().wait()

    sender.deliver_discord_message.side_effect = deliver
    service = _service(PostgresDiscordOutboxRepository(db), sender)
    service.send_timeout_seconds = 0.01
    await service.submit(10, {"description": "retry after timeout"})
    assert (await _rows(db))[0][3:] == (1, False)


async def test_concurrent_submit_and_retry_do_not_send_the_same_row_twice(request):
    db = request.getfixturevalue("cleanup_database")
    sender = _sender()
    service = _service(PostgresDiscordOutboxRepository(db), sender)
    await asyncio.gather(service.submit(10, {"description": "one"}), service.run_once())
    await service.run_once()
    sender.deliver_discord_message.assert_awaited_once()
    assert await _rows(db) == []


async def test_context_cleanup_removes_pending_and_failed_notifications(request):
    db = request.getfixturevalue("cleanup_database")
    repository = PostgresDiscordOutboxRepository(db)
    first = await repository.enqueue(10, {"description": "pending"})
    await repository.postpone(first.message_id, delay_seconds=0, error="invalid", failed=True)
    await repository.enqueue(10, {"description": "pending"})
    await repository.enqueue(20, {"description": "other context"})
    await PostgresThreadRepository(db).delete_by_discord_channel_id(10)
    assert [row[1] for row in await _rows(db)] == [20]


async def test_outbox_migration_is_additive_and_idempotent(request):
    db = request.getfixturevalue("cleanup_database")
    threads = PostgresThreadRepository(db)
    thread = await threads.create(owner_id=1, discord_channel_id=10)
    async with db.async_cursor() as cursor:
        await cursor.execute("DROP TABLE discord_outbox")
    migration = (Path(__file__).parents[1] / "database/migrations/2026-12-01-add-discord-outbox.sql").read_text(encoding="utf-8")
    async with db.async_cursor() as cursor:
        await cursor.execute(migration)
    await PostgresDiscordOutboxRepository(db).enqueue(10, {"description": "keep me"})
    for _ in range(2):
        async with db.async_cursor() as cursor:
            await cursor.execute(migration)
    assert len(await _rows(db)) == 1
    assert await threads.get_by_discord_channel_id(10) == thread


async def test_runtime_result_and_tracking_use_same_persistent_queue(request):
    db = request.getfixturevalue("cleanup_database")
    entrypoint = object.__new__(DiscordEntrypoint)
    entrypoint._config = SimpleNamespace(discord_bot_token="token")
    entrypoint._client = SimpleNamespace(is_ready=lambda: False)
    entrypoint._outbox = _service(PostgresDiscordOutboxRepository(db), entrypoint)
    await entrypoint.send_tracking_embed(10, discord.Embed(description="tracking"))
    await entrypoint.send_channel_result(10, DiscordCommandResult(title="result", message="event"))
    assert len(await _rows(db)) == 2


@pytest.mark.parametrize("status", [403, 400, 404])
async def test_transport_classification_keeps_permission_errors_retryable(request, status):
    entrypoint = object.__new__(DiscordEntrypoint)
    entrypoint._config = SimpleNamespace(discord_bot_token="token")
    error_class = {403: discord.Forbidden, 400: discord.HTTPException, 404: discord.NotFound}[status]
    error = error_class(SimpleNamespace(status=status, reason="failure"), {"code": 50001, "message": "failure"})
    entrypoint._client = SimpleNamespace(is_ready=lambda: True, send_persisted_embed=AsyncMock(side_effect=error))
    with pytest.raises(discord.Forbidden if status == 403 else PermanentDiscordDeliveryError):
        await entrypoint.deliver_discord_message(DiscordOutboxRecord(1, 10, {"description": "test"}))
