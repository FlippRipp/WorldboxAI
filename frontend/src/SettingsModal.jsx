import React, { useState, useEffect, useRef, useCallback } from 'react';
import { api } from './lib/api';
import { PERSPECTIVE_OPTIONS, TENSE_OPTIONS, labelForPerspective, labelForTense } from './lib/constants';
import { useBackTrap } from './hooks/useBackNavigation';
import ModuleSettingsModal from './components/ModuleSettingsModal';

const PROVIDER_PRESETS = {
  gemini: {
    label: 'Google Gemini',
    models: {
      'llm.storyteller_model': 'gemini/gemini-2.5-flash',
      'llm.reader_model': 'gemini/gemini-2.5-flash',
      'llm.embedding_model': 'gemini/gemini-embedding-2',
      'llm.module_fast_model': 'gemini/gemini-2.5-flash',
    }
  },
  openrouter: {
    label: 'OpenRouter',
    models: {
      'llm.storyteller_model': 'openrouter/anthropic/claude-sonnet-4-20250514',
      'llm.reader_model': 'openrouter/meta-llama/llama-4-maverick',
      'llm.embedding_model': 'openrouter/google/gemini-embedding-2',
      'llm.module_fast_model': 'openrouter/meta-llama/llama-4-maverick',
    }
  },
  nanogpt: {
    label: 'NanoGPT',
    models: {
      'llm.storyteller_model': 'nano-gpt/google/gemini-4-argon',
      'llm.reader_model': 'nano-gpt/google/gemini-4-argon',
      'llm.embedding_model': 'nano-gpt/text-embedding-3-small',
      'llm.module_fast_model': 'nano-gpt/google/gemini-4-argon',
    }
  },
  openai: {
    label: 'OpenAI',
    models: {
      'llm.storyteller_model': 'openai/gpt-4o',
      'llm.reader_model': 'openai/gpt-4o-mini',
      'llm.embedding_model': 'openai/text-embedding-3-small',
      'llm.module_fast_model': 'openai/gpt-4o-mini',
    }
  },
  anthropic: {
    label: 'Anthropic Claude',
    models: {
      'llm.storyteller_model': 'anthropic/claude-sonnet-4-20250514',
      'llm.reader_model': 'anthropic/claude-haiku',
      'llm.embedding_model': '',
      'llm.module_fast_model': 'anthropic/claude-haiku',
    }
  },
};

const TYPE_COMPONENTS = {
  slider: ({ descriptor, value, onChange }) => (
    <div className="flex flex-col gap-1">
      <label className="text-sm font-medium text-gray-300 flex justify-between">
        <span>{descriptor.label}</span>
        <span className="text-purple-400 font-mono">{value}</span>
      </label>
      <input
        type="range"
        min={descriptor.min}
        max={descriptor.max}
        value={value}
        onChange={(e) => onChange(parseInt(e.target.value))}
        className="w-full accent-purple-500"
        aria-label={descriptor.label}
      />
      {descriptor.description && (
        <p className="text-xs text-gray-500">{descriptor.description}</p>
      )}
    </div>
  ),
  toggle: ({ descriptor, value, onChange }) => (
    <div className="flex items-center justify-between">
      <div className="flex flex-col">
        <span className="text-sm font-medium text-gray-300">{descriptor.label}</span>
        {descriptor.description && (
          <span className="text-xs text-gray-500">{descriptor.description}</span>
        )}
      </div>
      <label className="relative inline-flex items-center cursor-pointer flex-shrink-0">
        <input
          type="checkbox"
          checked={value}
          onChange={(e) => onChange(e.target.checked)}
          className="sr-only peer"
          aria-label={descriptor.label}
        />
        <div className="w-11 h-6 bg-gray-600 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-5 after:w-5 after:transition-all peer-checked:bg-purple-600" />
      </label>
    </div>
  ),
  select: ({ descriptor, value, onChange }) => (
    <div className="flex flex-col gap-1">
      <label className="text-sm font-medium text-gray-300">{descriptor.label}</label>
      <select
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="bg-gray-700 border border-gray-600 rounded px-3 py-1.5 text-gray-200 text-sm"
        aria-label={descriptor.label}
      >
        {(descriptor.options || []).map((opt) => {
          const v = typeof opt === 'object' ? opt.value : opt;
          const l = typeof opt === 'object' ? (opt.label || v) : v;
          return <option key={v} value={v}>{l}</option>;
        })}
      </select>
      {descriptor.description && (
        <p className="text-xs text-gray-500">{descriptor.description}</p>
      )}
    </div>
  ),
  text: ({ descriptor, value, onChange }) => (
    <div className="flex flex-col gap-1">
      <label className="text-sm font-medium text-gray-300">{descriptor.label}</label>
      <input
        type="text"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="bg-gray-700 border border-gray-600 rounded px-3 py-1.5 text-gray-200 text-sm"
        aria-label={descriptor.label}
      />
      {descriptor.description && (
        <p className="text-xs text-gray-500">{descriptor.description}</p>
      )}
    </div>
  ),
  secret: ({ descriptor, value, onChange }) => (
    <div className="flex flex-col gap-1">
      <label className="text-sm font-medium text-gray-300">{descriptor.label}</label>
      <input
        type="password"
        value={value || ''}
        onChange={(e) => onChange(e.target.value)}
        placeholder={value === '••••••••' ? '••••••••' : 'Enter key...'}
        className="bg-gray-700 border border-gray-600 rounded px-3 py-1.5 text-gray-200 text-sm font-mono"
        aria-label={descriptor.label}
      />
      {descriptor.description && (
        <p className="text-xs text-gray-500">{descriptor.description}</p>
      )}
    </div>
  ),
};

function SettingControl({ descriptor, value, onChange, disabled = false }) {
  const Renderer = TYPE_COMPONENTS[descriptor.type];
  if (!Renderer) {
    return <div className="text-red-400 text-xs">Unknown type: {descriptor.type}</div>;
  }
  if (disabled) {
    // A disabled fieldset natively disables every form control inside it.
    return (
      <fieldset disabled className="opacity-40 cursor-not-allowed">
        <Renderer descriptor={descriptor} value={value} onChange={() => {}} />
      </fieldset>
    );
  }
  return <Renderer descriptor={descriptor} value={value} onChange={onChange} />;
}

export default function SettingsModal({ isOpen, onClose, modules, moduleConfigs, onSaveModuleConfigs, gameState, scope = 'story' }) {
  const [engineSettings, setEngineSettings] = useState({});
  const [engineValues, setEngineValues] = useState({});
  const [moduleValues, setModuleValues] = useState({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [saveError, setSaveError] = useState(null);
  const [advSettingsMod, setAdvSettingsMod] = useState(null);
  // Pending lock-toggle confirmation: {modId, modName, key, message} | null.
  const [confirmLock, setConfirmLock] = useState(null);

  useBackTrap(!!advSettingsMod, () => setAdvSettingsMod(null));
  useBackTrap(!!confirmLock, () => setConfirmLock(null));
  // Global cheat toggle; gates the unlock button on hardcore-locked module
  // settings. The server enforces the same gate, so this is purely cosmetic.
  const [cheatsEnabled, setCheatsEnabled] = useState(false);
  const [globalVoice, setGlobalVoice] = useState({ perspective: 'second_person', tense: 'present' });
  const [storyStyle, setStoryStyle] = useState(null);
  const [initialStoryStyle, setInitialStoryStyle] = useState(null);

  const isGlobal = scope === 'global';
  const activeSaveId = gameState?.active_save_id || null;

  useEffect(() => {
    if (!isOpen) return;
    setLoading(true);
    setError(null);
    setSaveError(null);

    api.getSettings('global').then(data => {
      for (const items of Object.values(data.settings || {})) {
        const hit = (items || []).find(s => s.key === 'cheats.enabled');
        if (hit) setCheatsEnabled(!!hit.value);
      }
      const stItems = data?.settings?.Storytelling || [];
      const p = stItems.find(s => s.key === 'narrative.perspective')?.value;
      const t = stItems.find(s => s.key === 'narrative.tense')?.value;
      setGlobalVoice({
        perspective: p || 'second_person',
        tense: t || 'present',
      });
    }).catch(() => {});

    if (!isGlobal && activeSaveId) {
      api.getStoryStyle(activeSaveId).then(data => {
        const st = data?.story_style || {};
        const clean = {
          themes: st.themes || '',
          tags: st.tags || '',
          pacing: st.pacing || '',
          perspective: st.perspective || '',
          tense: st.tense || '',
        };
        setStoryStyle(clean);
        setInitialStoryStyle(clean);
      }).catch(() => {
        setStoryStyle(null);
        setInitialStoryStyle(null);
      });
    } else {
      setStoryStyle(null);
      setInitialStoryStyle(null);
    }

    api.getSettings(scope).then(data => {
      setEngineSettings(data.settings || {});
      const values = {};
      Object.values(data.settings || {}).forEach(items => {
        items.forEach(s => { values[s.key] = s.value; });
      });
      setEngineValues(values);
      setLoading(false);
    }).catch(err => {
      console.error('Failed to load engine settings:', err);
      setError(err.message || 'Failed to load engine settings');
      setLoading(false);
    });

    if (isGlobal) return;

    const initialModule = {};
    modules.forEach(mod => {
      if (mod.settings_schema) {
        initialModule[mod.id] = {};
        Object.entries(mod.settings_schema).forEach(([key, schema]) => {
          initialModule[mod.id][key] = moduleConfigs?.[mod.id]?.[key] ?? schema.default;
        });
      }
    });
    setModuleValues(initialModule);
  }, [isOpen, scope, modules, moduleConfigs, activeSaveId]);

  const [autoSaveState, setAutoSaveState] = useState('idle'); // 'idle' | 'saving' | 'saved'
  const dirtyRef = useRef(false);
  const autoSaveTimerRef = useRef(null);
  const latestStateRef = useRef({});
  latestStateRef.current = {
    engineSettings,
    engineValues,
    moduleValues,
    storyStyle,
    initialStoryStyle,
    isGlobal,
    activeSaveId,
    scope,
    onSaveModuleConfigs,
  };

  const persistCurrent = useCallback(async (overrideModValues = null) => {
    const cur = latestStateRef.current;
    const modVals = overrideModValues ?? cur.moduleValues;
    const engineUpdates = {};
    Object.values(cur.engineSettings || {}).forEach(items => {
      items.forEach(s => {
        if (cur.engineValues[s.key] !== s.value) {
          engineUpdates[s.key] = cur.engineValues[s.key];
        }
      });
    });
    let wrote = false;
    if (Object.keys(engineUpdates).length > 0) {
      await api.updateSettings(engineUpdates, cur.scope);
      // Keep baseline in sync so subsequent auto-saves only send new diffs.
      setEngineSettings(prev => {
        const next = {};
        for (const [cat, items] of Object.entries(prev)) {
          next[cat] = items.map(s => (
            s.key in engineUpdates ? { ...s, value: engineUpdates[s.key] } : s
          ));
        }
        return next;
      });
      wrote = true;
    }
    if (
      !cur.isGlobal &&
      cur.activeSaveId &&
      cur.storyStyle &&
      cur.initialStoryStyle &&
      (cur.storyStyle.perspective !== cur.initialStoryStyle.perspective ||
        cur.storyStyle.tense !== cur.initialStoryStyle.tense)
    ) {
      await api.setStoryStyle(cur.activeSaveId, cur.storyStyle);
      setInitialStoryStyle(cur.storyStyle);
      wrote = true;
    }
    if (!cur.isGlobal && cur.onSaveModuleConfigs) {
      await cur.onSaveModuleConfigs(modVals);
      wrote = true;
    }
    dirtyRef.current = false;
    return wrote;
  }, []);

  const scheduleAutoSave = useCallback(() => {
    dirtyRef.current = true;
    setAutoSaveState('saving');
    if (autoSaveTimerRef.current) clearTimeout(autoSaveTimerRef.current);
    autoSaveTimerRef.current = setTimeout(async () => {
      autoSaveTimerRef.current = null;
      if (!dirtyRef.current) return;
      try {
        await persistCurrent();
        setSaveError(null);
        setAutoSaveState('saved');
      } catch (e) {
        setSaveError(e.message || 'Failed to save settings.');
        setAutoSaveState('idle');
      }
    }, 450);
  }, [persistCurrent]);

  // Flush pending edits immediately if the user switches away from the app.
  useEffect(() => {
    if (!isOpen) return undefined;
    const flushIfDirty = () => {
      if (!dirtyRef.current) return;
      if (autoSaveTimerRef.current) {
        clearTimeout(autoSaveTimerRef.current);
        autoSaveTimerRef.current = null;
      }
      persistCurrent().catch(() => {});
    };
    const onVis = () => {
      if (document.visibilityState === 'hidden') flushIfDirty();
    };
    document.addEventListener('visibilitychange', onVis);
    window.addEventListener('pagehide', flushIfDirty);
    return () => {
      document.removeEventListener('visibilitychange', onVis);
      window.removeEventListener('pagehide', flushIfDirty);
      if (autoSaveTimerRef.current) {
        clearTimeout(autoSaveTimerRef.current);
        autoSaveTimerRef.current = null;
      }
    };
  }, [isOpen, persistCurrent]);

  if (!isOpen) return null;

  const handleEngineChange = (key, value) => {
    setEngineValues(prev => ({ ...prev, [key]: value }));
    scheduleAutoSave();
  };

  const handleModuleChange = (modId, key, value) => {
    setModuleValues(prev => ({
      ...prev,
      [modId]: { ...prev[modId], [key]: value }
    }));
    scheduleAutoSave();
  };

  const saveAll = async (modValues) => {
    if (autoSaveTimerRef.current) {
      clearTimeout(autoSaveTimerRef.current);
      autoSaveTimerRef.current = null;
    }
    await persistCurrent(modValues);
  };

  const handleSave = async () => {
    setSaveError(null);
    try {
      await saveAll(moduleValues);
      onClose();
    } catch (e) {
      setSaveError(e.message || 'Failed to save settings.');
    }
  };

  // Confirming a lock toggle persists everything immediately — the lock
  // freezes the values the user is looking at, so they must be saved with
  // it, not left staged until Save & Close.
  const handleConfirmLock = async () => {
    const { modId, key } = confirmLock;
    const nextValues = {
      ...moduleValues,
      [modId]: { ...moduleValues[modId], [key]: true },
    };
    setConfirmLock(null);
    setSaveError(null);
    setModuleValues(nextValues);
    try {
      await saveAll(nextValues);
    } catch (e) {
      // Nothing was persisted; undo the flip so the section stays editable.
      setModuleValues(moduleValues);
      setSaveError(e.message || 'Failed to save settings.');
    }
  };

  const handleProviderChange = (newProvider) => {
    const preset = PROVIDER_PRESETS[newProvider];
    if (!preset) {
      handleEngineChange('llm.provider', newProvider);
      return;
    }
    const updates = { 'llm.provider': newProvider, ...preset.models };
    setEngineValues(prev => ({ ...prev, ...updates }));
    scheduleAutoSave();
  };

  const engineCategories = Object.entries(engineSettings);
  const hasEngineSettings = engineCategories.some(([, items]) => items.length > 0);
  const hasModuleSettings = modules.some(mod => Object.keys(mod.settings_schema || {}).length > 0);

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 sm:p-4" role="dialog" aria-modal="true">
      {/* Full-height sheet on phones, centered card on larger screens. */}
      <div className="bg-gray-800 w-full max-w-2xl sm:rounded-lg shadow-2xl border border-gray-700 flex flex-col h-dvh sm:h-auto sm:max-h-[85vh]">
        <div className="px-4 py-3 border-b border-gray-700 flex justify-between items-center bg-gray-900 sm:rounded-t-lg">
          <h2 className="text-xl font-bold text-gray-100">{isGlobal ? 'Model Settings' : 'Settings'}</h2>
          <button onClick={onClose} className="min-h-11 min-w-11 flex items-center justify-center text-gray-400 hover:text-white text-2xl leading-none" aria-label="Close settings">&times;</button>
        </div>

        <div className="flex-1 overflow-y-auto p-4 sm:p-6 space-y-6">
          {loading && (
            <div className="text-center text-gray-400 italic py-8 animate-pulse">Loading settings...</div>
          )}

          {!loading && error && (
            <div className="text-center text-red-400 italic py-4 bg-red-900/30 rounded border border-red-800">
              {error}
            </div>
          )}

          {!loading && !error && !isGlobal && storyStyle && (
            <div>
              <h3 className="text-sm uppercase tracking-wider text-gray-500 mb-4 font-semibold">Narrative Voice</h3>
              <div className="bg-gray-900/50 p-4 rounded border border-gray-700 space-y-4">
                <div className="flex flex-col gap-1">
                  <label className="text-sm font-medium text-gray-300">Perspective</label>
                  <select
                    value={storyStyle.perspective || ''}
                    onChange={(e) => { setStoryStyle((prev) => ({ ...prev, perspective: e.target.value })); scheduleAutoSave(); }}
                    aria-label="Story perspective"
                    className="bg-gray-700 border border-gray-600 rounded px-3 py-1.5 text-gray-200 text-sm"
                  >
                    <option value="">Default ({labelForPerspective(globalVoice.perspective)})</option>
                    {PERSPECTIVE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                </div>
                <div className="flex flex-col gap-1">
                  <label className="text-sm font-medium text-gray-300">Tense</label>
                  <select
                    value={storyStyle.tense || ''}
                    onChange={(e) => { setStoryStyle((prev) => ({ ...prev, tense: e.target.value })); scheduleAutoSave(); }}
                    aria-label="Story tense"
                    className="bg-gray-700 border border-gray-600 rounded px-3 py-1.5 text-gray-200 text-sm"
                  >
                    <option value="">Default ({labelForTense(globalVoice.tense)})</option>
                    {TENSE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                </div>
              </div>
            </div>
          )}

          {!loading && !error && hasEngineSettings && (
            <div>
              <h3 className="text-sm uppercase tracking-wider text-gray-500 mb-4 font-semibold">Engine Settings</h3>
              <div className="space-y-6">
                {engineCategories.map(([category, items]) => (
                  <div key={category} className="bg-gray-900/50 p-4 rounded border border-gray-700">
                    <h4 className="text-lg font-semibold text-purple-400 mb-4">{category}</h4>
                    <div className="space-y-4">
                      {items.map(descriptor => (
                        <SettingControl
                          key={descriptor.key}
                          descriptor={descriptor}
                          value={engineValues[descriptor.key] ?? descriptor.default}
                          onChange={(v) => handleEngineChange(descriptor.key, v)}
                        />
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {hasEngineSettings && hasModuleSettings && <hr className="border-gray-700" />}

          {hasModuleSettings && (
            <div>
              <h3 className="text-sm uppercase tracking-wider text-gray-500 mb-4 font-semibold">Module Settings</h3>
              <div className="space-y-6">
                {modules.map(mod => {
                  const schemaKeys = Object.keys(mod.settings_schema || {});
                  if (schemaKeys.length === 0) return null;
                  // A toggle flagged locks_module_settings (e.g. the RPG
                  // module's Hardcore Mode) freezes the whole section once
                  // on: every control greys out, including the toggle
                  // itself, so the lock is one-way from the settings UI.
                  const lockKey = schemaKeys.find(k => mod.settings_schema[k]?.locks_module_settings);
                  const locked = !!(lockKey && (moduleValues[mod.id]?.[lockKey] ?? mod.settings_schema[lockKey].default));
                  return (
                    <div key={mod.id} className="bg-gray-900/50 p-4 rounded border border-gray-700">
                      <h4 className="text-lg font-semibold text-green-400 mb-4">{mod.name}</h4>
                      <div className="space-y-4">
                        {Object.entries(mod.settings_schema).map(([key, schema]) => (
                          <SettingControl
                            key={key}
                            descriptor={{
                              key: `${mod.id}.${key}`,
                              type: schema.type,
                              label: schema.label || key.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase()),
                              min: schema.min,
                              max: schema.max,
                              default: schema.default,
                              options: schema.options,
                              description: schema.description,
                            }}
                            value={moduleValues[mod.id]?.[key] ?? schema.default}
                            disabled={locked}
                            onChange={(v) => {
                              if (key === lockKey && v === true) {
                                setConfirmLock({
                                  modId: mod.id,
                                  modName: mod.name,
                                  key,
                                  label: schema.label || key,
                                  message: schema.confirm || `${mod.name} settings will be saved and permanently locked at their current values. This cannot be undone.`,
                                });
                                return;
                              }
                              handleModuleChange(mod.id, key, v);
                            }}
                          />
                        ))}
                      </div>
                      <div className="mt-3 flex items-center gap-4">
                        <button
                          onClick={() => setAdvSettingsMod(mod)}
                          disabled={locked}
                          className="text-xs text-purple-400 hover:text-purple-300 hover:underline disabled:opacity-40 disabled:cursor-not-allowed disabled:no-underline"
                        >
                          Configure Advanced Settings
                        </button>
                        {locked && cheatsEnabled && (
                          <button
                            onClick={() => handleModuleChange(mod.id, lockKey, false)}
                            className="text-xs text-amber-400 hover:text-amber-300 hover:underline"
                            title="Cheat — unlock these settings"
                          >
                            {'🔓'} Unlock settings (cheat)
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {!loading && !error && !hasEngineSettings && !hasModuleSettings && !storyStyle && (
            <div className="text-center text-gray-500 italic py-8">No configurable settings available.</div>
          )}
        </div>

        <div className="p-4 pb-[max(1rem,env(safe-area-inset-bottom))] border-t border-gray-700 bg-gray-900 sm:rounded-b-lg flex items-center justify-end gap-4">
          {saveError ? (
            <div className="text-xs text-red-400 flex-1">{saveError}</div>
          ) : (
            <div className="text-xs text-gray-500 flex-1">
              {autoSaveState === 'saving' ? 'Saving…' : autoSaveState === 'saved' ? 'Changes saved automatically' : ''}
            </div>
          )}
          <button
            onClick={handleSave}
            className="min-h-11 px-4 py-2 bg-purple-600 hover:bg-purple-500 text-white rounded font-medium transition-colors"
          >
            Save & Close
          </button>
        </div>
      </div>

      <ModuleSettingsModal
        isOpen={!!advSettingsMod}
        onClose={() => setAdvSettingsMod(null)}
        mod={advSettingsMod}
        gameState={gameState}
        moduleConfigs={moduleConfigs}
        onSaveModuleConfigs={onSaveModuleConfigs}
      />

      {confirmLock && (
        <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/70 p-4" role="alertdialog" aria-modal="true" aria-label={confirmLock.label}>
          <div className="bg-gray-800 w-full max-w-md rounded-lg shadow-2xl border border-gray-700">
            <div className="p-4 border-b border-gray-700 bg-gray-900 rounded-t-lg">
              <h3 className="text-lg font-bold text-amber-400">{confirmLock.label}</h3>
            </div>
            <div className="p-4 text-sm text-gray-300 whitespace-pre-line leading-relaxed">
              {confirmLock.message}
            </div>
            <div className="p-4 border-t border-gray-700 bg-gray-900 rounded-b-lg flex justify-end gap-3">
              <button
                onClick={() => setConfirmLock(null)}
                className="px-4 py-2 text-sm text-gray-300 bg-gray-700 hover:bg-gray-600 rounded font-medium transition-colors"
              >
                Cancel
              </button>
              <button
                onClick={handleConfirmLock}
                className="px-4 py-2 text-sm text-white bg-red-600 hover:bg-red-500 rounded font-medium transition-colors"
              >
                Save & Lock
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
