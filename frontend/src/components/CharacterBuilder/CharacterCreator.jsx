import { useState, useEffect, useRef, useCallback } from 'react';
import { api } from '../../lib/api';
import { storage } from '../../lib/storage';
import { useBackTrap } from '../../hooks/useBackNavigation';
import CharacterModuleForm from './CharacterModuleForm';
import ModuleTogglePanel from '../shared/ModuleTogglePanel';
import ModuleInline from '../shared/ModuleInline';
import EditorAgentDrawer, { clearAgentChatStorage } from '../shared/EditorAgentDrawer';

// The in-progress form for a NEW character, mirrored to localStorage so it
// survives Android killing the backgrounded PWA (relaunching is a full
// reload). Editing an existing character reloads the server copy instead.
// Cleared on save and on backing out of the editor.
const DRAFT_KEY = 'wb_character_draft';

function readCharacterDraft() {
  try {
    return JSON.parse(storage.getItem(DRAFT_KEY) || 'null') || null;
  } catch {
    return null;
  }
}

function AutoTextarea({ value, onChange, disabled, minRows = 3, placeholder }) {
  const ref = useRef(null);
  const adjustHeight = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.max(el.scrollHeight, minRows * 24) + 'px';
  }, [minRows]);
  useEffect(() => { adjustHeight(); }, [value, adjustHeight]);
  return (
    <textarea
      ref={ref}
      value={value}
      onChange={onChange}
      onInput={adjustHeight}
      disabled={disabled}
      placeholder={placeholder}
      rows={minRows}
      className="w-full bg-gray-900 border border-gray-700 rounded-lg px-4 py-3 text-gray-200 focus:border-purple-500 focus:outline-none resize-none overflow-hidden whitespace-pre-wrap break-words"
    />
  );
}

export default function CharacterCreator({ onBack, onSaved, editCharacterId, initialData }) {
  // Read once per mount; only a new character restores from the draft.
  const [draft] = useState(() => (editCharacterId ? null : readCharacterDraft()));
  const [modules, setModules] = useState([]);
  const [moduleDefaults, setModuleDefaults] = useState({});
  const [loading, setLoading] = useState(false);
  const [agentOpen, setAgentOpen] = useState(false);

  // Generic generation context contributed by modules (e.g. wb_worldgen reports
  // { world_id }). Merged from each enabled module's character_context widget.
  const [moduleContext, setModuleContext] = useState(() => draft?.moduleContext || {});
  const [gender, setGender] = useState(draft?.gender || '');
  const [race, setRace] = useState(draft?.race || '');
  const [name, setName] = useState(draft?.name || '');
  const [shortAppearance, setShortAppearance] = useState(draft?.shortAppearance || '');
  const [fullAppearance, setFullAppearance] = useState(draft?.fullAppearance || '');
  const [concept, setConcept] = useState(draft?.concept || '');
  const [backstory, setBackstory] = useState(draft?.backstory || '');
  const [moduleData, setModuleData] = useState(() => draft?.moduleData || {});
  const [saveId, setSaveId] = useState(draft?.saveId || '');
  const [enabledModules, setEnabledModules] = useState(() => new Set(draft?.enabledModules || []));

  useEffect(() => {
    api.getModules()
      .then(data => {
        const mods = data.modules || [];
        setModules(mods);
        // Default: enable every module that contributes to character creation —
        // either a module-data form (character_creation) or a generation-context
        // widget (character_context, e.g. the world picker). A restored draft
        // keeps its own toggle choices instead.
        if (!draft?.enabledModules) {
          setEnabledModules(new Set(
            mods.filter(m => m.has_character_creation || m.character_context).map(m => m.id)
          ));
        }
      })
      .catch(() => {});
  }, []);

  // Mirror the new-character form to the draft as it changes. Written even
  // while pristine (module defaults land immediately anyway); restoring an
  // empty draft is indistinguishable from a fresh form, and save/back clear it.
  useEffect(() => {
    if (editCharacterId) return;
    storage.setItem(DRAFT_KEY, JSON.stringify({
      moduleContext,
      gender,
      race,
      name,
      shortAppearance,
      fullAppearance,
      concept,
      backstory,
      moduleData,
      saveId,
      enabledModules: Array.from(enabledModules),
    }));
  }, [editCharacterId, moduleContext, gender, race, name, shortAppearance,
    fullAppearance, concept, backstory, moduleData, saveId, enabledModules]);

  // Backing out of an existing character's edit must not clear an unrelated
  // new-character draft.
  const clearDraft = () => {
    if (!editCharacterId) {
      storage.removeItem(DRAFT_KEY);
      clearAgentChatStorage('wb_agent_chat:character:new');
    }
  };

  const handleBack = () => {
    setAgentOpen(false);
    clearDraft();
    onBack?.();
  };

  useBackTrap(true, handleBack);

  const toggleModule = (modId, on) => {
    // Note: moduleData is intentionally retained when a module is disabled, so
    // re-enabling restores any values the user already entered.
    setEnabledModules(prev => {
      const next = new Set(prev);
      if (on) next.add(modId); else next.delete(modId);
      return next;
    });
  };

  useEffect(() => {
    if (initialData && editCharacterId) {
      setModuleContext(initialData.context || (initialData.world_id ? { world_id: initialData.world_id } : {}));
      setGender(initialData.gender || '');
      setRace(initialData.race || '');
      setName(initialData.name || '');
      setShortAppearance(initialData.short_appearance || '');
      setFullAppearance(initialData.full_appearance || '');
      setModuleData(initialData.module_data || {});
      setBackstory(initialData.module_data?.wb_core_rpg?.backstory || '');
      setSaveId(initialData.id || '');
    }
  }, [initialData, editCharacterId]);

  useEffect(() => {
    api.getCharacterModuleDefaults(moduleContext)
      .then(data => {
        setModuleDefaults(data.module_defaults || {});
        if (!editCharacterId) {
          const combined = {};
          for (const modId of Object.keys(data.module_defaults || {})) {
            combined[modId] = data.module_defaults[modId];
          }
          if (Object.keys(combined).length > 0) {
            setModuleData(prev => Object.keys(prev).length === 0 ? combined : prev);
          }
        }
      })
      .catch(() => {});
  }, [JSON.stringify(moduleContext), editCharacterId]);

  const handleSave = async () => {
    if (!name.trim()) {
      alert('Please enter a name for your character.');
      return;
    }
    setLoading(true);
    try {
      const characterId = saveId || name.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '');
      const result = await api.saveCharacter({
        id: characterId,
        name: name.trim(),
        gender: gender.trim(),
        race: race.trim(),
        short_appearance: shortAppearance.trim(),
        full_appearance: fullAppearance.trim(),
        context: moduleContext,
        module_data: moduleData,
      });
      if (result.saved) {
        clearDraft();
        onSaved?.();
      }
    } catch (e) {
      alert('Failed to save character: ' + e.message);
    } finally {
      setLoading(false);
    }
  };

  const handleModuleChange = (modId, data) => {
    setModuleData(prev => ({ ...prev, [modId]: { ...prev[modId], ...data } }));
  };

  const characterModules = modules.filter(m => m.has_character_creation && enabledModules.has(m.id));

  const characterAgentDraft = {
    name,
    gender,
    race,
    short_appearance: shortAppearance,
    full_appearance: fullAppearance,
    concept,
    backstory,
    enabled_modules: Array.from(enabledModules),
    module_context: moduleContext || {},
    module_data: moduleData || {},
  };

  const applyCharacterAgentDraft = (nextDraft) => {
    if (!nextDraft) return;
    if (nextDraft.name !== undefined) setName(nextDraft.name);
    if (nextDraft.gender !== undefined) setGender(nextDraft.gender);
    if (nextDraft.race !== undefined) setRace(nextDraft.race);
    if (nextDraft.short_appearance !== undefined) setShortAppearance(nextDraft.short_appearance);
    if (nextDraft.full_appearance !== undefined) setFullAppearance(nextDraft.full_appearance);
    if (nextDraft.concept !== undefined) setConcept(nextDraft.concept);
    if (nextDraft.backstory !== undefined) setBackstory(nextDraft.backstory);
    if (Array.isArray(nextDraft.enabled_modules)) {
      setEnabledModules(new Set(nextDraft.enabled_modules));
    }
    if (nextDraft.module_context !== undefined) {
      setModuleContext(nextDraft.module_context || {});
    }
    if (nextDraft.module_data !== undefined) {
      setModuleData(nextDraft.module_data || {});
      if (nextDraft.backstory === undefined && nextDraft.module_data?.wb_core_rpg?.backstory !== undefined) {
        setBackstory(nextDraft.module_data.wb_core_rpg.backstory);
      }
    }
  };

  return (
    <div className={`min-h-dvh bg-gradient-to-br from-gray-950 via-gray-900 to-gray-950 flex flex-col p-4 sm:p-6 transition-all ${agentOpen ? 'lg:pr-[460px] xl:pr-[500px]' : ''}`}>
      <div className="w-full max-w-2xl mx-auto space-y-5 sm:space-y-6">
        <div className="flex items-center justify-between gap-2">
          <button
            onClick={handleBack}
            className="min-h-11 flex items-center gap-2 text-gray-400 hover:text-gray-200 transition-colors"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 19l-7-7 7-7" />
            </svg>
            Back
          </button>
          <div className="flex items-center gap-2 sm:gap-3 min-w-0">
            <button
              type="button"
              onClick={() => setAgentOpen((v) => !v)}
              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-sm transition-colors shrink-0 ${
                agentOpen
                  ? 'border-purple-500 bg-purple-900/40 text-purple-200'
                  : 'border-gray-700 bg-gray-800 hover:bg-gray-700 text-gray-300'
              }`}
              title="Open conversational Agent to discuss and edit character fields"
            >
              <span>💬</span>
              <span>Agent</span>
            </button>
            <ModuleTogglePanel
              modules={modules.filter(m => m.has_character_creation || m.character_context)}
              enabled={enabledModules}
              onToggle={toggleModule}
              label="Modules"
            />
            <h2 className="text-lg sm:text-xl font-bold text-gray-100 truncate">
              {editCharacterId ? 'Edit Character' : 'New Character'}
            </h2>
          </div>
        </div>

        {/* Generation-context widgets contributed by enabled modules (e.g.
            wb_worldgen's world picker). Each reports a context fragment that is
            merged into moduleContext and threaded into the editor. */}
        {modules
          .filter((m) => m.character_context && enabledModules.has(m.id))
          .map((m) => (
            <ModuleInline
              key={m.id}
              modId={m.id}
              file={m.character_context.screen}
              value={moduleContext}
              onContext={(frag) => setModuleContext((prev) => ({ ...prev, ...frag }))}
            />
          ))}

        <div className="bg-gray-800/60 border border-gray-700 rounded-xl p-4 sm:p-6 space-y-4">
          <h3 className="text-lg font-semibold text-gray-200">Basic Info</h3>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-sm font-medium text-gray-400 mb-1">
                Gender <span className="text-gray-600 text-xs">(optional)</span>
              </label>
              <input
                type="text"
                value={gender}
                onChange={(e) => setGender(e.target.value)}
                placeholder="e.g. female, male, non-binary..."
                className="w-full min-w-0 bg-gray-900 border border-gray-700 rounded-lg px-4 py-2.5 text-gray-200 focus:border-purple-500 focus:outline-none"
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-400 mb-1">
                Race <span className="text-gray-600 text-xs">(optional)</span>
              </label>
              <input
                type="text"
                value={race}
                onChange={(e) => setRace(e.target.value)}
                placeholder="e.g. elf, dwarf, human..."
                className="w-full min-w-0 bg-gray-900 border border-gray-700 rounded-lg px-4 py-2.5 text-gray-200 focus:border-purple-500 focus:outline-none"
              />
            </div>
          </div>

          <div>
            <label className="block text-sm font-medium text-gray-400 mb-1">Name</label>
            <input
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Enter a name or ask the Agent to propose one..."
              className="w-full min-w-0 bg-gray-900 border border-gray-700 rounded-lg px-4 py-2.5 text-gray-200 focus:border-purple-500 focus:outline-none"
            />
          </div>
        </div>

        <div className="bg-gray-800/60 border border-gray-700 rounded-xl p-4 sm:p-6 space-y-4">
          <h3 className="text-lg font-semibold text-gray-200">Appearance</h3>

          <div>
            <label className="block text-sm font-medium text-gray-400 mb-1">Short Description</label>
            <AutoTextarea
              value={shortAppearance}
              onChange={(e) => setShortAppearance(e.target.value)}
              placeholder="e.g. tall elf with silver hair and piercing green eyes, always wears a dark cloak..."
            />
          </div>

          <div>
            <label className="block text-sm font-medium text-gray-400 mb-1">Full Appearance</label>
            <AutoTextarea
              value={fullAppearance}
              onChange={(e) => setFullAppearance(e.target.value)}
              minRows={4}
              placeholder="Detailed physical appearance — write manually or ask the Agent to expand your short description..."
            />
          </div>
        </div>

        {characterModules.length > 0 && (
          <>
            <div className="bg-gray-800/60 border border-gray-700 rounded-xl p-4 sm:p-6 space-y-4">
              <h3 className="text-lg font-semibold text-gray-200">Character Concept</h3>
              <p className="text-xs text-gray-500">Describe who your character is and what they are capable of. Edit fields below manually or chat with the Agent to build stats, skills, and backstory.</p>

              <AutoTextarea
                value={concept}
                onChange={(e) => setConcept(e.target.value)}
                placeholder="e.g. A grizzled war veteran who relies on brute force and intimidation, but struggled with book learning. Years on the battlefield made them tough but wary of strangers..."
                minRows={3}
              />

              <div>
                <label className="block text-sm font-medium text-gray-400 mb-1">Backstory</label>
                <AutoTextarea
                  value={backstory}
                  onChange={(e) => {
                    setBackstory(e.target.value);
                    setModuleData(prev => ({
                      ...prev,
                      wb_core_rpg: { ...prev.wb_core_rpg, backstory: e.target.value },
                    }));
                  }}
                  minRows={3}
                  placeholder="Character backstory — write manually or ask the Agent to draft one..."
                />
              </div>
            </div>

            <div className="bg-gray-800/60 border border-gray-700 rounded-xl p-4 sm:p-6 space-y-4">
              <h3 className="text-lg font-semibold text-gray-200">Modules</h3>
              {characterModules.map(mod => (
                <CharacterModuleForm
                  key={mod.id}
                  modId={mod.id}
                  value={moduleData[mod.id]}
                  onChange={(data) => handleModuleChange(mod.id, data)}
                  context={moduleContext}
                />
              ))}
            </div>
          </>
        )}

        {characterModules.length === 0 && (
          <div className="text-center text-gray-500 py-8">
            <p>No character modules loaded.</p>
          </div>
        )}

        <div className="flex justify-end">
          <button
            onClick={handleSave}
            disabled={loading || !name.trim()}
            className="px-6 py-3 bg-purple-600 hover:bg-purple-500 disabled:opacity-50 rounded-lg font-medium text-lg transition-colors flex items-center gap-2"
          >
            {loading && (
              <span className="inline-block w-5 h-5 border-2 border-white/30 border-t-white rounded-full animate-spin" />
            )}
            {loading ? 'Saving...' : 'Save Character'}
          </button>
        </div>
      </div>

      <EditorAgentDrawer
        isOpen={agentOpen}
        onClose={() => setAgentOpen(false)}
        surface="character"
        title="Character Agent"
        subtitle={name ? `Editing: ${name}` : (editCharacterId ? 'Edit Character' : 'New Character')}
        storageKey={`wb_agent_chat:character:${editCharacterId || 'new'}`}
        draft={characterAgentDraft}
        onApplyDraft={applyCharacterAgentDraft}
      />
    </div>
  );
}
