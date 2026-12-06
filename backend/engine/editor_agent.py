"""Unified stateful Editor Agent for Worldbox authoring surfaces.

Supports four surfaces:
- ``scenario``: Scenario editor (ScenarioManager.jsx)
- ``new_story``: Create New Story screen (SaveSelectScreen.jsx)
- ``story_settings``: Existing save Story Settings modal (SaveSelectScreen.jsx)
- ``character``: Character Creator / Editor (CharacterCreator.jsx)

All edits apply to an in-memory copy of the caller's unsaved draft; nothing is
written to disk by the agent. Uses ``llm.storyteller_model`` via
``llm.guarded_completion`` (anti-over-censorship without fallback failover).
"""

from __future__ import annotations

import copy
import inspect
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from backend.engine.llm import (
    LLMRefusalError,
    _split_think,
    normalize_alternating_messages,
)
from backend.engine.narrative_voice import (
    input_pronoun_grounding,
    narration_voice_directive,
    normalize_perspective,
    normalize_tense,
    perspective_short_label,
    resolve_narrative_voice,
    tense_short_label,
)
from backend.engine.session import resolve_scenario_module_instructions, sanitize_module_instructions

VALID_SURFACES = ("scenario", "new_story", "story_settings", "character")
MAX_TOOL_STEPS = 6

STAT_NAMES = ("power", "agility", "vitality", "intelligence", "spirit", "charm")
STAT_LABELS = {
    "power": "Stat: Power",
    "agility": "Stat: Agility",
    "vitality": "Stat: Vitality",
    "intelligence": "Stat: Intelligence",
    "spirit": "Stat: Spirit",
    "charm": "Stat: Charm",
}
SKILL_TYPES = ("active", "passive", "curse")

TOP_FIELD_META: dict[str, tuple[str, str]] = {
    "name": ("Name", "scalar"),
    "display_name": ("Story Name", "scalar"),
    "scenario_description": ("Scenario Description", "multiline"),
    "starting_prompt": ("Starting Prompt", "multiline"),
    "perspective": ("Perspective", "scalar"),
    "tense": ("Tense", "scalar"),
    "themes": ("Themes", "scalar"),
    "tags": ("Tags", "scalar"),
    "pacing": ("Pacing", "scalar"),
    "skip_skill_categories": ("Skip Skill Categories", "scalar"),
    "disable_skill_progression": ("Disable Skill Ratings & Evolution", "scalar"),
    "skill_points_per_level": ("Skill Points per Level", "scalar"),
    "active_modules": ("Active Modules", "list"),
    "linked_lorebooks": ("Linked Lorebooks", "list"),
    "scenario_id": ("Selected Scenario", "scalar"),
    "scenario_revision_mode": ("Scenario Revision Mode", "scalar"),
    "scenario_modification_request": ("Scenario Change Request", "multiline"),
    "plot_likes": ("Plot Likes", "scalar"),
    "plot_dislikes": ("Plot Dislikes", "scalar"),
    "character_id": ("Selected Character", "scalar"),
    "gender": ("Gender", "scalar"),
    "race": ("Race", "scalar"),
    "short_appearance": ("Short Appearance", "multiline"),
    "full_appearance": ("Full Appearance", "multiline"),
    "concept": ("Character Concept", "multiline"),
    "backstory": ("Backstory", "multiline"),
    "enabled_modules": ("Enabled Modules", "list"),
}

_DSML_INVOKE_RE = re.compile(
    r"<[|｜]DSML[|｜]\s*invoke\s+name=[\"']([^\"']+)[\"'][^>]*>([\s\S]*?)</[|｜]DSML[|｜]\s*invoke>"
)
_DSML_PARAM_RE = re.compile(
    r"<[|｜]DSML[|｜]\s*parameter\s+name=[\"']([^\"']+)[\"']"
    r"(?:\s+string=[\"'](true|false)[\"'])?[^>]*>([\s\S]*?)</[|｜]DSML[|｜]\s*parameter>"
)


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    mutating: bool
    handler: Callable[..., Any]


def extract_json_payload(raw_text: str) -> Any:
    """Parse JSON from raw LLM output, tolerating markdown code fences or prose framing."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty response when JSON was expected.")

    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fenced:
        candidate = fenced.group(1).strip()
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    first_obj = text.find("{")
    last_obj = text.rfind("}")
    if first_obj != -1 and last_obj > first_obj:
        return json.loads(text[first_obj : last_obj + 1])

    first_arr = text.find("[")
    last_arr = text.rfind("]")
    if first_arr != -1 and last_arr > first_arr:
        return json.loads(text[first_arr : last_arr + 1])

    raise ValueError(f"Could not parse JSON from response: {text[:200]}")


def parse_dsml_tool_calls(raw_text: str) -> dict[str, Any] | None:
    """Parse DeepSeek native DSML tool markup into normalized step dict."""
    if "DSML" not in (raw_text or ""):
        return None
    invokes = list(_DSML_INVOKE_RE.finditer(raw_text))
    if not invokes:
        return None
    calls: list[dict[str, Any]] = []
    for inv in invokes:
        fn_name = inv.group(1).strip()
        body = inv.group(2)
        args: dict[str, Any] = {}
        for pm in _DSML_PARAM_RE.finditer(body):
            p_name = pm.group(1).strip()
            str_flag = (pm.group(2) or "").lower()
            raw_val = pm.group(3).strip()
            if str_flag == "false" or (
                not str_flag
                and (
                    re.fullmatch(r"-?\d+(?:\.\d+)?", raw_val)
                    or raw_val in ("true", "false", "null")
                    or raw_val.startswith(("[", "{"))
                )
            ):
                try:
                    args[p_name] = json.loads(raw_val)
                except Exception:
                    args[p_name] = raw_val
            else:
                args[p_name] = raw_val
        if fn_name:
            calls.append({"name": fn_name, "args": args})
    if not calls:
        return None
    return {"tool_calls": calls, "reply": "", "quick_replies": []}


def salvage_truncated_tool_calls(raw_text: str) -> dict[str, Any] | None:
    """Recover complete tool_calls entries if a JSON step was cut off mid-stream."""
    tc_match = re.search(r'"tool_calls"\s*:\s*\[', raw_text or "")
    if not tc_match:
        return None
    pos = tc_match.end()
    decoder = json.JSONDecoder()
    calls: list[dict[str, Any]] = []
    n = len(raw_text)
    while pos < n:
        while pos < n and raw_text[pos] in " \t\r\n,":
            pos += 1
        if pos >= n or raw_text[pos] == "]" or raw_text[pos] != "{":
            break
        try:
            obj, next_pos = decoder.raw_decode(raw_text, pos)
            if isinstance(obj, dict) and (obj.get("name") or obj.get("tool") or obj.get("function")):
                calls.append(obj)
            pos = next_pos
        except Exception:
            break
    if not calls:
        return None
    return {"tool_calls": calls, "reply": "", "quick_replies": []}


def _looks_like_leaked_protocol(text: str) -> bool:
    stripped = (text or "").lstrip()
    if stripped.startswith(("{", "[")):
        return True
    return any(
        marker in text
        for marker in ('"tool_calls"', '"step_intent"', "DSML", "<｜DSML", "<|DSML")
    )


def _normalize_tool_calls_list(raw_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_calls, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("tool") or item.get("function") or "").strip()
        args = item.get("args")
        if args is None:
            args = item.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        if not isinstance(args, dict):
            args = {}
        if name:
            out.append({"name": name, "args": args})
    return out


def parse_agent_step(raw_text: str) -> dict[str, Any]:
    """Parse one agent completion into {tool_calls, reply, quick_replies}."""
    cleaned, _ = _split_think(raw_text or "", "")
    cleaned = cleaned.strip()
    if not cleaned:
        return {"tool_calls": [], "reply": "", "quick_replies": []}

    dsml = parse_dsml_tool_calls(cleaned)
    if dsml is not None:
        return dsml

    parsed: Any = None
    try:
        parsed = extract_json_payload(cleaned)
    except Exception:
        salvaged = salvage_truncated_tool_calls(cleaned)
        if salvaged is not None:
            return salvaged
        if _looks_like_leaked_protocol(cleaned):
            raise ValueError("Agent returned malformed JSON or protocol markup.")
        return {"tool_calls": [], "reply": cleaned, "quick_replies": []}

    if not isinstance(parsed, dict):
        raise ValueError("Agent JSON response must be an object.")

    tool_calls = _normalize_tool_calls_list(parsed.get("tool_calls"))
    reply = str(parsed.get("reply") or "").strip()
    if _looks_like_leaked_protocol(reply):
        reply = ""
    raw_chips = parsed.get("quick_replies")
    quick_replies = (
        [str(c).strip() for c in raw_chips if str(c).strip()][:4]
        if isinstance(raw_chips, list)
        else []
    )
    return {
        "tool_calls": tool_calls,
        "reply": reply,
        "quick_replies": quick_replies,
    }


def _format_scalar(val: Any) -> str:
    if val is None or val == "":
        return "(unset)"
    if isinstance(val, bool):
        return "On" if val else "Off"
    if isinstance(val, list):
        return ", ".join(str(x) for x in val) if val else "(none)"
    return str(val)


def _format_skill_summary(skill: dict[str, Any] | None) -> str:
    if not isinstance(skill, dict):
        return "(none)"
    stype = skill.get("type", "active")
    rating = skill.get("rating", 1)
    desc = str(skill.get("description") or "").strip()
    triggers = [str(w).strip() for w in (skill.get("trigger_words") or []) if str(w).strip()]
    lines = [f"[{stype}, rating {rating}/10]"]
    if desc:
        lines.append(desc)
    if triggers:
        lines.append(f"Triggers: {', '.join(triggers)}")
    return "\n".join(lines)


def compute_draft_changes(
    surface: str,
    before_draft: dict[str, Any],
    after_draft: dict[str, Any],
    slot_labels: dict[tuple[str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Compute a normalized list of before/after changes between two drafts."""
    changes: list[dict[str, Any]] = []
    slot_labels = slot_labels or {}

    if surface == "scenario":
        top_keys = (
            "name",
            "scenario_description",
            "starting_prompt",
            "perspective",
            "tense",
            "themes",
            "tags",
            "pacing",
            "skip_skill_categories",
            "disable_skill_progression",
            "skill_points_per_level",
            "active_modules",
            "linked_lorebooks",
        )
    elif surface == "new_story":
        top_keys = (
            "name",
            "scenario_id",
            "scenario_revision_mode",
            "scenario_modification_request",
            "perspective",
            "tense",
            "active_modules",
            "plot_likes",
            "plot_dislikes",
            "character_id",
        )
    elif surface == "story_settings":
        top_keys = (
            "display_name",
            "perspective",
            "tense",
            "themes",
            "tags",
            "pacing",
            "active_modules",
        )
    else:  # character
        top_keys = (
            "name",
            "gender",
            "race",
            "short_appearance",
            "full_appearance",
            "concept",
            "backstory",
            "enabled_modules",
        )

    for key in top_keys:
        b_val = before_draft.get(key)
        a_val = after_draft.get(key)
        if b_val != a_val:
            label, kind = TOP_FIELD_META.get(key, (key, "scalar"))
            changes.append({
                "key": key,
                "label": label,
                "kind": kind,
                "before": copy.deepcopy(b_val),
                "after": copy.deepcopy(a_val),
                "before_display": _format_scalar(b_val),
                "after_display": _format_scalar(a_val),
            })

    if surface in ("scenario", "new_story", "story_settings"):
        b_instr = sanitize_module_instructions(before_draft.get("module_instructions"))
        a_instr = sanitize_module_instructions(after_draft.get("module_instructions"))
        mod_ids = sorted(set(b_instr.keys()) | set(a_instr.keys()))
        for mod_id in mod_ids:
            b_slots = b_instr.get(mod_id) or {}
            a_slots = a_instr.get(mod_id) or {}
            for slot_id in sorted(set(b_slots.keys()) | set(a_slots.keys())):
                b_txt = str(b_slots.get(slot_id) or "")
                a_txt = str(a_slots.get(slot_id) or "")
                if b_txt != a_txt:
                    label = slot_labels.get((mod_id, slot_id), f"{mod_id}: {slot_id}")
                    changes.append({
                        "key": f"module_instructions.{mod_id}.{slot_id}",
                        "label": label,
                        "kind": "multiline",
                        "before": b_txt,
                        "after": a_txt,
                        "before_display": b_txt or "(default)",
                        "after_display": a_txt or "(default)",
                    })

    if surface == "character":
        b_rpg = (before_draft.get("module_data") or {}).get("wb_core_rpg") or {}
        a_rpg = (after_draft.get("module_data") or {}).get("wb_core_rpg") or {}

        b_stats = b_rpg.get("stats") or {}
        a_stats = a_rpg.get("stats") or {}
        all_stat_keys = list(STAT_NAMES) + [
            k for k in sorted(set(b_stats.keys()) | set(a_stats.keys())) if k not in STAT_NAMES
        ]
        for stat in all_stat_keys:
            b_val = b_stats.get(stat)
            a_val = a_stats.get(stat)
            if b_val != a_val:
                changes.append({
                    "key": f"stats.{stat}",
                    "label": STAT_LABELS.get(stat, f"Stat: {stat.title()}"),
                    "kind": "scalar",
                    "before": b_val,
                    "after": a_val,
                    "before_display": str(b_val) if b_val is not None else "(unset)",
                    "after_display": str(a_val) if a_val is not None else "(unset)",
                })

        b_skills = b_rpg.get("skills") or {}
        a_skills = a_rpg.get("skills") or {}
        for sid in sorted(set(b_skills.keys()) | set(a_skills.keys())):
            b_sk = b_skills.get(sid)
            a_sk = a_skills.get(sid)
            if b_sk != a_sk:
                changes.append({
                    "key": f"skills.{sid}",
                    "label": f"Skill: {sid}",
                    "kind": "skill",
                    "before": copy.deepcopy(b_sk),
                    "after": copy.deepcopy(a_sk),
                    "before_display": _format_skill_summary(b_sk),
                    "after_display": _format_skill_summary(a_sk),
                })

    return changes


def _normalize_initial_draft(surface: str, raw_draft: dict[str, Any] | None) -> dict[str, Any]:
    d = copy.deepcopy(raw_draft) if isinstance(raw_draft, dict) else {}
    if surface == "scenario":
        d.setdefault("name", "")
        d.setdefault("scenario_description", "")
        d.setdefault("starting_prompt", "")
        d["perspective"] = normalize_perspective(d.get("perspective"), allow_empty=True)
        d["tense"] = normalize_tense(d.get("tense"), allow_empty=True)
        d.setdefault("themes", "")
        d.setdefault("tags", "")
        d.setdefault("pacing", "")
        d["skip_skill_categories"] = bool(d.get("skip_skill_categories") or False)
        d["disable_skill_progression"] = bool(d.get("disable_skill_progression") or False)
        spp = d.get("skill_points_per_level")
        d["skill_points_per_level"] = spp if isinstance(spp, int) and not isinstance(spp, bool) else None
        if not isinstance(d.get("active_modules"), list):
            d["active_modules"] = None
        d["module_instructions"] = sanitize_module_instructions(d.get("module_instructions"))
        d["linked_lorebooks"] = list(d.get("linked_lorebooks") or [])
        return d

    if surface == "new_story":
        d.setdefault("name", "")
        d["active_modules"] = list(d.get("active_modules") or [])
        d.setdefault("story_source", None)
        d.setdefault("scenario_id", None)
        mode = d.get("scenario_revision_mode")
        d["scenario_revision_mode"] = mode if mode in ("strict", "flexible") else "strict"
        d.setdefault("scenario_modification_request", "")
        d["perspective"] = normalize_perspective(d.get("perspective"), allow_empty=True)
        d["tense"] = normalize_tense(d.get("tense"), allow_empty=True)
        d["module_instructions"] = sanitize_module_instructions(d.get("module_instructions"))
        d.setdefault("plot_likes", "")
        d.setdefault("plot_dislikes", "")
        d.setdefault("character_id", None)
        return d

    if surface == "story_settings":
        d.setdefault("display_name", "")
        d["perspective"] = normalize_perspective(d.get("perspective"), allow_empty=True)
        d["tense"] = normalize_tense(d.get("tense"), allow_empty=True)
        d.setdefault("themes", "")
        d.setdefault("tags", "")
        d.setdefault("pacing", "")
        d["active_modules"] = list(d.get("active_modules") or [])
        d["module_instructions"] = sanitize_module_instructions(d.get("module_instructions"))
        return d

    if surface == "character":
        d.setdefault("name", "")
        d.setdefault("gender", "")
        d.setdefault("race", "")
        d.setdefault("short_appearance", "")
        d.setdefault("full_appearance", "")
        d.setdefault("concept", "")
        d.setdefault("backstory", "")
        d["enabled_modules"] = list(d.get("enabled_modules") or [])
        d["module_context"] = dict(d.get("module_context") or {})
        d["module_data"] = copy.deepcopy(d.get("module_data") or {})
        return d

    raise ValueError(f"Unsupported editor agent surface: {surface!r}")


def _loaded_modules_catalog(registry: Any) -> list[dict[str, Any]]:
    modules_map = registry.get_modules() if registry else {}
    out: list[dict[str, Any]] = []
    for mod_id, mod_data in modules_map.items():
        manifest = mod_data.get("manifest") or {}
        backend = mod_data.get("backend")
        getter = getattr(backend, "get_instruction_slots", None)
        slots = getter() if callable(getter) else []
        if not isinstance(slots, list):
            slots = []
        out.append({
            "id": mod_id,
            "name": manifest.get("name") or mod_id,
            "description": manifest.get("description") or "",
            "has_instruction_slots": bool(slots),
            "has_character_creation": bool(manifest.get("character_creation")),
            "character_context": bool(manifest.get("character_context")),
            "slots": [dict(s) for s in slots if isinstance(s, dict) and s.get("id")],
        })
    return out


def _read_save_chat_messages(session_manager: Any, save_id: str) -> list[dict[str, Any]]:
    if session_manager.active_save_id == save_id:
        msgs = session_manager.state.get("chat_messages")
        if isinstance(msgs, list) and msgs:
            return msgs
        hist = session_manager.state.get("history")
        if isinstance(hist, list):
            return hist
    msgs = session_manager.save_manager.read_core_json(save_id, "chat_messages.json", None)
    if isinstance(msgs, list) and msgs:
        return msgs
    hist = session_manager.save_manager.read_core_json(save_id, "chat_history.json", [])
    return hist if isinstance(hist, list) else []


def _read_save_player_character(session_manager: Any, save_id: str) -> dict[str, Any]:
    if session_manager.active_save_id == save_id:
        player = (session_manager.state.get("characters") or {}).get("default_player")
        if isinstance(player, dict):
            return copy.deepcopy(player)

    save_dir = session_manager.save_manager.saves_dir / save_id
    char_path = save_dir / "Characters" / "default_player.json"
    if char_path.exists():
        try:
            return json.loads(char_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass

    wbx_path = session_manager.save_manager.saves_dir / f"{save_id}.wbx"
    if wbx_path.exists():
        import zipfile
        try:
            with zipfile.ZipFile(wbx_path, "r") as zf:
                match = next(
                    (n for n in zf.namelist() if n.replace("\\", "/") == "Characters/default_player.json"),
                    None,
                )
                if match:
                    return json.loads(zf.read(match).decode("utf-8"))
        except (OSError, zipfile.BadZipFile, json.JSONDecodeError):
            pass
    return {}


def _build_instruction_slots_context(
    catalog: list[dict[str, Any]],
    enabled_ids: list[str],
    current_overrides: dict[str, dict[str, str]],
    scenario_defaults: dict[str, dict[str, str]] | None,
    locked_modules: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], str]]:
    enabled_set = set(enabled_ids)
    slot_labels: dict[tuple[str, str], str] = {}
    summary: list[dict[str, Any]] = []
    locked_modules = locked_modules or {}

    for mod in catalog:
        mod_id = mod["id"]
        mod_name = mod["name"]
        for slot in mod["slots"]:
            slot_labels[(mod_id, slot["id"])] = f"{mod_name} — {slot.get('label') or slot['id']}"

        if mod_id not in enabled_set or not mod["slots"]:
            continue

        mod_overrides = current_overrides.get(mod_id) or {}
        mod_scen_defaults = (scenario_defaults or {}).get(mod_id) or {}
        slot_entries = []
        for slot in mod["slots"]:
            sid = slot["id"]
            entry: dict[str, Any] = {
                "slot_id": sid,
                "label": slot.get("label") or sid,
                "description": slot.get("description") or "",
                "default_instruction": slot.get("default") or "",
                "current_override": mod_overrides.get(sid) or "",
            }
            if mod_scen_defaults.get(sid):
                entry["scenario_default"] = mod_scen_defaults[sid]
            slot_entries.append(entry)

        summary.append({
            "mod_id": mod_id,
            "mod_name": mod_name,
            "locked_by_hardcore": mod_id in locked_modules,
            "slots": slot_entries,
        })

    return summary, slot_labels


def _tool_schemas_for_prompt(tools: list[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters,
            "mutating": t.mutating,
        }
        for t in tools
    ]


def _build_surface_context_and_tools(
    *,
    surface: str,
    working_draft: dict[str, Any],
    working_meta: dict[str, Any],
    registry: Any,
    scenario_store: Any,
    lorebook_store: Any,
    character_builder: Any,
    session_manager: Any,
    backend_settings: Any,
    llm: Any,
    get_locked_modules: Callable[[str], dict[str, str]] | None,
) -> tuple[dict[str, Any], list[ToolSpec], dict[tuple[str, str], str]]:
    catalog = _loaded_modules_catalog(registry)
    catalog_by_id = {m["id"]: m for m in catalog}
    all_mod_ids = [m["id"] for m in catalog]

    tools: list[ToolSpec] = []
    if llm is not None and callable(getattr(llm, "search_available", None)) and llm.search_available():
        async def _tool_web_search(query: str, max_results: int = 5) -> dict[str, Any]:
            q = (query or "").strip()
            if not q:
                return {"error": "A non-empty search query is required."}
            n = max(1, min(10, int(max_results or 5)))
            res = await llm.web_search(q, max_results=n)
            return {
                "answer": res.get("answer", ""),
                "sources": res.get("sources", []),
            }

        tools.append(ToolSpec(
            name="web_search",
            description="Search the web for genre references, mythologies, terminology, or worldbuilding inspiration.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer"},
                },
                "required": ["query"],
            },
            mutating=False,
            handler=_tool_web_search,
        ))

    locked_modules: dict[str, str] = {}
    if surface == "story_settings":
        save_id = str(working_meta.get("save_id") or "").strip()
        if not save_id:
            raise ValueError("meta.save_id is required for story_settings surface.")
        session_manager._validate_save_id(save_id)
        # Validate save exists upfront via saves_dir check
        saves_dir = session_manager.save_manager.saves_dir
        if not (saves_dir / save_id).exists() and not (saves_dir / f"{save_id}.wbx").exists():
            raise FileNotFoundError(f"Save '{save_id}' not found.")
        if callable(get_locked_modules):
            locked_modules = dict(get_locked_modules(save_id) or {})

    # Common module / instruction tools for scenario, new_story, story_settings
    def _add_instruction_and_module_tools() -> None:
        def _find_slot(mod_id: str, slot_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
            mod = catalog_by_id.get(mod_id)
            if mod is None:
                return None, None, f"Unknown module '{mod_id}'."
            slot = next((s for s in mod["slots"] if s["id"] == slot_id), None)
            if slot is None:
                return mod, None, f"Module '{mod_id}' has no instruction slot '{slot_id}'."
            return mod, slot, None

        def _get_default(mod_id: str, slot_id: str) -> dict[str, Any]:
            mod, slot, err = _find_slot(mod_id, slot_id)
            if err:
                return {"error": err}
            cur = (working_draft.get("module_instructions") or {}).get(mod_id, {}).get(slot_id, "")
            scen_defs = working_meta.get("scenario_defaults") or working_meta.get("scenario_instruction_defaults") or {}
            scen_def = (scen_defs.get(mod_id) or {}).get(slot_id, "")
            return {
                "mod_id": mod_id,
                "mod_name": mod["name"],
                "slot_id": slot_id,
                "label": slot.get("label") or slot_id,
                "description": slot.get("description") or "",
                "default": slot.get("default") or "",
                "scenario_default": scen_def,
                "current_override": cur,
                "locked_by_hardcore": mod_id in locked_modules,
            }

        def _set_instruction(mod_id: str, slot_id: str, text: str) -> dict[str, Any]:
            mod, slot, err = _find_slot(mod_id, slot_id)
            if err:
                return {"error": err}
            if mod_id in locked_modules:
                return {"error": f"{locked_modules[mod_id]} instructions are locked by Hardcore Mode."}
            clean = str(text or "").strip()
            instr = working_draft.setdefault("module_instructions", {})
            mod_map = instr.setdefault(mod_id, {})
            if clean:
                mod_map[slot_id] = clean
            else:
                mod_map.pop(slot_id, None)
                if not mod_map:
                    instr.pop(mod_id, None)
            working_draft["module_instructions"] = sanitize_module_instructions(instr)
            return {
                "updated": True,
                "mod_id": mod_id,
                "slot_id": slot_id,
                "label": slot.get("label") or slot_id,
                "is_custom": bool(clean),
                "text": clean,
            }

        def _reset_instruction(mod_id: str, slot_id: str, to_scenario_default: bool = False) -> dict[str, Any]:
            mod, slot, err = _find_slot(mod_id, slot_id)
            if err:
                return {"error": err}
            if mod_id in locked_modules:
                return {"error": f"{locked_modules[mod_id]} instructions are locked by Hardcore Mode."}
            scen_defs = working_meta.get("scenario_defaults") or working_meta.get("scenario_instruction_defaults") or {}
            scen_def = str((scen_defs.get(mod_id) or {}).get(slot_id) or "").strip()
            instr = working_draft.setdefault("module_instructions", {})
            mod_map = instr.setdefault(mod_id, {})
            if to_scenario_default and scen_def:
                mod_map[slot_id] = scen_def
                restored_to = "scenario_default"
            else:
                mod_map.pop(slot_id, None)
                if not mod_map:
                    instr.pop(mod_id, None)
                restored_to = "built_in_default"
            working_draft["module_instructions"] = sanitize_module_instructions(instr)
            return {
                "reset": True,
                "mod_id": mod_id,
                "slot_id": slot_id,
                "restored_to": restored_to,
            }

        def _set_active_modules(module_ids: list[str]) -> dict[str, Any]:
            if not isinstance(module_ids, list):
                return {"error": "module_ids must be a list of module id strings."}
            unknown = [m for m in module_ids if m not in catalog_by_id]
            if unknown:
                return {"error": f"Unknown module id(s): {', '.join(unknown)}"}
            deduped = list(dict.fromkeys(str(m) for m in module_ids))
            working_draft["active_modules"] = deduped
            return {"active_modules": deduped}

        tools.extend([
            ToolSpec(
                name="get_module_instruction_default",
                description="Read a module instruction slot's full built-in default directive, description, and current override.",
                parameters={
                    "type": "object",
                    "properties": {"mod_id": {"type": "string"}, "slot_id": {"type": "string"}},
                    "required": ["mod_id", "slot_id"],
                },
                mutating=False,
                handler=_get_default,
            ),
            ToolSpec(
                name="set_module_instruction",
                description="Set or update a module instruction slot override (pass empty string to clear back to default). Respects Hardcore locks.",
                parameters={
                    "type": "object",
                    "properties": {
                        "mod_id": {"type": "string"},
                        "slot_id": {"type": "string"},
                        "text": {"type": "string"},
                    },
                    "required": ["mod_id", "slot_id", "text"],
                },
                mutating=True,
                handler=_set_instruction,
            ),
            ToolSpec(
                name="reset_module_instruction",
                description="Reset a module instruction slot to the built-in default (or scenario default when available and to_scenario_default=true).",
                parameters={
                    "type": "object",
                    "properties": {
                        "mod_id": {"type": "string"},
                        "slot_id": {"type": "string"},
                        "to_scenario_default": {"type": "boolean"},
                    },
                    "required": ["mod_id", "slot_id"],
                },
                mutating=True,
                handler=_reset_instruction,
            ),
            ToolSpec(
                name="set_active_modules",
                description="Set which modules are active on this draft by exact module id list.",
                parameters={
                    "type": "object",
                    "properties": {"module_ids": {"type": "array", "items": {"type": "string"}}},
                    "required": ["module_ids"],
                },
                mutating=True,
                handler=_set_active_modules,
            ),
        ])

    context_payload: dict[str, Any] = {}
    slot_labels: dict[tuple[str, str], str] = {}

    if surface == "scenario":
        _add_instruction_and_module_tools()
        enabled_ids = (
            working_draft["active_modules"]
            if isinstance(working_draft.get("active_modules"), list)
            else all_mod_ids
        )
        slots_ctx, slot_labels = _build_instruction_slots_context(
            catalog, enabled_ids, working_draft.get("module_instructions") or {}, None
        )
        all_books = lorebook_store.list_lorebooks() if lorebook_store else []
        linked_set = set(working_draft.get("linked_lorebooks") or [])
        lorebooks_meta = [
            {**b, "linked": b.get("id") in linked_set} for b in all_books
        ]
        context_payload = {
            "surface": "scenario",
            "draft": working_draft,
            "available_modules": [
                {"id": m["id"], "name": m["name"], "description": m["description"], "enabled": m["id"] in enabled_ids}
                for m in catalog
            ],
            "module_instruction_slots": slots_ctx,
            "lorebooks": lorebooks_meta,
        }

        def _update_scenario_fields(fields: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(fields, dict):
                return {"error": "fields must be an object."}
            allowed = {
                "name",
                "scenario_description",
                "starting_prompt",
                "perspective",
                "tense",
                "themes",
                "tags",
                "pacing",
                "skip_skill_categories",
                "disable_skill_progression",
                "skill_points_per_level",
            }
            unknown = [k for k in fields if k not in allowed]
            if unknown:
                return {"error": f"Unknown scenario field(s): {', '.join(unknown)}. Allowed: {sorted(allowed)}"}
            updated_keys = []
            for k, v in fields.items():
                if k == "name":
                    nm = str(v or "").strip()
                    if not nm:
                        return {"error": "Scenario name cannot be empty."}
                    working_draft["name"] = nm
                elif k == "perspective":
                    raw_p = str(v or "").strip()
                    norm_p = normalize_perspective(raw_p, allow_empty=True)
                    if raw_p and not norm_p:
                        return {"error": f"Invalid perspective {v!r}. Use 'second_person', 'first_person', 'third_person', or ''."}
                    working_draft["perspective"] = norm_p
                elif k == "tense":
                    raw_t = str(v or "").strip()
                    norm_t = normalize_tense(raw_t, allow_empty=True)
                    if raw_t and not norm_t:
                        return {"error": f"Invalid tense {v!r}. Use 'present', 'past', or ''."}
                    working_draft["tense"] = norm_t
                elif k in ("skip_skill_categories", "disable_skill_progression"):
                    working_draft[k] = bool(v)
                elif k == "skill_points_per_level":
                    if v is None or v == "":
                        working_draft[k] = None
                    else:
                        try:
                            working_draft[k] = max(0, min(3, int(v)))
                        except (TypeError, ValueError):
                            return {"error": "skill_points_per_level must be null or an integer 0..3."}
                else:
                    working_draft[k] = "" if v is None else str(v)
                updated_keys.append(k)
            return {"updated": updated_keys}

        def _set_linked_lorebooks(lorebook_ids: list[str]) -> dict[str, Any]:
            if not isinstance(lorebook_ids, list):
                return {"error": "lorebook_ids must be a list."}
            valid_ids = {b["id"] for b in (lorebook_store.list_lorebooks() if lorebook_store else [])}
            unknown = [lid for lid in lorebook_ids if lid not in valid_ids]
            if unknown:
                return {"error": f"Unknown lorebook id(s): {', '.join(unknown)}"}
            deduped = list(dict.fromkeys(str(x) for x in lorebook_ids))
            working_draft["linked_lorebooks"] = deduped
            return {"linked_lorebooks": deduped}

        def _list_lorebooks() -> dict[str, Any]:
            books = lorebook_store.list_lorebooks() if lorebook_store else []
            return {"lorebooks": books, "linked_lorebooks": list(working_draft.get("linked_lorebooks") or [])}

        def _read_lorebook(lorebook_id: str) -> dict[str, Any]:
            try:
                return {"lorebook": lorebook_store.load_lorebook(lorebook_id)}
            except (FileNotFoundError, ValueError) as exc:
                return {"error": str(exc)}

        tools.extend([
            ToolSpec(
                name="update_scenario_fields",
                description="Update one or more scenario fields (name, scenario_description, starting_prompt, perspective, tense, themes, tags, pacing, skip_skill_categories, disable_skill_progression, skill_points_per_level).",
                parameters={
                    "type": "object",
                    "properties": {"fields": {"type": "object"}},
                    "required": ["fields"],
                },
                mutating=True,
                handler=_update_scenario_fields,
            ),
            ToolSpec(
                name="set_linked_lorebooks",
                description="Set which lorebooks are linked to this scenario by id list.",
                parameters={
                    "type": "object",
                    "properties": {"lorebook_ids": {"type": "array", "items": {"type": "string"}}},
                    "required": ["lorebook_ids"],
                },
                mutating=True,
                handler=_set_linked_lorebooks,
            ),
            ToolSpec(
                name="list_lorebooks",
                description="List all available lorebooks and their entry counts.",
                parameters={"type": "object", "properties": {}},
                mutating=False,
                handler=_list_lorebooks,
            ),
            ToolSpec(
                name="read_lorebook",
                description="Read a lorebook's full metadata and entries.",
                parameters={
                    "type": "object",
                    "properties": {"lorebook_id": {"type": "string"}},
                    "required": ["lorebook_id"],
                },
                mutating=False,
                handler=_read_lorebook,
            ),
        ])

    elif surface == "new_story":
        _add_instruction_and_module_tools()
        enabled_ids = list(working_draft.get("active_modules") or [])
        scen_defaults = working_meta.get("scenario_instruction_defaults")
        slots_ctx, slot_labels = _build_instruction_slots_context(
            catalog, enabled_ids, working_draft.get("module_instructions") or {}, scen_defaults
        )
        selected_scenario = None
        if working_draft.get("scenario_id") and scenario_store:
            try:
                selected_scenario = scenario_store.load_scenario(working_draft["scenario_id"])
            except (FileNotFoundError, ValueError):
                selected_scenario = None
        selected_char = None
        if working_draft.get("character_id") and character_builder:
            try:
                selected_char = character_builder.load_character(working_draft["character_id"])
            except FileNotFoundError:
                selected_char = None
        world_ctx = {}
        src = working_draft.get("story_source")
        if isinstance(src, dict) and src.get("type") == "world" and src.get("id") and character_builder:
            world_ctx = character_builder._gather_context({"world_id": src["id"]})

        context_payload = {
            "surface": "new_story",
            "draft": working_draft,
            "available_modules": [
                {"id": m["id"], "name": m["name"], "description": m["description"], "enabled": m["id"] in enabled_ids}
                for m in catalog
            ],
            "module_instruction_slots": slots_ctx,
            "selected_scenario": selected_scenario,
            "selected_world_context": world_ctx,
            "selected_character": selected_char,
            "available_scenarios": scenario_store.list_scenarios() if scenario_store else [],
            "available_characters": character_builder.list_characters() if character_builder else [],
        }

        def _update_new_story_fields(fields: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(fields, dict):
                return {"error": "fields must be an object."}
            allowed = {
                "name",
                "perspective",
                "tense",
                "scenario_revision_mode",
                "scenario_modification_request",
                "plot_likes",
                "plot_dislikes",
            }
            unknown = [k for k in fields if k not in allowed]
            if unknown:
                return {"error": f"Unknown new_story field(s): {', '.join(unknown)}. Allowed: {sorted(allowed)}"}
            updated_keys = []
            for k, v in fields.items():
                if k == "perspective":
                    raw_p = str(v or "").strip()
                    norm_p = normalize_perspective(raw_p, allow_empty=True)
                    if raw_p and not norm_p:
                        return {"error": f"Invalid perspective {v!r}. Use 'second_person', 'first_person', 'third_person', or ''."}
                    working_draft["perspective"] = norm_p
                elif k == "tense":
                    raw_t = str(v or "").strip()
                    norm_t = normalize_tense(raw_t, allow_empty=True)
                    if raw_t and not norm_t:
                        return {"error": f"Invalid tense {v!r}. Use 'present', 'past', or ''."}
                    working_draft["tense"] = norm_t
                elif k == "scenario_revision_mode":
                    if v not in ("strict", "flexible"):
                        return {"error": "scenario_revision_mode must be 'strict' or 'flexible'."}
                    working_draft[k] = v
                else:
                    working_draft[k] = "" if v is None else str(v)
                updated_keys.append(k)
            return {"updated": updated_keys}

        def _select_scenario(scenario_id: str | None = None, apply_defaults: bool = True) -> dict[str, Any]:
            if not scenario_id:
                working_draft["scenario_id"] = None
                working_draft["scenario_modification_request"] = ""
                if apply_defaults:
                    working_draft["active_modules"] = list(all_mod_ids)
                    working_draft["module_instructions"] = {}
                    working_draft["perspective"] = ""
                    working_draft["tense"] = ""
                    working_meta["scenario_instruction_defaults"] = None
                return {"scenario_id": None, "cleared": True}
            try:
                scen = scenario_store.load_scenario(str(scenario_id))
            except (FileNotFoundError, ValueError) as exc:
                return {"error": str(exc)}
            working_draft["scenario_id"] = scen["id"]
            if apply_defaults:
                if isinstance(scen.get("active_modules"), list):
                    working_draft["active_modules"] = list(scen["active_modules"])
                else:
                    working_draft["active_modules"] = list(all_mod_ids)
                instr = sanitize_module_instructions(scen.get("module_instructions"))
                working_draft["module_instructions"] = copy.deepcopy(instr)
                working_meta["scenario_instruction_defaults"] = copy.deepcopy(instr) if instr else None
                working_draft["perspective"] = normalize_perspective(scen.get("perspective"), allow_empty=True)
                working_draft["tense"] = normalize_tense(scen.get("tense"), allow_empty=True)
            return {
                "scenario_id": scen["id"],
                "name": scen.get("name"),
                "applied_defaults": bool(apply_defaults),
                "scenario": scen,
            }

        def _select_character(character_id: str | None = None) -> dict[str, Any]:
            if not character_id:
                working_draft["character_id"] = None
                return {"character_id": None}
            try:
                ch = character_builder.load_character(str(character_id))
            except FileNotFoundError as exc:
                return {"error": str(exc)}
            working_draft["character_id"] = ch["id"]
            return {"character_id": ch["id"], "name": ch.get("name"), "character": ch}

        def _read_scenario(scenario_id: str) -> dict[str, Any]:
            try:
                return {"scenario": scenario_store.load_scenario(scenario_id)}
            except (FileNotFoundError, ValueError) as exc:
                return {"error": str(exc)}

        def _read_character(character_id: str) -> dict[str, Any]:
            try:
                return {"character": character_builder.load_character(character_id)}
            except FileNotFoundError as exc:
                return {"error": str(exc)}

        tools.extend([
            ToolSpec(
                name="update_new_story_fields",
                description="Update new story setup fields (name, perspective, tense, scenario_revision_mode, scenario_modification_request, plot_likes, plot_dislikes).",
                parameters={
                    "type": "object",
                    "properties": {"fields": {"type": "object"}},
                    "required": ["fields"],
                },
                mutating=True,
                handler=_update_new_story_fields,
            ),
            ToolSpec(
                name="select_scenario",
                description="Select or clear (pass null) the starting scenario for this new story, optionally seeding its defaults.",
                parameters={
                    "type": "object",
                    "properties": {
                        "scenario_id": {"type": ["string", "null"]},
                        "apply_defaults": {"type": "boolean"},
                    },
                    "required": ["scenario_id"],
                },
                mutating=True,
                handler=_select_scenario,
            ),
            ToolSpec(
                name="select_character",
                description="Select or clear (pass null) the player character for this new story.",
                parameters={
                    "type": "object",
                    "properties": {"character_id": {"type": ["string", "null"]}},
                    "required": ["character_id"],
                },
                mutating=True,
                handler=_select_character,
            ),
            ToolSpec(
                name="read_scenario",
                description="Read a saved scenario's full record.",
                parameters={
                    "type": "object",
                    "properties": {"scenario_id": {"type": "string"}},
                    "required": ["scenario_id"],
                },
                mutating=False,
                handler=_read_scenario,
            ),
            ToolSpec(
                name="read_character",
                description="Read a saved character's full record.",
                parameters={
                    "type": "object",
                    "properties": {"character_id": {"type": "string"}},
                    "required": ["character_id"],
                },
                mutating=False,
                handler=_read_character,
            ),
        ])

    elif surface == "story_settings":
        save_id = str(working_meta.get("save_id") or "").strip()
        _add_instruction_and_module_tools()
        enabled_ids = list(working_draft.get("active_modules") or [])
        scen_copy = session_manager.save_manager.read_scenario_copy(save_id) or {}
        scen_defaults = working_meta.get("scenario_defaults")
        if scen_defaults is None:
            scen_defaults = resolve_scenario_module_instructions(scen_copy, scenario_store)
            working_meta["scenario_defaults"] = scen_defaults
        slots_ctx, slot_labels = _build_instruction_slots_context(
            catalog,
            enabled_ids,
            working_draft.get("module_instructions") or {},
            scen_defaults,
            locked_modules=locked_modules,
        )
        metadata = (
            session_manager.save_manager.read_core_json(save_id, "metadata.json", {}) or {}
        )
        world_ctx = {}
        world_id = metadata.get("world_id") or (
            session_manager.state.get("world_id") if session_manager.active_save_id == save_id else None
        )
        if world_id and character_builder:
            world_ctx = character_builder._gather_context({"world_id": world_id})
        player = _read_save_player_character(session_manager, save_id)

        context_payload = {
            "surface": "story_settings",
            "save_id": save_id,
            "draft": working_draft,
            "save_metadata": {
                "turn": metadata.get("turn", 0),
                "display_name": metadata.get("display_name") or save_id,
                "world_id": world_id,
            },
            "locked_modules": locked_modules,
            "available_modules": [
                {"id": m["id"], "name": m["name"], "description": m["description"], "enabled": m["id"] in enabled_ids}
                for m in catalog
            ],
            "module_instruction_slots": slots_ctx,
            "frozen_scenario_copy": scen_copy or None,
            "world_context": world_ctx,
            "player_character": player or None,
        }

        def _update_story_settings_fields(fields: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(fields, dict):
                return {"error": "fields must be an object."}
            allowed = {"display_name", "perspective", "tense", "themes", "tags", "pacing"}
            unknown = [k for k in fields if k not in allowed]
            if unknown:
                return {"error": f"Unknown story_settings field(s): {', '.join(unknown)}. Allowed: {sorted(allowed)}"}
            updated_keys = []
            for k, v in fields.items():
                if k == "display_name":
                    nm = str(v or "").strip()
                    if not nm:
                        return {"error": "Story display_name cannot be empty."}
                    working_draft["display_name"] = nm[:120]
                elif k == "perspective":
                    raw_p = str(v or "").strip()
                    norm_p = normalize_perspective(raw_p, allow_empty=True)
                    if raw_p and not norm_p:
                        return {"error": f"Invalid perspective {v!r}. Use 'second_person', 'first_person', 'third_person', or ''."}
                    working_draft["perspective"] = norm_p
                elif k == "tense":
                    raw_t = str(v or "").strip()
                    norm_t = normalize_tense(raw_t, allow_empty=True)
                    if raw_t and not norm_t:
                        return {"error": f"Invalid tense {v!r}. Use 'present', 'past', or ''."}
                    working_draft["tense"] = norm_t
                else:
                    working_draft[k] = "" if v is None else str(v)
                updated_keys.append(k)
            return {"updated": updated_keys}

        def _read_recent_story(count: int = 10) -> dict[str, Any]:
            n = max(1, min(50, int(count or 10)))
            msgs = _read_save_chat_messages(session_manager, save_id)
            tail = msgs[-n:]
            formatted = [
                {
                    "role": m.get("role", "assistant"),
                    "content": str(m.get("content") or ""),
                }
                for m in tail
                if isinstance(m, dict)
            ]
            return {"total_messages": len(msgs), "messages": formatted}

        def _read_story_scenario() -> dict[str, Any]:
            copy_data = session_manager.save_manager.read_scenario_copy(save_id) or {}
            return {"has_scenario": bool(copy_data), "scenario": copy_data}

        tools.extend([
            ToolSpec(
                name="update_story_settings_fields",
                description="Update an existing story's settings fields (display_name, perspective, tense, themes, tags, pacing).",
                parameters={
                    "type": "object",
                    "properties": {"fields": {"type": "object"}},
                    "required": ["fields"],
                },
                mutating=True,
                handler=_update_story_settings_fields,
            ),
            ToolSpec(
                name="read_recent_story",
                description="Read recent turns/messages from this story's transcript so advice or edits fit what has happened.",
                parameters={
                    "type": "object",
                    "properties": {"count": {"type": "integer"}},
                },
                mutating=False,
                handler=_read_recent_story,
            ),
            ToolSpec(
                name="read_story_scenario",
                description="Read the scenario copy frozen into this story at creation.",
                parameters={"type": "object", "properties": {}},
                mutating=False,
                handler=_read_story_scenario,
            ),
        ])

    elif surface == "character":
        char_modules = [
            m for m in catalog if m["has_character_creation"] or m["character_context"]
        ]
        char_mod_ids = {m["id"] for m in char_modules}
        world_ctx = (
            character_builder._gather_context(working_draft.get("module_context") or {})
            if character_builder
            else {}
        )
        scenarios_idx = scenario_store.list_scenarios() if scenario_store else []

        context_payload = {
            "surface": "character",
            "draft": working_draft,
            "available_character_modules": [
                {
                    "id": m["id"],
                    "name": m["name"],
                    "description": m["description"],
                    "enabled": m["id"] in (working_draft.get("enabled_modules") or []),
                }
                for m in char_modules
            ],
            "world_context": world_ctx,
            "available_scenarios": scenarios_idx,
            "rpg_rules": {
                "stat_names": list(STAT_NAMES),
                "stat_range": [1, 30],
                "base_stat": 10,
                "default_point_pool": 12,
                "hp_formula": "vitality * 7 + 2",
                "skill_types": list(SKILL_TYPES),
                "skill_rating_range": [1, 10],
                "appearance_rule": "full_appearance describes the physical body only (build, face, hair, eyes, skin, marks) — no clothing, attire, or gear; third person, refer by name when set.",
            },
        }

        def _list_scenarios() -> dict[str, Any]:
            return {"scenarios": scenario_store.list_scenarios() if scenario_store else []}

        def _read_scenario(scenario_id: str) -> dict[str, Any]:
            try:
                return {"scenario": scenario_store.load_scenario(scenario_id)}
            except (FileNotFoundError, ValueError) as exc:
                return {"error": str(exc)}

        def _update_character_fields(fields: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(fields, dict):
                return {"error": "fields must be an object."}
            allowed = {
                "name",
                "gender",
                "race",
                "short_appearance",
                "full_appearance",
                "concept",
                "backstory",
            }
            unknown = [k for k in fields if k not in allowed]
            if unknown:
                return {"error": f"Unknown character field(s): {', '.join(unknown)}. Allowed: {sorted(allowed)}"}
            updated_keys = []
            for k, v in fields.items():
                working_draft[k] = "" if v is None else str(v)
                updated_keys.append(k)
            if "backstory" in fields and (
                "wb_core_rpg" in (working_draft.get("enabled_modules") or [])
                or "wb_core_rpg" in (working_draft.get("module_data") or {})
            ):
                md = working_draft.setdefault("module_data", {})
                rpg = md.setdefault("wb_core_rpg", {})
                rpg["backstory"] = working_draft["backstory"]
            return {"updated": updated_keys}

        def _set_stats(stats: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(stats, dict) or not stats:
                return {"error": "stats must be a non-empty object mapping stat names to integers (1..30)."}
            unknown = [k for k in stats if k not in STAT_NAMES]
            if unknown:
                return {"error": f"Unknown stat(s): {', '.join(unknown)}. Valid: {', '.join(STAT_NAMES)}"}
            md = working_draft.setdefault("module_data", {})
            rpg = md.setdefault("wb_core_rpg", {})
            cur_stats = {s: int((rpg.get("stats") or {}).get(s, 10)) for s in STAT_NAMES}
            for k, raw_v in stats.items():
                if isinstance(raw_v, bool):
                    return {"error": f"Stat '{k}' must be an integer, not boolean."}
                try:
                    val = int(raw_v)
                except (TypeError, ValueError):
                    return {"error": f"Stat '{k}' value {raw_v!r} is not an integer."}
                cur_stats[k] = max(1, min(30, val))
            rpg["stats"] = cur_stats
            vit = cur_stats["vitality"]
            max_hp = vit * 7 + 2
            rpg["max_hp"] = max_hp
            rpg["hp"] = max_hp
            rpg.setdefault("level", 1)
            rpg.setdefault("xp", 0)
            rpg.setdefault("skills", {})
            total = sum(cur_stats.values())
            remaining = 12 - (total - 60)
            out: dict[str, Any] = {
                "stats": cur_stats,
                "max_hp": max_hp,
                "points_remaining": remaining,
            }
            if remaining < 0:
                out["note"] = f"Total exceeds the standard 12-point pool by {-remaining} point(s); kept as requested."
            return out

        def _upsert_skill(
            skill_id: str,
            type: str = "active",
            rating: int = 5,
            description: str = "",
            trigger_words: list[str] | None = None,
        ) -> dict[str, Any]:
            clean_id = re.sub(r"\s+", "_", str(skill_id or "").strip().lower())
            if not clean_id:
                return {"error": "skill_id is required."}
            stype = str(type or "active").strip().lower()
            if stype not in SKILL_TYPES:
                return {"error": f"Invalid skill type {type!r}. Use 'active', 'passive', or 'curse'."}
            try:
                r_int = max(1, min(10, int(rating)))
            except (TypeError, ValueError):
                return {"error": f"Skill rating {rating!r} must be an integer 1..10."}
            triggers = [
                str(w).strip().lower()
                for w in (trigger_words or [])
                if str(w).strip()
            ]
            md = working_draft.setdefault("module_data", {})
            rpg = md.setdefault("wb_core_rpg", {})
            skills = rpg.setdefault("skills", {})
            skill_obj = {
                "type": stype,
                "rating": r_int,
                "description": str(description or "").strip() or f"Proficiency in {clean_id.replace('_', ' ')}",
                "trigger_words": triggers,
            }
            skills[clean_id] = skill_obj
            return {"skill_id": clean_id, "skill": skill_obj}

        def _remove_skill(skill_id: str) -> dict[str, Any]:
            skills = ((working_draft.get("module_data") or {}).get("wb_core_rpg") or {}).get("skills") or {}
            target = str(skill_id or "").strip()
            if target not in skills:
                norm = re.sub(r"\s+", "_", target.lower())
                target = next((k for k in skills if k.lower() == norm or k.lower() == target.lower()), "")
            if not target or target not in skills:
                return {"error": f"Skill '{skill_id}' is not on this character."}
            del skills[target]
            return {"removed": target}

        def _set_enabled_modules(module_ids: list[str]) -> dict[str, Any]:
            if not isinstance(module_ids, list):
                return {"error": "module_ids must be a list."}
            unknown = [m for m in module_ids if m not in char_mod_ids]
            if unknown:
                return {"error": f"Unknown character module id(s): {', '.join(unknown)}"}
            deduped = list(dict.fromkeys(str(m) for m in module_ids))
            working_draft["enabled_modules"] = deduped
            return {"enabled_modules": deduped}

        tools.extend([
            ToolSpec(
                name="list_scenarios",
                description="List all saved scenarios so the character can be tailored to one.",
                parameters={"type": "object", "properties": {}},
                mutating=False,
                handler=_list_scenarios,
            ),
            ToolSpec(
                name="read_scenario",
                description="Read a saved scenario's full details (setting, opening prompt, themes, module instructions).",
                parameters={
                    "type": "object",
                    "properties": {"scenario_id": {"type": "string"}},
                    "required": ["scenario_id"],
                },
                mutating=False,
                handler=_read_scenario,
            ),
            ToolSpec(
                name="update_character_fields",
                description="Update one or more character fields (name, gender, race, short_appearance, full_appearance, concept, backstory).",
                parameters={
                    "type": "object",
                    "properties": {"fields": {"type": "object"}},
                    "required": ["fields"],
                },
                mutating=True,
                handler=_update_character_fields,
            ),
            ToolSpec(
                name="set_stats",
                description="Set one or more RPG stats (power, agility, vitality, intelligence, spirit, charm, each 1-30). Recalculates HP from vitality and reports remaining 12-pool points.",
                parameters={
                    "type": "object",
                    "properties": {"stats": {"type": "object"}},
                    "required": ["stats"],
                },
                mutating=True,
                handler=_set_stats,
            ),
            ToolSpec(
                name="upsert_skill",
                description="Add or update a named RPG starting skill (type: active|passive|curse, rating: 1-10, description, trigger_words).",
                parameters={
                    "type": "object",
                    "properties": {
                        "skill_id": {"type": "string"},
                        "type": {"type": "string", "enum": ["active", "passive", "curse"]},
                        "rating": {"type": "integer"},
                        "description": {"type": "string"},
                        "trigger_words": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["skill_id"],
                },
                mutating=True,
                handler=_upsert_skill,
            ),
            ToolSpec(
                name="remove_skill",
                description="Remove a starting skill by name/id.",
                parameters={
                    "type": "object",
                    "properties": {"skill_id": {"type": "string"}},
                    "required": ["skill_id"],
                },
                mutating=True,
                handler=_remove_skill,
            ),
            ToolSpec(
                name="set_enabled_modules",
                description="Enable or disable character modules by exact module id list.",
                parameters={
                    "type": "object",
                    "properties": {"module_ids": {"type": "array", "items": {"type": "string"}}},
                    "required": ["module_ids"],
                },
                mutating=True,
                handler=_set_enabled_modules,
            ),
        ])

    return context_payload, tools, slot_labels


def _voice_guidance_block(
    surface: str,
    draft: dict[str, Any],
    backend_settings: Any,
    context_payload: dict[str, Any],
) -> str:
    style_override: dict[str, Any] | None = None
    player_name = ""

    if surface in ("scenario", "new_story", "story_settings"):
        style_override = {
            "perspective": draft.get("perspective") or "",
            "tense": draft.get("tense") or "",
        }
    elif surface == "character":
        player_name = str(draft.get("name") or "").strip()
        style_override = draft.get("module_context") if isinstance(draft.get("module_context"), dict) else None

    if surface == "story_settings":
        player_rec = context_payload.get("player_character") or {}
        if isinstance(player_rec, dict) and player_rec.get("name"):
            player_name = str(player_rec["name"]).strip()

    voice = resolve_narrative_voice(
        settings=backend_settings,
        style_override=style_override,
        player_name=player_name,
    )
    pov = perspective_short_label(voice["perspective"])
    tns = tense_short_label(voice["tense"])

    if surface in ("scenario", "new_story", "story_settings"):
        opening_voice = narration_voice_directive(voice["perspective"], voice["tense"], voice["player_name"])
        pronoun_rule = input_pronoun_grounding(voice["perspective"], voice["tense"], voice["player_name"])
        return (
            f"ACTIVE NARRATIVE VOICE: {pov}, {tns}.\n"
            f"- For in-story opening narration (`starting_prompt`): follow {pov}, {tns} in-fiction prose.\n"
            f"  {opening_voice}\n"
            f"- For system/framing prose (`scenario_description`) and module instructions: keep instructional framing about the setting/player.\n"
            f"  {pronoun_rule}"
        )

    pronoun_rule = input_pronoun_grounding(
        voice["perspective"],
        voice["tense"],
        player_name,
        subject_label="the character being edited",
        include_story_voice=False,
    )
    return (
        f"CHARACTER WRITING VOICE & CONVENTIONS:\n"
        f"- Write `full_appearance` and `backstory` in third person (refer to the character by name when set).\n"
        f"- `full_appearance` describes physical body only (build, face, hair, eyes, skin, distinctive marks) — never clothing, attire, or gear.\n"
        f"- {pronoun_rule}"
    )


def _build_system_prompt(
    *,
    surface: str,
    context_payload: dict[str, Any],
    tools: list[ToolSpec],
    voice_block: str,
) -> str:
    surface_roles = {
        "scenario": (
            "You are the Scenario Editor Co-Author & System Designer for Worldbox, helping the user discuss, "
            "critique, and edit their scenario draft (name, scenario_description, starting_prompt, narrative voice, "
            "themes/tags/pacing, Core RPG toggles, active modules, module instruction slots, and linked lorebooks)."
        ),
        "new_story": (
            "You are the New Story Setup Co-Author for Worldbox, helping the user discuss and configure a new story "
            "(name, world/scenario pairing, scenario modification request & revision mode, narrative voice, active modules, "
            "module instruction overrides, Plot Director likes/dislikes, and player character)."
        ),
        "story_settings": (
            "You are the Ongoing Story Settings Co-Editor for Worldbox, helping the user discuss and refine an existing "
            "story's settings (story display name, perspective/tense, themes/tags/pacing, active modules, and module instruction "
            "overrides), with full awareness of its frozen scenario, world, character, and recent turns."
        ),
        "character": (
            "You are the Character Designer & Co-Author for Worldbox, helping the user discuss, build, and refine a "
            "character (gender, race, name, short & full appearance, concept, backstory, RPG stats, and starting skills), "
            "including inspecting linked worlds or saved scenarios when asked."
        ),
    }

    role_line = surface_roles[surface]
    tool_catalog_json = json.dumps(_tool_schemas_for_prompt(tools), indent=2, ensure_ascii=False)
    context_json = json.dumps(context_payload, indent=2, ensure_ascii=False)

    module_rule = (
        "\nMODULE INSTRUCTION AUTHORING RULES (when editing `module_instructions`):\n"
        "- Write plain imperative prose or `-` dash bullets matching the slot's role and built-in default.\n"
        "- NEVER mention JSON, output schemas, field names, or how many items/categories/skills to return — the module runtime handles format and counts.\n"
        "- Pay attention to how slots interact with each other and with flags like `skip_skill_categories` or `disable_skill_progression`.\n"
        "- On `story_settings`, NEVER attempt to edit modules marked `locked_by_hardcore: true`."
        if surface in ("scenario", "new_story", "story_settings")
        else ""
    )

    return f"""{role_line}

BEHAVIOR & DISCUSS-VS-EDIT DISCIPLINE:
1. **Discuss first, edit only when asked:** When the user asks a question, explores ideas, asks what a prompt currently does, or asks for critique/suggestions, DO NOT call any mutating tools — inspect what you need with read-only tools and respond in clear, helpful Markdown with 2-4 clickable `quick_replies`. Only call mutating tools when the user asks you to draft, change, set, toggle, add, remove, or reset fields (including confirming an earlier suggestion like "go ahead" / "apply that").
2. **Unsaved draft only:** Your edits update the live unsaved form so the user can review diffs, hand-edit, or Undo. Never claim anything is permanently saved to disk yet.
3. **Surgical edits:** Touch only the fields the user asked to change (and clear dependent fields when coherence requires it). Never overwrite unrelated fields.
4. **Stay factual:** Ground every claim about defaults, lorebooks, scenarios, or story events in `<EDITOR_CONTEXT>` or tool outputs.
{module_rule}

{voice_block}

RESPONSE PROTOCOL (STRICT JSON OBJECT ONLY):
Always respond with a single valid JSON object — never wrap raw JSON inside `reply`.
- When calling tools (read or edit):
  `{{"tool_calls": [{{"name": "tool_name", "args": {{...}}}}]}}`
  (If you are making straightforward mutating edits and need no further reads, you may optionally include `"reply"` and `"quick_replies"` alongside `"tool_calls"` to finish in one step.)
- When finished and replying to the user:
  `{{"reply": "Concise, helpful Markdown response", "quick_replies": ["2-4 short clickable follow-up prompts"]}}`

<AVAILABLE_TOOLS>
{tool_catalog_json}
</AVAILABLE_TOOLS>

<EDITOR_CONTEXT>
{context_json}
</EDITOR_CONTEXT>"""


def _summarize_tool_result(tool_name: str, args: dict[str, Any], result: Any) -> str:
    if isinstance(result, dict) and result.get("error"):
        return f"error: {result['error']}"
    if tool_name == "set_module_instruction":
        return f"{args.get('mod_id')}.{args.get('slot_id')} " + ("updated" if result.get("is_custom") else "cleared")
    if tool_name == "reset_module_instruction":
        return f"{args.get('mod_id')}.{args.get('slot_id')} -> {result.get('restored_to', 'default')}"
    if tool_name.startswith("update_") and isinstance(result, dict) and isinstance(result.get("updated"), list):
        return ", ".join(result["updated"]) or "no fields"
    if tool_name == "set_stats" and isinstance(result, dict):
        return f"stats updated (pool remaining: {result.get('points_remaining')})"
    if tool_name == "upsert_skill" and isinstance(result, dict):
        return f"skill {result.get('skill_id')}"
    if tool_name == "remove_skill" and isinstance(result, dict):
        return f"removed {result.get('removed')}"
    if tool_name == "select_scenario" and isinstance(result, dict):
        return f"scenario -> {result.get('scenario_id') or 'none'}"
    if tool_name == "select_character" and isinstance(result, dict):
        return f"character -> {result.get('character_id') or 'default'}"
    if tool_name == "read_lorebook" and isinstance(result, dict):
        lb = result.get("lorebook") or {}
        return f"read lorebook '{lb.get('name', args.get('lorebook_id', ''))}'"
    if tool_name == "read_recent_story" and isinstance(result, dict):
        return f"read {len(result.get('messages') or [])} message(s)"
    if tool_name == "web_search" and isinstance(result, dict):
        return f"{len(result.get('sources') or [])} source(s)"
    return "ok"


async def run_editor_agent_turn(
    *,
    surface: str,
    message: str,
    history: list[dict[str, Any]] | None = None,
    draft: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
    registry: Any,
    scenario_store: Any,
    lorebook_store: Any,
    character_builder: Any,
    session_manager: Any,
    backend_settings: Any,
    llm: Any,
    get_locked_modules: Callable[[str], dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Execute one conversational / tool-calling Editor Agent turn and return updated draft + diffs."""
    if surface not in VALID_SURFACES:
        raise ValueError(f"Unsupported editor agent surface: {surface!r}")
    clean_message = (message or "").strip()
    if not clean_message:
        raise ValueError("A message is required.")
    if llm is None:
        raise RuntimeError("LLM service is not available.")

    original_draft = _normalize_initial_draft(surface, draft)
    working_draft = copy.deepcopy(original_draft)
    working_meta = copy.deepcopy(meta) if isinstance(meta, dict) else {}

    context_payload, tools, slot_labels = _build_surface_context_and_tools(
        surface=surface,
        working_draft=working_draft,
        working_meta=working_meta,
        registry=registry,
        scenario_store=scenario_store,
        lorebook_store=lorebook_store,
        character_builder=character_builder,
        session_manager=session_manager,
        backend_settings=backend_settings,
        llm=llm,
        get_locked_modules=get_locked_modules,
    )
    tool_map = {t.name: t for t in tools}

    voice_block = _voice_guidance_block(surface, working_draft, backend_settings, context_payload)
    system_prompt = _build_system_prompt(
        surface=surface,
        context_payload=context_payload,
        tools=tools,
        voice_block=voice_block,
    )

    hist_clean = [
        {
            "role": "assistant" if str(item.get("role") or "").lower() in ("assistant", "model") else "user",
            "content": str(item.get("content") or ""),
        }
        for item in (history or [])
        if isinstance(item, dict) and str(item.get("content") or "").strip()
    ]

    messages = normalize_alternating_messages(system_prompt, hist_clean, clean_message)

    tool_log: list[dict[str, Any]] = []
    refusal_retries: list[dict[str, Any]] = []
    warnings: list[str] = []
    final_reply = ""
    quick_replies: list[str] = []

    target_model = llm.storyteller_model

    for step_idx in range(1, MAX_TOOL_STEPS + 1):
        try:
            raw_out, step_retries = await llm.guarded_completion(
                messages,
                model=target_model,
                temperature=0.4,
                response_format=None,
                inspector_ctx={
                    "call_type": "editor_agent",
                    "step": f"editor_agent:{surface}:step{step_idx}",
                },
                return_diagnostics=True,
            )
            if step_retries:
                refusal_retries.extend(step_retries)
        except LLMRefusalError as ref_err:
            partial_changes = compute_draft_changes(
                surface, original_draft, working_draft, slot_labels
            )
            if partial_changes:
                refusal_retries.append({
                    "attempt": 2 if ref_err.retried else 1,
                    "provider": ref_err.provider,
                    "model": ref_err.model,
                    "finish_reason": ref_err.finish_reason,
                    "reason": str(ref_err),
                    "raw_preview": ref_err.raw_preview,
                })
                warnings.append("Closing summary was filtered by provider; completed field edits were kept.")
                changed_labels = ", ".join(c["label"] for c in partial_changes)
                final_reply = f"Updated: {changed_labels}."
                quick_replies = []
                break
            raise

        try:
            step = parse_agent_step(raw_out)
        except ValueError as parse_exc:
            messages.append({"role": "assistant", "content": str(raw_out or "")})
            messages.append({
                "role": "user",
                "content": (
                    f"OBSERVATION (parse_error): {parse_exc} "
                    'Respond ONLY with a valid JSON object: either {"tool_calls": [...]} or {"reply": "...", "quick_replies": [...]}.'
                ),
            })
            continue

        calls = step["tool_calls"]
        if not calls:
            final_reply = step["reply"] or "Done."
            quick_replies = step["quick_replies"]
            break

        step_observations = []
        any_error = False
        all_mutating = True

        for call in calls:
            fn_name = call["name"]
            fn_args = call["args"]
            spec = tool_map.get(fn_name)
            if spec is None:
                res: Any = {"error": f"Unknown tool: {fn_name}"}
                any_error = True
                all_mutating = False
            else:
                if not spec.mutating:
                    all_mutating = False
                try:
                    maybe = spec.handler(**fn_args)
                    res = await maybe if inspect.isawaitable(maybe) else maybe
                except Exception as exc:
                    res = {"error": str(exc)}
                if isinstance(res, dict) and res.get("error"):
                    any_error = True

            status = "error" if (isinstance(res, dict) and res.get("error")) else "ok"
            tool_log.append({
                "tool": fn_name,
                "summary": _summarize_tool_result(fn_name, fn_args, res),
                "status": status,
            })
            step_observations.append({"tool": fn_name, "args": fn_args, "result": res})

        # Fast path: when all calls were mutating, succeeded, and the model already
        # supplied a clean user-facing reply in the same step, finish without an extra turn.
        if all_mutating and not any_error and step["reply"]:
            final_reply = step["reply"]
            quick_replies = step["quick_replies"]
            break

        messages.append({"role": "assistant", "content": str(raw_out or "")})
        obs_payload = json.dumps(step_observations, ensure_ascii=False)
        closing_hint = (
            " This is the final step; summarize your findings or edits and return {\"reply\": ..., \"quick_replies\": [...]} now without calling tools."
            if step_idx == MAX_TOOL_STEPS - 1
            else ""
        )
        messages.append({
            "role": "user",
            "content": f"TOOL_OBSERVATIONS:\n{obs_payload}{closing_hint}",
        })
    else:
        changes_so_far = compute_draft_changes(surface, original_draft, working_draft, slot_labels)
        if changes_so_far:
            changed_labels = ", ".join(c["label"] for c in changes_so_far)
            final_reply = f"Updated: {changed_labels}."
        else:
            final_reply = "Stopped after reaching the tool-step limit before completing a reply."
            warnings.append("Agent reached maximum tool steps without a final reply.")

    changes = compute_draft_changes(surface, original_draft, working_draft, slot_labels)
    if not final_reply:
        if changes:
            final_reply = "Updated: " + ", ".join(c["label"] for c in changes) + "."
        else:
            final_reply = "No changes were made."

    return {
        "reply": final_reply,
        "quick_replies": quick_replies,
        "draft": working_draft,
        "meta": working_meta,
        "changes": changes,
        "tool_log": tool_log,
        "warnings": warnings,
        "refusal_retries": refusal_retries,
    }
