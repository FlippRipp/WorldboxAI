"""Deterministic lints over a compiled world (D3 of the worldgen plan).

The cheap ground truth the agentic builder verifies against: a pure function
— no LLM, no I/O, no services — that walks the compiled world and reports
mechanical defects (duplicate names, orphan nodes, broken link tokens,
connectivity holes) plus coverage gaps against the major-location floor.
The evaluator (C2) feeds this report to its critique call; the agent reads
it directly through the ``read_lint`` tool.

Every problem entry carries ``kind``, a human/agent-readable ``message``,
and enough ids to act on (``map_id``, ``node_ids``…). Aggregate kinds
(unnamed/undescribed majors) report one entry per map, not one per node, so
a fresh pre-enrichment world lints readable instead of drowning (P9:
structural budgets)."""

import math

from wbworldgen.mapmodel import join_key
from wbworldgen.worldgen import mapspace as _ms
from wbworldgen.worldgen.enrichment.context import LINK_TOKEN as _LINK_TOKEN, is_named


def lint_world(compiled: dict, map_id: str = None, major_floor: int = None) -> dict:
    """Lint a compiled world; ``map_id`` narrows per-map findings to one map
    (duplicate detection stays world-global — names are world-unique — but
    only groups touching the scoped map are reported). ``major_floor``
    enables the coverage findings: majors (importance >= floor) still
    missing a name or description. Returns ``{"clean", "problem_count",
    "problems", "stats"}``."""
    maps = _ms.maps_by_id(compiled)
    scoped = {map_id: maps[map_id]} if map_id is not None else maps
    index = _ms.node_index(compiled)
    endpoints = _ms.connection_endpoints(compiled)
    unreachable = _ms.unreachable_maps(compiled, maps)
    problems = []

    # Duplicate names — global grouping by the same normalization every
    # cross-step name join uses (case/article tolerant).
    by_key: dict = {}
    for mid, rec in maps.items():
        for n in rec.get("nodes", []):
            if n.get("name"):
                by_key.setdefault(join_key(n["name"]), []).append(
                    {"node_id": n.get("id"), "map_id": mid, "name": n["name"]})
    for key, group in by_key.items():
        if len(group) < 2 or not any(g["map_id"] in scoped for g in group):
            continue
        names = ", ".join(f'{g["name"]!r} ({g["node_id"]} on {g["map_id"]})' for g in group)
        problems.append({
            "kind": "duplicate_name", "nodes": group,
            "message": f"{len(group)} locations share the same name: {names}. "
                       "Rename all but one (edit_node, or run_pass label with "
                       "rework and node_ids)."})

    for mid, rec in scoped.items():
        nodes = rec.get("nodes", [])
        edges = rec.get("edges", []) or []
        node_ids = {n.get("id") for n in nodes}

        # Dangling edges (endpoints that are not nodes of this map).
        for e in edges:
            missing = [nid for nid in (e.get("from"), e.get("to")) if nid not in node_ids]
            if missing:
                problems.append({
                    "kind": "dangling_edge", "map_id": mid,
                    "edge": {"from": e.get("from"), "to": e.get("to")},
                    "message": f"Edge {e.get('from')} -> {e.get('to')} on map "
                               f"'{mid}' references missing node(s): {missing}."})

        # Orphans: no edge touches the node and no connection leaves it.
        degree: dict = {nid: 0 for nid in node_ids}
        for e in edges:
            for nid in (e.get("from"), e.get("to")):
                if nid in degree:
                    degree[nid] += 1
        if len(nodes) > 1:
            for n in nodes:
                nid = n.get("id")
                if degree.get(nid, 0) == 0 and (mid, nid) not in endpoints:
                    problems.append({
                        "kind": "orphan_node", "map_id": mid, "node_id": nid,
                        "name": n.get("name", ""),
                        "message": f"Node {nid} ({n.get('name') or 'unnamed'}) on map "
                                   f"'{mid}' has no edges and no connections — it is "
                                   "unreachable."})

        # Connectivity: one map should be one component.
        components = _ms.connected_components(nodes, edges)
        if len(components) > 1:
            problems.append({
                "kind": "disconnected_map", "map_id": mid,
                "component_sizes": [len(c) for c in components],
                "samples": [c[0] for c in components],
                "message": f"Map '{mid}' splits into {len(components)} disconnected "
                           f"parts (sizes {[len(c) for c in components]}); sample node "
                           f"ids per part: {[c[0] for c in components]}."})

        # Unreachable maps: every map must be reachable from the root over
        # connections and parent anchors (the root itself never flags).
        if mid in unreachable:
            problems.append({
                "kind": "unreachable_map", "map_id": mid,
                "message": f"Map '{mid}' cannot be reached from the root map — "
                           "no chain of connections or parent anchors leads "
                           "to it."})

        # Link tokens in the prose fields (surface description + the
        # storyteller-only additional_details — same rules for both, N8 of
        # docs/design/node_info_layering_plan.md).
        cfg = rec.get("config") or {}
        span = min(float(cfg.get("map_width", 1000.0) or 1000.0),
                   float(cfg.get("map_height", 1000.0) or 1000.0))
        by_local_key = {join_key(n["name"]): n for n in nodes if n.get("name")}
        for n in nodes:
            if n.get("name") and not is_named(n["name"]):
                problems.append({
                    "kind": "placeholder_name", "map_id": mid, "node_id": n.get("id"),
                    "name": n.get("name", ""),
                    "message": f"Node {n.get('id')} on map '{mid}' has placeholder name {n.get('name')!r}. "
                               "Replace it with a setting-fitting name via edit_node."})
            if n.get("part_of") and n.get("relation") != "separate":
                anchor = by_local_key.get(join_key(n["part_of"]))
                if anchor is not None and anchor.get("id") != n.get("id"):
                    dist = math.hypot(
                        float(n.get("x", 0.0) or 0.0) - float(anchor.get("x", 0.0) or 0.0),
                        float(n.get("y", 0.0) or 0.0) - float(anchor.get("y", 0.0) or 0.0),
                    )
                    wrong_region = (
                        n.get("region") and anchor.get("region")
                        and join_key(n["region"]) != join_key(anchor["region"])
                    )
                    if dist > 0.28 * span or wrong_region:
                        problems.append({
                            "kind": "scattered_compound", "map_id": mid,
                            "node_id": n.get("id"),
                            "anchor_node_id": anchor.get("id"),
                            "message": f"Location {n.get('id')} ({n.get('name')}) belongs to '{anchor.get('name')}' "
                                       f"({anchor.get('id')}) on map '{mid}' but sits too far away "
                                       f"(dist={dist:.1f}, region={n.get('region') or '?'} vs {anchor.get('region') or '?'}). "
                                       "Move it beside its parent with move_node."})
            for prose_field in ("description", "additional_details"):
                text = n.get(prose_field) or ""
                broken, unresolved = [], []
                for m in _LINK_TOKEN.finditer(text):
                    target, label_part = m.group(1), m.group(2)
                    if target not in index:
                        broken.append(target)
                    elif not label_part:
                        unresolved.append(target)
                if broken:
                    problems.append({
                        "kind": "broken_link_token", "map_id": mid, "node_id": n.get("id"),
                        "field": prose_field, "targets": broken,
                        "message": f"{prose_field} of {n.get('id')} ({n.get('name') or 'unnamed'}) "
                                   f"references nonexistent node id(s): {broken}. Rework the "
                                   "text or fix the reference."})
                if unresolved:
                    problems.append({
                        "kind": "unresolved_link_token", "map_id": mid, "node_id": n.get("id"),
                        "field": prose_field, "targets": unresolved,
                        "message": f"{prose_field} of {n.get('id')} carries bare link token(s) "
                                   f"{unresolved} without a resolved '|Name (direction)' part; "
                                   "rewriting the text (describe rework or edit_node) "
                                   "resolves them."})

        # Coverage against the major-location floor.
        if major_floor is not None:
            majors = [n for n in nodes if n.get("importance", 0) >= major_floor]
            unnamed = [n.get("id") for n in majors if not n.get("name")]
            undescribed = [n.get("id") for n in majors if n.get("name") and not n.get("description")]
            if unnamed:
                problems.append({
                    "kind": "unnamed_major_nodes", "map_id": mid, "node_ids": unnamed,
                    "message": f"{len(unnamed)} major location(s) (importance >= "
                               f"{major_floor}) on map '{mid}' have no name yet: "
                               f"{unnamed}. Run the label pass over them."})
            if undescribed:
                problems.append({
                    "kind": "undescribed_major_nodes", "map_id": mid, "node_ids": undescribed,
                    "message": f"{len(undescribed)} named major location(s) on map "
                               f"'{mid}' have no description yet: {undescribed}. Run "
                               "the describe pass over them."})

    # Dangling connections (either end names a missing map or node) — checked
    # over every connection touching a scoped map.
    for c in _ms.connections(compiled):
        ends = [c.get("from") or {}, c.get("to") or {}]
        if map_id is not None and not any(e.get("map_id") == map_id for e in ends):
            continue
        bad = [e for e in ends
               if e.get("map_id") not in maps or e.get("node_id") not in index]
        if bad:
            problems.append({
                "kind": "dangling_connection", "connection_id": c.get("id"),
                "endpoints": bad,
                "message": f"Connection {c.get('id')} references missing map/node "
                           f"endpoint(s): {bad}."})

    # Unbound ideation notes (C5/N2): a subject note that matches nothing —
    # or several maps ambiguously — is a world-level contract failure. The
    # compiled world carries the brief; worlds without one no-op. Reported
    # only on unscoped lints: the finding belongs to no single map.
    if map_id is None:
        from wbworldgen.worldgen.notes import lint_notes
        problems.extend(lint_notes(compiled, compiled))

        # Codex contract (lorebook): declared-but-empty domains, entries
        # under undeclared domains, unbindable subjects. World-level like
        # the note lints — the findings belong to no single map.
        from wbworldgen.worldgen.codex import lint_codex
        problems.extend(lint_codex(compiled))

    stats = []
    for mid, rec in scoped.items():
        nodes = rec.get("nodes", [])
        entry = {
            "map_id": mid, "label": rec.get("label", mid),
            "nodes": len(nodes),
            "named": sum(1 for n in nodes if n.get("name")),
            "described": sum(1 for n in nodes if n.get("description")),
        }
        if major_floor is not None:
            majors = [n for n in nodes if n.get("importance", 0) >= major_floor]
            entry["majors"] = len(majors)
            entry["majors_named"] = sum(1 for n in majors if n.get("name"))
            entry["majors_described"] = sum(1 for n in majors if n.get("description"))
        stats.append(entry)

    return {"clean": not problems, "problem_count": len(problems),
            "problems": problems, "stats": stats}
