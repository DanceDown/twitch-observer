# Architecture

This is the main runtime reference for the Twitch Observer.

## Layers

- Entrypoints
  - start runtime flow from Discord, Twitch IRC, or background workers
  - normalize external payloads
  - call one direct service, pipeline, or orchestrator
  - render transport-specific results
- Gateways
  - talk to external systems such as Twitch Helix
  - expose narrow integration contracts
- Services
  - own business logic
  - coordinate repositories and side effects through direct calls
- Pipelines and orchestrators
  - run explicit ordered multi-step flows
- Runtime relays
  - own late-bound communication from services/workers back into runtime adapters
  - keep services unaware of concrete Discord or live-monitor instances
- Repositories
  - persist configuration, cache, and runtime state in PostgreSQL
- Localization
  - loads `lang/*.json` once at startup and resolves per-thread language keys
  - code should pass view data into the localizer; final text shape belongs in the lang files

## Main inputs

- Discord
  - root command launchers, selects, modals, and buttons
- Twitch IRC
  - public chat intake
- Twitch Helix
  - validation, metadata, live-state polling, and chat writes

## Core runtime flows

### Chat message flow

1. `TwitchIRCEntrypoint` receives a Twitch `PRIVMSG`.
2. It normalizes the line into `TwitchChatMessageEvent`.
3. It enqueues that DTO into `ChatMessageProcessingService`, so IRC reading
   and PING/PONG handling are not blocked by Discord, Twitch API, or database
   work.
4. Background chat workers run the pipeline, in order:
   - `MessageIngestService`
   - `TwitchUserDirectoryIngestService`
   - `ChatMessageReactionService`
5. `ChatMessageReactionService` evaluates matching once and then dispatches
   prepared matches to tracking or auto-reply handling.
6. `ChatMessageReactionService` reserves matched Discord threads before slow
   side effects such as metadata lookups or Twitch writes.
7. Tracking embeds are handed to `OrderedTrackingDeliveryService`, which keeps
   Discord delivery in IRC message order per Discord target even though worker
   processing happens in parallel. Each Discord target has its own serial sender
   and small send-rate limiter, so one slow or rate-limited channel does not
   block other channels. Tracking and pattern auto-reply notifications carry their
   view data into this queue. Missing author colors are resolved there before
   sending, outside the shared chat workers.
8. The Discord entrypoint persists each prepared tracking embed in
   `discord_outbox` before its first send. `DiscordOutboxService` handles later
   delivery attempts independently of the in-memory preparation queue.

Personal `USERNOTICE` messages of type `sub` and `resub` share this pipeline with
normal chat. Only their user-authored text becomes `content`; subscription metadata
stays in the event tags for localized Discord headings. Notices without personal
text and other system notices are ignored. Match seeds include `message_type`
and `exact_match`, so the matcher applies the type filter before selecting the
first matching rule per context. Subscriber badge filtering remains independent.
Exact Match uses full-message matching for both escaped literals and regexes.
Known trailing duplicate markers (`U+034F`, legacy `U+E0000`, and Unicode format
characters) are removed only from the temporary matching view of the message.

Pattern and event auto-replies share one `AutoReplyMessageSender`. It remembers
the last successful wire text for each Twitch sender/broadcaster pair and uses
a separate lock for each pair. With `bypass_duplicates` enabled, an identical
consecutive message receives Chatterino's space-plus-`U+034F` suffix. This changes
only the Twitch payload; the configured template and Discord reply preview stay
readable, while bot-message history stores the actual sent text. Failed sends
leave the last successful text unchanged. The LRU capacity is configured through
`TWITCH_AUTO_REPLY_DUPLICATE_CACHE_SIZE`; active sends are never evicted, and
inactive entries are pruned afterward. This memory resets on application restart
and does not track messages sent manually or outside the bot.

The suffix follows the [Chatterino implementation](https://github.com/Chatterino/chatterino2/blob/master/src/providers/twitch/TwitchChannel.cpp).

### Live-state flow

1. `TwitchLiveMonitorService` periodically polls Helix `Get Streams` for all tracked channels.
2. It compares the result with persisted `tracked_channel_state.is_live`.
3. First-seen state is stored silently.
4. Actual transitions are forwarded directly to `LiveStateChangeOrchestrator`.
5. The orchestrator runs, in order:
   - `ChannelLiveStatePersistenceService`
   - `ChannelEventAutoReplyService`
   - `ChannelEventNotificationService`
6. Runtime-side notifications go through small relays from
   `ApplicationRuntimeCoordinator`.

### Command flow

1. A Discord command is dispatched from the Discord entrypoint.
2. The Discord entrypoint normalizes interaction data into one typed request DTO.
3. It calls one direct application service.
4. The service validates permissions and inputs, updates repositories, and returns a `DiscordCommandResult`.
5. The Discord entrypoint renders the result using the language stored on the
   active thread/context.

Read-only Discord UI flows use `DiscordUIQueryBundle` query services instead of
reading repositories directly from the Discord adapter.

### Durable Discord notifications

Prepared tracking embeds and channel-bound runtime results (including live-state
and account updates) are stored before sending. Disconnects, DNS failures,
timeouts, and temporary HTTP errors leave them in PostgreSQL for later delivery,
including after an app restart. Successful sends delete their queue rows.
Pending messages retain FIFO order per Discord channel; other targets can send
concurrently. Messages are stored even while the Discord client is reconnecting.

The worker checks PostgreSQL, not Discord channel existence. Its settings are
listed in `.env.example`:

- `DISCORD_OUTBOX_POLL_INTERVAL_SECONDS`: delay between database retry passes
- `DISCORD_OUTBOX_RETRY_DELAY_SECONDS`: delay after a failed attempt
- `DISCORD_OUTBOX_SEND_TIMEOUT_SECONDS`: maximum duration of a send attempt
- `DISCORD_OUTBOX_BATCH_SIZE`: maximum channel heads attempted in one pass

Each outbox delivery makes one transport attempt; `DISCORD_DELIVERY_MAX_ATTEMPTS`
continues to control the existing direct interaction/support delivery helpers.
Permission failures remain pending so delivery can recover when access returns.
Invalid payloads (HTTP 400) and missing targets (HTTP 404) are marked failed for
inspection instead of being retried indefinitely. Unknown Channel also triggers
the context cleanup below, which removes that target's queued rows.

This minimal outbox assumes one running app instance. Delivery is at least once:
if Discord accepts a message but the response or database acknowledgement is
lost, a later attempt can duplicate it. PostgreSQL must be available to enqueue
new notifications. Work still waiting for metadata/color preparation is not yet
durable; interaction responses, support button workflows, direct user DMs, and
Twitch writes do not use this queue.

### Deleted Discord contexts

Tracking and runtime-result delivery send directly to their Discord target,
using a partial messageable when the channel is not cached. If that send fails
with Discord's `Unknown Channel` response (10003), the adapter calls the existing
`ThreadLifecycleService` cleanup flow without command permission checks. Other
errors, including missing permissions and temporary failures, preserve the
configuration. The Discord error code is a fixed protocol value, not a runtime
setting.

There are no startup scans, periodic existence checks, or deletion-event
handlers for this cleanup. It needs no additional requests or administrator
permissions. A deleted context remains configured until a send attempt reports
it missing. Twitch auto-replies that reach their Discord notification after
sending may already have been sent before cleanup runs.

Cleanup deletes the context and dependent configuration in one database
transaction, including patterns, replies, event actions, permissions, message
associations, pending logins, source-context support tickets, and queued Discord
notifications. Linked Twitch
credentials and live-state rows are removed only when no other context uses
them. Shared Twitch messages and user metadata remain available to other
contexts. The service wakes the live monitor and leaves unused IRC channels.
Prepared auto-replies recheck that their context still exists and is enabled
immediately before each Twitch send, including authentication retries.
Delayed message-match writes skip deleted contexts so stale buffered work does
not fail a write batch for other contexts.

Pattern and reply entries use:

- a stable persisted internal pattern identifier for storage and relations
- a dense per-thread display number computed only when rendering UI or `/show`

### Support flow

1. `/support` calls `SupportCommandService` with the requester's Discord context.
2. The service validates configuration and creates an `open` ticket.
3. The Discord adapter posts the localized ticket embed and persistent button
   view in the configured support channel, then stores the support message ID.
4. `Reply` and `Close` first prepare the user-facing response and send it to the
   original Discord context.
5. Only after that delivery succeeds does the ticket move to `answered` or
   `closed`, and the support-channel message is edited without buttons.
6. `Show` reuses the existing `/show` section renderer for the original context
   while bypassing the normal thread-user permission check for support staff.

## Key design decisions

### Tracked channels are infrastructure

A row in `channel` means:

- read this Twitch chat on IRC
- poll this channel for live/offline state
- allow patterns to scope to it

The per-thread `channel` row owns subscription and presentation state such as
the optional color override. The app-owned live/offline state itself is stored
globally in `tracked_channel_state` and is joined back into `ChannelRecord`
reads when a thread needs it. Runtime channel discovery is still based on
`channel`, so missing `tracked_channel_state` rows do not make tracked channels
disappear from IRC or live monitoring.

It does not mean:

- notify on live/offline automatically

Notifications and event-driven follow-up actions are configured separately through
`adapter_event` and `adapter_event_action`.

### Live monitoring is app-owned, not user-owned

Background live/offline monitoring must not depend on whichever user happened to
link a Twitch account in one Discord context.

The app therefore uses Helix `Get Streams` with the Twitch application
credentials for live-state polling.

That keeps ownership correct:

- linked user accounts are only used for Twitch writes
- live/offline monitoring works even when no user account is linked

### Patterns and external events stay separate

- `pattern` + `reply` are for message-driven behavior
- `adapter_event` + `adapter_event_action` are for source-driven behavior

This avoids forcing live/offline events into the pattern model.

### Runtime communication stays narrow

`ApplicationRuntimeCoordinator` owns small relays for:

- tracking embeds
- account-link results
- channel-event Discord results
- Discord presence updates
- tracked-channel wake-ups for the live monitor

Services receive only the relay they need, not the whole runtime adapter graph.

## Caching model

### Twitch users

`TwitchUserDirectoryService` is the central Twitch user lookup layer.

It uses:

- PostgreSQL cache in `twitch_user_cache`
- a small in-memory LRU
- Helix fallback only when needed

IRC metadata updates login and display-name information without a Helix call.
Repeated identical IRC metadata is skipped in memory to avoid writing the same
cache row for every chat message.
The IRC, individual API, and batch API identity writers share a short PostgreSQL
transaction advisory lock. It serializes login reassignment and the following
upsert, preventing races between the unique user-ID and login constraints even
when parallel messages describe the same user. The lock covers database writes
only; no Helix call runs while it is held. Color-only updates do not need it.
Parallel cache misses for the same user are deduplicated in-process so only one
Helix lookup runs per key at a time. Profile images and users without recent IRC
chat color still require Helix metadata refreshes.

Chat notification colors use the current IRC color first, after any configured
pattern, channel, or thread override. When IRC has no color, the delivery queue
asks the directory for the author's color, checking memory and PostgreSQL before
Helix. The LRU size limits memory usage only; eviction and process restarts do not
delete persisted colors. Profile-only API refreshes preserve known chat colors.

Concurrent unknown colors are collected for 10 ms, deduplicated by Twitch user
ID, and fetched through Helix `Get User Chat Color` in batches of at most 100.
This path does not call `Get Users`. Colors are written back in one database
query per batch without replacing newer known IRC colors or identity metadata.
An empty string means Twitch returned no selected color; `NULL` means unknown.
Users omitted from an API response remain unknown and can be retried later.

Queued notifications prefetch colors concurrently, including multiple messages
for one target. Each target's sender waits for its own notifications in order;
slow color requests do not occupy chat workers or another target's sender.
The short chat metadata timeout does not cut these color requests short. Failed
lookups and omitted API color records are retried with exponential delays from
1 to 30 seconds. Warnings identify the user and Discord target. The affected
target waits until a color is known; only a confirmed empty color uses the gray
fallback. Shutdown cancels outstanding preparation after the delivery drain
timeout, so an upstream outage cannot prevent shutdown indefinitely.

The persistent cache is also refreshed by `TwitchMetadataRefreshService` in
full batched passes on one shared interval
(`TWITCH_METADATA_REFRESH_INTERVAL_SECONDS`). The schema no longer stores a
separate per-row "last refresh" timestamp.

### Live state

`tracked_channel_state.is_live` is the single persisted live/offline source of truth for:

- pattern `offline_state` filtering
- `/show`
- live/offline notifications
- event-driven Twitch auto-replies

The message hot path never calls `Get Streams`.
Pattern tracking and pattern auto-reply notification embeds use cached Twitch
user metadata first. When visual metadata such as profile images is missing, the
chat worker may run a bounded Helix user lookup
(`TWITCH_CHAT_METADATA_LOOKUP_TIMEOUT_SECONDS`). A slow lookup delays only that
message's prepared Discord notification; other workers can continue, and the
ordered delivery queue preserves Discord message order per Discord target.
Delivery is rate-limited per target through
`DISCORD_TRACKING_DELIVERY_PER_TARGET_RATE_PER_SECOND` and
`DISCORD_TRACKING_DELIVERY_PER_TARGET_BURST`.
Shared Helix refresh tasks are shielded from per-message lookup timeouts so a
timed-out worker does not cancel cache warming for later messages.

### Message write buffering

Twitch chat messages and thread-match markers are buffered by
`BatchedMessageRepository` and flushed frequently
(`TWITCH_MESSAGE_WRITE_FLUSH_INTERVAL_SECONDS`) or when the batch size is
reached. Runtime PostgreSQL disconnects requeue the pending writes in memory.
If PostgreSQL is already unavailable during final shutdown, the pending writes
are stored in `TWITCH_MESSAGE_WRITE_SPOOL_PATH` and replayed on the next start.

## Twitch auth model

- App credentials
  - user lookup validation
  - live-state polling
- Linked user credentials
  - `/write`
  - pattern auto-replies
  - live/offline event auto-replies

## Persistence runtime

`PostgresDatabase` uses a small asynchronous connection pool with:

- a hard cap on total active plus idle connections
- asynchronous acquire semantics
- a configurable acquire timeout that raises an internal technical failure when exhausted

This keeps repository access bounded without blocking the event loop while
waiting for database I/O.

At startup, `build_core()` opens the pool, applies ordered SQL migrations from
`src/database/migrations/`, and only then wires repositories and services.

## Implementation notes

- `src/bootstrap/core.py`
  - persistence, localization, and Twitch bundle assembly
- `src/bootstrap/services.py`
  - application service, query-service, and relay assembly
- `src/bootstrap/runtime.py`
  - entrypoint and runtime worker assembly
- `src/bootstrap/models.py`
  - shared bootstrap dataclasses
- `src/main.py`
  - thin process entrypoint
- `src/events/commands.py`
  - typed command payloads for Discord-triggered service calls
- `src/events/discord_results.py`
  - typed Discord result models
- `src/events/pattern_scopes.py`
  - shared typed scope enums for patterns and filters
- `src/events/twitch_events.py`
  - normalized Twitch chat and live-state runtime payloads
- `src/events/ui_flow.py`
  - typed UI flow requests and decisions
- `src/entrypoints/`
  - runtime entrypoint exports for Discord and Twitch IRC
- `src/gateways/`
  - external integration exports
- `src/database/records.py`
  - shared persistence dataclasses
- `src/database/repositories.py`
  - repository interfaces used by services and tests
- `src/database/postgres/`
  - PostgreSQL pool, migration runner, and repository implementations split by persistence responsibility
- `src/entrypoints/discord/dispatch/`
  - typed per-domain direct call helpers used by Discord entrypoints and UI
- `src/entrypoints/discord/ui/patterns/`
  - split guided ping UI flow
- `src/entrypoints/discord/ui/support_ui.py`
  - support ticket buttons, reply modal, and support-side show modal
- `src/services/chat_pipeline.py`
  - ordered Twitch chat processing pipeline
- `src/services/tracking_delivery_queue.py`
  - ordered Discord tracking delivery after parallel chat processing
- `src/services/live_state_orchestrator.py`
  - ordered live/offline side effects
- `src/services/runtime_coordinator.py`
  - grouped late-bound runtime relays
- `src/services/patterns/`
  - split pattern command, show, and tracking services
- `src/services/show/`
  - focused `/show` section renderers plus tiny Localizer-first text helpers
- `src/services/support_command_service.py`
  - support ticket creation, status transitions, and support-side show access
- `src/services/replies/`
  - split reply command, pattern auto-reply, and channel-event auto-reply services
- `src/services/account_service.py`
  - account command handling for link/unlink/show flows
- `src/services/account_polling_service.py`
  - background polling and completion of pending Twitch device-code logins
- `src/services/account_support.py`
  - shared account-link formatting and notification contracts
- `src/services/channel_live_state_service.py`
  - tracked channel event configuration commands
- `src/services/channel_event_notification_service.py`
  - live-state persistence and Discord notification fan-out
- `src/services/twitch_runtime.py`
  - shared Twitch runtime helpers and constants
- `src/services/twitch_live_monitor_service.py`
  - app-token-based live-state polling
- `src/services/twitch_user_directory_service.py`
  - persistent Twitch user cache

