"""Movement: time-based journeys across the whole map hierarchy.

A declared destination — from the pre-storyteller travel-intent call or the
Reader — is planned as a cross-map itinerary (``routing.plan_itinerary``):
route legs on each map plus the connections between maps, measured in
edge-equivalents. The journey's duration is in-world **minutes**: an ETA
from the intent call's estimate (or ``world.travel_minutes_per_edge`` as a
fallback), advanced each turn by the Reader-extracted
``travel_minutes_covered`` — so the story's own pacing moves the player.
The Reader can also declare ``travel_completed`` when the narration covered
the whole trip (an uneventful train ride told in one scene), finishing the
journey early. ``travel_interrupted`` pauses it. Fog-of-war reveal fires
for every waypoint actually passed. ``world.travel_minutes_per_edge`` 0 and
``config.instant_travel`` maps keep their instant semantics.
"""

import copy
import hashlib
import heapq
import inspect
import re

from . import backfill as _backfill_rt
from . import routing as _routing
from . import sync as _sync
from . import expansion as _expansion
from .worldspace import (
    all_map_nodes,
    build_graph_adjacency,
    clean_option,
    connection_between,
    connections_from,
    find_connection,
    get_map,
    get_site_position,
    get_travel,
    load_world_shared as _world_shared,
    map_edges,
    map_of_node,
    node_index,
    node_needs_detail,
    player_map_id,
)


def _clone_world_data(wd: dict | None) -> dict | None:
    if not isinstance(wd, dict):
        return wd
    return {
        k: copy.deepcopy(v)
        for k, v in wd.items()
        if not str(k).startswith("_")
    }


async def _call_save_only(fn, *args, world_data: dict | None = None, **kwargs):
    """Invoke a facade coroutine passing ``world_data`` & ``persist=False`` when
    supported, staying compatible with monkeypatched test stubs."""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        call_kw = dict(kwargs)
        if has_var_kw or "world_data" in params:
            call_kw["world_data"] = _clone_world_data(world_data)
        if has_var_kw or "persist" in params:
            call_kw["persist"] = False
        return await fn(*args, **call_kw)
    except (ValueError, TypeError):
        return await fn(*args, **kwargs)


def weighted_adjacency(world_data: dict, map_id: str = None) -> dict:
    """{node_id: [(neighbor_id, distance), ...]} for one map (or all maps
    when map_id is None — edges never cross maps, so a route search naturally
    stays on the player's map either way). Missing distances fall back to
    node-coordinate length."""
    coords = {n.get("id"): (n.get("x", 0.0), n.get("y", 0.0)) for n in all_map_nodes(world_data)}
    if map_id:
        edges = map_edges(world_data, map_id)
    else:
        from .worldspace import all_map_edges
        edges = all_map_edges(world_data)
    adj: dict[str, list[tuple[str, float]]] = {}
    for e in edges:
        fr, to = e.get("from"), e.get("to")
        if not fr or not to:
            continue
        dist = e.get("distance")
        if not dist:
            (x1, y1), (x2, y2) = coords.get(fr, (0, 0)), coords.get(to, (0, 0))
            dist = ((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5 or 1.0
        adj.setdefault(fr, []).append((to, float(dist)))
        adj.setdefault(to, []).append((fr, float(dist)))
    return adj


def find_route(adjacency: dict, start: str, goal: str) -> list | None:
    """Shortest node-id path from start to goal (Dijkstra), or None."""
    if start not in adjacency or goal not in adjacency:
        return None
    dist = {start: 0.0}
    prev: dict[str, str] = {}
    pq = [(0.0, start)]
    visited = set()
    while pq:
        d, nid = heapq.heappop(pq)
        if nid in visited:
            continue
        visited.add(nid)
        if nid == goal:
            break
        for nb, w in adjacency.get(nid, []):
            nd = d + w
            if nd < dist.get(nb, float("inf")):
                dist[nb] = nd
                prev[nb] = nid
                heapq.heappush(pq, (nd, nb))
    if goal not in visited:
        return None
    path = [goal]
    while path[-1] != start:
        path.append(prev[path[-1]])
    path.reverse()
    return path


def edge_length(adjacency: dict, a: str, b: str) -> float:
    for nb, w in adjacency.get(a, []):
        if nb == b:
            return w
    return 1.0


def travel_minutes_per_edge(host) -> int:
    """In-world minutes an average map route takes; 0 = travel is instant.

    Used as the ETA fallback when no LLM estimate is available, and as the
    global instant-travel switch."""
    try:
        if host._services is not None and host._services.get("settings") is not None:
            return int(host._services["settings"].get("world.travel_minutes_per_edge"))
    except Exception:
        pass
    return 60


def journey_progress(travel: dict) -> dict:
    """Minutes elapsed/remaining and the traveler's computed position for an
    active journey record (context builders share this)."""
    eta = max(1, int(travel.get("eta_minutes", 1)))
    minutes = max(0, int(travel.get("minutes_traveled", 0)))
    itinerary = travel.get("itinerary") or {}
    ee_total = itinerary.get("ee_total", 0.0)
    fraction = min(1.0, minutes / eta)
    if itinerary.get("has_explicit_minutes"):
        position = _routing.advance_position_by_minutes(
            itinerary, minutes,
            fallback_minutes_per_leg=float(travel.get("fallback_minutes_per_leg", 60.0) or 60.0),
        )
    else:
        position = _routing.advance_position(itinerary, ee_total * fraction)
    return {
        "eta_minutes": eta,
        "minutes_traveled": minutes,
        "minutes_remaining": max(0, eta - minutes),
        "fraction": fraction,
        "position": position,
    }


def _itinerary_explicit_minutes(itinerary: dict, fallback_pace: float) -> float:
    total = 0.0
    for seg in itinerary.get("segments") or []:
        if seg.get("kind") == "connection":
            m = seg.get("minutes")
            total += float(m) if m is not None else float(seg.get("ee", 0.0)) * fallback_pace
        else:
            leg_ee = seg.get("leg_ee") or []
            leg_min = seg.get("leg_minutes") or [None] * len(leg_ee)
            for i, ee in enumerate(leg_ee):
                m = leg_min[i] if i < len(leg_min) else None
                total += float(m) if m is not None else float(ee) * fallback_pace
    return total


def plan_journey(host, state: dict, world_data: dict, destination_node_id: str,
                 eta_minutes: int = None, transport: str = "",
                 destination_region: str = None):
    """Plan travel from the player's position to ``destination_node_id``.

    Returns ("instant", map_id, node_id) when the move needs no journey
    (instant pace, zero-cost route, or unreachable — never trap the player),
    ("journey", record) for a started journey, or None when the destination
    doesn't exist."""
    target_map = map_of_node(world_data, destination_node_id)
    if target_map is None:
        return None
    current_map = player_map_id(state)
    current_node = state.get("player_location_node_id")
    if destination_node_id == current_node:
        return None
    minutes_per_edge = travel_minutes_per_edge(host)
    itinerary = _routing.plan_itinerary(
        world_data, current_map, current_node, destination_node_id)
    if itinerary is None:
        return ("instant", target_map, destination_node_id)
    has_exp = bool(itinerary.get("has_explicit_minutes"))
    exp_mins = _itinerary_explicit_minutes(itinerary, minutes_per_edge) if has_exp else 0.0
    if minutes_per_edge <= 0 or (has_exp and exp_mins <= 0.0) or (not has_exp and itinerary["ee_total"] <= 0):
        return ("instant", itinerary["destination_map_id"], destination_node_id)
    eta = None
    try:
        eta = int(eta_minutes) if eta_minutes else None
    except (TypeError, ValueError):
        eta = None
    if not eta or eta <= 0:
        if has_exp:
            eta = max(1, round(exp_mins))
        else:
            eta = max(1, round(itinerary["ee_total"] * minutes_per_edge))
    record = {
        "phase": "journey",
        "itinerary": itinerary,
        "eta_minutes": eta,
        "minutes_traveled": 0,
        "waypoint_cursor": 0,
        "destination_node_id": destination_node_id,
        "destination_map_id": itinerary["destination_map_id"],
        "destination_region": destination_region,
        "transport": transport or "",
        "map_id": current_map,
    }
    if has_exp:
        record["fallback_minutes_per_leg"] = minutes_per_edge
    return ("journey", record)


def _connection_itinerary(connection: dict, near: dict, far: dict) -> dict:
    """A one-segment itinerary that just crosses ``connection``."""
    ee = _routing.connection_ee(connection)
    return {
        "segments": [{
            "kind": "connection",
            "connection_id": connection.get("id"),
            "from": {"map_id": near.get("map_id"), "node_id": near.get("node_id")},
            "to": {"map_id": far.get("map_id"), "node_id": far.get("node_id")},
            "ee": ee,
        }],
        "ee_total": ee,
        "destination_map_id": far.get("map_id"),
        "destination_node_id": far.get("node_id"),
    }


def _mirror_grown_node(map_record: dict, grown: dict) -> str | None:
    """Mirror a grow result into the session's copy of its map.

    A missing node is appended together with its edges. An already-present
    node is HEALED instead: world-level fields (name, description, …) that
    never reached this session are merged on — the old append-only guard
    left such nodes permanently unnamed here, so the Reader could never
    offer them as destinations. Missing edges are wired in either way (an
    existing-match from another session's growth arrives with the edges it
    has at world level). Returns "added", "named" (a nameless session node
    just gained its identity), "updated" (details refreshed), or None when
    the session copy already matched."""
    node = grown["node"]
    nodes = map_record.setdefault("nodes", [])
    edges = map_record.setdefault("edges", [])
    known = {(e.get("from"), e.get("to")) for e in edges}
    known |= {(b, a) for a, b in known}
    new_edges = [dict(e) for e in grown.get("edges") or []
                 if (e.get("from"), e.get("to")) not in known]
    edges.extend(new_edges)
    existing = next((n for n in nodes if n.get("id") == node.get("id")), None)
    if existing is None and node.get("name"):
        ws = _world_shared()
        nk = ws.join_key(node.get("name"))
        if nk:
            existing = next((n for n in nodes if ws.join_key(n.get("name")) == nk), None)
    if existing is None:
        nodes.append(dict(node))
        return "added"
    had_name = bool(existing.get("name"))
    if _sync.merge_node_fields(existing, node):
        return "updated" if had_name else "named"
    return "updated" if new_edges else None


def _convert_legacy_travel(host, state: dict, world_data: dict, travel: dict):
    """Re-plan a pre-time-based travel record (route/leg or turn transit)
    from the player's current position. Returns a plan_journey result or
    None when nothing sensible remains."""
    destination = travel.get("destination_node_id") or travel.get("final_node_id")
    if not destination:
        return None
    return plan_journey(host, state, world_data, destination,
                        destination_region=travel.get("destination_region"))


def resolve_sub_location_move(mutation: dict, state: dict, world_data: dict) -> dict:
    """Interpret a Reader-declared move within the current location's interior.

    Returns {} (no change), {"site_position": None} (stepped back out) or
    {"site_position": {parent_node_id, sub_location_id}}. Sub-moves are
    instant and never interact with travel, fog or the node graph."""
    raw = clean_option(mutation.get("player_sub_location"))
    if not raw:
        return {}
    if raw == "leave_site":
        return {"site_position": None} if get_site_position(state) else {}
    current_node = state.get("player_location_node_id")
    site = (world_data.get("site_maps") or {}).get(current_node)
    if not site:
        return {}
    if not any(sub.get("id") == raw for sub in site.get("sub_locations", [])):
        return {}
    existing = get_site_position(state)
    if existing and existing.get("sub_location_id") == raw:
        return {}
    return {"site_position": {"parent_node_id": current_node, "sub_location_id": raw}}


def _ancestry_anchor(world_data: dict, map_id: str) -> str | None:
    """The overworld node ultimately anchoring a (chain of) child map(s):
    standing inside the school's gym, an outside placement anchors at the
    school's node on the wider map — so "across the road" lands beside the
    school, not wherever the region vaguely fits."""
    anchor = None
    record = get_map(world_data, map_id)
    seen = set()
    while record is not None and record.get("anchor_node_id") \
            and record.get("map_id") not in seen:
        seen.add(record.get("map_id"))
        anchor = record["anchor_node_id"]
        record = get_map(world_data, record.get("parent_map_id") or "")
    return anchor


async def on_mutate_state(host, mutation: dict, state: dict, sdk) -> dict:
    """Apply player movement (journeys, passages, improvised transitions)."""
    from .worldspace import ensure_v2
    world_data = state.get("world_data")
    if not world_data:
        return {}
    ws = _world_shared()
    world_dirty = bool(ensure_v2(state))
    mutation = mutation or {}
    travel = get_travel(state)
    current_node = state.get("player_location_node_id")
    current_map = player_map_id(state)
    current_turn = int(state.get("turn", 0) or 0)
    save_id = state.get("active_save_id")
    prev_wb_data = ((state.get("module_data") or {}).get("wb_worldgen") or {})

    visited_nodes = list(prev_wb_data.get("visited_node_ids")
                         or ([current_node] if current_node else []))
    rumored_map = dict(prev_wb_data.get("rumored_node_ids") or {})
    visited_dirty = False
    rumored_dirty = False

    def mark_visited(nid):
        nonlocal visited_dirty, rumored_dirty
        if nid and nid not in visited_nodes:
            visited_nodes.append(nid)
            visited_dirty = True
        if nid and nid in rumored_map:
            rumored_map.pop(nid, None)
            rumored_dirty = True

    if current_node and current_node not in visited_nodes:
        mark_visited(current_node)

    raw_rumors = mutation.get("newly_rumored_locations")
    if raw_rumors:
        if isinstance(raw_rumors, list):
            rumor_items = [str(x).strip() for x in raw_rumors if str(x).strip()]
        else:
            rumor_items = [x.strip() for x in re.split(r"[,;\n]+", str(raw_rumors)) if x.strip()]
        revealed_set = set(state.get("revealed_node_ids") or [])
        for item in rumor_items:
            _, r_nid = ws.resolve_node_reference(world_data, item, preferred_map_id=current_map)
            if r_nid and r_nid != current_node and r_nid not in visited_nodes and r_nid not in revealed_set:
                if r_nid not in rumored_map:
                    rumored_map[r_nid] = f"rumored on turn {current_turn}"
                    rumored_dirty = True

    new_node_id = clean_option(mutation.get("player_location_node_id"))
    if new_node_id:
        if new_node_id not in node_index(world_data):
            _, resolved_nid = ws.resolve_node_reference(
                world_data, new_node_id, preferred_map_id=current_map)
            new_node_id = resolved_nid
    new_region = clean_option(mutation.get("player_location_region"))
    passage_id = clean_option(mutation.get("player_passage"))
    if passage_id in ("none", "None", ""):
        passage_id = None
    grow_desc = str(mutation.get("new_sub_location") or "").strip()
    cancelled = bool(mutation.get("travel_cancelled"))
    interrupted = bool(mutation.get("travel_interrupted"))
    completed = bool(mutation.get("travel_completed"))
    try:
        minutes_covered = max(0, int(mutation.get("travel_minutes_covered", 0)))
    except (TypeError, ValueError):
        minutes_covered = 0

    # Intra-site movement (instant, inside the current node's interior).
    # Any real node move clears the position — the player walked out.
    site_position_update = resolve_sub_location_move(mutation, state, world_data)

    revealed = list(set(state.get("revealed_node_ids", [])))
    revealed_dirty = False
    newly_revealed: list[str] = []
    fringe_neighbors: list[str] = []

    def _finalize(res: dict, travel_delta: int | None = None) -> dict:
        if visited_dirty:
            res.setdefault("module_data", {}).setdefault("wb_worldgen", {})["visited_node_ids"] = visited_nodes
        if rumored_dirty:
            res.setdefault("module_data", {}).setdefault("wb_worldgen", {})["rumored_node_ids"] = rumored_map
        if travel_delta is not None:
            wg = res.setdefault("module_data", {}).setdefault("wb_worldgen", {})
            wg["last_travel_minutes_delta"] = max(0, int(travel_delta))
            wg["last_travel_turn"] = current_turn
        if revealed_dirty and "revealed_node_ids" not in res:
            res["revealed_node_ids"] = revealed
        if world_dirty:
            res["world_data"] = world_data
        return res

    def reveal_around(nid, map_id=None):
        # Fog opens only where the player actually stands. Direct neighbors
        # stay unrevealed — the map renders them as a faded, name-only fringe
        # (computed from edges client-side) — but they're queued for naming
        # so that fringe has names to show.
        nonlocal revealed_dirty
        if nid not in revealed:
            revealed.append(nid)
            newly_revealed.append(nid)
            revealed_dirty = True
        adjacency = build_graph_adjacency(world_data, map_id or map_of_node(world_data, nid))
        for nb in adjacency.get(nid, []):
            if nb not in revealed and nb not in fringe_neighbors:
                fringe_neighbors.append(nb)

    def queue_revealed_backfill():
        # Newly revealed places and the name-only fringe around them get
        # detailed silently in the background so they have names/descriptions
        # by the time the story (or the map) needs them.
        if not newly_revealed and not fringe_neighbors:
            return
        by_id = node_index(world_data)
        needs = [nid for nid in newly_revealed + fringe_neighbors
                 if nid in by_id and node_needs_detail(by_id[nid])]
        if needs:
            _backfill_rt.queue_backfill(host, state, needs, front=True)

    def region_of(nid):
        node = node_index(world_data).get(nid) or {}
        return node.get("region") or state.get("player_location_region")

    def land_at(map_id, node_id, travel_delta: int | None = None):
        """Arrive somewhere — possibly on another map — cleanly."""
        mark_visited(node_id)
        reveal_around(node_id, map_id)
        queue_revealed_backfill()
        _expansion.maybe_expand_node(host, state, node_id)
        return _finalize({
            "player_location_node_id": node_id,
            "player_location_map_id": map_id,
            "player_location_region": new_region or region_of(node_id),
            "revealed_node_ids": revealed,
            "module_data": {"wb_worldgen": {"travel": None, "site_position": None}},
            "module_data_replace": ["travel", "site_position"],
        }, travel_delta=travel_delta)

    prev_minutes_baseline = int((travel or {}).get("minutes_traveled", 0) or 0)

    def start_journey(planned):
        """Adopt a plan_journey result: land instantly or set the record."""
        nonlocal travel, site_position_update, prev_minutes_baseline
        if planned is None:
            return False
        if planned[0] == "instant":
            delta = minutes_covered if minutes_covered > 0 else None
            return land_at(planned[1], planned[2], travel_delta=delta)
        travel = planned[1]
        prev_minutes_baseline = 0
        if new_region:
            travel["destination_region"] = new_region
        site_position_update = {"site_position": None}  # walked out
        if _expansion.site_mode(host) == "prefetch":
            # Start the destination's interior now — the journey's minutes
            # hide the generation latency.
            _expansion.maybe_expand_node(host, state, travel["destination_node_id"])
        return True

    def persist_world():
        nonlocal world_dirty
        world_dirty = True
        sm = host._services.get("session_manager") if host._services else None
        if sm is not None and sm.state.get("world_data") is world_data:
            _sync.write_session_world_data(sm)

    async def absorb_authored(authored):
        """Make an author_location result visible in this session: mirror a
        NEW-founded node (+ link edges) into the session's world_data, or
        merge a claimed slot's fresh fields onto its existing node (save-only)."""
        new_node = authored.get("new_node")
        if new_node is not None:
            target_record = get_map(world_data, authored.get("map_id")) or {}
            session_nodes = target_record.setdefault("nodes", [])
            if not any(n.get("id") == new_node.get("id") for n in session_nodes):
                session_nodes.append(dict(new_node))
                target_record.setdefault("edges", []).extend(
                    dict(e) for e in authored.get("new_edges") or [])
                persist_world()
                await _sync.embed_backfilled_nodes(
                    host, state.get("world_id"), [new_node["id"]], save_id=save_id)
        else:
            authored_node = authored.get("node")
            if not isinstance(authored_node, dict) and isinstance(authored.get("_draft_world_data"), dict):
                authored_node = node_index(authored["_draft_world_data"]).get(authored.get("node_id"))
            if not isinstance(authored_node, dict) and authored.get("world_modified"):
                authored_node = authored
            target = node_index(world_data).get(authored.get("node_id"))
            if isinstance(authored_node, dict) and target is not None:
                if _sync.merge_node_fields(target, authored_node):
                    persist_world()
                await _sync.embed_backfilled_nodes(
                    host, state.get("world_id"), [authored["node_id"]], save_id=save_id)
            else:
                _sync.sync_enriched_nodes(
                    host, state.get("world_id"), [authored["node_id"]], save_id=save_id)

    async def grow_inside(parent_node_id, desc):
        """Author ``desc`` as a place inside a site's interior map, creating
        the interior first when it doesn't exist yet (the expansion is told
        it must include this place). Mirrors the growth into the session and
        returns (map_id, node_id) to land at, or None."""
        had_maps = set((world_data.get("maps") or {}).keys())
        child = await _expansion.ensure_child_map(
            host, state, parent_node_id, must_include=desc)
        if child is None:
            return None
        if child.get("map_id") not in had_maps:
            persist_world()
        map_id = child.get("map_id")
        try:
            grown = await _call_save_only(
                host.world_builder.grow_child_map,
                state.get("world_id"), map_id, desc,
                world_data=world_data,
            )
        except Exception:
            grown = None
        # A belongs_outside veto here would bounce back across the boundary —
        # the request already crossed it once; give up instead of ping-ponging.
        if not grown or not (grown.get("node") or {}).get("id"):
            return None
        node = grown["node"]
        outcome = _mirror_grown_node(child, grown)
        if outcome:
            persist_world()
            if outcome in ("added", "named"):
                await _sync.embed_backfilled_nodes(
                    host, state.get("world_id"), [node["id"]], save_id=save_id)
        return map_id, node["id"]

    # --- Secret discovery: an earned find unhides a connection (no move) ---
    discover_id = clean_option(mutation.get("discover_passage"))
    if discover_id and discover_id not in ("none", "None", ""):
        secret = find_connection(world_data, discover_id)
        if secret is not None and secret.get("hidden"):
            secret["hidden"] = False
            persist_world()

    # --- Improvised transition: a NEW way through (blown wall, picked lock,
    # teleport). Target endpoints are engine-enumerated; the AI chooses what
    # the way leaves behind (one_time / open_passage / conditional_passage). --
    custom_desc = str(mutation.get("custom_transition") or "").strip()
    custom_target = clean_option(mutation.get("custom_transition_target"))
    if custom_target in ("none", "None", ""):
        custom_target = None
    becomes = clean_option(mutation.get("custom_transition_becomes")) or "one_time"
    new_location_desc = str(mutation.get("custom_transition_new_location") or "").strip()

    if custom_desc and not custom_target and new_location_desc:
        try:
            authored = await _call_save_only(
                host.world_builder.author_location,
                state.get("world_id"), new_location_desc,
                anchor_node_id=current_node,
                world_data=world_data,
            )
        except Exception:
            authored = None
        if authored and authored.get("belongs_inside"):
            landed = await grow_inside(authored["belongs_inside"], new_location_desc)
            if landed:
                return land_at(*landed)
            authored = None
        if authored and authored.get("node_id"):
            await absorb_authored(authored)
            custom_target = authored["node_id"]

    if custom_desc and custom_target:
        target_map = map_of_node(world_data, custom_target)
        if target_map is not None:
            here = {"map_id": current_map, "node_id": current_node}
            there = {"map_id": target_map, "node_id": custom_target}
            existing = connection_between(world_data, here, there, include_hidden=True)
            if existing is not None:
                # The way already exists — using it discovers it at most.
                if existing.get("hidden"):
                    existing["hidden"] = False
                    persist_world()
            elif becomes in ("open_passage", "conditional_passage"):
                digest = hashlib.sha1(
                    f"{current_node}>{custom_target}>{custom_desc}".encode()).hexdigest()[:8]
                world_data.setdefault("connections", []).append({
                    "id": f"c_{digest}",
                    "from": dict(here),
                    "to": dict(there),
                    "kind": "passage",
                    "name": custom_desc[:60],
                    "description": custom_desc,
                    "travel": {"mode": "instant"},
                    "bidirectional": True,
                    "requirements": custom_desc if becomes == "conditional_passage" else "",
                    "hidden": False,
                    "origin": "improvised",
                })
                persist_world()
            return land_at(target_map, custom_target)

    # --- Entering the current node's own interior AND a specific new place ---
    if grow_desc and current_node and passage_id:
        entering_own_interior = passage_id == f"enter:{current_node}"
        if not entering_own_interior:
            for v in connections_from(world_data, current_map, include_hidden=False):
                if v["connection"].get("id") == passage_id:
                    far_record = get_map(world_data, v["far"].get("map_id") or "") or {}
                    entering_own_interior = far_record.get("anchor_node_id") == current_node
                    break
        if entering_own_interior:
            landed = await grow_inside(current_node, grow_desc)
            if landed:
                return land_at(*landed)

    # --- Entering an unmapped place: its child map is created on demand ----
    if passage_id and passage_id.startswith("enter:"):
        target = passage_id.split(":", 1)[1]
        if target and target == current_node:
            had_maps = set((world_data.get("maps") or {}).keys())
            child = await _expansion.ensure_child_map(host, state, target)
            if child is not None:
                if child.get("map_id") not in had_maps:
                    persist_world()
                entry_views = [v for v in connections_from(world_data, current_map, target)
                               if v["far"].get("map_id") == child.get("map_id")]
                if entry_views:
                    view = entry_views[0]
                    itinerary = _connection_itinerary(
                        view["connection"], view["near"], view["far"])
                    if travel_minutes_per_edge(host) <= 0 or itinerary["ee_total"] <= 0:
                        return land_at(view["far"]["map_id"], view["far"]["node_id"])
                    started = start_journey(("journey", {
                        "phase": "journey",
                        "itinerary": itinerary,
                        "eta_minutes": max(1, round(
                            itinerary["ee_total"] * travel_minutes_per_edge(host))),
                        "minutes_traveled": 0,
                        "waypoint_cursor": 0,
                        "destination_node_id": view["far"]["node_id"],
                        "destination_map_id": view["far"]["map_id"],
                        "destination_region": new_region,
                        "transport": view["connection"].get("kind", "passage"),
                        "map_id": current_map,
                    }))
                    if started is not True:
                        return started
                    passage_id = None
                    new_node_id = None
                else:
                    nodes = child.get("nodes") or []
                    if nodes:
                        return land_at(child.get("map_id"), nodes[0]["id"])
                    passage_id = None
            else:
                passage_id = None
        else:
            passage_id = None

    # --- A passage through a connection to another map --------------------
    # Hidden connections NOT yet discovered (include_hidden=False) are refused.
    if passage_id:
        connection = find_connection(world_data, passage_id)
        if connection is not None:
            views = [v for v in connections_from(world_data, current_map, include_hidden=False)
                     if v["connection"].get("id") == passage_id]
            if views:
                near, far = views[0]["near"], views[0]["far"]
                planned = plan_journey(host, state, world_data, far.get("node_id"),
                                       transport=connection.get("kind", "passage"),
                                       destination_region=new_region)
                if planned is None:
                    return land_at(far.get("map_id"), far.get("node_id"))
                started = start_journey(planned)
                if started is not True:
                    return started
                new_node_id = None  # the passage decides the movement this turn

    # --- A new place inside the current map (story-created sub-location) ---
    if grow_desc and not new_node_id and not passage_id:
        current_map_record = get_map(world_data, current_map) or {}
        if current_map_record.get("anchor_node_id"):
            grown = None
            try:
                grown = await _call_save_only(
                    host.world_builder.grow_child_map,
                    state.get("world_id"), current_map, grow_desc,
                    near_node_id=current_node,
                    world_data=world_data,
                )
            except Exception:
                grown = None
            if grown and grown.get("belongs_outside"):
                authored = None
                try:
                    authored = await _call_save_only(
                        host.world_builder.author_location,
                        state.get("world_id"), grow_desc,
                        anchor_node_id=_ancestry_anchor(world_data, current_map),
                        world_data=world_data,
                    )
                except Exception:
                    authored = None
                if authored and authored.get("node_id"):
                    await absorb_authored(authored)
                    target_map = map_of_node(world_data, authored["node_id"])
                    if target_map is not None:
                        return land_at(target_map, authored["node_id"])
            elif grown and (grown.get("node") or {}).get("id"):
                node = grown["node"]
                outcome = _mirror_grown_node(current_map_record, grown)
                if outcome:
                    persist_world()
                    if outcome in ("added", "named"):
                        await _sync.embed_backfilled_nodes(
                            host, state.get("world_id"), [node["id"]], save_id=save_id)
                new_node_id = node["id"]
        elif current_node:
            landed = await grow_inside(current_node, grow_desc)
            if landed:
                return land_at(*landed)

    # --- Legacy record: re-plan a turn-based journey in time terms ---------
    if travel and "itinerary" not in travel:
        converted = _convert_legacy_travel(host, state, world_data, travel)
        if converted is None:
            travel = None
        elif converted[0] == "instant":
            return land_at(converted[1], converted[2])
        else:
            travel = converted[1]
            prev_minutes_baseline = int(travel.get("minutes_traveled", 0) or 0)

    # --- Journey cancelled by player / story --------------------------------
    if travel and cancelled:
        return _finalize({
            "module_data": {"wb_worldgen": {"travel": None, **site_position_update}},
            "module_data_replace": ["travel"],
        }, travel_delta=0)

    # --- A Reader-declared destination (anywhere in the world) ------------
    wants_move = new_node_id and new_node_id != current_node
    if wants_move:
        if travel and travel.get("destination_node_id") == new_node_id:
            pass  # already journeying there — keep the clock running
        else:
            planned = plan_journey(host, state, world_data, new_node_id,
                                   destination_region=new_region)
            if planned is None:
                return land_at(current_map, new_node_id)
            started = start_journey(planned)
            if started is not True:
                return started

    if not travel:
        if site_position_update or revealed_dirty or world_dirty or visited_dirty or rumored_dirty:
            res = {}
            if site_position_update:
                res["module_data"] = {"wb_worldgen": dict(site_position_update)}
            if revealed_dirty:
                queue_revealed_backfill()
                res["revealed_node_ids"] = revealed
            return _finalize(res)
        return {}

    # --- Travel switched off mid-journey: the trip completes instantly -----
    if travel_minutes_per_edge(host) <= 0:
        destination = travel.get("destination_node_id")
        if not destination:
            return _finalize({"module_data": {"wb_worldgen": {"travel": None, **site_position_update}},
                              "module_data_replace": ["travel"]}, travel_delta=0)
        new_region = new_region or travel.get("destination_region")
        return land_at(travel.get("destination_map_id")
                       or map_of_node(world_data, destination) or current_map,
                       destination, travel_delta=0)

    # --- Advance the journey by the minutes the story spent traveling ------
    eta = max(1, int(travel.get("eta_minutes", 1)))
    if completed:
        travel["minutes_traveled"] = eta
    elif not interrupted and minutes_covered > 0:
        travel["minutes_traveled"] = travel.get("minutes_traveled", 0) + minutes_covered

    travel_delta = max(0, int(travel.get("minutes_traveled", 0)) - prev_minutes_baseline)
    moved = (completed or (not interrupted and minutes_covered > 0))
    location_update = {}
    if moved:
        progress = journey_progress(travel)
        position = progress["position"]
        cursor = travel.get("waypoint_cursor", 0)
        waypoints = position.get("waypoints") or []
        for wp_map, wp_node in waypoints[cursor:]:
            mark_visited(wp_node)
            reveal_around(wp_node, wp_map)
        travel["waypoint_cursor"] = max(cursor, len(waypoints))

        if position.get("arrived") or travel["minutes_traveled"] >= eta:
            new_region = new_region or travel.get("destination_region")
            return land_at(travel.get("destination_map_id"),
                           travel.get("destination_node_id"),
                           travel_delta=travel_delta)

        spot = position.get("position") or {}
        if spot.get("node_id") and spot["node_id"] != current_node:
            mark_visited(spot["node_id"])
            location_update = {
                "player_location_node_id": spot["node_id"],
                "player_location_map_id": spot.get("map_id") or current_map,
                "player_location_region": region_of(spot["node_id"]),
            }

    result = {"module_data": {"wb_worldgen": {"travel": travel, **site_position_update}},
              "module_data_replace": ["travel"]}
    if location_update:
        result["module_data"]["wb_worldgen"]["site_position"] = None
        result.update(location_update)
        result["revealed_node_ids"] = revealed
    elif revealed_dirty:
        result["revealed_node_ids"] = revealed
    queue_revealed_backfill()
    return _finalize(result, travel_delta=travel_delta)
