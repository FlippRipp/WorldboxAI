"""LLM access bridge exposed to modules through the WorldBox SDK."""
import asyncio
from contextvars import ContextVar
import os
import logging
from backend.engine.jev import Decision, FALLBACK_CONTEXT

logger = logging.getLogger(__name__)

_CURRENT_MODULE_VAR: ContextVar[str] = ContextVar("wb_sdk_current_module", default="")


class LLMBridge:
    """Modules never name models — they ask for a preference slot
    ("fastest"/"balanced"/"smartest") which is resolved against the live
    LLMService at call time, so provider reconfiguration mid-session is
    always respected. The provider settings UI is the only source of
    model names; env vars are a last resort for service-less use (tests)
    and never override a configured service."""

    def __init__(self):
        self._service = None
        self._inspector = None

    @property
    def _current_module(self) -> str:
        return _CURRENT_MODULE_VAR.get()

    @_current_module.setter
    def _current_module(self, value: str):
        _CURRENT_MODULE_VAR.set(str(value or ""))

    def _set_service(self, service):
        self._service = service
        if hasattr(service, 'inspector') and service.inspector:
            self._inspector = service.inspector

    @property
    def _mode(self) -> str:
        if self._service is not None:
            return self._service.mode
        return os.getenv("LLM_MODE", "live").strip().lower()

    @property
    def _storyteller_model(self) -> str:
        if self._service is not None:
            return self._service.storyteller_model
        return os.getenv("STORYTELLER_MODEL", "")

    @property
    def _reader_model(self) -> str:
        if self._service is not None:
            return self._service.reader_model
        return os.getenv("READER_MODEL", "")

    @property
    def _fast_model(self) -> str:
        if self._service is not None:
            return getattr(self._service, "module_fast_model", "") or self._service.reader_model
        return os.getenv("MODULE_FAST_MODEL", "") or self._reader_model

    async def generate(self, prompt: str, model_preference: str = "balanced", max_tokens: int = None,
                       system_prompt: str = None) -> str:
        # NOTE: `max_tokens` should NOT be used for content generation. It cuts off LLM output
        # mid-sentence and causes bugs. Instead, prompt the model to produce the desired output
        # length (e.g. "respond with ONLY valid JSON", "keep to one sentence", "2-3 paragraphs").
        # This parameter remains for backward compatibility but callers should not pass it.
        mod_src = self._current_module or "module"
        fallback_ctx = FALLBACK_CONTEXT.get() or {}
        mod_src = fallback_ctx.get("module_source", mod_src)
        model = self._pick_model(model_preference) if self._service else self._reader_model

        if self._mode == "mock":
            full_prompt = f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
            result = f"[mock llm response for: {full_prompt[:80]}...]"
            if self._inspector:
                cid = await self._inspector.start_call(call_type="module_fast", model="mock", step="module:generate", module_source=mod_src, input_data=full_prompt)
                await self._inspector.end_call(cid, full_prompt, result, 0, 0)
            return result

        if not model:
            logger.error("Module LLM call skipped: no LLM service configured and no model env override set.")
            return ""

        messages = []
        if system_prompt and str(system_prompt).strip():
            messages.append({"role": "system", "content": str(system_prompt).strip()})
        messages.append({"role": "user", "content": prompt})

        cid = None
        try:
            if self._service is not None:
                pref = (model_preference or "").strip().lower()
                if pref == "fastest":
                    reasoning_slot = "module_fast"
                elif pref == "smartest":
                    reasoning_slot = "storyteller"
                else:
                    reasoning_slot = "reader"
                return await self._service.simple_completion(
                    messages=messages,
                    model=model,
                    max_tokens=max_tokens,
                    inspector_ctx={"call_type": "module_fast", "step": "module:generate", "module_source": mod_src, **fallback_ctx},
                    reasoning_slot=reasoning_slot,
                )
            if self._inspector:
                cid = await self._inspector.start_call(call_type="module_fast", model=model, step="module:generate", module_source=mod_src, input_data=messages)
            from litellm import acompletion
            response = await acompletion(model=model, messages=messages, max_tokens=max_tokens)
            message = response.choices[0].message
            content = message.content or ""
            reasoning = getattr(message, "reasoning_content", "") or ""
            usage_obj = getattr(response, "usage", None)
            usage = usage_obj.to_dict() if hasattr(usage_obj, "to_dict") else (dict(usage_obj) if isinstance(usage_obj, dict) else {})
            if self._inspector and cid:
                await self._inspector.end_call(
                    cid, prompt, content,
                    usage.get("prompt_tokens", 0),
                    usage.get("completion_tokens", 0),
                    reasoning=reasoning,
                )
            return content
        except asyncio.CancelledError:
            # CancelledError bypasses the Exception handler below; close the
            # inspector record so it doesn't show as running forever.
            if self._inspector and cid:
                await self._inspector.end_call(cid, prompt, cancelled=True)
            raise
        except Exception as e:
            logger.error(f"Module LLM call failed (model={model}): {e}")
            return ""

    async def decide(self, state, questions, *, module: str, step: str):
        service = getattr(self._service, "decisions", None)
        if service is None:
            return Decision(module=module, step=step)
        return await service.decide(state, questions, module=module, step=step,
            mode=self._mode, inspector=getattr(self._service, "inspector", None))

    def _pick_model(self, preference: str) -> str:
        if preference == "fastest":
            return self._fast_model
        elif preference == "smartest":
            return self._storyteller_model
        return self._reader_model
