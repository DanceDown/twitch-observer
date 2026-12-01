"""PostgreSQL storage for durable Discord notification retries."""

from __future__ import annotations

from dataclasses import dataclass

from psycopg.types.json import Jsonb

from ..records import DiscordOutboxRecord
from ..repositories import DiscordOutboxRepository
from ._utils import require_row
from .database import PostgresDatabase


@dataclass(slots=True)
class PostgresDiscordOutboxRepository(DiscordOutboxRepository):
    """Keep FIFO ordering within a target without blocking unrelated targets."""

    database: PostgresDatabase

    async def enqueue(self, discord_channel_id: int, embed: dict[str, object]) -> DiscordOutboxRecord:
        """Persist one embed and return its stable queue identifier."""
        async with self.database.async_cursor() as cursor:
            await cursor.execute(
                "INSERT INTO discord_outbox (discord_channel_id, embed) VALUES (%s, %s) RETURNING message_id",
                (discord_channel_id, Jsonb(embed)),
            )
            row = require_row(await cursor.fetchone(), operation="discord_outbox.enqueue")
        return DiscordOutboxRecord(int(row[0]), discord_channel_id, embed)

    async def list_due(self, *, limit: int, discord_channel_id: int | None = None) -> list[DiscordOutboxRecord]:
        """Select only the oldest pending message per channel once it is due."""
        async with self.database.read_cursor() as cursor:
            await cursor.execute(
                """
                SELECT o.message_id, o.discord_channel_id, o.embed
                FROM discord_outbox AS o
                WHERE o.failed = FALSE AND o.next_attempt_at <= NOW()
                  AND (%s::bigint IS NULL OR o.discord_channel_id = %s)
                  AND NOT EXISTS (
                      SELECT 1 FROM discord_outbox AS earlier
                      WHERE earlier.discord_channel_id = o.discord_channel_id
                        AND earlier.message_id < o.message_id AND earlier.failed = FALSE
                  )
                ORDER BY o.message_id LIMIT %s
                """,
                (discord_channel_id, discord_channel_id, max(1, limit)),
            )
            rows = await cursor.fetchall()
        return [DiscordOutboxRecord(int(row[0]), int(row[1]), row[2]) for row in rows]

    async def acknowledge(self, message_id: int) -> None:
        """Delete only after successful delivery."""
        async with self.database.async_cursor() as cursor:
            await cursor.execute("DELETE FROM discord_outbox WHERE message_id = %s", (message_id,))

    async def postpone(self, message_id: int, *, delay_seconds: float, error: str, failed: bool = False) -> None:
        """Keep transient failures for later; retain permanent failures for inspection."""
        async with self.database.async_cursor() as cursor:
            await cursor.execute(
                """
                UPDATE discord_outbox SET attempts = attempts + 1, last_error = %s,
                    next_attempt_at = NOW() + %s * INTERVAL '1 second', failed = %s
                WHERE message_id = %s
                """,
                (error, max(0.0, delay_seconds), failed, message_id),
            )
