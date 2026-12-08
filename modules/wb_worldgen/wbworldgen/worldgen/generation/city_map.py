"""City map generator glue: street network -> playable world-map dict.

Runs the roadnet algorithm (``roadnet.py``) inside an organic city
boundary, clusters the resulting blocks (planar faces) into the authored
districts, and derives a bounded playable layer from the geometry:

- one plaza per district (``type=settlement``) — travel hubs and start
  location candidates;
- venues on blocks (``type=landmark``) — the enrichable places of the city;
- a few avenue crossroads and street-corner waypoints for texture.

The full street fabric is exported as ``roads`` polylines (tier
``avenue``/``street``) attributed to the nearest playable nodes so
fog-of-war reveal keeps working; playable ``edges`` are street-routed
adjacencies whose ``distance`` is the actual path length along streets.
"""

import heapq
import math
import random

from wbworldgen.worldgen.generation.binding import bind_named_locations
from wbworldgen.worldgen.generation.roadnet import (
    DEFAULT_LEVELS,
    OUTWARD_GENERATIONS,
    generate_roadnet,
    point_in_polygon,
    polygon_area,
    polygon_centroid,
)

GENERATOR_ID = "city_roadnet"
MIN_PLAYABLE = 30
MAX_PLAYABLE = 120
_FALLBACK_DISTRICTS = 4
_EDGE_KNN = 3
_PLAYABLE_DEGREE_CAP = 5


def _city_boundary(rng, width, height):
    """Jittered ellipse so the city silhouette reads organic."""
    n = rng.randint(16, 24)
    cx, cy = width / 2.0, height / 2.0
    base = rng.uniform(0.24, 0.36)
    pts = []
    for i in range(n):
        ang = 2.0 * math.pi * i / n + rng.uniform(-0.5, 0.5) * math.pi / n
        r = base * rng.uniform(0.90, 1.12)
        pts.append((cx + math.cos(ang) * r * width,
                    cy + math.sin(ang) * r * height))
    return pts


def _city_plan(rng, width, height):
    """Pick a starting arrangement — the article gets its shape variety from
    different seed-node layouts: a ring road, a center with cardinal seeds,
    a line (long narrow city), or two nuclei."""
    mode = rng.choices(("ring", "radial", "linear", "twin"),
                       weights=(3, 2, 1, 1))[0]
    cx, cy = width / 2.0, height / 2.0
    if mode == "ring":
        return {"mode": mode, "boundary": _city_boundary(rng, width, height),
                "seed_points": None, "generations": 0}
    if mode == "radial":
        r = rng.uniform(0.16, 0.23) * min(width, height)
        pts = [(cx, cy)]
        for i in range(4):
            a = math.pi / 2.0 * i + rng.uniform(-0.35, 0.35)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
        gens = rng.uniform(2.0, 2.6)
    elif mode == "linear":
        a = rng.uniform(0.0, math.pi)
        n = rng.randint(3, 5)
        span = 0.48 * max(width, height)
        pts = []
        for i in range(n):
            t = (i / (n - 1) - 0.5) * span
            pts.append((cx + t * math.cos(a) + rng.uniform(-40, 40),
                        cy + t * math.sin(a) + rng.uniform(-40, 40)))
        gens = rng.uniform(1.6, 2.2)
    else:  # twin nuclei
        a = rng.uniform(0.0, math.pi)
        r = rng.uniform(0.15, 0.21) * min(width, height)
        pts = [(cx + r * math.cos(a), cy + r * math.sin(a)),
               (cx - r * math.cos(a), cy - r * math.sin(a))]
        gens = rng.uniform(2.0, 2.6)
    pts = [(min(max(x, 60.0), width - 60.0), min(max(y, 60.0), height - 60.0))
           for x, y in pts]
    return {"mode": mode, "boundary": None, "seed_points": pts,
            "generations": gens}


def _district_names(compiled_world, rng):
    entries = (compiled_world or {}).get("regions", {}).get("regions", []) or []
    names = []
    for entry in entries:
        name = (entry.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    if not names:
        names = [f"District {i + 1}" for i in range(_FALLBACK_DISTRICTS)]
    return names, entries


def _face_adjacency(faces):
    """Faces sharing an undirected boundary edge are adjacent."""
    edge_faces = {}
    for fi, face in enumerate(faces):
        n = len(face)
        for k in range(n):
            a, b = face[k], face[(k + 1) % n]
            edge_faces.setdefault((a, b) if a < b else (b, a), []).append(fi)
    adj = {fi: set() for fi in range(len(faces))}
    for owners in edge_faces.values():
        for i in owners:
            for j in owners:
                if i != j:
                    adj[i].add(j)
    return adj


def _farthest_point_seeds(centroids, order_hint, count):
    """Greedy farthest-point sampling; first seed = order_hint[0]."""
    seeds = [order_hint[0]]
    while len(seeds) < count:
        best, best_d = None, -1.0
        for fi in order_hint:
            if fi in seeds:
                continue
            d = min(math.dist(centroids[fi], centroids[s]) for s in seeds)
            if d > best_d:
                best_d, best = d, fi
        if best is None:
            break
        seeds.append(best)
    return seeds


def _assign_districts(faces, centroids, adj, count, eligible, area_by_face=None):
    """Balanced contiguous region growing over the face-adjacency graph."""
    areas = area_by_face if area_by_face is not None else _AREA_CACHE
    interior = [fi for fi in sorted(eligible)
                if len(adj[fi] & eligible) >= 2] or sorted(eligible)
    hint = sorted(interior, key=lambda fi: -abs(areas[fi]))
    seeds = _farthest_point_seeds(centroids, hint, count)
    assignment = {fi: di for di, fi in enumerate(seeds)}
    frontier = {di: [fi] for di, fi in enumerate(seeds)}
    area = {di: abs(areas[fi]) for di, fi in enumerate(seeds)}
    heap = [(area[di], di) for di in frontier]
    heapq.heapify(heap)
    while heap:
        a, di = heapq.heappop(heap)
        if a != area[di]:
            continue  # stale entry
        grabbed = None
        queue = frontier[di]
        while queue and grabbed is None:
            fi = queue[0]
            for nb in sorted(adj[fi]):
                if nb in eligible and nb not in assignment:
                    grabbed = nb
                    break
            if grabbed is None:
                queue.pop(0)  # frontier face exhausted
        if grabbed is None:
            continue  # district can grow no further
        assignment[grabbed] = di
        queue.append(grabbed)
        area[di] += abs(areas[grabbed])
        heapq.heappush(heap, (area[di], di))
    for fi in range(len(faces)):
        if fi not in assignment:
            nearest = min(assignment,
                          key=lambda o: math.dist(centroids[fi], centroids[o]))
            assignment[fi] = assignment[nearest]
    return assignment


# polygon area cache filled per build (module-level to keep helpers simple)
_AREA_CACHE = {}


def polygon_area_cached(fi):
    return _AREA_CACHE[fi]


def _longest_edge_midpoint(poly):
    best, best_len = None, -1.0
    n = len(poly)
    for i in range(n):
        p, q = poly[i], poly[(i + 1) % n]
        d = math.dist(p, q)
        if d > best_len:
            best_len = d
            best = ((p[0] + q[0]) / 2.0, (p[1] + q[1]) / 2.0)
    return best


def _pull(p, target, t):
    return (p[0] + (target[0] - p[0]) * t, p[1] + (target[1] - p[1]) * t)


def _street_graph(net):
    graph = {i: [] for i in range(len(net.points))}
    for a, b in net.edges:
        d = math.dist(net.points[a], net.points[b])
        graph[a].append((b, d))
        graph[b].append((a, d))
    return graph


def _dijkstra(graph, source):
    dist = {source: 0.0}
    heap = [(0.0, source)]
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist.get(u, math.inf):
            continue
        for v, w in graph[u]:
            nd = d + w
            if nd < dist.get(v, math.inf):
                dist[v] = nd
                heapq.heappush(heap, (nd, v))
    return dist


def _nearest_owner(graph, sources):
    """Multi-source Dijkstra: every street vertex -> owning playable id."""
    dist = {}
    owner = {}
    heap = []
    for vertex, pid in sources:
        if vertex not in dist or 0.0 < dist[vertex]:
            dist[vertex] = 0.0
            owner[vertex] = pid
            heapq.heappush(heap, (0.0, vertex, pid))
    while heap:
        d, u, pid = heapq.heappop(heap)
        if d > dist.get(u, math.inf):
            continue
        for v, w in graph[u]:
            nd = d + w
            if nd < dist.get(v, math.inf):
                dist[v] = nd
                owner[v] = pid
                heapq.heappush(heap, (nd, v, pid))
    return owner


def build_city_map(spec: dict) -> dict:
    """Build the standard {nodes, edges, regions, config, roads} map dict.

    spec: {compiled_world, total_nodes?, map_width?, map_height?, seed?,
    id_prefix?}.
    """
    compiled = spec.get("compiled_world") or {}
    budget = int(spec.get("total_nodes") or 60)
    budget = max(MIN_PLAYABLE, min(MAX_PLAYABLE, budget))
    seed = spec.get("seed")
    if not seed:
        seed = random.randrange(1, 2 ** 31)
    seed = int(seed)
    id_prefix = spec.get("id_prefix", "") or ""
    rng = random.Random(seed)

    if spec.get("map_width") and spec.get("map_height"):
        width = float(spec["map_width"])
        height = float(spec["map_height"])
    else:
        # Vary the canvas shape per city; the longest side stays 1000.
        aspect = rng.choice((1.0, 1.0, 1.3, 1.6))
        width, height = 1000.0, round(1000.0 / aspect)
        if rng.random() < 0.5:
            width, height = height, width

    # Generate on an overscanned virtual canvas so organic growth is never
    # clipped by the map border, then uniformly scale/centre the result into
    # the real map — the fringe peters out instead of squishing into a box.
    over = 1.5
    off = ((over - 1.0) / 2.0 * width, (over - 1.0) / 2.0 * height)
    plan = _city_plan(rng, width, height)
    boundary = plan["boundary"]
    if boundary is not None:
        boundary = [(x + off[0], y + off[1]) for x, y in boundary]
    seed_pts = plan["seed_points"]
    if seed_pts is not None:
        seed_pts = [(x + off[0], y + off[1]) for x, y in seed_pts]
    net = generate_roadnet(seed, width * over, height * over, DEFAULT_LEVELS,
                           boundary,
                           outward_generations=OUTWARD_GENERATIONS,
                           seed_points=seed_pts,
                           seed_generations=plan["generations"])
    xs = [p[0] for p in net.points]
    ys = [p[1] for p in net.points]
    pad = 0.025 * min(width, height)
    bcx, bcy = (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0
    scale = min(1.0,
                (width - 2 * pad) / max(1.0, max(xs) - min(xs)),
                (height - 2 * pad) / max(1.0, max(ys) - min(ys)))

    def _fit(p):
        return ((p[0] - bcx) * scale + width / 2.0,
                (p[1] - bcy) * scale + height / 2.0)

    net.points = [_fit(p) for p in net.points]
    if boundary is not None:
        boundary = [_fit(p) for p in boundary]
    if seed_pts is not None:
        seed_pts = [_fit(p) for p in seed_pts]
    faces = net.faces
    area_by_face = {
        fi: polygon_area([net.points[i] for i in face])
        for fi, face in enumerate(faces)
    }
    centroids = [polygon_centroid([net.points[i] for i in face])
                 for face in faces]

    # Blocks outside the city core belong to the outskirts: streets render
    # there, but districts, plazas and venues stay in the core. Ring cities
    # bound the core with the boundary polygon; seed-grown cities bound it
    # by distance to the arterial seed points.
    if boundary is not None:
        def _is_core(p):
            return point_in_polygon(p, boundary)
    else:
        seeds_xy = seed_pts
        reach = (plan["generations"] * DEFAULT_LEVELS[0].extension_max
                 * 0.75 * scale)

        def _is_core(p):
            return min(math.dist(p, s) for s in seeds_xy) <= reach
    core_vertex = [_is_core(p) for p in net.points]
    core_faces = {fi for fi in range(len(faces)) if _is_core(centroids[fi])}
    if not core_faces:
        core_faces = set(range(len(faces)))

    names, region_entries = _district_names(compiled, rng)
    count = max(1, min(len(names), len(core_faces)))
    names = names[:count]
    adj = _face_adjacency(faces)
    face_district = _assign_districts(faces, centroids, adj, count, core_faces, area_by_face)

    district_faces = {di: [] for di in range(count)}
    for fi in core_faces:
        district_faces[face_district[fi]].append(fi)
    for di in district_faces:
        district_faces[di].sort(key=lambda fi: -abs(area_by_face[fi]))
    district_area = {di: sum(abs(area_by_face[fi]) for fi in fis)
                     for di, fis in district_faces.items()}
    heart = max(district_area, key=district_area.get) if district_area else 0

    nodes = []
    used_faces = set()

    def _add_node(pos, node_type, importance, district, city_kind):
        nid = f"{id_prefix}c_{len(nodes) + 1}"
        nodes.append({
            "id": nid,
            "x": round(min(max(pos[0], 0.0), width), 4),
            "y": round(min(max(pos[1], 0.0), height), 4),
            "importance": importance,
            "name": "",
            "description": "",
            "label_description": "",
            "type": node_type,
            "region": names[district],
            "city_kind": city_kind,
        })
        return nid

    # Plazas: one per district, on its largest block.
    plaza_ids = {}
    for di in range(count):
        if not district_faces[di]:
            continue
        fi = district_faces[di][0]
        used_faces.add(fi)
        poly = [net.points[i] for i in faces[fi]]
        pos = _pull(centroids[fi], _longest_edge_midpoint(poly), 0.5)
        plaza_ids[di] = _add_node(
            pos, "settlement", 8 if di == heart else 7, di, "plaza")

    # Venues: round-robin across districts over the remaining largest blocks.
    n_crossroads = max(2, budget // 8)
    n_waypoints = max(2, budget // 10)
    n_venues = max(count, budget - len(nodes) - n_crossroads - n_waypoints)
    cursor = {di: 1 for di in range(count)}
    di = 0
    placed = 0
    stalled = 0
    while placed < n_venues and stalled < count:
        fis = district_faces[di % count]
        c = cursor[di % count]
        if c < len(fis):
            fi = fis[c]
            cursor[di % count] += 1
            if fi not in used_faces:
                used_faces.add(fi)
                poly = [net.points[i] for i in faces[fi]]
                pos = _pull(centroids[fi], _longest_edge_midpoint(poly), 0.7)
                area = abs(area_by_face[fi])
                big = sorted(area_by_face.values(), key=abs)[-1]
                importance = 4 + min(2, int(2.9 * area / abs(big)))
                _add_node(pos, "landmark", importance, di % count, "venue")
                placed += 1
            stalled = 0
        else:
            stalled += 1
        di += 1

    def _vertex_district(v):
        p = net.points[v]
        nearest = min(range(len(faces)),
                      key=lambda fi: math.dist(p, centroids[fi]))
        return face_district[nearest]

    # Crossroads: intersections where level-0 avenues meet.
    vertex_used = set()
    avenue_deg = {}
    for (a, b), lvl in net.edge_levels.items():
        if lvl == 0:
            avenue_deg[a] = avenue_deg.get(a, 0) + 1
            avenue_deg[b] = avenue_deg.get(b, 0) + 1
    candidates = sorted(v for v, d in avenue_deg.items()
                        if d >= 2 and v not in net.anchors and core_vertex[v])
    node_positions = [(n["x"], n["y"]) for n in nodes]

    def _spread_pick(cands, want, min_gap):
        picked = []
        for v in cands:
            if len(picked) >= want:
                break
            p = net.points[v]
            near_node = any(math.dist(p, q) < min_gap for q in node_positions)
            near_pick = any(math.dist(p, net.points[o]) < min_gap for o in picked)
            if not near_node and not near_pick:
                picked.append(v)
        return picked

    for v in _spread_pick(candidates, n_crossroads, DEFAULT_LEVELS[0].clearance):
        vertex_used.add(v)
        _add_node(net.points[v], "crossroads", 3 if avenue_deg.get(v, 0) >= 3 else 2,
                  _vertex_district(v), "corner")

    # Waypoints: spread street corners to fill the budget.
    remaining = budget - len(nodes)
    if remaining > 0:
        corner_cands = sorted(v for v in range(len(net.points))
                              if v not in vertex_used and v not in net.anchors
                              and core_vertex[v])
        node_positions = [(n["x"], n["y"]) for n in nodes]
        for v in _spread_pick(corner_cands, remaining,
                              DEFAULT_LEVELS[1].clearance * 1.5):
            _add_node(net.points[v], "waypoint", 1 + (net.point_levels[v] == 0),
                      _vertex_district(v), "corner")

    # Snap playable nodes to street vertices, route edges along streets.
    graph = _street_graph(net)
    snap = {}
    for n in nodes:
        p = (n["x"], n["y"])
        snap[n["id"]] = min(range(len(net.points)),
                            key=lambda v: math.dist(p, net.points[v]))
    by_snap = {}
    for nid, v in snap.items():
        by_snap.setdefault(v, nid)

    dists = {}  # (id_a, id_b) sorted -> street distance
    for n in nodes:
        dist = _dijkstra(graph, snap[n["id"]])
        for m in nodes:
            if m["id"] <= n["id"]:
                continue
            d = dist.get(snap[m["id"]])
            if d is not None:
                key = (n["id"], m["id"])
                straight = math.dist((n["x"], n["y"]), (m["x"], m["y"]))
                dists[key] = max(d, straight * 0.5) or 1.0

    edges = []
    edge_keys = set()
    degree = {n["id"]: 0 for n in nodes}

    def _add_playable_edge(key):
        if key in edge_keys:
            return
        edge_keys.add(key)
        degree[key[0]] += 1
        degree[key[1]] += 1
        edges.append({"from": key[0], "to": key[1],
                      "distance": round(dists[key], 1)})

    # Minimum spanning tree first (guarantees one component)...
    ids = [n["id"] for n in nodes]
    in_tree = {ids[0]}
    while len(in_tree) < len(ids):
        best = None
        for key, d in dists.items():
            a_in, b_in = key[0] in in_tree, key[1] in in_tree
            if a_in == b_in:
                continue
            if best is None or d < dists[best]:
                best = key
        if best is None:
            break  # unreachable snap (shouldn't happen on a connected net)
        _add_playable_edge(best)
        in_tree.update(best)
    # ...then k nearest neighbors for local texture, under a degree cap.
    for n in nodes:
        neigh = sorted((key for key in dists if n["id"] in key),
                       key=lambda key: dists[key])
        added = 0
        for key in neigh:
            if added >= _EDGE_KNN:
                break
            if key in edge_keys:
                added += 1
                continue
            if degree[key[0]] >= _PLAYABLE_DEGREE_CAP or \
               degree[key[1]] >= _PLAYABLE_DEGREE_CAP:
                continue
            _add_playable_edge(key)
            added += 1

    # Street fabric export, owned by nearest playable nodes. Same-tier runs
    # through degree-2 vertices merge into single polylines — an order of
    # magnitude fewer road entries for the SVG renderer to draw.
    owner = _nearest_owner(graph, [(snap[nid], nid) for nid in snap])
    fallback = ids[0]

    def _tier(lvl):
        return "avenue" if lvl == 0 else "lane" if lvl >= 3 else "street"

    adj_by_tier = {}
    for (a, b), lvl in net.edge_levels.items():
        t = _tier(lvl)
        adj_by_tier.setdefault(t, {}).setdefault(a, set()).add(b)
        adj_by_tier[t].setdefault(b, set()).add(a)

    _MAX_STROKE = 10  # segments per polyline; keeps fog reveal granular

    def _extend(chain, tadj, used):
        while len(chain) <= _MAX_STROKE:
            tail, prev = chain[-1], chain[-2]
            pt, pp = net.points[tail], net.points[prev]
            din = (pt[0] - pp[0], pt[1] - pp[1])
            nin = math.hypot(*din)
            best, best_align = None, 0.77  # only continue near-straight (<40 deg)
            for n in sorted(tadj.get(tail, ())):
                if n == prev:
                    continue
                if ((tail, n) if tail < n else (n, tail)) in used:
                    continue
                pn = net.points[n]
                dout = (pn[0] - pt[0], pn[1] - pt[1])
                nout = math.hypot(*dout)
                if nin < 1e-9 or nout < 1e-9:
                    continue
                align = (din[0] * dout[0] + din[1] * dout[1]) / (nin * nout)
                if align > best_align:
                    best_align, best = align, n
            if best is None:
                break
            used.add((tail, best) if tail < best else (best, tail))
            chain.append(best)

    roads = []
    used = set()
    for (a, b) in sorted(net.edges):
        if (a, b) in used:
            continue
        lvl = net.edge_levels.get((a, b), 1)
        t = _tier(lvl)
        tadj = adj_by_tier[t]
        chain = [a, b]
        used.add((a, b))
        # Grow the stroke both ways along near-straight same-tier segments.
        _extend(chain, tadj, used)
        chain.reverse()
        _extend(chain, tadj, used)
        roads.append({
            "from": owner.get(chain[0], fallback),
            "to": owner.get(chain[-1], fallback),
            "path": [[round(net.points[v][0], 2), round(net.points[v][1], 2)]
                     for v in chain],
            "tier": t,
            "importance": 5 if lvl == 0 else 2 if lvl < 3 else 1,
        })

    regions = []
    for di in range(count):
        member_ids = [n["id"] for n in nodes if n["region"] == names[di]]
        regions.append({
            "region_name": names[di],
            "node_ids": member_ids,
            "center_node_id": plaza_ids.get(di, member_ids[0] if member_ids else ""),
        })

    # Authored district content (faction seats, landmarks) binds onto the
    # district's own nodes; leftover entries without a district bind anywhere.
    entry_by_name = {(e.get("name") or "").strip(): e for e in region_entries}
    for di, name in enumerate(names):
        named = (entry_by_name.get(name) or {}).get("named_locations") or []
        if named:
            members = [n for n in nodes if n["region"] == name]
            settlements = [l for l in named if l.get("category") == "settlement"]
            landmarks = [l for l in named if l.get("category") != "settlement"]
            # Faction seats may claim the plaza; landmarks keep off it so the
            # district center stays settlement-typed.
            bind_named_locations(members, settlements, edges)
            bind_named_locations(
                [n for n in members if n.get("city_kind") != "plaza"], landmarks,
                edges, anchor_pool=members)
    stray = [loc for name, e in entry_by_name.items() if name not in names
             for loc in (e.get("named_locations") or [])]
    if stray:
        bind_named_locations(nodes, stray, edges)

    config = {
        "total_nodes": budget,
        "map_width": width,
        "map_height": height,
        "seed": seed,
        "city_plan": plan["mode"],
        "generator_id": GENERATOR_ID,
        "generated_from": compiled.get("generated_from", ""),
    }
    return {
        "nodes": nodes,
        "edges": edges,
        "regions": regions,
        "config": config,
        "roads": roads,
        "generator_id": GENERATOR_ID,
    }


def _export_city_roads(net, graph, snap, nodes) -> list[dict]:
    owner = _nearest_owner(graph, [(snap[nid], nid) for nid in snap])
    fallback = nodes[0]["id"] if nodes else ""

    def _tier(lvl):
        return "avenue" if lvl == 0 else "lane" if lvl >= 3 else "street"

    adj_by_tier = {}
    for (a, b), lvl in net.edge_levels.items():
        t = _tier(lvl)
        adj_by_tier.setdefault(t, {}).setdefault(a, set()).add(b)
        adj_by_tier[t].setdefault(b, set()).add(a)

    max_stroke = 10

    def _extend(chain, tadj, used):
        while len(chain) <= max_stroke:
            tail, prev = chain[-1], chain[-2]
            pt, pp = net.points[tail], net.points[prev]
            din = (pt[0] - pp[0], pt[1] - pp[1])
            nin = math.hypot(*din)
            best, best_align = None, 0.77
            for n in sorted(tadj.get(tail, ())):
                if n == prev:
                    continue
                if ((tail, n) if tail < n else (n, tail)) in used:
                    continue
                pn = net.points[n]
                dout = (pn[0] - pt[0], pn[1] - pt[1])
                nout = math.hypot(*dout)
                if nin < 1e-9 or nout < 1e-9:
                    continue
                align = (din[0] * dout[0] + din[1] * dout[1]) / (nin * nout)
                if align > best_align:
                    best_align, best = align, n
            if best is None:
                break
            used.add((tail, best) if tail < best else (best, tail))
            chain.append(best)

    roads = []
    used = set()
    for (a, b) in sorted(net.edges):
        if (a, b) in used:
            continue
        lvl = net.edge_levels.get((a, b), 1)
        t = _tier(lvl)
        tadj = adj_by_tier[t]
        chain = [a, b]
        used.add((a, b))
        _extend(chain, tadj, used)
        chain.reverse()
        _extend(chain, tadj, used)
        roads.append({
            "from": owner.get(chain[0], fallback),
            "to": owner.get(chain[-1], fallback),
            "path": [[round(net.points[v][0], 2), round(net.points[v][1], 2)]
                     for v in chain],
            "tier": t,
            "importance": 5 if lvl == 0 else 2 if lvl < 3 else 1,
        })
    return roads


def _collect_authored_city_locations(compiled: dict, explicit_locations: list = None) -> list[dict]:
    from wbworldgen.mapmodel import join_key
    if explicit_locations:
        return [dict(l) for l in explicit_locations if isinstance(l, dict) and l.get("name")]
    locs = []
    seen = set()
    for reg in (compiled.get("regions") or {}).get("regions") or []:
        rname = str(reg.get("name") or "").strip()
        for loc in reg.get("named_locations") or []:
            nm = str(loc.get("name") or "").strip()
            if not nm or join_key(nm) in seen:
                continue
            seen.add(join_key(nm))
            entry = dict(loc)
            if rname and not entry.get("region"):
                entry["region"] = rname
            locs.append(entry)
    for m in ((compiled.get("maps") or {}).values() if isinstance(compiled.get("maps"), dict) else []):
        for lm in m.get("landmarks") or []:
            if not isinstance(lm, dict):
                continue
            nm = str(lm.get("name") or "").strip()
            if not nm or join_key(nm) in seen:
                continue
            seen.add(join_key(nm))
            locs.append({
                "name": nm,
                "category": "landmark",
                "description": str(lm.get("description") or "").strip(),
                "region": str(lm.get("region") or "").strip(),
                "part_of": str(lm.get("part_of") or "").strip(),
                "relation": str(lm.get("relation") or "").strip(),
            })
    return locs


def build_authored_city_map(spec: dict) -> dict:
    """Build an intentional, semantics-first city map using roadnet street
    geometry while placing ONLY authored named places (zero filler nodes) and
    enforcing hard street-adjacent compound grouping for ``part_of`` entities.
    """
    from wbworldgen.mapmodel import join_key

    compiled = spec.get("compiled_world") or {}
    seed = int(spec.get("seed") or random.randrange(1, 2**31))
    id_prefix = spec.get("id_prefix", "") or ""
    minutes_per_leg = float(spec.get("minutes_per_leg") or 12.0)
    materialize_inside = bool(spec.get("materialize_inside", False))
    rng = random.Random(seed)

    if spec.get("map_width") and spec.get("map_height"):
        width = float(spec["map_width"])
        height = float(spec["map_height"])
    else:
        aspect = rng.choice((1.0, 1.0, 1.3, 1.6))
        width, height = 1000.0, round(1000.0 / aspect)
        if rng.random() < 0.5:
            width, height = height, width

    over = 1.5
    off = ((over - 1.0) / 2.0 * width, (over - 1.0) / 2.0 * height)
    plan = _city_plan(rng, width, height)
    boundary = [(x + off[0], y + off[1]) for x, y in plan["boundary"]] if plan["boundary"] is not None else None
    seed_pts = [(x + off[0], y + off[1]) for x, y in plan["seed_points"]] if plan["seed_points"] is not None else None
    net = generate_roadnet(
        seed, width * over, height * over, DEFAULT_LEVELS, boundary,
        outward_generations=OUTWARD_GENERATIONS,
        seed_points=seed_pts,
        seed_generations=plan["generations"],
    )
    xs = [p[0] for p in net.points]
    ys = [p[1] for p in net.points]
    pad = 0.025 * min(width, height)
    bcx, bcy = (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0
    scale = min(
        1.0,
        (width - 2 * pad) / max(1.0, max(xs) - min(xs)),
        (height - 2 * pad) / max(1.0, max(ys) - min(ys)),
    )

    def _fit(p):
        return ((p[0] - bcx) * scale + width / 2.0,
                (p[1] - bcy) * scale + height / 2.0)

    net.points = [_fit(p) for p in net.points]
    if boundary is not None:
        boundary = [_fit(p) for p in boundary]
    if seed_pts is not None:
        seed_pts = [_fit(p) for p in seed_pts]
    faces = net.faces
    area_by_face = {fi: polygon_area([net.points[i] for i in face]) for fi, face in enumerate(faces)}
    centroids = [polygon_centroid([net.points[i] for i in face]) for face in faces]

    if boundary is not None:
        def _is_core(p):
            return point_in_polygon(p, boundary)
    else:
        seeds_xy = seed_pts
        reach = plan["generations"] * DEFAULT_LEVELS[0].extension_max * 0.75 * scale

        def _is_core(p):
            return min(math.dist(p, s) for s in seeds_xy) <= reach

    core_faces = {fi for fi in range(len(faces)) if _is_core(centroids[fi])} or set(range(len(faces)))
    names, _region_entries = _district_names(compiled, rng)
    count = max(1, min(len(names), len(core_faces)))
    names = names[:count]
    adj = _face_adjacency(faces)
    face_district = _assign_districts(faces, centroids, adj, count, core_faces, area_by_face)

    district_faces = {di: [] for di in range(count)}
    for fi in core_faces:
        district_faces[face_district[fi]].append(fi)
    for di in district_faces:
        district_faces[di].sort(key=lambda fi: -abs(area_by_face[fi]))
    district_by_key = {join_key(nm): di for di, nm in enumerate(names)}

    raw_locs = _collect_authored_city_locations(compiled, spec.get("locations"))
    if not raw_locs:
        raw_locs = [
            {"name": f"{nm} Square", "category": "settlement", "description": "", "region": nm}
            for nm in names
        ]

    nodes: list[dict] = []
    used_faces: set[int] = set()
    face_of_node: dict[str, int] = {}
    placed_by_name: dict[str, dict] = {}
    district_has_plaza: set[int] = set()
    fallback_di = 0

    def _face_point(fi: int, toward: tuple = None) -> tuple[float, float]:
        poly = [net.points[i] for i in faces[fi]]
        base = _pull(centroids[fi], _longest_edge_midpoint(poly), 0.45)
        if toward is not None:
            base = _pull(base, toward, 0.35)
        return (
            round(min(max(base[0], 20.0), width - 20.0), 4),
            round(min(max(base[1], 20.0), height - 20.0), 4),
        )

    def _create_node(pos: tuple[float, float], loc: dict, di: int, *,
                     city_kind: str, fi: int = None, anchor: dict = None) -> dict:
        nid = f"{id_prefix}c_{len(nodes) + 1}"
        cat = str(loc.get("category") or "landmark").lower()
        ntype = "settlement" if cat == "settlement" else "landmark"
        imp = 8 if ntype == "settlement" else (7 if city_kind == "plaza" else 6)
        node = {
            "id": nid,
            "name": str(loc.get("name") or "").strip(),
            "type": ntype,
            "x": round(min(max(float(pos[0]), 20.0), width - 20.0), 4),
            "y": round(min(max(float(pos[1]), 20.0), height - 20.0), 4),
            "importance": imp,
            "description": str(loc.get("description") or "").strip(),
            "label_description": str(loc.get("label_description") or "").strip(),
            "region": names[di] if 0 <= di < len(names) else "",
            "city_kind": city_kind,
        }
        if anchor is not None:
            cid = anchor.get("compound_id") or f"cmp_{anchor['id']}"
            anchor["compound_id"] = cid
            node["compound_id"] = cid
            node["part_of"] = anchor["name"]
            if loc.get("relation"):
                node["relation"] = loc["relation"]
        elif loc.get("compound"):
            node["compound_id"] = str(loc["compound"])
        nodes.append(node)
        if fi is not None:
            face_of_node[nid] = fi
        placed_by_name[join_key(node["name"])] = node
        return node

    standalone = [l for l in raw_locs if not l.get("part_of") or l.get("relation") == "separate"]
    anchored = [l for l in raw_locs if l.get("part_of") and l.get("relation") != "separate"]

    # 1) Place standalone locations (settlements first) well-spread across their districts.
    for loc in sorted(standalone, key=lambda l: l.get("category") != "settlement"):
        rkey = join_key(loc.get("region", ""))
        di = district_by_key.get(rkey)
        if di is None:
            di = fallback_di % count
            fallback_di += 1
        cands = [fi for fi in district_faces.get(di, []) if fi not in used_faces]
        if not cands:
            cands = [fi for fi in sorted(core_faces) if fi not in used_faces]
        if cands:
            if nodes:
                fi = max(
                    cands[:max(1, min(12, len(cands)))],
                    key=lambda cand: min(math.dist(centroids[cand], (n["x"], n["y"])) for n in nodes),
                )
            else:
                fi = cands[0]
            used_faces.add(fi)
            pos = _face_point(fi)
        else:
            fi = None
            pos = (width / 2.0 + rng.uniform(-60, 60), height / 2.0 + rng.uniform(-60, 60))
        ck = "venue"
        if loc.get("category") == "settlement" and di not in district_has_plaza:
            ck = "plaza"
            district_has_plaza.add(di)
        _create_node(pos, loc, di, city_kind=ck, fi=fi)

    # 2) Fixed-point resolution of compound / anchored locations right next to their anchors.
    max_compound_dist = 0.14 * min(width, height)
    compound_slots_used: dict[str, int] = {}

    def _place_compound_member(anchor: dict, loc: dict, rel: str):
        aid = anchor["id"]
        anchor_pos = (anchor["x"], anchor["y"])
        anchor_di = district_by_key.get(join_key(anchor.get("region", "")), 0)
        anchor_fi = face_of_node.get(aid)
        chosen_fi = None
        pos = None

        if rel == "near" and district_faces.get(anchor_di):
            free_reg = [fi for fi in district_faces[anchor_di] if fi not in used_faces]
            if free_reg:
                chosen_fi = min(free_reg, key=lambda fi: math.dist(centroids[fi], anchor_pos))
                used_faces.add(chosen_fi)
                pos = _face_point(chosen_fi)
        elif anchor_fi is not None:
            # 1-hop then 2-hop neighboring street blocks within strict compound radius.
            ring1 = [fi for fi in sorted(adj.get(anchor_fi, ())) if fi not in used_faces]
            ring2 = []
            for nb in adj.get(anchor_fi, ()):
                for nb2 in adj.get(nb, ()):
                    if nb2 != anchor_fi and nb2 not in used_faces and nb2 not in ring1 and nb2 not in ring2:
                        ring2.append(nb2)
            near_cands = [
                fi for fi in (ring1 + ring2)
                if math.dist(centroids[fi], anchor_pos) <= max_compound_dist
            ]
            if near_cands:
                chosen_fi = min(near_cands, key=lambda fi: math.dist(centroids[fi], anchor_pos))
                used_faces.add(chosen_fi)
                pos = _face_point(chosen_fi, toward=anchor_pos)

        if pos is None:
            k = compound_slots_used.get(aid, 0)
            compound_slots_used[aid] = k + 1
            for extra in range(8):
                ang = (2.0 * math.pi * ((k + extra) % 8)) / 8.0 + 0.35 * ((k + extra) // 8)
                rad = 26.0 + 10.0 * ((k + extra) // 8)
                cx = min(max(anchor_pos[0] + math.cos(ang) * rad, 20.0), width - 20.0)
                cy = min(max(anchor_pos[1] + math.sin(ang) * rad, 20.0), height - 20.0)
                if all(math.hypot(cx - n["x"], cy - n["y"]) >= 16.0 for n in nodes):
                    pos = (cx, cy)
                    break
            if pos is None:
                pos = (
                    min(max(anchor_pos[0] + 24.0 * ((k % 3) - 1), 20.0), width - 20.0),
                    min(max(anchor_pos[1] + 24.0 * (((k // 3) % 2) or 1), 20.0), height - 20.0),
                )
        _create_node(pos, loc, anchor_di, city_kind="venue", fi=chosen_fi, anchor=anchor)

    remaining = list(anchored)
    while remaining:
        next_remaining = []
        progressed = False
        for loc in remaining:
            rel = loc.get("relation") or "adjacent"
            anchor = placed_by_name.get(join_key(loc.get("part_of", "")))
            if anchor is None:
                next_remaining.append(loc)
                continue
            progressed = True
            if rel == "inside" and not materialize_inside:
                contained = anchor.setdefault("contained_locations", [])
                if join_key(loc.get("name", "")) not in {join_key(c.get("name", "")) for c in contained}:
                    contained.append({
                        "name": loc.get("name", ""),
                        "description": loc.get("description", ""),
                    })
                placed_by_name.setdefault(join_key(loc.get("name", "")), anchor)
                continue
            _place_compound_member(anchor, loc, rel)
        remaining = next_remaining
        if not progressed:
            break

    for loc in remaining:
        di = district_by_key.get(join_key(loc.get("region", "")), fallback_di % count)
        fallback_di += 1
        cands = [fi for fi in district_faces.get(di, []) if fi not in used_faces]
        fi = cands[0] if cands else None
        if fi is not None:
            used_faces.add(fi)
            pos = _face_point(fi)
        else:
            pos = (width / 2.0, height / 2.0)
        _create_node(pos, loc, di, city_kind="venue", fi=fi)

    # 3) Street-routed playable graph + guaranteed tight compound edges.
    graph = _street_graph(net)
    snap = {}
    for n in nodes:
        p = (n["x"], n["y"])
        snap[n["id"]] = min(range(len(net.points)), key=lambda v: math.dist(p, net.points[v]))

    street_dists = {}
    for i, u in enumerate(nodes):
        dist = _dijkstra(graph, snap[u["id"]])
        for v in nodes[i + 1:]:
            d = dist.get(snap[v["id"]])
            straight = math.dist((u["x"], u["y"]), (v["x"], v["y"]))
            key = (u["id"], v["id"]) if u["id"] < v["id"] else (v["id"], u["id"])
            street_dists[key] = max(d if d is not None else straight * 1.25, straight * 0.6, 2.0)

    positive_dists = sorted(street_dists.values())
    median_dist = positive_dists[len(positive_dists) // 2] if positive_dists else 120.0
    median_dist = max(median_dist, 1.0)

    edges = []
    edge_keys = set()
    degree = {n["id"]: 0 for n in nodes}

    def _add_edge(a_id: str, b_id: str, dist_val: float, *, mins: int = None, kind: str = ""):
        key = (a_id, b_id) if a_id < b_id else (b_id, a_id)
        if key in edge_keys or a_id == b_id:
            return
        edge_keys.add(key)
        degree[a_id] += 1
        degree[b_id] += 1
        edge = {"from": a_id, "to": b_id, "distance": round(max(2.0, dist_val), 1)}
        if kind:
            edge["kind"] = kind
        edge["minutes"] = max(1, int(mins if mins is not None else round((dist_val / median_dist) * minutes_per_leg)))
        edges.append(edge)

    # Wire every compound child directly to its parent anchor first.
    for n in nodes:
        if n.get("part_of"):
            anchor = placed_by_name.get(join_key(n["part_of"]))
            if anchor and anchor["id"] != n["id"]:
                d = math.dist((n["x"], n["y"]), (anchor["x"], anchor["y"]))
                _add_edge(anchor["id"], n["id"], d,
                          mins=max(1, min(5, round(minutes_per_leg * 0.2))),
                          kind="compound")

    # Connect top-level hubs (and ensure full graph connectivity via Prim's MST).
    if len(nodes) >= 2:
        # Union-find over already wired compound links before MST over streets.
        parent_uf = {n["id"]: n["id"] for n in nodes}

        def _find(x):
            while parent_uf[x] != x:
                parent_uf[x] = parent_uf[parent_uf[x]]
                x = parent_uf[x]
            return x

        for e in edges:
            ra, rb = _find(e["from"]), _find(e["to"])
            if ra != rb:
                parent_uf[ra] = rb

        hub_ids = {n["id"] for n in nodes if not n.get("part_of")} or {n["id"] for n in nodes}
        while len({_find(n["id"]) for n in nodes}) > 1:
            best = None
            for (u_id, v_id), d in street_dists.items():
                if _find(u_id) == _find(v_id):
                    continue
                # Prefer routing city streets between main anchors rather than outbuildings.
                hub_penalty = 0.0 if (u_id in hub_ids and v_id in hub_ids) else 5000.0
                score = hub_penalty + d
                if best is None or score < best[0]:
                    best = (score, u_id, v_id, d)
            if best is None:
                break
            _, u_id, v_id, d = best
            _add_edge(u_id, v_id, d)
            ra, rb = _find(u_id), _find(v_id)
            if ra != rb:
                parent_uf[ra] = rb

        # Add a couple local cross-links between standalone hubs for natural navigation.
        for nid in sorted(hub_ids):
            neigh = sorted((key for key in street_dists if nid in key and key[0] in hub_ids and key[1] in hub_ids),
                           key=lambda k: street_dists[k])
            added = 0
            for key in neigh:
                if added >= 2:
                    break
                if key in edge_keys:
                    added += 1
                    continue
                if degree[key[0]] >= _PLAYABLE_DEGREE_CAP or degree[key[1]] >= _PLAYABLE_DEGREE_CAP:
                    continue
                _add_edge(key[0], key[1], street_dists[key])
                added += 1

    roads = _export_city_roads(net, graph, snap, nodes) if nodes else []

    regions = []
    for nm in names:
        members = [n for n in nodes if n["region"] == nm]
        if not members:
            continue
        center = max(members, key=lambda n: n.get("importance", 0))
        regions.append({
            "region_name": nm,
            "node_ids": [m["id"] for m in members],
            "center_node_id": center["id"],
        })

    config = {
        "total_nodes": len(nodes),
        "map_width": width,
        "map_height": height,
        "seed": seed,
        "city_plan": plan["mode"],
        "intentional": True,
        "minutes_per_leg": minutes_per_leg,
        "generator_id": GENERATOR_ID,
        "generated_from": compiled.get("generated_from", ""),
    }
    return {
        "nodes": nodes,
        "edges": edges,
        "regions": regions,
        "config": config,
        "roads": roads,
        "generator_id": GENERATOR_ID,
    }
