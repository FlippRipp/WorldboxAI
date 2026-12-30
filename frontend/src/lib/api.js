const API = '';

function formatErrorDetail(detail, fallback) {
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    return detail
      .map((item) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object') {
          const msg = item.msg || item.message;
          const loc = Array.isArray(item.loc) ? item.loc.filter((part) => part !== 'body').join('.') : '';
          if (msg) return loc ? `${loc}: ${msg}` : msg;
        }
        return JSON.stringify(item);
      })
      .join('; ');
  }
  if (detail && typeof detail === 'object') {
    return detail.message || detail.msg || JSON.stringify(detail);
  }
  return fallback || 'Request failed';
}

async function request(path, options = {}) {
  const res = await fetch(`${API}${path}`, {
    headers: { 'Content-Type': 'application/json', ...options.headers },
    ...options
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({}));
    throw new ApiError(res.status, formatErrorDetail(error.detail, res.statusText), error);
  }
  return res.json();
}

export class ApiError extends Error {
  constructor(status, detail, payload = null) {
    super(formatErrorDetail(detail, `HTTP ${status}`));
    this.status = status;
    this.payload = payload;
    this.refusal = payload?.refusal || null;
  }
}

export const api = {
  getSession:             () => request('/api/session'),
  getSaves:               () => request('/api/saves'),
  createSave:             (saveId, opts = {}) => request('/api/saves', { method: 'POST', body: JSON.stringify({
                            save_id: saveId,
                            world_id: opts.worldId ?? null,
                            scenario_id: opts.scenarioId ?? null,
                            start_preference: opts.startPreference ?? null,
                            start_location_node_id: opts.startLocationNodeId ?? null,
                            scenario_request: opts.scenarioRequest ?? null,
                            scenario_revision_mode: opts.scenarioRevisionMode ?? 'strict',
                            character_id: opts.characterId ?? null,
                            active_modules: opts.activeModules ?? null,
                            module_instructions: opts.moduleInstructions ?? null,
                            plot_likes: opts.plotLikes ?? null,
                            plot_dislikes: opts.plotDislikes ?? null,
                            perspective: opts.perspective ?? null,
                            tense: opts.tense ?? null,
                          }) }),
  loadSave:               (saveId, { ifNeeded = false } = {}) => request(`/api/saves/${saveId}/load${ifNeeded ? '?if_needed=true' : ''}`, { method: 'POST' }),
  undoSave:               (saveId, targetTurn) => request(`/api/saves/${saveId}/undo`, { method: 'POST', body: JSON.stringify({ target_turn: targetTurn }) }),
  selectSwipe:            (index) => request('/api/session/swipe', { method: 'POST', body: JSON.stringify({ index }) }),
  editMessage:            (index, content) => request(`/api/session/messages/${index}`, { method: 'PUT', body: JSON.stringify({ content }) }),
  deleteMessage:          (index) => request(`/api/session/messages/${index}`, { method: 'DELETE' }),
  deleteSave:             (saveId) => request(`/api/saves/${saveId}`, { method: 'DELETE' }),
  renameSave:             (saveId, displayName) => request(`/api/saves/${saveId}/name`, { method: 'PUT', body: JSON.stringify({ display_name: displayName }) }),
  getStoryStyle:          (saveId) => request(`/api/saves/${saveId}/story-style`),
  setStoryStyle:          (saveId, style) => request(`/api/saves/${saveId}/story-style`, { method: 'PUT', body: JSON.stringify(style) }),
  branchSave:             (saveId, opts = {}) => request(`/api/saves/${saveId}/branch`, { method: 'POST', body: JSON.stringify({
                            new_save_id: opts.newSaveId ?? null,
                            target_turn: opts.targetTurn ?? null,
                            display_name: opts.displayName ?? null,
                          }) }),
  // Direct download URL (used as an anchor href, not fetched as JSON).
  exportSaveUrl:          (saveId, format = 'md') => `${API}/api/saves/${saveId}/export?format=${encodeURIComponent(format)}`,
  getSaveActiveModules:   (saveId) => request(`/api/saves/${saveId}/active-modules`),
  setSaveActiveModules:   (saveId, activeModules) => request(`/api/saves/${saveId}/active-modules`, { method: 'PUT', body: JSON.stringify({ active_modules: activeModules }) }),
  // Per-module instruction-slot overrides (customizable LLM directives)
  getInstructionSlots:        (modId) => request(`/api/modules/${modId}/instruction-slots`),
  getSaveModuleInstructions:  (saveId) => request(`/api/saves/${saveId}/module-instructions`),
  setSaveModuleInstructions:  (saveId, instructions) => request(`/api/saves/${saveId}/module-instructions`, { method: 'PUT', body: JSON.stringify({ module_instructions: instructions }) }),
  // Unified conversational authoring agent (scenario, new_story, story_settings, character)
  editorAgentChat: ({ surface, message, history = [], draft = {}, meta = {} }) =>
    request('/api/editor-agent/chat', {
      method: 'POST',
      body: JSON.stringify({ surface, message, history, draft, meta }),
    }),
  getModules:             () => request('/api/modules'),
  // App-wide module manager (enable/disable/install/remove; distinct from the
  // per-story module toggles above)
  getModuleManager:       () => request('/api/module-manager'),
  setModuleEnabled:       (modId, enabled) => request(`/api/module-manager/${modId}/enabled`, { method: 'PUT', body: JSON.stringify({ enabled }) }),
  installModuleZip:       (dataBase64, filename) => request('/api/module-manager/install', { method: 'POST', body: JSON.stringify({ source: 'zip', data_base64: dataBase64, filename }) }),
  installModuleGithub:    (url) => request('/api/module-manager/install', { method: 'POST', body: JSON.stringify({ source: 'github', url }) }),
  removeModule:           (modId) => request(`/api/module-manager/${modId}`, { method: 'DELETE' }),
  // Update from the stored install source (GitHub), or from an uploaded zip.
  updateModule:           (modId) => request(`/api/module-manager/${modId}/update`, { method: 'POST', body: JSON.stringify({}) }),
  updateModuleZip:        (modId, dataBase64, filename) => request(`/api/module-manager/${modId}/update`, { method: 'POST', body: JSON.stringify({ data_base64: dataBase64, filename }) }),
  updateAllModules:       () => request('/api/module-manager/update-all', { method: 'POST' }),
  getModuleConfigs:       () => request('/api/session/module-configs'),
  updateModuleConfigs:    (configs) => request('/api/session/module-configs', { method: 'PUT', body: JSON.stringify({ module_configs: configs }) }),
  getPromptPipeline:      () => request('/api/session/prompt-pipeline'),
  updatePromptPipeline:   (pipeline) => request('/api/session/prompt-pipeline', { method: 'PUT', body: JSON.stringify({ prompt_pipeline: pipeline }) }),
  previewPromptPipeline:  (pipeline) => request('/api/session/prompt-pipeline/preview', { method: 'POST', body: JSON.stringify({ prompt_pipeline: pipeline }) }),
  resetPromptPipeline:    () => request('/api/session/prompt-pipeline/reset', { method: 'POST' }),

  // Prompt library
  getPromptTemplates:     (category) => request(`/api/prompts${category ? `?category=${encodeURIComponent(category)}` : ''}`),
  createPromptTemplate:   (name, config, category = 'other') => request('/api/prompts', { method: 'POST', body: JSON.stringify({ name, config, category }) }),
  updatePromptTemplate:   (templateId, patch) => request(`/api/prompts/${templateId}`, { method: 'PUT', body: JSON.stringify(patch) }),
  deletePromptTemplate:   (templateId) => request(`/api/prompts/${templateId}`, { method: 'DELETE' }),
  templateToBlock:        (templateId, blockId) => request(`/api/prompts/${templateId}/to-block`, { method: 'POST', body: JSON.stringify(blockId ? { block_id: blockId } : {}) }),
  getPromptMacros:        () => request('/api/prompts/macros'),
  getDefaultBlocks:       () => request('/api/prompts/defaults'),
  importSillyTavernPreset: (data) => request('/api/prompts/import-sillytavern', { method: 'POST', body: JSON.stringify(data) }),

  // Global prompt pipeline
  getGlobalPromptPipeline:    () => request('/api/global-prompt-pipeline'),
  updateGlobalPromptPipeline: (pipeline) => request('/api/global-prompt-pipeline', { method: 'PUT', body: JSON.stringify({ prompt_pipeline: pipeline }) }),
  resetGlobalPromptPipeline:  () => request('/api/global-prompt-pipeline/reset', { method: 'POST' }),

  // Continue prompt (injected as the user turn on an empty send)
  getContinuePrompt:    () => request('/api/continue-prompt'),
  updateContinuePrompt: (text) => request('/api/continue-prompt', { method: 'PUT', body: JSON.stringify({ text }) }),
  resetContinuePrompt:  () => request('/api/continue-prompt/reset', { method: 'POST' }),

  // Prompt presets (saved Prompt Studio configurations + storyteller model links)
  getPromptPresets:       () => request('/api/prompt-presets'),
  createPromptPreset:     (payload) => request('/api/prompt-presets', { method: 'POST', body: JSON.stringify(payload) }),
  updatePromptPreset:     (presetId, patch) => request(`/api/prompt-presets/${presetId}`, { method: 'PUT', body: JSON.stringify(patch) }),
  activatePromptPreset:   (presetId) => request(`/api/prompt-presets/${presetId}/activate`, { method: 'POST' }),
  deletePromptPreset:     (presetId) => request(`/api/prompt-presets/${presetId}`, { method: 'DELETE' }),

  // UI theme (global, server-persisted)
  getTheme:                   () => request('/api/theme'),
  updateTheme:                (theme) => request('/api/theme', { method: 'PUT', body: JSON.stringify(theme) }),
  getHealth:              () => request('/api/health'),
  getMemories:            () => request('/api/session/memories'),
  getMemoryContext:       () => request('/api/session/memories/context'),
  deleteMemory:           (id) => request(`/api/session/memories/${id}`, { method: 'DELETE' }),
  updateMemory:           (id, patch) => request(`/api/session/memories/${id}`, { method: 'PUT', body: JSON.stringify(patch) }),
  getStorySummaries:      () => request('/api/session/summaries'),
  compactStorySummaries:  () => request('/api/session/summaries/compact', { method: 'POST' }),
  updateStorySummary:     (id, patch) => request(`/api/session/summaries/${id}`, { method: 'PUT', body: JSON.stringify(patch) }),
  regenerateStorySummary: (id) => request(`/api/session/summaries/${id}/regenerate`, { method: 'POST' }),
  deleteStorySummary:     (id) => request(`/api/session/summaries/${id}`, { method: 'DELETE' }),
  ragDebugQuery:          (query, limit = 10) => request('/api/session/memories/rag-debug', { method: 'POST', body: JSON.stringify({ query, limit }) }),
  getWorldEntries:        () => request('/api/session/world-entries'),
  updateWorldEntry:       (id, text) => request(`/api/session/world-entries/${id}`, { method: 'PUT', body: JSON.stringify({ text }) }),
  getLLMInspectorCalls:   (sinceId = '', limit = 50) => {
    const qs = sinceId ? `?since_id=${encodeURIComponent(sinceId)}&limit=${limit}` : `?limit=${limit}`;
    return request(`/api/llm-inspector/calls${qs}`);
  },
  clearLLMInspectorCalls: () => request('/api/llm-inspector/calls', { method: 'DELETE' }),
  getUsageSummary:        ({ range = '30d', models = [], modules = [] } = {}) => {
    const params = new URLSearchParams();
    params.set('range', range);
    // JS getTimezoneOffset() is (UTC - local) in minutes; negate for (local - UTC).
    params.set('tz_offset', String(-new Date().getTimezoneOffset()));
    for (const m of models) {
      if (m) params.append('model', m);
    }
    for (const mod of modules) {
      if (mod) params.append('module', mod);
    }
    return request(`/api/usage/summary?${params.toString()}`);
  },
  clearUsageHistory:      () => request('/api/usage', { method: 'DELETE' }),
  getServerLogs:          (sinceId = 0, level = '', limit = 1000) => {
    const params = new URLSearchParams({ limit });
    if (sinceId) params.set('since_id', sinceId);
    if (level) params.set('level', level);
    return request(`/api/logs?${params}`);
  },
  clearServerLogs:        () => request('/api/logs', { method: 'DELETE' }),
  // Debug dumps (direct download URLs, used as anchor hrefs).
  llmLogDumpUrl:          () => `${API}/api/llm-log/dump`,
  saveDumpUrl:            (saveId) => `${API}/api/saves/${saveId}/dump`,
  getSettings:            (scope = 'story') => request(`/api/settings?scope=${scope}`),
  updateSettings:         (updates, scope = 'story') => request('/api/settings', { method: 'PUT', body: JSON.stringify({ settings: updates, scope }) }),
  getWidget:              (modId) => fetch(`${API}/widgets/${modId}/widget.jsx?_ts=${Date.now()}`),

  getWidgetFile:          (modId, filename) => fetch(`${API}/widgets/${modId}/${filename}?_ts=${Date.now()}`),
  getWidgetBundle:        (modId, entry = 'widget.jsx') => fetch(`${API}/api/widgets/${encodeURIComponent(modId)}/bundle?entry=${encodeURIComponent(entry)}`),
  // Provider management
  getProviders:           () => request('/api/providers'),
  getActiveProvider:      () => request('/api/providers/active'),
  setActiveProvider:      (providerId) => request('/api/providers/active', { method: 'PUT', body: JSON.stringify({ provider_id: providerId }) }),
  getProviderConfig:      (id) => request(`/api/providers/${id}/config`),
  updateProviderConfig:   (id, config) => request(`/api/providers/${id}/config`, { method: 'PUT', body: JSON.stringify({ config }) }),
  testProvider:           (id) => request(`/api/providers/${id}/test`, { method: 'POST' }),
  fetchProviderModels:    (id) => request(`/api/providers/${id}/models`),
  fetchProviderEndpoints: (id, model) => request(`/api/providers/${id}/endpoints?model=${encodeURIComponent(model)}`),
  fetchOpenRouterProviders: (model) => request(`/api/providers/openrouter/endpoints?model=${encodeURIComponent(model)}`),
  applyProviderPreset:    (id, preset) => request(`/api/providers/${id}/preset`, { method: 'POST', body: JSON.stringify({ preset }) }),

  // Scenarios (basic story source)
  listScenarios:          () => request('/api/scenarios'),
  loadScenario:           (scenarioId) => request(`/api/scenarios/${scenarioId}`),
  saveScenario:           (data) => request('/api/scenarios', { method: 'POST', body: JSON.stringify(data) }),
  deleteScenario:         (scenarioId) => request(`/api/scenarios/${scenarioId}`, { method: 'DELETE' }),

  // Lorebooks (SillyTavern World Info imports, RAG-retrieved lore)
  importLorebook:          (data, name = null) => request('/api/lorebooks/import', { method: 'POST', body: JSON.stringify({ data, name }) }),
  listLorebooks:           () => request('/api/lorebooks'),
  getLorebook:             (lorebookId) => request(`/api/lorebooks/${lorebookId}`),
  updateLorebook:          (lorebookId, patch) => request(`/api/lorebooks/${lorebookId}`, { method: 'PUT', body: JSON.stringify(patch) }),
  deleteLorebook:          (lorebookId) => request(`/api/lorebooks/${lorebookId}`, { method: 'DELETE' }),
  setLorebookEntryEnabled: (lorebookId, uid, enabled) => request(`/api/lorebooks/${lorebookId}/entries/${encodeURIComponent(uid)}`, { method: 'PUT', body: JSON.stringify({ enabled }) }),
  updateLorebookEntry:     (lorebookId, uid, patch) => request(`/api/lorebooks/${lorebookId}/entries/${encodeURIComponent(uid)}`, { method: 'PUT', body: JSON.stringify(patch) }),
  getLorebookLinks:        (kind, targetId) => request(`/api/lorebooks/links/${kind}/${targetId}`),
  setLorebookLinks:        (kind, targetId, lorebookIds) => request(`/api/lorebooks/links/${kind}/${targetId}`, { method: 'PUT', body: JSON.stringify({ lorebook_ids: lorebookIds }) }),
  getSaveLorebooks:        (saveId) => request(`/api/saves/${saveId}/lorebooks`),
  setSaveLorebooks:        (saveId, lorebookIds) => request(`/api/saves/${saveId}/lorebooks`, { method: 'PUT', body: JSON.stringify({ lorebook_ids: lorebookIds }) }),
  // Free-standing entries owned by one save (not part of any imported book)
  addStoryLorebookEntry:    (saveId, entry) => request(`/api/saves/${saveId}/lorebooks/entries`, { method: 'POST', body: JSON.stringify(entry) }),
  updateStoryLorebookEntry: (saveId, uid, patch) => request(`/api/saves/${saveId}/lorebooks/entries/${encodeURIComponent(uid)}`, { method: 'PUT', body: JSON.stringify(patch) }),
  deleteStoryLorebookEntry: (saveId, uid) => request(`/api/saves/${saveId}/lorebooks/entries/${encodeURIComponent(uid)}`, { method: 'DELETE' }),

  // World Builder
  getWorldPipeline:       () => request('/api/world/pipeline'),
  // LLM-as-author: write/rewrite the World Prompt from the player's notes
  // (instruction), the current draft, and an optional linked scenario.
  rewriteWorldPrompt:     ({ instruction = '', currentText = null, scenarioId = null }) => request('/api/world/rewrite-prompt', { method: 'POST', body: JSON.stringify({ instruction, current_text: currentText, scenario_id: scenarioId }) }),
  // The design conversation (C7b): the first message lazily creates a draft
  // world and opens the agent session in its chat phase — replies, draft
  // edits and (after Go) the build all stream over the same agent events
  // surface. Further messages go through agentMessage on the world id.
  agentChatStart:         ({ text, prompt = '', scenarioId = null }) => request('/api/world/agent/chat', { method: 'POST', body: JSON.stringify({ text, prompt, ...(scenarioId ? { scenario_id: scenarioId } : {}) }) }),
  // Go (C7b): flip the world's chat-phase session into the self-driving
  // build — same session, artifact and stream; a phase event marks the flip.
  agentGo:                (worldId) => request(`/api/world/${worldId}/agent/go`, { method: 'POST' }),
  // Hand edits of the shared drafts (C7b: the drafts are server truth).
  // Only the fields given are written; each replaces its draft wholesale.
  agentBrief:             (worldId, { prompt, rules, notes } = {}) => request(`/api/world/${worldId}/agent/brief`, { method: 'PUT', body: JSON.stringify({ ...(prompt !== undefined ? { prompt } : {}), ...(rules !== undefined ? { rules } : {}), ...(notes !== undefined ? { notes } : {}) }) }),
  // Agent builds (C2): a server-side agent plans, builds and verifies the
  // whole world on its own, from the ideation brief (seed prompt + the
  // co-authored world rules). Launch returns the new world id immediately;
  // poll status (or stream the events endpoint) to watch, cancel any time.
  // Pass worldId to ADOPT an existing world (the recovery path for
  // interrupted or pre-agent-era in-progress worlds): the build keeps the
  // world's current content — and its recorded brief, when rules/notes are
  // omitted — and works from there.
  agentBuild:             (seedPrompt, scenarioId = null, rules = [], notes = [], worldId = null) => request('/api/world/agent/build', { method: 'POST', body: JSON.stringify({ seed_prompt: seedPrompt, rules, notes, ...(scenarioId ? { scenario_id: scenarioId } : {}), ...(worldId ? { world_id: worldId } : {}) }) }),
  agentVeto:              (worldId, noteIds) => request(`/api/world/${worldId}/agent/veto`, { method: 'POST', body: JSON.stringify({ note_ids: noteIds }) }),
  // Iterate mode: relaunch the agent on a FINISHED world with a free-text
  // change request. The world goes back to an in-progress draft and the full
  // done-gate evaluation must pass before it reads as finished again.
  agentIterate:           (worldId, text) => request(`/api/world/${worldId}/agent/iterate`, { method: 'POST', body: JSON.stringify({ text }) }),
  agentBuildStatus:       (worldId) => request(`/api/world/${worldId}/agent/status`),
  agentBuildCancel:       (worldId) => request(`/api/world/${worldId}/agent/cancel`, { method: 'POST' }),
  // Continue a build parked at its budget (v2g): grants another full
  // configured allowance (both budgets) and the same session resumes.
  agentBuildContinue:     (worldId) => request(`/api/world/${worldId}/agent/continue`, { method: 'POST' }),
  // Speak into a running build (C7a): the text reaches the agent verbatim
  // at the next turn boundary. Returns {id, position}; the id is echoed by
  // the user_message event once the agent picks the message up.
  agentMessage:           (worldId, text) => request(`/api/world/${worldId}/agent/message`, { method: 'POST', body: JSON.stringify({ text }) }),
  // Agent build event stream: replays the persisted action log from `after`
  // (persisted events carry their index `i`), then streams live — including
  // transient enrichment progress events (no `i`). Every event is handed to
  // onEvent; resolves with the terminal {type:"done"} event, or null when
  // the stream dropped before one arrived (reconnect with the last seen
  // i + 1). Pass an AbortController signal to detach without cancelling
  // the build.
  agentBuildEvents: async (worldId, { after = 0 } = {}, onEvent, signal) => {
    const res = await fetch(`${API}/api/world/${worldId}/agent/events`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ after }),
      signal,
    });
    if (!res.ok || !res.body) {
      const err = await res.json().catch(() => ({}));
      throw new ApiError(res.status, err.detail || res.statusText);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let final = null;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let sep;
      while ((sep = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, sep);
        buf = buf.slice(sep + 2);
        const dataLine = block.split('\n').find((l) => l.startsWith('data:'));
        if (!dataLine) continue;
        const data = JSON.parse(dataLine.slice(5).trim());
        if (data.type === 'done') final = data;
        onEvent?.(data);
      }
    }
    return final;
  },
  listWorlds:             () => request('/api/world/list'),
  loadWorld:              (worldId) => request(`/api/world/load/${worldId}`),
  // The compiled (game-ready) view of a saved world — child-map bundles,
  // surgery connections and enrichment merged. The world explorer's read
  // surface.
  getCompiledWorld:       (worldId) => request(`/api/world/${worldId}/compiled`),
  // Regenerate one step of a SAVED world in place (with an optional
  // steering note); world-scoped — never touches the session machinery.
  regenerateWorldStep:    (worldId, stepId, note = '') => request(`/api/world/${worldId}/regenerate-step/${stepId}`, { method: 'POST', body: JSON.stringify({ note }) }),
  deleteWorld:            (worldId) => request(`/api/world/${worldId}`, { method: 'DELETE' }),
  saveWorldStep:          (worldId, stepId, data) => request(`/api/world/save-step/${worldId}/${stepId}`, { method: 'POST', body: JSON.stringify({ data }) }),
  getStartLocations:      (worldId) => request(`/api/world/${worldId}/start-locations`),
  pickStartLocation:      (worldId, preference = '') => request(`/api/world/${worldId}/pick-start`, { method: 'POST', body: JSON.stringify({ preference }) }),
  enrichPasses:           (worldId) => request(`/api/world/${worldId}/enrich/passes`),
  enrichProgress:         (worldId, layerId = null) => {
    const qs = layerId ? `?layer_id=${encodeURIComponent(layerId)}` : '';
    return request(`/api/world/${worldId}/enrich/progress${qs}`);
  },
  // Server-driven enrichment run: one POST that streams SSE progress events
  // ({type:"phase"|"node"|"failed"}) and resolves with the terminal
  // {type:"done"} summary. Pass an AbortController signal to stop mid-run.
  enrichRun: async (worldId, { phase = 'all', count = null, layerId = null, rework = false, excludeNodeIds = null } = {}, onEvent, signal) => {
    const body = { phase, rework };
    if (count) body.count = count;
    if (layerId) body.layer_id = layerId;
    if (excludeNodeIds?.length) body.exclude_node_ids = excludeNodeIds;
    const res = await fetch(`${API}/api/world/${worldId}/enrich/run`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    });
    if (!res.ok || !res.body) {
      const err = await res.json().catch(() => ({}));
      throw new ApiError(res.status, err.detail || res.statusText);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let final = null;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let sep;
      while ((sep = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, sep);
        buf = buf.slice(sep + 2);
        const dataLine = block.split('\n').find((l) => l.startsWith('data:'));
        if (!dataLine) continue;
        const data = JSON.parse(dataLine.slice(5).trim());
        if (data.type === 'error') throw new ApiError(500, data.detail || 'enrichment run failed');
        if (data.type === 'done') final = data;
        else onEvent?.(data);
      }
    }
    if (!final) throw new ApiError(500, 'enrichment stream ended without a result');
    return final;
  },
  enrichCancel:           (worldId) => request(`/api/world/${worldId}/enrich/cancel`, { method: 'POST' }),
  // Site interiors (lazy per-location detail)
  expandWorldSite:        (worldId, nodeId, force = false) => request(`/api/world/${worldId}/site/${nodeId}/expand`, { method: 'POST', body: JSON.stringify({ force }) }),
  getWorldSites:          (worldId) => request(`/api/world/${worldId}/sites`),
  expandSessionSite:      (nodeId) => request('/api/world/session/expand-site', { method: 'POST', body: JSON.stringify({ node_id: nodeId }) }),
  // Debug / seed
  debugSeedWorld:         (seedPrompt, worldId = null, totalNodes = 60) => request('/api/world/debug/seed', { method: 'POST', body: JSON.stringify({ seed_prompt: seedPrompt, world_id: worldId, total_nodes: totalNodes }) }),
  debugSkipTo:            (stepId, worldId, totalNodes = 60) => request(`/api/world/debug/skip-to/${stepId}`, { method: 'POST', body: JSON.stringify({ world_id: worldId, total_nodes: totalNodes }) }),

  // Fog of War
  revealMapNode:          (nodeId) => request('/api/session/reveal-node', { method: 'POST', body: JSON.stringify({ node_id: nodeId }) }),

  // Character Builder
  listCharacters:           () => request('/api/character/list'),
  saveCharacter:            (data) => request('/api/character/save', { method: 'POST', body: JSON.stringify(data) }),
  loadCharacter:            (id) => request(`/api/character/load/${id}`),
  deleteCharacter:          (id) => request(`/api/character/${id}`, { method: 'DELETE' }),
  getCharacterModuleDefaults: (context = {}) =>
    request('/api/character/module-defaults', { method: 'POST', body: JSON.stringify({ context }) }),

  // Experimental terrain visualization
  generateTerrain:          (params) => request('/api/terrain/generate', { method: 'POST', body: JSON.stringify(params) }),

  // Underground/cave generation (single-shot; caves carve fast, no streaming).
  generateCaveTerrain:      (params) => request('/api/terrain/cave/generate', { method: 'POST', body: JSON.stringify(params) }),

  // Editable biome palettes (realistic + fantasy) for the colour editor.
  getTerrainPalette:        () => request('/api/terrain/palette'),

  // Fast biome-only re-derive on an already-generated run (no erosion/rivers).
  rederiveBiomes:           (runId, params) => request(`/api/terrain/${runId}/biomes`, { method: 'POST', body: JSON.stringify(params) }),

  // Secure LAN Diagnostic Bridge (loopback-only UI controls)
  getBridgeStatus:          () => request('/api/debug-bridge/local/status'),
  startBridgePairing:       () => request('/api/debug-bridge/local/pair/start', { method: 'POST' }),
  cancelBridgePairing:      () => request('/api/debug-bridge/local/pair/cancel', { method: 'POST' }),
  unpairBridgeDevice:       () => request('/api/debug-bridge/local/unpair', { method: 'POST' }),
  decideBridgeSession:      (requestId, approve, allowWrite = false) =>
    request('/api/debug-bridge/local/session/decide', {
      method: 'POST',
      body: JSON.stringify({ request_id: requestId, approve, allow_write: allowWrite }),
    }),
  setBridgeWriteMode:       (allowWrite) =>
    request('/api/debug-bridge/local/session/write-mode', {
      method: 'PUT',
      body: JSON.stringify({ allow_write: allowWrite }),
    }),
  disconnectBridgeSession:  () => request('/api/debug-bridge/local/session/disconnect', { method: 'POST' }),
  sendBridgeTelemetry:      (payload) =>
    request('/api/debug-bridge/local/client-telemetry', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // Streaming variant: invokes onFrame(frame) for each work-in-progress preview
  // and resolves with the final payload (run_id + full-res image URLs). Parses
  // Server-Sent Events off a POST body (EventSource can't POST params).
  generateTerrainStream: async (params, onFrame) => {
    const res = await fetch(`${API}/api/terrain/generate/stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(params),
    });
    if (!res.ok || !res.body) {
      const err = await res.json().catch(() => ({}));
      throw new ApiError(res.status, err.detail || res.statusText);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let final = null;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let sep;
      while ((sep = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, sep);
        buf = buf.slice(sep + 2);
        const dataLine = block.split('\n').find((l) => l.startsWith('data:'));
        if (!dataLine) continue;
        const data = JSON.parse(dataLine.slice(5).trim());
        if (data.type === 'frame') onFrame?.(data);
        else if (data.type === 'done') final = data;
        else if (data.type === 'error') throw new ApiError(500, data.detail || 'generation failed');
      }
    }
    if (!final) throw new ApiError(500, 'stream ended without a result');
    return final;
  },

  // Portable backup, changelog & Termux-to-Android migration
  getChangelog: ({ fromCommit, toCommit, limit } = {}) => {
    const params = new URLSearchParams();
    if (fromCommit) params.set('from_commit', fromCommit);
    if (toCommit) params.set('to_commit', toCommit);
    if (limit) params.set('limit', String(limit));
    const qs = params.toString();
    return request(`/api/changelog${qs ? `?${qs}` : ''}`);
  },
  getBackupInfo: () => request('/api/backup/info'),
  createMigrationToken: () => request('/api/backup/migration-token', { method: 'POST' }),
  importBackup: async (file) => {
    const res = await fetch(`${API}/api/backup/import`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/zip' },
      body: file,
    });
    if (!res.ok) {
      const error = await res.json().catch(() => ({}));
      throw new ApiError(res.status, formatErrorDetail(error.detail, res.statusText), error);
    }
    return res.json();
  },
};
