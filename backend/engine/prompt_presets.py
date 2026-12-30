"""Persistent prompt preset store with storyteller model linking.

Each preset captures the full Prompt Studio configuration:
- `prompt_pipeline`: ordered list of prompt blocks
- `continue_prompt`: text injected on empty-send continuations
- `settings`: the three Prompt Studio compatibility/caching toggles
- `linked_models`: storyteller model IDs that auto-activate this preset
"""
from __future__ import annotations

import json
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Optional

from backend.engine.prompt_pipeline import (
    DEFAULT_CONTINUE_PROMPT,
    default_prompt_pipeline,
)

PRESET_SETTING_KEYS: dict[str, str] = {
    "strict_post_processing": "prompt.strict_post_processing",
    "fold_user_input_into_assistant": "prompt.fold_user_input_into_assistant",
    "cache_dynamic_state_bottom": "prompt.cache_dynamic_state_bottom",
}

DEFAULT_PRESET_SETTINGS: dict[str, bool] = {
    "strict_post_processing": False,
    "fold_user_input_into_assistant": False,
    "cache_dynamic_state_bottom": False,
}

# Multi-model router prefixes that wrap an underlying provider/model ID.
# Stripped during canonical comparison so a link saved as either
# "anthropic/claude-sonnet-4" or "openrouter/anthropic/claude-sonnet-4"
# matches the active storyteller model seamlessly.
_ROUTER_PREFIXES = ("openrouter/", "nano-gpt/", "nanogpt/")


def canonical_model_id(model_id: Any) -> str:
    """Return a normalized lowercase model ID with multi-model router prefixes stripped."""
    if not isinstance(model_id, str):
        return ""
    cleaned = model_id.strip().lower()
    if not cleaned:
        return ""
    for prefix in _ROUTER_PREFIXES:
        if cleaned.startswith(prefix):
            return cleaned[len(prefix):].strip()
    return cleaned


def _clean_model_list(models: Any) -> list[str]:
    if not isinstance(models, list):
        return []
    result: list[str] = []
    seen_canon: set[str] = set()
    for item in models:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        canon = canonical_model_id(cleaned)
        if not canon or canon in seen_canon:
            continue
        seen_canon.add(canon)
        result.append(cleaned)
    return result


def _clean_settings(raw: Any) -> dict[str, bool]:
    out = dict(DEFAULT_PRESET_SETTINGS)
    if isinstance(raw, dict):
        for short_key, full_key in PRESET_SETTING_KEYS.items():
            if short_key in raw:
                out[short_key] = bool(raw[short_key])
            elif full_key in raw:
                out[short_key] = bool(raw[full_key])
    return out


class PromptPresetStore:
    """Persists named prompt presets and active preset selection to data/prompt_presets.json."""

    def __init__(
        self,
        data_dir: str,
        normalize_pipeline: Optional[Callable[[list[dict[str, Any]]], list[dict[str, Any]]]] = None,
    ):
        self.data_dir = Path(data_dir)
        self._normalize_pipeline = normalize_pipeline

    def _path(self) -> Path:
        return self.data_dir / "prompt_presets.json"

    def _norm_pipeline(self, pipeline: Any) -> list[dict[str, Any]]:
        blocks = deepcopy(pipeline) if isinstance(pipeline, list) else default_prompt_pipeline()
        if self._normalize_pipeline is not None:
            return self._normalize_pipeline(blocks)
        return blocks

    def _write(self, data: dict[str, Any]) -> None:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    def _read_raw(self) -> Optional[dict[str, Any]]:
        path = self._path()
        if not path.exists():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return raw if isinstance(raw, dict) else None
        except (json.JSONDecodeError, OSError):
            return None

    def _normalize_preset(self, raw: Any, fallback_name: str = "Preset") -> dict[str, Any]:
        item = raw if isinstance(raw, dict) else {}
        pid = str(item.get("id") or "").strip() or f"preset_{uuid.uuid4().hex[:8]}"
        name = str(item.get("name") or "").strip() or fallback_name
        continue_prompt = item.get("continue_prompt")
        if not isinstance(continue_prompt, str):
            continue_prompt = DEFAULT_CONTINUE_PROMPT
        return {
            "id": pid,
            "name": name,
            "prompt_pipeline": self._norm_pipeline(item.get("prompt_pipeline")),
            "continue_prompt": continue_prompt,
            "settings": _clean_settings(item.get("settings")),
            "linked_models": _clean_model_list(item.get("linked_models")),
        }

    def _dedupe_links_across_presets(
        self,
        presets: list[dict[str, Any]],
        owner_id: Optional[str] = None,
    ) -> None:
        """Ensure each canonical storyteller model is linked to at most one preset.

        When `owner_id` is given, that preset wins any conflict and conflicting
        entries are removed from all other presets.
        """
        if owner_id is not None:
            owner = next((p for p in presets if p["id"] == owner_id), None)
            if owner is not None:
                claimed = {canonical_model_id(m) for m in owner["linked_models"]}
                for p in presets:
                    if p["id"] == owner_id:
                        continue
                    p["linked_models"] = [
                        m for m in p["linked_models"] if canonical_model_id(m) not in claimed
                    ]
            return

        seen: set[str] = set()
        for p in presets:
            kept: list[str] = []
            for m in p["linked_models"]:
                canon = canonical_model_id(m)
                if canon and canon not in seen:
                    seen.add(canon)
                    kept.append(m)
            p["linked_models"] = kept

    def ensure_initialized(
        self,
        current_pipeline: Optional[list[dict[str, Any]]] = None,
        current_continue_prompt: Optional[str] = None,
        current_settings: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Load the preset file, seeding a 'Default' preset from live state on first run."""
        raw = self._read_raw()
        if raw and isinstance(raw.get("presets"), list) and len(raw["presets"]) > 0:
            presets: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for idx, entry in enumerate(raw["presets"]):
                preset = self._normalize_preset(entry, fallback_name=f"Preset {idx + 1}")
                if preset["id"] in seen_ids:
                    preset["id"] = f"{preset['id']}_{uuid.uuid4().hex[:4]}"
                seen_ids.add(preset["id"])
                presets.append(preset)
            self._dedupe_links_across_presets(presets)
            active_id = str(raw.get("active_preset_id") or "")
            if active_id not in {p["id"] for p in presets}:
                active_id = presets[0]["id"]
            data = {"active_preset_id": active_id, "presets": presets}
            return data

        seed_preset = {
            "id": "default",
            "name": "Default",
            "prompt_pipeline": self._norm_pipeline(current_pipeline),
            "continue_prompt": (
                current_continue_prompt
                if isinstance(current_continue_prompt, str)
                else DEFAULT_CONTINUE_PROMPT
            ),
            "settings": _clean_settings(current_settings),
            "linked_models": [],
        }
        data = {"active_preset_id": "default", "presets": [seed_preset]}
        self._write(data)
        return data

    def _load(self) -> dict[str, Any]:
        return self.ensure_initialized()

    def list_state(self) -> dict[str, Any]:
        return deepcopy(self._load())

    def get_active(self) -> dict[str, Any]:
        data = self._load()
        for preset in data["presets"]:
            if preset["id"] == data["active_preset_id"]:
                return deepcopy(preset)
        return deepcopy(data["presets"][0])

    def get_preset(self, preset_id: str) -> Optional[dict[str, Any]]:
        data = self._load()
        for preset in data["presets"]:
            if preset["id"] == preset_id:
                return deepcopy(preset)
        return None

    def create_preset(
        self,
        name: str,
        *,
        prompt_pipeline: Optional[list[dict[str, Any]]] = None,
        continue_prompt: Optional[str] = None,
        settings: Optional[dict[str, Any]] = None,
        linked_models: Optional[list[str]] = None,
        duplicate_from: Optional[str] = None,
        activate: bool = False,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Preset name is required.")

        data = self._load()
        source = None
        if duplicate_from:
            source = next((p for p in data["presets"] if p["id"] == duplicate_from), None)
            if source is None:
                raise ValueError(f"Source preset not found: {duplicate_from}")

        if prompt_pipeline is not None:
            pipeline_val = self._norm_pipeline(prompt_pipeline)
        elif source is not None:
            pipeline_val = deepcopy(source["prompt_pipeline"])
        else:
            pipeline_val = self._norm_pipeline(default_prompt_pipeline())

        if continue_prompt is not None:
            continue_val = str(continue_prompt)
        elif source is not None:
            continue_val = source["continue_prompt"]
        else:
            continue_val = DEFAULT_CONTINUE_PROMPT

        if settings is not None:
            settings_val = _clean_settings(settings)
        elif source is not None:
            settings_val = dict(source["settings"])
        else:
            settings_val = dict(DEFAULT_PRESET_SETTINGS)

        # Duplicating intentionally does not copy linked_models unless explicitly passed.
        links_val = _clean_model_list(linked_models) if linked_models is not None else []

        existing_ids = {p["id"] for p in data["presets"]}
        preset_id = f"preset_{uuid.uuid4().hex[:8]}"
        while preset_id in existing_ids:
            preset_id = f"preset_{uuid.uuid4().hex[:8]}"

        preset = {
            "id": preset_id,
            "name": clean_name,
            "prompt_pipeline": pipeline_val,
            "continue_prompt": continue_val,
            "settings": settings_val,
            "linked_models": links_val,
        }
        data["presets"].append(preset)
        if links_val:
            self._dedupe_links_across_presets(data["presets"], owner_id=preset_id)
        if activate:
            data["active_preset_id"] = preset_id
        self._write(data)
        return deepcopy(preset)

    def update_preset(
        self,
        preset_id: str,
        *,
        name: Optional[str] = None,
        prompt_pipeline: Optional[list[dict[str, Any]]] = None,
        continue_prompt: Optional[str] = None,
        settings: Optional[dict[str, Any]] = None,
        linked_models: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        data = self._load()
        target = next((p for p in data["presets"] if p["id"] == preset_id), None)
        if target is None:
            raise ValueError(f"Preset not found: {preset_id}")

        if name is not None:
            clean_name = str(name).strip()
            if not clean_name:
                raise ValueError("Preset name cannot be empty.")
            target["name"] = clean_name

        if prompt_pipeline is not None:
            target["prompt_pipeline"] = self._norm_pipeline(prompt_pipeline)

        if continue_prompt is not None:
            target["continue_prompt"] = str(continue_prompt)

        if settings is not None:
            merged = dict(target["settings"])
            for short_key, full_key in PRESET_SETTING_KEYS.items():
                if short_key in settings:
                    merged[short_key] = bool(settings[short_key])
                elif full_key in settings:
                    merged[short_key] = bool(settings[full_key])
            target["settings"] = merged

        if linked_models is not None:
            target["linked_models"] = _clean_model_list(linked_models)
            self._dedupe_links_across_presets(data["presets"], owner_id=preset_id)

        self._write(data)
        return deepcopy(target)

    def activate_preset(self, preset_id: str) -> dict[str, Any]:
        data = self._load()
        target = next((p for p in data["presets"] if p["id"] == preset_id), None)
        if target is None:
            raise ValueError(f"Preset not found: {preset_id}")
        data["active_preset_id"] = preset_id
        self._write(data)
        return deepcopy(target)

    def delete_preset(self, preset_id: str) -> dict[str, Any]:
        data = self._load()
        if len(data["presets"]) <= 1:
            raise ValueError("Cannot delete the last remaining prompt preset.")
        remaining = [p for p in data["presets"] if p["id"] != preset_id]
        if len(remaining) == len(data["presets"]):
            raise ValueError(f"Preset not found: {preset_id}")
        active_changed = data["active_preset_id"] == preset_id
        data["presets"] = remaining
        if active_changed:
            data["active_preset_id"] = remaining[0]["id"]
        self._write(data)
        active = next(p for p in remaining if p["id"] == data["active_preset_id"])
        return {
            "deleted_id": preset_id,
            "active_changed": active_changed,
            "active_preset": deepcopy(active),
        }

    def find_preset_for_model(self, model_id: str) -> Optional[dict[str, Any]]:
        """Find the preset linked to a storyteller model ID (exact match, then canonical)."""
        raw = (model_id or "").strip().lower()
        canon = canonical_model_id(model_id)
        if not raw and not canon:
            return None
        data = self._load()
        # Pass 1: exact case-insensitive match
        for preset in data["presets"]:
            for linked in preset.get("linked_models", []):
                if linked.strip().lower() == raw:
                    return deepcopy(preset)
        # Pass 2: router-prefix-stripped canonical match
        for preset in data["presets"]:
            for linked in preset.get("linked_models", []):
                if canonical_model_id(linked) == canon:
                    return deepcopy(preset)
        return None

    def sync_active_fields(
        self,
        *,
        prompt_pipeline: Optional[list[dict[str, Any]]] = None,
        continue_prompt: Optional[str] = None,
        settings_patch: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Keep the currently active preset in sync when live global prompt fields change."""
        if not self._path().exists():
            return None
        data = self._load()
        active = next((p for p in data["presets"] if p["id"] == data["active_preset_id"]), None)
        if active is None:
            return None
        changed = False
        if prompt_pipeline is not None:
            active["prompt_pipeline"] = self._norm_pipeline(prompt_pipeline)
            changed = True
        if continue_prompt is not None:
            active["continue_prompt"] = str(continue_prompt)
            changed = True
        if settings_patch:
            merged = dict(active["settings"])
            for short_key, full_key in PRESET_SETTING_KEYS.items():
                if short_key in settings_patch:
                    merged[short_key] = bool(settings_patch[short_key])
                    changed = True
                elif full_key in settings_patch:
                    merged[short_key] = bool(settings_patch[full_key])
                    changed = True
            active["settings"] = merged
        if changed:
            self._write(data)
        return deepcopy(active)
