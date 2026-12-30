import { useEffect, useMemo, useState } from 'react';
import { api } from '../../lib/api';
import { useBackTrap } from '../../hooks/useBackNavigation';

const ROUTER_PREFIXES = ['openrouter/', 'nano-gpt/', 'nanogpt/'];

export function canonicalModelId(modelId) {
  const cleaned = String(modelId || '').trim().toLowerCase();
  if (!cleaned) return '';
  for (const prefix of ROUTER_PREFIXES) {
    if (cleaned.startsWith(prefix)) {
      return cleaned.slice(prefix.length).trim();
    }
  }
  return cleaned;
}

export default function PromptPresetBar({
  presets = [],
  activePresetId = '',
  activeProvider = '',
  currentStorytellerModel = '',
  hasUnsavedChanges = false,
  busy = false,
  onSwitchPreset,
  onCreatePreset,
  onRenamePreset,
  onDeletePreset,
  onUpdateLinkedModels,
}) {
  const [showCreateModal, setShowCreateModal] = useState(false);
  const [createMode, setCreateMode] = useState('new');
  const [createName, setCreateName] = useState('');
  const [createFromCurrent, setCreateFromCurrent] = useState(false);
  const [createLinkCurrent, setCreateLinkCurrent] = useState(false);

  const [showRenameModal, setShowRenameModal] = useState(false);
  const [renameValue, setRenameValue] = useState('');

  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [pendingSwitchId, setPendingSwitchId] = useState(null);

  const [showLinkModal, setShowLinkModal] = useState(false);
  const [linkDraft, setLinkDraft] = useState([]);
  const [modelInput, setModelInput] = useState('');
  const [providerModels, setProviderModels] = useState([]);
  const [loadingModels, setLoadingModels] = useState(false);
  const [modelFetchError, setModelFetchError] = useState('');
  const [savingLinks, setSavingLinks] = useState(false);

  const activePreset = useMemo(
    () => presets.find((p) => p.id === activePresetId) || presets[0] || null,
    [presets, activePresetId]
  );

  const currentStorytellerCanon = canonicalModelId(currentStorytellerModel);

  // Map canonical model ID -> preset name for every OTHER preset, so we can
  // warn clearly when linking a model will move it from another preset.
  const otherPresetLinks = useMemo(() => {
    const map = new Map();
    for (const preset of presets) {
      if (!activePreset || preset.id === activePreset.id) continue;
      for (const m of preset.linked_models || []) {
        const canon = canonicalModelId(m);
        if (canon) map.set(canon, preset.name);
      }
    }
    return map;
  }, [presets, activePreset]);

  const activeLinkedModels = activePreset?.linked_models || [];
  const activeMatchesCurrentModel = Boolean(
    currentStorytellerCanon &&
      activeLinkedModels.some((m) => canonicalModelId(m) === currentStorytellerCanon)
  );

  const loadProviderModels = async (providerId) => {
    if (!providerId) return;
    setLoadingModels(true);
    setModelFetchError('');
    try {
      const result = await api.fetchProviderModels(providerId);
      const list = (result?.models || [])
        .filter((m) => !m.is_embedding && m.id)
        .map((m) => m.id);
      setProviderModels(list);
      if (result?.error) {
        setModelFetchError(result.error);
      }
    } catch (err) {
      setModelFetchError(err?.message || 'Could not load provider models.');
      setProviderModels([]);
    } finally {
      setLoadingModels(false);
    }
  };

  useEffect(() => {
    if (showLinkModal && activePreset) {
      setLinkDraft([...(activePreset.linked_models || [])]);
      setModelInput('');
      if (activeProvider) {
        loadProviderModels(activeProvider);
      }
    }
  }, [showLinkModal, activePreset?.id, activeProvider]);

  useBackTrap(showCreateModal, () => setShowCreateModal(false));
  useBackTrap(showRenameModal, () => setShowRenameModal(false));
  useBackTrap(showDeleteConfirm, () => setShowDeleteConfirm(false));
  useBackTrap(Boolean(pendingSwitchId), () => setPendingSwitchId(null));
  useBackTrap(showLinkModal, () => setShowLinkModal(false));

  const handleSelectChange = (nextId) => {
    if (!nextId || nextId === activePresetId) return;
    if (hasUnsavedChanges) {
      setPendingSwitchId(nextId);
    } else {
      onSwitchPreset(nextId, { saveCurrent: false });
    }
  };

  const openCreate = () => {
    setCreateMode('new');
    setCreateName('');
    setCreateFromCurrent(false);
    setCreateLinkCurrent(false);
    setShowCreateModal(true);
  };

  const openDuplicate = () => {
    if (!activePreset) return;
    setCreateMode('duplicate');
    setCreateName(`${activePreset.name} Copy`);
    setCreateFromCurrent(true);
    setCreateLinkCurrent(false);
    setShowCreateModal(true);
  };

  const submitCreate = async (e) => {
    e.preventDefault();
    const trimmed = createName.trim();
    if (!trimmed) return;
    await onCreatePreset({
      name: trimmed,
      fromCurrent: createMode === 'duplicate' ? true : createFromCurrent,
      linkCurrentModel: createLinkCurrent,
    });
    setShowCreateModal(false);
  };

  const openRename = () => {
    if (!activePreset) return;
    setRenameValue(activePreset.name);
    setShowRenameModal(true);
  };

  const submitRename = async (e) => {
    e.preventDefault();
    const trimmed = renameValue.trim();
    if (!trimmed || !activePreset) return;
    await onRenamePreset(activePreset.id, trimmed);
    setShowRenameModal(false);
  };

  const addModelToDraft = (rawId) => {
    const cleaned = String(rawId || '').trim();
    const canon = canonicalModelId(cleaned);
    if (!canon) return;
    setLinkDraft((prev) => {
      if (prev.some((m) => canonicalModelId(m) === canon)) return prev;
      return [...prev, cleaned];
    });
    setModelInput('');
  };

  const removeModelFromDraft = (modelToRemove) => {
    const canon = canonicalModelId(modelToRemove);
    setLinkDraft((prev) => prev.filter((m) => canonicalModelId(m) !== canon));
  };

  const saveLinks = async () => {
    if (!activePreset) return;
    setSavingLinks(true);
    try {
      await onUpdateLinkedModels(activePreset.id, linkDraft);
      setShowLinkModal(false);
    } finally {
      setSavingLinks(false);
    }
  };

  const filteredProviderModels = useMemo(() => {
    const q = modelInput.trim().toLowerCase();
    const draftCanons = new Set(linkDraft.map(canonicalModelId));
    return providerModels
      .filter((m) => !draftCanons.has(canonicalModelId(m)))
      .filter((m) => !q || m.toLowerCase().includes(q))
      .slice(0, 60);
  }, [providerModels, modelInput, linkDraft]);

  const inputCanon = canonicalModelId(modelInput);
  const inputConflictOwner = inputCanon ? otherPresetLinks.get(inputCanon) : null;
  const currentModelInDraft = Boolean(
    currentStorytellerCanon &&
      linkDraft.some((m) => canonicalModelId(m) === currentStorytellerCanon)
  );
  const currentModelOtherOwner = currentStorytellerCanon
    ? otherPresetLinks.get(currentStorytellerCanon)
    : null;

  if (!activePreset) return null;

  const linkSummary =
    activeLinkedModels.length === 0
      ? 'Link Model'
      : activeLinkedModels.length === 1
      ? activeLinkedModels[0]
      : `${activeLinkedModels.length} linked models`;

  return (
    <>
      <div className="shrink-0 px-3 py-2 sm:px-4 border-b border-gray-700 bg-gray-900/80 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 min-w-0 flex-1">
          <label htmlFor="prompt-preset-select" className="text-xs font-semibold uppercase tracking-wide text-gray-400 shrink-0">
            Preset
          </label>
          <select
            id="prompt-preset-select"
            aria-label="Active prompt preset"
            value={activePreset.id}
            disabled={busy}
            onChange={(e) => handleSelectChange(e.target.value)}
            className="min-h-10 sm:min-h-8 min-w-0 max-w-full sm:max-w-xs bg-gray-950 border border-gray-700 rounded px-2.5 py-1.5 text-sm text-gray-100 focus:border-purple-500 focus:outline-none disabled:opacity-50"
          >
            {presets.map((preset) => {
              const count = (preset.linked_models || []).length;
              const suffix =
                count === 1
                  ? ` · ${preset.linked_models[0]}`
                  : count > 1
                  ? ` · ${count} models`
                  : '';
              return (
                <option key={preset.id} value={preset.id}>
                  {preset.name}{suffix}
                </option>
              );
            })}
          </select>

          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              onClick={openCreate}
              disabled={busy}
              className="min-h-10 sm:min-h-8 px-2.5 py-1 text-xs font-medium bg-purple-700 hover:bg-purple-600 disabled:opacity-50 text-white rounded transition-colors"
              title="Create a new prompt preset"
            >
              + New
            </button>
            <button
              type="button"
              onClick={openDuplicate}
              disabled={busy}
              className="min-h-10 sm:min-h-8 px-2.5 py-1 text-xs bg-gray-700 hover:bg-gray-600 disabled:opacity-50 text-gray-200 rounded transition-colors"
              title="Duplicate the active preset (pipeline, continue prompt, and toggles)"
            >
              Duplicate
            </button>
            <button
              type="button"
              onClick={openRename}
              disabled={busy}
              className="min-h-10 sm:min-h-8 px-2.5 py-1 text-xs bg-gray-700 hover:bg-gray-600 disabled:opacity-50 text-gray-200 rounded transition-colors"
              title="Rename active preset"
            >
              Rename
            </button>
            <button
              type="button"
              onClick={() => setShowDeleteConfirm(true)}
              disabled={busy || presets.length <= 1}
              className="min-h-10 sm:min-h-8 px-2.5 py-1 text-xs bg-red-950/70 hover:bg-red-900 disabled:opacity-40 text-red-200 rounded transition-colors"
              title={presets.length <= 1 ? 'At least one preset is required' : 'Delete active preset'}
            >
              Delete
            </button>
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0 max-w-full">
          <button
            type="button"
            onClick={() => setShowLinkModal(true)}
            disabled={busy}
            className={`min-h-10 sm:min-h-8 max-w-full px-3 py-1 text-xs rounded border flex items-center gap-1.5 transition-colors disabled:opacity-50 ${
              activeLinkedModels.length > 0
                ? activeMatchesCurrentModel
                  ? 'bg-emerald-950/60 border-emerald-700/70 text-emerald-200 hover:bg-emerald-900/60'
                  : 'bg-purple-950/60 border-purple-700/70 text-purple-200 hover:bg-purple-900/60'
                : 'bg-gray-800 border-gray-700 text-gray-300 hover:bg-gray-700'
            }`}
            title={
              activeLinkedModels.length > 0
                ? `Linked storyteller models: ${activeLinkedModels.join(', ')}`
                : 'Link this preset to one or more storyteller models'
            }
          >
            <span aria-hidden="true">{activeMatchesCurrentModel ? '●' : '🔗'}</span>
            <span className="truncate max-w-[200px] sm:max-w-[240px] font-mono">{linkSummary}</span>
          </button>
        </div>
      </div>

      {/* Create / Duplicate Preset Modal */}
      {showCreateModal && (
        <div
          className="fixed inset-0 z-[75] flex items-center justify-center bg-black/70 p-4"
          role="dialog"
          aria-modal="true"
          aria-label={createMode === 'duplicate' ? 'Duplicate prompt preset' : 'New prompt preset'}
        >
          <form onSubmit={submitCreate} className="bg-gray-800 border border-gray-700 rounded-xl p-5 max-w-md w-full shadow-2xl space-y-4">
            <div>
              <h3 className="text-base font-semibold text-gray-100">
                {createMode === 'duplicate' ? 'Duplicate Preset' : 'New Prompt Preset'}
              </h3>
              {createMode === 'duplicate' && (
                <p className="text-xs text-gray-400 mt-1">
                  Copies the current draft of <strong className="text-gray-200">{activePreset.name}</strong> (pipeline blocks, continue prompt, and toggles). Model links are not copied.
                </p>
              )}
            </div>
            <div>
              <label htmlFor="new-preset-name" className="block text-xs text-gray-400 mb-1">Preset Name</label>
              <input
                id="new-preset-name"
                type="text"
                value={createName}
                onChange={(e) => setCreateName(e.target.value)}
                onFocus={(e) => {
                  if (createMode === 'duplicate') e.target.select();
                }}
                placeholder="e.g. Claude Prose, Gemini Argon"
                autoFocus
                className="w-full bg-gray-900 border border-gray-700 rounded px-3 py-2 text-sm text-gray-100 focus:border-purple-500 focus:outline-none"
              />
            </div>

            {createMode !== 'duplicate' && (
              <div className="space-y-2 text-sm">
                <label className="flex items-start gap-2.5 cursor-pointer p-2 rounded border border-gray-700 bg-gray-900/60">
                  <input
                    type="radio"
                    name="create-source"
                    checked={!createFromCurrent}
                    onChange={() => setCreateFromCurrent(false)}
                    className="mt-1 accent-purple-500"
                  />
                  <span>
                    <span className="block font-medium text-gray-200">Start from system defaults</span>
                    <span className="block text-xs text-gray-400">Fresh default pipeline, default continue prompt, and toggles off.</span>
                  </span>
                </label>
                <label className="flex items-start gap-2.5 cursor-pointer p-2 rounded border border-gray-700 bg-gray-900/60">
                  <input
                    type="radio"
                    name="create-source"
                    checked={createFromCurrent}
                    onChange={() => setCreateFromCurrent(true)}
                    className="mt-1 accent-purple-500"
                  />
                  <span>
                    <span className="block font-medium text-gray-200">Duplicate current draft</span>
                    <span className="block text-xs text-gray-400">Copies the current pipeline blocks, continue prompt, and prompt toggles.</span>
                  </span>
                </label>
              </div>
            )}

            {currentStorytellerModel && (
              <label className="flex items-start gap-2.5 text-xs text-gray-300 cursor-pointer">
                <input
                  type="checkbox"
                  checked={createLinkCurrent}
                  onChange={(e) => setCreateLinkCurrent(e.target.checked)}
                  className="mt-0.5 accent-purple-500"
                />
                <span>
                  Link to current storyteller model <code className="text-purple-300">{currentStorytellerModel}</code>
                </span>
              </label>
            )}

            <div className="flex justify-end gap-2 pt-2">
              <button type="button" onClick={() => setShowCreateModal(false)} className="px-4 py-2 text-sm rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors">
                Cancel
              </button>
              <button type="submit" disabled={!createName.trim() || busy} className="px-4 py-2 text-sm rounded-lg bg-purple-600 hover:bg-purple-500 disabled:opacity-40 text-white font-medium transition-colors">
                {createMode === 'duplicate' ? 'Duplicate Preset' : 'Create Preset'}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Rename Preset Modal */}
      {showRenameModal && (
        <div className="fixed inset-0 z-[75] flex items-center justify-center bg-black/70 p-4" role="dialog" aria-modal="true" aria-label="Rename prompt preset">
          <form onSubmit={submitRename} className="bg-gray-800 border border-gray-700 rounded-xl p-5 max-w-sm w-full shadow-2xl space-y-4">
            <h3 className="text-base font-semibold text-gray-100">Rename Preset</h3>
            <div>
              <label htmlFor="rename-preset-input" className="block text-xs text-gray-400 mb-1">Preset Name</label>
              <input
                id="rename-preset-input"
                type="text"
                value={renameValue}
                onChange={(e) => setRenameValue(e.target.value)}
                autoFocus
                className="w-full bg-gray-900 border border-gray-700 rounded px-3 py-2 text-sm text-gray-100 focus:border-purple-500 focus:outline-none"
              />
            </div>
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setShowRenameModal(false)} className="px-4 py-2 text-sm rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors">
                Cancel
              </button>
              <button type="submit" disabled={!renameValue.trim() || busy} className="px-4 py-2 text-sm rounded-lg bg-purple-600 hover:bg-purple-500 disabled:opacity-40 text-white font-medium transition-colors">
                Rename
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Delete Preset Confirm */}
      {showDeleteConfirm && (
        <div className="fixed inset-0 z-[75] flex items-center justify-center bg-black/70 p-4" role="dialog" aria-modal="true" aria-label="Delete prompt preset">
          <div className="bg-gray-800 border border-gray-700 rounded-xl p-5 max-w-sm w-full shadow-2xl space-y-4">
            <h3 className="text-base font-semibold text-gray-100">Delete Preset</h3>
            <p className="text-sm text-gray-300">
              Delete <strong className="text-white">{activePreset.name}</strong>? This cannot be undone.
            </p>
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setShowDeleteConfirm(false)} className="px-4 py-2 text-sm rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors">
                Cancel
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={async () => {
                  setShowDeleteConfirm(false);
                  await onDeletePreset(activePreset.id);
                }}
                className="px-4 py-2 text-sm rounded-lg bg-red-600 hover:bg-red-500 text-white font-medium transition-colors"
              >
                Delete
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Unsaved Changes When Switching Presets */}
      {pendingSwitchId && (
        <div className="fixed inset-0 z-[75] flex items-center justify-center bg-black/70 p-4" role="dialog" aria-modal="true" aria-label="Unsaved preset changes">
          <div className="bg-gray-800 border border-gray-700 rounded-xl p-5 max-w-md w-full shadow-2xl space-y-4">
            <h3 className="text-base font-semibold text-gray-100">Unsaved Changes</h3>
            <p className="text-sm text-gray-300">
              You have unsaved changes in <strong className="text-white">{activePreset.name}</strong>. Save them before switching presets?
            </p>
            <div className="flex flex-wrap justify-end gap-2">
              <button
                type="button"
                onClick={() => setPendingSwitchId(null)}
                className="px-3 py-2 text-sm rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={async () => {
                  const target = pendingSwitchId;
                  setPendingSwitchId(null);
                  await onSwitchPreset(target, { saveCurrent: false });
                }}
                className="px-3 py-2 text-sm rounded-lg bg-red-900/70 hover:bg-red-800 text-red-100 transition-colors"
              >
                Discard &amp; Switch
              </button>
              <button
                type="button"
                onClick={async () => {
                  const target = pendingSwitchId;
                  setPendingSwitchId(null);
                  await onSwitchPreset(target, { saveCurrent: true });
                }}
                className="px-3 py-2 text-sm rounded-lg bg-purple-600 hover:bg-purple-500 text-white font-medium transition-colors"
              >
                Save &amp; Switch
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Link Storyteller Models Modal */}
      {showLinkModal && (
        <div className="fixed inset-0 z-[75] flex items-center justify-center bg-black/75 p-4" role="dialog" aria-modal="true" aria-label="Link storyteller models">
          <div className="bg-gray-900 border border-gray-700 rounded-xl max-w-lg w-full max-h-[85dvh] shadow-2xl flex flex-col overflow-hidden">
            <div className="shrink-0 p-4 border-b border-gray-700 flex items-start justify-between gap-3">
              <div className="min-w-0">
                <h3 className="text-base font-semibold text-gray-100">
                  Link Storyteller Models — <span className="text-purple-300">{activePreset.name}</span>
                </h3>
                <p className="text-xs text-gray-400 mt-1">
                  Switching your Storyteller model to any model below will automatically activate this preset. Fallback models are not affected.
                </p>
              </div>
              <button
                type="button"
                onClick={() => setShowLinkModal(false)}
                className="min-h-10 min-w-10 rounded hover:bg-gray-800 text-gray-400 hover:text-white"
                aria-label="Close model link modal"
              >
                ✕
              </button>
            </div>

            <div className="flex-1 min-h-0 overflow-y-auto p-4 space-y-4">
              {/* Quick-link active storyteller model */}
              {currentStorytellerModel && (
                <div className="rounded-lg border border-gray-700 bg-gray-800/60 p-3 flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="text-[11px] uppercase tracking-wide text-gray-400">Active Storyteller Model</div>
                    <div className="text-xs font-mono text-gray-100 break-all mt-0.5">{currentStorytellerModel}</div>
                    {!currentModelInDraft && currentModelOtherOwner && (
                      <div className="text-[11px] text-amber-300 mt-1">
                        Currently linked to <strong>{currentModelOtherOwner}</strong> — linking will move it here.
                      </div>
                    )}
                  </div>
                  {currentModelInDraft ? (
                    <span className="text-xs px-2.5 py-1 rounded bg-emerald-950/70 border border-emerald-700/60 text-emerald-300 shrink-0">
                      ✓ Linked
                    </span>
                  ) : (
                    <button
                      type="button"
                      onClick={() => addModelToDraft(currentStorytellerModel)}
                      className="text-xs px-3 py-1.5 rounded bg-purple-600 hover:bg-purple-500 text-white font-medium shrink-0 transition-colors"
                    >
                      + Link Current Model
                    </button>
                  )}
                </div>
              )}

              {/* Currently linked models */}
              <div className="space-y-2">
                <div className="text-xs font-semibold uppercase tracking-wide text-gray-400">
                  Linked Models ({linkDraft.length})
                </div>
                {linkDraft.length === 0 ? (
                  <p className="text-xs text-gray-500 italic">No storyteller models linked to this preset yet.</p>
                ) : (
                  <div className="flex flex-wrap gap-2">
                    {linkDraft.map((modelId) => {
                      const movedFrom = otherPresetLinks.get(canonicalModelId(modelId));
                      return (
                        <span
                          key={modelId}
                          className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-purple-950/60 border border-purple-700/70 text-xs font-mono text-purple-100 max-w-full"
                        >
                          <span className="truncate">{modelId}</span>
                          {movedFrom && (
                            <span className="text-[10px] font-sans text-amber-300" title={`Will move from ${movedFrom}`}>
                              (from {movedFrom})
                            </span>
                          )}
                          <button
                            type="button"
                            onClick={() => removeModelFromDraft(modelId)}
                            className="text-purple-300 hover:text-white px-1 rounded hover:bg-purple-800/60"
                            aria-label={`Unlink ${modelId}`}
                          >
                            ×
                          </button>
                        </span>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* Add model by typing or picking from active provider */}
              <div className="space-y-2">
                <label htmlFor="link-model-input" className="block text-xs font-semibold uppercase tracking-wide text-gray-400">
                  Add Storyteller Model
                </label>
                <div className="flex gap-2">
                  <input
                    id="link-model-input"
                    type="text"
                    value={modelInput}
                    onChange={(e) => setModelInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        addModelToDraft(modelInput);
                      }
                    }}
                    placeholder="Search provider models or type any model ID..."
                    className="flex-1 min-w-0 bg-gray-950 border border-gray-700 rounded px-3 py-2 text-xs font-mono text-gray-100 focus:border-purple-500 focus:outline-none"
                  />
                  <button
                    type="button"
                    onClick={() => addModelToDraft(modelInput)}
                    disabled={!modelInput.trim()}
                    className="px-3 py-2 text-xs rounded bg-gray-700 hover:bg-gray-600 disabled:opacity-40 text-gray-100 font-medium transition-colors shrink-0"
                  >
                    Add
                  </button>
                </div>
                {inputConflictOwner && (
                  <p className="text-[11px] text-amber-300">
                    Currently linked to <strong>{inputConflictOwner}</strong> — adding will move it to this preset when saved.
                  </p>
                )}

                {activeProvider && (
                  <div className="border border-gray-800 rounded-lg bg-gray-950/70 overflow-hidden">
                    <div className="px-3 py-1.5 border-b border-gray-800 flex items-center justify-between text-[11px] text-gray-400">
                      <span>Models from active provider ({activeProvider})</span>
                      <button
                        type="button"
                        onClick={() => loadProviderModels(activeProvider)}
                        disabled={loadingModels}
                        className="text-purple-400 hover:text-purple-300 disabled:opacity-50"
                      >
                        {loadingModels ? 'Loading...' : 'Refresh'}
                      </button>
                    </div>
                    <div className="max-h-44 overflow-y-auto divide-y divide-gray-800/60">
                      {loadingModels && providerModels.length === 0 ? (
                        <div className="px-3 py-3 text-xs text-gray-500">Fetching models...</div>
                      ) : filteredProviderModels.length > 0 ? (
                        filteredProviderModels.map((mid) => {
                          const owner = otherPresetLinks.get(canonicalModelId(mid));
                          return (
                            <button
                              key={mid}
                              type="button"
                              onClick={() => addModelToDraft(mid)}
                              className="w-full text-left px-3 py-2 text-xs font-mono text-gray-200 hover:bg-gray-800 flex items-center justify-between gap-2 transition-colors"
                            >
                              <span className="truncate">{mid}</span>
                              {owner ? (
                                <span className="text-[10px] font-sans text-amber-300 shrink-0">linked: {owner}</span>
                              ) : (
                                <span className="text-[10px] font-sans text-purple-400 shrink-0">+ link</span>
                              )}
                            </button>
                          );
                        })
                      ) : (
                        <div className="px-3 py-2.5 text-xs text-gray-500">
                          {modelFetchError
                            ? `${modelFetchError} — you can still type any model ID above.`
                            : 'No matching models in list. You can type any model ID above.'}
                        </div>
                      )}
                    </div>
                  </div>
                )}
              </div>
            </div>

            <div className="shrink-0 p-4 border-t border-gray-700 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setShowLinkModal(false)}
                className="px-4 py-2 text-sm rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={saveLinks}
                disabled={savingLinks}
                className="px-4 py-2 text-sm rounded-lg bg-purple-600 hover:bg-purple-500 disabled:opacity-50 text-white font-medium transition-colors"
              >
                {savingLinks ? 'Saving...' : 'Save Links'}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
