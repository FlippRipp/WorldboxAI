import asyncio
import json
import os
import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote
from backend.engine.providers import PROVIDERS
from backend.engine.jev import JevService
from backend.engine.usage_tracker import CostCalculator, PRICING_CACHE_FILENAME

logger = logging.getLogger(__name__)

ACTIVE_PROVIDER_FILE = "active_provider.json"


class ProviderManager:
    def __init__(self, providers_dir: str = "data/providers"):
        self._dir = Path(providers_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._active_id = self._load_active()
        self._llm_service = None
        self.decisions = JevService(self._dir / "jev" / "config.json")
        self.cost_calculator = CostCalculator(self._dir / PRICING_CACHE_FILENAME)

    def set_llm_service(self, llm_service):
        self._llm_service = llm_service
        llm_service.decisions = self.decisions
        if hasattr(llm_service, "set_cost_calculator"):
            llm_service.set_cost_calculator(self.cost_calculator)
        print(f"[DEBUG] ProviderManager.set_llm_service: active_id='{self._active_id}'")
        if self._active_id:
            config = self.get_effective_config(self._active_id)
            self._apply_api_keys(self._active_id, config)
            print(f"[DEBUG] ProviderManager.set_llm_service: reconfigure with reader_model='{config.get('reader_model')}'")
            llm_service.reconfigure(self._active_id, config)

    def get_all(self) -> list[dict]:
        providers = []
        for pid, pdef in PROVIDERS.items():
            config = self.get_config(pid)
            models = {
                k: config.get(k, fdef.get("default", ""))
                for k, fdef in pdef["fields"].items()
                if fdef["type"] in ("text", "slider", "select")
            }
            providers.append({
                "id": pid,
                "label": pdef["label"],
                "litellm_prefix": pdef["litellm_prefix"],
                "active": pid == self._active_id,
                "models": models,
                "fields": pdef["fields"],
                "presets": pdef.get("presets", []),
                "supports_search": pdef.get("supports_search", False),
            })
        return providers

    def get_active(self) -> str:
        return self._active_id or "gemini"

    def set_active(self, provider_id: str):
        if provider_id not in PROVIDERS:
            raise ValueError(f"Unknown provider: {provider_id}")
        self._active_id = provider_id
        self._save_active()
        config = self.get_effective_config(provider_id)
        print(f"[DEBUG] ProviderManager.set_active: provider_id='{provider_id}', reader_model='{config.get('reader_model')}', storyteller_model='{config.get('storyteller_model')}'")
        self._apply_api_keys(provider_id, config)
        if self._llm_service:
            self._llm_service.reconfigure(provider_id, config)

    def get_config(self, provider_id: str) -> dict:
        if provider_id not in PROVIDERS:
            raise ValueError(f"Unknown provider: {provider_id}")
        path = self._dir / provider_id / "config.json"
        overrides = {}
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    overrides = json.load(f)
            except (json.JSONDecodeError, OSError):
                pass

        defaults = {}
        for key, fdef in PROVIDERS[provider_id]["fields"].items():
            defaults[key] = fdef.get("default", "")
        defaults.update(overrides)
        return defaults

    def save_config(self, provider_id: str, updates: dict):
        if provider_id not in PROVIDERS:
            raise ValueError(f"Unknown provider: {provider_id}")
        provider_dir = self._dir / provider_id
        provider_dir.mkdir(parents=True, exist_ok=True)
        path = provider_dir / "config.json"
        existing = self.get_config(provider_id)
        existing.update(updates)
        valid_keys = set(PROVIDERS[provider_id]["fields"].keys())
        cleaned = {k: v for k, v in existing.items() if k in valid_keys}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cleaned, f, indent=2, default=str)
        self._apply_api_keys(provider_id, cleaned)
        if provider_id == self._active_id and self._llm_service:
            config = self.get_effective_config(provider_id)
            print(f"[DEBUG] ProviderManager.save_config: provider_id='{provider_id}', reader_model raw='{cleaned.get('reader_model')}' effective='{config.get('reader_model')}'")
            self._llm_service.reconfigure(provider_id, config)

    def apply_preset(self, provider_id: str, preset_label: str) -> dict:
        if provider_id not in PROVIDERS:
            raise ValueError(f"Unknown provider: {provider_id}")
        for preset in PROVIDERS[provider_id].get("presets", []):
            if preset["label"] == preset_label:
                models = dict(preset.get("config", preset.get("models", {})))
                self.save_config(provider_id, models)
                return self.get_config(provider_id)
        raise ValueError(f"Preset '{preset_label}' not found for provider '{provider_id}'")

    def get_effective_config(self, provider_id: str) -> dict:
        config = dict(self.get_config(provider_id))
        if provider_id in ("openrouter", "nanogpt"):
            prefix = PROVIDERS[provider_id]["litellm_prefix"]
            alt_prefixes = (f"{prefix}/", f"{provider_id}/")
            model_fields = [
                "storyteller_model",
                "reader_model",
                "embedding_model",
                "module_fast_model",
                "storyteller_fallback_models",
            ]
            print(f"[DEBUG] get_effective_config: provider={provider_id}")
            for field in model_fields:
                val = config.get(field, "")
                if not val:
                    if field != "storyteller_fallback_models":
                        print(f"[DEBUG] get_effective_config: {field} is empty, skipping")
                    continue
                if field == "storyteller_fallback_models":
                    models = []
                    for raw_m in val.split(","):
                        m = raw_m.strip()
                        if not m:
                            continue
                        if m.startswith(f"{prefix}/"):
                            models.append(m)
                        elif m.startswith(f"{provider_id}/"):
                            models.append(f"{prefix}/{m.removeprefix(f'{provider_id}/')}")
                        else:
                            models.append(f"{prefix}/{m}")
                    new_val = ",".join(models)
                    print(f"[DEBUG] get_effective_config: {field} raw='{val}' -> effective='{new_val}'")
                    config[field] = new_val
                elif val.startswith(f"{prefix}/"):
                    print(f"[DEBUG] get_effective_config: {field} already has {prefix}/ prefix: '{val}'")
                elif any(val.startswith(ap) for ap in alt_prefixes):
                    stripped = val.split("/", 1)[1]
                    new_val = f"{prefix}/{stripped}"
                    print(f"[DEBUG] get_effective_config: {field} raw='{val}' -> effective='{new_val}'")
                    config[field] = new_val
                else:
                    new_val = f"{prefix}/{val}"
                    print(f"[DEBUG] get_effective_config: {field} raw='{val}' -> effective='{new_val}'")
                    config[field] = new_val
        return config

    def has_api_key(self, provider_id: str) -> bool:
        """True if a key exists in the provider config or its environment
        variable (e.g. set via backend/.env)."""
        if provider_id not in PROVIDERS:
            return False
        if self.get_config(provider_id).get("api_key", ""):
            return True
        env_var = PROVIDERS[provider_id]["fields"].get("api_key", {}).get("env_var", "")
        return bool(env_var and os.getenv(env_var, ""))

    async def test_connection(self, provider_id: str) -> dict:
        if provider_id not in PROVIDERS:
            raise ValueError(f"Unknown provider: {provider_id}")
        try:
            import litellm
            config = self.get_effective_config(provider_id)
            api_key = config.get("api_key", "")
            if not api_key:
                env_var = PROVIDERS[provider_id]["fields"].get("api_key", {}).get("env_var", "")
                api_key = os.getenv(env_var, "") if env_var else ""
            if not api_key:
                return {"success": False, "error": "No API key configured"}
            self._apply_api_keys(provider_id, config)

            test_model = config.get("reader_model") or config.get("storyteller_model", "")
            if not test_model:
                return {"success": False, "error": "No model configured"}

            conn_kwargs = {}
            base_url = PROVIDERS[provider_id].get("base_url")
            if provider_id == "nanogpt" and base_url:
                conn_kwargs["api_base"] = base_url

            response = await litellm.acompletion(
                model=test_model,
                messages=[{"role": "user", "content": "Say 'ok' and nothing else."}],
                max_tokens=5,
                **conn_kwargs,
            )
            return {"success": True, "model": test_model}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def fetch_models(self, provider_id: str) -> dict:
        if provider_id not in PROVIDERS:
            raise ValueError(f"Unknown provider: {provider_id}")
        try:
            import litellm
            config = self.get_config(provider_id)
            api_key = config.get("api_key", "")
            if not api_key:
                return {"models": [], "error": "No API key configured"}
            pdef = PROVIDERS[provider_id]
            method = pdef.get("model_fetch_method", "generic")
            if method == "openai":
                import openai
                client = openai.OpenAI(api_key=api_key)
                raw = client.models.list()
                models = sorted(
                    [{"id": m.id, "is_embedding": "embedding" in m.id.lower(), "provider": None}
                     for m in raw.data],
                    key=lambda x: x["id"].lower()
                )
            elif method == "deepseek":
                import openai
                base_url = pdef.get("base_url", "https://api.deepseek.com")
                client = openai.OpenAI(api_key=api_key, base_url=base_url)
                raw = client.models.list()
                models = sorted(
                    [{"id": m.id, "is_embedding": "embedding" in m.id.lower(), "provider": None}
                     for m in raw.data],
                    key=lambda x: x["id"].lower()
                )
            elif method == "openrouter":
                import httpx
                async with httpx.AsyncClient() as client:
                    resp = await client.get("https://openrouter.ai/api/v1/models?output_modalities=all")
                    data = resp.json()
                    data_items = data.get("data", []) if isinstance(data, dict) else []
                    self.cost_calculator.update_openrouter_models(data_items)
                    raw_models = []
                    for m in data_items:
                        mid = m.get("id", "")
                        arch = m.get("architecture", {}) if isinstance(m.get("architecture"), dict) else {}
                        output_modalities = arch.get("output_modalities", [])
                        is_emb = "embeddings" in output_modalities or "embed" in mid.lower()
                        # Model ID prefixes identify authors, not hosting providers.
                        entry = {"id": mid, "is_embedding": is_emb, "provider": None}
                        name = m.get("name")
                        if isinstance(name, str) and name.strip() and name.strip() != mid:
                            entry["name"] = name.strip()
                        raw_models.append(entry)
                    models = sorted(raw_models, key=lambda x: x["id"].lower())
            elif method == "nanogpt":
                import httpx
                headers = {"Authorization": f"Bearer {api_key}"}
                async with httpx.AsyncClient(timeout=15.0) as client:
                    text_resp, emb_resp = await asyncio.gather(
                        client.get("https://api.nano-gpt.com/api/v1/models?detailed=true", headers=headers),
                        client.get("https://api.nano-gpt.com/api/v1/embedding-models?detailed=true", headers=headers),
                        return_exceptions=True,
                    )
                    if isinstance(text_resp, Exception):
                        raise text_resp
                    text_resp.raise_for_status()
                    text_data = text_resp.json()
                    text_items = text_data.get("data", []) if isinstance(text_data, dict) else []
                    self.cost_calculator.update_nanogpt_models(text_items)
                    seen = {}
                    for m in text_items:
                        mid = m.get("id", "") if isinstance(m, dict) else ""
                        if mid:
                            is_emb = "embed" in mid.lower()
                            # Model ID prefixes identify authors, not hosting providers.
                            entry = {"id": mid, "is_embedding": is_emb, "provider": None}
                            name = m.get("name")
                            if isinstance(name, str) and name.strip() and name.strip() != mid:
                                entry["name"] = name.strip()
                            seen[mid] = entry
                    if not isinstance(emb_resp, Exception) and emb_resp.is_success:
                        emb_data = emb_resp.json()
                        emb_items = (
                            emb_data.get("data")
                            or emb_data.get("models")
                            or (emb_data if isinstance(emb_data, list) else [])
                        ) if isinstance(emb_data, (dict, list)) else []
                        self.cost_calculator.update_nanogpt_models(emb_items)
                        for m in emb_items:
                            mid = (m.get("id") or m.get("model") or "") if isinstance(m, dict) else ""
                            if mid:
                                entry = {"id": mid, "is_embedding": True, "provider": None}
                                name = m.get("name")
                                if isinstance(name, str) and name.strip() and name.strip() != mid:
                                    entry["name"] = name.strip()
                                seen[mid] = entry
                    models = sorted(seen.values(), key=lambda x: x["id"].lower())
            elif method == "gemini":
                litellm.api_key = api_key
                litellm_resp = litellm.model_list()
                seen = {}
                for m in litellm_resp.get("data", []):
                    mid = m.get("id", "")
                    if mid:
                        seen[mid] = {"id": mid, "is_embedding": "embedding" in mid.lower(), "provider": None}
                models = sorted(seen.values(), key=lambda x: x["id"].lower())
            elif method == "anthropic":
                models = sorted(
                    [
                        {"id": "claude-sonnet-4-20250514", "is_embedding": False, "provider": None},
                        {"id": "claude-opus-4-20250514", "is_embedding": False, "provider": None},
                        {"id": "claude-haiku-4-20250514", "is_embedding": False, "provider": None},
                    ],
                    key=lambda x: x["id"].lower()
                )
            else:
                models = []
            return {"models": models, "error": None}
        except Exception as e:
            return {"models": [], "error": str(e)}

    async def fetch_openrouter_endpoints(self, model: str) -> dict:
        """Return the selected model's actual OpenRouter routing endpoints."""
        try:
            if not isinstance(model, str):
                raise ValueError("An OpenRouter model ID is required (author/model).")
            model = model.strip()
            # OpenRouter also publishes its own models (for example openrouter/auto).
            if model.startswith("openrouter/") and model.count("/") >= 2:
                model = model.removeprefix("openrouter/")
            parts = model.split("/")
            if len(parts) != 2 or any(not part.strip() or part in (".", "..") for part in parts):
                raise ValueError("An OpenRouter model ID is required (author/model).")
            model_path = "/".join(quote(part, safe="") for part in parts)

            import httpx
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(f"https://openrouter.ai/api/v1/models/{model_path}/endpoints")
                response.raise_for_status()
                payload = response.json()

            data = payload.get("data") if isinstance(payload, dict) else None
            endpoints = data.get("endpoints") if isinstance(data, dict) else None
            if not isinstance(endpoints, list):
                raise ValueError("OpenRouter returned an invalid endpoint list.")

            providers = {}
            for endpoint in endpoints:
                tag = endpoint.get("tag") if isinstance(endpoint, dict) else None
                name = endpoint.get("provider_name") if isinstance(endpoint, dict) else None
                if not isinstance(tag, str) or not tag.strip() or not isinstance(name, str) or not name.strip():
                    raise ValueError("OpenRouter returned an endpoint without a provider tag or name.")
                _, _, variant = tag.partition("/")
                label = f"{name} ({variant})" if variant else name
                providers.setdefault(tag, {"id": tag, "label": label})

            return {
                "providers": sorted(providers.values(), key=lambda provider: (provider["label"].casefold(), provider["id"])),
                "error": None,
            }
        except Exception as exc:
            detail = str(exc) or type(exc).__name__
            return {"providers": [], "error": f"Unable to load OpenRouter providers: {detail}"}

    async def fetch_nanogpt_endpoints(self, model: str) -> dict:
        """Return the selected model's upstream NanoGPT routing providers."""
        try:
            if not isinstance(model, str):
                raise ValueError("A NanoGPT model ID is required.")
            model = model.strip()
            for prefix in ("nano-gpt/", "nanogpt/"):
                if model.startswith(prefix):
                    model = model.removeprefix(prefix).strip()
                    break
            parts = model.split("/")
            if not (1 <= len(parts) <= 2) or any(not part.strip() or part in (".", "..") for part in parts):
                raise ValueError("A NanoGPT model ID is required.")
            encoded_model = quote(model, safe="")

            headers = {}
            api_key = self.get_config("nanogpt").get("api_key", "") or os.getenv("NANOGPT_API_KEY", "")
            if api_key.strip():
                headers["Authorization"] = f"Bearer {api_key.strip()}"

            import httpx
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    f"https://api.nano-gpt.com/api/models/{encoded_model}/providers",
                    headers=headers,
                )
                response.raise_for_status()
                payload = response.json()

            if not isinstance(payload, dict):
                raise ValueError("NanoGPT returned an invalid provider response.")
            raw_providers = payload.get("providers")
            if raw_providers is None and payload.get("supportsProviderSelection") is False:
                raw_providers = []
            if not isinstance(raw_providers, list):
                raise ValueError("NanoGPT returned an invalid provider list.")

            providers = {}
            for entry in raw_providers:
                if not isinstance(entry, dict):
                    raise ValueError("NanoGPT returned an invalid provider entry.")
                pid = entry.get("provider") or entry.get("id") or entry.get("tag")
                name = (
                    entry.get("displayName")
                    or entry.get("name")
                    or entry.get("provider_name")
                    or pid
                )
                if not isinstance(pid, str) or not pid.strip() or not isinstance(name, str) or not name.strip():
                    raise ValueError("NanoGPT returned a provider without an id or name.")
                pid = pid.strip()
                name = name.strip()
                providers.setdefault(pid, {"id": pid, "label": name})

            return {
                "providers": sorted(providers.values(), key=lambda provider: (provider["label"].casefold(), provider["id"])),
                "error": None,
            }
        except Exception as exc:
            detail = str(exc) or type(exc).__name__
            return {"providers": [], "error": f"Unable to load NanoGPT providers: {detail}"}

    async def fetch_provider_endpoints(self, provider_id: str, model: str) -> dict:
        if provider_id == "openrouter":
            return await self.fetch_openrouter_endpoints(model)
        if provider_id == "nanogpt":
            return await self.fetch_nanogpt_endpoints(model)
        raise ValueError(f"Provider '{provider_id}' does not support endpoint discovery")

    def _apply_api_keys(self, provider_id: str, config: dict):
        api_key = config.get("api_key", "")
        pdef = PROVIDERS.get(provider_id, {})
        env_var = (pdef.get("fields", {}).get("api_key", {}).get("env_var", ""))
        if env_var and api_key:
            os.environ[env_var] = api_key

    def _load_active(self) -> str:
        path = self._dir / ACTIVE_PROVIDER_FILE
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    pid = data.get("active", "gemini")
                    if pid in PROVIDERS:
                        return pid
            except (json.JSONDecodeError, OSError):
                pass
        return "gemini"

    def _save_active(self):
        path = self._dir / ACTIVE_PROVIDER_FILE
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"active": self._active_id}, f, indent=2)
