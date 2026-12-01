from __future__ import annotations

import asyncio

import pytest

from src.database.postgres import PostgresTwitchUserCacheRepository
from src.entrypoints.twitch_irc.parser import build_chat_message_event, parse_irc_message
from src.services.twitch_user_directory_service import TwitchUserDirectoryService
from src.tests.test_postgres_channel_cleanup import cleanup_database  # noqa: F401
from src.tests.test_twitch_user_directory_service import FakeTwitchAPI

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("cleanup_database")]


async def test_same_user_from_normal_chat_and_resubs_can_warm_cache_concurrently(request):
    db = request.getfixturevalue("cleanup_database")
    repository = PostgresTwitchUserCacheRepository(db)
    api = FakeTwitchAPI()
    directory = TwitchUserDirectoryService(api, repository, memory_cache_size=10)
    normal = build_chat_message_event(
        parse_irc_message("@display-name=Alice;user-id=7;room-id=42 :alice!alice@alice.tmi.twitch.tv PRIVMSG #example :hello")
    )
    sub = build_chat_message_event(
        parse_irc_message("@display-name=Alice;login=alice;user-id=7;room-id=42;msg-id=resub :tmi.twitch.tv USERNOTICE #example :hello")
    )
    assert normal is not None and sub is not None
    await asyncio.gather(*(directory.observe_chat_message(event) for event in [normal, sub] * 25))
    records = await repository.list_all()
    assert {(record.twitch_user_id, record.twitch_login) for record in records} == {("7", "alice"), ("42", "example")}
    assert api.id_requests == [] and api.login_requests == []


async def test_chat_api_and_background_batch_writes_share_identity_lock(request):
    db = request.getfixturevalue("cleanup_database")
    repository = PostgresTwitchUserCacheRepository(db)
    for index in range(10):
        user_id, login = str(index), f"user_{index}"
        await asyncio.gather(
            repository.observe_from_chat(twitch_user_id=user_id, twitch_login=login, display_name=login, chat_color="#123456"),
            repository.upsert_from_api(
                twitch_user_id=user_id,
                twitch_login=login,
                display_name=login,
                profile_image_url="https://example.test/avatar.png",
                chat_color=None,
            ),
            repository.upsert_many_from_api(((user_id, login, login, "https://example.test/avatar.png", None),)),
        )
        record = await repository.get_by_user_id(user_id)
        assert record is not None and record.twitch_login == login and record.chat_color == "#123456"
        assert record.profile_image_url == "https://example.test/avatar.png"


async def test_competing_login_ownership_is_reconciled_without_unique_violation(request):
    db = request.getfixturevalue("cleanup_database")
    repository = PostgresTwitchUserCacheRepository(db)
    await asyncio.gather(
        *(
            repository.observe_from_chat(twitch_user_id=str(index), twitch_login="reassigned_name", display_name="Name")
            for index in range(30)
        )
    )
    records = await repository.list_all()
    assert len(records) == 1 and records[0].twitch_login == "reassigned_name"
