"""Tests for backend/engine/world_shared.py (cross-system geography helpers)."""

from backend.engine import world_shared as ws


def _sample_world():
    return {
        "world_format": 2,
        "root_map_id": "overworld",
        "rules": {
            "genre": "Urban Mystery",
            "tone": "Tense",
            "magic_level": "Low",
            "tech_era": "Modern",
            "lethality": 6,
            "custom_rules": ["No cell reception underground"],
        },
        "lore": {
            "world_name": "Kurogane Ward",
            "premise": "A rain-slick port city hiding an occult research institute.",
            "central_conflict": "The Ward Syndicate covers up disappearances at St. Jude.",
        },
        "regions": {
            "regions": [
                {
                    "name": "University Quarter",
                    "terrain": "Cobblestone walkways and brick quadrangles",
                    "climate": "Overcast coastal autumn",
                    "factions": ["Student Council", "Night Watch"],
                },
                {
                    "name": "Harborfront",
                    "terrain": "Wet concrete piers and cargo cranes",
                    "climate": "Foggy",
                    "factions": ["Dockworkers Union"],
                },
            ]
        },
        "maps": {
            "overworld": {
                "map_id": "overworld",
                "label": "Kurogane City",
                "level_type": "city",
                "generator_id": "city_roadnet",
                "config": {"minutes_per_leg": 12},
                "nodes": [
                    {
                        "id": "n_school",
                        "name": "St. Jude Academy",
                        "type": "building",
                        "x": 100.0,
                        "y": 100.0,
                        "region": "University Quarter",
                        "importance": 8,
                        "compound": "St. Jude Academy",
                        "description": "Red-brick main building framed by ginkgo trees.",
                        "additional_details": "Secret: the basement boiler room conceals a ritual seal.",
                    },
                    {
                        "id": "n_gym",
                        "name": "The Academy Gymnasium",
                        "type": "building",
                        "x": 140.0,
                        "y": 100.0,
                        "region": "University Quarter",
                        "importance": 6,
                        "compound": "St. Jude Academy",
                        "description": "High-roofed sports hall across the quadrangle.",
                    },
                    {
                        "id": "n_harbor",
                        "name": "Pier Seven",
                        "type": "port",
                        "x": 700.0,
                        "y": 500.0,
                        "region": "Harborfront",
                        "importance": 7,
                        "description": "Rusting cargo berths beside dark breakwater.",
                    },
                ],
                "edges": [
                    {"from": "n_school", "to": "n_gym", "distance": 40.0},
                    {"from": "n_gym", "to": "n_harbor", "distance": 688.0},
                ],
            },
            "school_int": {
                "map_id": "school_int",
                "label": "Inside St. Jude",
                "level_type": "interior",
                "generator_id": "interior",
                "parent_map_id": "overworld",
                "anchor_node_id": "n_school",
                "config": {"instant_travel": True},
                "nodes": [
                    {"id": "s_lobby", "name": "Main Foyer", "type": "room", "x": 10.0, "y": 10.0},
                    {"id": "s_roof", "name": "School Rooftop", "type": "roof", "x": 10.0, "y": 2.0},
                ],
                "edges": [{"from": "s_lobby", "to": "s_roof", "distance": 8.0}],
            },
        },
        "connections": [
            {
                "id": "c_gate",
                "from": {"map_id": "school_int", "node_id": "s_lobby"},
                "to": {"map_id": "overworld", "node_id": "n_school"},
                "kind": "door",
                "name": "Academy Front Steps",
                "bidirectional": True,
                "hidden": False,
                "travel": {"mode": "instant"},
            },
            {
                "id": "c_secret_tunnel",
                "from": {"map_id": "school_int", "node_id": "s_lobby"},
                "to": {"map_id": "overworld", "node_id": "n_harbor"},
                "kind": "tunnel",
                "name": "Smuggler Storm Drain",
                "bidirectional": True,
                "hidden": True,
                "travel": {"mode": "journey", "minutes": 5},
            },
        ],
    }


def _sample_state():
    return {
        "world_data": _sample_world(),
        "player_location_map_id": "school_int",
        "player_location_node_id": "s_lobby",
        "player_location_region": "University Quarter",
        "revealed_node_ids": ["s_lobby", "s_roof", "n_school", "n_gym"],
        "module_data": {
            "wb_worldgen": {
                "visited_node_ids": ["s_lobby", "n_school"],
                "rumored_node_ids": {"n_harbor": "smuggling chatter at midnight"},
            },
            "wb_time_tracker": {
                "clock": {"year": 2026, "month": 10, "day": 14, "hour": 19, "minute": 30},
            },
        },
    }


def test_join_key_and_resolve_node_reference():
    assert ws.join_key("  The  Academy Gymnasium ") == "academy gymnasium"
    assert ws.join_key("A Quiet Shrine") == "quiet shrine"

    wd = _sample_world()
    assert ws.resolve_node_reference(wd, "n_gym") == ("overworld", "n_gym")
    assert ws.resolve_node_reference(wd, "Academy Gymnasium") == ("overworld", "n_gym")
    assert ws.resolve_node_reference(wd, "st. jude academy") == ("overworld", "n_school")
    assert ws.resolve_node_reference(wd, "nonexistent") == (None, None)


def test_compass_direction_and_neighbors_scale_minutes():
    assert ws.compass_direction(0, 0, 10, 0) == "east"
    assert ws.compass_direction(0, 0, 0, -10) == "north"
    assert ws.compass_direction(0, 0, -10, 10) == "southwest"

    wd = _sample_world()
    nbs = ws.neighbors_of(wd, "overworld", "n_school")
    assert len(nbs) == 1
    assert nbs[0]["id"] == "n_gym"
    assert nbs[0]["direction"] == "east"
    # Shorter leg than city avg (364) still clamps to >= 1.0 min
    assert nbs[0]["est_minutes"] >= 1.0


def test_shortest_path_crosses_hierarchy_and_excludes_hidden():
    wd = _sample_world()
    path = ws.shortest_path(wd, "school_int", "s_roof", "n_harbor", include_hidden=False)
    assert path is not None
    kinds = [s["kind"] for s in path["segments"]]
    assert kinds == ["route", "connection", "route"]
    assert path["segments"][1]["connection_id"] == "c_gate"
    assert path["segments"][2]["nodes"] == ["n_school", "n_gym", "n_harbor"]

    # Hidden shortcut is ignored unless include_hidden=True
    assert path["segments"][1]["connection_id"] != "c_secret_tunnel"
    secret_path = ws.shortest_path(wd, "school_int", "s_lobby", "n_harbor", include_hidden=True)
    assert secret_path["segments"][0]["connection_id"] == "c_secret_tunnel"


def test_knowledge_sets_three_tier_and_legacy_fallback():
    state = _sample_state()
    visited, known, rumored = ws.knowledge_sets(state)
    assert visited == {"s_lobby", "n_school"}
    assert known == {"s_roof", "n_gym"}
    assert rumored == {"n_harbor": "smuggling chatter at midnight"}

    legacy_state = {
        "player_location_node_id": "n_school",
        "revealed_node_ids": ["n_school", "n_gym"],
        "module_data": {},
    }
    v2, k2, r2 = ws.knowledge_sets(legacy_state)
    assert v2 == {"n_school"}
    assert k2 == {"n_gym"}
    assert r2 == {}


def test_format_blocks_and_image_scene_setting_keep_secrets_private():
    state = _sample_state()
    geo = ws.format_world_geography_block(state)
    assert "<world_geography>" in geo
    assert "Main Foyer" in geo
    assert "[visited]" in geo and "[known]" in geo and "[rumored]" in geo
    assert "Secret:" not in geo

    # Move player to St. Jude Academy where additional_details has a "Secret:"
    state["player_location_map_id"] = "overworld"
    state["player_location_node_id"] = "n_school"
    img_setting = ws.format_scene_setting_for_image(state)
    assert "St. Jude Academy" in img_setting
    assert "Red-brick main building" in img_setting
    assert "University Quarter" in img_setting
    assert "19:30 (evening)" in img_setting
    assert "boiler room" not in img_setting
    assert "Secret:" not in img_setting

    jev = ws.world_summary_for_jev(state)
    assert jev["node_name"] == "St. Jude Academy"
    assert jev["genre"] == "Urban Mystery"
    assert "Secret:" not in str(jev)
