"""Turn-time context blocks: the per-turn <current_location> string and the
richer opening-scene world block. world_format 2: the block leads with the
hierarchy breadcrumb and carries <nearby_locations>, <exits>, and 3-tier
<known_locations> so the storyteller always narrates grounded geography with
zero blocking pre-turn LLM calls."""

import re

from . import backfill as _backfill_rt
from . import expansion as _expansion
from . import routing as _routing
from .travel import journey_progress
from .worldspace import (
    all_map_nodes,
    breadcrumb,
    connections_from,
    ensure_v2,
    fringe_node_ids,
    get_map,
    get_site_position,
    get_travel,
    load_world_shared as _world_shared,
    node_index,
    node_missing_essentials,
    player_map_id,
)


def _fallback_pace(host) -> float:
    try:
        if host is not None and host._services is not None and host._services.get("settings") is not None:
            return float(host._services["settings"].get("world.travel_minutes_per_edge"))
    except Exception:
        pass
    return 60.0

# Appended once to the opening-scene world block: how the storyteller works
# the hierarchical map system.
MOVEMENT_PRIMER = """<world_navigation>
The world is a hierarchy of maps: large maps (a world, a planet) contain
locations that can open into their own smaller maps (a city, an interior).
You move the player with these tools:
  - player_location_node_id: places on the player's CURRENT map.
  - player_passage: one of the listed exits/ways that lead to another map
    (doors, gates, shuttles, stairs, portals). If the player isn't there yet,
    they will travel to it first.
  - custom_transition: ONLY when the story creates a brand-new way through
    (a blown-up wall, a picked window, a teleport). You choose whether it
    persists as a new passage or leaves no trace.
Requirements on an exit are enforced by YOU: if the player hasn't met one,
do not select that passage — narrate the obstacle instead.
Exits marked SECRET are unknown to the player: never volunteer them; use
discover_passage when the story genuinely uncovers one.
When the player arrives somewhere, looks around, or asks where they can go,
weave the listed adjoining places and exits naturally into the narration.
Never invent geography that contradicts them.
Journeys are measured in in-world time, not turns: when the player travels,
narrate at whatever pace feels natural — a passing line or a whole scene,
including the arrival when the trip passes uneventfully. The world tracks
the minutes your narration spends on the road.
</world_navigation>"""


def build_travel_context(host, travel: dict, state: dict, world_data: dict) -> str:
    """<current_location> variant for a player who is on the road.

    Time-based: reports minutes elapsed/remaining and where along the
    itinerary the traveler is (mid-leg or aboard a connection), and invites
    the storyteller to narrate at any pace — the journey advances by the
    minutes the narration spends on the road."""
    from .worldspace import find_connection
    by_id = node_index(world_data)
    if "itinerary" not in travel:
        # Legacy turn-based record; it re-plans on the next state mutation.
        dest = by_id.get(travel.get("destination_node_id")
                         or travel.get("final_node_id")) or {}
        return ("<current_location>\nStatus: EN ROUTE toward "
                f"{dest.get('name', 'the destination')}.\n</current_location>")

    progress = journey_progress(travel)
    position = progress["position"]
    dest_node = by_id.get(travel.get("destination_node_id")) or {}
    dest_map = get_map(world_data, travel.get("destination_map_id", "")) or {}
    dest_name = dest_node.get("name") or dest_map.get("label") or "the destination"

    parts = ["<current_location>"]
    header = f"Status: EN ROUTE — the player is traveling toward {dest_name}"
    if travel.get("transport"):
        header += f" by {travel['transport']}"
    header += (f". About {progress['minutes_traveled']} in-world minutes into a "
               f"roughly {progress['eta_minutes']}-minute journey; "
               f"~{progress['minutes_remaining']} minutes remain.")
    parts.append(header)

    transit = position.get("transit")
    leg = position.get("leg")
    if transit:
        connection = find_connection(world_data, transit.get("connection_id", "")) or {}
        name = connection.get("name") or connection.get("kind", "passage")
        parts.append(
            f"Right now the player is aboard/passing through '{name}' "
            f"({connection.get('kind', 'passage')}), about "
            f"{int(round(100 * transit.get('fraction', 0.0)))}% across.")
        if connection.get("description"):
            parts.append(f"The way: {connection['description']}")
    elif leg:
        from_node = by_id.get(leg.get("from")) or {}
        to_node = by_id.get(leg.get("to")) or {}
        from_name = from_node.get("name") or "the last waypoint"
        to_name = to_node.get("name") or "the next waypoint"
        pct = int(round(100 * min(leg.get("fraction", 0.0), 1.0)))
        parts.append(f"Right now the player is between {from_name} and {to_name}, "
                     f"about {pct}% of the way along this stretch.")
        to_desc = to_node.get("description") or to_node.get("label_description")
        if to_desc:
            parts.append(f"Ahead lies {to_name} ({to_node.get('type', 'location')}) — {to_desc}")

    remaining_legs = _routing.describe_itinerary(world_data, travel.get("itinerary") or {})
    if remaining_legs:
        parts.append("The route: " + "; then ".join(remaining_legs) + ".")

    spot = position.get("position") or {}
    region_name = ((by_id.get(spot.get("node_id")) or {}).get("region")
                   or state.get("player_location_region"))
    if region_name:
        regions = world_data.get("regions", {}).get("regions", [])
        current_region = next((r for r in regions if r.get("name") == region_name), None)
        parts.append(f"Region: {region_name}")
        if current_region:
            parts.append(f"Terrain: {current_region.get('terrain', 'N/A')}")
            parts.append(f"Climate: {current_region.get('climate', 'N/A')}")
    parts.append(
        f"Narrate the journey at whatever pace feels natural — a passing line, a "
        f"scene on the road, or the entire remaining trip including the arrival at "
        f"{dest_name} if it passes uneventfully. The world advances the journey by "
        f"the in-world minutes your narration spends traveling and completes it "
        f"when you narrate the full trip.")
    parts.append("</current_location>")
    return "\n".join(parts)


def _exits_block(world_data: dict, state: dict, host=None) -> list[str]:
    """<exits> lines: every connection reachable from this map,
    at-the-player ones first."""
    ws = _world_shared()
    current_map = player_map_id(state)
    current_node = state.get("player_location_node_id")
    by_id = node_index(world_data)
    pace = _fallback_pace(host)
    views = connections_from(world_data, current_map, include_hidden=True)
    views.sort(key=lambda v: (v["connection"].get("hidden", False),
                              v["near"].get("node_id") != current_node))
    lines = ["<exits>"]
    for view in views:
        c = view["connection"]
        far = view["far"]
        far_map = get_map(world_data, far.get("map_id", "")) or {}
        far_node = by_id.get(far.get("node_id")) or {}
        near_node = by_id.get(view["near"].get("node_id")) or {}
        kind = c.get("kind", "passage")
        name = c.get("name") or kind
        target = far_map.get("label", far.get("map_id", ""))
        if far_node.get("name"):
            target = f"{target}: {far_node['name']}"
        travel_spec = c.get("travel") or {}
        mins = ws.connection_minutes(c, fallback_minutes=pace)
        if travel_spec.get("mode") == "journey" or mins > 0:
            if mins > 0:
                how = f"a journey (~{int(round(mins))} min)"
            else:
                how = f"a journey of about {travel_spec.get('turns', 1)} turn(s)"
        else:
            how = "instant"
        line = f"- [{c.get('id')}] {kind} \"{name}\" -> {target}. Passage is {how}."
        if c.get("description"):
            line += f" {c['description']}"
        if c.get("requirements"):
            line += f" Requires: {c['requirements']}"
        if view["near"].get("node_id") != current_node:
            where = near_node.get("name") or "another spot on this map"
            line += f" (elsewhere on this map, at {where} — the player would travel there first)"
        if c.get("hidden"):
            line += " (SECRET — the player has NOT found this; never volunteer it. Use discover_passage when the fiction earns it.)"
        lines.append(line)
    if len(lines) == 1:
        lines.append("- (no known ways off this map)")
    lines.append("</exits>")
    return lines


def _nearby_locations_block(world_data: dict, state: dict, current_map_id: str,
                            node_id: str, current_node: dict | None,
                            host=None) -> tuple[list[str], set[str]]:
    """Immediate same-map neighbors with compass direction and scale-aware time."""
    if not node_id:
        return ([], set())
    ws = _world_shared()
    nbs = ws.neighbors_of(world_data, current_map_id, node_id,
                          fallback_minutes=_fallback_pace(host))
    if not nbs:
        return ([], set())
    revealed = set(state.get("revealed_node_ids") or [])
    cur_compound = (current_node or {}).get("compound") or (current_node or {}).get("part_of") or ""
    lines = ["<nearby_locations>"]
    seen_ids: set[str] = set()
    for nb in nbs:
        seen_ids.add(nb["id"])
        name = nb["name"] or f"unexplored {nb['type']}"
        k = nb["kind"] or nb["type"]
        time_txt = "instant" if nb["est_minutes"] <= 0 else f"~{int(round(nb['est_minutes']))} min"
        compound_txt = ", same compound" if cur_compound and nb.get("compound") == cur_compound else ""
        line = f"- {name} ({k}, {nb['direction']}, {time_txt}{compound_txt})"
        if nb["id"] in revealed:
            desc = nb.get("label_description") or nb.get("description") or ""
            if desc:
                line += f" — {desc}"
        lines.append(line)
    lines.append("</nearby_locations>")
    return (lines, seen_ids)


def _known_locations_block(world_data: dict, state: dict,
                           exclude_ids: set[str]) -> list[str]:
    """3-tier non-adjacent world knowledge summary without leaking Storyteller secrets."""
    ws = _world_shared()
    visited, known, rumored = ws.knowledge_sets(state)
    allowed = (visited | known | set(rumored.keys())) - exclude_ids
    if not allowed:
        return []
    places = ws.all_named_nodes(world_data, allowed_ids=allowed)
    if not places:
        return []
    lines = ["<known_locations>"]
    for p in places:
        nid = p["node_id"]
        if nid in visited:
            tier = "visited"
        elif nid in rumored:
            tier = "rumored"
        else:
            tier = "known"
        k = p["kind"] or p["type"]
        reg = f", {p['region']}" if p["region"] else ""
        desc = p.get("label_description") or p.get("description") or ""
        rumor_note = f" (rumor: {rumored[nid]})" if tier == "rumored" and rumored.get(nid) else ""
        desc_txt = f" — {desc}" if desc else ""
        lines.append(f"- [{tier}] {p['name']} ({k}, on {p['map_label']}{reg}){rumor_note}{desc_txt}")
    lines.append("</known_locations>")
    return lines


def build_location_context(host, state: dict, world_data: dict,
                           include_storyteller_notes: bool = True) -> str:
    """The per-turn <current_location> block. ``include_storyteller_notes``
    gates the <storyteller_notes> sub-block (the additional_details channel):
    on for the storyteller and the opening scene, off for the reader/extractor."""
    travel = get_travel(state)
    if travel:
        travel_context = build_travel_context(host, travel, state, world_data)
        if travel_context:
            return travel_context
    node_id = state.get("player_location_node_id")
    region_name = state.get("player_location_region")
    current_map_id = player_map_id(state)
    current_map = get_map(world_data, current_map_id)
    regions = world_data.get("regions", {}).get("regions", [])
    current_node = node_index(world_data).get(node_id)

    current_region = None
    if region_name:
        for r in regions:
            if r.get("name") == region_name:
                current_region = r
                break

    if not current_node and not current_region and current_map is None:
        return ""

    parts = ["<current_location>"]
    trail = breadcrumb(world_data, current_map_id)
    if trail:
        crumbs = " > ".join(
            f"{m.get('label', m.get('map_id'))} ({m.get('level_type', 'map')})" for m in trail)
        parts.append(f"Scope: {crumbs}")
    if current_map is not None:
        if current_map.get("description"):
            parts.append(f"Map: {current_map.get('label', '')} — {current_map['description']}")
        map_rules = current_map.get("rules") or []
        if map_rules:
            parts.append("<map_rules>")
            for rule in map_rules:
                parts.append(f"  - {rule}")
            parts.append("</map_rules>")
    storyteller_notes = []
    if current_node:
        node_name = current_node.get("name", "")
        node_type = current_node.get("type", "location")
        node_desc = current_node.get("description", "") or current_node.get("label_description", "")
        part_of = current_node.get("part_of") or current_node.get("compound") or ""
        part_txt = f", part of {part_of}" if part_of else ""
        if node_name and node_desc:
            parts.append(f"Location: {node_name} ({node_type}{part_txt}) — {node_desc}")
        elif node_name:
            parts.append(f"Location: {node_name} ({node_type}{part_txt})")
        else:
            # Not yet generated (lazy world detail) — give the storyteller an
            # honest basis to improvise from the region/terrain context below.
            parts.append(
                f"Location: an unexplored {node_type} — this place has no established "
                "name or details yet. Improvise fitting local color from the region "
                "and terrain context; keep any specifics provisional.")
        if current_node.get("additional_details"):
            storyteller_notes.append(
                f"{node_name or 'This location'}: {current_node['additional_details']}")
        site = (world_data.get("site_maps") or {}).get(node_id)
        if site:
            subs = site.get("sub_locations", [])
            site_position = get_site_position(state)
            current_sub = None
            if site_position and site_position.get("parent_node_id") == node_id:
                current_sub = next(
                    (s for s in subs if s.get("id") == site_position.get("sub_location_id")), None)
            parts.append("<location_interior>")
            if current_sub:
                parts.append(
                    f"The player is currently at: {current_sub.get('name', '')} "
                    f"({current_sub.get('type', 'place')}) — {current_sub.get('description', '')}")
                adjacent_ids = set(current_sub.get("adjacent", []))
                adjacent_names = [s.get("name", "") for s in subs
                                  if s.get("id") in adjacent_ids and s.get("name")]
                if adjacent_names:
                    parts.append(f"Directly adjoining: {', '.join(adjacent_names)}")
            if site.get("layout_summary"):
                parts.append(f"Layout: {site['layout_summary']}")
            if subs:
                parts.append("Places within this location:")
                for sub in subs:
                    line = f"  - {sub.get('name', '')} ({sub.get('type', 'place')})"
                    if sub.get("description"):
                        line += f": {sub['description']}"
                    parts.append(line)
            parts.append("</location_interior>")
            if site.get("additional_details"):
                storyteller_notes.append(
                    f"{node_name or 'This place'} as a whole: {site['additional_details']}")
            if current_sub and current_sub.get("additional_details"):
                storyteller_notes.append(
                    f"{current_sub.get('name', 'The current spot')}: "
                    f"{current_sub['additional_details']}")
    if include_storyteller_notes and storyteller_notes:
        parts.append("<storyteller_notes>")
        parts.append(
            "(Your private prep — the player cannot read any of this. Weave "
            "unmarked details into the story freely when they fit; reveal "
            "facts marked \"Secret:\" only when the fiction genuinely earns "
            "the discovery. Notes you never use are fine.)")
        for note in storyteller_notes:
            parts.append(f"- {note}")
        parts.append("</storyteller_notes>")

    nearby_lines, neighbor_ids = _nearby_locations_block(
        world_data, state, current_map_id, node_id or "", current_node, host=host)
    parts.extend(nearby_lines)
    parts.extend(_exits_block(world_data, state, host=host))
    exclude = set(neighbor_ids)
    if node_id:
        exclude.add(node_id)
    parts.extend(_known_locations_block(world_data, state, exclude))

    if current_region:
        parts.append(f"Region: {current_region.get('name', '')}")
        parts.append(f"Terrain: {current_region.get('terrain', 'N/A')}")
        parts.append(f"Climate: {current_region.get('climate', 'N/A')}")
        landmarks = current_region.get("landmarks", [])
        if landmarks:
            parts.append(f"Nearby Landmarks: {', '.join(landmarks)}")
        factions = current_region.get("factions", [])
        if factions:
            parts.append(f"Local Factions: {', '.join(factions)}")
    if not current_region and region_name:
        parts.append(f"Region: {region_name}")
    parts.append("</current_location>")
    return "\n".join(parts)


def _build_route_hint(host, state: dict, world_data: dict) -> str:
    """Deterministic zero-LLM destination hint when the player's input names a
    known/fringe destination, giving the Storyteller exact hops & ETA."""
    if get_travel(state):
        return ""
    raw_input = (state.get("input_text") or "").strip()
    current_node = state.get("player_location_node_id")
    if not raw_input or not current_node:
        return ""
    ws = _world_shared()
    visited, known, rumored = ws.knowledge_sets(state)
    revealed = set(state.get("revealed_node_ids") or [])
    candidate_ids = visited | known | set(rumored.keys()) | fringe_node_ids(world_data, revealed)
    if not candidate_ids:
        return ""
    text_lower = raw_input.lower()
    candidates = [
        (n, (n.get("name") or "").strip())
        for n in all_map_nodes(world_data)
        if n.get("id") in candidate_ids and n.get("id") != current_node and n.get("name")
    ]
    candidates.sort(key=lambda item: -len(item[1]))
    matched_node = None
    for n, name in candidates:
        if len(name) < 3:
            continue
        if re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", text_lower):
            matched_node = n
            break
    if matched_node is None:
        return ""
    pace = _fallback_pace(host)
    current_map_id = player_map_id(state)
    path = ws.shortest_path(
        world_data, current_map_id, current_node, matched_node["id"],
        fallback_minutes=pace)
    if not path:
        return ""
    legs = _routing.describe_itinerary(world_data, path)
    dest_map = get_map(world_data, path.get("destination_map_id", "")) or {}
    mins = int(round(path.get("total_minutes") or 0))
    eta_txt = "instant" if mins <= 0 else f"~{mins} min"
    lines = [
        "<route_hint>",
        f"Referenced destination: {matched_node.get('name')} "
        f"(on {dest_map.get('label', path.get('destination_map_id', ''))}, {eta_txt})",
    ]
    if legs:
        lines.append("Route: " + "; then ".join(legs))
    lines.append("</route_hint>")
    return "\n".join(lines)


async def on_gather_context(host, state: dict, sdk) -> dict:
    """Zero-latency per-turn world context: deterministic location/exits/
    route-hint blocks plus non-blocking background preparation queues."""
    world_data = state.get("world_data")
    if not world_data:
        return {}
    ensure_v2(state)
    node_id = state.get("player_location_node_id")
    if not get_travel(state):
        if node_id:
            node = node_index(world_data).get(node_id)
            if node is not None and node_missing_essentials(node):
                _backfill_rt.queue_backfill(host, state, [node_id], front=True)
        # Arrived (or standing) somewhere expandable whose interior is still
        # missing (prefetch missed / on_arrival mode) — queue non-blockingly.
        _expansion.maybe_expand_node(host, state, node_id)
    _backfill_rt.kick_background_detail(host, state)

    location_context = build_location_context(host, state, world_data)
    route_hint = _build_route_hint(host, state, world_data)
    blocks = [b for b in (location_context, route_hint) if b]
    result = {}
    if blocks:
        result["context_string"] = "\n".join(blocks)
    try:
        info = _world_shared().current_location_info(state)
        if info:
            result["module_data"] = {
                "wb_worldgen": {
                    "location_snapshot": {
                        "node_id": info.get("node_id", ""),
                        "node_name": info.get("node_name", ""),
                        "map_id": info.get("map_id", ""),
                        "map_label": info.get("map_label", ""),
                        "region": info.get("region", ""),
                    }
                }
            }
    except Exception:
        pass
    return result


async def on_reader_context(host, state: dict, sdk) -> str:
    """Context for the module's dedicated reader call: movement-extraction
    guidance plus the player's pre-turn <current_location> block, so the
    extractor knows where the player stood when the story began."""
    world_data = state.get("world_data")
    if not world_data:
        return ""
    ensure_v2(state)
    guidance = (
        "You are extracting the player's MOVEMENT through the world from this "
        "turn's story. The schema lists every way the player can move: "
        "destinations on the current map, passages to other maps, improvised "
        "transitions, and places inside the current location. Report only "
        "movement that actually happened or clearly began in the story — a "
        "place merely mentioned, remembered, or planned for later is not "
        "movement. The location below is where the player was BEFORE this "
        "turn's story."
    )
    travel = get_travel(state)
    if travel and "itinerary" in travel:
        progress = journey_progress(travel)
        by_id = node_index(world_data)
        dest = (by_id.get(travel.get("destination_node_id")) or {}).get("name") \
            or "the destination"
        guidance += (
            f"\n\nA journey toward {dest} is underway: about "
            f"{progress['minutes_traveled']} of ~{progress['eta_minutes']} "
            f"in-world minutes covered so far "
            f"(~{progress['minutes_remaining']} remain). Report the minutes of "
            f"actual travel this turn's story covered in travel_minutes_covered, "
            f"and set travel_completed only if the narration finished the whole "
            f"remaining trip (e.g. it ended with the player arriving)."
        )
    # The reader only extracts movement — the storyteller-notes channel is
    # deliberately withheld from this call (N5 of the layering plan).
    location_context = build_location_context(host, state, world_data,
                                              include_storyteller_notes=False)
    if location_context:
        return f"{guidance}\n\n{location_context}"
    return guidance


async def on_intro_context(host, state: dict, sdk) -> dict:
    """Opening-scene world block: rules + premise + navigation primer +
    current location."""
    world_data = state.get("world_data")
    if not world_data:
        return {}
    ensure_v2(state)
    parts = []
    rules = world_data.get("rules", {})
    lore = world_data.get("lore", {})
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
    if world_data.get("maps"):
        parts.append(MOVEMENT_PRIMER)
    location_text = build_location_context(host, state, world_data)
    if location_text:
        parts.append(location_text)
    if not parts:
        return {}
    return {"content": "\n".join(parts)}
