"""Silent background backfill. Worlds created in "major_locations" mode leave
ordinary waypoints unnamed/undescribed; during play they are detailed on
demand — nodes the story approaches first (fog reveal, travel routes,
arrival), then a low-priority idle trickle over the rest. All generation
goes through one serialized worker so runs never overlap, and every result
is synced into the live session, the save's world_data.json and the RAG
world index (never touching the shared world template under data/worlds/).

Queue/worker state lives on the host (backend module): ``host._backfill`` is
a dict with keys task/queue/queued/failed/futures/disabled/save_id,
``host._site_tasks`` holds in-flight expansion tasks.
"""

import asyncio
import copy
import inspect
import logging

from . import sync as _sync
from .worldspace import (
    all_map_nodes,
    fringe_node_ids,
    get_travel,
    node_missing_essentials,
    node_needs_detail,
)

_logger = logging.getLogger(__name__)


def backfill_reset(host):
    """Forget session-scoped backfill state (tests / world switch)."""
    host._backfill["task"] = None
    host._backfill["queue"] = []
    host._backfill["queued"] = set()
    host._backfill["failed"] = set()
    host._backfill["futures"] = {}
    host._backfill["disabled"] = False
    host._backfill["save_id"] = None
    host._site_tasks.clear()


def backfill_available(host, state: dict) -> bool:
    if host._backfill["disabled"] or host.world_builder is None or host._services is None:
        return False
    if not state.get("world_id"):
        return False
    llm = getattr(host._services.get("engine"), "llm", None)
    return llm is not None and getattr(llm, "mode", "mock") != "mock"


def backfill_per_turn(host) -> int:
    try:
        if host._services is not None and host._services.get("settings") is not None:
            return max(0, int(host._services["settings"].get("world.backfill_per_turn")))
    except Exception:
        pass
    return 2


def _current_save_id(host, state: dict | None = None) -> str | None:
    if isinstance(state, dict) and state.get("active_save_id"):
        return str(state["active_save_id"])
    sm = host._services.get("session_manager") if host._services else None
    if sm is not None and sm.state.get("active_save_id"):
        return str(sm.state["active_save_id"])
    return None


def queue_backfill(host, state: dict, node_ids: list, front: bool = False):
    """Queue nodes for background detailing and make sure the worker runs."""
    if not backfill_available(host, state):
        return
    save_id = _current_save_id(host, state)
    prev_save = host._backfill.get("save_id")
    if save_id and prev_save not in (None, save_id):
        backfill_reset(host)
    if save_id:
        host._backfill["save_id"] = save_id
    fresh = [nid for nid in node_ids
             if nid and nid not in host._backfill["queued"] and nid not in host._backfill["failed"]]
    if fresh:
        if front:
            host._backfill["queue"][:0] = fresh
        else:
            host._backfill["queue"].extend(fresh)
        host._backfill["queued"].update(fresh)
    if host._backfill["queue"] and (host._backfill["task"] is None or host._backfill["task"].done()):
        host._backfill["task"] = asyncio.create_task(
            backfill_worker(host, state.get("world_id"), save_id=save_id))


async def backfill_worker(host, world_id: str, save_id: str | None = None):
    """Drain the queue in small chunks: enrich into a save-scoped copy of
    world_data (never writing data/worlds/), then sync results into the live
    session, save World/world_data.json, and RAG world index."""
    try:
        while host._backfill["queue"]:
            chunk = host._backfill["queue"][:4]
            del host._backfill["queue"][:len(chunk)]
            try:
                fn = host.world_builder.detail_nodes
                sm = host._services.get("session_manager") if host._services else None
                wd_live = (sm.state.get("world_data")
                           if sm is not None and (not save_id or sm.state.get("active_save_id") == save_id)
                           else None)
                sig = inspect.signature(fn)
                accepts_save_only = (
                    "world_data" in sig.parameters and "persist" in sig.parameters
                )
                updated_nodes = None
                if accepts_save_only and isinstance(wd_live, dict):
                    wd_copy = copy.deepcopy(wd_live)
                    summary = await fn(world_id, chunk, world_data=wd_copy, persist=False)
                    by_id_copy = {n.get("id"): n for n in all_map_nodes(wd_copy)}
                    updated_nodes = {nid: by_id_copy[nid] for nid in chunk if nid in by_id_copy}
                elif accepts_save_only:
                    summary = await fn(world_id, chunk, persist=False)
                else:
                    summary = await fn(world_id, chunk)
                host._backfill["failed"].update(summary.get("failed_node_ids", []))
                _sync.sync_enriched_nodes(
                    host, world_id, chunk, updated_nodes=updated_nodes, save_id=save_id)
                await _sync.embed_backfilled_nodes(host, world_id, chunk, save_id=save_id)
            except FileNotFoundError:
                # The world template dir is gone — nothing to generate from.
                host._backfill["disabled"] = True
                _logger.warning("world '%s' missing; background detail disabled", world_id)
                return
            except Exception:
                host._backfill["failed"].update(chunk)
                _logger.exception("background detail failed for nodes %s", chunk)
            finally:
                for nid in chunk:
                    host._backfill["queued"].discard(nid)
                    fut = host._backfill["futures"].pop(nid, None)
                    if fut is not None and not fut.done():
                        fut.set_result(True)
    finally:
        host._backfill["task"] = None


async def ensure_current_node_detailed(host, state: dict):
    """Non-blocking arrival check (legacy name preserved for callers): queues
    detailing of an undetailed current node in the background without blocking
    the Storyteller turn."""
    world_data = state.get("world_data")
    node_id = state.get("player_location_node_id")
    if not world_data or not node_id or not backfill_available(host, state):
        return
    if get_travel(state):
        return
    node = next((n for n in all_map_nodes(world_data) if n.get("id") == node_id), None)
    if node is None or not node_missing_essentials(node) or node_id in host._backfill["failed"]:
        return
    queue_backfill(host, state, [node_id], front=True)


def _itinerary_upcoming_nodes(travel: dict) -> list[str]:
    """Extract upcoming node IDs along either a v2 segment itinerary or a
    legacy route list."""
    wanted: list[str] = []
    dest = travel.get("destination_node_id")
    if dest:
        wanted.append(dest)
    itinerary = travel.get("itinerary") or {}
    segments = itinerary.get("segments") or []
    if segments:
        all_wps: list[str] = []
        for seg in segments:
            if seg.get("kind") == "connection":
                to_nid = (seg.get("to") or {}).get("node_id")
                if to_nid:
                    all_wps.append(to_nid)
            elif seg.get("kind") == "route":
                all_wps.extend((seg.get("nodes") or [])[1:])
        cursor = int(travel.get("waypoint_cursor", 0) or 0)
        for nid in all_wps[cursor:]:
            if nid and nid not in wanted:
                wanted.append(nid)
    else:
        route = travel.get("route", [])
        for nid in route[travel.get("leg_index", 0) + 1:]:
            if nid and nid not in wanted:
                wanted.append(nid)
    return wanted


def kick_background_detail(host, state: dict):
    """Fire-and-forget triggers: prefetch along an active travel route
    (itinerary waypoints + destination + destination/waypoint interiors), then
    top up the idle trickle with the most important pending nodes."""
    from . import expansion as _expansion
    world_data = state.get("world_data")
    if not world_data or not backfill_available(host, state):
        return
    all_nodes = all_map_nodes(world_data)
    by_id = {n.get("id"): n for n in all_nodes}

    # Travel prefetch: destination and remaining waypoints, highest priority —
    # multi-turn journeys hide the generation latency entirely.
    travel = get_travel(state)
    if travel:
        wanted = _itinerary_upcoming_nodes(travel)
        needs = [nid for nid in wanted
                 if nid in by_id and node_needs_detail(by_id[nid])]
        if needs:
            queue_backfill(host, state, needs, front=True)
        if _expansion.site_mode(host) == "prefetch":
            for nid in wanted:
                _expansion.maybe_expand_node(host, state, nid)

    # Idle trickle: keep quietly finishing the world, visited areas first.
    per_turn = backfill_per_turn(host)
    if per_turn <= 0 or host._backfill["queue"]:
        return
    pending = [n for n in all_nodes
               if node_needs_detail(n) and n.get("id") not in host._backfill["failed"]
               and n.get("id") not in host._backfill["queued"]]
    if not pending:
        return
    revealed = set(state.get("revealed_node_ids", []))
    # The name-only fringe ranks right after revealed nodes: an unnamed
    # fringe node is invisible on the map until backfill names it.
    fringe = fringe_node_ids(world_data, revealed)
    pending.sort(key=lambda n: (-(n.get("id") in revealed),
                                -(n.get("id") in fringe),
                                -n.get("importance", 0)))
    queue_backfill(host, state, [n["id"] for n in pending[:per_turn]])
