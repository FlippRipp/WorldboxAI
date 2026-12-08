"""Regression and integration tests for the wb_worldgen overhaul."""

import asyncio
import copy
import importlib.util
import json
import math
import os
import sys
import types
from pathlib import Path

import numpy as np
import pytest

_MOD_DIR = os.path.abspath(os.path.dirname(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_MOD_DIR, "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
if _MOD_DIR not in sys.path:
    sys.path.insert(0, _MOD_DIR)


def _load_backend():
    spec = importlib.util.spec_from_file_location(
        "wb_worldgen_backend_overhaul_test",
        os.path.join(_MOD_DIR, "backend.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(_REPO_ROOT, rel_path)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1 & 2. Intentional City & Overworld Maps + Compound Grouping
# ---------------------------------------------------------------------------

def test_authored_city_map_groups_school_compound_and_avoids_bloat():
    from wbworldgen.worldgen.generation.city_map import build_authored_city_map

    locations = [
        {"name": "St. Jude Academy", "category": "building", "region": "University Quarter",
         "description": "Gabled brick academy."},
        {"name": "Academy Gymnasium", "category": "building", "part_of": "St. Jude Academy",
         "relation": "adjacent", "region": "University Quarter"},
        {"name": "Academy Rooftop", "category": "landmark", "part_of": "St. Jude Academy",
         "relation": "adjacent", "region": "University Quarter"},
        {"name": "Headmaster Study", "category": "interior", "part_of": "St. Jude Academy",
         "relation": "inside"},
        {"name": "Harbor Customs House", "category": "building", "region": "Harborfront"},
        {"name": "Ironmarket Bazaar", "category": "settlement", "region": "Foundry Row"},
        {"name": "Old Wharf Inn", "category": "building", "region": "Harborfront"},
    ]
    compiled = {
        "regions": {
            "regions": [
                {"name": "University Quarter"},
                {"name": "Harborfront"},
                {"name": "Foundry Row"},
            ]
        }
    }
    res = build_authored_city_map({
        "compiled_world": compiled,
        "locations": locations,
        "seed": 42,
        "map_width": 1000.0,
        "map_height": 1000.0,
        "minutes_per_leg": 12.0,
    })
    nodes = res["nodes"]
    by_name = {n["name"]: n for n in nodes}

    # Zero generic filler nodes; Headmaster Study stays contained inside St. Jude Academy.
    assert set(by_name) == {
        "St. Jude Academy",
        "Academy Gymnasium",
        "Academy Rooftop",
        "Harbor Customs House",
        "Ironmarket Bazaar",
        "Old Wharf Inn",
    }
    academy = by_name["St. Jude Academy"]
    gym = by_name["Academy Gymnasium"]
    roof = by_name["Academy Rooftop"]

    assert academy.get("contained_locations")
    assert academy["contained_locations"][0]["name"] == "Headmaster Study"
    assert academy["compound_id"] == gym["compound_id"] == roof["compound_id"]

    d_gym = math.hypot(academy["x"] - gym["x"], academy["y"] - gym["y"])
    d_roof = math.hypot(academy["x"] - roof["x"], academy["y"] - roof["y"])
    far_dists = [
        math.hypot(academy["x"] - by_name[nm]["x"], academy["y"] - by_name[nm]["y"])
        for nm in ("Harbor Customs House", "Ironmarket Bazaar", "Old Wharf Inn")
    ]
    assert d_gym < 220.0
    assert d_roof < 220.0
    assert max(d_gym, d_roof) <= max(far_dists)
    assert res["config"]["minutes_per_leg"] == 12.0


def test_authored_overworld_map_places_named_sites_with_sea_lanes():
    from wbworldgen.worldgen.generation.overworld import build_authored_overworld_map
    from wbworldgen.terrain import biomes as _bm

    R = 64
    y_idx, x_idx = np.mgrid[0:R, 0:R]
    height = np.full((R, R), 0.6, dtype=np.float64)
    # Sea channel down the middle separating western mainland from eastern island
    water = np.zeros((R, R), dtype=bool)
    water[:, 28:38] = True
    height[water] = 0.2
    terrain = {
        "height": height,
        "slope": np.zeros((R, R), dtype=np.float64),
        "water": water,
        "biome": np.where(water, 0, _bm.GRASSLAND),
        "temperature": np.full((R, R), 0.5, dtype=np.float64),
        "sea_level": 0.35,
    }
    compiled = {
        "regions": {
            "regions": [
                {"name": "Western Reach", "description": "Green coast"},
                {"name": "Emerald Isle", "description": "Eastern offshore island"},
            ]
        }
    }
    locs = [
        {"name": "Solport Harbour", "category": "settlement", "region": "Western Reach"},
        {"name": "Beacon Ridge", "category": "landmark", "part_of": "Solport Harbour",
         "relation": "adjacent", "region": "Western Reach"},
        {"name": "Eastport Cay", "category": "settlement", "region": "Emerald Isle"},
    ]
    res = build_authored_overworld_map({
        "compiled_world": compiled,
        "locations": locs,
        "terrain": terrain,
        "seed": 7,
        "map_width": 1000.0,
        "map_height": 1000.0,
        "minutes_per_leg": 240.0,
    })
    names = {n["name"] for n in res["nodes"]}
    assert names == {"Solport Harbour", "Beacon Ridge", "Eastport Cay"}
    assert len(res["nodes"]) == 3  # no procedural filler bloat
    assert any(e.get("minutes", 0) >= 5 for e in res["edges"])
    assert any(e.get("kind") in ("sea_lane", "road", "compound") or e.get("minutes") for e in res["edges"])


# ---------------------------------------------------------------------------
# 3 & 5. Storyteller Model Default & v2 ConnectionRecord Dedup
# ---------------------------------------------------------------------------

def test_resolve_worldgen_model_defaults_to_storyteller_model():
    from wbworldgen.worldgen.services import resolve_worldgen_model

    llm = types.SimpleNamespace(
        storyteller_model="story-pro",
        reader_model="reader-small",
        module_balanced_model="bal-mid",
        module_fast_model="fast-tiny",
    )
    assert resolve_worldgen_model(llm) == "story-pro"
    assert resolve_worldgen_model(types.SimpleNamespace(llm=llm, settings=None)) == "story-pro"
    bal_settings = types.SimpleNamespace(get=lambda k: "balanced" if k == "world.generation_ai_model" else None)
    assert resolve_worldgen_model(llm, settings=bal_settings) == "reader-small"
    fast_settings = types.SimpleNamespace(get=lambda k: "fastest" if k == "world.generation_ai_model" else None)
    assert resolve_worldgen_model(llm, settings=fast_settings) == "fast-tiny"


def test_conn_endpoints_and_expand_dedups_v2_connections(tmp_path):
    from wbworldgen.worldgen import WorldBuilder, mapspace as _ms

    c_v2 = {
        "id": "c1",
        "from": {"map_id": "root", "node_id": "n0"},
        "to": {"map_id": "root__n0", "node_id": "sub0"},
    }
    assert _ms.conn_endpoints(c_v2) == (("root", "n0"), ("root__n0", "sub0"))

    wb = WorldBuilder(worlds_dir=str(tmp_path))
    wb.save_world("w1", {
        "seed_prompt": "city",
        "steps": {"map_generation": {"data": {
            "nodes": [
                {"id": "n0", "name": "Academy", "type": "building", "importance": 8, "x": 100, "y": 100}
            ],
            "edges": [],
        }, "approved": True}},
    })
    wd = copy.deepcopy(wb.compile_world(wb.load_world("w1")))

    async def fake_expand(*args, **kwargs):
        return {
            "map": {"map_id": "root__n0", "label": "Inside Academy", "level_type": "interior",
                    "parent_map_id": "root", "anchor_node_id": "n0",
                    "nodes": [{"id": "sub0", "name": "Foyer", "type": "room", "x": 10, "y": 10}],
                    "edges": [], "config": {"instant_travel": True}},
            "connections": [copy.deepcopy(c_v2), {**copy.deepcopy(c_v2), "id": "c1_dup"}],
        }

    wb._maps_expand = types.SimpleNamespace(expand=fake_expand)
    asyncio.run(wb.expand_node("w1", "root", "n0", world_data=wd, persist=False))
    # Only one connection kept between (root, n0) and (root__n0, sub0); disk untouched.
    assert len(wd["connections"]) == 1
    assert wb.get_child_map("w1", "root", "n0") is None


# ---------------------------------------------------------------------------
# 4. Start Location Concurrent Dedup, Cache & Save-Only Isolation
# ---------------------------------------------------------------------------

def test_start_pick_dedups_concurrent_calls_and_create_source_is_save_only(tmp_path):
    from wbworldgen.worldgen import WorldBuilder

    wbg = _load_backend()
    try:
        wb = WorldBuilder(worlds_dir=str(tmp_path / "worlds"))
        wb.save_world("demo", {
            "seed_prompt": "test world",
            "steps": {"map_generation": {"data": {
                "nodes": [{"id": "n0", "name": "Old Harbor", "type": "port",
                           "importance": 8, "description": "Salty docks", "x": 10, "y": 10}],
                "edges": [],
            }, "approved": True}},
        })
        wbg.world_builder = wb
        wbg._pick_start_recent.clear()
        wbg._pick_start_inflight.clear()
        wbg._pending_start_drafts.clear()

        calls = {"n": 0}

        async def fake_llm_pick(world_id, preference, llm, world_data=None, persist=True):
            assert persist is False
            calls["n"] += 1
            await asyncio.sleep(0.02)
            return {
                "node_id": "n0", "name": "Old Harbor", "type": "port",
                "layer_id": "root", "map_id": "root", "region": "",
                "revealed_node_ids": ["n0"],
                "_world_data_delta": copy.deepcopy(world_data) if isinstance(world_data, dict) else None,
            }

        wb.llm_pick_start_location = fake_llm_pick

        async def run_concurrent():
            return await asyncio.gather(
                wbg.pick_start_cached("demo", "by the docks", None),
                wbg.pick_start_cached("demo", "by the docks", None),
                wbg.pick_start_cached("demo", "by the docks", None),
            )

        r1, r2, r3 = asyncio.run(run_concurrent())
        assert calls["n"] == 1  # single flight across concurrent identical requests
        assert r1["node_id"] == r2["node_id"] == r3["node_id"] == "n0"

        # Save-only create_world_story_source leaves data/worlds/ untouched
        before_snapshot = wb.load_world("demo")
        save_world_dir = tmp_path / "saves" / "save_1" / "World"
        save_world_dir.mkdir(parents=True)

        class FakeMemory:
            def init_world_index(self, p): pass
            async def embed_world(self, *a, **kw): pass

        class FakeSessionManager:
            def __init__(self, root):
                self.data_dir = root
                self.state = {}

            def create_save(self, save_id, **kwargs):
                self.state = {
                    "save_id": save_id,
                    "active_save_id": save_id,
                    **kwargs,
                }
                return self.state

            def get_memory_path(self):
                return str(self.data_dir / "saves" / "save_1" / "memory")

        class FakeEngine:
            def __init__(self):
                self.llm = types.SimpleNamespace(mode="mock")
                self.memory = FakeMemory()

            def set_memory_path(self, path): pass

            async def ensure_memory(self): pass

        sm = FakeSessionManager(tmp_path)
        eng = FakeEngine()
        picked = asyncio.run(wbg.create_world_story_source(
            save_id="save_1",
            source_id="demo",
            start_preference="by the docks",
            session_manager=sm,
            engine=eng,
            start_location_node_id=None,
        ))
        assert picked["start_location"]["node_id"] == "n0"
        assert (save_world_dir / "world_data.json").is_file()
        assert wb.load_world("demo") == before_snapshot
    finally:
        wbg.world_builder = None
        wbg._pick_start_recent.clear()
        wbg._pick_start_inflight.clear()
        wbg._pending_start_drafts.clear()


# ---------------------------------------------------------------------------
# 6 & 11. Agent run_step Guard & Overhaul Lints
# ---------------------------------------------------------------------------

def test_agent_run_step_duplicate_guard_and_cap(tmp_path):
    from wbworldgen.worldgen import WorldBuilder, register_default_steps
    from wbworldgen.worldgen.agent import ToolContext, ToolError, invoke_tool

    wb = WorldBuilder(worlds_dir=str(tmp_path))
    register_default_steps(wb)
    wb.save_world("agent_w", {
        "seed_prompt": "modern school mystery",
        "steps": {"world_rules": {"data": {"genre": "Mystery", "tone": "Tense"}, "approved": True}},
    })

    async def fake_gen(step_id, ws, seed, user_note="", config=None):
        return {"genre": "Mystery", "tone": user_note or "Tense"}

    wb.generate_step = fake_gen
    ctx = ToolContext(builder=wb, world_id="agent_w")

    asyncio.run(invoke_tool(ctx, "run_step", {"step_id": "world_rules", "note": "note A"}))
    # Exact same inputs must be rejected
    with pytest.raises(ToolError, match="already ran with identical inputs"):
        asyncio.run(invoke_tool(ctx, "run_step", {"step_id": "world_rules", "note": "note A"}))

    # Distinct notes allowed up to 3 total runs
    asyncio.run(invoke_tool(ctx, "run_step", {"step_id": "world_rules", "note": "note B"}))
    asyncio.run(invoke_tool(ctx, "run_step", {"step_id": "world_rules", "note": "note C"}))
    with pytest.raises(ToolError, match="maximum of 3 runs"):
        asyncio.run(invoke_tool(ctx, "run_step", {"step_id": "world_rules", "note": "note D"}))


def test_lint_flags_placeholder_names_and_scattered_compounds():
    from wbworldgen.worldgen.agent.lints import lint_world

    compiled = {
        "world_format": 2,
        "root_map_id": "city",
        "maps": {
            "city": {
                "map_id": "city",
                "label": "Test City",
                "level_type": "city",
                "config": {"map_width": 1000.0, "map_height": 1000.0},
                "nodes": [
                    {"id": "n0", "name": "St. Jude Academy", "type": "building",
                     "x": 50.0, "y": 50.0, "region": "North"},
                    {"id": "n1", "name": "Academy Gym", "type": "building",
                     "part_of": "St. Jude Academy", "x": 900.0, "y": 900.0, "region": "South"},
                    {"id": "n2", "name": "Unnamed", "type": "building",
                     "x": 200.0, "y": 200.0, "region": "North"},
                ],
                "edges": [
                    {"from": "n0", "to": "n1"},
                    {"from": "n0", "to": "n2"},
                ],
            }
        },
        "connections": [],
    }
    report = lint_world(compiled)
    kinds = {p["kind"] for p in report["problems"]}
    assert "placeholder_name" in kinds
    assert "scattered_compound" in kinds


# ---------------------------------------------------------------------------
# 7 & 9. Zero-Latency Context, Route Hint, Turn-Stopped Prefetch,
#        Deepcopy Survival, Hidden Passage Rejection, & Time Tracker Sync
# ---------------------------------------------------------------------------

def test_zero_latency_context_route_hint_and_travel_time_handoff(tmp_path):
    wbg = _load_backend()
    tt = _load_module("wb_tt_overhaul_test", "modules/wb_time_tracker/backend.py")
    try:
        class SpyLLM:
            mode = "live"
            storyteller_model = "smart-x"
            def __init__(self):
                self.calls = 0
            async def simple_completion(self, *a, **kw):
                self.calls += 1
                return "{}"

        spy_llm = SpyLLM()
        sm = types.SimpleNamespace(
            data_dir=tmp_path,
            state={
                "world_id": "w_test",
                "active_save_id": "save1",
                "world_data": None,
            },
        )
        wd = {
            "world_format": 2,
            "root_map_id": "city",
            "maps": {
                "city": {
                    "map_id": "city", "label": "Kurogane", "level_type": "city",
                    "config": {"minutes_per_leg": 12},
                    "nodes": [
                        {"id": "n_a", "name": "St. Jude Academy", "type": "building",
                         "x": 100.0, "y": 100.0, "region": "University Quarter",
                         "description": "Main brick schoolhouse.", "additional_details": "Secret: cellar."},
                        {"id": "n_b", "name": "Academy Gymnasium", "type": "building",
                         "x": 130.0, "y": 100.0, "region": "University Quarter", "compound": "St. Jude",
                         "description": "Brick sports hall."},
                        {"id": "n_c", "name": "Old Wharf", "type": "port",
                         "x": 500.0, "y": 400.0, "region": "Harbor", "description": "Wooden piers."},
                        {"id": "n_hidden", "name": "", "type": "waypoint",
                         "x": 800.0, "y": 800.0, "region": "Harbor"},
                    ],
                    "edges": [
                        {"from": "n_a", "to": "n_b", "distance": 30.0},
                        {"from": "n_b", "to": "n_c", "distance": 476.0},
                    ],
                },
                "vault": {
                    "map_id": "vault", "label": "Secret Vault", "level_type": "interior",
                    "config": {"instant_travel": True},
                    "nodes": [{"id": "v1", "name": "Archive", "type": "room", "x": 10, "y": 10}],
                    "edges": [],
                },
            },
            "connections": [
                {
                    "id": "c_secret",
                    "from": {"map_id": "city", "node_id": "n_a"},
                    "to": {"map_id": "vault", "node_id": "v1"},
                    "kind": "trapdoor", "name": "Floor Grate", "hidden": True, "bidirectional": True,
                }
            ],
            "regions": {"regions": [{"name": "University Quarter", "terrain": "streets", "climate": "mild"}]},
        }
        sm.state["world_data"] = wd
        wbg._services = {
            "engine": types.SimpleNamespace(llm=spy_llm, memory=None),
            "session_manager": sm,
            "settings": types.SimpleNamespace(get=lambda k: {"world.travel_minutes_per_edge": 20, "world.backfill_per_turn": 0}.get(k)),
        }
        wbg.world_builder = types.SimpleNamespace(
            is_node_expandable=lambda *a, **kw: False,
        )

        # Deepcopied state simulates graph.py passing filtered copies
        state = {
            "world_id": "w_test",
            "active_save_id": "save1",
            "turn": 1,
            "input_text": "I walk over to Old Wharf.",
            "player_location_map_id": "city",
            "player_location_node_id": "n_a",
            "player_location_region": "University Quarter",
            "revealed_node_ids": ["n_a", "n_b", "n_c"],
            "world_data": copy.deepcopy(wd),
            "module_data": {},
        }

        ctx_res = asyncio.run(wbg.on_gather_context(state, None))
        assert spy_llm.calls == 0  # ZERO blocking pre-turn LLM calls
        ctx_str = ctx_res["context_string"]
        assert "<nearby_locations>" in ctx_str
        assert "<known_locations>" in ctx_str
        assert "<route_hint>" in ctx_str
        assert "Old Wharf" in ctx_str
        assert "Secret:" in ctx_str  # allowed inside Storyteller <storyteller_notes>

        # Hallucinated node_id and unrevealed hidden passage are refused
        bad_mut = asyncio.run(wbg.on_mutate_state({
            "player_location_node_id": "hallucinated_place",
            "player_passage": "c_secret",
            "newly_rumored_locations": "Old Wharf",
        }, state, None))
        assert "player_location_node_id" not in bad_mut

        # Discovering hidden passage sets world_data dirty and survives deepcopy!
        disc = asyncio.run(wbg.on_mutate_state({"discover_passage": "c_secret"}, state, None))
        assert "world_data" in disc
        assert disc["world_data"]["connections"][0]["hidden"] is False

        # Start journey to Old Wharf & advance 15 min -> check Time Tracker handoff
        mut1 = asyncio.run(wbg.on_mutate_state({
            "player_location_node_id": "n_c",
            "travel_minutes_covered": 15,
        }, state, None))
        state.setdefault("module_data", {})["wb_worldgen"] = copy.deepcopy(mut1["module_data"]["wb_worldgen"])
        assert state["module_data"]["wb_worldgen"]["last_travel_minutes_delta"] == 15
        assert state["module_data"]["wb_worldgen"]["last_travel_turn"] == 1

        tt_res = asyncio.run(tt.on_mutate_state({"time_elapsed_minutes": 0}, state, None))
        assert tt_res["module_data"]["wb_time_tracker"]["last_elapsed_minutes"] == 15

        # travel_cancelled clears journey
        cancel_res = asyncio.run(wbg.on_mutate_state({"travel_cancelled": True}, state, None))
        assert cancel_res["module_data"]["wb_worldgen"]["travel"] is None

        # on_turn_stopped queues undetailed waypoints along multi-segment itinerary
        queued_calls = []
        original_queue = wbg._rt_backfill.queue_backfill
        try:
            wbg._rt_backfill.queue_backfill = lambda h, s, nids, front=False: queued_calls.append(list(nids))
            state["module_data"]["wb_worldgen"]["travel"] = {
                "destination_node_id": "n_hidden",
                "waypoint_cursor": 0,
                "itinerary": {
                    "segments": [{"kind": "route", "map_id": "city", "nodes": ["n_a", "n_hidden"], "leg_ee": [1.0]}]
                },
            }
            asyncio.run(wbg.on_turn_stopped(state, None, "completed"))
            assert any("n_hidden" in q for q in queued_calls)
        finally:
            wbg._rt_backfill.queue_backfill = original_queue
    finally:
        wbg._backfill_reset()
        wbg.world_builder = None
        wbg._services = None


# ---------------------------------------------------------------------------
# 8. SaveManager World/world_data.json Snapshot & Rollback
# ---------------------------------------------------------------------------

def test_save_manager_persists_and_rolls_back_world_data(tmp_path):
    from backend.engine.save_manager import SaveManager

    sm = SaveManager(str(tmp_path))
    wd_turn1 = {
        "world_format": 2,
        "root_map_id": "root",
        "maps": {"root": {"map_id": "root", "nodes": [{"id": "n0", "name": "Turn 1 Town"}], "edges": []}},
        "connections": [],
    }
    state1 = {
        "world_id": "w1",
        "world_data": copy.deepcopy(wd_turn1),
        "history": ["Turn 1"],
        "characters": {},
        "module_data": {},
    }
    sm.create_new_save("save1", [], state1)
    sm.save_turn("save1", state1, 1)

    wd_turn2 = copy.deepcopy(wd_turn1)
    wd_turn2["maps"]["root"]["nodes"].append({"id": "n1", "name": "Turn 2 Suburb"})
    state2 = copy.deepcopy(state1)
    state2["world_data"] = wd_turn2
    state2["history"].append("Turn 2")
    sm.save_turn("save1", state2, 2)

    world_file = tmp_path / "saves" / "save1" / "World" / "world_data.json"
    assert len(json.loads(world_file.read_text(encoding="utf-8"))["maps"]["root"]["nodes"]) == 2

    restored = sm.undo_turn("save1", 1)
    assert restored["core"]["metadata"]["turn"] == 1
    rolled_nodes = json.loads(world_file.read_text(encoding="utf-8"))["maps"]["root"]["nodes"]
    assert [n["name"] for n in rolled_nodes] == ["Turn 1 Town"]


# ---------------------------------------------------------------------------
# 10 & 12. Chaikin Y Formula & Public RAG Secret Exclusion
# ---------------------------------------------------------------------------

def test_roads_chaikin_y_symmetry():
    from wbworldgen.worldgen.roads import _chaikin

    pts = [(0.0, 0.0), (50.0, 50.0), (100.0, 0.0)]
    smoothed = _chaikin(pts, iterations=2)
    # Endpoints anchored and left-right mirror preserves Y symmetry exactly
    assert smoothed[0] == (0.0, 0.0)
    assert smoothed[-1] == (100.0, 0.0)
    for left, right in zip(smoothed, reversed(smoothed)):
        assert abs(left[1] - right[1]) < 1e-9
    assert max(p[1] for p in smoothed) > 20.0


def test_public_rag_excludes_storyteller_notes(tmp_path):
    from backend.engine.memory import MemoryManager
    from wbruntime.sync import node_world_entry
    from wbworldgen.worldgen.expansion.maps_expand import map_world_entries
    from wbworldgen.worldgen.expansion.sites import site_world_entries

    node = {
        "id": "n0", "name": "Red Keep", "type": "castle",
        "description": "Towers above the bay.",
        "additional_details": "Secret: smuggler cistern underneath.",
    }
    wd = {
        "world_format": 2, "root_map_id": "root",
        "maps": {"root": {"map_id": "root", "label": "Overworld", "nodes": [node], "edges": []}},
        "connections": [],
    }
    mm = MemoryManager(str(tmp_path / "mem"), embedding_dim=3)
    entries = mm._build_world_entries(wd)
    node_entry = node_world_entry(wd, node)
    child_entries = map_world_entries(
        {"map_id": "sub", "label": "Keep", "level_type": "interior", "nodes": [node]},
        [], maps_by_id={"sub": {"label": "Keep"}},
    )
    site_entries = site_world_entries("n0", {
        "name": "Red Keep", "layout_summary": "Courtyard.",
        "sub_locations": [{"id": "s1", "name": "Cistern", "type": "cellar",
                           "description": "Damp stone.", "additional_details": "Secret: trapdoor."}],
    })
    for blob in (entries, [node_entry], child_entries, site_entries):
        joined = "\n".join(e["text"] for e in blob)
        assert "Storyteller notes:" not in joined
        assert "Secret:" not in joined
