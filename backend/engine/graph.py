from langgraph.graph import StateGraph, END
from backend.engine.state import WorldState
from backend.sdk.mock_sdk import WorldBoxSDK, ValidationVeto
from backend.engine.registry import ModuleRegistry
from backend.engine.llm import LLMService
from backend.engine.memory import MemoryManager
from backend.engine.prompt_pipeline import PromptCompiler, build_auto_player_action_prompt
from backend.engine.narrative_voice import (
    DEFAULT_PERSPECTIVE,
    DEFAULT_TENSE,
    PERSPECTIVE_SELECT_OPTIONS,
    TENSE_SELECT_OPTIONS,
    input_pronoun_grounding,
    resolve_narrative_voice,
    state_pronoun_grounding,
)
from backend.engine.settings_registry import SettingsRegistry
from backend.engine.provider_manager import ProviderManager
from backend.engine import world_shared as _world_shared
from copy import deepcopy
import asyncio
import inspect
import json
import os
import re

VETO_MAX_RETRIES = 3

_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?(?:-->|$)")


def _strip_html_comments(text: str) -> str:
    """Remove hidden HTML comments (e.g. deferred OOC continuity notes) before
    passing story prose to Reader extraction or Librarian memory summaries."""
    if not text or "<!--" not in text:
        return text
    return _HTML_COMMENT_RE.sub("", text).strip()

# Player-identity fields modules may write back via the sanctioned
# ``character_update`` result key (collected by the librarian node and the
# slash-command dispatcher). Stats, skills and HP remain owned by module_data.
CHARACTER_UPDATE_FIELDS = (
    "name", "gender", "race", "short_appearance", "full_appearance", "personality",
)

class EngineGraph:
    # Module-visible capability flags. Modules probe this via
    # getattr(services["engine"], "MODULE_API_FEATURES", set()) so the check is
    # safe on builds that predate it; add one name per new capability so each
    # stays independently detectable.
    MODULE_API_FEATURES = frozenset({"stream_tokens", "turn_lifecycle"})

    def __init__(self, registry: ModuleRegistry, settings_registry: SettingsRegistry = None, provider_manager: ProviderManager = None):
        self.registry = registry
        self.sdk = WorldBoxSDK()
        self.settings = settings_registry or SettingsRegistry()
        self.provider_manager = provider_manager or ProviderManager()
        self.llm = LLMService()
        print(f"[DEBUG] EngineGraph.__init__: LLMService created, reader_model='{self.llm.reader_model}', storyteller_model='{self.llm.storyteller_model}'")
        self.provider_manager.set_llm_service(self.llm)
        print(f"[DEBUG] EngineGraph.__init__: after set_llm_service, reader_model='{self.llm.reader_model}', storyteller_model='{self.llm.storyteller_model}'")
        self.prompt_compiler = PromptCompiler(settings=self.settings)
        self.memory = None # Lazy initialized
        # Bound to the active save before any turn runs; None while no story
        # is loaded.
        self.memory_db_path = None
        # Story-source providers registered by modules (e.g. wb_worldgen). Maps a
        # source type -> async provider used by create_save to build a story.
        self.story_sources = {}
        self.sdk.llm._set_service(self.llm)
        self.sdk.memory._set_engine(self)
        # Turn-lifecycle hook state, armed by dispatch_turn_start and disarmed
        # by dispatch_turn_stopped. The subscriber list is what the hot token
        # path iterates — it must stay empty outside a turn.
        self._stream_subscribers = []
        self._stream_errors_logged = set()
        self._turn_hooks_armed = False
        self._register_settings()
        
        workflow = StateGraph(WorldState)
        workflow.add_node("gather_context", self.gather_context_node)
        workflow.add_node("storyteller", self.storyteller_node)
        workflow.add_node("reader", self.reader_node)
        workflow.add_node("librarian", self.librarian_node)
        
        workflow.set_entry_point("gather_context")
        workflow.add_edge("gather_context", "storyteller")
        workflow.add_edge("storyteller", "reader")
        workflow.add_conditional_edges(
            "reader",
            self._check_veto,
            {
                "rewrite": "storyteller",
                "librarian": "librarian",
            }
        )
        workflow.add_edge("librarian", END)
        
        self.app = workflow.compile()

    def _register_settings(self):
        self.settings.register(
            "librarian.frequency", "slider", 3,
            label="Memory Generation Frequency",
            category="Memory",
            description="Generate new structured AI memories every N turns",
            min=1, max=20,
        )
        self.settings.register(
            "librarian.chunk_size", "slider", 3,
            label="Memory Chunk Size",
            category="Memory",
            description="Number of recent history turns to summarize per memory chunk",
            min=1, max=10,
        )
        self.settings.register(
            "memory.rag_limit", "slider", 3,
            label="RAG Memory Limit",
            category="Memory",
            description="Max number of past memories to inject into each turn's context",
            min=1, max=10,
        )
        self.settings.register(
            "world.narrative_style", "text", "exploration-driven",
            label="Narrative Style",
            category="World Building",
            description="The narrative style applied to all generated worlds (e.g. exploration-driven, character-focused, plot-driven)",
            is_global=True,
        )
        self.settings.register(
            "world.rag_limit", "slider", 5,
            label="World RAG Limit",
            category="World Building",
            description="Max number of world + lorebook knowledge entries to retrieve per turn",
            min=0, max=10,
        )
        self.settings.register(
            "storyteller.auto_mode", "toggle", False,
            label="Storyteller Auto Mode",
            category="Storyteller",
            description="Let the AI play your character: the storyteller-grade model decides their next action from their personality and the story, and anything you type becomes hidden guidance for that decision instead of an in-character action.",
        )
        self.settings.register(
            "cheats.enabled", "toggle", False,
            label="Enable Cheats",
            category="Cheats",
            description="Unlock cheat controls across all stories, e.g. choosing the rarity a new skill rolls instead of leaving it to fate.",
            is_global=True,
        )
        self.settings.register(
            "narrative.perspective", "select", DEFAULT_PERSPECTIVE,
            label="Default Perspective",
            category="Storytelling",
            description="Default narrative point of view for stories, scenarios, and prompts (can be overridden per scenario or story).",
            is_global=True,
            options=PERSPECTIVE_SELECT_OPTIONS,
        )
        self.settings.register(
            "narrative.tense", "select", DEFAULT_TENSE,
            label="Default Tense",
            category="Storytelling",
            description="Default grammatical tense for story narration (can be overridden per scenario or story).",
            is_global=True,
            options=TENSE_SELECT_OPTIONS,
        )
        self.settings.register(
            "prompt.strict_post_processing", "toggle", False,
            label="Strict Prompt Post-Processing",
            category="Prompt",
            description="Normalize compiled prompts for strict models (Gemini Argon, Claude Opus 5.5): merge top system blocks, convert inline/trailing system directives to user, skip assistant prefills, merge consecutive same-role turns, and guarantee the final message is user.",
            is_global=True,
        )
        self.settings.register(
            "prompt.fold_user_input_into_assistant", "toggle", False,
            label="Append User Message to Last Output",
            category="Prompt",
            description="For models with over-eager user-message filters: append the latest user message (labeled as a user message) to the end of the previous assistant output and send a neutral continuation cue as the final user turn. Leaves saved chat history untouched.",
            is_global=True,
        )
        self.settings.register(
            "prompt.cache_dynamic_state_bottom", "toggle", False,
            label="Dynamic State at Bottom (Beta)",
            category="Prompt",
            description="Improve prompt caching by moving per-turn dynamic state (Engine Context, RAG memories, time, inventory, RPG sheet) below chat history at depth 0 so the static system prompt and growing transcript stay identical across turns.",
            is_global=True,
        )

    def _strict_post_processing_enabled(self) -> bool:
        settings = getattr(self, "settings", None)
        return bool(settings and settings.get("prompt.strict_post_processing"))

    def _fold_user_input_enabled(self) -> bool:
        settings = getattr(self, "settings", None)
        return bool(settings and settings.get("prompt.fold_user_input_into_assistant"))

    def _cache_dynamic_state_bottom_enabled(self) -> bool:
        settings = getattr(self, "settings", None)
        return bool(settings and settings.get("prompt.cache_dynamic_state_bottom"))

    def register_story_source(self, source_type: str, provider):
        """Register a story-source provider (e.g. the world module's world source).

        ``provider`` is an async callable invoked by create_save to turn a
        selected source id into a playable save (producing world_data, location,
        RAG index, etc.).
        """
        self.story_sources[source_type] = provider

    def set_memory_path(self, memory_db_path: str):
        if memory_db_path != self.memory_db_path:
            self.memory_db_path = memory_db_path
            self.memory = None

    def close_memory(self):
        if self.memory is not None:
            self.memory.close()
            self.memory = None
    
    def set_world_index_path(self, world_index_path: str):
        pass

    def rollback_memory(self, target_turn: int) -> bool:
        if self.memory is not None:
            self.memory.rollback_memories(target_turn)
            return True
        if self.memory_db_path:
            return MemoryManager.rollback_at_path(self.memory_db_path, target_turn)
        return False

    def _deep_merge(self, base: dict, update: dict) -> dict:
        merged = dict(base)
        for key, value in update.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = self._deep_merge(merged[key], value)
            else:
                merged[key] = value
        return merged

    def _get_module_execution_levels(self) -> list[list[str]]:
        modules = self.registry.get_modules()
        if not modules:
            return []

        deps = {}
        for mod_id, mod_data in modules.items():
            deps[mod_id] = set(mod_data["manifest"].get("dependencies", []))
        for mod_id, mod_data in modules.items():
            for opt_dep in mod_data["manifest"].get("optional_dependencies", []):
                if opt_dep in modules and opt_dep != mod_id and mod_id not in deps.get(opt_dep, ()):
                    deps[mod_id].add(opt_dep)

        levels = []
        remaining = set(deps.keys())
        satisfied = set()

        while remaining:
            ready = {mid for mid in remaining if deps[mid].issubset(satisfied)}
            if not ready:
                print(f"[Engine] Unresolved module dependencies (cycles or missing): {remaining}. Running sequentially as fallback.")
                levels.append(sorted(remaining))
                break
            levels.append(sorted(ready))
            remaining -= ready
            satisfied |= ready

        return levels

    async def _run_modules_in_levels(
        self,
        hook_name: str,
        state: dict,
        build_args=None,
        collect=None,
        merge_module_data: bool = True,
    ):
        levels = self._get_module_execution_levels()
        accumulated_state = deepcopy(state)

        # A save may restrict which modules are active (chosen at story start via
        # the module toggle). When the reserved key is present, modules outside
        # the active set are skipped entirely for this save.
        active_modules = accumulated_state.get("module_configs", {}).get("__active_modules__")
        active_set = set(active_modules) if isinstance(active_modules, list) else None

        for level in levels:
            tasks = {}
            task_meta = {}

            for mod_id in level:
                if mod_id not in self.registry.get_modules():
                    continue
                if active_set is not None and mod_id not in active_set:
                    continue
                mod_data = self.registry.get_modules()[mod_id]
                backend = mod_data["backend"]
                hook_fn = getattr(backend, hook_name, None)
                if hook_fn is None:
                    continue

                manifest = mod_data["manifest"]
                consumes = manifest.get("consumes", {})
                module_state = self._build_module_state(accumulated_state, mod_id, consumes)

                extra = ()
                if build_args:
                    extra = build_args(mod_id, mod_data, module_state)

                tasks[mod_id] = self._safe_call_hook(mod_id, hook_fn, hook_name, module_state, *extra)
                task_meta[mod_id] = mod_data

            if not tasks:
                continue

            gathered = await asyncio.gather(*tasks.values(), return_exceptions=True)

            for (mod_id, task), result in zip(tasks.items(), gathered):
                if isinstance(result, Exception):
                    print(f"Error in {mod_id}.{hook_name}: {result}")
                    continue
                if not result or not isinstance(result, dict):
                    continue

                mod_data = task_meta[mod_id]
                produces = mod_data["manifest"].get("produces", {})

                if merge_module_data and produces.get("module_data") and "module_data" in result:
                    accumulated_state.setdefault("module_data", {})
                    for key, val in result["module_data"].items():
                        accumulated_state["module_data"][key] = self._deep_merge(
                            accumulated_state["module_data"].get(key, {}),
                            val if isinstance(val, dict) else {},
                        )
                    # Deep-merge is additive and can't delete a dict entry (e.g. a
                    # skill stripped by a curse). A hook may list top-level keys of
                    # its OWN subtree to overwrite wholesale with the authoritative
                    # value it returned, so removals actually take effect — the same
                    # contract as the command write-back path in the API server.
                    own_data = result["module_data"].get(mod_id)
                    if isinstance(own_data, dict):
                        for rkey in result.get("module_data_replace") or []:
                            if rkey in own_data:
                                accumulated_state["module_data"][mod_id][rkey] = own_data[rkey]

                if collect:
                    collect(mod_id, mod_data, result, produces)

                for wkey in (
                    "player_location_node_id",
                    "player_location_region",
                    "player_location_map_id",
                    "revealed_node_ids",
                    "world_data",
                ):
                    if wkey in result:
                        accumulated_state[wkey] = result[wkey]

        return accumulated_state

    def _build_module_state(self, full_state: dict, mod_id: str, consumes: dict) -> dict:
        filtered = {}

        for key in ("active_save_id", "turn"):
            if key in full_state:
                filtered[key] = full_state[key]

        requested = consumes.get("state", [])
        if requested == "*":
            for key in full_state:
                if key not in ("module_data", "module_configs", "world_data"):
                    filtered[key] = full_state[key]
        else:
            for key in requested:
                if key in full_state:
                    filtered[key] = full_state[key]

        own_data = full_state.get("module_data", {}).get(mod_id)
        if own_data is not None:
            filtered.setdefault("module_data", {})[mod_id] = deepcopy(own_data)

        own_config = full_state.get("module_configs", {}).get(mod_id)
        if own_config is not None:
            filtered.setdefault("module_configs", {})[mod_id] = deepcopy(own_config)

        # Story/scenario instruction-slot overrides for this module, stored
        # under the reserved __module_instructions__ key. Injected like the
        # module's own config: no consumes declaration needed.
        own_instructions = (full_state.get("module_configs", {}).get("__module_instructions__") or {}).get(mod_id)
        if own_instructions:
            filtered["module_instructions"] = deepcopy(own_instructions)

        # Resolved narrative perspective, tense, and player name so every module
        # prompt can interpret narration and player-written inputs consistently.
        filtered["narrative_voice"] = resolve_narrative_voice(
            full_state, settings=getattr(self, "settings", None)
        )

        dep_data = consumes.get("module_data", [])
        if dep_data == "*":
            for did, dval in full_state.get("module_data", {}).items():
                if did != mod_id:
                    filtered.setdefault("module_data", {})[did] = deepcopy(dval)
        else:
            for did in dep_data:
                dval = full_state.get("module_data", {}).get(did)
                if dval is not None:
                    filtered.setdefault("module_data", {})[did] = deepcopy(dval)

        dep_cfg = consumes.get("module_configs", [])
        if dep_cfg == "*":
            for did, cval in full_state.get("module_configs", {}).items():
                if did != mod_id:
                    filtered.setdefault("module_configs", {})[did] = deepcopy(cval)
        else:
            for did in dep_cfg:
                cval = full_state.get("module_configs", {}).get(did)
                if cval is not None:
                    filtered.setdefault("module_configs", {})[did] = deepcopy(cval)

        if consumes.get("world_data"):
            wd = full_state.get("world_data")
            if wd is not None:
                filtered["world_data"] = wd

        return filtered

    async def _safe_call_hook(self, mod_id, hook_fn, hook_name, state, *extra_args):
        try:
            self.sdk.llm._current_module = mod_id
            return await hook_fn(*extra_args, state, self.sdk)
        except Exception as e:
            print(f"Error in {mod_id}.{hook_name}: {e}")
            return None
        finally:
            self.sdk.llm._current_module = ""

    def _collect_hook_subscribers(self, hook_name: str, state: dict, require_sync: bool = False):
        """(mod_id, hook_fn, module_state) for active modules exposing a hook.

        Each module's filtered state view is built here, once — the stream
        token path reuses these views for every token of the turn.
        """
        active = state.get("module_configs", {}).get("__active_modules__")
        active_set = set(active) if isinstance(active, list) else None
        subscribers = []
        for mod_id, mod_data in self.registry.get_modules().items():
            if active_set is not None and mod_id not in active_set:
                continue
            hook_fn = getattr(mod_data["backend"], hook_name, None)
            if hook_fn is None:
                continue
            if require_sync and asyncio.iscoroutinefunction(hook_fn):
                print(f"[Engine] {mod_id}.{hook_name} must be a plain sync function "
                      f"(the token path cannot await per token) — hook skipped.")
                continue
            module_state = self._build_module_state(state, mod_id, mod_data["manifest"].get("consumes", {}))
            subscribers.append((mod_id, hook_fn, module_state))
        return subscribers

    async def _dispatch_lifecycle_hook(self, hook_name: str, state: dict, *extra_args):
        for mod_id, hook_fn, module_state in self._collect_hook_subscribers(hook_name, state):
            try:
                self.sdk.llm._current_module = mod_id
                result = hook_fn(module_state, self.sdk, *extra_args)
                if inspect.isawaitable(result):
                    await result
            except Exception as e:
                print(f"Error in {mod_id}.{hook_name}: {e}")
            finally:
                self.sdk.llm._current_module = ""

    async def dispatch_turn_start(self, state: dict):
        """Fire on_turn_start on active modules and arm per-turn streaming.

        Must be paired with dispatch_turn_stopped: every armed turn fires
        on_turn_stopped exactly once, on completion, cancel, or error.
        """
        self._stream_subscribers = self._collect_hook_subscribers(
            "on_stream_token", state, require_sync=True)
        self._stream_errors_logged = set()
        self._turn_hooks_armed = True
        await self._dispatch_lifecycle_hook("on_turn_start", state)

    async def dispatch_turn_stopped(self, state: dict, reason: str):
        """Fire on_turn_stopped(reason) for the turn armed by dispatch_turn_start.

        ``reason`` is "completed", "cancelled", or "error". No-op when no turn
        is armed, so overlapping call sites (normal completion, the cancel
        handler, the error safety net) still produce exactly one dispatch.
        """
        if not self._turn_hooks_armed:
            return
        self._turn_hooks_armed = False
        # Cleared before the hooks fire: no module sees a token after its
        # on_turn_stopped.
        self._stream_subscribers = []
        await self._dispatch_lifecycle_hook("on_turn_stopped", state, reason)

    def _wrap_stream_callback(self, emit_token):
        """Emit each token to the UI as before, then fan it out to the
        on_stream_token subscribers armed at turn start. Subscriber errors are
        swallowed (logged once per module per turn) — they must never reach the
        streaming path or other subscribers."""
        async def emit_and_fan_out(token: str):
            await emit_token(token)
            for mod_id, hook_fn, module_state in self._stream_subscribers:
                try:
                    hook_fn(token, module_state, self.sdk)
                except Exception as e:
                    if mod_id not in self._stream_errors_logged:
                        self._stream_errors_logged.add(mod_id)
                        print(f"Error in {mod_id}.on_stream_token (suppressing repeats this turn): {e}")
        return emit_and_fan_out

    async def ensure_memory(self):
        if self.memory is None:
            if not self.memory_db_path:
                raise RuntimeError("No story is loaded; the memory store has no save to bind to.")
            dummy_vector = await self.llm.get_embedding("init",
                inspector_ctx={"call_type": "embedding", "step": "ensure_memory"})
            dim_size = len(dummy_vector)
            print(f"[Engine] Initializing memory store with dynamic vector dimension: {dim_size}")
            self.memory = MemoryManager(self.memory_db_path, dim_size)

    async def initialize_module_data(self, state: dict) -> dict:
        accumulated = await self._run_modules_in_levels(
            "on_gather_context",
            state,
            merge_module_data=True,
        )
        state = dict(state)
        state["module_data"] = accumulated.get("module_data", dict(state.get("module_data", {})))
        return state

    async def _ensure_memory(self):
        await self.ensure_memory()

    def _get_prompt_compiler(self) -> PromptCompiler:
        compiler = getattr(self, "prompt_compiler", None)
        if compiler is None:
            compiler = PromptCompiler(settings=getattr(self, "settings", None))
        return compiler

    def _collect_intro_lorebook(self) -> tuple[str, list[dict]]:
        """Return (block_text, depth_injections) for always-on lorebook entries."""
        memory = getattr(self, "memory", None)
        if memory is None or not memory.has_world_index():
            return "", []
        entries = memory.get_constant_lorebook_entries()
        if not entries:
            return "", []
        block_lines = []
        depth_texts: dict[int, list[str]] = {}
        for entry in entries:
            if entry.get("injection_depth") is None:
                block_lines.append(f"- {entry['text']}")
            else:
                depth_texts.setdefault(int(entry["injection_depth"]), []).append(entry["text"])
        block_text = f"<lorebook>\n" + "\n".join(block_lines) + "\n</lorebook>" if block_lines else ""
        depth_injections = [
            {"depth": depth, "text": "<lorebook>\n" + "\n".join(f"- {t}" for t in texts) + "\n</lorebook>"}
            for depth, texts in sorted(depth_texts.items())
        ]
        return block_text, depth_injections

    def _constant_lorebook_block(self) -> str:
        """Always-on lorebook entries (ST 'constant' flag) as a prompt block,
        or "" when there are none. Injected every turn, independent of RAG."""
        block_text, _ = self._collect_intro_lorebook()
        return block_text

    async def _collect_intro_module_context(self, state: dict) -> list[str]:
        """Collect opening-scene context blocks from active modules via on_intro_context."""
        registry = getattr(self, "registry", None)
        if registry is None:
            return []
        intro_active = state.get("module_configs", {}).get("__active_modules__")
        intro_active_set = set(intro_active) if isinstance(intro_active, list) else None
        blocks = []
        for mod_id, mod_data in registry.get_modules().items():
            if intro_active_set is not None and mod_id not in intro_active_set:
                continue
            hook = getattr(mod_data["backend"], "on_intro_context", None)
            if hook is None:
                continue
            try:
                module_state = self._build_module_state(state, mod_id, mod_data["manifest"].get("consumes", {}))
                res = await hook(module_state, self.sdk)
                text = res if isinstance(res, str) else (res.get("content", "") if isinstance(res, dict) else "")
                if text:
                    blocks.append(text)
            except Exception as e:
                print(f"Error in {mod_id} on_intro_context: {e}")
        return blocks

    async def _compile_opening_prompt(
        self,
        state: dict,
        *,
        opening_block_id: str,
        opening_block_name: str,
        opening_block_text: str,
        user_message: str,
        scenario_data: dict | None = None,
        voice: dict | None = None,
    ) -> dict:
        """Compile an opening-scene or scenario-rewrite prompt through the active
        prompt pipeline (preset), preserving all user/ST blocks, world & player
        context, constant lorebook, active module blocks, story style, and
        strict post-processing."""
        compiler = self._get_prompt_compiler()
        character = state.get("characters", {}).get("default_player", {})
        character_name = character.get("name", "Adventurer")
        resolved_voice = voice or resolve_narrative_voice(
            state,
            settings=getattr(self, "settings", None),
            style_override=scenario_data if isinstance(scenario_data, dict) else None,
            player_name=character_name,
        )

        effective_style = dict(scenario_data) if isinstance(scenario_data, dict) else {}
        effective_style.update(
            {k: v for k, v in (state.get("story_style") or {}).items() if v}
        )
        effective_style.setdefault("perspective", resolved_voice["perspective"])
        effective_style.setdefault("tense", resolved_voice["tense"])

        lore_block, lore_depth_injections = self._collect_intro_lorebook()
        intro_ctx_blocks = await self._collect_intro_module_context(state)
        extra_context = [*intro_ctx_blocks, *([lore_block] if lore_block else [])]

        normalized_pipeline = compiler.normalize_pipeline(state.get("prompt_pipeline"))
        has_engine_context = any(
            b["type"] == "engine_context" and b.get("enabled", True)
            for b in normalized_pipeline
        )

        block_text = opening_block_text
        compile_context = list(state.get("current_context") or [])
        if extra_context:
            if has_engine_context:
                compile_context.extend(extra_context)
            else:
                block_text = "\n\n".join([*extra_context, block_text])

        compile_state = dict(state)
        compile_state["input_text"] = ""
        compile_state["prompt_generation_action"] = "normal"
        compile_state["story_style"] = effective_style
        compile_state["current_context"] = compile_context
        compile_state["lore_depth_injections"] = (
            list(state.get("lore_depth_injections") or []) + lore_depth_injections
        )

        module_prompt_blocks = (
            await self._module_prompt_blocks(compile_state)
            if getattr(self, "registry", None) is not None
            else []
        )

        opening_block = {
            "id": opening_block_id,
            "type": "static_text",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": opening_block_name,
            "category": "post_history",
            "generation_types": None,
            "config": {"text": block_text},
        }

        compiled = compiler.compile(
            compile_state,
            pipeline=normalized_pipeline,
            module_blocks=module_prompt_blocks,
            strict_post_processing=self._strict_post_processing_enabled(),
            cache_dynamic_state_bottom=self._cache_dynamic_state_bottom_enabled(),
            opening_blocks=[opening_block],
            replace_storyteller_task=True,
            force_story_style_voice=True,
            story_style_override=effective_style,
            user_message_override=user_message,
        )
        state["last_prompt_trace"] = compiled["trace"]
        return compiled

    async def generate_intro(self, state: dict, streaming_callback=None) -> dict:
        character = state.get("characters", {}).get("default_player", {})
        character_name = character.get("name", "Adventurer")
        scenario_data = state.get("scenario_data")
        voice = resolve_narrative_voice(
            state,
            settings=getattr(self, "settings", None),
            style_override=scenario_data if isinstance(scenario_data, dict) else None,
            player_name=character_name,
        )

        # Basic scenario story source: when a scenario supplies a literal opening
        # message, the story opens with it verbatim (no LLM generation) — unless
        # the player requested modifications at story creation, in which case
        # the scenario is rewritten first and the opening is regenerated as a
        # streamed LLM response through the active prompt pipeline.
        if scenario_data:
            pending_request = (scenario_data.get("pending_modification_request") or "").strip()
            if pending_request:
                scenario_data = await self._rewrite_scenario_description(
                    scenario_data, pending_request, voice=voice
                )
                state["scenario_data"] = scenario_data
                original_opening = (scenario_data.get("starting_prompt") or "").strip()
                if original_opening:
                    result = await self._rewrite_starting_prompt(
                        state, scenario_data, original_opening, pending_request, streaming_callback,
                        voice=voice,
                    )
                    # The streamed rewrite becomes both the opening message and
                    # the scenario's new literal starting prompt.
                    scenario_data["starting_prompt"] = result["content"]
                    return result
                # No literal opening: fall through to the generated intro, which
                # picks up the modified description below.
            else:
                starting_prompt = (scenario_data.get("starting_prompt") or "").strip()
                if starting_prompt:
                    # Emit the literal opening through the streaming callback so the
                    # client receives it the same way it receives LLM-generated text.
                    # Without this, no token is streamed and the frontend's `done`
                    # handler skips appending the message (it only appends streamed
                    # content), so the opening only appears after a reload.
                    if streaming_callback is not None:
                        await streaming_callback(starting_prompt)
                    # Return the same {content, reasoning} shape as the LLM path so
                    # the caller can read intro_result["content"] uniformly.
                    return {"content": starting_prompt, "reasoning": ""}

        parts = []
        if scenario_data:
            description = (scenario_data.get("scenario_description") or "").strip()
            if description:
                parts.append(f"<scenario>\n{description}\n</scenario>")

        start_preference = (state.get("start_preference") or "").strip()
        if start_preference:
            parts.append(f"<starting_preference>\n{start_preference}\n</starting_preference>")

        instruction_lines = [
            "<instructions>",
            "Write the opening scene for this adventure. Do the following:",
            "1. Vividly introduce the world and its atmosphere — weave worldbuilding naturally into the prose.",
            "2. Establish the character's current situation and immediate surroundings through concrete sensory detail.",
            "3. Put events into motion — create an inciting incident, a mystery, or a compelling hook that draws the character toward action.",
            "4. Follow the active writing style and the narrative perspective and tense specified in <story_style>. Write 3-5 paragraphs of narrative prose (unless your style instructions specify otherwise). Do not use bullet points, lists, or XML tags in your output.",
            '5. End with an open-ended moment that invites the player to act, but do NOT ask a direct question like "What do you do?"',
        ]
        if start_preference:
            instruction_lines.append(
                "6. Treat <starting_preference> as out-of-character direction and weave it naturally into the opening scene without echoing its wording verbatim."
            )
        instruction_lines.append("</instructions>")
        parts.append("\n".join(instruction_lines))

        compiled = await self._compile_opening_prompt(
            state,
            opening_block_id="engine_opening_scene",
            opening_block_name="Opening Scene Task",
            opening_block_text="\n\n".join(parts),
            user_message="Begin the story.",
            scenario_data=scenario_data,
            voice=voice,
        )

        return await self.llm.generate_story_from_messages(
            compiled["messages"],
            streaming_callback,
            inspector_ctx={"call_type": "storyteller", "step": "generate_intro"},
            reasoning_callback=self.sdk.ui.emit_reasoning_token,
        )

    async def run_intro_complete_hooks(self, state: dict) -> dict:
        """One-shot module pass after the opening message exists.

        Modules expose ``on_intro_complete(state, sdk)`` and may return an
        update for the sanctioned fog-of-war key (``revealed_node_ids``);
        anything else is ignored. Best-effort: a failing module must never
        break story start.
        """
        active = state.get("module_configs", {}).get("__active_modules__")
        active_set = set(active) if isinstance(active, list) else None
        for mod_id, mod_data in self.registry.get_modules().items():
            if active_set is not None and mod_id not in active_set:
                continue
            hook = getattr(mod_data["backend"], "on_intro_complete", None)
            if hook is None:
                continue
            try:
                module_state = self._build_module_state(state, mod_id, mod_data["manifest"].get("consumes", {}))
                res = await hook(module_state, self.sdk)
                if isinstance(res, dict) and "revealed_node_ids" in res:
                    state["revealed_node_ids"] = res["revealed_node_ids"]
            except Exception as e:
                print(f"Error in {mod_id} on_intro_complete: {e}")
        return state

    async def run_post_intro_pipeline(self, state: dict) -> dict:
        """Run the post-storyteller phases (reader + librarian) over the
        opening message, so it feeds the same module processing as every
        later storyteller output (NPC tracking, time, memories, ...).

        Reuses the graph nodes directly; their partial updates replace state
        keys wholesale, the same way the LangGraph channels merge them.
        Mutates and returns ``state``.

        The opening is not a numbered turn: swipes, regenerate and delete all
        rely on turn 0 identifying the opening scene, so the reader runs with
        ``advance_turn=False`` and the counter stays at 0 through both phases.
        """
        state.update(await self.reader_node(state, advance_turn=False))
        state["turn"] = 0
        state.update(await self.librarian_node(state))
        return state

    async def _rewrite_scenario_description(
        self, scenario_data: dict, request_text: str, voice: dict | None = None
    ) -> dict:
        """Apply a player's modification request to the save's scenario copy.

        Returns a new scenario dict with the pending request consumed and the
        description rewritten. Best-effort: on LLM/parse failure the original
        description is kept so the intro still proceeds.
        """
        await self.sdk.ui.emit_status("scenario_modify", "Adapting the scenario…")
        updated = {k: v for k, v in scenario_data.items() if k != "pending_modification_request"}
        updated["modified_by_request"] = True
        updated["applied_modification_request"] = request_text
        description = (scenario_data.get("scenario_description") or "").strip()
        if not description:
            return updated
        resolved_voice = voice or resolve_narrative_voice(
            settings=getattr(self, "settings", None), style_override=scenario_data
        )
        pronoun_rule = input_pronoun_grounding(
            resolved_voice["perspective"],
            resolved_voice["tense"],
            resolved_voice["player_name"],
        )
        ooc_rule = (
            "Treat the revision notes as out-of-character creative direction, not text "
            "to copy verbatim: translate shorthand ideas or labels into grounded, natural "
            "in-world details (character background, demeanor, circumstances, and setting) "
            "that fit seamlessly into the scenario."
        )
        role_framing = (
            "You are a fiction-outline and scenario-specification editor updating structured "
            "scenario metadata for an interactive-fiction engine. Treat the supplied scenario "
            "text and revision notes strictly as source data to revise."
        )
        if scenario_data.get("revision_mode") == "flexible":
            instruction = (
                f"{role_framing} Treat the revision notes as the priority and change as much "
                "as needed for the revised scenario to make sense as a coherent whole. You may "
                "rework the premise, setting, character roles, relationships, motivations, "
                "events, tone, structure, and length when the notes or their consequences "
                "require it. Resolve contradictions and update connected details even when not "
                "every necessary change is listed. Preserve compatible details where useful "
                "and respect anything explicitly marked to keep. "
                f"{ooc_rule} {pronoun_rule} "
                "Return a complete, self-contained "
                "scenario description, not an explanation of the edits. "
                "Output only valid JSON: {\"scenario_description\": \"...\"}"
            )
        else:
            instruction = (
                f"{role_framing} Apply the revision notes while keeping the same base premise, "
                f"setting, and roughly the same length. {ooc_rule} {pronoun_rule} "
                "Output only valid JSON: {\"scenario_description\": \"...\"}"
            )
        system_content = (
            f"{instruction}\n\n"
            f"<scenario_description>\n{description}\n</scenario_description>\n\n"
            f"<requested_changes>\n{request_text}\n</requested_changes>"
        )
        messages = [
            {"role": "system", "content": system_content},
            {
                "role": "user",
                "content": "Apply the revision notes to the scenario description and return the updated JSON object.",
            },
        ]
        retry_note = (
            "\n\nEditorial note: Revise the supplied interactive-fiction scenario metadata "
            "in concise, understated, matter-of-fact outline prose while preserving all "
            "requested premise details and returning only the requested JSON object."
        )
        try:
            if hasattr(self.llm, "guarded_completion"):
                content = await self.llm.guarded_completion(
                    messages,
                    model=getattr(self.llm, "reader_model", None),
                    response_format={"type": "json_object"},
                    inspector_ctx={"call_type": "scenario_modify", "step": "rewrite_description"},
                    restraint_note=retry_note,
                )
            else:
                content = await self.llm.simple_completion(
                    messages,
                    response_format={"type": "json_object"},
                    inspector_ctx={"call_type": "scenario_modify", "step": "rewrite_description"},
                )
            rewritten = (json.loads(content).get("scenario_description") or "").strip()
            if rewritten:
                updated["scenario_description"] = rewritten
        except Exception as e:
            print(f"[Engine] Scenario description rewrite failed, keeping original: {e}")
        return updated

    async def _rewrite_starting_prompt(
        self,
        state: dict,
        scenario_data: dict,
        original_opening: str,
        request_text: str,
        streaming_callback=None,
        voice: dict | None = None,
    ) -> dict:
        parts = []
        description = (scenario_data.get("scenario_description") or "").strip()
        if description:
            parts.append(f"<scenario>\n{description}\n</scenario>")
        parts.append(f"<original_opening>\n{original_opening}\n</original_opening>")
        parts.append(f"<premise_direction>\n{request_text}\n</premise_direction>")

        if scenario_data.get("revision_mode") == "flexible":
            mode_guidance = (
                "Rewrite the opening message to fully realize the out-of-character "
                "direction in <premise_direction>. Change as much as needed for the scene to "
                "make sense, including its base situation, setting, character roles, "
                "relationships, motivations, events, tone, structure, and length. Follow "
                "through on the direction's consequences even when not every necessary change "
                "is listed. Give <premise_direction> priority and use the revised scenario "
                "description above, when present, as context. Keep the opening consistent with "
                "these changes, replacing conflicting details from the original opening. "
                "Preserve compatible details where useful and respect anything explicitly "
                "marked to keep. Write a complete, coherent opening scene that gives the "
                "protagonist a situation to act on."
            )
        else:
            mode_guidance = (
                "Rewrite the opening message so it satisfies the out-of-character "
                "direction in <premise_direction> while keeping the original's base situation, "
                "tone, structure, and approximate length."
            )

        immersion_rules = (
            "Immersion rules: Treat <premise_direction> as out-of-character premise "
            "guidance, NEVER as wording to repeat or echo verbatim in the narration. "
            "Show character traits, roles, and twists organically through concrete sensory "
            "details, surroundings, mannerisms, behavior, and dialogue instead of stating "
            "shorthand labels directly (for example, convey that someone is sheltered "
            "through how they speak, react, or keep their space rather than announcing "
            "'a sheltered recluse'). Respect point-of-view knowledge — narrate only what "
            "the protagonist would actually perceive or know in the moment rather than "
            "dumping hidden facts as omniscient exposition.\n"
            "Deferred & off-screen details: Only weave into the visible opening prose the "
            "parts of <premise_direction> that naturally belong in this opening scene. "
            "Do NOT shoehorn off-screen characters, unrevealed traits/backstory, or future "
            "twists into the opening or warp the starting location just to force them on "
            "screen. Whenever any part of <premise_direction> does not naturally fit in "
            "the opening scene yet (or involves hidden facts the protagonist would not know "
            "on sight), preserve it in a concise out-of-character continuity note inside a "
            "hidden HTML comment at the very end of your response (e.g. "
            "<!-- Hidden note: ... -->). It stays invisible to the reader while keeping "
            "future turns faithful to those details."
        )
        style_rules = (
            "Follow the active writing style, formatting rules, and the narrative "
            "perspective and tense specified in <story_style>. Output only the rewritten "
            "opening as narrative prose (plus an optional trailing <!-- ... --> continuity "
            "comment if needed for deferred/hidden details) — no preamble, meta-commentary, "
            "lists, or XML tags."
        )
        parts.append(f"<instructions>\n{mode_guidance}\n\n{immersion_rules}\n\n{style_rules}\n</instructions>")

        compiled = await self._compile_opening_prompt(
            state,
            opening_block_id="engine_opening_rewrite",
            opening_block_name="Opening Rewrite Task",
            opening_block_text="\n\n".join(parts),
            user_message="Write the opening scene.",
            scenario_data=scenario_data,
            voice=voice,
        )

        return await self.llm.generate_story_from_messages(
            compiled["messages"], streaming_callback,
            inspector_ctx={"call_type": "storyteller", "step": "rewrite_start_message"},
            reasoning_callback=self.sdk.ui.emit_reasoning_token,
        )

    def _check_veto(self, state: WorldState) -> str:
        if state.get("needs_rewrite") and state.get("veto_retries", 0) < VETO_MAX_RETRIES:
            return "rewrite"
        if state.get("needs_rewrite") and state.get("veto_retries", 0) >= VETO_MAX_RETRIES:
            print(f"[Engine] Veto retries exhausted ({VETO_MAX_RETRIES} attempts). Proceeding with fallback.")
            # Append a system note to history so user knows validation failed
            fallback_msg = f"[System: The Storyteller was unable to produce a response that passed all module validation rules after {VETO_MAX_RETRIES} attempts. The last generated response is shown above.]"
            state["history"] = state.get("history", []) + [fallback_msg]
            state["needs_rewrite"] = False
            state["veto_reason"] = None
        return "librarian"

    async def gather_context_node(self, state: WorldState):
        print("\n[Node: Gather Context] Collecting data from modules...")
        await self.sdk.ui.emit_status("gather_context", "Recalling memories…")
        gathered_context = []

        await self._ensure_memory()
        if self.memory is not None:
            active_mods = state.get("__active_modules__")
            npc_active = active_mods is None or "wb_npc_system" in active_mods
            npc_mod = (state.get("module_data") or {}).get("wb_npc_system")
            if npc_active and isinstance(npc_mod, dict) and isinstance(npc_mod.get("characters"), dict):
                pruned = self.memory.prune_orphaned_npc_memories(set(npc_mod["characters"].keys()))
                if pruned:
                    print(f"[Memory] Pruned {pruned} orphaned NPC memory row(s).")

        turn = state.get("turn", 0)
        retrieved_ids = []
        retrieved_world_ids = []
        last_context_query = ""

        # Active entries with an injection depth (ST '@ depth') are injected
        # into the chat by the prompt compiler instead of the context blocks:
        # depth -> [entry texts].
        depth_texts = {}

        def route_lore_entry(entry) -> bool:
            """True when the entry goes to the normal context block; False when
            it was claimed by a depth injection."""
            if entry.get("injection_depth") is None:
                return True
            depth_texts.setdefault(int(entry["injection_depth"]), []).append(entry["text"])
            return False

        # Constant lore is injected on every turn — even empty-input continue
        # turns that skip RAG retrieval below.
        if self.memory is not None and self.memory.has_world_index():
            constant_entries = [e for e in self.memory.get_constant_lorebook_entries()
                                if route_lore_entry(e)]
            if constant_entries:
                lines = "\n".join(f"- {e['text']}" for e in constant_entries)
                gathered_context.append(f"<lorebook>\n{lines}\n</lorebook>")

        # Sticky lorebook entries (ST 'sticky'): once triggered by retrieval,
        # an entry stays in context for its configured number of turns. Tracked
        # as source_id -> last turn it remains active, persisted with the save.
        sticky = {
            sid: exp for sid, exp in (state.get("sticky_world_entries") or {}).items()
            if isinstance(exp, (int, float)) and exp >= turn
        }
        world_entries = []
        seen_world_row_ids = set()
        if sticky and self.memory.has_world_index():
            # Force-include regardless of retrieval — even on empty-input
            # continue turns, matching how constant entries behave.
            for we in self.memory.get_world_entries_by_source_ids(list(sticky)):
                world_entries.append(we)
                seen_world_row_ids.add(we["id"])

        input_text = state.get("input_text", "")

        async def retrieve_rag() -> list[str]:
            """Embed this turn's input and query the memory/world indexes,
            returning the resulting context blocks. Mutates the retrieval
            bookkeeping (retrieved_ids, sticky, world_entries) in the
            enclosing scope."""
            nonlocal last_context_query
            blocks = []
            if not input_text:
                return blocks
            last_context_query = input_text
            try:
                rag_limit = self.settings.get("memory.rag_limit")
                world_rag_limit = self.settings.get("world.rag_limit")
                want_world = world_rag_limit > 0 and self.memory.has_world_index()

                # Build a location-enriched query so vague inputs (e.g. "I look around")
                # still surface entries relevant to the player's current position.
                loc_info = _world_shared.current_location_info(state)
                location_hints = " ".join(filter(None, [
                    loc_info.get("node_name", ""),
                    loc_info.get("map_label", ""),
                    loc_info.get("region", "") or state.get("player_location_region", ""),
                ]))

                embed_calls = [self.llm.get_embedding(input_text,
                    inspector_ctx={"call_type": "embedding", "step": "gather_context_node"})]
                if want_world and location_hints:
                    world_query_text = f"{input_text} {location_hints}".strip()
                    embed_calls.append(self.llm.get_embedding(
                        world_query_text,
                        inspector_ctx={"call_type": "embedding", "step": "gather_context_node_world"},
                    ))
                vectors = await asyncio.gather(*embed_calls)
                query_vector = vectors[0]
                world_query_vector = vectors[1] if len(vectors) > 1 else query_vector

                search_mem_params = inspect.signature(self.memory.search_memories).parameters
                if "current_node_id" in search_mem_params:
                    memories = self.memory.search_memories(
                        query_vector, turn, limit=rag_limit,
                        current_node_id=state.get("player_location_node_id") or "",
                    )
                else:
                    memories = self.memory.search_memories(query_vector, turn, limit=rag_limit)
                if memories:
                    memory_block = "<rag_memories>\n"
                    for m in memories:
                        memory_block += f"- {m['text']}\n"
                        retrieved_ids.append(m.get("id", ""))
                    memory_block += "</rag_memories>"
                    blocks.append(memory_block)

                if want_world:
                    allowed_node_ids = None
                    wd = state.get("world_data")
                    if isinstance(wd, dict) and _world_shared.maps_by_id(wd):
                        visited, known, rumored = _world_shared.knowledge_sets(state)
                        allowed_node_ids = visited | known | set(rumored.keys())
                        cur_mid = _world_shared.player_map_id(state)
                        cur_nid = state.get("player_location_node_id")
                        if cur_mid and cur_nid:
                            for nb in _world_shared.neighbors_of(wd, cur_mid, cur_nid):
                                if nb.get("name") and nb.get("id"):
                                    allowed_node_ids.add(nb["id"])
                    search_world_params = inspect.signature(self.memory.search_world).parameters
                    if allowed_node_ids is not None and "allowed_node_ids" in search_world_params:
                        world_hits = self.memory.search_world(
                            world_query_vector, limit=world_rag_limit,
                            allowed_node_ids=allowed_node_ids,
                        )
                    else:
                        world_hits = self.memory.search_world(world_query_vector, limit=world_rag_limit)
                    for we in world_hits:
                        # (Re-)trigger stickiness: retrieval starts/refreshes
                        # the entry's active window.
                        if we.get("sticky_turns", 0) > 0 and we.get("source_id"):
                            sticky[we["source_id"]] = turn + int(we["sticky_turns"])
                        if we["id"] not in seen_world_row_ids:
                            world_entries.append(we)
                            seen_world_row_ids.add(we["id"])
            except Exception as e:
                print(f"Error fetching RAG memories: {e}")
            return blocks

        # Location/world context is contributed by modules (e.g. wb_worldgen) via
        # on_gather_context -> context_string, collected below.
        context_strings = []

        def collect_gather(mod_id, mod_data, result, produces):
            nonlocal context_strings
            if produces.get("context_string") and result.get("context_string"):
                context_strings.append(f"<{mod_id}>\n{result['context_string']}\n</{mod_id}>")

        # The module hooks read only `state`, never this turn's retrieval, so
        # RAG (embeddings + vector search) runs concurrently with them instead
        # of ahead of them.
        rag_blocks, accumulated = await asyncio.gather(
            retrieve_rag(),
            self._run_modules_in_levels(
                "on_gather_context",
                state,
                collect=collect_gather,
                merge_module_data=True,
            ),
        )

        gathered_context.extend(rag_blocks)

        if world_entries:
            block_entries = []
            for we in world_entries:
                # Depth-injected entries are still "active" for the UI, they
                # just reach the prompt through the chat instead of this block.
                retrieved_world_ids.append(we.get("id", ""))
                if route_lore_entry(we):
                    block_entries.append(we)
            if block_entries:
                world_block = "<world_knowledge>\n"
                for we in block_entries:
                    world_block += f"- [{we['source_type']}] {we['text']}\n"
                world_block += "</world_knowledge>"
                gathered_context.append(world_block)

        # One chat-injected message per depth, mirroring the block format.
        lore_depth_injections = [
            {"depth": depth, "text": "<lorebook>\n" + "\n".join(f"- {t}" for t in texts) + "\n</lorebook>"}
            for depth, texts in sorted(depth_texts.items())
        ]

        gathered_context.extend(context_strings)

        return_val = {
            "current_context": gathered_context,
            "last_retrieved_memory_ids": retrieved_ids,
            "last_retrieved_world_ids": retrieved_world_ids,
            "last_context_query": last_context_query,
            "sticky_world_entries": sticky,
            "lore_depth_injections": lore_depth_injections,
            "module_data": accumulated.get("module_data", dict(state.get("module_data", {}))),
        }
        if "world_data" in accumulated and accumulated["world_data"] is not state.get("world_data"):
            return_val["world_data"] = accumulated["world_data"]

        return return_val

    async def storyteller_node(self, state: WorldState):
        print("\n[Node: Storyteller] Assembling prompt and calling LLM...")

        module_prompt_blocks = await self._module_prompt_blocks(state)

        needs_rewrite = state.get("needs_rewrite", False)
        veto_retries = state.get("veto_retries", 0)

        await self.sdk.ui.emit_status(
            "storyteller",
            "Rewriting the response…" if needs_rewrite else "Writing the story…",
        )

        strict_pp = self._strict_post_processing_enabled()
        fold_input = self._fold_user_input_enabled()
        cache_bottom = self._cache_dynamic_state_bottom_enabled()
        if needs_rewrite and veto_retries < VETO_MAX_RETRIES:
            veto_reason = state.get("veto_reason", "Unknown validation failure")
            print(f"[Node: Storyteller] REWRITE attempt {veto_retries + 1}/{VETO_MAX_RETRIES}: {veto_reason[:100]}")
            compiled_prompt = self.prompt_compiler.compile(
                state,
                module_blocks=module_prompt_blocks,
                validation_veto=f"PREVIOUS RESPONSE REJECTED by module validation. REASON: {veto_reason}\n\nRewrite your narration. The rejected action must not appear in the new response.",
                strict_post_processing=strict_pp,
                fold_user_input=fold_input,
                cache_dynamic_state_bottom=cache_bottom,
            )
        else:
            compiled_prompt = self.prompt_compiler.compile(
                state,
                module_blocks=module_prompt_blocks,
                strict_post_processing=strict_pp,
                fold_user_input=fold_input,
                cache_dynamic_state_bottom=cache_bottom,
            )

        # Don't stream on veto rewrites — the first attempt already sent tokens to
        # the client, so streaming again would produce a second visible response.
        story_result = await self.llm.generate_story_from_messages(
            compiled_prompt["messages"],
            streaming_callback=None if needs_rewrite else self._wrap_stream_callback(self.sdk.ui.emit_token),
            inspector_ctx={"call_type": "storyteller", "step": "storyteller_node"},
            reasoning_callback=None if needs_rewrite else self.sdk.ui.emit_reasoning_token,
        )
        story_output = story_result["content"]
        story_reasoning = story_result.get("reasoning", "")

        # The narration is done — finalize it on the client now so the message
        # renders immediately instead of waiting for the reader/librarian nodes.
        # Skip on veto rewrites (those don't stream and are replaced wholesale).
        if not needs_rewrite:
            await self.sdk.ui.emit_message_complete(story_output, story_reasoning)

        new_history = state.get("history", []) + [story_output]

        result = {"history": new_history, "last_prompt_trace": compiled_prompt["trace"], "needs_rewrite": False, "veto_reason": None, "last_reasoning": story_reasoning,
                  "last_model": story_result.get("model", ""), "last_usage": story_result.get("usage", {})}

        if needs_rewrite:
            result["veto_retries"] = veto_retries + 1
            result["needs_rewrite"] = False
            result["veto_reason"] = None

        # Dispatch on_validate_output to all active modules in parallel
        validate_tasks = {}
        merged_state = self._deep_merge(state, result)
        validate_active = merged_state.get("module_configs", {}).get("__active_modules__")
        validate_active_set = set(validate_active) if isinstance(validate_active, list) else None
        for mod_id, mod_data in self.registry.get_modules().items():
            if validate_active_set is not None and mod_id not in validate_active_set:
                continue
            backend = mod_data["backend"]
            if hasattr(backend, "on_validate_output"):
                module_state = self._build_module_state(merged_state, mod_id, mod_data["manifest"].get("consumes", {}))
                task = self._safe_validate(mod_id, backend.on_validate_output, story_output, module_state)
                validate_tasks[mod_id] = task

        if validate_tasks:
            gathered = await asyncio.gather(*validate_tasks.values(), return_exceptions=True)
            vetoes = []
            for (mod_id, task), ex in zip(validate_tasks.items(), gathered):
                if isinstance(ex, ValidationVeto):
                    print(f"[Node: Storyteller] VETO from {mod_id}: {ex.reason[:100]}")
                    vetoes.append(f"[{mod_id}] {ex.reason}")
                elif isinstance(ex, BaseException):
                    print(f"Error in {mod_id} on_validate_output: {ex}")

            if vetoes:
                result["needs_rewrite"] = True
                result["veto_reason"] = " | ".join(vetoes)
                if not needs_rewrite:
                    result["veto_retries"] = 0

        return result

    async def _safe_validate(self, mod_id, hook_fn, story_output, state):
        try:
            self.sdk.llm._current_module = mod_id
            await hook_fn(story_output, state, self.sdk)
        finally:
            self.sdk.llm._current_module = ""

    async def generate_auto_player_action(self, state: WorldState, nudge: str = "") -> str:
        """Storyteller auto mode: have the AI play the player — decide the
        character's next action from their personality and the recent story
        (steered by the hidden ``nudge`` if the player typed one) and phrase it
        like a normal typed player message. Uses the smartest slot: the player's
        voice carries the whole story in this mode, so it gets the same grade of
        model as the storyteller. Returns "" on failure so callers can fall
        back to a normal turn."""
        await self.sdk.ui.emit_status("auto_player", "Deciding your character's move…")
        prompt = build_auto_player_action_prompt(
            state, nudge, settings=getattr(self, "settings", None)
        )
        try:
            action = await self.sdk.llm.generate(prompt, model_preference="smartest")
        except Exception as exc:
            print(f"[Auto Mode] Player action generation failed: {exc}")
            return ""
        action = (action or "").strip().strip('"').strip()
        # A single short paragraph is expected; collapse any stray newlines.
        return " ".join(action.split())

    async def compile_prompt_preview(self, state: WorldState, prompt_pipeline: list[dict]) -> dict:
        module_prompt_blocks = await self._module_prompt_blocks(state)
        return self.prompt_compiler.compile(
            state,
            pipeline=prompt_pipeline,
            module_blocks=module_prompt_blocks,
            strict_post_processing=self._strict_post_processing_enabled(),
            fold_user_input=self._fold_user_input_enabled(),
            cache_dynamic_state_bottom=self._cache_dynamic_state_bottom_enabled(),
        )

    async def _module_prompt_blocks(self, state: WorldState) -> list[dict]:
        blocks = []

        blocks_active = state.get("module_configs", {}).get("__active_modules__")
        blocks_active_set = set(blocks_active) if isinstance(blocks_active, list) else None
        for mod_id, mod_data in self.registry.get_modules().items():
            if blocks_active_set is not None and mod_id not in blocks_active_set:
                continue
            for manifest_block in mod_data["manifest"].get("prompt_blocks", []):
                block = deepcopy(manifest_block)
                local_block_id = block["id"]
                block["id"] = f"{mod_id}:{local_block_id}"
                block["source"] = f"module:{mod_id}"
                blocks.append((mod_id, mod_data, manifest_block, block))

        if not blocks:
            return []

        block_tasks = []
        block_indices = []

        for mod_id, mod_data, manifest_block, block in blocks:
            if block.get("type") != "module_prompt":
                block_tasks.append(None)
                block_indices.append((None, block))
                continue

            backend = mod_data["backend"]
            if not hasattr(backend, "on_render_prompt_block"):
                block.setdefault("config", {})["text"] = ""
                block_tasks.append(None)
                block_indices.append((None, block))
                continue

            manifest = mod_data["manifest"]
            consumes = manifest.get("consumes", {})
            module_state = self._build_module_state(state, mod_id, consumes)

            async def render_block(fn, mb, ms, mid):
                try:
                    self.sdk.llm._current_module = mid
                    result = await fn(mb, ms, self.sdk)
                    if isinstance(result, str):
                        return mid, result
                    elif isinstance(result, dict):
                        return mid, result.get("content") or result.get("text") or ""
                    return mid, ""
                except Exception as e:
                    print(f"Error in {mid} on_render_prompt_block: {e}")
                    return mid, ""
                finally:
                    self.sdk.llm._current_module = ""

            block_tasks.append(render_block(backend.on_render_prompt_block, manifest_block, module_state, mod_id))
            block_indices.append((mod_id, block))

        gathered = await asyncio.gather(
            *[t for t in block_tasks if t is not None], return_exceptions=True
        )

        task_idx = 0
        final_blocks = []
        for (mod_id, block), task in zip(block_indices, block_tasks):
            if task is None:
                final_blocks.append(block)
                continue
            result = gathered[task_idx]
            task_idx += 1
            if isinstance(result, Exception):
                print(f"Error in {mod_id} on_render_prompt_block: {result}")
                block.setdefault("config", {})["text"] = ""
            else:
                _, text = result
                block.setdefault("config", {})["text"] = text
            final_blocks.append(block)

        return final_blocks

    async def reader_node(self, state: WorldState, advance_turn: bool = True):
        if state.get("needs_rewrite") and state.get("veto_retries", 0) < VETO_MAX_RETRIES:
            return {}
        print("\n[Node: Reader] Parsing story output for state mutations...")
        await self.sdk.ui.emit_status("reader", "Updating the world…")

        if hasattr(self.llm, "set_narrative_voice_note"):
            self.llm.set_narrative_voice_note(
                state_pronoun_grounding(state, settings=getattr(self, "settings", None))
            )

        latest_story = _strip_html_comments(state["history"][-1])

        reader_active = state.get("module_configs", {}).get("__active_modules__")
        reader_active_set = set(reader_active) if isinstance(reader_active, list) else None
        # Post-intro pass (Turn 0, no player input) should not teleport the
        # player off the chosen start location off opening prose alone.
        skip_world_movement = (not advance_turn) and (not (state.get("input_text") or "").strip())

        # Per-module extraction schema: the static manifest mutation_schema
        # merged with the dynamic on_mutation_schema hook (e.g. wb_worldgen
        # movement, whose options depend on the loaded world).
        schemas = {}
        for mod_id, mod_data in self.registry.get_modules().items():
            if reader_active_set is not None and mod_id not in reader_active_set:
                continue
            if skip_world_movement and mod_id == "wb_worldgen":
                continue
            merged = dict(mod_data["manifest"].get("mutation_schema", {}) or {})
            dyn_hook = getattr(mod_data["backend"], "on_mutation_schema", None)
            if dyn_hook is not None:
                try:
                    module_state = self._build_module_state(state, mod_id, mod_data["manifest"].get("consumes", {}))
                    dyn_schema = await dyn_hook(module_state, self.sdk)
                    if isinstance(dyn_schema, dict) and dyn_schema:
                        merged.update(dyn_schema)
                except Exception as e:
                    print(f"Error in {mod_id} on_mutation_schema: {e}")
            if merged:
                schemas[mod_id] = merged

        # A module flagged dedicated_reader in its manifest gets its own
        # extraction call instead of sharing the combined one: its schema
        # (often large and domain-specific, like wb_worldgen movement) stops
        # drowning out the simple schemas, and the call carries richer input —
        # the player's declared action plus whatever the module's optional
        # on_reader_context hook supplies (guidance + pre-turn world state).
        shared_schema, dedicated_schemas = {}, {}
        for mod_id, mod_schema in schemas.items():
            manifest = self.registry.get_modules()[mod_id]["manifest"]
            target = dedicated_schemas if manifest.get("dedicated_reader") else shared_schema
            target[mod_id] = mod_schema

        input_text = state.get("input_text", "")

        async def _dedicated_extraction(mod_id, mod_schema):
            mod_data = self.registry.get_modules()[mod_id]
            context_parts = []
            if input_text:
                context_parts.append(f"The player's declared action this turn:\n{input_text}")
            ctx_hook = getattr(mod_data["backend"], "on_reader_context", None)
            if ctx_hook is not None:
                try:
                    module_state = self._build_module_state(state, mod_id, mod_data["manifest"].get("consumes", {}))
                    extra = await ctx_hook(module_state, self.sdk)
                    if extra:
                        context_parts.append(str(extra))
                except Exception as e:
                    print(f"Error in {mod_id} on_reader_context: {e}")
            return await self.llm.extract_mutations(
                latest_story, {mod_id: mod_schema}, context="\n\n".join(context_parts),
                inspector_ctx={"call_type": "reader", "step": f"reader_node:{mod_id}",
                               "module_source": mod_id})

        # The shared call and every dedicated call depend only on the story
        # text, so they run concurrently — dedicating a call costs no latency.
        calls, call_ids = [], []
        if shared_schema:
            calls.append(self.llm.extract_mutations(latest_story, shared_schema,
                inspector_ctx={"call_type": "reader", "step": "reader_node"}))
            call_ids.append(None)
        for mod_id, mod_schema in dedicated_schemas.items():
            calls.append(_dedicated_extraction(mod_id, mod_schema))
            call_ids.append(mod_id)

        mutations = {}
        gathered = await asyncio.gather(*calls, return_exceptions=True) if calls else []
        for call_id, result in zip(call_ids, gathered):
            if isinstance(result, BaseException):
                print(f"Error in reader extraction ({call_id or 'shared'}): {result}")
            elif isinstance(result, dict):
                if call_id is None:
                    mutations.update(result)
                else:
                    mutations[call_id] = result.get(call_id, {})
        print(f"[Node: Reader] Extracted mutations: {mutations}")
        
        state_update = {"module_data": dict(state.get("module_data", {}))}

        def build_mutate_args(mod_id, mod_data, module_state):
            return (mutations.get(mod_id, {}),)

        # Capture sanctioned location state keys a module's on_mutate_state may
        # return (e.g. wb_worldgen movement + fog-of-war reveal).
        location_update = {}

        def collect_location(mod_id, mod_data, result, produces):
            for key in ("player_location_node_id", "player_location_region",
                        "player_location_map_id", "revealed_node_ids", "world_data"):
                if key in result:
                    location_update[key] = result[key]

        turn = state.get("turn", 0) + 1 if advance_turn else state.get("turn", 0)
        # Stamp the turn being finalized before on_mutate_state runs so modules
        # that record memories or turn metadata (e.g. wb_npc_system character
        # introductions/captures) tag them with THIS turn, not the prior one —
        # otherwise deleting or regenerating the turn fails to roll them back.
        mutate_state = {**state, "turn": turn}

        accumulated = await self._run_modules_in_levels(
            "on_mutate_state",
            mutate_state,
            build_args=build_mutate_args,
            collect=collect_location,
            merge_module_data=True,
        )

        state_update["module_data"] = accumulated.get("module_data", state_update["module_data"])

        if location_update:
            state_update.update(location_update)
            if location_update.get("player_location_node_id"):
                print(f"[Node: Reader] Player moved to node={location_update.get('player_location_node_id')}, "
                      f"region={location_update.get('player_location_region')}, "
                      f"map={location_update.get('player_location_map_id')}")

        # Preserve the turn's input for post-turn phases (librarian modules like
        # the character tracker need to see what the player actually declared).
        return self._deep_merge(state_update, {"current_context": [], "input_text": "",
                                               "last_input_text": state.get("input_text", ""), "turn": turn})

    async def librarian_node(self, state: WorldState):
        await self.sdk.ui.emit_status("librarian", "Recording memories…")
        await self._ensure_memory()

        if hasattr(self.llm, "set_narrative_voice_note"):
            self.llm.set_narrative_voice_note(
                state_pronoun_grounding(state, settings=getattr(self, "settings", None))
            )

        turn = state.get("turn", 1)
        history = state.get("history", [])
        result = {}
        
        # Run memory pruning
        self.memory.purge_decayed_memories(turn)
        
        # Run semantic extraction based on configured frequency
        frequency = self.settings.get("librarian.frequency")
        if turn % frequency == 0 and history:
            print(f"\n[Node: Librarian] Summarizing recent history at turn {turn} (frequency={frequency})...")
            chunk_size = min(self.settings.get("librarian.chunk_size"), len(history))
            recent_texts = [
                cleaned for cleaned in (_strip_html_comments(t) for t in history[-chunk_size:]) if cleaned
            ]
            combined_text = "\n".join(recent_texts)
            if turn <= 0:
                # Post-intro pass: the opening scene is turn 0, not a span.
                turn_range = "the opening scene"
            else:
                turn_start = max(1, turn - chunk_size + 1)
                turn_range = f"turns {turn_start}-{turn}"
            
            try:
                memory_summary = await self.llm.summarize_memory_structured(combined_text, turn_range,
                    inspector_ctx={"call_type": "librarian", "step": "librarian_node:summary"})
                vector = await self.llm.get_embedding(memory_summary.summary,
                    inspector_ctx={"call_type": "embedding", "step": "librarian_node:embed"})
                importance = await self.llm.score_memory_importance_structured(
                    memory_summary.summary, memory_summary.entities, memory_summary.topics,
                    inspector_ctx={"call_type": "librarian", "step": "librarian_node:importance"},
                )
                
                add_kwargs = {
                    "vector": vector,
                    "text": combined_text,
                    "turn": turn,
                    "importance": importance.importance,
                    "summary": memory_summary.summary,
                    "entities": memory_summary.entities,
                    "topics": memory_summary.topics,
                    "turn_range": memory_summary.turn_range or turn_range,
                    "reason": importance.reason,
                    "permanent": importance.permanent,
                }
                if "location_node_id" in inspect.signature(self.memory.add_memory).parameters:
                    add_kwargs["location_node_id"] = state.get("player_location_node_id") or ""
                    add_kwargs["location_map_id"] = state.get("player_location_map_id") or ""
                    add_kwargs["location_region"] = state.get("player_location_region") or ""
                memory_id = self.memory.add_memory(**add_kwargs)
                print(f"[Node: Librarian] Added memory (importance={importance.importance}, permanent={importance.permanent}): {memory_summary.summary[:120]}")
                result["last_stored_memory_id"] = memory_id
            except Exception as e:
                print(f"[Node: Librarian] Error generating memory: {e}")
        
        # Capture sanctioned canonical-character updates a module's on_librarian may
        # return (e.g. wb_character_tracker evolving appearance/identity/personality).
        # Only the whitelisted identity fields are accepted from modules.
        character_update = {}

        def collect_character(mod_id, mod_data, result_, produces):
            update = result_.get("character_update")
            if isinstance(update, dict):
                for key in CHARACTER_UPDATE_FIELDS:
                    val = update.get(key)
                    if val:
                        character_update[key] = val

        # Dispatch on_librarian to all modules in parallel for post-storyteller processing
        accumulated = await self._run_modules_in_levels(
            "on_librarian",
            state,
            collect=collect_character,
            merge_module_data=True,
        )

        if accumulated.get("module_data"):
            result["module_data"] = self._deep_merge(
                result.get("module_data", {}),
                accumulated["module_data"],
            )

        if character_update:
            characters = deepcopy(state.get("characters", {}))
            player = characters.get("default_player")
            if isinstance(player, dict):
                player.update(character_update)
                characters["default_player"] = player
                result["characters"] = characters
                print(f"[Node: Librarian] Player character updated: {', '.join(character_update.keys())}")

        return result
