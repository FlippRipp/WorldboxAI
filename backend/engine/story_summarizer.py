"""Hierarchical story summarization (Chapter -> Act -> Arc) with non-blocking
background compaction and refusal-resistant prompt framing.

Replaces the old per-chunk story RAG system with a continuous, chronological
timeline that keeps recent turns verbatim and progressively condenses older
events:

    Arc summaries (long-range) -> Act summaries (mid-range)
        -> Chapter summaries (vivid recent) -> Live verbatim chat turns

Prompt framing follows SillyTavern anti-refusal practices:
- Neutral continuity-archivist framing (no jailbreak language).
- All story prose / excerpts to summarize live in the `system` message.
- The final `user` message carries only a short, neutral editorial instruction.
- Uses `LLMService.guarded_completion` on `reader_model`.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import re
from typing import Any, Callable, Optional

from backend.engine.narrative_voice import state_pronoun_grounding

_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?(?:-->|$)")

SUMMARY_RESTRAINT_RETRY_NOTE = (
    "\n\nEditorial note: Maintain an objective, matter-of-fact continuity log in "
    "understated neutral prose. Record plot-relevant events, decisions, and state "
    "changes accurately without commentary, returning only the requested JSON object."
)

TIER_LABELS = {
    "chapter": "Chapter",
    "act": "Act",
    "arc": "Arc",
}


def strip_html_comments(text: str) -> str:
    """Remove hidden HTML comments (e.g. deferred OOC continuity notes) before
    passing story prose to summarization."""
    if not text or "<!--" not in text:
        return text or ""
    return _HTML_COMMENT_RE.sub("", text).strip()


def segment_chat_turns(
    chat_messages: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Group non-command chat messages into turn buckets.

    Returns ``(turns, trailing_messages)`` where each item in ``turns`` is:
        {
            "turn": int,            # 0 for opening narration, 1..N for turns
            "is_opening": bool,
            "messages": list[{"role": str, "content": str}],
        }

    Each assistant reply closes a turn bucket (carrying any immediately preceding
    user/system messages, and naturally handling empty-input Continue turns that
    have no user message). Slash-command messages (``meta.command``) and blank
    messages are excluded. Any messages after the final assistant reply (e.g. an
    unanswered user message) are returned in ``trailing_messages``.
    """
    filtered: list[dict[str, str]] = []
    for msg in chat_messages or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        meta = msg.get("meta")
        if isinstance(meta, dict) and meta.get("command"):
            continue
        role = msg.get("role")
        if role == "ai":
            role = "assistant"
        if role in {"user", "assistant", "system"}:
            filtered.append({"role": role, "content": content})

    raw_groups: list[list[dict[str, str]]] = []
    pending: list[dict[str, str]] = []
    for msg in filtered:
        pending.append(msg)
        if msg["role"] == "assistant":
            raw_groups.append(pending)
            pending = []

    if not raw_groups:
        return [], pending

    has_opening = all(m["role"] != "user" for m in raw_groups[0])
    turns: list[dict[str, Any]] = []
    for idx, group in enumerate(raw_groups):
        turn_num = idx if has_opening else idx + 1
        turns.append({
            "turn": turn_num,
            "is_opening": bool(has_opening and idx == 0),
            "messages": group,
        })
    return turns, pending


def turns_from_state(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract turn buckets from ``state['chat_messages']``, falling back to
    ``state['history']`` when ``chat_messages`` is absent (e.g. minimal tests)."""
    turns, _ = segment_chat_turns(state.get("chat_messages"))
    if turns:
        return turns
    history = state.get("history") or []
    if not history:
        return []
    state_turn = int(state.get("turn", 0) or 0)
    has_opening = len(history) == state_turn + 1
    fallback: list[dict[str, Any]] = []
    for idx, entry in enumerate(history):
        if not isinstance(entry, str) or not entry.strip():
            continue
        turn_num = idx if has_opening else idx + 1
        fallback.append({
            "turn": turn_num,
            "is_opening": bool(has_opening and idx == 0),
            "messages": [{"role": "assistant", "content": entry}],
        })
    return fallback


def format_turn_range(start_turn: int, end_turn: int) -> str:
    if start_turn == end_turn:
        return "Opening Scene" if start_turn == 0 else f"Turn {start_turn}"
    if start_turn == 0:
        return f"Opening–Turn {end_turn}"
    return f"Turns {start_turn}–{end_turn}"


def render_story_summaries(summaries: list[dict[str, Any]] | None) -> str:
    """Format active hierarchical summaries (Arcs -> Acts -> Chapters,
    chronological oldest-to-newest) into a `<story_summary>` prompt block."""
    if not summaries:
        return ""
    blocks = []
    for item in summaries:
        text = (item.get("summary") or "").strip()
        if not text:
            continue
        tier = str(item.get("tier") or "chapter").lower()
        tier_label = TIER_LABELS.get(tier, tier.title())
        seq = int(item.get("seq", 0) or 0)
        start_t = int(item.get("start_turn", 0) or 0)
        end_t = int(item.get("end_turn", start_t) or start_t)
        title = (item.get("title") or "").strip()
        span = format_turn_range(start_t, end_t)
        header = f"[{tier_label} {seq}" if seq > 0 else f"[{tier_label}"
        if title:
            header += f": {title}"
        header += f" ({span})]"
        blocks.append(f"{header}\n{text}")
    if not blocks:
        return ""
    body = "\n\n".join(blocks)
    return (
        "<story_summary>\n"
        "Chronological summary of earlier events in this story, from earliest to most recent "
        "(treat these facts as established continuity):\n\n"
        f"{body}\n"
        "</story_summary>"
    )


def format_turns_for_chapter(turn_buckets: list[dict[str, Any]]) -> str:
    """Render a slice of turn buckets as clean source text for chapter compaction."""
    sections = []
    for bucket in turn_buckets:
        tnum = bucket["turn"]
        heading = "[Opening Scene]" if bucket.get("is_opening") or tnum == 0 else f"[Turn {tnum}]"
        lines = [heading]
        for msg in bucket.get("messages", []):
            cleaned = strip_html_comments(msg.get("content", ""))
            if not cleaned:
                continue
            role = msg.get("role")
            if role == "user":
                lines.append(f"Player: {cleaned}")
            elif role == "assistant":
                lines.append(f"Narrator: {cleaned}")
            else:
                lines.append(cleaned)
        if len(lines) > 1:
            sections.append("\n".join(lines))
    return "\n\n".join(sections)


def format_children_for_rollup(children: list[dict[str, Any]]) -> str:
    """Render child summaries (Chapters for an Act, Acts for an Arc) as source text."""
    sections = []
    for child in children:
        tier = str(child.get("tier") or "chapter").lower()
        tier_label = TIER_LABELS.get(tier, tier.title())
        seq = int(child.get("seq", 0) or 0)
        span = format_turn_range(int(child.get("start_turn", 0) or 0), int(child.get("end_turn", 0) or 0))
        title = (child.get("title") or "").strip()
        header = f"[{tier_label} {seq}" + (f": {title}" if title else "") + f" ({span})]"
        sections.append(f"{header}\n{(child.get('summary') or '').strip()}")
    return "\n\n".join(sections)


def build_summary_messages(
    *,
    tier: str,
    seq: int,
    start_turn: int,
    end_turn: int,
    source_text: str,
    prior_context: str = "",
    voice_note: str = "",
) -> list[dict[str, str]]:
    """Build refusal-resistant [system, user] messages for hierarchical compaction.

    All story prose / source excerpts live in the `system` message under neutral
    continuity-archivist framing. The `user` message carries only the concise,
    neutral editorial instruction.
    """
    span = format_turn_range(start_turn, end_turn)
    tier_label = TIER_LABELS.get(tier, tier.title())

    system_parts = [
        "You are a neutral continuity archivist maintaining factual story notes for an "
        "interactive-fiction transcript. Treat the supplied narrative material strictly as "
        "source data to condense objectively and accurately in third person, referring to "
        "the protagonist and other characters by name rather than 'you' or 'I'."
    ]
    if voice_note:
        system_parts.append(f"<narrative_voice>\n{voice_note}\n</narrative_voice>")
    if prior_context:
        system_parts.append(
            "<prior_context>\n"
            "Background context from the immediately preceding summary (use ONLY to resolve "
            "names, pronouns, or ongoing references — do NOT re-summarize this section):\n"
            f"{prior_context}\n"
            "</prior_context>"
        )
    system_parts.append(f"<source_excerpt>\n{source_text}\n</source_excerpt>")

    if tier == "chapter":
        user_instruction = (
            f"Write {tier_label} {seq} ({span}) by summarizing only <source_excerpt>. "
            "Produce a vivid, concrete continuity record (1–2 tight paragraphs) preserving "
            "who was present, key decisions and actions, important dialogue commitments or "
            "promises, clues/items gained or lost, location changes, relationship shifts, "
            "and unresolved immediate hooks. "
            'Return only a valid JSON object: {"title": "3-6 word title", "summary": "..."}'
        )
    elif tier == "act":
        user_instruction = (
            f"Consolidate the chapter summaries in <source_excerpt> into {tier_label} {seq} ({span}). "
            "Write a cohesive 1–2 paragraph summary retaining major plot developments, "
            "turning points, character introductions or departures, evolving relationships, "
            "important discoveries, and lasting consequences while dropping resolved minor beats. "
            'Return only a valid JSON object: {"title": "3-6 word title", "summary": "..."}'
        )
    else:  # arc
        user_instruction = (
            f"Distill the act summaries in <source_excerpt> into {tier_label} {seq} ({span}). "
            "Write a focused single-paragraph high-level summary retaining overarching plot "
            "trajectory, permanent world or character state changes, enduring alliances or "
            "rivalries, major revelations, and unresolved long-term threads. "
            'Return only a valid JSON object: {"title": "3-6 word title", "summary": "..."}'
        )

    return [
        {"role": "system", "content": "\n\n".join(system_parts)},
        {"role": "user", "content": user_instruction},
    ]


def _parse_summary_json(raw: str, fallback_title: str) -> tuple[str, str]:
    """Parse {"title", "summary"} JSON from the LLM, falling back gracefully
    if the model returned plain prose."""
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            summary = str(parsed.get("summary") or "").strip()
            title = str(parsed.get("title") or "").strip()
            if summary:
                return (title or fallback_title), summary
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    # Plain-text fallback if JSON parsing fails.
    return fallback_title, cleaned


async def _generate_summary_text(
    llm: Any,
    *,
    tier: str,
    seq: int,
    start_turn: int,
    end_turn: int,
    source_text: str,
    prior_context: str = "",
    voice_note: str = "",
    step_label: str = "",
) -> tuple[str, str]:
    """Run one summary LLM call (with mock mode support and guarded completion)."""
    span = format_turn_range(start_turn, end_turn)
    tier_label = TIER_LABELS.get(tier, tier.title())
    fallback_title = f"{tier_label} {seq}"

    if getattr(llm, "mode", None) == "mock":
        lines = [ln.strip() for ln in source_text.splitlines() if ln.strip() and not ln.strip().startswith("[")]
        preview = " ".join(lines)[:220].strip() or f"Events during {span}."
        summary = f"Mock {tier} summary ({span}): {preview}"
        inspector = getattr(llm, "inspector", None)
        if inspector is not None:
            cid = await inspector.start_call(
                call_type="summary",
                model="mock",
                step=step_label or f"story_summary:{tier}",
                input_data=source_text,
            )
            await inspector.end_call(cid, source_text, summary, 0, 0)
        return f"{tier_label} {seq} ({span})", summary

    messages = build_summary_messages(
        tier=tier,
        seq=seq,
        start_turn=start_turn,
        end_turn=end_turn,
        source_text=source_text,
        prior_context=prior_context,
        voice_note=voice_note,
    )
    inspector_ctx = {
        "call_type": "summary",
        "step": step_label or f"story_summary:{tier}",
    }
    reader_model = getattr(llm, "reader_model", None)

    if hasattr(llm, "guarded_completion"):
        raw = await llm.guarded_completion(
            messages,
            model=reader_model,
            response_format={"type": "json_object"},
            inspector_ctx=inspector_ctx,
            restraint_note=SUMMARY_RESTRAINT_RETRY_NOTE,
        )
    else:
        raw = await llm.simple_completion(
            messages=messages,
            model=reader_model,
            response_format={"type": "json_object"},
            inspector_ctx=inspector_ctx,
        )
    return _parse_summary_json(raw, fallback_title)


class StorySummarizer:
    """Manages non-blocking background hierarchical compaction (Chapter -> Act -> Arc)
    with epoch/save-switch/rollback cancellation guards."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self._epoch: int = 0
        self._tasks: set[asyncio.Task] = set()
        self._current_task: Optional[asyncio.Task] = None
        self._current_meta: Optional[dict[str, Any]] = None
        self._on_persisted: Optional[Callable[[str, int], None]] = None

    def set_on_persisted(self, callback: Optional[Callable[[str, int], None]]) -> None:
        """Register an optional hook called after background compaction writes
        new summaries: ``callback(save_id, created_count)``."""
        self._on_persisted = callback

    def in_flight(self) -> bool:
        return self._current_task is not None and not self._current_task.done()

    def cancel(self) -> None:
        """Bump epoch and cancel any running compaction tasks (e.g. on rollback,
        regenerate, save switch, or close)."""
        self._epoch += 1
        self._current_meta = None
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        if self._current_task is not None and not self._current_task.done():
            self._current_task.cancel()
        self._current_task = None

    def _read_config(self) -> dict[str, Any]:
        settings = getattr(self.engine, "settings", None)
        def _get(key: str, default: Any) -> Any:
            if settings is None or not hasattr(settings, "get"):
                return default
            val = settings.get(key)
            return default if val is None else val

        return {
            "enabled": bool(_get("memory.summary_enabled", True)),
            "keep_recent": max(1, int(_get("memory.keep_recent_turns", 4))),
            "chapter_size": max(1, int(_get("memory.chapter_size", 4))),
            "chapters_per_act": max(2, int(_get("memory.chapters_per_act", 4))),
            "acts_per_arc": max(2, int(_get("memory.acts_per_arc", 4))),
        }

    def _is_valid(self, epoch: int, db_path: Optional[str]) -> bool:
        return (
            epoch == self._epoch
            and bool(db_path)
            and getattr(self.engine, "memory_db_path", None) == db_path
            and getattr(self.engine, "memory", None) is not None
        )

    def _prior_context_before(self, start_turn: int) -> str:
        memory = getattr(self.engine, "memory", None)
        if memory is None:
            return ""
        active = memory.get_active_story_summaries()
        earlier = [s for s in active if s["end_turn"] < start_turn]
        if not earlier:
            return ""
        last = earlier[-1]
        span = format_turn_range(last["start_turn"], last["end_turn"])
        tier_label = TIER_LABELS.get(last["tier"], last["tier"].title())
        title = f": {last['title']}" if last.get("title") else ""
        return f"[{tier_label} {last['seq']}{title} ({span})]\n{last['summary']}"

    async def compact_state(
        self,
        state: dict[str, Any],
        *,
        epoch: Optional[int] = None,
        db_path: Optional[str] = None,
        ignore_enabled: bool = False,
    ) -> list[dict[str, Any]]:
        """Run all eligible Chapter -> Act -> Arc compactions for ``state``.

        Loops until the entire backlog is caught up, so opening an older save
        with 30+ unsummarized turns compacts cleanly into Chapters/Acts on the
        very next send (or manual Compact Now trigger).
        """
        cfg = self._read_config()
        if not ignore_enabled and not cfg["enabled"]:
            return []

        check_epoch = self._epoch if epoch is None else epoch
        check_db_path = db_path if db_path is not None else getattr(self.engine, "memory_db_path", None)
        if not check_db_path:
            return []
        if getattr(self.engine, "memory", None) is None:
            await self.engine.ensure_memory()
        if not self._is_valid(check_epoch, check_db_path):
            return []

        turns = turns_from_state(state)
        if not turns:
            return []

        latest_turn = turns[-1]["turn"]
        max_eligible_turn = latest_turn - cfg["keep_recent"]
        voice_note = state_pronoun_grounding(state, settings=getattr(self.engine, "settings", None))
        created: list[dict[str, Any]] = []

        # ── 1. Compact eligible verbatim turns into Chapters ────────────────
        while max_eligible_turn >= 1:
            if not self._is_valid(check_epoch, check_db_path):
                return created
            memory = self.engine.memory
            last_done = memory.get_last_summarized_turn()
            if last_done is None:
                eligible = [t for t in turns if t["turn"] <= max_eligible_turn]
            else:
                eligible = [t for t in turns if last_done < t["turn"] <= max_eligible_turn]

            numbered = [t for t in eligible if t["turn"] >= 1]
            if len(numbered) < cfg["chapter_size"]:
                break

            cutoff_turn = numbered[cfg["chapter_size"] - 1]["turn"]
            batch = [t for t in eligible if t["turn"] <= cutoff_turn]
            if not batch:
                break

            start_turn = batch[0]["turn"]
            end_turn = batch[-1]["turn"]
            seq = memory.next_summary_seq("chapter")
            source_text = format_turns_for_chapter(batch)
            prior_ctx = self._prior_context_before(start_turn)

            title, summary_text = await _generate_summary_text(
                self.engine.llm,
                tier="chapter",
                seq=seq,
                start_turn=start_turn,
                end_turn=end_turn,
                source_text=source_text,
                prior_context=prior_ctx,
                voice_note=voice_note,
                step_label=f"story_summary:chapter_{seq}",
            )
            if not summary_text:
                break
            if not self._is_valid(check_epoch, check_db_path):
                return created

            row = self.engine.memory.add_story_summary(
                tier="chapter",
                seq=seq,
                start_turn=start_turn,
                end_turn=end_turn,
                title=title,
                summary=summary_text,
                created_turn=latest_turn,
            )
            created.append(row)
            print(f"[StorySummary] Created Chapter {seq} ({format_turn_range(start_turn, end_turn)}): {title}")

        # ── 2. Roll up oldest Chapters into Acts (keep newest Chapter vivid) ─
        while True:
            if not self._is_valid(check_epoch, check_db_path):
                return created
            memory = self.engine.memory
            active_chapters = memory.get_active_story_summaries(tier="chapter")
            if len(active_chapters) < cfg["chapters_per_act"] + 1:
                break
            batch = active_chapters[:cfg["chapters_per_act"]]
            start_turn = batch[0]["start_turn"]
            end_turn = batch[-1]["end_turn"]
            seq = memory.next_summary_seq("act")
            source_text = format_children_for_rollup(batch)
            prior_ctx = self._prior_context_before(start_turn)

            title, summary_text = await _generate_summary_text(
                self.engine.llm,
                tier="act",
                seq=seq,
                start_turn=start_turn,
                end_turn=end_turn,
                source_text=source_text,
                prior_context=prior_ctx,
                voice_note=voice_note,
                step_label=f"story_summary:act_{seq}",
            )
            if not summary_text:
                break
            if not self._is_valid(check_epoch, check_db_path):
                return created

            row = self.engine.memory.add_story_summary(
                tier="act",
                seq=seq,
                start_turn=start_turn,
                end_turn=end_turn,
                title=title,
                summary=summary_text,
                created_turn=latest_turn,
            )
            self.engine.memory.mark_summaries_compacted([c["id"] for c in batch], row["id"])
            created.append(row)
            print(f"[StorySummary] Rolled up {len(batch)} chapters into Act {seq} ({format_turn_range(start_turn, end_turn)}): {title}")

        # ── 3. Roll up oldest Acts into Arcs (keep newest Act detailed) ─────
        while True:
            if not self._is_valid(check_epoch, check_db_path):
                return created
            memory = self.engine.memory
            active_acts = memory.get_active_story_summaries(tier="act")
            if len(active_acts) < cfg["acts_per_arc"] + 1:
                break
            batch = active_acts[:cfg["acts_per_arc"]]
            start_turn = batch[0]["start_turn"]
            end_turn = batch[-1]["end_turn"]
            seq = memory.next_summary_seq("arc")
            source_text = format_children_for_rollup(batch)
            prior_ctx = self._prior_context_before(start_turn)

            title, summary_text = await _generate_summary_text(
                self.engine.llm,
                tier="arc",
                seq=seq,
                start_turn=start_turn,
                end_turn=end_turn,
                source_text=source_text,
                prior_context=prior_ctx,
                voice_note=voice_note,
                step_label=f"story_summary:arc_{seq}",
            )
            if not summary_text:
                break
            if not self._is_valid(check_epoch, check_db_path):
                return created

            row = self.engine.memory.add_story_summary(
                tier="arc",
                seq=seq,
                start_turn=start_turn,
                end_turn=end_turn,
                title=title,
                summary=summary_text,
                created_turn=latest_turn,
            )
            self.engine.memory.mark_summaries_compacted([a["id"] for a in batch], row["id"])
            created.append(row)
            print(f"[StorySummary] Rolled up {len(batch)} acts into Arc {seq} ({format_turn_range(start_turn, end_turn)}): {title}")

        return created

    async def regenerate_summary(self, summary_id: str, state: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Re-generate an existing Chapter, Act, or Arc summary from its underlying
        source material (turns for a Chapter; direct children for an Act/Arc)."""
        memory = getattr(self.engine, "memory", None)
        if memory is None:
            return None
        existing = memory.get_story_summary(summary_id)
        if existing is None:
            return None

        tier = existing["tier"]
        start_turn = existing["start_turn"]
        end_turn = existing["end_turn"]
        seq = existing["seq"]

        if tier == "chapter":
            turns = turns_from_state(state)
            batch = [t for t in turns if start_turn <= t["turn"] <= end_turn]
            if not batch:
                return None
            source_text = format_turns_for_chapter(batch)
        else:
            all_rows = memory.list_story_summaries(include_archived=True)
            children = [r for r in all_rows if r.get("compacted_into") == summary_id]
            children.sort(key=lambda r: (r["start_turn"], r["seq"]))
            if not children:
                return None
            source_text = format_children_for_rollup(children)

        voice_note = state_pronoun_grounding(state, settings=getattr(self.engine, "settings", None))
        prior_ctx = self._prior_context_before(start_turn)
        title, summary_text = await _generate_summary_text(
            self.engine.llm,
            tier=tier,
            seq=seq,
            start_turn=start_turn,
            end_turn=end_turn,
            source_text=source_text,
            prior_context=prior_ctx,
            voice_note=voice_note,
            step_label=f"story_summary:regenerate_{tier}_{seq}",
        )
        if not summary_text:
            return existing
        return memory.update_story_summary(summary_id, title=title, summary=summary_text)

    def schedule_background(self, state: dict[str, Any]) -> Optional[asyncio.Task]:
        """Fire-and-forget post-turn background compaction.

        If a prior compaction task is already running for the same save and epoch,
        the new task awaits it first so two passes never race on the same turns.
        """
        cfg = self._read_config()
        if not cfg["enabled"]:
            return None
        db_path = getattr(self.engine, "memory_db_path", None)
        if not db_path:
            return None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        epoch = self._epoch
        save_id = state.get("active_save_id") or ""
        snap = {
            "active_save_id": save_id,
            "turn": int(state.get("turn", 0) or 0),
            "chat_messages": deepcopy(state.get("chat_messages") or []),
            "history": list(state.get("history") or []),
            "characters": deepcopy(state.get("characters") or {}),
            "story_style": deepcopy(state.get("story_style") or {}),
        }

        prev_task = self._current_task
        chain_prev = (
            prev_task is not None
            and not prev_task.done()
            and isinstance(self._current_meta, dict)
            and self._current_meta.get("db_path") == db_path
            and self._current_meta.get("epoch") == epoch
        )

        async def _runner() -> None:
            try:
                if chain_prev and prev_task is not None:
                    try:
                        await prev_task
                    except (asyncio.CancelledError, Exception):
                        pass
                if not self._is_valid(epoch, db_path):
                    return
                created = await self.compact_state(snap, epoch=epoch, db_path=db_path)
                if created and self._is_valid(epoch, db_path) and self._on_persisted is not None:
                    try:
                        self._on_persisted(save_id, len(created))
                    except Exception as cb_exc:
                        print(f"[StorySummary] on_persisted hook failed: {cb_exc}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[StorySummary] Background compaction failed: {exc}")

        self._current_meta = {"save_id": save_id, "db_path": db_path, "epoch": epoch}
        task = loop.create_task(_runner())
        self._current_task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task
