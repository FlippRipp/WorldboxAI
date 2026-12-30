"""Tests for prompt presets persistence, API routes, and storyteller model auto-switching."""
from copy import deepcopy
from fastapi.testclient import TestClient
import pytest

import backend.api.server as server
from backend.engine.prompt_pipeline import DEFAULT_CONTINUE_PROMPT, default_prompt_pipeline
from backend.engine.prompt_presets import PromptPresetStore, canonical_model_id
from backend.engine.provider_manager import ProviderManager
from backend.engine.session import GameSessionManager
from backend.engine.settings_registry import SettingsRegistry


def _make_preset_env(tmp_path, monkeypatch):
    """Create an isolated server environment (data dir, settings, providers, preset store)."""
    data_dir = tmp_path / "data"
    providers_dir = data_dir / "providers"

    settings = SettingsRegistry()
    settings.bind_global(str(data_dir / "global_engine_settings.json"))
    settings.register("prompt.strict_post_processing", "toggle", False, is_global=True)
    settings.register("prompt.fold_user_input_into_assistant", "toggle", False, is_global=True)
    settings.register("prompt.cache_dynamic_state_bottom", "toggle", False, is_global=True)

    session_manager = GameSessionManager(str(data_dir), settings=settings)
    session_manager.create_save("autosave")
    provider_manager = ProviderManager(str(providers_dir))
    preset_store = PromptPresetStore(
        str(data_dir),
        normalize_pipeline=session_manager.prompt_compiler.normalize_pipeline,
    )

    monkeypatch.setattr(server, "backend_settings", settings)
    monkeypatch.setattr(server, "session_manager", session_manager)
    monkeypatch.setattr(server, "provider_manager", provider_manager)
    monkeypatch.setattr(server, "prompt_preset_store", preset_store)
    server.engine.llm.mode = "mock"
    return TestClient(server.app), session_manager, provider_manager, settings, preset_store


# ── Unit tests for PromptPresetStore ──────────────────────────────────────────

def test_canonical_model_id_strips_router_prefixes():
    assert canonical_model_id("openrouter/anthropic/claude-sonnet-4") == "anthropic/claude-sonnet-4"
    assert canonical_model_id("nano-gpt/google/gemini-4-argon") == "google/gemini-4-argon"
    assert canonical_model_id("nanogpt/google/gemini-4-argon") == "google/gemini-4-argon"
    assert canonical_model_id("  Gemini/Gemini-2.5-Pro ") == "gemini/gemini-2.5-pro"
    assert canonical_model_id("") == ""


def test_store_seeds_default_from_existing_state(tmp_path):
    store = PromptPresetStore(str(tmp_path))
    custom_pipeline = deepcopy(default_prompt_pipeline())
    custom_pipeline[0]["config"]["text"] = "My tuned narrator."

    state = store.ensure_initialized(
        current_pipeline=custom_pipeline,
        current_continue_prompt="Custom continue cue.",
        current_settings={
            "strict_post_processing": True,
            "fold_user_input_into_assistant": False,
            "cache_dynamic_state_bottom": True,
        },
    )
    assert state["active_preset_id"] == "default"
    assert len(state["presets"]) == 1
    default_preset = state["presets"][0]
    assert default_preset["name"] == "Default"
    assert default_preset["prompt_pipeline"][0]["config"]["text"] == "My tuned narrator."
    assert default_preset["continue_prompt"] == "Custom continue cue."
    assert default_preset["settings"] == {
        "strict_post_processing": True,
        "fold_user_input_into_assistant": False,
        "cache_dynamic_state_bottom": True,
    }


def test_store_model_link_uniqueness_and_matching(tmp_path):
    store = PromptPresetStore(str(tmp_path))
    store.ensure_initialized()

    p_claude = store.create_preset(
        "Claude Prose",
        linked_models=["anthropic/claude-sonnet-4"],
    )
    p_alt = store.create_preset(
        "Claude Alt",
        linked_models=["openrouter/anthropic/claude-sonnet-4"],
    )

    # Linking the same canonical model to p_alt moves it off p_claude.
    assert store.get_preset(p_claude["id"])["linked_models"] == []
    assert store.get_preset(p_alt["id"])["linked_models"] == ["openrouter/anthropic/claude-sonnet-4"]

    # Matches with or without router prefix, case-insensitively.
    assert store.find_preset_for_model("anthropic/claude-sonnet-4")["id"] == p_alt["id"]
    assert store.find_preset_for_model("openrouter/anthropic/claude-sonnet-4")["id"] == p_alt["id"]
    assert store.find_preset_for_model("nano-gpt/ANTHROPIC/CLAUDE-SONNET-4")["id"] == p_alt["id"]
    assert store.find_preset_for_model("openai/gpt-4o") is None


def test_store_cannot_delete_last_preset_and_promotes_on_active_delete(tmp_path):
    store = PromptPresetStore(str(tmp_path))
    store.ensure_initialized()

    with pytest.raises(ValueError, match="last remaining"):
        store.delete_preset("default")

    second = store.create_preset("Second", activate=True)
    assert store.get_active()["id"] == second["id"]

    result = store.delete_preset(second["id"])
    assert result["active_changed"] is True
    assert result["active_preset"]["id"] == "default"
    assert store.get_active()["id"] == "default"


# ── API & storyteller auto-switching tests ────────────────────────────────────

def test_prompt_presets_crud_and_live_sync(tmp_path, monkeypatch):
    client, session_manager, _, settings, _ = _make_preset_env(tmp_path, monkeypatch)

    # Initial GET migrates current setup into "Default".
    r = client.get("/api/prompt-presets")
    assert r.status_code == 200
    data = r.json()
    assert data["active_preset_id"] == "default"
    assert len(data["presets"]) == 1
    assert data["active_provider"] == "gemini"
    assert data["current_storyteller_model"] == "gemini/gemini-2.5-flash"

    # Create a second preset with distinct pipeline, continue prompt, and toggles.
    claude_pipeline = deepcopy(default_prompt_pipeline())
    claude_pipeline[0]["config"]["text"] = "Claude specialized rules."
    r = client.post(
        "/api/prompt-presets",
        json={
            "name": "Claude Tuned",
            "prompt_pipeline": claude_pipeline,
            "continue_prompt": "Continue cleanly for Claude.",
            "settings": {
                "strict_post_processing": True,
                "fold_user_input_into_assistant": True,
                "cache_dynamic_state_bottom": True,
            },
            "linked_models": ["anthropic/claude-sonnet-4"],
            "activate": True,
        },
    )
    assert r.status_code == 200
    claude_id = r.json()["preset"]["id"]
    assert r.json()["active_preset_id"] == claude_id

    # Verify live global state updated immediately.
    assert session_manager.state["prompt_pipeline"][0]["config"]["text"] == "Claude specialized rules."
    assert session_manager.save_manager.load_continue_prompt() == "Continue cleanly for Claude."
    assert settings.get("prompt.strict_post_processing") is True
    assert settings.get("prompt.fold_user_input_into_assistant") is True
    assert settings.get("prompt.cache_dynamic_state_bottom") is True

    # Activate "default" again — live state reverts to Default's config.
    r = client.post("/api/prompt-presets/default/activate")
    assert r.status_code == 200
    assert r.json()["active_preset_id"] == "default"
    assert session_manager.state["prompt_pipeline"][0]["config"]["text"] != "Claude specialized rules."
    assert session_manager.save_manager.load_continue_prompt() == DEFAULT_CONTINUE_PROMPT
    assert settings.get("prompt.strict_post_processing") is False
    assert settings.get("prompt.fold_user_input_into_assistant") is False
    assert settings.get("prompt.cache_dynamic_state_bottom") is False

    # Mutating via legacy endpoints updates the currently active preset ("default").
    r = client.put("/api/continue-prompt", json={"text": "Updated default continue."})
    assert r.status_code == 200
    r = client.put(
        "/api/settings",
        json={"settings": {"prompt.cache_dynamic_state_bottom": True}, "scope": "global"},
    )
    assert r.status_code == 200

    # Switch away and back — legacy mutations are preserved on "default".
    assert client.post(f"/api/prompt-presets/{claude_id}/activate").status_code == 200
    assert settings.get("prompt.strict_post_processing") is True
    assert client.post("/api/prompt-presets/default/activate").status_code == 200
    assert session_manager.save_manager.load_continue_prompt() == "Updated default continue."
    assert settings.get("prompt.cache_dynamic_state_bottom") is True
    assert settings.get("prompt.strict_post_processing") is False

    # Rename and delete.
    r = client.put(f"/api/prompt-presets/{claude_id}", json={"name": "Claude Renamed"})
    assert r.status_code == 200
    assert r.json()["preset"]["name"] == "Claude Renamed"

    r = client.delete(f"/api/prompt-presets/{claude_id}")
    assert r.status_code == 200
    assert len(r.json()["presets"]) == 1

    # Cannot delete the last remaining preset.
    r = client.delete("/api/prompt-presets/default")
    assert r.status_code == 400


def test_storyteller_model_change_auto_switches_preset_only_for_storyteller(tmp_path, monkeypatch):
    client, session_manager, provider_manager, settings, _ = _make_preset_env(tmp_path, monkeypatch)

    # Seed presets.
    assert client.get("/api/prompt-presets").status_code == 200

    # Create two model-linked presets.
    gemini_pro_pipeline = deepcopy(default_prompt_pipeline())
    gemini_pro_pipeline[0]["config"]["text"] = "Gemini Pro rules."
    r_pro = client.post(
        "/api/prompt-presets",
        json={
            "name": "Gemini Pro Preset",
            "prompt_pipeline": gemini_pro_pipeline,
            "continue_prompt": "Gemini Pro continue.",
            "settings": {"strict_post_processing": True},
            "linked_models": ["gemini/gemini-2.5-pro"],
            "activate": False,
        },
    )
    assert r_pro.status_code == 200
    gemini_pro_id = r_pro.json()["preset"]["id"]

    claude_pipeline = deepcopy(default_prompt_pipeline())
    claude_pipeline[0]["config"]["text"] = "Claude OpenRouter rules."
    r_claude = client.post(
        "/api/prompt-presets",
        json={
            "name": "Claude Preset",
            "prompt_pipeline": claude_pipeline,
            "continue_prompt": "Claude continue.",
            "settings": {"fold_user_input_into_assistant": True},
            "linked_models": ["anthropic/claude-sonnet-4"],
            "activate": False,
        },
    )
    assert r_claude.status_code == 200
    claude_id = r_claude.json()["preset"]["id"]

    # Active preset is still "default" while storyteller is gemini/gemini-2.5-flash.
    assert client.get("/api/prompt-presets").json()["active_preset_id"] == "default"

    # 1) Changing fallback, reader, embedding, or module_fast models MUST NOT switch preset.
    r = client.put(
        "/api/providers/gemini/config",
        json={
            "config": {
                "storyteller_fallback_models": "gemini/gemini-2.5-pro",
                "reader_model": "gemini/gemini-2.5-pro",
                "module_fast_model": "gemini/gemini-2.5-pro",
            }
        },
    )
    assert r.status_code == 200
    assert r.json()["switched_prompt_preset"] is None
    assert client.get("/api/prompt-presets").json()["active_preset_id"] == "default"

    # 2) Changing a NON-ACTIVE provider's storyteller_model MUST NOT switch preset.
    r = client.put(
        "/api/providers/openrouter/config",
        json={"config": {"storyteller_model": "anthropic/claude-sonnet-4"}},
    )
    assert r.status_code == 200
    assert r.json()["switched_prompt_preset"] is None
    assert client.get("/api/prompt-presets").json()["active_preset_id"] == "default"

    # 3) Changing the ACTIVE provider's storyteller_model auto-switches to linked preset.
    r = client.put(
        "/api/providers/gemini/config",
        json={"config": {"storyteller_model": "gemini/gemini-2.5-pro"}},
    )
    assert r.status_code == 200
    assert r.json()["switched_prompt_preset"] == {
        "id": gemini_pro_id,
        "name": "Gemini Pro Preset",
    }
    assert client.get("/api/prompt-presets").json()["active_preset_id"] == gemini_pro_id
    assert session_manager.state["prompt_pipeline"][0]["config"]["text"] == "Gemini Pro rules."
    assert session_manager.save_manager.load_continue_prompt() == "Gemini Pro continue."
    assert settings.get("prompt.strict_post_processing") is True

    # 4) Switching active provider to openrouter (whose storyteller_model is anthropic/claude-sonnet-4)
    #    auto-switches to Claude Preset.
    r = client.put("/api/providers/active", json={"provider_id": "openrouter"})
    assert r.status_code == 200
    assert r.json()["switched_prompt_preset"] == {
        "id": claude_id,
        "name": "Claude Preset",
    }
    assert client.get("/api/prompt-presets").json()["active_preset_id"] == claude_id
    assert session_manager.state["prompt_pipeline"][0]["config"]["text"] == "Claude OpenRouter rules."
    assert settings.get("prompt.strict_post_processing") is False
    assert settings.get("prompt.fold_user_input_into_assistant") is True

    # 5) Switching storyteller model to an unlinked model keeps the current preset intact.
    r = client.put(
        "/api/providers/openrouter/config",
        json={"config": {"storyteller_model": "openai/gpt-4o-mini"}},
    )
    assert r.status_code == 200
    assert r.json()["switched_prompt_preset"] is None
    assert client.get("/api/prompt-presets").json()["active_preset_id"] == claude_id

    # 6) Applying a provider preset on the active provider switches if its storyteller matches.
    #    Switch back to gemini (currently on gemini-2.5-pro), link default to gemini-2.5-flash,
    #    and apply the "Gemini 2.5 Flash (Recommended)" provider preset.
    r = client.put("/api/prompt-presets/default", json={"linked_models": ["gemini/gemini-2.5-flash"]})
    assert r.status_code == 200
    r = client.put("/api/providers/active", json={"provider_id": "gemini"})
    assert r.status_code == 200
    assert r.json()["switched_prompt_preset"]["id"] == gemini_pro_id

    r = client.post(
        "/api/providers/gemini/preset",
        json={"preset": "Gemini 2.5 Flash (Recommended)"},
    )
    assert r.status_code == 200
    assert r.json()["switched_prompt_preset"] == {"id": "default", "name": "Default"}
    assert client.get("/api/prompt-presets").json()["active_preset_id"] == "default"
