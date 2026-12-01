# Database

This document describes the persisted data model at a high level. For exact SQL,
see [src/database/schema.sql](../src/database/schema.sql).

## Current schema assumption

`schema.sql` defines the latest fresh-install schema.

At application startup, the app applies ordered SQL migrations from
`src/database/migrations/` and records them in `schema_migrations`.

This means:

- a brand-new database gets the newest shape from `schema.sql`
- an existing database is upgraded in place on restart
- each migration file should stay idempotent when possible

## Design goals

- keep Discord-context configuration isolated per channel, thread, or DM
- persist enough runtime state to avoid expensive Twitch API calls
- separate message-driven rules from source-driven event actions

## Core ownership model

### `thread`

`thread` is the configuration root for one Discord context.

It stores:

- `discord_channel_id`
- `owner_id`
- optional linked Twitch `account_id`
- enabled flag
- default embed color

Most other tables hang off `thread_id`.

Deleting a context cascades to its subscriptions, tracked users, patterns and
scopes, replies, adapter events/actions, permissions, and message associations.
The repository also removes its pending device flow, source-context support
tickets, and Discord outbox rows in the same transaction. Its linked Twitch account and global channel
state are deleted only when no remaining context references them. Shared message
history and Twitch user metadata are retained. See
[Deleted Discord contexts](architecture.md#deleted-discord-contexts) for detection
and retry behavior.

## Twitch identity and auth

### `twitch_account`

Stores linked Twitch accounts used for writing to Twitch.

Important fields:

- `discord_user_id`
- `twitch_user_id`
- `twitch_login`
- access and refresh tokens
- token expiry and scopes

This table is not used for background live monitoring.

### `twitch_device_flow`

Stores pending Twitch Device Code Flow sessions while a Discord user is linking
an account.

### `twitch_user_cache`

Persistent cache of Twitch user metadata.

Important fields:

- `twitch_user_id`
- `twitch_login`
- `display_name`
- `profile_image_url`
- `chat_color`

This cache is warmed from IRC metadata when possible and refreshed from Helix
only when needed.

The background refresh worker also revalidates the full persistent cache in
batches on one shared interval. `updated_at` tracks when stored metadata last
changed; the schema no longer stores a separate "last refresh" timestamp.

`chat_color IS NULL` means the color is unknown. An empty string means Twitch
confirmed that the user has no selected color. Known colors survive profile-only
refreshes, memory-cache eviction, and restarts. Notification color lookups fill
missing values in batches without replacing newer IRC metadata.

To inspect one user's persisted color on a running installation, use this
read-only query (replace the login as needed):

```sql
SELECT twitch_user_id, twitch_login, display_name, chat_color, updated_at,
       CASE
           WHEN chat_color IS NULL THEN 'unknown'
           WHEN chat_color = '' THEN 'no selected color'
           ELSE 'known color'
       END AS color_state
FROM twitch_user_cache
WHERE twitch_login = 'bastighg';
```

The configured memory-cache size limits only the in-process LRU, not this table.
See [Architecture](architecture.md#twitch-users) for notification lookup and
retry behavior.

## Tracking scope

### `channel`

Stores tracked Twitch channels per Discord context.

Important fields:

- `thread_id`
- `twitch_channel_id`
- optional color override

One tracked channel means:

- the IRC adapter should read that chat when needed
- patterns may scope to that channel
- the live monitor should include it in batched `Get Streams` polling

This table is the per-thread subscription/config layer. It does not own the
global live/offline state anymore. Runtime channel discovery for IRC and the
live monitor is based on this table, not on `tracked_channel_state`, so a
missing state row cannot hide a tracked channel.

### `tracked_channel_state`

Stores the app-owned global live-state snapshot per tracked broadcaster.

Important fields:

- `twitch_channel_id`
- `is_live`
- `last_live_status_at`

This table is the single persisted source of truth for live/offline state.
Thread-scoped channel reads join this state back in as needed.

Migrations backfill missing state rows from `channel`. Repository writes also
create the state row on demand for a tracked channel.

### `tracked_user`

Stores Twitch users that may be referenced by pattern user scopes.

## Message-driven behavior

### `pattern`

Stores the matching rules for Twitch chat messages.

Important modeling detail:

- `pattern_id` is the stable internal pattern identifier used by repositories,
  replies, and Discord interactions
- user-facing pattern numbers are rendered densely per thread at presentation
  time and are not persisted

Important fields:

- `regex`
- `is_regex`
- `case_sensitive`
- `exact_match` (Boolean, defaults to false)
- `message_type` (`both`, `normal`, `subscription`; defaults to `both`)
- `channel_scope_mode`
- `user_scope_mode`
- `sub_state`
- `offline_state`
- `priority`
- `disabled`

### `pattern_channel_scope`

Selected channel scope rows for patterns that do not apply to all tracked
channels.

### `pattern_user_scope`

Selected user scope rows for patterns that do not apply to all users or all
tracked users.

### `reply`

Stores the optional Twitch auto-reply attached to one pattern.

Important fields:

- `reply_message`
- `reply_as_reply`
- `bypass_duplicates` (Boolean, defaults to false)
- `disabled`

There is at most one pattern reply per pattern.

## Source-driven event behavior

### `adapter_event`

Stores a configured external trigger inside one Discord context.

Use:

- Twitch channel `stream.online`
- Twitch channel `stream.offline`

The shape is intentionally generic:

- `adapter_key`
- `subject_type`
- `subject_id`
- `event_key`
- `disabled`

### `adapter_event_action`

Stores follow-up actions for one configured `adapter_event`.

Action types:

- Discord notification
- Twitch send-message auto-reply

This is the source-driven counterpart to `reply`.

The `bypass_duplicates` column is also stored on `adapter_event_action` for
Twitch send-message actions. It has no effect on Discord notification actions.

### Message-filter upgrade

`2026-11-25-add-message-filters-and-reply-duplicates.sql` adds these columns with
constant defaults and a message-type constraint. It preserves existing rows,
IDs, scopes, replies, and enabled states; it does not reset data or rewrite
existing patterns. The migration is idempotent and also works on a fresh schema.

`build_core()` applies pending migrations transactionally before starting workers
or connecting the Discord/IRC entrypoints. Deploy the code and restart only
`app`; restarting PostgreSQL is unnecessary. The additive migration can also be
applied before deploying the code while the old app is running. As with any
`ALTER TABLE`, PostgreSQL briefly needs table locks, so an online migration can
wait for existing transactions. Do not run multiple migration processes at once.

## Permissions and message history

### `user_permissions`

Stores explicit per-user permission overrides inside one Discord context.

### `message`

Stores observed Twitch chat messages.

Important fields:

- `message_id`
- `twitch_channel_id`
- `timestamp`
- `twitch_user_id`
- `username`
- `content`
- `is_reply_to`
- `is_bot`

This supports Discord notifications, replies, presence summaries, and future
inspection/debug flows.

`thread_message_match` links matched messages back to threads. It is indexed by
`message_id` for reply lookup and cleanup paths.

## Durable Discord delivery

### `discord_outbox`

Stores prepared embeds for tracking and channel-bound runtime notifications:

- `message_id`: queue order and delivery acknowledgement key
- `discord_channel_id`: destination channel, thread, or existing DM channel
- `embed`: complete Discord embed JSON, preserved across retries
- `created_at`, `next_attempt_at`: creation and retry scheduling
- `attempts`, `last_error`: failed-attempt count and most recent failure
- `failed`: permanent failure excluded from automatic retries

Partial indexes select due work and the oldest pending message per destination.
Successful delivery deletes the row. Transient failures remain pending without a
retry limit or automatic expiry. Failed rows remain available for inspection;
removing a Discord context deletes both its pending and failed rows. The target
ID has no foreign key because runtime notifications can address an existing
channel without a joined configuration root.

To inspect an outage backlog without reading message contents:

```sql
SELECT message_id, discord_channel_id, created_at, next_attempt_at,
       attempts, failed, last_error
FROM discord_outbox
ORDER BY message_id;
```

After correcting a permanently invalid payload or destination, an operator can
make an inspected row eligible again with `failed = FALSE` and
`next_attempt_at = NOW()`. Uncorrected invalid rows will fail again. See
[Durable Discord notifications](architecture.md#durable-discord-notifications)
for retry configuration and delivery guarantees.

`2026-12-01-add-discord-outbox.sql` adds only this table and its indexes. It
does not rewrite or remove existing data. App startup applies it before workers
start; deploy the code and restart/recreate only `app`. PostgreSQL does not need
a restart. It can also be applied while the previous app version is running.
When changing environment variables in `.env`, use `docker compose up -d app`
to recreate the container; `docker compose restart app` retains its existing
environment.

## Support tickets

### `support_ticket`

Stores support requests created from Discord with `/support`.

Important fields:

- `ticket_id`
- `source_discord_channel_id`
- `requester_discord_user_id`
- `category`
- `title`
- `description`
- `status`
- `language`
- `support_message_id`
- response and close metadata

Tickets move from `open` to either `answered` or `closed`. They are retained for
audit and support history, not deleted after handling.

`support_message_id` links the database row to the persistent support-channel
message so button views can be restored on restart. The source Discord channel
ID is stored directly because support tickets can outlive normal configuration
changes in `thread`.

## Relationship summary

- one `thread` has many tracked `channel`, `tracked_user`, `pattern`, `adapter_event`, and `user_permissions` rows
- one `pattern` may have many channel and user scope rows, and at most one `reply`
- one `adapter_event` may have multiple actions keyed by `action_type`
- one `thread` may optionally link one `twitch_account`
- one `support_ticket` stores its requester and source Discord context directly
