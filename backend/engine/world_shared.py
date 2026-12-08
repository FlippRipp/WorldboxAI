"""Read-only shared world/geography helpers for the core engine and sibling modules.

Mirrors ``backend/engine/director_shared.py`` so ``graph.py``, ``prompt_pipeline.py``,
``jev_tasks.py``, and sibling modules (``wb_plot_director``, ``wb_npc_system``,
``wb_time_tracker``, ``wb_image_gen``, ``wb_core_rpg``) can inspect ``world_data``
and ``wb_worldgen`` state without importing anything from ``modules/wb_worldgen``.

All functions here are pure, read-only, absent-tolerant, and impose NO character
or list truncation caps on LLM context outputs.
"""
from __future__ import annotations

import heapq
import math
import re
from typing import Any

from backend.engine.director_shared import (
    format_clock_text,
    get_time_clock,
)

ROOT_MAP_ID = "root"

_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)


def join_key(name: Any) -> str:
    """Case-, whitespace-, and leading-article-tolerant key for name joins."""
    cleaned = " ".join(str(name or "").strip().lower().split())
    if not cleaned:
        return ""
    stripped = _LEADING_ARTICLE_RE.sub("", cleaned).strip()
    return stripped or cleaned


def maps_by_id(world_data: dict | None) -> dict[str, dict]:
    """Return ``{map_id: MapRecord}`` from v2 ``world_data['maps']`` or legacy shapes."""
    if not isinstance(world_data, dict):
        return {}
    maps = world_data.get("maps")
    if isinstance(maps, dict) and maps:
        return maps
    out: dict[str, dict] = {}
    root_map = world_data.get("map")
    if isinstance(root_map, dict) and root_map.get("nodes"):
        out[ROOT_MAP_ID] = {
            "map_id": ROOT_MAP_ID,
            "label": (world_data.get("lore") or {}).get("world_name") or "World",
            "level_type": "world",
            **root_map,
        }
    for layer in world_data.get("map_layers") or []:
        if not isinstance(layer, dict):
            continue
        lid = layer.get("layer_id") or layer.get("map_id")
        lmap = layer.get("map") or {}
        if lid and isinstance(lmap, dict):
            out[lid] = {
                "map_id": lid,
                "label": layer.get("name") or lid,
                "level_type": layer.get("layer_type") or "world",
                "description": layer.get("description") or "",
                **lmap,
            }
    return out


def get_map(world_data: dict | None, map_id: str | None) -> dict | None:
    if not map_id:
        return None
    return maps_by_id(world_data).get(map_id)


def root_map_id(world_data: dict | None) -> str:
    if not isinstance(world_data, dict):
        return ROOT_MAP_ID
    rid = world_data.get("root_map_id")
    if rid and rid in maps_by_id(world_data):
        return rid
    maps = maps_by_id(world_data)
    if ROOT_MAP_ID in maps:
        return ROOT_MAP_ID
    return next(iter(maps), ROOT_MAP_ID)


def player_map_id(state: dict | None) -> str:
    if not isinstance(state, dict):
        return ROOT_MAP_ID
    mid = state.get("player_location_map_id") or state.get("player_location_layer_id")
    if mid:
        return str(mid)
    return root_map_id(state.get("world_data"))


def node_index(world_data: dict | None) -> dict[str, dict]:
    """Return ``{node_id: node_dict}`` across all maps."""
    out: dict[str, dict] = {}
    for record in maps_by_id(world_data).values():
        for node in record.get("nodes") or []:
            nid = node.get("id")
            if nid:
                out[nid] = node
    return out


def map_of_node(world_data: dict | None, node_id: str | None) -> str | None:
    if not node_id:
        return None
    for mid, record in maps_by_id(world_data).items():
        for node in record.get("nodes") or []:
            if node.get("id") == node_id:
                return mid
    return None


def breadcrumb(world_data: dict | None, map_id: str | None) -> list[dict]:
    """Hierarchy chain from root down to ``map_id`` (cycle-guarded)."""
    maps = maps_by_id(world_data)
    chain: list[dict] = []
    seen: set[str] = set()
    cur = map_id
    while cur and cur not in seen and cur in maps:
        seen.add(cur)
        rec = maps[cur]
        chain.append(rec)
        cur = rec.get("parent_map_id")
    chain.reverse()
    return chain


def children_by_anchor(world_data: dict | None) -> dict[tuple[str, str], list[str]]:
    """Return ``{(parent_map_id, anchor_node_id): [child_map_id, ...]}``."""
    out: dict[tuple[str, str], list[str]] = {}
    for mid, rec in maps_by_id(world_data).items():
        pmid = rec.get("parent_map_id")
        anchor = rec.get("anchor_node_id")
        if pmid and anchor:
            out.setdefault((pmid, anchor), []).append(mid)
    return out


def connections_from(
    world_data: dict | None,
    map_id: str,
    node_id: str | None = None,
    *,
    include_hidden: bool = False,
) -> list[dict]:
    """Return connection views reachable from ``map_id`` (or ``(map_id, node_id)``).

    Each item is ``{"connection": conn, "near": {map_id, node_id}, "far": {map_id, node_id}}``.
    Handles bidirectional connections whose both endpoints sit on ``map_id`` cleanly
    without pinning ``near`` to ``from`` when querying from ``to``.
    """
    if not isinstance(world_data, dict):
        return []
    views: list[dict] = []
    for c in world_data.get("connections") or []:
        if not isinstance(c, dict):
            continue
        if not include_hidden and c.get("hidden"):
            continue
        frm = c.get("from") or {}
        to = c.get("to") or {}
        bidir = c.get("bidirectional", True)

        if frm.get("map_id") == map_id and (node_id is None or frm.get("node_id") == node_id):
            views.append({"connection": c, "near": frm, "far": to})
        if bidir and to.get("map_id") == map_id and (node_id is None or to.get("node_id") == node_id):
            # Avoid duplicating a self-loop on the exact same node.
            if not (frm.get("map_id") == map_id and frm.get("node_id") == to.get("node_id")):
                views.append({"connection": c, "near": to, "far": frm})
    return views


def _level_config_for_map(map_record: dict | None, world_data: dict | None) -> dict:
    if not isinstance(map_record, dict) or not isinstance(world_data, dict):
        return {}
    ltype = (map_record.get("level_type") or "").strip().lower()
    levels = ((world_data.get("hierarchy") or {}).get("levels") or [])
    for lv in levels:
        if isinstance(lv, dict) and (lv.get("level_type") or "").strip().lower() == ltype:
            return lv
    return {}


def default_minutes_per_leg(
    map_record: dict | None,
    world_data: dict | None = None,
    fallback_minutes: float = 60.0,
) -> float:
    """In-world minutes to traverse one average edge on ``map_record``.

    Respects explicit ``config.instant_travel``, ``fallback_minutes <= 0`` (the user's
    global instant-travel override), explicit ``config.minutes_per_leg``, hierarchy
    level ``minutes_per_leg``, and sensible scale defaults by generator / level_type.
    """
    if fallback_minutes is not None and float(fallback_minutes) <= 0.0:
        return 0.0
    if not isinstance(map_record, dict):
        return float(fallback_minutes if fallback_minutes is not None else 60.0)
    cfg = map_record.get("config") or {}
    if cfg.get("instant_travel"):
        return 0.0
    gen_id = (map_record.get("generator_id") or "").strip().lower()
    ltype = (map_record.get("level_type") or "").strip().lower()
    if gen_id == "interior" or ltype in ("interior", "room", "rooms", "building", "floor", "chamber"):
        return 0.0

    explicit_cfg = cfg.get("minutes_per_leg")
    if isinstance(explicit_cfg, (int, float)) and not isinstance(explicit_cfg, bool):
        return max(0.0, float(explicit_cfg))

    lv = _level_config_for_map(map_record, world_data)
    explicit_lv = lv.get("minutes_per_leg")
    if isinstance(explicit_lv, (int, float)) and not isinstance(explicit_lv, bool):
        return max(0.0, float(explicit_lv))

    if ltype in ("campus", "compound", "grounds", "block"):
        return 3.0
    if gen_id == "city_roadnet" or ltype in ("city", "town", "village", "district", "neighborhood", "station", "settlement"):
        return 12.0
    if ltype in ("region", "province", "valley", "island", "shire", "county"):
        return 120.0
    if ltype in ("star_system", "solar_system", "galaxy", "sector", "system", "system_graph", "cluster"):
        return 1440.0
    if ltype in ("planet", "continent", "world", "realm", "surface", "overworld"):
        fb = float(fallback_minutes if fallback_minutes is not None else 60.0)
        return fb if fb != 60.0 else 240.0
    return float(fallback_minutes if fallback_minutes is not None else 60.0)


def _map_avg_edge_length(map_record: dict) -> tuple[dict[str, tuple[float, float]], float]:
    coords = {
        n.get("id"): (float(n.get("x", 0.0) or 0.0), float(n.get("y", 0.0) or 0.0))
        for n in (map_record.get("nodes") or [])
        if n.get("id")
    }
    lengths: list[float] = []
    for e in map_record.get("edges") or []:
        dist = e.get("distance")
        if not dist:
            x1, y1 = coords.get(e.get("from"), (0.0, 0.0))
            x2, y2 = coords.get(e.get("to"), (0.0, 0.0))
            dist = math.hypot(x1 - x2, y1 - y2) or 1.0
        lengths.append(float(dist))
    avg = sum(lengths) / len(lengths) if lengths else 1.0
    return coords, (avg if avg > 0 else 1.0)


def edge_minutes(
    map_record: dict,
    edge: dict,
    coords: dict[str, tuple[float, float]],
    avg_dist: float,
    world_data: dict | None = None,
    fallback_minutes: float = 60.0,
) -> float:
    mpl = default_minutes_per_leg(map_record, world_data, fallback_minutes=fallback_minutes)
    if mpl <= 0.0:
        return 0.0
    dist = edge.get("distance")
    if not dist:
        x1, y1 = coords.get(edge.get("from"), (0.0, 0.0))
        x2, y2 = coords.get(edge.get("to"), (0.0, 0.0))
        dist = math.hypot(x1 - x2, y1 - y2) or 1.0
    return max(1.0, (float(dist) / (avg_dist or 1.0)) * mpl)


def connection_minutes(connection: dict, fallback_minutes: float = 60.0) -> float:
    travel = connection.get("travel") or {}
    if isinstance(travel.get("minutes"), (int, float)) and not isinstance(travel.get("minutes"), bool):
        return max(0.0, float(travel["minutes"]))
    if travel.get("mode") == "journey":
        try:
            turns = max(1, int(travel.get("turns", 1)))
        except (TypeError, ValueError):
            turns = 1
        step = max(30.0, float(fallback_minutes or 60.0))
        return float(turns) * step
    return 0.0


def compass_direction(x1: float, y1: float, x2: float, y2: float) -> str:
    """8-point compass direction from (x1, y1) to (x2, y2); y grows southward."""
    dx = float(x2 or 0.0) - float(x1 or 0.0)
    dy = float(y2 or 0.0) - float(y1 or 0.0)
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return "nearby"
    angle = math.degrees(math.atan2(-dy, dx))
    if -22.5 <= angle < 22.5:
        return "east"
    if 22.5 <= angle < 67.5:
        return "northeast"
    if 67.5 <= angle < 112.5:
        return "north"
    if 112.5 <= angle < 157.5:
        return "northwest"
    if angle >= 157.5 or angle < -157.5:
        return "west"
    if -157.5 <= angle < -112.5:
        return "southwest"
    if -112.5 <= angle < -67.5:
        return "south"
    return "southeast"


def neighbors_of(
    world_data: dict | None,
    map_id: str | None,
    node_id: str | None,
    *,
    fallback_minutes: float = 60.0,
) -> list[dict]:
    """Return 1-hop same-map adjacent nodes with compass direction and distance."""
    rec = get_map(world_data, map_id)
    if rec is None or not node_id:
        return []
    nodes_by_id = {n.get("id"): n for n in (rec.get("nodes") or []) if n.get("id")}
    origin = nodes_by_id.get(node_id)
    if origin is None:
        return []
    coords, avg_dist = _map_avg_edge_length(rec)
    ox = float(origin.get("x", 0.0) or 0.0)
    oy = float(origin.get("y", 0.0) or 0.0)

    seen_ids: set[str] = set()
    out: list[dict] = []
    for e in rec.get("edges") or []:
        fr, to = e.get("from"), e.get("to")
        if fr == node_id:
            other_id = to
        elif to == node_id:
            other_id = fr
        else:
            continue
        if not other_id or other_id == node_id or other_id in seen_ids:
            continue
        nb = nodes_by_id.get(other_id)
        if nb is None:
            continue
        seen_ids.add(other_id)
        dist = e.get("distance")
        if not dist:
            nx, ny = coords.get(other_id, (ox, oy))
            dist = math.hypot(ox - nx, oy - ny)
        est_min = edge_minutes(rec, e, coords, avg_dist, world_data, fallback_minutes=fallback_minutes)
        out.append({
            "id": other_id,
            "name": nb.get("name") or "",
            "type": nb.get("type") or "location",
            "kind": nb.get("kind") or "",
            "region": nb.get("region") or "",
            "direction": compass_direction(ox, oy, nb.get("x", ox), nb.get("y", oy)),
            "distance": round(float(dist or 0.0), 2),
            "est_minutes": round(est_min, 1),
            "description": nb.get("description") or "",
            "label_description": nb.get("label_description") or "",
            "importance": nb.get("importance") or 0,
            "compound": nb.get("compound") or "",
            "edge_kind": e.get("kind") or "",
        })
    out.sort(key=lambda item: (not bool(item["name"]), item["distance"], item["name"].lower()))
    return out


def shortest_path(
    world_data: dict | None,
    start_map: str | None,
    start_node: str | None,
    goal_node: str | None,
    *,
    include_hidden: bool = False,
    fallback_minutes: float = 60.0,
) -> dict | None:
    """Cross-map shortest path weighted by estimated travel minutes.

    Falls back to topological edge-equivalents when all edge minutes are 0 (e.g.
    global instant travel mode) while still returning both ``total_minutes`` and
    ``ee_total``.
    """
    if not isinstance(world_data, dict) or not start_node or not goal_node:
        return None
    s_map = start_map or map_of_node(world_data, start_node)
    g_map = map_of_node(world_data, goal_node)
    if not s_map or not g_map:
        return None
    start = (s_map, start_node)
    goal = (g_map, goal_node)
    if start == goal:
        return None

    adj: dict[tuple[str, str], list[tuple[tuple[str, str], float, float, str | None]]] = {}
    for mid, rec in maps_by_id(world_data).items():
        coords, avg_dist = _map_avg_edge_length(rec)
        mpl = default_minutes_per_leg(rec, world_data, fallback_minutes=fallback_minutes)
        ee_factor = 0.0 if mpl <= 0.0 else (1.0 / avg_dist)
        for e in rec.get("edges") or []:
            fr, to = e.get("from"), e.get("to")
            if not fr or not to:
                continue
            dist = e.get("distance")
            if not dist:
                x1, y1 = coords.get(fr, (0.0, 0.0))
                x2, y2 = coords.get(to, (0.0, 0.0))
                dist = math.hypot(x1 - x2, y1 - y2) or 1.0
            ee = float(dist) * ee_factor
            mins = edge_minutes(rec, e, coords, avg_dist, world_data, fallback_minutes=fallback_minutes)
            weight = mins if fallback_minutes != 0 else 0.0
            adj.setdefault((mid, fr), []).append(((mid, to), weight, ee, None))
            adj.setdefault((mid, to), []).append(((mid, fr), weight, ee, None))
        for view in connections_from(world_data, mid, include_hidden=include_hidden):
            c = view["connection"]
            near, far = view["near"], view["far"]
            if not near.get("node_id") or not far.get("node_id"):
                continue
            travel = c.get("travel") or {}
            c_ee = 0.0
            if travel.get("mode") == "journey":
                try:
                    c_ee = float(max(1, int(travel.get("turns", 1))))
                except (TypeError, ValueError):
                    c_ee = 1.0
            c_min = connection_minutes(c, fallback_minutes=fallback_minutes)
            adj.setdefault((mid, near["node_id"]), []).append(
                ((far.get("map_id"), far["node_id"]), c_min, c_ee, c.get("id"))
            )

    if start not in adj:
        return None

    dist_w: dict[tuple[str, str], tuple[float, int]] = {start: (0.0, 0)}
    prev: dict[tuple[str, str], tuple[tuple[str, str], str | None, float, float]] = {}
    pq: list[tuple[float, int, tuple[str, str]]] = [(0.0, 0, start)]
    visited: set[tuple[str, str]] = set()
    while pq:
        w, hops, v = heapq.heappop(pq)
        if v in visited:
            continue
        visited.add(v)
        if v == goal:
            break
        for nb, edge_w, edge_ee, conn_id in adj.get(v, []):
            nw = (w + edge_w, hops + 1)
            if nw < dist_w.get(nb, (float("inf"), 10 ** 9)):
                dist_w[nb] = nw
                prev[nb] = (v, conn_id, edge_ee, edge_w)
                heapq.heappush(pq, (nw[0], nw[1], nb))
    if goal not in visited:
        return None

    steps = []
    v = goal
    while v != start:
        p, conn_id, edge_ee, edge_w = prev[v]
        steps.append((v, conn_id, edge_ee, edge_w))
        v = p
    steps.reverse()

    segments: list[dict] = []
    ee_total = 0.0
    total_minutes = 0.0
    for (mid, nid), conn_id, edge_ee, edge_w in steps:
        ee_total += edge_ee
        total_minutes += edge_w
        if conn_id is not None:
            pv = _seg_end(segments, start)
            segments.append({
                "kind": "connection",
                "connection_id": conn_id,
                "from": {"map_id": pv[0], "node_id": pv[1]},
                "to": {"map_id": mid, "node_id": nid},
                "ee": edge_ee,
                "minutes": edge_w,
            })
        else:
            last = segments[-1] if segments else None
            if last is None or last["kind"] != "route" or last["map_id"] != mid:
                pv = _seg_end(segments, start)
                segments.append({
                    "kind": "route",
                    "map_id": mid,
                    "nodes": [pv[1], nid],
                    "leg_ee": [edge_ee],
                    "leg_minutes": [edge_w],
                })
            else:
                last["nodes"].append(nid)
                last["leg_ee"].append(edge_ee)
                last["leg_minutes"].append(edge_w)

    return {
        "segments": segments,
        "ee_total": ee_total,
        "total_minutes": round(total_minutes, 1),
        "destination_map_id": g_map,
        "destination_node_id": goal_node,
    }


def _seg_end(segments: list[dict], start: tuple[str, str]) -> tuple[str, str]:
    if not segments:
        return start
    last = segments[-1]
    if last["kind"] == "route":
        return (last["map_id"], last["nodes"][-1])
    return (last["to"]["map_id"], last["to"]["node_id"])


def all_named_nodes(
    world_data: dict | None,
    *,
    allowed_ids: set[str] | None = None,
    map_id: str | None = None,
) -> list[dict]:
    """Return every named node across all maps (or on ``map_id``)."""
    out: list[dict] = []
    for mid, rec in maps_by_id(world_data).items():
        if map_id is not None and mid != map_id:
            continue
        mlabel = rec.get("label") or mid
        ltype = rec.get("level_type") or "world"
        for node in rec.get("nodes") or []:
            nid = node.get("id")
            name = (node.get("name") or "").strip()
            if not nid or not name:
                continue
            if allowed_ids is not None and nid not in allowed_ids:
                continue
            out.append({
                "node_id": nid,
                "map_id": mid,
                "map_label": mlabel,
                "level_type": ltype,
                "name": name,
                "type": node.get("type") or "location",
                "kind": node.get("kind") or "",
                "region": node.get("region") or "",
                "importance": node.get("importance") or 0,
                "compound": node.get("compound") or "",
                "description": node.get("description") or "",
                "label_description": node.get("label_description") or "",
                "contained_locations": list(node.get("contained_locations") or []),
            })
    return out


def resolve_node_reference(
    world_data: dict | None,
    ref: str | None,
    *,
    preferred_map_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve an exact node ID or tolerant location name to ``(map_id, node_id)``."""
    raw = str(ref or "").strip()
    if not raw or not isinstance(world_data, dict):
        return (None, None)
    maps = maps_by_id(world_data)
    # 1. Exact ID match.
    if preferred_map_id and preferred_map_id in maps:
        for node in maps[preferred_map_id].get("nodes") or []:
            if node.get("id") == raw:
                return (preferred_map_id, raw)
    for mid, rec in maps.items():
        for node in rec.get("nodes") or []:
            if node.get("id") == raw:
                return (mid, raw)

    # 2. Tolerant name match via join_key.
    target = join_key(raw)
    if not target:
        return (None, None)
    if preferred_map_id and preferred_map_id in maps:
        for node in maps[preferred_map_id].get("nodes") or []:
            if join_key(node.get("name")) == target:
                return (preferred_map_id, node.get("id"))
    for mid, rec in maps.items():
        for node in rec.get("nodes") or []:
            if join_key(node.get("name")) == target:
                return (mid, node.get("id"))
    return (None, None)


def knowledge_sets(state: dict | None) -> tuple[set[str], set[str], dict[str, str]]:
    """Return ``(visited_ids, known_ids, rumored_notes)`` from state.

    Backward-compatible with saves that only track ``revealed_node_ids``.
    """
    if not isinstance(state, dict):
        return (set(), set(), {})
    wg = ((state.get("module_data") or {}).get("wb_worldgen") or {})
    revealed = {str(x) for x in (state.get("revealed_node_ids") or []) if x}
    cur_nid = state.get("player_location_node_id")
    if cur_nid:
        revealed.add(str(cur_nid))

    raw_visited = wg.get("visited_node_ids")
    if isinstance(raw_visited, list):
        visited = {str(x) for x in raw_visited if x}
    else:
        # Legacy saves without visited tracking: start/current node is visited,
        # rest of revealed_node_ids is known.
        visited = {str(cur_nid)} if cur_nid else set()

    raw_rumors = wg.get("rumored_node_ids") or {}
    rumored: dict[str, str] = {}
    if isinstance(raw_rumors, dict):
        for nid, note in raw_rumors.items():
            if nid:
                rumored[str(nid)] = str(note or "")
    elif isinstance(raw_rumors, list):
        for nid in raw_rumors:
            if nid:
                rumored[str(nid)] = ""

    known = revealed - visited - set(rumored.keys())
    return (visited, known, rumored)


def _node_region_name(world_data: dict | None, map_record: dict | None, node: dict | None, state: dict | None) -> str:
    if isinstance(node, dict) and node.get("region"):
        return str(node["region"])
    nid = node.get("id") if isinstance(node, dict) else None
    if isinstance(map_record, dict) and nid:
        for reg in map_record.get("regions") or []:
            if nid in (reg.get("node_ids") or []):
                return str(reg.get("region_name") or reg.get("name") or "")
    if isinstance(state, dict) and state.get("player_location_region"):
        return str(state["player_location_region"])
    return ""


def _region_details(world_data: dict | None, region_name: str) -> dict:
    if not isinstance(world_data, dict) or not region_name:
        return {}
    key = join_key(region_name)
    for reg in ((world_data.get("regions") or {}).get("regions") or []):
        if join_key(reg.get("name")) == key:
            return reg
    return {}


def current_location_info(state: dict | None) -> dict[str, Any]:
    """Resolved human-readable summary of the player's current location & world rules."""
    if not isinstance(state, dict):
        return {}
    world_data = state.get("world_data")
    if not isinstance(world_data, dict):
        world_data = {}

    nid = state.get("player_location_node_id") or ""
    mid = player_map_id(state)
    current_map = get_map(world_data, mid)
    if current_map is None and nid:
        inferred_mid = map_of_node(world_data, nid)
        if inferred_mid:
            mid = inferred_mid
            current_map = get_map(world_data, mid)

    by_id = node_index(world_data)
    node = by_id.get(nid) or {}
    reg_name = _node_region_name(world_data, current_map, node, state)
    reg = _region_details(world_data, reg_name)

    rules = world_data.get("rules") or {}
    lore = world_data.get("lore") or {}
    wg = ((state.get("module_data") or {}).get("wb_worldgen") or {})
    travel = wg.get("travel")

    crumbs = breadcrumb(world_data, mid) if current_map is not None else []
    trail = [
        {
            "map_id": m.get("map_id", ""),
            "label": m.get("label") or m.get("map_id", ""),
            "level_type": m.get("level_type") or "map",
        }
        for m in crumbs
    ]

    return {
        "world_name": lore.get("world_name") or "",
        "premise": lore.get("premise") or "",
        "central_conflict": lore.get("central_conflict") or "",
        "genre": rules.get("genre") or "",
        "tone": rules.get("tone") or "",
        "magic_level": rules.get("magic_level") or "",
        "tech_era": rules.get("tech_era") or "",
        "lethality": rules.get("lethality"),
        "custom_rules": list(rules.get("custom_rules") or []),
        "node_id": nid,
        "node_name": node.get("name") or "",
        "node_type": node.get("type") or "",
        "node_kind": node.get("kind") or "",
        "node_compound": node.get("compound") or "",
        "node_description": node.get("description") or node.get("label_description") or "",
        "contained_locations": list(node.get("contained_locations") or []),
        "map_id": mid,
        "map_label": (current_map or {}).get("label") or mid,
        "level_type": (current_map or {}).get("level_type") or "map",
        "map_description": (current_map or {}).get("description") or "",
        "map_rules": list((current_map or {}).get("rules") or []),
        "minutes_per_leg": default_minutes_per_leg(current_map, world_data) if current_map else 60.0,
        "breadcrumb": trail,
        "region": reg_name,
        "terrain": reg.get("terrain") or "",
        "climate": reg.get("climate") or "",
        "region_description": reg.get("description") or "",
        "factions": list(reg.get("factions") or []),
        "travel": travel if isinstance(travel, dict) else None,
    }


def _format_minutes_brief(minutes: float) -> str:
    m = max(0, int(round(float(minutes or 0))))
    if m <= 0:
        return "instant"
    if m < 60:
        return f"~{m} min"
    hours, rem = divmod(m, 60)
    if hours < 24:
        return f"~{hours}h {rem}m" if rem >= 10 else f"~{hours}h"
    days, rh = divmod(hours, 24)
    return f"~{days}d {rh}h" if rh else f"~{days}d"


def format_world_geography_block(
    state: dict | None,
    *,
    include_unrevealed: bool = False,
    include_descriptions: bool = True,
    purpose: str = "general",
) -> str:
    """Structured geography snapshot for Plot Director / NPC System / other modules.

    Returns ``""`` if the save has no map data.
    """
    if not isinstance(state, dict):
        return ""
    world_data = state.get("world_data")
    if not isinstance(world_data, dict) or not maps_by_id(world_data):
        return ""

    info = current_location_info(state)
    visited, known, rumored = knowledge_sets(state)
    by_id = node_index(world_data)
    lines = ["<world_geography>"]

    if info["breadcrumb"]:
        crumbs = " > ".join(f"{c['label']} ({c['level_type']})" for c in info["breadcrumb"])
        lines.append(f"Hierarchy: {crumbs}")

    loc_label = info["node_name"] or info["node_id"] or "Unknown"
    kind_part = f" [{info['node_kind'] or info['node_type']}]" if (info["node_kind"] or info["node_type"]) else ""
    reg_part = f" in {info['region']}" if info["region"] else ""
    lines.append(f"Current location: {loc_label}{kind_part}{reg_part} (node_id={info['node_id']}, map_id={info['map_id']})")
    if include_descriptions and info["node_description"]:
        lines.append(f"  {info['node_description']}")
    if info["contained_locations"]:
        sub_names = [str(c.get("name") or "") for c in info["contained_locations"] if c.get("name")]
        if sub_names:
            lines.append(f"  Interior spots within {loc_label}: {', '.join(sub_names)}")

    travel = info["travel"]
    if isinstance(travel, dict):
        dest_id = travel.get("destination_node_id") or ""
        dest_name = (by_id.get(dest_id) or {}).get("name") or dest_id
        eta = int(travel.get("eta_minutes") or 0)
        done = int(travel.get("minutes_traveled") or 0)
        lines.append(f"Active travel: en route to {dest_name} ({done}/{eta} min traveled, via {travel.get('transport') or 'travel'})")

    nbs = neighbors_of(world_data, info["map_id"], info["node_id"])
    if nbs:
        lines.append("Adjacent places (1 step away):")
        for nb in nbs:
            nm = nb["name"] or f"unexplored {nb['type']}"
            k = nb["kind"] or nb["type"]
            t_txt = _format_minutes_brief(nb["est_minutes"])
            desc = f" — {nb['label_description'] or nb['description']}" if include_descriptions and (nb["label_description"] or nb["description"]) else ""
            lines.append(f"  - {nm} ({k}, {nb['direction']}, {t_txt}) [node_id={nb['id']}]{desc}")

    exits = connections_from(world_data, info["map_id"], include_hidden=False)
    if exits:
        lines.append("Cross-map passages:")
        for v in exits:
            c = v["connection"]
            near_n = by_id.get(v["near"].get("node_id") or "") or {}
            far_n = by_id.get(v["far"].get("node_id") or "") or {}
            far_map = get_map(world_data, v["far"].get("map_id") or "") or {}
            cname = c.get("name") or c.get("kind") or "passage"
            target = far_n.get("name") or far_map.get("label") or v["far"].get("map_id") or "?"
            via = f" via {near_n.get('name')}" if near_n.get("id") != info["node_id"] and near_n.get("name") else ""
            lines.append(f"  - {cname} -> {far_map.get('label', '')}: {target}{via}")

    if info["factions"]:
        lines.append(f"Local factions in {info['region']}: {', '.join(info['factions'])}")

    allowed = None if include_unrevealed else (visited | known | set(rumored.keys()))
    places = all_named_nodes(world_data, allowed_ids=allowed)
    if places:
        header = "World locations:" if include_unrevealed else "Player-known locations:"
        if purpose == "casting":
            header = "Valid world locations (use exact node_id and map_id when assigning location_bound NPCs):"
        lines.append(header)
        by_map: dict[str, list[dict]] = {}
        for p in places:
            by_map.setdefault(f"{p['map_label']} [{p['map_id']}]", []).append(p)
        for mkey, items in by_map.items():
            lines.append(f"  Map: {mkey}")
            for p in items:
                if p["node_id"] == info["node_id"]:
                    tag = "current"
                elif p["node_id"] in visited:
                    tag = "visited"
                elif p["node_id"] in known:
                    tag = "known"
                elif p["node_id"] in rumored:
                    tag = "rumored"
                else:
                    tag = "undiscovered"
                k = p["kind"] or p["type"]
                reg = f", {p['region']}" if p["region"] else ""
                comp = f", compound={p['compound']}" if p["compound"] else ""
                rumor_txt = f" (rumor: {rumored[p['node_id']]})" if p["node_id"] in rumored and rumored[p["node_id"]] else ""
                desc_txt = f" — {p['label_description'] or p['description']}" if include_descriptions and (p["label_description"] or p["description"]) else ""
                lines.append(f"    * {p['node_id']}: {p['name']} ({k}{reg}{comp}) [{tag}]{rumor_txt}{desc_txt}")

    lines.append("</world_geography>")
    return "\n".join(lines)


def format_scene_setting_for_image(state: dict | None) -> str:
    """Canonical visual grounding for scene image prompts.

    Strictly uses surface/public location description, region terrain/climate,
    genre/tech_era/tone, and in-world time-of-day. NEVER includes private
    storyteller ``additional_details`` or ``Secret:`` notes.
    """
    info = current_location_info(state)
    if not info:
        return ""
    bits: list[str] = []
    if info["node_name"]:
        kind = info["node_kind"] or info["node_type"]
        kind_part = f" ({kind})" if kind else ""
        bits.append(f"Canonical setting: {info['node_name']}{kind_part}")
    if info["node_description"]:
        bits.append(f"Setting appearance: {info['node_description']}")
    if info["region"] or info["terrain"] or info["climate"]:
        env = ", ".join(filter(None, [
            info["region"],
            info["terrain"],
            info["climate"],
        ]))
        bits.append(f"Environment & climate: {env}")
    style = ", ".join(filter(None, [
        info["genre"],
        f"tech era: {info['tech_era']}" if info["tech_era"] else "",
        f"tone: {info['tone']}" if info["tone"] else "",
    ]))
    if style:
        bits.append(f"World aesthetic: {style}")
    clock = get_time_clock(state or {})
    if clock is not None:
        bits.append(f"Time & lighting: {format_clock_text(clock)}")
    if not bits:
        return ""
    return (
        "CANONICAL SCENE SETTING (ground background architecture, lighting, flora, and "
        "tech level in these facts unless the latest narration explicitly shows the characters "
        "stepping elsewhere):\n" + "\n".join(bits)
    )


def world_summary_for_jev(state: dict | None) -> dict[str, Any]:
    """Compact world & location summary for Jev / RPG action assessment.

    Kept flat and concise so flattening evidence never overflows Jev's choice cap.
    """
    info = current_location_info(state)
    if not info:
        return {}
    out: dict[str, Any] = {}
    for k in (
        "world_name",
        "genre",
        "tone",
        "magic_level",
        "tech_era",
        "lethality",
        "premise",
        "node_name",
        "node_type",
        "node_kind",
        "node_description",
        "map_label",
        "region",
        "terrain",
        "climate",
    ):
        val = info.get(k)
        if val not in (None, "", []):
            out[k] = val
    if info.get("custom_rules"):
        out["custom_rules"] = " | ".join(str(r) for r in info["custom_rules"])
    if info.get("map_rules"):
        out["map_rules"] = " | ".join(str(r) for r in info["map_rules"])
    if isinstance(info.get("travel"), dict):
        out["traveling_to"] = info["travel"].get("destination_node_id") or ""
    return out
