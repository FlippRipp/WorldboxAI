"""Bind authored named locations onto generated map nodes.

Works on the plain-dict node/edge shape (post-``to_dict``), so any generator's
output can be bound. Used by the overworld path (``generation/maps.py``), the
city generator and child-map expansion.
"""

import math

from wbworldgen.mapmodel import join_key


def bind_named_locations(nodes: list, named_locations: list,
                         edges: list = None,
                         anchor_pool: list = None) -> int:
    """Stamp authored named locations onto the most important unnamed nodes.

    ``anchor_pool`` lets callers expose already-bound anchors (such as district
    plazas) that are intentionally excluded from target ``nodes`` so ``part_of``
    landmarks can still find their parent compound.

    Anchoring iterates to a fixed point so multi-hop ``part_of`` chains resolve
    regardless of input order and honors ``relation``:
    - ``"inside"`` attaches to ``anchor["contained_locations"]`` and registers
      the child's name -> ``anchor`` so sub-children find the same compound.
    - ``"adjacent"`` picks the closest graph neighbor (expanding BFS rings ranked
      by Euclidean distance) and stamps ``compound_id``/``part_of``.
    - ``"near"`` picks the closest free node by Euclidean distance (preferring
      the anchor's region).
    - ``"separate"`` binds independently in its own region.
    """
    if not named_locations:
        return 0

    _key = join_key

    by_name = {}
    for n in (anchor_pool or []):
        if isinstance(n, dict) and n.get("name"):
            by_name.setdefault(_key(n.get("name")), n)
    for n in nodes:
        if n.get("name"):
            by_name[_key(n.get("name"))] = n

    free = sorted((n for n in nodes if not n.get("name")),
                  key=lambda n: -n.get("importance", 0))

    adjacency: dict = {}
    for e in edges or []:
        a, b = e.get("from"), e.get("to")
        if a and b:
            adjacency.setdefault(a, []).append(b)
            adjacency.setdefault(b, []).append(a)

    def _dist(a: dict, b: dict) -> float:
        return math.hypot(
            float(a.get("x", 0.0) or 0.0) - float(b.get("x", 0.0) or 0.0),
            float(a.get("y", 0.0) or 0.0) - float(b.get("y", 0.0) or 0.0),
        )

    def _stamp(node, loc, node_type, floor, anchor=None):
        node["name"] = loc.get("name", "")
        node["type"] = node_type
        if loc.get("description"):
            node["description"] = loc["description"]
        node["importance"] = max(node.get("importance", 0), floor)
        if loc.get("compound"):
            node["compound_id"] = loc["compound"]
        if anchor is not None:
            cid = anchor.get("compound_id") or anchor.get("id") or ""
            if cid:
                anchor.setdefault("compound_id", cid)
                node["compound_id"] = cid
            node["part_of"] = anchor.get("name") or loc.get("part_of", "")
            if loc.get("relation"):
                node["relation"] = loc["relation"]
        by_name[_key(node["name"])] = node

    def _nearest_free_bfs(anchor_node):
        """Closest unnamed node to anchor by graph BFS rings, ranked within the
        first non-empty ring by Euclidean distance (then higher importance)."""
        free_ids = {n.get("id"): n for n in free}
        aid = anchor_node.get("id")
        if aid in free_ids:
            return free_ids[aid]
        seen = {aid}
        frontier = [aid] if aid in adjacency else []
        while frontier:
            ring = []
            for nid in frontier:
                for nb in adjacency.get(nid, []):
                    if nb not in seen:
                        seen.add(nb)
                        ring.append(nb)
            hits = [free_ids[nid] for nid in ring if nid in free_ids]
            if hits:
                return min(hits, key=lambda n: (_dist(anchor_node, n), -n.get("importance", 0)))
            frontier = ring
        # Anchor node may have no edges in target subgraph — fall back to spatial proximity.
        if free:
            return min(free, key=lambda n: (_dist(anchor_node, n), -n.get("importance", 0)))
        return None

    def _nearest_free_spatial(anchor_node, region_key: str = ""):
        if not free:
            return None
        pool = free
        if region_key:
            reg_hits = [n for n in free if _key(n.get("region")) == region_key]
            if reg_hits:
                pool = reg_hits
        return min(pool, key=lambda n: (_dist(anchor_node, n), -n.get("importance", 0)))

    pending = [l for l in named_locations if _key(l.get("name")) not in by_name]
    standalone = [
        l for l in pending
        if not l.get("part_of") or l.get("relation") == "separate"
    ]
    anchored = [
        l for l in pending
        if l.get("part_of") and l.get("relation") != "separate"
    ]

    bound = 0

    def _floor_for(loc):
        return ("settlement", 8) if loc.get("category") == "settlement" \
            else ("landmark", 6)

    def _take_free(loc):
        """Most important free node, preferring the location's own region
        when the map's nodes carry region labels."""
        if not free:
            return None
        region = _key(loc.get("region"))
        if region:
            node = next((n for n in free if _key(n.get("region")) == region), None)
            if node is not None:
                free.remove(node)
                return node
        return free.pop(0)

    for loc in sorted(standalone, key=lambda l: _floor_for(l)[0] != "settlement"):
        node = _take_free(loc)
        if node is None:
            break
        node_type, floor = _floor_for(loc)
        _stamp(node, loc, node_type, floor)
        bound += 1

    # Fixed-point resolution so multi-hop part_of chains work regardless of order.
    remaining = list(anchored)
    while remaining:
        next_remaining = []
        progressed = False
        for loc in remaining:
            anchor = by_name.get(_key(loc.get("part_of")))
            if anchor is None:
                next_remaining.append(loc)
                continue
            progressed = True
            node_type, floor = _floor_for(loc)
            rel = loc.get("relation") or "adjacent"
            if rel == "inside":
                contained = anchor.setdefault("contained_locations", [])
                if _key(loc.get("name")) not in {_key(c.get("name")) for c in contained}:
                    contained.append({"name": loc.get("name", ""),
                                      "description": loc.get("description", "")})
                    bound += 1
                # Child index points to container so grandchild part_of still binds to the compound.
                by_name.setdefault(_key(loc.get("name")), anchor)
                continue
            if rel == "near":
                reg_key = _key(loc.get("region") or anchor.get("region"))
                node = _nearest_free_spatial(anchor, reg_key)
            else:
                node = _nearest_free_bfs(anchor)
            if node is not None:
                free.remove(node)
                _stamp(node, loc, node_type, floor, anchor=anchor)
                bound += 1
            else:
                node = _take_free(loc)
                if node is not None:
                    _stamp(node, loc, node_type, floor, anchor=anchor)
                    bound += 1
        remaining = next_remaining
        if not progressed:
            break

    for loc in remaining:
        node = _take_free(loc)
        if node is None:
            break
        node_type, floor = _floor_for(loc)
        _stamp(node, loc, node_type, floor)
        bound += 1
    return bound
