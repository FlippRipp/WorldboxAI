import { useState, useEffect, useCallback, useRef } from 'react';
import { api } from '../../lib/api';
import { parseFallbackModels, toggleFallbackModel } from '../../lib/modelSearch';
import JevSettings from './JevSettings';
import ModelPicker, { ModelPickerModal } from './ModelPicker';
import OpenRouterProviderSelect from './OpenRouterProviderSelect';

const SELECT_CLASS = "w-full bg-gray-900 border border-gray-700 rounded px-3 py-2 text-gray-200 text-sm focus:border-purple-500 focus:outline-none";
const BTN_PRIMARY = "px-4 py-2 bg-purple-600 hover:bg-purple-500 rounded-lg text-sm font-medium transition-colors disabled:opacity-50";

function FieldInput({ fieldKey, fdef, value, onChange, disabled }) {
  const label = fdef?.label || fieldKey;
  const desc = fdef?.description || '';

  if (fdef?.type === 'slider') {
    return (
      <div>
        <div className="flex justify-between text-sm">
          <span className="text-gray-300">{label}</span>
          <span className="text-purple-400 font-mono">{value ?? fdef.default}</span>
        </div>
        {desc && <p className="text-xs text-gray-500">{desc}</p>}
        <input
          type="range"
          min={fdef.min ?? 0}
          max={fdef.max ?? 100}
          step={fdef.step ?? 1}
          value={value ?? fdef.default ?? 0}
          onChange={(e) => onChange(fieldKey, Number(e.target.value))}
          disabled={disabled}
          className="w-full accent-purple-500"
        />
      </div>
    );
  }

  if (fdef?.type === 'toggle') {
    return (
      <div className="flex items-center justify-between">
        <div>
          <span className="text-sm text-gray-300">{label}</span>
          {desc && <p className="text-xs text-gray-500">{desc}</p>}
        </div>
        <button
          onClick={() => onChange(fieldKey, !value)}
          disabled={disabled}
          className={`w-10 h-5 rounded-full transition-colors ${value ? 'bg-purple-500' : 'bg-gray-600'} ${disabled ? 'opacity-40 cursor-not-allowed' : ''}`}
        >
          <div className={`w-4 h-4 bg-white rounded-full transition-transform ${value ? 'translate-x-5' : 'translate-x-0.5'}`} />
        </button>
      </div>
    );
  }

  if (fdef?.type === 'select') {
    const options = fdef.options || [];
    return (
      <div>
        <label className="text-sm text-gray-300">{label}</label>
        {desc && <p className="text-xs text-gray-500 mb-1">{desc}</p>}
        <select
          aria-label={label}
          value={value ?? fdef.default ?? ''}
          onChange={(e) => onChange(fieldKey, e.target.value)}
          disabled={disabled}
          className={SELECT_CLASS}
        >
          {options.map((opt) => {
            const optValue = typeof opt === 'object' ? opt.value : opt;
            const optLabel = typeof opt === 'object' ? (opt.label ?? optValue) : opt;
            return (
              <option key={optValue} value={optValue}>
                {optLabel}
              </option>
            );
          })}
        </select>
      </div>
    );
  }

  return (
    <div>
      <label className="text-sm text-gray-300">{label}</label>
      {desc && <p className="text-xs text-gray-500 mb-1">{desc}</p>}
      <input
        type={fdef?.type === 'secret' ? 'password' : 'text'}
        value={value || ''}
        onChange={(e) => onChange(fieldKey, e.target.value)}
        disabled={disabled}
        placeholder={fdef?.required ? 'Required' : 'Optional'}
        className={SELECT_CLASS}
      />
    </div>
  );
}

function ConfirmationDialog({ message, onConfirm, onCancel }) {
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60" role="dialog" aria-modal="true">
      <div className="bg-gray-800 rounded-xl p-6 max-w-sm w-full mx-4 shadow-2xl">
        <p className="text-gray-200 mb-6">{message}</p>
        <div className="flex justify-end gap-3">
          <button onClick={onCancel} className="px-4 py-2 text-sm rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors">Cancel</button>
          <button onClick={onConfirm} className="px-4 py-2 text-sm rounded-lg bg-purple-600 hover:bg-purple-500 text-white transition-colors">Confirm</button>
        </div>
      </div>
    </div>
  );
}

const MODEL_SLOTS = [
  { key: 'storyteller_model', label: 'Storyteller Model', providerSuffix: 'storyteller_provider', fallback: false },
  { key: 'storyteller_fallback_models', label: 'Fallback Models', providerSuffix: 'fallback_provider', fallback: true },
  { key: 'reader_model', label: 'Reader Model', providerSuffix: 'reader_provider', fallback: false },
  { key: 'embedding_model', label: 'Embedding Model', providerSuffix: 'embedding_provider', fallback: false, embedding: true },
  { key: 'module_fast_model', label: 'Module Fast Model', providerSuffix: 'fast_provider', fallback: false },
];

const ROUTER_PROVIDERS = new Set(['openrouter', 'nanogpt']);

const REASONING_KEYS = [
  'storyteller_reasoning_effort',
  'reader_reasoning_effort',
  'module_fast_reasoning_effort',
];

const LLM_KEYS = ['temperature', 'top_p', 'max_output_tokens', 'retry_attempts', 'retry_delay_seconds'];

export default function ModelSettings({ onBack, embedded = false }) {
  const [providers, setProviders] = useState([]);
  const [activeId, setActiveId] = useState('');
  const [selectedId, setSelectedId] = useState('');
  const [config, setConfig] = useState({});
  const [saving, setSaving] = useState(false);
  const [testResult, setTestResult] = useState(null);
  const [models, setModels] = useState([]);
  const [loadingModels, setLoadingModels] = useState(false);
  const [showConfirmProvider, setShowConfirmProvider] = useState(null);
  const [keyLocked, setKeyLocked] = useState(false);
  const [keyValue, setKeyValue] = useState('');
  const [connecting, setConnecting] = useState(false);
  const [strictPostProcessing, setStrictPostProcessing] = useState(false);
  const [strictSaving, setStrictSaving] = useState(false);
  const [foldUserInput, setFoldUserInput] = useState(false);
  const [foldSaving, setFoldSaving] = useState(false);
  const [cacheDynamicBottom, setCacheDynamicBottom] = useState(false);
  const [cacheDynamicSaving, setCacheDynamicSaving] = useState(false);
  const [switchedPresetNotice, setSwitchedPresetNotice] = useState(null);
  const [fallbackPickerOpen, setFallbackPickerOpen] = useState(false);
  const endpointRequests = useRef(new Map());

  const fetchUpstreamProviders = useCallback((model, refresh = false) => {
    const cache = endpointRequests.current;
    const cacheKey = `${selectedId}:${model}`;
    if (!refresh && cache.has(cacheKey)) return cache.get(cacheKey);
    const request = api.fetchProviderEndpoints(selectedId, model).then((result) => {
      if (result.error) throw new Error(result.error);
      return result.providers || [];
    }).catch((error) => {
      if (cache.get(cacheKey) === request) cache.delete(cacheKey);
      throw error;
    });
    cache.set(cacheKey, request);
    return request;
  }, [selectedId]);

  const loadProviders = useCallback(async () => {
    try {
      const data = await api.getProviders();
      setProviders(data.providers || []);
      const active = await api.getActiveProvider();
      setActiveId(active.active);
      const sid = active.active;
      setSelectedId(sid);
      setConfig(active.config || {});
      if (active.config?.api_key) {
        setKeyLocked(true);
        setKeyValue(active.config.api_key);
      }
    } catch (e) {
      console.error('Failed to load providers:', e);
    }
  }, []);

  useEffect(() => { loadProviders(); }, [loadProviders]);

  const loadPromptSettings = useCallback(async () => {
    try {
      const data = await api.getSettings('global');
      for (const items of Object.values(data?.settings || {})) {
        for (const s of items || []) {
          if (s.key === 'prompt.strict_post_processing') {
            setStrictPostProcessing(Boolean(s.value ?? s.default));
          } else if (s.key === 'prompt.fold_user_input_into_assistant') {
            setFoldUserInput(Boolean(s.value ?? s.default));
          } else if (s.key === 'prompt.cache_dynamic_state_bottom') {
            setCacheDynamicBottom(Boolean(s.value ?? s.default));
          }
        }
      }
    } catch { /* ignore */ }
  }, []);

  useEffect(() => { loadPromptSettings(); }, [loadPromptSettings]);

  const handleToggleStrictPostProcessing = useCallback(async (_key, nextVal) => {
    setStrictPostProcessing((prev) => {
      setStrictSaving(true);
      api.updateSettings({ 'prompt.strict_post_processing': nextVal }, 'global')
        .catch((e) => {
          console.error('Failed to update Strict Prompt Post-Processing:', e);
          setStrictPostProcessing(prev);
        })
        .finally(() => setStrictSaving(false));
      return nextVal;
    });
  }, []);

  const handleToggleFoldUserInput = useCallback(async (_key, nextVal) => {
    setFoldUserInput((prev) => {
      setFoldSaving(true);
      api.updateSettings({ 'prompt.fold_user_input_into_assistant': nextVal }, 'global')
        .catch((e) => {
          console.error('Failed to update Append User Message to Last Output:', e);
          setFoldUserInput(prev);
        })
        .finally(() => setFoldSaving(false));
      return nextVal;
    });
  }, []);

  const handleToggleCacheDynamicBottom = useCallback(async (_key, nextVal) => {
    setCacheDynamicBottom((prev) => {
      setCacheDynamicSaving(true);
      api.updateSettings({ 'prompt.cache_dynamic_state_bottom': nextVal }, 'global')
        .catch((e) => {
          console.error('Failed to update Dynamic State at Bottom:', e);
          setCacheDynamicBottom(prev);
        })
        .finally(() => setCacheDynamicSaving(false));
      return nextVal;
    });
  }, []);

  const fetchModelsFor = useCallback(async (pid) => {
    setLoadingModels(true);
    try {
      const result = await api.fetchProviderModels(pid);
      setModels(result.models || []);
    } catch (e) {
      console.error('Failed to fetch models:', e);
      setModels([]);
    } finally {
      setLoadingModels(false);
    }
  }, []);

  useEffect(() => {
    if (selectedId && keyLocked) {
      fetchModelsFor(selectedId);
    }
  }, [selectedId, keyLocked, fetchModelsFor]);

  const handleSelectProvider = useCallback(async (pid) => {
    setSelectedId(pid);
    setTestResult(null);
    setModels([]);
    setKeyLocked(false);
    setKeyValue('');
    try {
      const data = await api.getProviderConfig(pid);
      setConfig(data.config || {});
      if (data.config?.api_key) {
        setKeyLocked(true);
        setKeyValue(data.config.api_key);
      }
    } catch (e) {
      console.error('Failed to load provider config:', e);
    }
  }, []);

  const handleConnect = useCallback(async () => {
    if (!selectedId || !keyValue) return;
    setConnecting(true);
    setTestResult(null);
    const newConfig = { ...config, api_key: keyValue };
    try {
      await api.updateProviderConfig(selectedId, { api_key: keyValue });
      const result = await api.testProvider(selectedId);
      if (result.success) {
        endpointRequests.current.clear();
        setConfig(newConfig);
        setKeyLocked(true);
        setTestResult(result);
        await fetchModelsFor(selectedId);
      } else {
        setTestResult(result);
      }
    } catch (e) {
      setTestResult({ success: false, error: e.message });
    }
    setConnecting(false);
  }, [selectedId, keyValue, config, fetchModelsFor]);

  const handleClear = useCallback(async () => {
    if (!selectedId) return;
    try {
      await api.updateProviderConfig(selectedId, { api_key: '' });
    } catch (e) {
      console.error('Failed to clear key:', e);
    }
    setConfig(prev => ({ ...prev, api_key: '' }));
    setKeyLocked(false);
    setKeyValue('');
    setModels([]);
    setTestResult(null);
  }, [selectedId]);

  const handlePresetSwitchNotice = useCallback(async (switched) => {
    if (!switched?.name) return;
    setSwitchedPresetNotice(switched);
    await loadPromptSettings();
  }, [loadPromptSettings]);

  const handleSave = useCallback(async () => {
    if (!selectedId) return;
    setSaving(true);
    try {
      const data = await api.updateProviderConfig(selectedId, config);
      if (data?.switched_prompt_preset) {
        await handlePresetSwitchNotice(data.switched_prompt_preset);
      }
    } catch (e) {
      console.error('Failed to save config:', e);
    }
    setSaving(false);
  }, [selectedId, config, handlePresetSwitchNotice]);

  const handleFieldChange = useCallback((key, value) => {
    setConfig((prev) => ({ ...prev, [key]: value }));
  }, []);

  const handleToggleFallbackModel = useCallback((key, modelId) => {
    setConfig((prev) => ({
      ...prev,
      [key]: toggleFallbackModel(prev[key] || '', modelId),
    }));
  }, []);

  const handleOrProviderChange = useCallback((orProviderKey, provider) => {
    setConfig((prev) => ({
      ...prev,
      [orProviderKey]: provider,
    }));
  }, []);

  const handleSetActive = useCallback((pid) => {
    setShowConfirmProvider(pid);
  }, []);

  const confirmSetActive = useCallback(async () => {
    const pid = showConfirmProvider;
    setShowConfirmProvider(null);
    try {
      const data = await api.setActiveProvider(pid);
      setActiveId(data.active);
      setConfig(data.config || {});
      if (data.config?.api_key) {
        setKeyLocked(true);
        setKeyValue(data.config.api_key);
      } else {
        setKeyLocked(false);
        setKeyValue('');
      }
      if (data?.switched_prompt_preset) {
        await handlePresetSwitchNotice(data.switched_prompt_preset);
      }
    } catch (e) {
      console.error('Failed to set active provider:', e);
    }
  }, [showConfirmProvider, handlePresetSwitchNotice]);

  const handleApplyPreset = useCallback(async (presetLabel) => {
    if (!selectedId) return;
    setSaving(true);
    try {
      const data = await api.applyProviderPreset(selectedId, presetLabel);
      setConfig(data.config || {});
      if (data?.switched_prompt_preset) {
        await handlePresetSwitchNotice(data.switched_prompt_preset);
      }
      if (selectedId === activeId) {
        const activeData = await api.setActiveProvider(selectedId);
        if (activeData?.switched_prompt_preset) {
          await handlePresetSwitchNotice(activeData.switched_prompt_preset);
        }
      }
    } catch (e) {
      console.error('Failed to apply preset:', e);
    }
    setSaving(false);
  }, [selectedId, activeId, handlePresetSwitchNotice]);

  const pdef = providers.find(p => p.id === selectedId) || {};
  const fields = pdef.fields || {};
  const presets = pdef.presets || [];
  const supportsUpstreamRouting = ROUTER_PROVIDERS.has(selectedId);
  const routerLabel = pdef.label || (selectedId === 'nanogpt' ? 'NanoGPT' : 'OpenRouter');

  const getModelsForSlot = useCallback((slot) => {
    if (slot.embedding) {
      return models.filter(m => m.is_embedding);
    }
    return models;
  }, [models]);

  return (
    <div className={embedded ? '' : 'min-h-screen bg-gradient-to-br from-gray-950 via-gray-900 to-gray-950'}>
      <div className={embedded ? '' : 'max-w-3xl mx-auto p-6'}>
        {!embedded && (
          <button onClick={onBack} className="flex items-center gap-2 text-gray-400 hover:text-gray-200 transition-colors mb-4">
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 19l-7-7 7-7" />
            </svg>
            Back to Menu
          </button>
        )}

        {!embedded && <h2 className="text-2xl font-bold text-gray-100 mb-6">Model Settings</h2>}

        <JevSettings activeProvider={activeId} />

        {switchedPresetNotice && (
          <div
            role="status"
            className="mb-4 px-4 py-2.5 rounded-lg bg-purple-950/60 border border-purple-700/60 text-purple-200 text-sm flex items-center justify-between gap-3"
          >
            <span>
              Prompt preset switched to <strong className="text-white">{switchedPresetNotice.name}</strong> for this storyteller model.
            </span>
            <button
              onClick={() => setSwitchedPresetNotice(null)}
              className="text-purple-300 hover:text-white text-xs px-2 py-1 rounded hover:bg-purple-800/50 transition-colors shrink-0"
              aria-label="Dismiss prompt preset switch notice"
            >
              ✕
            </button>
          </div>
        )}

        {/* Prompt Compatibility & Caching (applies globally across providers) */}
        <div className="mb-6 p-4 rounded-xl bg-gray-800/50 border border-gray-700 space-y-3">
          <h3 className="text-sm font-semibold text-gray-200">Prompt Compatibility &amp; Caching</h3>
          <FieldInput
            fieldKey="strict_post_processing"
            fdef={{
              type: 'toggle',
              label: 'Strict Prompt Post-Processing',
              description: 'Normalize compiled prompts for strict models (Gemini Argon, Claude Opus 5.5): merge top system blocks, convert inline/trailing system directives to user, skip assistant prefills, merge consecutive same-role turns, and guarantee the final message is user.',
            }}
            value={strictPostProcessing}
            onChange={handleToggleStrictPostProcessing}
            disabled={strictSaving}
          />
          <FieldInput
            fieldKey="fold_user_input_into_assistant"
            fdef={{
              type: 'toggle',
              label: 'Append User Message to Last Output',
              description: 'For models with over-eager user-message filters: append the latest user message (labeled as a user message) to the end of the previous assistant output and send a neutral continuation cue as the final user turn. Leaves saved chat history untouched.',
            }}
            value={foldUserInput}
            onChange={handleToggleFoldUserInput}
            disabled={foldSaving}
          />
          <div className="pt-3 border-t border-gray-700/60">
            <FieldInput
              fieldKey="cache_dynamic_state_bottom"
              fdef={{
                type: 'toggle',
                label: 'Dynamic State at Bottom (Beta)',
                description: 'Improve prompt caching by moving per-turn dynamic state (Engine Context, RAG memories, time, inventory, RPG sheet) below chat history at depth 0 so the static system prompt and growing transcript stay identical across turns.',
              }}
              value={cacheDynamicBottom}
              onChange={handleToggleCacheDynamicBottom}
              disabled={cacheDynamicSaving}
            />
          </div>
        </div>

        {/* Provider dropdown */}
        <div className="mb-6">
          <label className="text-sm text-gray-300 mb-2 block">Provider</label>
          <select
            value={selectedId}
            onChange={(e) => handleSelectProvider(e.target.value)}
            className={SELECT_CLASS}
          >
            <option value="" disabled>Select a provider...</option>
            {providers.map((p) => (
              <option key={p.id} value={p.id}>
                {p.label}{p.active ? ' (active)' : ''}
              </option>
            ))}
          </select>
        </div>

        {selectedId && (
          <div className="space-y-6">
            {/* Active indicator */}
            {activeId === selectedId ? (
              <div className="px-4 py-2 bg-green-900/30 border border-green-700/50 rounded-lg text-green-400 text-sm">
                This is your active provider for text generation and embeddings.
              </div>
            ) : (
              <button
                onClick={() => handleSetActive(selectedId)}
                className="w-full px-4 py-2 bg-purple-700 hover:bg-purple-600 rounded-lg text-sm font-medium transition-colors"
              >
                Set as Active Provider
              </button>
            )}

            {/* Presets */}
            {presets.length > 0 && (
              <div className="p-4 bg-gray-800/60 rounded-lg">
                <h3 className="text-sm font-semibold text-gray-300 mb-3">Presets</h3>
                <div className="flex gap-2 flex-wrap">
                  {presets.map((preset) => (
                    <button
                      key={preset.label}
                      onClick={() => handleApplyPreset(preset.label)}
                      disabled={saving}
                      className="px-3 py-1.5 text-xs bg-gray-700 hover:bg-gray-600 rounded-lg text-gray-200 transition-colors disabled:opacity-50"
                    >
                      {preset.label}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* API Key */}
            {fields.api_key && (
              <div className="p-4 bg-gray-800/60 rounded-lg space-y-3">
                <h3 className="text-sm font-semibold text-gray-300">API Key</h3>
                <div className="flex gap-2">
                  <input
                    type="password"
                    value={keyLocked ? '••••••••' : keyValue}
                    onChange={(e) => setKeyValue(e.target.value)}
                    disabled={keyLocked}
                    placeholder={fields.api_key?.required ? 'Required' : 'Optional'}
                    className={`flex-1 ${SELECT_CLASS} ${keyLocked ? 'opacity-50 cursor-not-allowed' : ''}`}
                  />
                  {keyLocked ? (
                    <button
                      onClick={handleClear}
                      className="px-4 py-2 bg-red-700 hover:bg-red-600 rounded-lg text-sm text-white transition-colors"
                    >
                      Clear
                    </button>
                  ) : (
                    <button
                      onClick={handleConnect}
                      disabled={connecting || !keyValue}
                      className="px-4 py-2 bg-purple-600 hover:bg-purple-500 rounded-lg text-sm font-medium text-white transition-colors disabled:opacity-50"
                    >
                      {connecting ? 'Connecting...' : 'Connect'}
                    </button>
                  )}
                </div>
                {testResult && (
                  <div className={`p-3 rounded-lg text-sm ${testResult.success ? 'bg-green-900/30 border border-green-700/50 text-green-400' : 'bg-red-900/30 border border-red-700/50 text-red-400'}`}>
                    {testResult.success
                      ? `Connection successful with ${testResult.model}`
                      : `Connection failed: ${testResult.error}`}
                  </div>
                )}
              </div>
            )}

            {/* Models */}
            {keyLocked && (
              <div className="p-4 bg-gray-800/60 rounded-lg space-y-4">
                <div className="flex items-center justify-between">
                  <h3 className="text-sm font-semibold text-gray-300">Models</h3>
                  {loadingModels && (
                    <span className="text-xs text-gray-500">Fetching models...</span>
                  )}
                </div>
                {MODEL_SLOTS.map((slot) => {
                  const fdef = fields[slot.key];
                  if (!fdef) return null;
                  const slotModels = getModelsForSlot(slot);
                  const curVal = config[slot.key] || '';
                  const slotProviderKey = `${selectedId}_${slot.providerSuffix}`;
                  if (slot.fallback) {
                    return (
                      <div key={slot.key}>
                        <label className="text-sm text-gray-300">{slot.label}</label>
                        {fdef.description && <p className="text-xs text-gray-500 mb-1">{fdef.description}</p>}
                        {supportsUpstreamRouting && (
                          <OpenRouterProviderSelect
                            label={`${slot.label} provider`}
                            modelValue={curVal}
                            fallback
                            routerLabel={routerLabel}
                            value={config[slotProviderKey] || ''}
                            onChange={(provider) => handleOrProviderChange(slotProviderKey, provider)}
                            fetchProviders={fetchUpstreamProviders}
                            className="mb-2"
                          />
                        )}
                        <div className="flex gap-2">
                          <input
                            type="text"
                            aria-label={slot.label}
                            value={curVal}
                            onChange={(e) => handleFieldChange(slot.key, e.target.value)}
                            className={`flex-1 min-w-0 ${SELECT_CLASS} font-mono`}
                            placeholder="model1, model2, ..."
                          />
                          <button
                            type="button"
                            onClick={() => setFallbackPickerOpen(true)}
                            aria-label={`Search and pick ${slot.label}`}
                            className="shrink-0 min-h-[38px] px-3 py-2 bg-gray-700 hover:bg-gray-600 rounded text-xs font-medium text-gray-100 transition-colors flex items-center gap-1.5"
                          >
                            <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M21 21l-4.35-4.35m0 0A7.5 7.5 0 105.25 5.25a7.5 7.5 0 0011.4 11.4z" />
                            </svg>
                            <span>Pick</span>
                          </button>
                        </div>
                        <ModelPickerModal
                          open={fallbackPickerOpen}
                          onClose={() => setFallbackPickerOpen(false)}
                          title={slot.label}
                          models={slotModels}
                          selectedIds={parseFallbackModels(curVal)}
                          onSelect={(modelId) => handleToggleFallbackModel(slot.key, modelId)}
                          loading={loadingModels}
                          multi
                        />
                      </div>
                    );
                  }
                  return (
                    <div key={slot.key}>
                      <label className="text-sm text-gray-300">{slot.label}</label>
                      {fdef.description && <p className="text-xs text-gray-500 mb-1">{fdef.description}</p>}
                      <div className="flex flex-col sm:flex-row items-start gap-2">
                        <ModelPicker
                          label={slot.label}
                          models={slotModels}
                          value={curVal}
                          loading={loadingModels}
                          onChange={(nextVal) => handleFieldChange(slot.key, nextVal)}
                          className="w-full sm:flex-1 min-w-0"
                        />
                        {supportsUpstreamRouting && (
                          <OpenRouterProviderSelect
                            label={`${slot.label} provider`}
                            modelValue={curVal}
                            routerLabel={routerLabel}
                            value={config[slotProviderKey] || ''}
                            onChange={(provider) => handleOrProviderChange(slotProviderKey, provider)}
                            fetchProviders={fetchUpstreamProviders}
                            className="w-full sm:flex-1 min-w-0"
                          />
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {/* Web Search — every provider shows the toggle; providers
                without a search integration show it disabled. */}
            <div className="p-4 bg-gray-800/60 rounded-lg space-y-3">
              <h3 className="text-sm font-semibold text-gray-300">Web Search</h3>
              {pdef.supports_search ? (
                <FieldInput
                  fieldKey="search_enabled"
                  fdef={fields.search_enabled}
                  value={config.search_enabled ?? fields.search_enabled?.default ?? true}
                  onChange={handleFieldChange}
                  disabled={false}
                />
              ) : (
                <FieldInput
                  fieldKey="search_enabled"
                  fdef={{ type: 'toggle', label: 'Agent Web Search', description: 'Not supported by this provider.' }}
                  value={false}
                  onChange={() => {}}
                  disabled={true}
                />
              )}
            </div>

            {/* Thought Levels (per-slot reasoning effort) */}
            {REASONING_KEYS.some((key) => fields[key]) && (
              <div className="p-4 bg-gray-800/60 rounded-lg space-y-4">
                <div>
                  <h3 className="text-sm font-semibold text-gray-300">Thought Levels</h3>
                  <p className="text-xs text-gray-500 mt-0.5">
                    Control thinking depth independently for each model slot. Models that require thinking ignore None (Off) or keep their minimum level.
                  </p>
                </div>
                {REASONING_KEYS.map((key) => {
                  const fdef = fields[key];
                  if (!fdef) return null;
                  return (
                    <FieldInput
                      key={key}
                      fieldKey={key}
                      fdef={fdef}
                      value={config[key]}
                      onChange={handleFieldChange}
                      disabled={false}
                    />
                  );
                })}
              </div>
            )}

            {/* LLM Options */}
            <div className="p-4 bg-gray-800/60 rounded-lg space-y-4">
              <h3 className="text-sm font-semibold text-gray-300">LLM Options</h3>
              {LLM_KEYS.map((key) => {
                const fdef = fields[key];
                if (!fdef) return null;
                return (
                  <FieldInput
                    key={key}
                    fieldKey={key}
                    fdef={fdef}
                    value={config[key]}
                    onChange={handleFieldChange}
                    disabled={false}
                  />
                );
              })}
            </div>

            {/* Actions */}
            <div className="flex gap-3">
              <button
                onClick={handleSave}
                disabled={saving}
                className={`flex-1 ${BTN_PRIMARY}`}
              >
                {saving ? 'Saving...' : 'Save Changes'}
              </button>
            </div>
          </div>
        )}
      </div>

      {showConfirmProvider && (
        <ConfirmationDialog
          message={`Switch active provider to ${providers.find(p => p.id === showConfirmProvider)?.label || showConfirmProvider}? All AI calls will use the new provider's models.`}
          onConfirm={confirmSetActive}
          onCancel={() => setShowConfirmProvider(null)}
        />
      )}
    </div>
  );
}
