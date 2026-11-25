"""Edit-selection view and modal for the guided ping editor."""

from __future__ import annotations

from typing import Protocol

import discord

from src.entrypoints.discord.helpers import send_initial_result
from src.events.discord_results import DiscordCommandResult, DiscordResultStyle
from src.localization import Localizer
from src.utils.discord_embeds import build_result_embed

from ...ui_data import PatternPresentation
from ..shared import BaseFormView
from .context import PatternViewContext
from .home import PatternEditorDataProvider, PatternHomeView
from .state import PatternEditorMode, PatternFormState


class PatternSelectionDataProvider(PatternEditorDataProvider, Protocol):
    """Read-side data needed to choose and then edit an existing ping."""

    async def list_patterns(self, discord_channel_id: int) -> list[PatternPresentation]:
        """Return patterns selectable for editing."""
        ...

    async def get_pattern(self, discord_channel_id: int, pattern_id: int) -> PatternPresentation | None:
        """Return one selected pattern presentation by display ID."""
        ...


class PatternPickerView(BaseFormView):
    """First-step pattern picker that opens the full edit wizard."""

    def __init__(
        self,
        *,
        context: PatternViewContext[PatternSelectionDataProvider],
        state_overrides: dict[str, object] | None = None,
    ) -> None:
        """Create the initial edit-picker view."""
        super().__init__(
            owner_id=context.owner_id,
            localizer=context.localizer,
            language=context.language,
        )
        self._context = context
        self._patterns: list[PatternPresentation] = []
        self._state_overrides = state_overrides

    async def prepare(self) -> DiscordCommandResult | None:
        """Load selectable patterns before the picker is shown."""
        self._patterns = await self._context.data_provider.list_patterns(self._context.discord_channel_id)
        if self._patterns:
            return None
        return self.result(
            "discord.pattern_ui.errors.no_pings",
            style=DiscordResultStyle.ERROR,
            ephemeral=True,
        )

    def render_embed(self) -> discord.Embed:
        """Render the localized edit-picker prompt."""
        return self.form_embed("discord.pattern_ui.edit")

    async def submit_selection(self, interaction: discord.Interaction, pattern_id: int) -> None:
        """Open the full edit wizard for the selected pattern."""
        pattern = await self._context.data_provider.get_pattern(self._context.discord_channel_id, pattern_id)
        if pattern is None:
            result = self.result(
                "discord.pattern_ui.errors.not_found",
                style=DiscordResultStyle.ERROR,
                ephemeral=True,
            )
            if self.bound_message is not None:
                await self.bound_message.edit(
                    embed=build_result_embed(result),
                    view=None,
                )
            else:
                await send_initial_result(interaction, result)
            return
        state = PatternFormState(
            pattern_id=pattern.pattern.pattern_id,
            pattern_text=pattern.pattern.regex,
            is_regex=pattern.pattern.is_regex,
            channel_scope_mode=pattern.pattern.channel_scope_mode,
            selected_channels=list(pattern.channel_logins),
            selected_channel_names=list(pattern.channel_display_names),
            user_scope_mode=pattern.pattern.user_scope_mode,
            selected_users=list(pattern.user_logins),
            selected_user_names=list(pattern.user_display_names),
            sub_state=pattern.pattern.sub_state,
            offline_state=pattern.pattern.offline_state,
            case_sensitive=pattern.pattern.case_sensitive,
            exact_match=pattern.pattern.exact_match,
            message_type=pattern.pattern.message_type,
            color=pattern.pattern.color,
            priority=pattern.pattern.priority,
        )
        if self._state_overrides is not None:
            _merge_state_overrides(state, self._state_overrides)
        view = PatternHomeView(
            context=self._context,
            mode=PatternEditorMode.EDIT,
            state=state,
        )
        view.bound_message = self.bound_message
        if self.bound_message is not None:
            await self.bound_message.edit(embed=view.render_embed(), view=view)
            return
        await interaction.response.send_message(embed=view.render_embed(), view=view, ephemeral=True)
        view.bound_message = await interaction.original_response()


def _merge_state_overrides(target: PatternFormState, overrides: dict[str, object]) -> None:
    for field_name, value in overrides.items():
        if field_name in {"selected_channels", "selected_channel_names", "selected_users", "selected_user_names"}:
            setattr(target, field_name, list(value))
        else:
            setattr(target, field_name, value)


class PatternEditSelectionModal(discord.ui.Modal):
    """Choose one existing ping and then open the edit wizard."""

    def __init__(
        self,
        *,
        parent: PatternPickerView,
        patterns: list[PatternPresentation],
        localizer: Localizer,
        language: str,
    ) -> None:
        """Create the modal-backed pattern selector."""
        super().__init__(title=localizer.text("discord.pattern_ui.selection.choose_title", language=language), timeout=300)
        self._parent_view = parent
        self.pattern = discord.ui.Label(
            text=localizer.text("discord.pattern_ui.selection.edit_label", language=language),
            component=discord.ui.Select(
                options=[
                    discord.SelectOption(
                        label=(item.pattern.regex or localizer.text("discord.pattern_ui.selection.edit_untitled_ping", language=language))[
                            :100
                        ],
                        value=str(item.pattern.pattern_id),
                        description=localizer.text(
                            "discord.pattern_ui.selection.option_description",
                            language=language,
                            sources={
                                "view": {
                                    "display_id": item.display_index,
                                    "ping_mode": localizer.text(
                                        (
                                            "discord.pattern_ui.summary.mode_regex"
                                            if item.pattern.is_regex
                                            else "discord.pattern_ui.summary.mode_word"
                                        ),
                                        language=language,
                                    ),
                                }
                            },
                        ),
                    )
                    for item in patterns[:25]
                ],
                min_values=1,
                max_values=1,
            ),
        )
        self.add_item(self.pattern)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        """Forward the selected pattern ID to the parent picker."""
        await self._parent_view.submit_selection(interaction, int(self.pattern.component.values[0]))
