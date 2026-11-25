"""Shared duplicate-aware sending for pattern and external-event auto-replies."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field, replace

from src.events.twitch_events import TwitchChatSendRequest
from src.gateways.twitch_api import TwitchAPIError
from src.services.twitch_gateways import TwitchReplyGateway

# Chatterino's fallback suffix: space + COMBINING GRAPHEME JOINER.
DUPLICATE_MESSAGE_SUFFIX = " \u034f"
TWITCH_CHAT_MESSAGE_MAX_LENGTH = 500


@dataclass(slots=True)
class _SenderState:
    last_message: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


@dataclass(slots=True)
class AutoReplyMessageSender:
    """Remember successful wire text per sender/channel and serialize that pair."""

    cache_size: int = 1024
    _states: OrderedDict[tuple[str, str], _SenderState] = field(default_factory=OrderedDict, init=False)

    async def send(
        self,
        gateway: TwitchReplyGateway,
        request: TwitchChatSendRequest,
        *,
        bypass_duplicates: bool,
    ) -> tuple[str, str]:
        """Append the suffix only to an identical consecutive send; failures do not advance state."""
        key = (request.sender_id, request.broadcaster_id)
        state = self._states.get(key)
        if state is None:
            state = _SenderState()
            self._states[key] = state
        self._states.move_to_end(key)
        state.users += 1
        try:
            async with state.lock:
                message = request.message
                if bypass_duplicates and message == state.last_message:
                    message += DUPLICATE_MESSAGE_SUFFIX
                if len(message) > TWITCH_CHAT_MESSAGE_MAX_LENGTH:
                    raise TwitchAPIError("Auto-reply exceeds Twitch's message length limit, including the duplicate suffix.")
                message_id = await gateway.send_chat_message(replace(request, message=message))
                state.last_message = message
                return message_id, message
        finally:
            state.users -= 1
            if len(self._states) > max(1, self.cache_size):
                for old_key in tuple(self._states):
                    if len(self._states) <= max(1, self.cache_size):
                        break
                    if self._states[old_key].users == 0:
                        del self._states[old_key]
