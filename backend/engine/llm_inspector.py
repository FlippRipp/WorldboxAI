import asyncio
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class LLMCallRecord:
    id: str
    timestamp: float
    call_type: str
    model: str
    step: str
    module_source: str
    streaming: bool
    status: str = "running"  # running | complete | error | cancelled
    duration_ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    input_summary: str = ""
    output_summary: str = ""
    full_input: Any = None
    full_output: str = ""
    reasoning: str = ""
    error: str = ""
    decision_parent_id: str = ""
    decision_outcome: str = ""
    fallback_reason: str = ""
    estimated_cost_usd: float | None = None
    pricing_date: str = ""
    provider: str = ""
    cost_source: str = ""


CALL_TYPE_LABELS: dict[str, str] = {
    "decision": "Jev decision",
    "storyteller": "Storyteller",
    "reader": "Reader",
    "embedding": "Embedding",
    "librarian": "Librarian",
    "world_build": "World Build",
    "world_ideation": "World Ideation",
    "character_build": "Character Build",
    "module_fast": "Module LLM",
    "search": "Web Search",
    "image_gen": "Image Gen",
    "diagnostic": "Diagnostic",
}


class LLMInspector:
    def __init__(self, max_records: int = 200):
        self._calls: deque[LLMCallRecord] = deque(maxlen=max_records)
        self._ws_broadcast: Optional[Callable] = None
        # Optional persistent sink (LLMCallLog): every completed call is
        # appended there, surviving the ring buffer's eviction and restarts.
        self._call_logger = None
        # Optional compact analytics sink (UsageLedger): stores token/cost rows.
        self._usage_ledger = None
        # In-flight calls awaiting completion, keyed by call id. The record
        # object is shared with self._calls so updates are reflected in both.
        self._records: dict[str, LLMCallRecord] = {}

    def set_ws_broadcast(self, fn):
        self._ws_broadcast = fn

    def set_call_logger(self, logger):
        self._call_logger = logger

    def set_usage_ledger(self, ledger):
        self._usage_ledger = ledger

    async def _broadcast(self, record: LLMCallRecord):
        if self._ws_broadcast:
            try:
                if asyncio.iscoroutinefunction(self._ws_broadcast):
                    await self._ws_broadcast(record)
                else:
                    self._ws_broadcast(record)
            except Exception:
                pass

    async def start_call(
        self,
        call_type: str,
        model: str,
        step: str,
        module_source: str = "",
        streaming: bool = False,
        input_data: Any = None,
        decision_parent_id: str = "",
    ) -> str:
        call_id = uuid.uuid4().hex[:8]
        record = LLMCallRecord(
            id=call_id,
            timestamp=time.time(),
            call_type=call_type,
            model=model,
            step=step,
            module_source=module_source,
            streaming=streaming,
            status="running",
            input_summary=self._summarize(input_data, 200),
            full_input=input_data,
            decision_parent_id=decision_parent_id,
        )
        self._records[call_id] = record
        self._calls.append(record)
        await self._broadcast(record)
        return call_id

    async def end_call(
        self,
        call_id: str,
        input_data: Any = None,
        output_data: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        error: str = "",
        cancelled: bool = False,
        reasoning: str = "",
        metadata: dict = None,
    ):
        record = self._records.pop(call_id, None)
        if record is None:
            return

        record.duration_ms = max(1, int((time.time() - record.timestamp) * 1000))
        # Input is captured at start_call; only overwrite if provided here.
        if input_data is not None:
            record.full_input = input_data
            record.input_summary = self._summarize(input_data, 200)
        record.full_output = str(output_data) if output_data else ""
        record.output_summary = self._summarize(output_data, 200)
        record.reasoning = str(reasoning) if reasoning else ""
        record.tokens_in = tokens_in
        record.tokens_out = tokens_out
        record.error = error
        record.status = "cancelled" if cancelled else ("error" if error else "complete")
        for key, value in (metadata or {}).items():
            if key in {
                "model",
                "duration_ms",
                "decision_outcome",
                "fallback_reason",
                "estimated_cost_usd",
                "pricing_date",
                "provider",
                "cost_source",
                "cache_read_tokens",
                "cache_write_tokens",
            }:
                setattr(record, key, value)

        record_dict = self._record_to_dict(record)
        if self._call_logger:
            try:
                self._call_logger.log_call(record_dict)
            except Exception:
                pass

        if self._usage_ledger:
            try:
                self._usage_ledger.record_call(record_dict)
            except Exception:
                pass

        await self._broadcast(record)

    def get_calls(self, since_id: str = "", limit: int = 50) -> list[dict]:
        calls = list(self._calls)
        calls.sort(key=lambda c: c.timestamp, reverse=True)

        if since_id:
            # Strictly newer than the anchor: the list is newest-first, so take
            # entries until we hit the anchor call. If the anchor was evicted or
            # cleared, everything counts as new. Returning the anchor itself (or
            # anything older) would make every poll non-empty, so idle clients
            # would re-render forever.
            results = []
            for c in calls:
                if c.id == since_id:
                    break
                results.append(c)
            calls = results

        return [self._record_to_dict(c) for c in calls[:limit]]

    def get_call(self, call_id: str) -> Optional[dict]:
        for c in self._calls:
            if c.id == call_id:
                return self._record_to_dict(c)
        return None

    def clear(self):
        self._calls.clear()
        self._records.clear()

    def _summarize(self, data: Any, max_chars: int) -> str:
        if data is None:
            return ""
        if isinstance(data, str):
            text = data.strip()
        elif isinstance(data, list):
            text = ""
            for m in data:
                if isinstance(m, dict):
                    role = m.get("role", "")
                    content = str(m.get("content", ""))
                    if len(content) > 150:
                        content = content[:150] + "..."
                    text += f"[{role}] {content}\n"
            text = text.strip()
        elif isinstance(data, dict):
            text = str(data)
        else:
            text = str(data)

        if len(text) > max_chars:
            text = text[:max_chars - 3] + "..."
        return text

    def _record_to_dict(self, r: LLMCallRecord) -> dict:
        cache_miss_tokens = (
            max(0, int(r.tokens_in or 0) - min(max(0, int(r.cache_read_tokens)), max(0, int(r.tokens_in or 0))))
            if r.cache_read_tokens is not None
            else None
        )
        return {
            "id": r.id,
            "timestamp": r.timestamp,
            "call_type": r.call_type,
            "call_label": CALL_TYPE_LABELS.get(r.call_type, r.call_type),
            "model": r.model,
            "step": r.step,
            "module_source": r.module_source,
            "streaming": r.streaming,
            "status": r.status,
            "duration_ms": r.duration_ms,
            "tokens_in": r.tokens_in,
            "tokens_out": r.tokens_out,
            "cache_read_tokens": r.cache_read_tokens,
            "cache_write_tokens": r.cache_write_tokens,
            "cache_miss_tokens": cache_miss_tokens,
            "input_summary": r.input_summary,
            "output_summary": r.output_summary,
            "full_input": r.full_input,
            "full_output": r.full_output,
            "reasoning": r.reasoning,
            "error": r.error,
            "decision_parent_id": r.decision_parent_id,
            "decision_outcome": r.decision_outcome,
            "fallback_reason": r.fallback_reason,
            "estimated_cost_usd": r.estimated_cost_usd,
            "pricing_date": r.pricing_date,
            "provider": r.provider,
            "cost_source": r.cost_source,
        }
