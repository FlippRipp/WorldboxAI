import { useEffect, useState } from 'react';

async function request(path, method = 'GET', body) {
  const response = await fetch(`/api/jev/${path}`, {
    method, headers: { 'Content-Type': 'application/json' },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || 'Could not update Jev settings.');
  return data;
}

const ROUTER_LABELS = { openrouter: 'OpenRouter', nanogpt: 'NanoGPT' };
const CONFIDENCE_OPTIONS = [
  { value: 'confident', label: 'Confident — require high certainty; fall back when unsure' },
  { value: 'moderate', label: 'Moderately confident — balanced (recommended)' },
  { value: 'always', label: 'Always — use Jev’s top choice unless unsupported or out of range' },
];

export default function JevSettings({ activeProvider = '' }) {
  const [config, setConfig] = useState(null);
  const [key, setKey] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const activeRouterLabel = ROUTER_LABELS[activeProvider] || '';
  useEffect(() => {
    request('config').then(setConfig).catch(e => setMessage(e.message));
  }, []);

  async function save(remove = false) {
    setBusy(true); setMessage('');
    try {
      const settings = { enabled: config.enabled, rpg_enabled: config.rpg_enabled,
        npc_enabled: config.npc_enabled, plot_enabled: config.plot_enabled,
        tts_enabled: config.tts_enabled, model: config.model,
        confidence_mode: config.confidence_mode || 'moderate' };
      const next = await request('config', 'PUT', {
        ...settings, ...(key ? { api_key: key } : {}),
        ...(remove ? { remove_api_key: true } : {}),
      });
      setConfig(next); setKey(''); setMessage('Jev settings saved.');
    } catch (e) { setMessage(e.message); }
    finally { setBusy(false); }
  }

  async function test() {
    setBusy(true); setMessage('Checking connection…');
    try {
      const result = await request('test', 'POST');
      setMessage(result.success ? `Connected: ${result.model}` : `Connection failed: ${result.message}`);
    } catch (e) { setMessage(e.message); }
    finally { setBusy(false); }
  }

  const canTest = config && (config.api_key_set || Boolean(activeRouterLabel)) && !key;

  return <section className="mb-6 p-4 rounded-xl bg-gray-800/50 border border-gray-700 space-y-3" aria-label="Jev decisions">
    <h3 className="text-lg font-semibold text-gray-100">Jev decisions</h3>
    <p className="text-sm text-gray-400">Speed up RPG rulings, NPC/Plot decisions, and TTS vocal emotions. Uncertain answers use your existing models. Storytelling keeps its current model.</p>
    <p className="text-xs text-gray-500">
      {activeRouterLabel && !config?.api_key_set
        ? `Using your active ${activeRouterLabel} connection automatically (or save a TypeSafe API key below to connect directly).`
        : 'Uses OpenRouter or NanoGPT automatically when active, or a direct TypeSafe API key below.'}
    </p>
    {config && <>
      <div className="flex flex-wrap gap-5 text-sm text-gray-200">
        {[['enabled', 'Enable Jev'], ['rpg_enabled', 'RPG decisions'], ['npc_enabled', 'NPC decisions'], ['plot_enabled', 'Plot decisions'], ['tts_enabled', 'TTS emotions']].map(([field, label]) =>
          <label key={field} className="flex items-center gap-2"><input type="checkbox" checked={config[field]} disabled={busy}
            onChange={e => setConfig({ ...config, [field]: e.target.checked })} />{label}</label>)}
      </div>
      <label className="block text-sm text-gray-300">Use Jev when
        <select value={config.confidence_mode || 'moderate'} disabled={busy}
          onChange={e => setConfig({ ...config, confidence_mode: e.target.value })}
          className="block mt-1 w-full bg-gray-900 border border-gray-700 rounded px-3 py-2 text-gray-200">
          {CONFIDENCE_OPTIONS.map(opt =>
            <option key={opt.value} value={opt.value}>{opt.label}</option>)}
        </select>
      </label>
      <label className="block text-sm text-gray-300">TypeSafe API key {activeRouterLabel && !config.api_key_set ? '(optional override)' : ''}
        <input type="password" autoComplete="new-password" value={key} disabled={busy} onChange={e => setKey(e.target.value)}
          placeholder={config.api_key_set ? 'Key saved — enter a replacement' : (activeRouterLabel ? `Using ${activeRouterLabel} — enter TypeSafe key only to override` : 'Enter your TypeSafe API key')}
          className="block mt-1 w-full bg-gray-900 border border-gray-700 rounded px-3 py-2 text-gray-200" />
      </label>
      <div className="flex flex-wrap gap-2">
        <button disabled={busy} onClick={() => save()} className="px-3 py-2 bg-purple-600 rounded text-sm disabled:opacity-40">Save Jev settings</button>
        <button disabled={busy || !canTest} onClick={test} className="px-3 py-2 bg-gray-700 rounded text-sm disabled:opacity-40">{config.api_key_set ? 'Test saved key' : 'Test connection'}</button>
        {config.api_key_set && <button disabled={busy} onClick={() => save(true)} className="px-3 py-2 bg-gray-700 rounded text-sm disabled:opacity-40">Remove key</button>}
      </div>
      <p className="text-xs text-gray-500">Handles both default and custom XP rules (0–50 XP; awards outside that range fall back to your existing judge). A connection test makes one small paid request.</p>
    </>}
    {message && <p role="status" className="text-sm text-gray-300">{message}</p>}
  </section>;
}
