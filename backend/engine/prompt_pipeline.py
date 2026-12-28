import re
import random
from copy import deepcopy
from typing import Any
from backend.engine import world_shared as _world_shared
from backend.engine.st_macros import STMacroContext
from backend.engine.narrative_voice import (
    DEFAULT_PERSPECTIVE,
    DEFAULT_TENSE,
    extract_player_name,
    input_pronoun_grounding,
    narration_voice_lines,
    normalize_perspective,
    normalize_tense,
    perspective_short_label,
    resolve_narrative_voice,
    tense_short_label,
)
from backend.engine.story_summarizer import render_story_summaries, segment_chat_turns


ALLOWED_BLOCK_TYPES = {
    "static_text",
    "engine_context",
    "module_prompt",
    "world_context",
    "character_context",
    "story_summary",
    "chat_history",
}
ALLOWED_PLACEMENTS = {"system_relative", "chat_injection"}
ALLOWED_ROLES = {"system", "user", "assistant"}
ALLOWED_CATEGORIES = {"system_prompt", "post_history", "narrator", "world_context", "character", "utility", "other"}
ST_GENERATION_ACTIONS = {"normal", "continue", "regenerate", "swipe", "quiet", "impersonate"}
ALLOWED_GENERATION_TYPES = {"storytelling", "world_building", "character_creation", "narration", "combat", "memory", "validation"} | ST_GENERATION_ACTIONS

# Default insertion order for chat_injection blocks; matches the lorebook
# entry default so pipeline blocks and lore injections share one scale.
DEFAULT_INJECTION_ORDER = 100
# Block types holding per-turn volatile state that break prompt-cache prefixes
# when left in system_relative above chat_history. When the beta toggle is on,
# they are relocated to depth 0 ahead of standard depth-0 directives (order 100).
DYNAMIC_STATE_BLOCK_TYPES = {"engine_context", "module_prompt"}
CACHE_DYNAMIC_STATE_ORDER = 50

# Injected as the final user turn when the player sends an empty message ("continue"):
# the normal context is compiled, minus any player input, plus this in-world grounded
# scene-beat directive (avoiding bare meta "Continue" commands that trip upstream
# input classifiers after dark prose or cause reasoning models to repeat prior lines).
DEFAULT_CONTINUE_PROMPT = (
    "[Narrative continuation: Pick up the scene around ${player_name} from the exact "
    "moment the previous passage ended in ${narrative_perspective}, ${narrative_tense}, "
    "without repeating or summarizing prior narration. "
    "Focus on the immediate atmosphere, unfolding events, and nearby characters' reactions "
    "and dialogue, advancing the next beat of the story naturally while leaving "
    "${player_name}'s own deliberate choices open.]"
)

# Sent as the final user message when `prompt.fold_user_input_into_assistant` is
# enabled: the player's latest input is appended (clearly labeled) to the last
# assistant output so over-eager user-message filters don't scan raw player text,
# while this neutral cue tells the model to continue and resolve that action.
FOLDED_USER_INPUT_CONTINUE_PROMPT = (
    "Continue the story, resolving the player's action above."
)

# The editable story-style fields ({state key, prompt label}) and how they are
# rendered — shared by the per-turn depth-0 injection and the intro prompt.
STORY_STYLE_PROSE_FIELDS = [
    ("themes", "Themes"),
    ("tags", "Tags"),
    ("pacing", "Pacing"),
]
STORY_STYLE_FIELDS = [
    *STORY_STYLE_PROSE_FIELDS,
    ("perspective", "Perspective"),
    ("tense", "Tense"),
]


def render_story_style(
    story_style: dict[str, Any] | None,
    settings: Any = None,
    player_name: str = "",
    *,
    force_voice: bool = False,
) -> str:
    """Render the story's themes/tags/pacing plus perspective/tense as a
    <story_style> directive. Returns "" when no style fields are set and the
    global perspective/tense settings are at their untouched defaults (unless
    ``force_voice=True``, e.g. for opening-scene generation)."""
    style = story_style or {}
    prose_lines = []
    for key, label in STORY_STYLE_PROSE_FIELDS:
        value = (style.get(key) or "").strip() if isinstance(style.get(key), str) else ""
        if value:
            prose_lines.append(f"{label}: {value}")

    explicit_perspective = normalize_perspective(style.get("perspective"), allow_empty=True)
    explicit_tense = normalize_tense(style.get("tense"), allow_empty=True)
    non_default_global = False
    if settings is not None and hasattr(settings, "get"):
        try:
            gp = normalize_perspective(settings.get("narrative.perspective"), allow_empty=True)
            gt = normalize_tense(settings.get("narrative.tense"), allow_empty=True)
            non_default_global = bool(
                (gp and gp != DEFAULT_PERSPECTIVE) or (gt and gt != DEFAULT_TENSE)
            )
        except Exception:
            pass

    has_voice = bool(
        force_voice
        or explicit_perspective
        or explicit_tense
        or non_default_global
        or (prose_lines and settings is not None)
    )

    if not prose_lines and not has_voice:
        return ""

    body_lines = []
    if has_voice:
        voice = resolve_narrative_voice(
            settings=settings,
            style_override=style,
            player_name=player_name,
        )
        body_lines.extend(
            narration_voice_lines(voice["perspective"], voice["tense"], voice["player_name"])
        )
    if prose_lines:
        body_lines.extend(prose_lines)
        body_lines.append(
            "Let these themes, tags, and pacing guide the style, mood, and rhythm "
            "of the narration. Express them through the story itself — never name "
            "or reference them directly."
        )
    return "\n".join([
        "<story_style>",
        *body_lines,
        "</story_style>",
    ])


def build_auto_player_action_prompt(
    state: dict[str, Any],
    nudge: str = "",
    settings: Any = None,
) -> str:
    """Prompt for the fast model that plays the player in storyteller auto
    mode: decide the character's next action from their personality and the
    recent story, phrased like a message the player would have typed."""
    characters = state.get("characters") or {}
    player = characters.get("default_player") or {}
    name = (player.get("name") or "").strip() or "the protagonist"
    voice = resolve_narrative_voice(state, settings=settings, player_name=name)
    perspective = voice["perspective"]
    tense = voice["tense"]

    lines = [
        f"You are playing {name}, the protagonist of an ongoing interactive story. "
        f"Decide what {name} does next, exactly as this character would.",
        "",
    ]

    char_fields = [
        ("Name", (player.get("name") or "").strip()),
        ("Race", (player.get("race") or "").strip()),
        ("Personality", (player.get("personality") or "").strip()),
        ("Appearance", (player.get("short_appearance") or "").strip()),
    ]
    char_lines = [f"{label}: {value}" for label, value in char_fields if value]
    if char_lines:
        lines.append("The character:")
        lines.extend(char_lines)
        lines.append("")

    recent = [entry[-1500:] for entry in (state.get("history") or [])[-2:]]
    if recent:
        if perspective == "first_person":
            scene_note = 'the "I" in the narration is this character'
        elif perspective == "third_person":
            scene_note = f"narrated in third person around {name}"
        else:
            scene_note = 'the "you" in the narration is this character'
        lines.append(f"The story so far (most recent scenes; {scene_note}):")
        lines.extend(recent)
        lines.append("")

    nudge = (nudge or "").strip()
    if nudge:
        lines.append(
            f"Direction from the player (follow its intent when deciding the action; "
            f"{input_pronoun_grounding(perspective, tense, name, include_story_voice=False)}): {nudge}"
        )
        lines.append("")

    if tense == "past":
        tense_example = 'first person, past tense (e.g. "I drew my sword and stepped between them.")'
    else:
        tense_example = 'first person, present tense (e.g. "I draw my sword and step between them.")'

    lines.append(
        f"Answer with {name}'s next move as a short player message: 1-3 sentences, "
        f"{tense_example}, "
        f"stating what {name} does and says. Declare the attempt only — never its "
        f"outcome, and never other characters' reactions; the storyteller decides "
        f"those. Stay true to the personality and the current scene, and keep the "
        f"story moving. Respond with ONLY that message: no quotes around it, no "
        f"narration, no explanations."
    )
    return "\n".join(lines)

AVAILABLE_MACROS = [
    {"key": "${player_name}", "description": "Name of the player character"},
    {"key": "${narrative_perspective}", "description": "Active narrative perspective (e.g. second person)"},
    {"key": "${narrative_tense}", "description": "Active narrative tense (e.g. present tense)"},
    {"key": "${world_name}", "description": "Name of the current world"},
    {"key": "${world_genre}", "description": "Genre of the current world"},
    {"key": "${world_tone}", "description": "Narrative tone of the world"},
    {"key": "${world_magic_level}", "description": "Magic level setting"},
    {"key": "${world_tech_era}", "description": "Technology era setting"},
    {"key": "${world_lethality}", "description": "Lethality score (0-10)"},
    {"key": "${world_premise}", "description": "World premise/lore"},
    {"key": "${world_conflict}", "description": "Central conflict"},
    {"key": "${player_location}", "description": "Current player location name (or node ID if unnamed)"},
    {"key": "${player_region}", "description": "Current player region name"},
    {"key": "${player_layer}", "description": "Current player layer (overworld, underground, etc.)"},
    {"key": "${player_layer_desc}", "description": "Current layer description (terrain, climate, etc.)"},
    {"key": "${turn_number}", "description": "Current turn number"},
]


def default_prompt_pipeline() -> list[dict[str, Any]]:
    return [
        {
            "id": "core_narrator_rules",
            "type": "static_text",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Core Narrator Rules",
            "category": "system_prompt",
            "generation_types": None,
            "config": {
                "text": "You are a creative storyteller in a text-based RPG. Never mention stat names, numeric values, game mechanics, or meta-game terms in your narration. Describe character capabilities through narrative prose only.",
            },
        },
        {
            "id": "world_rules_context",
            "type": "world_context",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "World Rules & Lore",
            "category": "world_context",
            "generation_types": None,
            "config": {},
        },
        {
            "id": "player_character_context",
            "type": "character_context",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Player Character",
            "category": "character",
            "generation_types": None,
            "config": {},
        },
        {
            "id": "engine_context",
            "type": "engine_context",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Engine Context",
            "category": "utility",
            "generation_types": None,
            "config": {
                "empty_text": "No additional engine context.",
            },
        },
        {
            "id": "storyteller_task",
            "type": "static_text",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Storyteller Task",
            "category": "post_history",
            "generation_types": None,
            "config": {
                "text": "Describe the outcome of the player's action and the current environment. Write 2-4 concise paragraphs. Do not use bullet points or lists.",
            },
        },
        {
            "id": "story_summary",
            "type": "story_summary",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Story Summary",
            "category": "utility",
            "generation_types": None,
            "config": {},
        },
        {
            "id": "chat_history",
            "type": "chat_history",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Chat History",
            "category": "utility",
            "generation_types": None,
            "config": {
                # None = the full transcript (or turns after the last active
                # story summary); N = only the last N player turns.
                "max_turns": None,
            },
        },
    ]


class PromptPipelineValidationError(ValueError):
    pass


class PromptCompiler:

    def __init__(self, settings: Any = None):
        self.settings = settings

    def resolve_macros(self, text: str, state: dict[str, Any]) -> str:
        if not text or "${" not in text:
            return text

        world_data = state.get("world_data") or {}
        rules = world_data.get("rules") or {}
        lore = world_data.get("lore") or {}

        characters = state.get("characters") or {}
        player_char = characters.get("default_player") or {}
        voice = resolve_narrative_voice(state, settings=self.settings)
        lethality = rules.get("lethality")
        loc_info = _world_shared.current_location_info(state)
        resolved_loc = (loc_info.get("node_name") or "").strip() or str(state.get("player_location_node_id") or "Unknown")
        substitutions = {
            "${player_name}": (player_char.get("name") or "").strip() or "Adventurer",
            "${narrative_perspective}": perspective_short_label(voice["perspective"]),
            "${narrative_tense}": tense_short_label(voice["tense"]),
            "${world_name}": (lore.get("world_name") or "").strip() or "Unknown World",
            "${world_genre}": (rules.get("genre") or "").strip() or "Fantasy",
            "${world_tone}": (rules.get("tone") or "").strip() or "Neutral",
            "${world_magic_level}": str(rules.get("magic_level") or "Medium"),
            "${world_tech_era}": str(rules.get("tech_era") or "Medieval"),
            "${world_lethality}": str(lethality if lethality is not None and lethality != "" else "5"),
            "${world_premise}": str(lore.get("premise") or ""),
            "${world_conflict}": str(lore.get("central_conflict") or ""),
            "${player_location}": resolved_loc,
            "${player_region}": str(loc_info.get("region") or state.get("player_location_region") or "Unknown"),
            "${player_layer}": self._get_layer_name(state),
            "${player_layer_desc}": self._get_layer_desc(state),
            "${turn_number}": str(state.get("turn", 0)),
            "$t(": "<invalid_macro>$t(",
        }

        def replacer(match):
            key = match.group(0)
            return substitutions.get(key, key)

        return re.sub(r"\$\{[a-z_]+\}", replacer, text)

    def _get_layer_name(self, state: dict[str, Any]) -> str:
        map_id = state.get("player_location_map_id") or state.get("player_location_layer_id", "")
        if not map_id:
            return "Unknown"
        world_data = state.get("world_data") or {}
        record = (world_data.get("maps") or {}).get(map_id)
        if record is not None:
            return record.get("label", map_id)
        for layer in world_data.get("layers", []):
            if layer.get("layer_id") == map_id:
                return layer.get("name", map_id)
        return map_id.replace("_", " ").title()

    def _get_layer_desc(self, state: dict[str, Any]) -> str:
        map_id = state.get("player_location_map_id") or state.get("player_location_layer_id", "")
        if not map_id:
            return ""
        world_data = state.get("world_data") or {}
        record = (world_data.get("maps") or {}).get(map_id)
        if record is not None:
            return record.get("description", "")
        for layer in world_data.get("layers", []):
            if layer.get("layer_id") == map_id:
                return layer.get("description", "")
        return ""

    def normalize_pipeline(self, pipeline: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        normalized = deepcopy(pipeline if pipeline is not None else default_prompt_pipeline())
        if not isinstance(normalized, list):
            raise PromptPipelineValidationError("Prompt pipeline must be a list of blocks.")

        seen_ids = set()
        has_chat_history = False
        for index, block in enumerate(normalized):
            if not isinstance(block, dict):
                raise PromptPipelineValidationError(f"Prompt block at index {index} must be an object.")

            block_id = block.get("id")
            if not isinstance(block_id, str) or not block_id:
                raise PromptPipelineValidationError(f"Prompt block at index {index} must have a non-empty string id.")
            if block_id in seen_ids:
                raise PromptPipelineValidationError(f"Duplicate prompt block id: {block_id}")
            seen_ids.add(block_id)

            block_type = block.get("type")
            if block_type not in ALLOWED_BLOCK_TYPES:
                raise PromptPipelineValidationError(f"Prompt block {block_id} has unsupported type: {block_type}")

            placement = block.get("placement")
            if placement not in ALLOWED_PLACEMENTS:
                raise PromptPipelineValidationError(f"Prompt block {block_id} has unsupported placement: {placement}")

            role_type = block.get("role_type")
            if role_type not in ALLOWED_ROLES:
                raise PromptPipelineValidationError(f"Prompt block {block_id} has unsupported role_type: {role_type}")

            block["enabled"] = bool(block.get("enabled", True))
            block.setdefault("source", "user")
            block.setdefault("config", {})

            if placement == "chat_injection":
                depth = block.get("depth", 0)
                if not isinstance(depth, int) or depth < 0:
                    raise PromptPipelineValidationError(f"Prompt block {block_id} depth must be a non-negative integer.")
                block["depth"] = depth
                # Insertion order breaks ties between blocks injected at the
                # same depth: lower order lands earlier (further from the
                # latest message). Defaults to 100, matching lorebook entries.
                order = block.get("order")
                if order is None:
                    order = DEFAULT_INJECTION_ORDER
                if isinstance(order, bool) or not isinstance(order, int):
                    raise PromptPipelineValidationError(f"Prompt block {block_id} order must be an integer.")
                block["order"] = order
            else:
                block["depth"] = None
                block["order"] = None

            if block_type == "static_text" and not isinstance(block.get("config", {}).get("text"), str):
                raise PromptPipelineValidationError(f"Static text block {block_id} must define config.text.")

            if block_type == "chat_history":
                if has_chat_history:
                    raise PromptPipelineValidationError("Prompt pipeline may only contain one chat_history block.")
                has_chat_history = True
                if placement != "system_relative":
                    raise PromptPipelineValidationError(f"Chat history block {block_id} must use system_relative placement.")
                max_turns = block.get("config", {}).get("max_turns")
                if max_turns is not None and (isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 0):
                    raise PromptPipelineValidationError(
                        f"Chat history block {block_id} config.max_turns must be a non-negative integer or null."
                    )

            display_name = block.get("display_name")
            if display_name is not None and not isinstance(display_name, str):
                block["display_name"] = str(display_name)
            block.setdefault("display_name", "")

            category = block.get("category")
            if category is not None and category not in ALLOWED_CATEGORIES:
                category = "other"
            block.setdefault("category", None)

            generation_types = block.get("generation_types")
            if generation_types is not None:
                if not isinstance(generation_types, list):
                    generation_types = None
                else:
                    generation_types = [gt for gt in generation_types if gt in ALLOWED_GENERATION_TYPES]
                    if not generation_types:
                        generation_types = None
            block["generation_types"] = generation_types

        return normalized

    def compile(
        self,
        state: dict[str, Any],
        pipeline: list[dict[str, Any]] | None = None,
        module_blocks: list[dict[str, Any]] | None = None,
        validation_veto: str | None = None,
        generation_type: str | None = None,
        strict_post_processing: bool | None = None,
        fold_user_input: bool | None = None,
        cache_dynamic_state_bottom: bool | None = None,
        *,
        opening_blocks: list[dict[str, Any]] | None = None,
        replace_storyteller_task: bool = False,
        force_story_style_voice: bool = False,
        story_style_override: dict[str, Any] | None = None,
        user_message_override: str | None = None,
    ) -> dict[str, Any]:
        strict = (
            bool(state.get("strict_post_processing", False))
            if strict_post_processing is None
            else bool(strict_post_processing)
        )
        fold_input = (
            bool(state.get("fold_user_input_into_assistant", False))
            if fold_user_input is None
            else bool(fold_user_input)
        )
        cache_bottom = (
            bool(state.get("cache_dynamic_state_bottom", False))
            if cache_dynamic_state_bottom is None
            else bool(cache_dynamic_state_bottom)
        )
        blocks = self.normalize_pipeline(pipeline if pipeline is not None else state.get("prompt_pipeline"))
        generation_type = generation_type or "storytelling"
        has_user_input = bool(
            (user_message_override if user_message_override is not None else (state.get("input_text") or "")).strip()
        )
        action = state.get("prompt_generation_action") or ("normal" if has_user_input else "continue")
        active_types = {generation_type}
        if generation_type == "storytelling":
            active_types.add(action)
        # Rebuild variables from enabled templates for each compilation. Dice
        # stay stable across previews/retries of this turn, and change next turn.
        # Neither previews nor imported macros mutate the saved game state.
        macro_context = STMacroContext()
        macro_warnings = {}

        # A pipeline may anchor a module's block into the stack: an entry whose
        # id matches a module block's namespaced id (e.g.
        # "wb_plot_director:plot_thread") takes that block's freshly rendered
        # content at ITS position, with the pipeline entry's own enabled /
        # placement / role / depth in control. Anchors whose module block is
        # absent this turn (module inactive or removed) are skipped with a
        # trace reason instead of erroring. Module blocks nobody anchored keep
        # the historical behavior: appended after the pipeline.
        module_norm = self.normalize_pipeline(module_blocks) if module_blocks else []
        module_by_id = {b["id"]: b for b in module_norm}
        anchored = set()
        for block in blocks:
            rendered = module_by_id.get(block["id"])
            if rendered is not None:
                block["type"] = rendered["type"]
                block["config"] = rendered["config"]
                anchored.add(block["id"])
            elif (
                str(block.get("source", "")).startswith("module:")
                and block.get("type") == "module_prompt"
                and not str(block.get("config", {}).get("text") or "").strip()
            ):
                # An anchor placeholder whose module didn't contribute this
                # turn; a module-sourced block carrying its own text still
                # renders as-is.
                block["_module_unavailable"] = True
        if module_norm:
            blocks.extend(b for b in module_norm if b["id"] not in anchored)
            self._validate_unique_block_ids(blocks)
        if opening_blocks:
            blocks.extend(self.normalize_pipeline(opening_blocks))
            self._validate_unique_block_ids(blocks)
        if validation_veto:
            blocks.append(self._validation_veto_block(validation_veto))

        # Lorebook entries configured with an injection depth (ST '@ depth'):
        # gather_context routes their text here instead of the lore context
        # block, one pre-grouped message per depth.
        for index, injection in enumerate(state.get("lore_depth_injections") or []):
            depth = injection.get("depth")
            text = injection.get("text", "")
            if isinstance(depth, int) and depth >= 0 and text.strip():
                blocks.append(self._engine_directive_block(
                    f"engine_lore_depth_{index}", f"Lorebook @ depth {depth}",
                    text, depth=depth))

        # Story style (themes/tags/pacing) is injected at depth 0 — the last
        # directive before generation — so it steers every turn's output.
        story_style_block = self._story_style_block(
            state,
            style_override=story_style_override,
            force_voice=force_story_style_voice,
        )
        if story_style_block:
            blocks.append(story_style_block)

        # (message, trace_entry) pairs in pipeline order; a None message marks
        # the slot where the chat history transcript is spliced in.
        system_entries = []
        chat_injections = []
        trace = []
        history_block = None
        has_history_block = False
        has_summary_block = False
        summary_rendered = False

        for block in blocks:
            if block["type"] == "story_summary":
                has_summary_block = True
            is_history = block["type"] == "chat_history"
            if is_history:
                if has_history_block:
                    trace.append(self._trace(block, skipped=True, reason="duplicate chat_history block"))
                    continue
                has_history_block = True

            if (
                replace_storyteller_task
                and block["id"] == "storyteller_task"
                and block.get("source") == "engine"
            ):
                trace.append(self._trace(block, skipped=True, reason="replaced by opening scene task"))
                continue

            block_gen_types = block.get("generation_types")
            if block.get("config", {}).get("st_unsupported_triggers") and not block_gen_types:
                trace.append(self._trace(block, skipped=True, reason="unsupported SillyTavern action restriction"))
                continue
            if block_gen_types and not active_types.intersection(block_gen_types):
                trace.append(self._trace(block, skipped=True, reason=f"filtered: {action if generation_type == 'storytelling' else generation_type}"))
                continue

            if not block.get("enabled", True):
                trace.append(self._trace(block, skipped=True, reason="disabled"))
                continue

            if block.get("_module_unavailable"):
                trace.append(self._trace(block, skipped=True, reason="module inactive or block not provided"))
                continue

            if strict and not is_history and block.get("role_type") == "assistant":
                trace.append(
                    self._trace(
                        block,
                        skipped=True,
                        reason="assistant prefill skipped (strict post-processing)",
                    )
                )
                continue

            if is_history:
                history_block = block
                entry = self._trace(block)
                trace.append(entry)
                system_entries.append((None, entry))
                continue

            if block["type"] == "static_text" and block.get("config", {}).get("st_macros"):
                # Filtering another block must not consume this block's dice.
                macro_context.rng = random.Random(
                    f"st:{state.get('active_save_id', '')}:{state.get('turn', 0)}:{block['id']}")
                warning_start = len(macro_context.warnings)
                # Resolve ST syntax before substituting native world/player data:
                # literal text supplied by the player must never become commands.
                content = self.resolve_macros(macro_context.render(block["config"]["text"]), state)
                if len(macro_context.warnings) > warning_start:
                    macro_warnings[block["id"]] = macro_context.warnings[warning_start:]
            else:
                content = self._render_block(block, state)
            if not content.strip():
                trace.append(self._trace(block, skipped=True, reason="empty"))
                continue

            if block["type"] == "story_summary":
                summary_rendered = True

            message = {"role": block["role_type"], "content": content}
            if (
                cache_bottom
                and block["placement"] == "system_relative"
                and block["type"] in DYNAMIC_STATE_BLOCK_TYPES
            ):
                relocated = dict(block)
                relocated["placement"] = "chat_injection"
                relocated["depth"] = 0
                relocated["order"] = CACHE_DYNAMIC_STATE_ORDER
                chat_injections.append((relocated, message))
            elif block["placement"] == "system_relative":
                entry = self._trace(block)
                trace.append(entry)
                system_entries.append((message, entry))
            else:
                chat_injections.append((block, message))

        # Legacy saved pipelines and imported SillyTavern presets that predate
        # the story_summary block still receive active hierarchical summaries
        # automatically right before chat_history. Pipelines that include a
        # story_summary block explicitly stay in full control (including disabling it).
        auto_summary_entry = None
        if not has_summary_block and state.get("story_summaries"):
            fallback_summary_text = render_story_summaries(state.get("story_summaries"))
            if fallback_summary_text.strip():
                auto_block = {
                    "id": "engine_story_summary",
                    "type": "story_summary",
                    "source": "engine",
                    "enabled": True,
                    "role_type": "system",
                    "placement": "system_relative",
                    "depth": None,
                    "order": None,
                    "display_name": "Story Summary",
                    "category": "utility",
                    "generation_types": None,
                    "config": {},
                }
                auto_trace = self._trace(auto_block)
                trace.append(auto_trace)
                auto_summary_entry = ({"role": "system", "content": fallback_summary_text}, auto_trace)
                summary_rendered = True

        # Only hide summarized turns from chat_history when the summary itself
        # is actually present in this compiled prompt.
        covered_through = state.get("summary_covered_through_turn") if summary_rendered else None
        if not isinstance(covered_through, int) or isinstance(covered_through, bool):
            covered_through = None

        if history_block is not None:
            max_turns = history_block.get("config", {}).get("max_turns")
            history_messages = self._chat_history_messages(
                state, max_turns, covered_through_turn=covered_through
            )
        elif not has_history_block:
            # Pipelines without an explicit chat_history block keep the
            # legacy behavior: the transcript follows the system blocks.
            history_messages = self._chat_history_messages(
                state, covered_through_turn=covered_through
            )
        else:
            # A chat_history block exists but is disabled or filtered out:
            # the transcript is deliberately omitted this generation.
            history_messages = []

        messages = []
        chat_start = None
        for message, entry in system_entries:
            if message is None:
                if auto_summary_entry is not None:
                    s_msg, s_entry = auto_summary_entry
                    s_entry["message_index"] = len(messages)
                    messages.append(s_msg)
                    auto_summary_entry = None
                chat_start = len(messages)
                if history_messages:
                    entry["message_index"] = len(messages)
                    messages.extend(history_messages)
                else:
                    entry["skipped"] = True
                    entry["reason"] = "empty"
                continue
            entry["message_index"] = len(messages)
            messages.append(message)

        if auto_summary_entry is not None:
            s_msg, s_entry = auto_summary_entry
            s_entry["message_index"] = len(messages)
            messages.append(s_msg)

        if not has_history_block:
            chat_start = len(messages)
            messages.extend(history_messages)
        if chat_start is None:
            chat_start = len(messages)

        if user_message_override is not None:
            messages.append({"role": "user", "content": user_message_override})
        elif fold_input and (state.get("input_text") or "").strip():
            self._fold_user_input_into_last_assistant(
                messages,
                (state.get("input_text") or "").strip(),
                chat_start=chat_start,
                history_len=len(history_messages),
            )
            messages.append({"role": "user", "content": FOLDED_USER_INPUT_CONTINUE_PROMPT})
        else:
            messages.append(self._current_input_message(state, macro_context=macro_context, macro_warnings=macro_warnings))

        # Chat injections land `depth` messages from the bottom of the chat
        # (0 = after the current input). Slots are computed against the
        # pre-injection message list so injections never count each other;
        # blocks sharing a slot are sorted by their insertion order (lower
        # first), with pipeline position breaking ties. Depth-clamped blocks
        # (deeper than the chat) keep deeper-first at the clamp slot.
        if chat_injections:
            base_length = len(messages)
            slot_groups: dict[int, list[tuple[int, int, int, dict[str, Any], dict[str, str]]]] = {}
            for position, (block, message) in enumerate(chat_injections):
                slot = max(chat_start, base_length - block["depth"])
                slot_groups.setdefault(slot, []).append(
                    (-block["depth"], block["order"], position, block, message))

            rebuilt = []
            final_index_by_base = {}
            injection_trace = []
            for slot in range(base_length + 1):
                for _, _, _, block, message in sorted(slot_groups.get(slot, []), key=lambda item: item[:3]):
                    injection_trace.append(self._trace(block, message_index=len(rebuilt)))
                    rebuilt.append(message)
                if slot < base_length:
                    final_index_by_base[slot] = len(rebuilt)
                    rebuilt.append(messages[slot])
            messages = rebuilt
            # Earlier trace entries indexed the pre-injection list; remap them
            # to the final positions before adding the injections' own entries.
            for entry in trace:
                if entry.get("message_index") is not None:
                    entry["message_index"] = final_index_by_base[entry["message_index"]]
            trace.extend(injection_trace)

        if strict:
            fallback_user = self.resolve_macros(DEFAULT_CONTINUE_PROMPT, state)
            messages = self._apply_strict_post_processing(messages, trace, fallback_user)

        warnings = []
        for entry in trace:
            if entry["id"] in macro_warnings:
                entry["warnings"] = macro_warnings[entry["id"]]
                warnings.extend({"block_id": entry["id"], "message": message} for message in entry["warnings"])
        if "continue_prompt" in macro_warnings:
            warnings.extend({"block_id": "continue_prompt", "message": message} for message in macro_warnings["continue_prompt"])
        return {
            "messages": messages,
            "trace": trace,
            "warnings": warnings,
        }

    def _validate_unique_block_ids(self, blocks: list[dict[str, Any]]):
        seen_ids = set()
        for block in blocks:
            block_id = block.get("id")
            if block_id in seen_ids:
                raise PromptPipelineValidationError(f"Duplicate prompt block id: {block_id}")
            seen_ids.add(block_id)

    def _render_block(self, block: dict[str, Any], state: dict[str, Any]) -> str:
        block_type = block["type"]
        config = block.get("config", {})

        if block_type == "static_text":
            text = config.get("text", "")
            return self.resolve_macros(text, state)

        if block_type == "engine_context":
            context_blocks = state.get("current_context", [])
            context_text = "\n".join(context_blocks).strip()
            if not context_text:
                context_text = config.get("empty_text", "No additional engine context.")
            return self.resolve_macros(f"Current Game State:\n{context_text}", state)

        if block_type == "world_context":
            text = self._render_world_context(state, config)
            return self.resolve_macros(text, state)

        if block_type == "character_context":
            text = self._render_character_context(state, config)
            return self.resolve_macros(text, state)

        if block_type == "story_summary":
            return render_story_summaries(state.get("story_summaries"))

        if block_type == "module_prompt":
            text = config.get("text", "")
            return self.resolve_macros(text, state)

        return ""

    def _render_world_context(self, state: dict[str, Any], config: dict[str, Any]) -> str:
        world_data = state.get("world_data")
        if not world_data:
            return ""
        rules = world_data.get("rules", {})
        lore = world_data.get("lore", {})
        parts = []
        if rules:
            parts.append("<world_rules>")
            parts.append(f"Genre: {rules.get('genre', 'N/A')}")
            parts.append(f"Tone: {rules.get('tone', 'N/A')}")
            parts.append(f"Magic Level: {rules.get('magic_level', 'N/A')}")
            parts.append(f"Technology Era: {rules.get('tech_era', 'N/A')}")
            parts.append(f"Lethality: {rules.get('lethality', 'N/A')}/10")
            custom_rules = rules.get("custom_rules", [])
            if custom_rules:
                parts.append("Custom Rules:")
                for rule in custom_rules:
                    parts.append(f"  - {rule}")
            parts.append("</world_rules>")
        if lore:
            parts.append("<world_premise>")
            world_name = lore.get("world_name", "")
            if world_name:
                parts.append(f"World: {world_name}")
            premise = lore.get("premise", "")
            if premise:
                parts.append(premise)
            central_conflict = lore.get("central_conflict", "")
            if central_conflict:
                parts.append(f"Central Conflict: {central_conflict}")
            creation_myth = lore.get("creation_myth", "")
            if creation_myth:
                parts.append(f"Creation Myth: {creation_myth}")
            eras = lore.get("historical_eras", [])
            if eras:
                parts.append("Historical Eras:")
                for era in eras:
                    parts.append(f"  - {era.get('name', '')}: {era.get('summary', '')}")
            parts.append("</world_premise>")
        return "\n".join(parts)

    def _render_character_context(self, state: dict[str, Any], config: dict[str, Any]) -> str:
        """Render the player character's identity so the storyteller always knows
        who the player is. Reads the per-save character record; evolving fields
        (appearance/personality) reflect any changes recorded during play."""
        characters = state.get("characters") or {}
        player = characters.get("default_player") or {}
        if not isinstance(player, dict):
            return ""

        fields = [
            ("Name", (player.get("name") or "").strip()),
            ("Race", (player.get("race") or "").strip()),
            ("Gender", (player.get("gender") or "").strip()),
            ("Appearance", (player.get("full_appearance") or player.get("short_appearance") or "").strip()),
            ("Personality", (player.get("personality") or "").strip()),
        ]
        field_lines = [f"{label}: {value}" for label, value in fields if value]
        if not field_lines:
            return ""

        voice = resolve_narrative_voice(
            state,
            settings=self.settings,
            player_name=(player.get("name") or "").strip(),
        )
        lines = [
            "<player_character>",
            "The player controls the following character. Refer to them consistently and never contradict these details:",
            *field_lines,
            *narration_voice_lines(voice["perspective"], voice["tense"], voice["player_name"]),
            "</player_character>",
        ]
        return "\n".join(lines)

    def _chat_history_messages(
        self,
        state: dict[str, Any],
        max_turns: int | None = None,
        covered_through_turn: int | None = None,
    ) -> list[dict[str, str]]:
        if covered_through_turn is not None:
            turns, trailing = segment_chat_turns(state.get("chat_messages", []))
            messages: list[dict[str, str]] = []
            for bucket in turns:
                if bucket["turn"] > covered_through_turn:
                    messages.extend(bucket["messages"])
            messages.extend(trailing)
        else:
            messages = []
            for message in state.get("chat_messages", []):
                role = message.get("role")
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                # Slash-command exchanges (/inventory, /plot, ...) are player-facing
                # chrome, not story; keep them out of the storyteller's prompt.
                meta = message.get("meta")
                if isinstance(meta, dict) and meta.get("command"):
                    continue
                if role == "ai":
                    role = "assistant"
                if role in {"user", "assistant", "system"}:
                    messages.append({"role": role, "content": content})

        if max_turns is None:
            return messages
        if max_turns <= 0:
            return []
        # A turn starts at a player message and carries the replies that
        # follow it. A transcript with fewer turns than the cap (or no player
        # messages yet, e.g. only an opening narration) is kept whole.
        user_indices = [index for index, message in enumerate(messages) if message["role"] == "user"]
        if len(user_indices) > max_turns:
            messages = messages[user_indices[-max_turns]:]
        return messages

    def _current_input_message(
        self,
        state: dict[str, Any],
        macro_context: STMacroContext | None = None,
        macro_warnings: dict[str, list[str]] | None = None,
    ) -> dict[str, str]:
        input_text = (state.get("input_text") or "").strip()
        if input_text:
            return {"role": "user", "content": input_text}
        # Empty input = a "continue" turn: no player message, just an
        # editable instruction to advance the story on its own.
        raw_continue = (state.get("continue_prompt") or "").strip() or DEFAULT_CONTINUE_PROMPT
        ctx = macro_context if macro_context is not None else STMacroContext()
        ctx.rng = random.Random(
            f"st:{state.get('active_save_id', '')}:{state.get('turn', 0)}:continue_prompt"
        )
        warning_start = len(ctx.warnings)
        # Resolve ST syntax before native world/player substitutions so player
        # text containing {{...}} is never parsed as an ST command.
        rendered = self.resolve_macros(ctx.render(raw_continue), state)
        if macro_warnings is not None and len(ctx.warnings) > warning_start:
            macro_warnings["continue_prompt"] = ctx.warnings[warning_start:]
        if not rendered.strip():
            rendered = self.resolve_macros(DEFAULT_CONTINUE_PROMPT, state)
        return {"role": "user", "content": rendered}

    @staticmethod
    def _format_folded_user_input(input_text: str) -> str:
        return f"[User message]\n{input_text}"

    def _fold_user_input_into_last_assistant(
        self,
        messages: list[dict[str, str]],
        input_text: str,
        *,
        chat_start: int,
        history_len: int,
    ) -> None:
        """Append the latest player message (clearly labeled as a user message)
        onto the last assistant output in chat history so the final user turn
        carries only a neutral continuation cue."""
        labeled = self._format_folded_user_input(input_text)
        history_end = min(len(messages), chat_start + history_len)
        for idx in range(history_end - 1, chat_start - 1, -1):
            if messages[idx].get("role") == "assistant":
                messages[idx] = {
                    "role": "assistant",
                    "content": f"{messages[idx]['content']}\n\n{labeled}",
                }
                return
        for idx in range(len(messages) - 1, -1, -1):
            if messages[idx].get("role") == "assistant":
                messages[idx] = {
                    "role": "assistant",
                    "content": f"{messages[idx]['content']}\n\n{labeled}",
                }
                return
        messages.append({"role": "assistant", "content": labeled})

    def _apply_strict_post_processing(
        self,
        messages: list[dict[str, str]],
        trace: list[dict[str, Any]],
        fallback_user_content: str,
    ) -> list[dict[str, str]]:
        """Normalize compiled messages for strict providers (Gemini Argon, Claude Opus 5.5):
        - Consolidate leading system blocks into a single top system message.
        - Convert any system block appearing after the first user/assistant turn into user.
        - Ensure the first non-system turn is user (inserting a minimal opener before an
          opening assistant turn such as Turn 0's intro narration).
        - Merge consecutive same-role messages with '\\n\\n' and remap trace indices.
        - Guarantee the final message has role 'user' and non-empty content.
        """
        normalized: list[dict[str, str]] = []
        index_map: dict[int, int] = {}
        seen_non_system = False

        def append_or_merge(role: str, content: str) -> int:
            if normalized and normalized[-1]["role"] == role:
                normalized[-1]["content"] = f"{normalized[-1]['content']}\n\n{content}"
                return len(normalized) - 1
            normalized.append({"role": role, "content": content})
            return len(normalized) - 1

        for orig_idx, msg in enumerate(messages):
            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            role = msg.get("role", "user")
            if role == "system":
                if seen_non_system:
                    role = "user"
            else:
                if not seen_non_system and role == "assistant":
                    append_or_merge("user", "Begin the story.")
                seen_non_system = True
            index_map[orig_idx] = append_or_merge(role, content)

        if not normalized or normalized[-1]["role"] != "user":
            append_or_merge("user", fallback_user_content)

        for entry in trace:
            msg_idx = entry.get("message_index")
            if msg_idx is not None:
                if msg_idx in index_map:
                    entry["message_index"] = index_map[msg_idx]
                else:
                    entry.pop("message_index", None)
                    entry["skipped"] = True
                    entry["reason"] = entry.get("reason") or "empty"

        return normalized

    def _engine_directive_block(self, block_id: str, display_name: str, text: str,
                                depth: int = 0, order: int = DEFAULT_INJECTION_ORDER) -> dict[str, Any]:
        """An engine-appended system directive injected into the chat at the
        given depth (0 = the very end, after the player's input)."""
        return {
            "id": block_id,
            "type": "static_text",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "chat_injection",
            "depth": depth,
            "order": order,
            "display_name": display_name,
            "category": "utility",
            "generation_types": None,
            "config": {
                "text": text,
            },
        }

    def _validation_veto_block(self, validation_veto: str) -> dict[str, Any]:
        return self._engine_directive_block("engine_validation_veto", "Validation Veto", validation_veto)

    def _story_style_block(
        self,
        state: dict[str, Any],
        *,
        style_override: dict[str, Any] | None = None,
        force_voice: bool = False,
    ) -> dict[str, Any] | None:
        """The story's editable style direction (themes/tags/pacing + perspective/tense)
        as a depth-0 chat injection. Returns None when nothing is set."""
        style = style_override if style_override is not None else state.get("story_style")
        text = render_story_style(
            style,
            settings=self.settings,
            player_name=extract_player_name(state),
            force_voice=force_voice,
        )
        if not text:
            return None
        return self._engine_directive_block("engine_story_style", "Story Style", text)

    def _trace(
        self,
        block: dict[str, Any],
        message_index: int | None = None,
        skipped: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any]:
        entry = {
            "id": block.get("id"),
            "type": block.get("type"),
            "source": block.get("source"),
            "role_type": block.get("role_type"),
            "placement": block.get("placement"),
            "depth": block.get("depth"),
            "order": block.get("order"),
            "skipped": skipped,
        }
        if message_index is not None:
            entry["message_index"] = message_index
        if reason:
            entry["reason"] = reason
        return entry
