"""Tests for swipe-regenerate bookkeeping, edit/delete, and reasoning capture.

Swipe/edit/delete logic is exercised directly at the session/save-manager layer
(pure file ops) rather than through the websocket + full LLM pipeline: TestClient
runs websocket handlers across portal threads, and the LanceDB/SQLite memory store
is thread-affine, which is a harness artifact (uvicorn uses a single event loop),
not a product concern. Reasoning is verified end-to-end over a single-turn socket.
"""
import asyncio

from fastapi.testclient import TestClient

import backend.api.server as server
from backend.engine.session import GameSessionManager
from backend.engine.llm import LLMService
from backend.engine.llm_inspector import LLMInspector
from backend.engine.prompt_pipeline import PromptCompiler, DEFAULT_CONTINUE_PROMPT


def make_client(tmp_path, monkeypatch):
    session_manager = GameSessionManager(str(tmp_path / "data"))
    session_manager.create_save("autosave")
    monkeypatch.setattr(server, "session_manager", session_manager)
    server.engine.memory = None
    server.engine.set_memory_path(session_manager.get_memory_path())
    server.engine.llm.mode = "mock"
    return TestClient(server.app), session_manager


def _make_session(tmp_path):
    """Session with one explicitly created save (there is no implicit default)."""
    session = GameSessionManager(str(tmp_path / "data"))
    session.create_save("autosave")
    return session


def _seed_two_turns(session):
    """Build a save with an intro (turn 0) and one player turn (turn 1), each with
    a snapshot, and a fresh swipe set for turn 1 — the state right after playing."""
    sm, sid = session.save_manager, session.active_save_id
    session.state["chat_messages"] = [{"role": "ai", "content": "Intro."}]
    session.state["history"] = ["Intro."]
    session.state["turn"] = 0
    sm.save_turn(sid, session.state, 0)

    session.state["chat_messages"] += [
        {"role": "user", "content": "A1"},
        {"role": "ai", "content": "R1"},
    ]
    session.state["history"] += ["R1"]
    session.state["turn"] = 1
    sm.save_turn(sid, session.state, 1)
    session.begin_turn_swipes()


def test_reasoning_is_captured_and_streamed(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    with client.websocket_connect("/ws/chat") as ws:
        ws.send_json({"text": "I look around."})
        saw_reasoning_token = False
        done = None
        for _ in range(256):
            msg = ws.receive_json()
            if msg["type"] == "reasoning_token":
                saw_reasoning_token = True
            if msg["type"] == "done":
                done = msg
                break
            if msg["type"] == "error":
                raise AssertionError(f"error: {msg.get('detail')}")
    assert saw_reasoning_token, "expected a reasoning_token stream"
    ai = done["state"]["chat_messages"][-1]
    assert ai["role"] == "ai" and ai.get("reasoning"), "ai message should carry reasoning"


def test_reasoning_requested_only_for_capable_models():
    """Every completion asks the provider for its chain-of-thought, but only on
    models litellm reports as reasoning-capable (else the param errors the call)."""
    svc = LLMService(mode="mock")
    assert svc._reasoning_kwargs("gemini/gemini-2.5-flash") == {"reasoning_effort": "low"}
    # Embedding / unknown models must not receive the reasoning param.
    assert svc._reasoning_kwargs("gemini/gemini-embedding-001") == {}
    # Disabling via config removes it everywhere.
    svc._reasoning_effort = "off"
    assert svc._reasoning_kwargs("gemini/gemini-2.5-flash") == {}


def test_per_slot_reasoning_effort_nanogpt_and_extra_body_merge(monkeypatch):
    """Per-slot thought levels work independently even when all 3 slots share the
    same NanoGPT model ID (e.g. google/gemini-4-argon), and merge with provider routing."""
    from types import SimpleNamespace
    import backend.engine.llm as llm_mod
    from backend.sdk.llm_bridge import LLMBridge

    svc = LLMService(mode="live")
    svc.reconfigure("nanogpt", {
        "api_key": "sk-test",
        "storyteller_model": "nano-gpt/google/gemini-4-argon",
        "reader_model": "nano-gpt/google/gemini-4-argon",
        "module_fast_model": "nano-gpt/google/gemini-4-argon",
        "nanogpt_storyteller_provider": "google",
        "storyteller_reasoning_effort": "high",
        "reader_reasoning_effort": "low",
        "module_fast_reasoning_effort": "none",
    })

    captured = []

    async def fake_acompletion(**kwargs):
        captured.append(kwargs)
        if kwargs.get("stream"):
            async def _gen():
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="Story.", reasoning="Thinking..."))],
                    usage=None,
                )
            return _gen()
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="ok", reasoning="Brief thought"),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(to_dict=lambda: {"prompt_tokens": 5, "completion_tokens": 2}),
        )

    monkeypatch.setattr(llm_mod, "acompletion", fake_acompletion)

    async def _run():
        streamed = []
        thoughts = []
        async def on_tok(t): streamed.append(t)
        async def on_think(t): thoughts.append(t)

        # 1. Storyteller streaming call -> "high" merged with upstream provider pin
        res = await svc.generate_story_from_messages(
            [{"role": "user", "content": "Look around."}],
            streaming_callback=on_tok,
            reasoning_callback=on_think,
        )
        assert res["reasoning"] == "Thinking..."
        assert thoughts == ["Thinking..."]

        # 2. Storyteller non-streaming call -> "high"
        res_ns = await svc.generate_story_from_messages(
            [{"role": "user", "content": "Look around."}],
        )
        assert res_ns["reasoning"] == "Brief thought"

        # 3. Reader call -> "low"
        await svc.simple_completion(
            [{"role": "user", "content": "Extract JSON"}],
            model=svc.reader_model,
            inspector_ctx={"call_type": "reader", "step": "reader"},
        )

        # 4. Module Fast via LLMBridge -> "none" (explicit off), balanced -> "low", smartest -> "high"
        bridge = LLMBridge()
        bridge._set_service(svc)
        await bridge.generate("fast prompt", model_preference="fastest")
        await bridge.generate("balanced prompt", model_preference="balanced")
        await bridge.generate("smart prompt", model_preference="smartest")

    asyncio.run(_run())

    assert [c["extra_body"]["reasoning_effort"] for c in captured] == [
        "high", "high", "low", "none", "low", "high",
    ]
    # Provider routing order must not be clobbered by reasoning_effort in extra_body.
    assert captured[0]["extra_body"]["provider"] == {"order": ["google"]}


def test_reasoning_kwargs_openrouter_direct_gemini_and_reset():
    """OpenRouter uses nested reasoning.effort; direct Gemini clamps xhigh/max to high;
    resetting a slot back to '' ('Model Default') clears any previous level."""
    svc = LLMService(mode="mock")

    # OpenRouter nested shape + reset to Model Default
    svc.reconfigure("openrouter", {
        "storyteller_model": "openrouter/google/gemini-4-argon",
        "reader_model": "openrouter/google/gemini-4-argon",
        "module_fast_model": "openrouter/google/gemini-4-argon",
        "storyteller_reasoning_effort": "xhigh",
        "reader_reasoning_effort": "",
        "module_fast_reasoning_effort": "none",
    })
    assert svc._reasoning_kwargs("openrouter/google/gemini-4-argon", "storyteller") == {
        "extra_body": {"reasoning": {"effort": "xhigh"}}
    }
    assert svc._reasoning_kwargs("openrouter/google/gemini-4-argon", "reader") == {}
    assert svc._reasoning_kwargs("openrouter/google/gemini-4-argon", "module_fast") == {
        "extra_body": {"reasoning": {"effort": "none"}}
    }

    # Resetting storyteller back to "" ("Model Default") must clear the old "xhigh".
    svc.reconfigure("openrouter", {
        "storyteller_model": "openrouter/google/gemini-4-argon",
        "storyteller_reasoning_effort": "",
    })
    assert svc._reasoning_kwargs("openrouter/google/gemini-4-argon", "storyteller") == {}

    # Direct Gemini clamps xhigh/max -> high, passes none explicitly, and omits ""
    svc.reconfigure("gemini", {
        "storyteller_model": "gemini/gemini-2.5-flash",
        "reader_model": "gemini/gemini-2.5-flash",
        "module_fast_model": "gemini/gemini-2.5-flash",
        "storyteller_reasoning_effort": "max",
        "reader_reasoning_effort": "none",
        "module_fast_reasoning_effort": "",
    })
    assert svc._reasoning_kwargs("gemini/gemini-2.5-flash", "storyteller") == {"reasoning_effort": "high"}
    assert svc._reasoning_kwargs("gemini/gemini-2.5-flash", "reader") == {"reasoning_effort": "none"}
    assert svc._reasoning_kwargs("gemini/gemini-2.5-flash", "module_fast") == {}


def test_provider_manager_persists_per_slot_reasoning_levels(tmp_path):
    """ProviderManager saves and reloads all three per-slot thought levels and
    propagates them to LLMService."""
    from backend.engine.provider_manager import ProviderManager

    pm = ProviderManager(str(tmp_path / "providers"))
    svc = LLMService(mode="mock")
    pm.set_llm_service(svc)
    pm.set_active("nanogpt")

    pm.save_config("nanogpt", {
        "storyteller_reasoning_effort": "high",
        "reader_reasoning_effort": "minimal",
        "module_fast_reasoning_effort": "none",
    })
    saved = pm.get_config("nanogpt")
    assert saved["storyteller_reasoning_effort"] == "high"
    assert saved["reader_reasoning_effort"] == "minimal"
    assert saved["module_fast_reasoning_effort"] == "none"

    assert svc._reasoning_kwargs("nano-gpt/google/gemini-4-argon", "storyteller") == {
        "extra_body": {"reasoning_effort": "high"}
    }
    assert svc._reasoning_kwargs("nano-gpt/google/gemini-4-argon", "reader") == {
        "extra_body": {"reasoning_effort": "minimal"}
    }
    assert svc._reasoning_kwargs("nano-gpt/google/gemini-4-argon", "module_fast") == {
        "extra_body": {"reasoning_effort": "none"}
    }

    # Clearing back to Model Default persists and clears on LLMService.
    pm.save_config("nanogpt", {"storyteller_reasoning_effort": ""})
    assert pm.get_config("nanogpt")["storyteller_reasoning_effort"] == ""
    assert svc._reasoning_kwargs("nano-gpt/google/gemini-4-argon", "storyteller") == {}



def test_inspector_records_reasoning():
    """The LLM inspector stores and exposes the model's reasoning so the UI can
    show it for every call that produced any."""
    svc = LLMService(mode="mock")
    inspector = LLMInspector()
    svc.set_inspector(inspector)

    asyncio.run(svc.generate_story_from_messages(
        [{"role": "user", "content": "open the door"}],
        inspector_ctx={"call_type": "storyteller", "step": "storyteller"},
    ))

    record = inspector.get_calls()[0]
    assert "reasoning" in record
    assert record["reasoning"], "inspector record should carry the model's reasoning"


def test_swipe_manifest_and_roundtrip(tmp_path):
    session = _make_session(tmp_path)
    _seed_two_turns(session)
    sm, sid = session.save_manager, session.active_save_id

    manifest = sm.load_swipe_manifest(sid)
    assert manifest == {"turn": 1, "user_input": "A1", "active": 0, "count": 1, "auto_mode_prev": False}

    # Simulate a regenerated variant: change the last ai text, persist, add a swipe.
    session.state["chat_messages"][-1] = {"role": "ai", "content": "R1-v2"}
    session.state["history"][-1] = "R1-v2"
    sm.save_turn(sid, session.state, 1)
    m2 = session.add_regenerated_swipe()
    assert m2["count"] == 2 and m2["active"] == 1

    # Swiping restores each variant's full state (turn stays 1).
    s0 = session.select_swipe(0)
    assert s0["turn"] == 1
    assert s0["chat_messages"][-1]["content"] == "R1"
    s1 = session.select_swipe(1)
    assert s1["chat_messages"][-1]["content"] == "R1-v2"


def test_prepare_regenerate_rolls_back_to_previous_turn(tmp_path):
    session = _make_session(tmp_path)
    _seed_two_turns(session)
    regen_turn = session.prepare_regenerate()
    assert regen_turn == 1
    # Workspace is rolled back to the end of turn 0 (intro only), with the user
    # input re-seated so the pipeline can produce a fresh generation.
    assert session.state["turn"] == 0
    assert session.state["chat_messages"] == [{"role": "ai", "content": "Intro."}]
    assert session.state["input_text"] == "A1"


def test_edit_message_updates_content_and_history(tmp_path):
    session = _make_session(tmp_path)
    _seed_two_turns(session)
    state = session.edit_message(2, "Edited narration.")
    assert state["chat_messages"][2]["content"] == "Edited narration."
    assert state["history"][-1] == "Edited narration."


def test_delete_last_turn_rolls_back(tmp_path):
    session = _make_session(tmp_path)
    _seed_two_turns(session)
    # chat = [intro(0), user(1), ai(2)], turn 1 → deleting the last ai rolls back.
    state = session.delete_message(2)
    assert state["turn"] == 0
    assert state["chat_messages"] == [{"role": "ai", "content": "Intro."}]


def test_delete_last_turn_reseats_swipes_for_new_last_turn(tmp_path):
    session = _make_session(tmp_path)
    _seed_two_turns(session)
    sm, sid = session.save_manager, session.active_save_id
    # Add a second player turn (turn 2) with its own swipe set.
    session.state["chat_messages"] += [
        {"role": "user", "content": "A2"},
        {"role": "ai", "content": "R2"},
    ]
    session.state["history"] += ["R2"]
    session.state["turn"] = 2
    sm.save_turn(sid, session.state, 2)
    session.begin_turn_swipes()

    # Delete the last ai (turn 2) → rolls back to turn 1, which must remain
    # regeneratable: swipe meta is present and points at turn 1.
    state = session.delete_message(len(session.state["chat_messages"]) - 1)
    assert state["turn"] == 1
    assert state["swipes"] == {"turn": 1, "active": 0, "count": 1}


def test_edit_last_turn_keeps_swipes(tmp_path):
    session = _make_session(tmp_path)
    _seed_two_turns(session)
    state = session.edit_message(2, "Edited narration.")
    # The edited generation becomes v0 and stays regeneratable.
    assert state["swipes"] == {"turn": 1, "active": 0, "count": 1}


def _compile_last_user(state):
    compiler = PromptCompiler()
    messages = compiler.compile(state)["messages"]
    users = [m for m in messages if m["role"] == "user"]
    return users[-1]["content"] if users else None


def test_nonempty_input_is_the_final_user_message(tmp_path):
    state = {"chat_messages": [{"role": "ai", "content": "Intro."}],
             "input_text": "I open the door.", "continue_prompt": "Keep going."}
    assert _compile_last_user(state) == "I open the door."


def test_empty_input_uses_continue_prompt_as_user_turn(tmp_path):
    state = {"chat_messages": [{"role": "ai", "content": "Intro."}],
             "input_text": "", "continue_prompt": "Advance the scene now."}
    # No player message, the continue prompt takes the final user slot.
    assert _compile_last_user(state) == "Advance the scene now."


def test_empty_input_without_configured_prompt_falls_back_to_default(tmp_path):
    state = {"chat_messages": [{"role": "ai", "content": "Intro."}], "input_text": ""}
    assert _compile_last_user(state) == PromptCompiler().resolve_macros(DEFAULT_CONTINUE_PROMPT, state)


def test_continue_prompt_store_roundtrip_and_state(tmp_path):
    session = _make_session(tmp_path)
    # Default when nothing is saved.
    assert session.save_manager.load_continue_prompt() == DEFAULT_CONTINUE_PROMPT
    session.update_continue_prompt("Time skips forward.")
    assert session.save_manager.load_continue_prompt() == "Time skips forward."
    # The live session picks it up so an empty send continues with the new text.
    assert session.state["continue_prompt"] == "Time skips forward."


def test_continue_turn_regenerates_as_continue(tmp_path):
    session = _make_session(tmp_path)
    _seed_two_turns(session)
    # A continue turn appends only an ai message (no user message).
    session.state["chat_messages"].append({"role": "ai", "content": "R-cont"})
    session.state["history"].append("R-cont")
    session.state["turn"] = 2
    session.save_manager.save_turn(session.active_save_id, session.state, 2)
    session.begin_turn_swipes()
    # The swipe manifest must record an empty input so regenerate stays a continue.
    manifest = session.save_manager.load_swipe_manifest(session.active_save_id)
    assert manifest["turn"] == 2 and manifest["user_input"] == ""


def test_delete_opening_scene_is_rejected(tmp_path):
    session = _make_session(tmp_path)
    session.state["chat_messages"] = [{"role": "ai", "content": "Intro."}]
    session.state["history"] = ["Intro."]
    session.state["turn"] = 0
    session.save_manager.save_turn(session.active_save_id, session.state, 0)
    try:
        session.delete_message(0)
        assert False, "expected deletion of the opening scene to be rejected"
    except ValueError:
        pass
