from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from psycopg.conninfo import make_conninfo

from src.config import AppConfig
from src.database.postgres import PostgresChannelRepository, PostgresDatabase, PostgresMessageRepository, PostgresThreadRepository
from src.events.twitch_events import TwitchChatMessageEvent


@pytest_asyncio.fixture
async def cleanup_database():
    config = AppConfig()
    schema_name = f"test_cleanup_{uuid4().hex}"
    async with await psycopg.AsyncConnection.connect(config.postgres_dsn, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name)))
        database = PostgresDatabase(
            config=SimpleNamespace(
                postgres_dsn=make_conninfo(config.postgres_dsn, options=f"-c search_path={schema_name}"),
                postgres_pool_size=2,
                postgres_pool_acquire_timeout_seconds=5,
            )
        )
        try:
            await database.open()
            async with database.async_cursor() as cursor:
                await cursor.execute((Path(__file__).parents[1] / "database" / "schema.sql").read_text(encoding="utf-8"))
            yield database
        finally:
            await database.close()
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema_name)))


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_account", [False, True])
async def test_cleanup_removes_all_channel_owned_data_and_preserves_other_context(cleanup_database, shared_account: bool) -> None:
    database = cleanup_database
    threads = PostgresThreadRepository(database=database)
    channels = PostgresChannelRepository(database=database)
    first = await threads.create(owner_id=1, discord_channel_id=10)
    second = await threads.create(owner_id=2, discord_channel_id=20)
    await channels.add_channel(first.thread_id, "42")
    await channels.add_channel(second.thread_id, "42")
    async with database.async_cursor() as cursor:
        await cursor.execute(
            "INSERT INTO twitch_account (discord_user_id, twitch_user_id, twitch_login, client_id) VALUES (1, '1', 'test', 'test') "
            "RETURNING account_id"
        )
        account_id = (await cursor.fetchone())[0]
        await cursor.execute("UPDATE thread SET account_id = %s WHERE thread_id = %s", (account_id, first.thread_id))
        if shared_account:
            await cursor.execute("UPDATE thread SET account_id = %s WHERE thread_id = %s", (account_id, second.thread_id))
        for thread in (first, second):
            await cursor.execute("INSERT INTO tracked_user VALUES (%s, '7')", (thread.thread_id,))
            await cursor.execute("INSERT INTO user_permissions VALUES (1, %s, 1)", (thread.thread_id,))
            await cursor.execute("INSERT INTO pattern (thread_id, regex) VALUES (%s, 'hello') RETURNING pattern_id", (thread.thread_id,))
            pattern_id = (await cursor.fetchone())[0]
            await cursor.execute("INSERT INTO pattern_channel_scope VALUES (%s, %s, '42')", (thread.thread_id, pattern_id))
            await cursor.execute("INSERT INTO pattern_user_scope VALUES (%s, %s, '7')", (thread.thread_id, pattern_id))
            await cursor.execute(
                "INSERT INTO reply (thread_id, pattern_id, reply_message) VALUES (%s, %s, 'reply')", (thread.thread_id, pattern_id)
            )
            await cursor.execute(
                "INSERT INTO adapter_event (thread_id, adapter_key, subject_type, subject_id, event_key) "
                "VALUES (%s, 'twitch', 'channel', '42', 'online') RETURNING event_id",
                (thread.thread_id,),
            )
            event_id = (await cursor.fetchone())[0]
            await cursor.execute("INSERT INTO adapter_event_action (event_id, action_type) VALUES (%s, 'twitch_send_message')", (event_id,))
            await cursor.execute(
                "INSERT INTO twitch_device_flow (discord_channel_id, discord_user_id, device_code, user_code, verification_uri, "
                "interval_seconds, expires_at) VALUES (%s, 1, 'device', 'user', 'uri', 5, NOW() + INTERVAL '1 hour')",
                (thread.discord_channel_id,),
            )
            await cursor.execute(
                "INSERT INTO support_ticket (source_discord_channel_id, requester_discord_user_id, category, title, description) "
                "VALUES (%s, 1, 'bug', 'test', 'test')",
                (thread.discord_channel_id,),
            )
        await cursor.execute(
            "INSERT INTO message (message_id, twitch_channel_id, timestamp, twitch_user_id, username, content) "
            "VALUES ('msg', '42', NOW(), '7', 'test', 'hello')"
        )
        for thread in (first, second):
            await cursor.execute("INSERT INTO thread_message_match VALUES (%s, 'msg')", (thread.thread_id,))

    deleted = await threads.delete_by_discord_channel_id(10)
    assert deleted is not None and deleted.thread_id == first.thread_id
    assert await threads.delete_by_discord_channel_id(10) is None
    assert await threads.get_by_discord_channel_id(10) is None
    assert await threads.get_by_discord_channel_id(20) is not None
    async with database.read_cursor() as cursor:
        for table in (
            "thread",
            "channel",
            "tracked_user",
            "pattern",
            "pattern_channel_scope",
            "pattern_user_scope",
            "reply",
            "adapter_event",
            "adapter_event_action",
            "user_permissions",
            "thread_message_match",
            "twitch_device_flow",
            "support_ticket",
        ):
            await cursor.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(table)))
            assert (await cursor.fetchone())[0] == 1, table
        await cursor.execute("SELECT COUNT(*) FROM twitch_account")
        assert (await cursor.fetchone())[0] == int(shared_account)
        await cursor.execute("SELECT COUNT(*) FROM tracked_channel_state")
        assert (await cursor.fetchone())[0] == 1
        await cursor.execute("SELECT COUNT(*) FROM message")
        assert (await cursor.fetchone())[0] == 1
    await threads.delete_by_discord_channel_id(20)
    async with database.read_cursor() as cursor:
        await cursor.execute("SELECT COUNT(*) FROM tracked_channel_state")
        assert (await cursor.fetchone())[0] == 0
        await cursor.execute("SELECT COUNT(*) FROM twitch_account")
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_cleanup_removes_auxiliary_data_without_thread_root(cleanup_database) -> None:
    database = cleanup_database
    threads = PostgresThreadRepository(database=database)
    async with database.async_cursor() as cursor:
        await cursor.execute(
            "INSERT INTO twitch_device_flow (discord_channel_id, discord_user_id, device_code, user_code, verification_uri, "
            "interval_seconds, expires_at) VALUES (10, 1, 'device', 'user', 'uri', 5, NOW())"
        )
        await cursor.execute(
            "INSERT INTO support_ticket (source_discord_channel_id, requester_discord_user_id, category, title, description) "
            "VALUES (20, 1, 'bug', 'test', 'test')"
        )
    assert await threads.delete_by_discord_channel_id(10) is None
    assert await threads.delete_by_discord_channel_id(20) is None
    async with database.read_cursor() as cursor:
        await cursor.execute("SELECT COUNT(*) FROM twitch_device_flow")
        assert (await cursor.fetchone())[0] == 0
        await cursor.execute("SELECT COUNT(*) FROM support_ticket")
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_delayed_message_writes_skip_deleted_context_without_blocking_other_contexts(cleanup_database) -> None:
    database = cleanup_database
    threads = PostgresThreadRepository(database=database)
    messages = PostgresMessageRepository(database=database)
    deleted = await threads.create(owner_id=1, discord_channel_id=10)
    remaining = await threads.create(owner_id=2, discord_channel_id=20)
    event = TwitchChatMessageEvent(
        channel_login="example",
        author_login="test",
        content="hello",
        message_id="buffered",
        broadcaster_id="42",
        author_id="7",
    )
    await threads.delete_by_discord_channel_id(10)
    await messages.flush_write_batch(
        message_events=(event,),
        thread_matches=((deleted.thread_id, event), (remaining.thread_id, event)),
    )
    await messages.mark_message_matched_in_thread(thread_id=deleted.thread_id, event=event)
    await messages.mark_message_matched_in_thread(thread_id=remaining.thread_id, event=event)
    async with database.read_cursor() as cursor:
        await cursor.execute("SELECT thread_id, message_id FROM thread_message_match")
        assert await cursor.fetchall() == [(remaining.thread_id, "buffered")]
