"""Organized PostgreSQL persistence package."""

from .adapter_event_actions import PostgresAdapterEventActionRepository
from .adapter_events import PostgresAdapterEventRepository
from .database import PostgresDatabase
from .discord_outbox import PostgresDiscordOutboxRepository
from .messaging import PostgresMessageRepository
from .migrations import PostgresMigrationRunner
from .patterns import PostgresPatternRepository
from .permissions import PostgresUserPermissionRepository
from .replies import PostgresReplyRepository
from .support_tickets import PostgresSupportTicketRepository
from .threads import (
    PostgresChannelRepository,
    PostgresThreadRepository,
    PostgresTrackedUserRepository,
)
from .twitch import (
    PostgresTwitchAccountRepository,
    PostgresTwitchDeviceFlowRepository,
    PostgresTwitchUserCacheRepository,
)

__all__ = [
    "PostgresAdapterEventActionRepository",
    "PostgresAdapterEventRepository",
    "PostgresChannelRepository",
    "PostgresDatabase",
    "PostgresDiscordOutboxRepository",
    "PostgresMessageRepository",
    "PostgresMigrationRunner",
    "PostgresPatternRepository",
    "PostgresReplyRepository",
    "PostgresSupportTicketRepository",
    "PostgresThreadRepository",
    "PostgresTrackedUserRepository",
    "PostgresTwitchAccountRepository",
    "PostgresTwitchDeviceFlowRepository",
    "PostgresTwitchUserCacheRepository",
    "PostgresUserPermissionRepository",
]
