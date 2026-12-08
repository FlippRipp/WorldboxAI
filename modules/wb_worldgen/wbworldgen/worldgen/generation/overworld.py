"""Procedural overworld generation: ``WorldMapGenerator`` plus the
``generate_map`` / ``generate_multilayer_map`` entry points the ``world_map``
generator spec (``registry.py``) and ``generation/maps.py`` wrap. The shared
map types live in ``wbworldgen.mapmodel``; this module owns only the
placement/edge/region/road algorithms."""

import math
import random
from collections import deque
from typing import Optional

import numpy as np

try:
    from scipy.spatial import Delaunay
    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False

from wbworldgen.mapmodel import (
    LayerConnection,
    MapNode,
    MapRegion,
    WorldMap,
    join_key,
)


class WorldMapGenerator:
    """Generates an organic node-graph map from compiled world data."""

    def __init__(self, seed: int = None):
        if seed is None:
            seed = random.randint(0, 2**31 - 1)
        self._seed = seed
        self.rng = random.Random(seed)
        self.np_rng = np.random.RandomState(seed)

    def generate(
        self,
        compiled_world: dict,
        total_nodes: int = 100,
        map_width: float = 1000.0,
        map_height: float = 1000.0,
        id_prefix: str = "",
        terrain: dict = None,
    ) -> WorldMap:
        if total_nodes < 3:
            raise ValueError("total_nodes must be at least 3")

        # Terrain-aware placement: when raster terrain is supplied for this
        # layer, anchor authored settlements/landmarks on fitting cells and fill
        # the rest by suitability, then run roads over the terrain cost field.
        if terrain:
            return self._generate_with_terrain(
                compiled_world, total_nodes, map_width, map_height, id_prefix, terrain
            )

        world_map = WorldMap(
            config={
                "total_nodes": total_nodes,
                "map_width": map_width,
                "map_height": map_height,
                "generated_from": compiled_world.get("generated_from", ""),
            }
        )

        region_data = compiled_world.get("regions", {}).get("regions", [])
        lore_data = compiled_world.get("lore", {})

        points = self._poisson_disc_sampling(total_nodes, map_width, map_height)
        nodes = [
            MapNode(id=f"{id_prefix}n_{i:04d}", x=p[0], y=p[1])
            for i, p in enumerate(points)
        ]

        edges = self._build_edges(nodes, map_width, map_height)
        self._assign_importance(nodes, edges)
        self._assign_types(nodes, edges)
        self._assign_regions(nodes, edges, region_data)

        world_map.nodes = nodes
        world_map.edges = edges
        world_map.regions = self._build_region_list(nodes, region_data)

        return world_map

    def _generate_with_terrain(
        self,
        compiled_world: dict,
        total_nodes: int,
        map_width: float,
        map_height: float,
        id_prefix: str,
        terrain: dict,
    ) -> WorldMap:
        """Terrain-aware node placement + road network.

        Authored settlements land on city/port-suitable cells, authored
        landmarks on cells matching their ``environment`` tag, and the remaining
        budget fills as wilderness/waypoint nodes by general suitability. Edges
        and importance reuse the abstract graph helpers; roads are least-cost
        terrain paths between settlements.
        """
        from wbworldgen.worldgen import terrain_placement as _tp
        from wbworldgen.worldgen import region_affinity as _ra
        from wbworldgen.worldgen import roads as _roads

        res = int(terrain["height"].shape[0])
        fields = _tp.suitability_fields(terrain)
        region_data = compiled_world.get("regions", {}).get("regions", [])

        # Carve contiguous, terrain-matched region territories BEFORE placing any
        # nodes, so region membership follows geography instead of being grafted
        # onto scattered authored anchors (the old source of fragmentation).
        region_of_cell = _ra.partition_regions(
            region_data, terrain, fields, map_width, map_height, self.np_rng)
        region_full = _ra.upsample_region_grid(region_of_cell, res)

        nodes: list[MapNode] = []
        taken_cells: list[tuple] = []
        counter = 0

        def _new_node(x, y, **kw) -> MapNode:
            nonlocal counter
            n = MapNode(id=f"{id_prefix}n_{counter:04d}", x=x, y=y, **kw)
            counter += 1
            nodes.append(n)
            return n

        # 1) Anchor authored settlements + landmarks on fitting terrain, each
        #    restricted to its own region's territory so it stays in-region.
        #    Locations with part_of are deferred: they follow their parent
        #    (placed near it, or folded inside it) instead of being placed
        #    independently by terrain fit.
        deferred_anchored = []
        for ridx, region in enumerate(region_data):
            rname = region.get("name", "")
            terr_mask = (region_full == ridx)
            has_territory = bool(terr_mask.any())
            for loc in region.get("named_locations", []):
                cat = loc.get("category")
                if loc.get("part_of"):
                    deferred_anchored.append((rname, loc))
                    continue
                if cat == "settlement":
                    city_field = fields["city"]
                    if has_territory:
                        city_field = np.where(terr_mask, city_field, -1e9)
                    pt = _tp.sample_points(
                        city_field, 1, res, map_width, map_height, self.np_rng,
                        min_sep_cells=max(3.0, res * 0.05), taken=taken_cells)
                    node_type, imp = "settlement", 8
                elif cat == "landmark":
                    pt = [_tp.place_landmark(
                        loc.get("environment", ""), terrain, fields, res,
                        map_width, map_height, self.np_rng, taken_cells,
                        region_mask=terr_mask if has_territory else None)]
                    pt = [p for p in pt if p]
                    node_type, imp = "landmark", 6
                else:
                    continue
                if not pt:
                    continue
                x, y, r, c = pt[0]
                taken_cells.append((r, c))
                _new_node(x, y, name=loc.get("name", ""),
                          description=loc.get("description", "") or "",
                          type=node_type, importance=imp, region=rname,
                          layer_id=id_prefix.rstrip("_"))

        # 1b) Anchored locations follow their parent (fixed-point multi-pass).
        if deferred_anchored:
            placed_by_name = {join_key(n.name): n for n in nodes if n.name}
            general = self._general_field(fields)
            rows, cols = np.meshgrid(np.arange(res), np.arange(res), indexing="ij")
            remaining = list(deferred_anchored)
            while remaining:
                next_remaining = []
                progressed = False
                for rname, loc in remaining:
                    rel = loc.get("relation") or "adjacent"
                    if rel == "separate":
                        progressed = True
                        pt = _tp.sample_points(
                            general, 1, res, map_width, map_height, self.np_rng,
                            min_sep_cells=2.0, taken=taken_cells)
                        if pt:
                            x, y, r, c = pt[0]
                            taken_cells.append((r, c))
                            node = _new_node(
                                x, y, name=loc.get("name", ""),
                                description=loc.get("description", "") or "",
                                type="settlement" if loc.get("category") == "settlement" else "landmark",
                                importance=8 if loc.get("category") == "settlement" else 6,
                                region=rname, layer_id=id_prefix.rstrip("_"))
                            placed_by_name[join_key(node.name)] = node
                        continue
                    anchor = placed_by_name.get(join_key(loc.get("part_of", "")))
                    if anchor is None:
                        next_remaining.append((rname, loc))
                        continue
                    progressed = True
                    if rel == "inside":
                        contained = anchor.contained_locations
                        if join_key(loc.get("name", "")) not in {
                                join_key(c.get("name", "")) for c in contained}:
                            contained.append({"name": loc.get("name", ""),
                                              "description": loc.get("description", "")})
                        placed_by_name.setdefault(join_key(loc.get("name", "")), anchor)
                        continue
                    ar = min(res - 1, max(0, int(anchor.y / map_height * res)))
                    ac = min(res - 1, max(0, int(anchor.x / map_width * res)))
                    sigma = max(2.5, res * (0.06 if rel == "near" else 0.03))
                    proximity = np.exp(-(((rows - ar) ** 2 + (cols - ac) ** 2)
                                         / (2 * sigma ** 2)))
                    mask = np.where(general > -1e8,
                                    np.maximum(general, 0.05) * (proximity + 1e-9),
                                    -1e9)
                    pt = _tp.sample_points(
                        mask, 1, res, map_width, map_height, self.np_rng,
                        min_sep_cells=1.5, taken=taken_cells)
                    if not pt:
                        continue
                    x, y, r, c = pt[0]
                    taken_cells.append((r, c))
                    node = _new_node(
                        x, y, name=loc.get("name", ""),
                        description=loc.get("description", "") or "",
                        type="settlement" if loc.get("category") == "settlement" else "landmark",
                        importance=8 if loc.get("category") == "settlement" else 6,
                        region=rname, layer_id=id_prefix.rstrip("_"))
                    placed_by_name[join_key(node.name)] = node
                remaining = next_remaining
                if not progressed:
                    break
            for rname, loc in remaining:
                pt = _tp.sample_points(
                    general, 1, res, map_width, map_height, self.np_rng,
                    min_sep_cells=2.0, taken=taken_cells)
                if not pt:
                    continue
                x, y, r, c = pt[0]
                taken_cells.append((r, c))
                node = _new_node(
                    x, y, name=loc.get("name", ""),
                    description=loc.get("description", "") or "",
                    type="settlement" if loc.get("category") == "settlement" else "landmark",
                    importance=8 if loc.get("category") == "settlement" else 6,
                    region=rname, layer_id=id_prefix.rstrip("_"))
                placed_by_name[join_key(node.name)] = node

        # 2) Fill the remaining budget with general-suitability wilderness nodes.
        remaining = max(0, total_nodes - len(nodes))
        if remaining:
            general = self._general_field(fields)
            fillers = _tp.sample_points(
                general, remaining, res, map_width, map_height, self.np_rng,
                min_sep_cells=max(2.0, res * 0.025), taken=taken_cells)
            for x, y, r, c in fillers:
                taken_cells.append((r, c))
                _new_node(x, y, type="wilderness",
                          layer_id=id_prefix.rstrip("_"))

        if len(nodes) < 3:
            # Degenerate terrain (tiny landmass): fall back to abstract placement.
            return self.generate(compiled_world, total_nodes, map_width,
                                 map_height, id_prefix, terrain=None)

        # 3) Edges + importance via the existing graph helpers.
        edges = self._build_edges(nodes, map_width, map_height)
        self._assign_importance(nodes, edges)
        # Restore authored importance/types the graph pass may have lowered.
        for n in nodes:
            if n.type == "settlement":
                n.importance = max(n.importance, 8)
            elif n.type == "landmark":
                n.importance = max(n.importance, 6)
        self._terrain_assign_types(nodes, edges, terrain, map_width, map_height)

        # 2b) Filler nodes inherit the region of the territory cell they fall in
        #     — contiguous by construction. Authored nodes keep their region.
        if region_data:
            for node in nodes:
                if node.region:
                    continue
                idx = _ra.region_at(region_of_cell, node.x, node.y,
                                    map_width, map_height)
                if idx >= 0:
                    node.region = region_data[idx].get("name", "")
            # Cheap safety net; territory assignment is already single-component.
            self._enforce_region_contiguity(nodes, edges)

        # 4) Roads: least-cost terrain paths between settlement-class nodes.
        road_data = _roads.build_roads(nodes, terrain, map_width, map_height)

        world_map = WorldMap(
            config={
                "total_nodes": len(nodes),
                "map_width": map_width,
                "map_height": map_height,
                "generated_from": compiled_world.get("generated_from", ""),
                "has_terrain": True,
            }
        )
        world_map.nodes = nodes
        world_map.edges = edges
        world_map.regions = self._build_region_list(nodes, region_data)
        world_map.roads = road_data
        return world_map

    @staticmethod
    def _general_field(fields: dict):
        """A broad habitability field for filler nodes: favors decent land
        everywhere (so the map isn't empty) without dropping nodes in water."""
        import numpy as np
        city = fields["city"]
        # Lift the floor on positive-land cells so wilderness can spread, keep
        # water forbidden (city is -1e9 on water).
        out = np.where(city > -1e8, np.maximum(city, 0.05), -1e9)
        return out

    def _terrain_assign_types(self, nodes, edges, terrain, map_width, map_height):
        """Refine node types using terrain: coastal settlements become ports,
        high-ground settlements become strongholds."""
        from wbworldgen.worldgen import terrain_store as _ts
        res = int(terrain["height"].shape[0])
        water = terrain.get("water")
        height = terrain["height"]
        sea = float(terrain.get("sea_level", 0.4))
        import numpy as np
        land_h = height[~np.asarray(water).astype(bool)] if water is not None else height.ravel()
        hi_ref = float(np.quantile(land_h, 0.75)) if land_h.size else sea + 0.3
        water_mask = np.asarray(water).astype(bool) if water is not None else None
        for n in nodes:
            if n.type != "settlement":
                continue
            r, c = _ts.cell_at(n.x, n.y, res, map_width, map_height)
            if water_mask is not None and _ts._within(water_mask, r, c, 2):
                n.type = "port"
            elif float(height[r, c]) >= hi_ref:
                n.type = "stronghold"

    def _poisson_disc_sampling(
        self, target_count: int, width: float, height: float
    ) -> list[tuple[float, float]]:
        area = width * height
        r = math.sqrt(area / (target_count * 1.8))
        r = max(r, min(width, height) / (target_count * 0.4))

        cell_size = r / math.sqrt(2)
        cols = max(1, int(width / cell_size) + 1)
        rows = max(1, int(height / cell_size) + 1)
        grid: list[Optional[tuple[float, float]]] = [None] * (cols * rows)

        def grid_index(px: float, py: float) -> int:
            return int(py / cell_size) * cols + int(px / cell_size)

        def is_valid(px: float, py: float) -> bool:
            if px < 0 or px >= width or py < 0 or py >= height:
                return False
            gx = int(px / cell_size)
            gy = int(py / cell_size)
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    nx, ny = gx + dx, gy + dy
                    if 0 <= nx < cols and 0 <= ny < rows:
                        idx = ny * cols + nx
                        candidate = grid[idx]
                        if candidate is not None:
                            dist = math.hypot(px - candidate[0], py - candidate[1])
                            if dist < r:
                                return False
            return True

        points: list[tuple[float, float]] = []
        active: list[tuple[float, float]] = []

        sx = self.rng.uniform(0, width)
        sy = self.rng.uniform(0, height)
        points.append((sx, sy))
        active.append((sx, sy))
        grid[grid_index(sx, sy)] = (sx, sy)

        k = 30

        while active and len(points) < target_count:
            idx = self.rng.randint(0, len(active) - 1)
            base = active[idx]
            found = False

            for _ in range(k):
                angle = self.rng.uniform(0, 2 * math.pi)
                dist = self.rng.uniform(r, 2 * r)
                nx = base[0] + math.cos(angle) * dist
                ny = base[1] + math.sin(angle) * dist

                if is_valid(nx, ny):
                    points.append((nx, ny))
                    active.append((nx, ny))
                    grid[grid_index(nx, ny)] = (nx, ny)
                    found = True
                    break

            if not found:
                active.pop(idx)

        return points

    def _build_edges(
        self, nodes: list[MapNode], width: float, height: float
    ) -> list[dict]:
        if not HAS_SCIPY:
            return self._build_edges_bruteforce(nodes, width, height)

        points_arr = np.array([[n.x, n.y] for n in nodes])
        tri = Delaunay(points_arr)

        edge_set: set[tuple[int, int]] = set()
        for simplex in tri.simplices:
            for i in range(3):
                a, b = simplex[i], simplex[(i + 1) % 3]
                edge_set.add((min(a, b), max(a, b)))

        max_dist = math.hypot(width, height) * 0.35
        edges: list[dict] = []
        for a, b in edge_set:
            dist = math.hypot(
                nodes[a].x - nodes[b].x, nodes[a].y - nodes[b].y
            )
            if dist <= max_dist:
                edges.append({
                    "from": nodes[a].id,
                    "to": nodes[b].id,
                    "distance": round(dist, 2),
                })

        self._clean_edges(nodes, edges, width, height)
        self._ensure_connectivity(nodes, edges)

        return edges

    def _build_edges_bruteforce(
        self, nodes: list[MapNode], width: float, height: float
    ) -> list[dict]:
        k = min(6, len(nodes) - 1)
        edges: list[dict] = []
        edge_set: set[tuple[int, int]] = set()

        for i, n in enumerate(nodes):
            neighbors = []
            for j, other in enumerate(nodes):
                if i == j:
                    continue
                d = math.hypot(n.x - other.x, n.y - other.y)
                neighbors.append((j, d))
            neighbors.sort(key=lambda x: x[1])
            for j, d in neighbors[:k]:
                key = (min(i, j), max(i, j))
                if key not in edge_set:
                    edge_set.add(key)
                    edges.append({
                        "from": nodes[i].id,
                        "to": nodes[j].id,
                        "distance": round(d, 2),
                    })

        self._clean_edges(nodes, edges, width, height)
        self._ensure_connectivity(nodes, edges)

        return edges

    def _clean_edges(
        self, nodes: list[MapNode], edges: list[dict], width: float, height: float
    ):
        """Untangle the raw graph so edges read like sensible travel routes.

        Two passes:
        1. Collinear-merge: if an edge runs almost straight through a third
           node, replace it with the two shorter legs via that node instead
           of leaving a route that "skips past" a settlement on the way.
        2. Crossing-removal: drop the longer of any two edges that cross
           each other in screen space (no shared endpoint), since a road
           crossing another road with no junction looks broken on the map.
        """
        if len(nodes) < 3 or not edges:
            return

        node_index = {n.id: i for i, n in enumerate(nodes)}
        spacing = math.sqrt((width * height) / max(len(nodes), 1))
        collinear_thresh = max(8.0, spacing * 0.25)

        def dist(i, j):
            return math.hypot(nodes[i].x - nodes[j].x, nodes[i].y - nodes[j].y)

        def point_segment_distance(a, b, c):
            ax, ay = nodes[a].x, nodes[a].y
            bx, by = nodes[b].x, nodes[b].y
            cx, cy = nodes[c].x, nodes[c].y
            dx, dy = bx - ax, by - ay
            seg_len2 = dx * dx + dy * dy
            if seg_len2 == 0:
                return math.hypot(cx - ax, cy - ay), 0.0
            t = ((cx - ax) * dx + (cy - ay) * dy) / seg_len2
            proj_x, proj_y = ax + t * dx, ay + t * dy
            return math.hypot(cx - proj_x, cy - proj_y), t

        # --- Pass 1: split edges that run almost through a third node ---
        edge_keys = {
            (min(node_index[e["from"]], node_index[e["to"]]),
             max(node_index[e["from"]], node_index[e["to"]]))
            for e in edges
        }
        new_edges: list[dict] = []
        for e in edges:
            a = node_index[e["from"]]
            b = node_index[e["to"]]
            edge_len = dist(a, b)
            best_c = None
            best_perp = collinear_thresh
            for c in range(len(nodes)):
                if c == a or c == b:
                    continue
                perp, t = point_segment_distance(a, b, c)
                if t <= 0.1 or t >= 0.9:
                    continue
                if perp >= best_perp:
                    continue
                if dist(a, c) >= edge_len or dist(c, b) >= edge_len:
                    continue
                best_perp = perp
                best_c = c

            if best_c is None:
                new_edges.append(e)
                continue

            for x, y in ((a, best_c), (best_c, b)):
                key = (min(x, y), max(x, y))
                if key in edge_keys:
                    continue
                edge_keys.add(key)
                new_edges.append({
                    "from": nodes[x].id,
                    "to": nodes[y].id,
                    "distance": round(dist(x, y), 2),
                })

        edges[:] = new_edges

        # --- Pass 2: drop the longer edge of any pair that crosses ---
        def segments_intersect(a, b, c, d) -> bool:
            if len({a, b, c, d}) < 4:
                return False

            def ccw(p, q, r):
                px, py = nodes[p].x, nodes[p].y
                qx, qy = nodes[q].x, nodes[q].y
                rx, ry = nodes[r].x, nodes[r].y
                return (ry - py) * (qx - px) - (qy - py) * (rx - px)

            d1, d2 = ccw(c, d, a), ccw(c, d, b)
            d3, d4 = ccw(a, b, c), ccw(a, b, d)
            return ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0))

        sorted_edges = sorted(
            (
                (node_index[e["from"]], node_index[e["to"]], e["distance"])
                for e in edges
            ),
            key=lambda t: t[2],
        )
        removed: set[tuple[int, int]] = set()
        for idx, (a, b, d_ab) in enumerate(sorted_edges):
            key_ab = (min(a, b), max(a, b))
            if key_ab in removed:
                continue
            for c, dd, d_cd in sorted_edges[idx + 1:]:
                key_cd = (min(c, dd), max(c, dd))
                if key_cd in removed:
                    continue
                if segments_intersect(a, b, c, dd):
                    removed.add(key_cd)

        if removed:
            edges[:] = [
                e for e in edges
                if (min(node_index[e["from"]], node_index[e["to"]]),
                    max(node_index[e["from"]], node_index[e["to"]])) not in removed
            ]

    def _ensure_connectivity(
        self, nodes: list[MapNode], edges: list[dict]
    ):
        node_index: dict[str, int] = {n.id: i for i, n in enumerate(nodes)}
        n = len(nodes)

        adj: list[list[int]] = [[] for _ in range(n)]
        for e in edges:
            a = node_index[e["from"]]
            b = node_index[e["to"]]
            adj[a].append(b)
            adj[b].append(a)

        visited = [False] * n
        components: list[list[int]] = []

        for start in range(n):
            if visited[start]:
                continue
            comp: list[int] = []
            queue = deque([start])
            visited[start] = True
            while queue:
                v = queue.popleft()
                comp.append(v)
                for nb in adj[v]:
                    if not visited[nb]:
                        visited[nb] = True
                        queue.append(nb)
            components.append(comp)

        if len(components) <= 1:
            return

        existing_edge_set = set()
        for e in edges:
            existing_edge_set.add((node_index[e["from"]], node_index[e["to"]]))
            existing_edge_set.add((node_index[e["to"]], node_index[e["from"]]))

        component_ids = [-1] * n
        for cid, comp in enumerate(components):
            for v in comp:
                component_ids[v] = cid

        for cid in range(1, len(components)):
            best_dist = float("inf")
            best_pair = None
            for a in components[0]:
                for b in components[cid]:
                    key = (min(a, b), max(a, b))
                    if key in existing_edge_set:
                        continue
                    d = math.hypot(
                        nodes[a].x - nodes[b].x, nodes[a].y - nodes[b].y
                    )
                    if d < best_dist:
                        best_dist = d
                        best_pair = (a, b)

            if best_pair:
                a, b = best_pair
                edges.append({
                    "from": nodes[a].id,
                    "to": nodes[b].id,
                    "distance": round(best_dist, 2),
                })
                for v in components[cid]:
                    components[0].append(v)
                existing_edge_set.add((a, b))
                existing_edge_set.add((b, a))

    def _assign_importance(self, nodes: list[MapNode], edges: list[dict]):
        node_index: dict[str, int] = {n.id: i for i, n in enumerate(nodes)}
        n = len(nodes)

        degree = [0] * n
        for e in edges:
            a = node_index[e["from"]]
            b = node_index[e["to"]]
            degree[a] += 1
            degree[b] += 1

        max_degree = max(degree) if degree else 1

        betweenness = self._approx_betweenness(nodes, edges, node_index)
        max_betweenness = max(betweenness) if max(betweenness) > 0 else 1

        importance_raw = []
        for i in range(n):
            d_score = degree[i] / max(max_degree, 1)
            b_score = betweenness[i] / max_betweenness
            combined = 0.5 * d_score + 0.5 * b_score
            rand = self.rng.uniform(-0.15, 0.15)
            importance_raw.append(max(0.0, min(1.0, combined + rand)))

        indices_sorted = sorted(range(n), key=lambda i: importance_raw[i], reverse=True)

        importance = [0] * n
        bin_size = max(1, n // 10)
        for rank, idx in enumerate(indices_sorted):
            importance[idx] = min(10, 10 - (rank // bin_size))

        for rank, idx in enumerate(indices_sorted):
            importance[idx] = max(1, importance[idx])

        for i, node in enumerate(nodes):
            node.importance = importance[i]

    def _approx_betweenness(
        self,
        nodes: list[MapNode],
        edges: list[dict],
        node_index: dict[str, int],
    ) -> list[float]:
        n = len(nodes)
        betweenness = [0.0] * n

        adj: list[list[int]] = [[] for _ in range(n)]
        for e in edges:
            a = node_index[e["from"]]
            b = node_index[e["to"]]
            adj[a].append(b)
            adj[b].append(a)

        sample_size = min(50, max(20, n // 3))
        sample_nodes = self.rng.sample(range(n), sample_size)

        for s in sample_nodes:
            stack: list[int] = []
            pred: list[list[int]] = [[] for _ in range(n)]
            sigma = [0] * n
            sigma[s] = 1
            dist = [-1] * n
            dist[s] = 0
            queue = deque([s])

            while queue:
                v = queue.popleft()
                stack.append(v)
                for w in adj[v]:
                    if dist[w] < 0:
                        dist[w] = dist[v] + 1
                        queue.append(w)
                    if dist[w] == dist[v] + 1:
                        sigma[w] += sigma[v]
                        pred[w].append(v)

            delta = [0.0] * n
            while stack:
                w = stack.pop()
                for v in pred[w]:
                    delta[v] += (sigma[v] / sigma[w]) * (1 + delta[w])
                if w != s:
                    betweenness[w] += delta[w]

        return betweenness

    INTERLAYER_TYPES = {
        "dungeon_entrance", "port", "portal", "cave_entrance",
        "cave_mouth", "rift", "staircase", "bridge",
    }

    def _assign_types(self, nodes: list[MapNode], edges: list[dict]):
        degree_map: dict[str, int] = {}
        for e in edges:
            degree_map[e["from"]] = degree_map.get(e["from"], 0) + 1
            degree_map[e["to"]] = degree_map.get(e["to"], 0) + 1

        for node in nodes:
            if node.type in self.INTERLAYER_TYPES:
                continue
            deg = degree_map.get(node.id, 0)
            if node.importance >= 8:
                node.type = "settlement" if deg >= 4 else "landmark"
            elif node.importance >= 5:
                node.type = "landmark" if deg >= 3 else "waypoint"
            elif deg >= 4:
                node.type = "crossroads"
            else:
                node.type = "wilderness"

    def _assign_regions(
        self,
        nodes: list[MapNode],
        edges: list[dict],
        region_data: list[dict],
    ):
        if not region_data:
            return

        node_index: dict[str, int] = {n.id: i for i, n in enumerate(nodes)}
        n = len(nodes)
        num_regions = len(region_data)

        adj: list[list[int]] = [[] for _ in range(n)]
        for e in edges:
            a = node_index[e["from"]]
            b = node_index[e["to"]]
            adj[a].append(b)
            adj[b].append(a)

        # Compute a relative spacing threshold from the actual node spread
        x_vals = [n.x for n in nodes]
        y_vals = [n.y for n in nodes]
        map_spread = max(max(x_vals) - min(x_vals), max(y_vals) - min(y_vals), 1.0)
        min_center_dist = 0.15 * map_spread

        # Pick center nodes: highest-importance nodes, well-spaced
        candidates = sorted(range(n), key=lambda i: nodes[i].importance, reverse=True)
        centers: list[int] = []
        for c in candidates:
            if len(centers) >= num_regions:
                break
            too_close = False
            for existing in centers:
                d = math.hypot(
                    nodes[c].x - nodes[existing].x,
                    nodes[c].y - nodes[existing].y,
                )
                if d < min_center_dist:
                    too_close = True
                    break
            if not too_close:
                centers.append(c)

        while len(centers) < num_regions:
            remaining = [c for c in candidates if c not in centers]
            if not remaining:
                break
            centers.append(remaining[0])

        assignment = [-1] * n
        for i, c in enumerate(centers):
            assignment[c] = i

        if not centers:
            return

        # BFS-based region expansion
        region_queues: list[deque] = [deque([c]) for c in centers]
        unassigned = set(range(n)) - set(centers)

        while unassigned and any(q for q in region_queues):
            for i, q in enumerate(region_queues):
                if not q:
                    continue
                to_add: list[int] = []
                expanded = False
                qsize = len(q)
                for _ in range(qsize):
                    if not q:
                        break
                    v = q.popleft()
                    for nb in adj[v]:
                        if nb in unassigned:
                            assignment[nb] = i
                            to_add.append(nb)
                            unassigned.discard(nb)
                            expanded = True
                for nb in to_add:
                    q.append(nb)
                if expanded and to_add:
                    pass

        # The edge graph is guaranteed connected (see _ensure_connectivity), so
        # the multi-source BFS above normally claims every node. Any stragglers
        # from a disconnected fragment attach to the dominant assigned neighbor
        # region, propagating outward so they stay contiguous instead of being
        # scattered by raw distance.
        leftover = list(unassigned)
        guard = 0
        while leftover and guard < n:
            still: list[int] = []
            progressed = False
            for i in leftover:
                counts: dict[int, int] = {}
                for nb in adj[i]:
                    a = assignment[nb]
                    if a >= 0:
                        counts[a] = counts.get(a, 0) + 1
                if counts:
                    assignment[i] = max(counts.items(), key=lambda kv: kv[1])[0]
                    progressed = True
                else:
                    still.append(i)
            leftover = still
            guard += 1
            if not progressed:
                break
        # Truly edge-less remainder: nearest center as a last resort.
        for i in leftover:
            assignment[i] = min(
                range(num_regions),
                key=lambda c: math.hypot(
                    nodes[i].x - nodes[centers[c]].x,
                    nodes[i].y - nodes[centers[c]].y,
                ),
            )

        # Populate nodes with region data
        for region_idx, region in enumerate(region_data):
            region_nodes = [i for i, a in enumerate(assignment) if a == region_idx]
            if not region_nodes:
                continue

            region_nodes.sort(key=lambda i: nodes[i].importance, reverse=True)

            region_name = region.get("name", f"Region {region_idx}")
            for idx in region_nodes:
                nodes[idx].region = region_name

            # Authored, named entities (with descriptions) to bind onto nodes.
            # Locations with part_of are left for the anchor-aware
            # bind_named_locations pass that follows map generation — it
            # places them beside (or inside) their parent instead of by
            # importance slot.
            named_locations = [l for l in region.get("named_locations", [])
                               if not l.get("part_of")]
            settlements = [n for n in named_locations if n.get("category") == "settlement"]
            landmark_locs = [n for n in named_locations if n.get("category") == "landmark"]

            # ``slot`` walks region_nodes in importance order, filling settlements
            # first (most important nodes) then landmarks onto distinct nodes.
            slot = 0

            def _bind(loc: dict, node_type: str, min_importance: int) -> bool:
                nonlocal slot
                if slot >= len(region_nodes):
                    return False
                node = nodes[region_nodes[slot]]
                node.name = loc.get("name", "") or node.name
                if loc.get("description"):
                    node.description = loc["description"]
                node.type = node_type
                node.importance = max(node.importance, min_importance)
                slot += 1
                return True

            if settlements:
                for loc in settlements:
                    if not _bind(loc, "settlement", 8):
                        break
            else:
                # No authored settlements: keep a capital so every region still
                # has a settlement center node.
                capital = region_nodes[0]
                nodes[capital].type = "settlement"
                nodes[capital].importance = max(nodes[capital].importance, 9)
                slot = 1

            for loc in landmark_locs:
                if not _bind(loc, "landmark", 6):
                    break

        self._enforce_region_contiguity(nodes, edges)

    def _enforce_region_contiguity(
        self, nodes: list[MapNode], edges: list[dict], max_passes: int = 8
    ):
        """Make every region a single connected component over the Delaunay
        adjacency (which is exactly when its Voronoi cells merge into one shape
        on the map). Stray filler fragments are relabeled to the dominant
        neighboring region, eroded from the outside in over a few passes.
        Authored anchor nodes (those carrying a name) are pinned and never
        moved, so authored placement is preserved."""
        n = len(nodes)
        if n == 0:
            return

        node_index = {nd.id: i for i, nd in enumerate(nodes)}
        adj: list[list[int]] = [[] for _ in range(n)]
        for e in edges:
            a = node_index[e["from"]]
            b = node_index[e["to"]]
            adj[a].append(b)
            adj[b].append(a)

        pinned = [bool(nodes[i].name) for i in range(n)]

        for _ in range(max_passes):
            by_region: dict[str, list[int]] = {}
            for i in range(n):
                if nodes[i].region:
                    by_region.setdefault(nodes[i].region, []).append(i)

            changed = False
            for region, members in by_region.items():
                member_set = set(members)
                seen: set[int] = set()
                components: list[list[int]] = []
                for s in members:
                    if s in seen:
                        continue
                    comp: list[int] = []
                    stack = [s]
                    seen.add(s)
                    while stack:
                        v = stack.pop()
                        comp.append(v)
                        for nb in adj[v]:
                            if nb in member_set and nb not in seen:
                                seen.add(nb)
                                stack.append(nb)
                    components.append(comp)

                if len(components) <= 1:
                    continue

                # Keep the largest component; relabel the rest to the dominant
                # adjacent (different) region.
                components.sort(key=len, reverse=True)
                for comp in components[1:]:
                    for v in comp:
                        if pinned[v]:
                            continue
                        counts: dict[str, int] = {}
                        for nb in adj[v]:
                            r = nodes[nb].region
                            if r and r != region:
                                counts[r] = counts.get(r, 0) + 1
                        if counts:
                            nodes[v].region = max(
                                counts.items(), key=lambda kv: kv[1]
                            )[0]
                            changed = True

            if not changed:
                break

    def _select_interlayer_nodes(
        self,
        nodes: list[MapNode],
        edges: list[dict],
        count: int,
        connection_id_prefix: str,
        placement: str = "edges",
    ) -> list[str]:
        if count <= 0 or not nodes:
            return []

        degree_map: dict[str, int] = {}
        for e in edges:
            degree_map[e["from"]] = degree_map.get(e["from"], 0) + 1
            degree_map[e["to"]] = degree_map.get(e["to"], 0) + 1

        cx = sum(n.x for n in nodes) / len(nodes)
        cy = sum(n.y for n in nodes) / len(nodes)
        max_dist = max(math.hypot(n.x - cx, n.y - cy) for n in nodes) or 1

        candidates = []
        for i, node in enumerate(nodes):
            if node.name or node.type in self.INTERLAYER_TYPES:
                continue
            deg = degree_map.get(node.id, 0)
            edge_dist = math.hypot(node.x - cx, node.y - cy) / max_dist
            deg_norm = min(deg, 8) / 8
            if placement == "central":
                # Favor central, well-connected hub nodes.
                score = (1.0 - edge_dist) * 0.6 + deg_norm * 0.4
            elif placement in ("random", "scattered"):
                # Unbiased ordering; "scattered" additionally enforces spread below.
                score = self.rng.random()
            else:
                # "edges" (default): favor peripheral, low-degree nodes.
                score = edge_dist * 0.6 + (1.0 - deg_norm) * 0.4
            candidates.append((i, score, node))

        candidates.sort(key=lambda x: x[1], reverse=True)

        # "scattered" pushes picks far apart; others keep the historical near-zero
        # threshold (poisson spacing already prevents true overlap).
        min_sep = 0.5 * max_dist if placement == "scattered" else 0.08

        selected_ids = []
        selected_positions = []

        for i, score, node in candidates:
            if len(selected_ids) >= count:
                break
            too_close = False
            px, py = node.x, node.y
            for sx, sy in selected_positions:
                if math.hypot(px - sx, py - sy) < min_sep:
                    too_close = True
                    break
            if not too_close:
                selected_ids.append(node.id)
                selected_positions.append((node.x, node.y))

        # If the spread constraint blocked us from reaching `count`, relax it and
        # fill from the remaining best candidates so we never under-deliver.
        if len(selected_ids) < count:
            for i, score, node in candidates:
                if len(selected_ids) >= count:
                    break
                if node.id not in selected_ids:
                    selected_ids.append(node.id)
                    selected_positions.append((node.x, node.y))

        # Last resort: the eligible pool (unnamed, non-interlayer nodes) was too
        # small to satisfy `count` on its own. Connection points are mandatory —
        # relax the name/type exclusion and pull from every remaining node
        # (ranked by the same score) rather than silently under-delivering.
        if len(selected_ids) < count:
            fallback = []
            for i, node in enumerate(nodes):
                if node.id in selected_ids:
                    continue
                deg = degree_map.get(node.id, 0)
                edge_dist = math.hypot(node.x - cx, node.y - cy) / max_dist
                deg_norm = min(deg, 8) / 8
                if placement == "central":
                    score = (1.0 - edge_dist) * 0.6 + deg_norm * 0.4
                elif placement in ("random", "scattered"):
                    score = self.rng.random()
                else:
                    score = edge_dist * 0.6 + (1.0 - deg_norm) * 0.4
                fallback.append((score, node))
            fallback.sort(key=lambda x: x[0], reverse=True)
            for score, node in fallback:
                if len(selected_ids) >= count:
                    break
                selected_ids.append(node.id)
                selected_positions.append((node.x, node.y))

        return selected_ids

    def _assign_interlayer_nodes(
        self,
        nodes: list[MapNode],
        connection_type: str,
        node_ids: list[str],
        layer_name: str,
        description: str,
    ):
        for node in nodes:
            if node.id in node_ids:
                node.type = connection_type
                node.importance = max(node.importance, 4)

    def _build_region_list(
        self, nodes: list[MapNode], region_data: list[dict]
    ) -> list[MapRegion]:
        regions: list[MapRegion] = []
        for region in region_data:
            region_name = region.get("name", "")
            mr = MapRegion(region_name=region_name)
            # Collect nodes that belong to this region
            for node in nodes:
                if node.region == region_name:
                    if node.id not in mr.node_ids:
                        mr.node_ids.append(node.id)
                    if node.type in ("settlement", "port", "stronghold", "city") and not mr.center_node_id:
                        mr.center_node_id = node.id
            if mr.node_ids:
                regions.append(mr)
        return regions


def generate_map(
    compiled_world: dict,
    total_nodes: int = 100,
    map_width: float = 1000.0,
    map_height: float = 1000.0,
    seed: int = None,
    terrain: dict = None,
) -> WorldMap:
    gen = WorldMapGenerator(seed=seed)
    return gen.generate(compiled_world, total_nodes, map_width, map_height,
                        terrain=terrain)


def generate_multilayer_map(
    compiled_world: dict,
    layer_specs: list[dict],
    connections_spec: list[dict],
    total_nodes: int = 100,
    map_width: float = 1000.0,
    map_height: float = 1000.0,
    seed: int = None,
    connection_placement: str = "edges",
    terrain_by_layer: dict = None,
) -> dict:
    gen = WorldMapGenerator(seed=seed)
    region_data = compiled_world.get("regions", {}).get("regions", [])

    layer_specs = [s for s in layer_specs if isinstance(s, dict)]
    if not layer_specs:
        return {"layers": [], "connections": [], "config": {"total_nodes": 0, "map_width": map_width, "map_height": map_height}}

    layers_by_id: dict[str, dict] = {}
    for spec in layer_specs:
        lid = spec.get("layer_id") or spec.get("name", f"layer_{len(layers_by_id)}").lower().replace(" ", "_")
        spec.setdefault("layer_id", lid)
        spec.setdefault("layer_type", "surface")
        spec.setdefault("description", "")
        spec.setdefault("index", len(layers_by_id))
        layers_by_id[spec["layer_id"]] = spec

    # Distribute authored regions to their layer. Regions whose layer_id is
    # empty/unknown fall back to the primary (lowest-index) layer so they are
    # never silently dropped or duplicated across every layer.
    primary_lid = min(layers_by_id.values(), key=lambda s: int(s.get("index", 0)))["layer_id"]
    regions_by_layer: dict[str, list[dict]] = {lid: [] for lid in layers_by_id}
    for region in region_data:
        rlayer = region.get("layer_id", "")
        target = rlayer if rlayer in regions_by_layer else primary_lid
        regions_by_layer[target].append(region)

    nodes_per_layer = max(20, total_nodes // max(1, len(layer_specs)))

    all_nodes_by_layer: dict[str, list[MapNode]] = {}
    all_edges_by_layer: dict[str, list[dict]] = {}
    all_regions_by_layer: dict[str, list[MapRegion]] = {}
    all_roads_by_layer: dict[str, list[dict]] = {}
    terrain_by_layer = terrain_by_layer or {}

    for spec in layer_specs:
        lid = spec["layer_id"]
        layer_seed = (seed + int(spec["index"]) * 1000) if seed is not None else None
        layer_gen = WorldMapGenerator(seed=layer_seed)
        layer_compiled = dict(compiled_world)
        layer_compiled["regions"] = {"regions": regions_by_layer.get(lid, [])}
        wm = layer_gen.generate(
            layer_compiled, nodes_per_layer, map_width, map_height,
            id_prefix=f"{lid}_", terrain=terrain_by_layer.get(lid) or None
        )
        wm.layer_id = lid
        for node in wm.nodes:
            node.layer_id = lid
        all_nodes_by_layer[lid] = wm.nodes
        all_edges_by_layer[lid] = wm.edges
        all_regions_by_layer[lid] = wm.regions
        all_roads_by_layer[lid] = wm.roads

    connection_id_counter = 0
    layer_connections: list[dict] = []

    for conn_spec in connections_spec:
        from_layer = conn_spec.get("from_layer", "")
        to_layer = conn_spec.get("to_layer", "")
        conn_type = conn_spec.get("connection_type", "passage")
        desc = conn_spec.get("description", "")
        count_hint = max(1, int(conn_spec.get("count_hint", 2)))

        if from_layer not in all_nodes_by_layer or to_layer not in all_nodes_by_layer:
            continue

        from_nodes = all_nodes_by_layer[from_layer]
        from_edges = all_edges_by_layer[from_layer]
        to_name = layers_by_id.get(to_layer, {}).get("name", to_layer)

        from_selected = gen._select_interlayer_nodes(
            from_nodes, from_edges, count_hint, f"il_{connection_id_counter}", connection_placement
        )
        gen._assign_interlayer_nodes(from_nodes, conn_type, from_selected, to_name, desc)

        to_nodes = all_nodes_by_layer[to_layer]
        to_edges = all_edges_by_layer[to_layer]
        from_name = layers_by_id.get(from_layer, {}).get("name", from_layer)

        to_conn_type = conn_type
        if conn_type == "dungeon_entrance":
            to_conn_type = "cave_entrance"
        elif conn_type == "cave_entrance":
            to_conn_type = "dungeon_entrance"
        elif conn_type == "port":
            to_conn_type = "port"

        to_selected = gen._select_interlayer_nodes(
            to_nodes, to_edges, count_hint, f"il_{connection_id_counter}", connection_placement
        )
        gen._assign_interlayer_nodes(to_nodes, to_conn_type, to_selected, from_name, desc)

        for i in range(min(len(from_selected), len(to_selected))):
            lc = LayerConnection(
                id=f"lc_{connection_id_counter:04d}",
                from_layer_id=from_layer,
                from_node_id=from_selected[i],
                to_layer_id=to_layer,
                to_node_id=to_selected[i],
                connection_type=conn_type,
                name=f"{conn_type.replace('_', ' ').title()} #{i + 1}",
                description=desc,
                bidirectional=True,
            )
            layer_connections.append(lc.to_dict())
            connection_id_counter += 1

            fn = next((n for n in from_nodes if n.id == from_selected[i]), None)
            if fn:
                fn.interlayer_connection_id = lc.id
            tn = next((n for n in to_nodes if n.id == to_selected[i]), None)
            if tn:
                tn.interlayer_connection_id = lc.id

    final_layers = []
    for spec in layer_specs:
        lid = spec["layer_id"]
        wm_nodes = all_nodes_by_layer.get(lid, [])
        wm_edges = all_edges_by_layer.get(lid, [])
        wm_regions = all_regions_by_layer.get(lid, [])
        wm_roads = all_roads_by_layer.get(lid, [])

        layer_map = {
            "nodes": [n.to_dict() for n in wm_nodes],
            "edges": wm_edges,
            "regions": [r.to_dict() for r in wm_regions],
            "config": {
                "total_nodes": len(wm_nodes),
                "map_width": map_width,
                "map_height": map_height,
                "generated_from": compiled_world.get("generated_from", ""),
            },
            "layer_id": lid,
        }
        if wm_roads:
            layer_map["roads"] = wm_roads

        final_layers.append({
            "layer_id": lid,
            "name": spec.get("name", lid),
            "description": spec.get("description", ""),
            "layer_type": spec.get("layer_type", "surface"),
            "index": spec.get("index", 0),
            "map": layer_map,
        })

    return {
        "layers": final_layers,
        "connections": layer_connections,
        "config": {
            "total_nodes": total_nodes,
            "map_width": map_width,
            "map_height": map_height,
            "generated_from": compiled_world.get("generated_from", ""),
        },
    }


def _collect_authored_overworld_locations(compiled_world: dict,
                                          explicit_locations: list = None) -> tuple[list, list]:
    """Flatten authored locations + region metadata from ``compiled_world``."""
    region_data = (compiled_world.get("regions") or {}).get("regions") or []
    if explicit_locations:
        return list(explicit_locations), region_data
    locs: list[dict] = []
    seen: set[str] = set()
    for reg in region_data:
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
    for m in ((compiled_world.get("maps") or {}).values() if isinstance(compiled_world.get("maps"), dict) else []):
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
                "environment": str(lm.get("environment") or "").strip(),
                "region": str(lm.get("region") or "").strip(),
                "part_of": str(lm.get("part_of") or "").strip(),
                "relation": str(lm.get("relation") or "").strip(),
            })
    return locs, region_data


def build_authored_overworld_map(spec: dict) -> dict:
    """Build an intentional, semantics-first overworld map dict.

    Places ONLY authored named locations (zero generic filler nodes), honors
    ``part_of`` / ``relation`` compound clustering, builds terrain-respecting
    overland roads plus sea lanes across open water, and assigns realistic
    travel ``minutes`` scaled by ``minutes_per_leg``.
    """
    from wbworldgen.worldgen import region_affinity as _ra
    from wbworldgen.worldgen import roads as _roads
    from wbworldgen.worldgen import terrain_placement as _tp

    compiled = spec.get("compiled_world") or {}
    map_width = float(spec.get("map_width") or 1000.0)
    map_height = float(spec.get("map_height") or 1000.0)
    seed = int(spec.get("seed") or random.randint(1, 2**31 - 1))
    id_prefix = spec.get("id_prefix", "") or ""
    terrain = spec.get("terrain")
    minutes_per_leg = float(spec.get("minutes_per_leg") or 240.0)
    rng = random.Random(seed)
    np_rng = np.random.RandomState(seed)

    authored_locs, region_data = _collect_authored_overworld_locations(
        compiled, spec.get("locations")
    )
    if not authored_locs and region_data:
        authored_locs = [
            {
                "name": f"{reg.get('name', 'Region')} Crossing",
                "category": "settlement",
                "description": reg.get("description", ""),
                "region": reg.get("name", ""),
            }
            for reg in region_data if reg.get("name")
        ]
    if not authored_locs:
        authored_locs = [
            {"name": "Central Haven", "category": "settlement", "description": "", "region": ""}
        ]

    has_terrain = bool(terrain and isinstance(terrain, dict) and terrain.get("height") is not None)
    nodes: list[dict] = []
    taken_cells: list[tuple] = []

    def _add_node(x: float, y: float, loc: dict, *, anchor: dict = None) -> dict:
        nid = f"{id_prefix}n_{len(nodes):04d}"
        cat = str(loc.get("category") or "landmark").lower()
        ntype = "port" if (cat == "settlement" and "port" in str(loc.get("name", "")).lower()) else (
            "settlement" if cat == "settlement" else "landmark"
        )
        imp = 8 if ntype in ("settlement", "port") else 6
        node = {
            "id": nid,
            "name": str(loc.get("name") or "").strip(),
            "type": ntype,
            "x": round(min(max(float(x), 20.0), map_width - 20.0), 4),
            "y": round(min(max(float(y), 20.0), map_height - 20.0), 4),
            "importance": imp,
            "description": str(loc.get("description") or "").strip(),
            "label_description": str(loc.get("label_description") or "").strip(),
            "region": str(loc.get("region") or (anchor.get("region") if anchor else "") or "").strip(),
            "layer_id": id_prefix.rstrip("_"),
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
        return node

    standalone = [l for l in authored_locs if not l.get("part_of") or l.get("relation") == "separate"]
    anchored = [l for l in authored_locs if l.get("part_of") and l.get("relation") != "separate"]

    region_idx_by_key = {join_key(r.get("name", "")): i for i, r in enumerate(region_data) if r.get("name")}
    placed_by_name: dict[str, dict] = {}

    if has_terrain:
        res = int(terrain["height"].shape[0])
        fields = _tp.suitability_fields(terrain)
        region_of_cell = _ra.partition_regions(
            region_data, terrain, fields, map_width, map_height, np_rng
        )
        region_full = _ra.upsample_region_grid(region_of_cell, res)
        gen_city = fields["city"]
        gen_land = np.where(~np.asarray(terrain["water"]).astype(bool), np.maximum(gen_city, 0.05), -1e9)
        rows, cols = np.meshgrid(np.arange(res), np.arange(res), indexing="ij")

        for loc in standalone:
            rkey = join_key(loc.get("region", ""))
            ridx = region_idx_by_key.get(rkey)
            terr_mask = (region_full == ridx) if ridx is not None else None
            has_terr = bool(terr_mask is not None and terr_mask.any())
            if loc.get("category") == "settlement":
                fld = fields["port"] if "port" in str(loc.get("name", "")).lower() else fields["city"]
                if has_terr:
                    fld = np.where(terr_mask, fld, -1e9)
                pts = _tp.sample_points(
                    fld, 1, res, map_width, map_height, np_rng,
                    min_sep_cells=max(3.0, res * 0.06), taken=taken_cells,
                )
            else:
                pt = _tp.place_landmark(
                    loc.get("environment", ""), terrain, fields, res,
                    map_width, map_height, np_rng, taken_cells,
                    region_mask=terr_mask if has_terr else None,
                )
                pts = [pt] if pt else []
            if not pts:
                pts = _tp.sample_points(
                    gen_land, 1, res, map_width, map_height, np_rng,
                    min_sep_cells=max(2.0, res * 0.04), taken=taken_cells,
                )
            if pts:
                x, y, r, c = pts[0]
                taken_cells.append((r, c))
                node = _add_node(x, y, loc)
                placed_by_name[join_key(node["name"])] = node

        def _place_near_terrain(anchor_node: dict, loc: dict, rel: str):
            ar = min(res - 1, max(0, int(anchor_node["y"] / map_height * res)))
            ac = min(res - 1, max(0, int(anchor_node["x"] / map_width * res)))
            sigma = max(2.5, res * (0.06 if rel == "near" else 0.025))
            prox = np.exp(-(((rows - ar) ** 2 + (cols - ac) ** 2) / (2 * sigma ** 2)))
            mask = np.where(gen_land > -1e8, np.maximum(gen_land, 0.05) * (prox + 1e-9), -1e9)
            pts = _tp.sample_points(mask, 1, res, map_width, map_height, np_rng, min_sep_cells=1.5, taken=taken_cells)
            if pts:
                x, y, r, c = pts[0]
                taken_cells.append((r, c))
            else:
                ang = rng.uniform(0, 2 * math.pi)
                x = anchor_node["x"] + math.cos(ang) * 28.0
                y = anchor_node["y"] + math.sin(ang) * 28.0
            node = _add_node(x, y, loc, anchor=anchor_node)
            placed_by_name[join_key(node["name"])] = node
    else:
        # Abstract / no-terrain overworld: distribute regions around well-spaced anchors.
        n_reg = max(1, len(region_data))
        reg_centers: dict[str, tuple[float, float]] = {}
        cx, cy = map_width / 2.0, map_height / 2.0
        radius = min(map_width, map_height) * 0.28
        for i, r in enumerate(region_data):
            nm = r.get("name", "")
            if not nm:
                continue
            ang = 2 * math.pi * i / max(1, n_reg) + rng.uniform(-0.2, 0.2)
            dist = radius * (0.75 + 0.35 * ((i % 2) or 0.5))
            reg_centers[join_key(nm)] = (
                cx + math.cos(ang) * dist,
                cy + math.sin(ang) * dist,
            )

        occupied_xy: list[tuple[float, float]] = []

        def _pick_free_xy(center_xy: tuple[float, float], spread: float, min_sep: float):
            for attempt in range(40):
                ang = rng.uniform(0, 2 * math.pi)
                rdist = spread * (0.25 + 0.75 * (attempt / 40.0))
                px = min(max(center_xy[0] + math.cos(ang) * rdist, 45.0), map_width - 45.0)
                py = min(max(center_xy[1] + math.sin(ang) * rdist, 45.0), map_height - 45.0)
                if all(math.hypot(px - ox, py - oy) >= min_sep for ox, oy in occupied_xy):
                    occupied_xy.append((px, py))
                    return px, py
            px = min(max(center_xy[0] + rng.uniform(-spread, spread), 45.0), map_width - 45.0)
            py = min(max(center_xy[1] + rng.uniform(-spread, spread), 45.0), map_height - 45.0)
            occupied_xy.append((px, py))
            return px, py

        for loc in standalone:
            center = reg_centers.get(join_key(loc.get("region", "")), (cx, cy))
            px, py = _pick_free_xy(center, min(map_width, map_height) * 0.16, 65.0)
            node = _add_node(px, py, loc)
            placed_by_name[join_key(node["name"])] = node

        def _place_near_terrain(anchor_node: dict, loc: dict, rel: str):
            spread = min(map_width, map_height) * (0.06 if rel == "near" else 0.03)
            px, py = _pick_free_xy((anchor_node["x"], anchor_node["y"]), spread, 26.0)
            node = _add_node(px, py, loc, anchor=anchor_node)
            placed_by_name[join_key(node["name"])] = node

    # Multi-pass fixed-point resolution for anchored places & compounds.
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
            if rel == "inside":
                contained = anchor.setdefault("contained_locations", [])
                if join_key(loc.get("name", "")) not in {join_key(c.get("name", "")) for c in contained}:
                    contained.append({
                        "name": loc.get("name", ""),
                        "description": loc.get("description", ""),
                    })
                placed_by_name.setdefault(join_key(loc.get("name", "")), anchor)
                continue
            _place_near_terrain(anchor, loc, rel)
        remaining = next_remaining
        if not progressed:
            break

    for loc in remaining:
        anchor_fallback = nodes[0] if nodes else None
        if anchor_fallback is not None:
            _place_near_terrain(anchor_fallback, loc, "near")

    # Build connected routes (terrain-aware overland + sea lanes) and playable edges.
    edges: list[dict] = []
    road_data: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    by_id = {n["id"]: n for n in nodes}

    def _add_edge(u_id: str, v_id: str, distance: float, *, tier: str = "road",
                  minutes: int = None, kind: str = ""):
        pk = (u_id, v_id) if u_id < v_id else (v_id, u_id)
        if pk in seen_pairs or u_id == v_id:
            return
        seen_pairs.add(pk)
        edge = {"from": u_id, "to": v_id, "distance": round(max(1.0, float(distance)), 1)}
        if kind:
            edge["kind"] = kind
        elif tier == "sea":
            edge["kind"] = "sea_lane"
        if minutes is not None:
            edge["minutes"] = max(5, int(minutes))
        edges.append(edge)

    # First wire guaranteed intra-compound links.
    for n in nodes:
        if n.get("part_of"):
            parent = placed_by_name.get(join_key(n["part_of"]))
            if parent and parent["id"] != n["id"]:
                d = math.hypot(n["x"] - parent["x"], n["y"] - parent["y"])
                _add_edge(
                    parent["id"], n["id"], d, tier="path",
                    minutes=max(5, round(minutes_per_leg * 0.1)), kind="compound",
                )

    n_nodes = len(nodes)
    if n_nodes >= 2:
        if has_terrain:
            full_res = int(terrain["height"].shape[0])
            route_res = min(_roads._ROUTE_RES, full_res)
            cost_grid = _roads.build_cost_grid(terrain, route_res)
            water_low = _roads._downsample(np.asarray(terrain["water"]).astype(bool), route_res)
            R = cost_grid.shape[0]

            def _to_cell(nd: dict) -> tuple[int, int]:
                c = int(np.clip(round(nd["x"] / max(1e-6, map_width) * (R - 1)), 0, R - 1))
                r = int(np.clip(round(nd["y"] / max(1e-6, map_height) * (R - 1)), 0, R - 1))
                return (r, c)

            cells = [_to_cell(n) for n in nodes]
            dists, prevs = [], []
            for cell in cells:
                d_arr, p_arr = _roads._dijkstra(cost_grid, cell)
                dists.append(d_arr)
                prevs.append(p_arr)
            pair_cost = [
                [float(dists[i][cells[j][0] * R + cells[j][1]]) for j in range(n_nodes)]
                for i in range(n_nodes)
            ]
        else:
            water_low = None
            R = 1
            cells, prevs = [], []
            pair_cost = [
                [
                    math.hypot(nodes[i]["x"] - nodes[j]["x"], nodes[i]["y"] - nodes[j]["y"])
                    for j in range(n_nodes)
                ]
                for i in range(n_nodes)
            ]

        # Prim's MST across all nodes using least-cost / Euclidean matrix.
        in_tree = {0}
        chosen_pairs: list[tuple[int, int]] = []
        while len(in_tree) < n_nodes:
            best = (math.inf, -1, -1)
            for i in in_tree:
                for j in range(n_nodes):
                    if j in in_tree:
                        continue
                    c = pair_cost[i][j]
                    if c < best[0]:
                        best = (c, i, j)
            _, i, j = best
            if j < 0:
                break
            in_tree.add(j)
            chosen_pairs.append((min(i, j), max(i, j)))

        # Add 1-2 short cross-links between major hubs for natural route loops.
        chosen_set = set(chosen_pairs)
        degree = {i: 0 for i in range(n_nodes)}
        for i, j in chosen_pairs:
            degree[i] += 1
            degree[j] += 1
        candidates = sorted(
            (pair_cost[i][j], i, j)
            for i in range(n_nodes)
            for j in range(i + 1, n_nodes)
            if (i, j) not in chosen_set and (not nodes[i].get("part_of") or not nodes[j].get("part_of"))
        )
        max_extras = min(max(2, n_nodes // 3), len(candidates))
        added_extras = 0
        for _, i, j in candidates:
            if added_extras >= max_extras:
                break
            if degree[i] >= 4 or degree[j] >= 4:
                continue
            chosen_pairs.append((i, j))
            chosen_set.add((i, j))
            degree[i] += 1
            degree[j] += 1
            added_extras += 1

        straight_dists = [
            math.hypot(nodes[i]["x"] - nodes[j]["x"], nodes[i]["y"] - nodes[j]["y"])
            for i, j in chosen_pairs
        ]
        median_dist = sorted(straight_dists)[len(straight_dists) // 2] if straight_dists else 120.0
        median_dist = max(median_dist, 1.0)

        for i, j in chosen_pairs:
            u, v = nodes[i], nodes[j]
            euclid = math.hypot(u["x"] - v["x"], u["y"] - v["y"])
            minutes = max(15, round((euclid / median_dist) * minutes_per_leg))
            if has_terrain and math.isfinite(pair_cost[i][j]):
                cpath = _roads._reconstruct(prevs[i], cells[i], cells[j], R)
                water_steps = sum(1 for rr, cc in cpath if bool(water_low[rr, cc])) if water_low is not None else 0
                is_sea = water_steps >= 2
                if is_sea:
                    # Smooth overwater sea-lane arc between shores/ports.
                    mx = (u["x"] + v["x"]) / 2.0
                    my = (u["y"] + v["y"]) / 2.0
                    dx, dy = v["x"] - u["x"], v["y"] - u["y"]
                    curve = (mx - dy * 0.08, my + dx * 0.08)
                    pts = [[round(u["x"], 2), round(u["y"], 2)],
                           [round(curve[0], 2), round(curve[1], 2)],
                           [round(v["x"], 2), round(v["y"], 2)]]
                    tier = "sea"
                    minutes = max(30, round(minutes * 0.75))
                else:
                    pts_raw = [(cc / (R - 1) * map_width, rr / (R - 1) * map_height) for rr, cc in cpath]
                    pts_sm = _roads._chaikin(pts_raw, iterations=2) if len(pts_raw) >= 2 else [(u["x"], u["y"]), (v["x"], v["y"])]
                    pts = [[round(x, 2), round(y, 2)] for x, y in pts_sm]
                    tier = "road" if (u["type"] in ("settlement", "port") and v["type"] in ("settlement", "port")) else "path"
                _add_edge(u["id"], v["id"], euclid, tier=tier, minutes=minutes)
                road_data.append({
                    "from": u["id"],
                    "to": v["id"],
                    "path": pts,
                    "cost": round(pair_cost[i][j], 2),
                    "tier": tier,
                    "importance": 4 if tier in ("road", "sea") else 2,
                })
            else:
                _add_edge(u["id"], v["id"], euclid, tier="road", minutes=minutes)
                road_data.append({
                    "from": u["id"],
                    "to": v["id"],
                    "path": [[round(u["x"], 2), round(u["y"], 2)], [round(v["x"], 2), round(v["y"], 2)]],
                    "cost": round(euclid, 1),
                    "tier": "road",
                    "importance": 4,
                })

    # Ensure minutes set on any edge that slipped through without it.
    for e in edges:
        e.setdefault("minutes", max(15, round(minutes_per_leg)))

    regions_out = []
    if region_data:
        by_reg: dict[str, list[dict]] = {r.get("name", ""): [] for r in region_data if r.get("name")}
        for n in nodes:
            if n.get("region") in by_reg:
                by_reg[n["region"]].append(n)
        for rname, members in by_reg.items():
            if not members:
                continue
            center = max(members, key=lambda n: n.get("importance", 0))
            regions_out.append({
                "region_name": rname,
                "node_ids": [m["id"] for m in members],
                "center_node_id": center["id"],
            })

    return {
        "nodes": nodes,
        "edges": edges,
        "regions": regions_out,
        "roads": road_data,
        "generator_id": "world_map",
        "config": {
            "total_nodes": len(nodes),
            "map_width": map_width,
            "map_height": map_height,
            "seed": seed,
            "has_terrain": has_terrain,
            "intentional": True,
            "minutes_per_leg": minutes_per_leg,
            "generator_id": "world_map",
            "generated_from": compiled.get("generated_from", ""),
        },
    }
