from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.database.postgres import (
    PostgresAdapterEventActionRepository,
    PostgresChannelRepository,
    PostgresPatternRepository,
    PostgresReplyRepository,
    PostgresThreadRepository,
)
from src.database.records import PatternCreate, PatternDefinition, PatternExactQuery, PatternUpdate
from src.events.twitch_events import TwitchChatMessageEvent
from src.services.chat.matcher import ChatPatternMatcher
from src.entrypoints.discord.ui.patterns.basics_modal import PatternBasicsModal
from src.entrypoints.discord.ui.patterns.options_modal import PatternOptionsModal
from src.entrypoints.discord.ui.patterns.context import PatternViewContext
from src.entrypoints.discord.ui.patterns.selection import PatternPickerView
from src.events.discord_results import DiscordResultStyle
from src.localization import Localizer
from src.services.patterns import PatternCommandService
from src.tests.test_discord_ui_prefill import _FakePatternProvider, _FakeModalSubmitInteraction, _fake_services, _pattern_presentation
from src.tests.test_pattern_service import FakeTwitchAPI
from src.tests.test_postgres_channel_cleanup import cleanup_database  # noqa: F401

pytestmark = pytest.mark.usefixtures("cleanup_database")

MIGRATION = Path(__file__).parents[1] / "database/migrations/2026-11-25-add-message-filters-and-reply-duplicates.sql"


@pytest.mark.asyncio
async def test_new_rule_fields_round_trip_and_filter_before_pattern_priority(request) -> None:
    db = request.getfixturevalue("cleanup_database")
    thread = await PostgresThreadRepository(db).create(1, 10)
    await PostgresChannelRepository(db).add_channel(thread.thread_id, "42")
    patterns = PostgresPatternRepository(db)
    definition = PatternDefinition(
        "hello", "all_tracked", (), "all_users", (), "all", "both", False, False, exact_match=True, message_type="subscription"
    )
    first = await patterns.add_pattern(PatternCreate(thread.thread_id, definition, None, False, 9))
    fallback_definition = replace(definition, exact_match=False, message_type="normal")
    fallback = await patterns.add_pattern(PatternCreate(thread.thread_id, fallback_definition, None, False, 0))
    reply = await PostgresReplyRepository(db).add_reply(
        thread_id=thread.thread_id, pattern_id=first.pattern_id, reply_message="reply", reply_as_reply=True, bypass_duplicates=True
    )
    assert reply is not None and reply.bypass_duplicates
    assert await patterns.find_exact_pattern(PatternExactQuery(thread.thread_id, definition)) == first
    assert await patterns.find_exact_pattern(PatternExactQuery(thread.thread_id, replace(definition, exact_match=False))) is None
    assert await patterns.get_pattern_by_id(thread_id=thread.thread_id, pattern_id=first.pattern_id) == first
    assert await patterns.list_patterns_for_thread(thread.thread_id) == [first, fallback]
    matcher = ChatPatternMatcher(patterns)
    event = TwitchChatMessageEvent("example", "alice", "hello", author_id="7", broadcaster_id="42")
    matches = await matcher.find_matches(event)
    assert [match.pattern.pattern_id for match in matches] == [fallback.pattern_id]
    matches = await matcher.find_matches(replace(event, message_kind="usernotice", notice_type="resub"))
    assert [match.pattern.pattern_id for match in matches] == [first.pattern_id]
    assert matches[0].pattern.exact_match and matches[0].pattern.message_type == "subscription"
    assert matches[0].reply is not None and matches[0].reply.bypass_duplicates
    assert await matcher.find_matches(replace(event, content="hello world", message_kind="usernotice", notice_type="resub")) == ()
    updated = await patterns.update_pattern(PatternUpdate(thread.thread_id, first.pattern_id, fallback_definition, None, 5))
    assert updated is not None and not updated.exact_match and updated.message_type == "normal"
    toggled = await patterns.set_pattern_disabled(thread_id=thread.thread_id, pattern_id=first.pattern_id, disabled=True)
    assert toggled is not None and toggled.message_type == "normal"
    reply_repo = PostgresReplyRepository(db)
    for record in (
        await reply_repo.set_reply_disabled(thread_id=thread.thread_id, pattern_id=first.pattern_id, disabled=True),
        await reply_repo.get_by_pattern(thread_id=thread.thread_id, pattern_id=first.pattern_id),
    ):
        assert record is not None and record.bypass_duplicates
    assert (await reply_repo.list_replies_for_thread(thread.thread_id))[0].bypass_duplicates


@pytest.mark.asyncio
async def test_additive_migration_keeps_existing_data_and_can_run_twice(request) -> None:
    db = request.getfixturevalue("cleanup_database")
    # This fixture owns a fresh, isolated schema. Reproduce the production shape before this release.
    async with db.async_cursor() as cursor:
        await cursor.execute("ALTER TABLE pattern DROP COLUMN exact_match, DROP COLUMN message_type")
        await cursor.execute("ALTER TABLE reply DROP COLUMN bypass_duplicates")
        await cursor.execute("ALTER TABLE adapter_event_action DROP COLUMN bypass_duplicates")
        await cursor.execute("INSERT INTO thread (owner_id, discord_channel_id) VALUES (1, 10) RETURNING thread_id")
        thread_id = (await cursor.fetchone())[0]
        await cursor.execute(
            "INSERT INTO pattern (thread_id, regex, case_sensitive, priority) VALUES (%s, 'keep me', TRUE, 7) RETURNING pattern_id",
            (thread_id,),
        )
        pattern_id = (await cursor.fetchone())[0]
        await cursor.execute(
            "INSERT INTO reply (thread_id, pattern_id, reply_message, reply_as_reply) VALUES (%s, %s, 'existing reply', TRUE)",
            (thread_id, pattern_id),
        )
        await cursor.execute(
            "INSERT INTO adapter_event (thread_id, adapter_key, subject_type, subject_id, event_key) VALUES (%s, 'twitch', 'channel', '42', 'stream.online') RETURNING event_id",
            (thread_id,),
        )
        event_id = (await cursor.fetchone())[0]
        await cursor.execute(
            "INSERT INTO adapter_event_action (event_id, action_type, message_template) VALUES (%s, 'twitch_send_message', 'existing event')",
            (event_id,),
        )
    migration = MIGRATION.read_text(encoding="utf-8")
    for _ in range(2):
        async with db.async_cursor() as cursor:
            await cursor.execute(migration)
    pattern = await PostgresPatternRepository(db).get_pattern_by_id(thread_id=thread_id, pattern_id=pattern_id)
    assert pattern is not None and pattern.regex == "keep me" and pattern.priority == 7 and pattern.case_sensitive
    assert not pattern.exact_match and pattern.message_type == "both" and not pattern.disabled
    reply = await PostgresReplyRepository(db).get_by_pattern(thread_id=thread_id, pattern_id=pattern_id)
    assert reply is not None and reply.reply_message == "existing reply" and reply.reply_as_reply and not reply.bypass_duplicates
    actions = PostgresAdapterEventActionRepository(db)
    action = await actions.get_action(event_id=event_id, action_type="twitch_send_message")
    assert action is not None and action.message_template == "existing event" and not action.bypass_duplicates
    action = await actions.upsert_action(
        event_id=event_id, action_type="twitch_send_message", message_template="updated event", reply_as_reply=False, bypass_duplicates=True
    )
    assert action.bypass_duplicates
    assert (await actions.list_actions_for_event(event_id))[0].bypass_duplicates
    assert (await actions.list_actions_for_thread(thread_id))[0][1].bypass_duplicates
    action = await actions.set_action_color(event_id=event_id, action_type="twitch_send_message", color="#123456")
    assert action is not None and action.bypass_duplicates


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["english", "german"])
async def test_ping_editor_saves_new_filters_and_preserves_them_after_reopening(request, monkeypatch, language) -> None:
    db = request.getfixturevalue("cleanup_database")
    threads = PostgresThreadRepository(db)
    thread = await threads.create(200, 10)
    patterns = PostgresPatternRepository(db)
    definition = PatternDefinition("hello", "all_tracked", (), "all_users", (), "all", "both", False, False)
    pattern = await patterns.add_pattern(PatternCreate(thread.thread_id, definition, None, False, 0))
    provider = _FakePatternProvider(patterns=[replace(_pattern_presentation(pattern.pattern_id), pattern=pattern)])
    services = _fake_services()
    localizer = Localizer.from_directory()
    services.pattern = PatternCommandService(
        thread_repository=threads,
        channel_repository=PostgresChannelRepository(db),
        pattern_repository=patterns,
        twitch_api=FakeTwitchAPI(),
        localizer=localizer,
    )
    context = PatternViewContext(
        owner_id=200, language=language, services=services, data_provider=provider, discord_channel_id=10, localizer=localizer
    )
    interaction = _FakeModalSubmitInteraction(channel_id=10)
    picker = PatternPickerView(context=context)
    await picker.submit_selection(interaction, pattern.pattern_id)
    editor = interaction.response.sent_view
    basics = PatternBasicsModal(parent=editor)
    basics.pattern_text._refresh_state(interaction, {"value": "hello"})
    basics.color._refresh_state(interaction, {"value": ""})
    basics.mode.component._handle_submit(interaction, {"value": "ping"}, {})
    basics.case_sensitive.component._handle_submit(interaction, {"values": ["case_sensitive", "exact_match"]}, {})
    monkeypatch.setattr("src.entrypoints.discord.ui.patterns.basics_modal.defer_interaction_response", AsyncMock())
    await basics.on_submit(interaction)
    options = PatternOptionsModal(parent=editor)
    assert len(options.children) <= 5
    options.sub_state.component._handle_submit(interaction, {"value": "all"}, {})
    options.offline_state.component._handle_submit(interaction, {"value": "both"}, {})
    options.message_type.component._handle_submit(interaction, {"value": "subscription"}, {})
    options.priority._refresh_state(interaction, {"value": "5"})
    monkeypatch.setattr("src.entrypoints.discord.ui.patterns.options_modal.defer_interaction_response", AsyncMock())
    await options.on_submit(interaction)
    monkeypatch.setattr(editor, "ensure_step_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(editor, "finish_with_interaction", AsyncMock())
    monkeypatch.setattr("src.entrypoints.discord.ui.patterns.home.defer_interaction_response", AsyncMock())
    await editor.save.callback(SimpleNamespace(user=SimpleNamespace(id=200)))
    result = editor.finish_with_interaction.await_args.args[1]
    assert result.style is DiscordResultStyle.SUCCESS
    assert len(result.message.splitlines()) >= 4
    stored = await patterns.get_pattern_by_id(thread_id=thread.thread_id, pattern_id=pattern.pattern_id)
    assert stored is not None and stored.exact_match and stored.case_sensitive and stored.message_type == "subscription"
    provider.patterns = [replace(provider.patterns[0], pattern=stored)]
    reopened = _FakeModalSubmitInteraction(channel_id=10)
    await picker.submit_selection(reopened, pattern.pattern_id)
    assert reopened.response.sent_view.state.exact_match
    assert reopened.response.sent_view.state.message_type == "subscription"
    assert "exact_match" in [
        option.value for option in PatternBasicsModal(parent=reopened.response.sent_view).case_sensitive.component.options if option.default
    ]
    assert [
        option.value for option in PatternOptionsModal(parent=reopened.response.sent_view).message_type.component.options if option.default
    ] == ["subscription"]
