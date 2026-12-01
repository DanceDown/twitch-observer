"""Shared PostgreSQL record dataclasses."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(slots=True, frozen=True)
class DiscordOutboxRecord:
    """Prepared Discord embed waiting for successful delivery."""

    message_id: int
    discord_channel_id: int
    embed: dict[str, object]


@dataclass(slots=True, frozen=True)
class ThreadRecord:
    """Persisted Discord channel configuration root."""

    thread_id: int
    owner_id: int
    discord_channel_id: int
    enabled: bool
    color: str | None
    language: str = "english"
    account_id: int | None = None


@dataclass(slots=True, frozen=True)
class TwitchAccountRecord:
    """Persisted Twitch user token linked to one Discord user."""

    account_id: int
    discord_user_id: int
    twitch_user_id: str
    twitch_login: str
    client_id: str
    access_token: str | None
    refresh_token: str | None
    expires_at: str | None
    scope: tuple[str, ...]
    token_type: str | None


@dataclass(slots=True, frozen=True)
class TwitchAccountTokenData:
    """Fresh Twitch token data validated against Helix before persistence."""

    twitch_user_id: str
    twitch_login: str
    client_id: str
    access_token: str
    refresh_token: str | None
    expires_at: str | None
    scope: tuple[str, ...]
    token_type: str | None


@dataclass(slots=True, frozen=True)
class TwitchAccountCreate:
    """Request object for creating or replacing a Discord user's Twitch link."""

    discord_user_id: int
    token: TwitchAccountTokenData


@dataclass(slots=True, frozen=True)
class TwitchAccountUpdate:
    """Request object for refreshing a stored Twitch account token."""

    account_id: int
    token: TwitchAccountTokenData


@dataclass(slots=True, frozen=True)
class TwitchDeviceFlowRecord:
    """Persisted pending Twitch Device Code login for one Discord user."""

    discord_user_id: int
    discord_channel_id: int | None
    device_code: str
    user_code: str
    verification_uri: str
    interval_seconds: int
    expires_at: str
    scope: tuple[str, ...]
    status: str
    last_error: str | None
    last_polled_at: str | None


@dataclass(slots=True, frozen=True)
class TwitchDeviceFlowUpsert:
    """Request object for storing a pending Twitch Device Code login."""

    discord_user_id: int
    discord_channel_id: int
    device_code: str
    user_code: str
    verification_uri: str
    interval_seconds: int
    expires_at: str
    scope: tuple[str, ...]


@dataclass(slots=True, frozen=True)
class TwitchUserCacheRecord:
    """Persisted Twitch user metadata used to avoid repeated Helix lookups."""

    twitch_user_id: str
    twitch_login: str
    display_name: str
    profile_image_url: str | None
    updated_at: str
    chat_color: str | None = None


# Batch item shape for API-fresh Twitch user cache writes.
type TwitchUserCacheUpsert = tuple[str, str, str, str | None, str | None]


@dataclass(slots=True, frozen=True)
class ChannelRecord:
    """Persisted Twitch channel subscription for one thread plus joined global live state."""

    thread_id: int
    twitch_channel_id: str
    color: str | None
    is_live: bool | None = None
    last_live_status_at: str | None = None


@dataclass(slots=True, frozen=True)
class TrackedChannelStateRecord:
    """Global persisted live-state snapshot for one tracked Twitch broadcaster."""

    twitch_channel_id: str
    is_live: bool | None
    last_live_status_at: str | None = None


@dataclass(slots=True, frozen=True)
class TrackedUserRecord:
    """Persisted tracked Twitch user for one thread."""

    thread_id: int
    twitch_user_id: str


@dataclass(slots=True, frozen=True)
class PatternRecord:
    """Persisted match rule for one thread."""

    thread_id: int
    pattern_id: int
    regex: str
    channel_scope_mode: str
    channel_scope_ids: tuple[str, ...]
    user_scope_mode: str
    user_scope_ids: tuple[str, ...]
    sub_state: str
    offline_state: str
    is_regex: bool
    case_sensitive: bool
    color: str | None
    disabled: bool
    priority: int
    reply_message: str | None = None
    reply_as_reply: bool = False
    exact_match: bool = False
    message_type: str = "both"


@dataclass(slots=True, frozen=True)
class PatternDefinition:
    """Match expression plus filters that define one ping uniquely inside a thread."""

    regex: str
    channel_scope_mode: str
    channel_scope_ids: tuple[str, ...]
    user_scope_mode: str
    user_scope_ids: tuple[str, ...]
    sub_state: str
    offline_state: str
    is_regex: bool
    case_sensitive: bool
    exact_match: bool = False
    message_type: str = "both"


@dataclass(slots=True, frozen=True)
class PatternExactQuery:
    """Lookup for an existing pattern with the same match definition."""

    thread_id: int
    definition: PatternDefinition


@dataclass(slots=True, frozen=True)
class PatternCreate:
    """Request object for creating a new ping/regex pattern."""

    thread_id: int
    definition: PatternDefinition
    color: str | None
    disabled: bool
    priority: int


@dataclass(slots=True, frozen=True)
class PatternUpdate:
    """Request object for replacing a stored pattern definition."""

    thread_id: int
    pattern_id: int
    definition: PatternDefinition
    color: str | None
    priority: int


@dataclass(slots=True, frozen=True)
class ReplyRecord:
    """Persisted auto-reply attached to one pattern."""

    thread_id: int
    pattern_id: int
    reply_message: str
    reply_as_reply: bool
    disabled: bool
    bypass_duplicates: bool = False


@dataclass(slots=True, frozen=True)
class ChatPatternSeedRecord:
    """Slim hot-path seed used before Python content matching."""

    thread_id: int
    pattern_id: int
    regex: str
    is_regex: bool
    case_sensitive: bool
    priority: int
    explicit_user_scope_match: bool
    exact_match: bool = False
    message_type: str = "both"


@dataclass(slots=True, frozen=True)
class ChatPatternCandidateRecord:
    """Pre-filtered hot-path pattern candidate for one incoming Twitch chat message."""

    thread: ThreadRecord
    source_channel: ChannelRecord
    pattern: PatternRecord
    reply: ReplyRecord | None
    explicit_user_scope_match: bool


@dataclass(slots=True, frozen=True)
class AdapterEventRecord:
    """Persisted external adapter event trigger for one thread."""

    event_id: int
    thread_id: int
    adapter_key: str
    subject_type: str
    subject_id: str
    event_key: str
    disabled: bool


@dataclass(slots=True, frozen=True)
class AdapterEventActionRecord:
    """Persisted follow-up action attached to one external adapter event."""

    event_id: int
    action_type: str
    message_template: str | None
    reply_as_reply: bool
    color: str | None
    disabled: bool
    bypass_duplicates: bool = False


@dataclass(slots=True, frozen=True)
class UserPermissionRecord:
    """Persisted additional permission grants for one Discord user in one thread."""

    discord_user_id: int
    thread_id: int
    permissions: int


@dataclass(slots=True, frozen=True)
class SupportTicketRecord:
    """Persisted support ticket created from one Discord context."""

    ticket_id: int
    source_discord_channel_id: int
    requester_discord_user_id: int
    category: str
    title: str
    description: str
    status: str
    language: str
    support_message_id: int | None
    response_subject: str | None
    response_body: str | None
    responded_by_discord_user_id: int | None
    responded_at: datetime | None
    closed_by_discord_user_id: int | None
    closed_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(slots=True, frozen=True)
class SupportTicketCreate:
    """Data required to create one support ticket."""

    source_discord_channel_id: int
    requester_discord_user_id: int
    category: str
    title: str
    description: str
    language: str


@dataclass(slots=True, frozen=True)
class RecentMessageRecord:
    """Compact stored Twitch message used for status text and lightweight displays."""

    message_id: str
    twitch_channel_id: str
    username: str
    content: str
    timestamp: datetime
