import { useEffect, useRef, useState } from 'react';
import { api } from '../../lib/api';

export default function BackupSettings() {
  const [info, setInfo] = useState(null);
  const [loading, setLoading] = useState(true);
  const [includeSecrets, setIncludeSecrets] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [transferCode, setTransferCode] = useState(null);
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000));
  const [androidInfo, setAndroidInfo] = useState(null);
  const fileInputRef = useRef(null);

  const loadInfo = async () => {
    try {
      const data = await api.getBackupInfo();
      setInfo(data);
      setError('');
    } catch (e) {
      setError(e.message || 'Could not load backup summary');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadInfo();
    if (typeof window !== 'undefined' && window.WorldBoxAndroid) {
      try {
        const raw = window.WorldBoxAndroid.getAppInfo?.();
        if (raw) setAndroidInfo(JSON.parse(raw));
      } catch {
        setAndroidInfo({ available: true });
      }
    }
  }, []);

  const codeExpiresAt = transferCode?.expires_at || 0;
  useEffect(() => {
    if (!codeExpiresAt) return undefined;
    const id = setInterval(() => {
      const current = Math.floor(Date.now() / 1000);
      setNowSec(current);
      if (current >= codeExpiresAt) {
        setTransferCode(null);
      }
    }, 1000);
    return () => clearInterval(id);
  }, [codeExpiresAt]);

  const handleExport = () => {
    const params = new URLSearchParams({
      include_secrets: includeSecrets ? 'true' : 'false',
    });
    const url = `/api/backup/export?${params.toString()}`;
    const a = document.createElement('a');
    a.href = url;
    a.download = '';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setNotice('Backup download started. Save the .zip somewhere safe or import it into the Android app.');
  };

  const handleImportFile = async (ev) => {
    const file = ev.target.files?.[0];
    ev.target.value = '';
    if (!file) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const res = await api.importBackup(file);
      setNotice(
        `Restored ${res.files_restored} files (${res.summary?.saves ?? 0} saves, ${res.summary?.worlds ?? 0} worlds). Reloading…`
      );
      await loadInfo();
      setTimeout(() => {
        if (window.WorldBoxAndroid?.restartEngine) {
          window.WorldBoxAndroid.restartEngine();
        } else {
          window.location.reload();
        }
      }, 1200);
    } catch (e) {
      setError(e.message || 'Failed to import backup');
    } finally {
      setBusy(false);
    }
  };

  const handleGenerateCode = async () => {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const data = await api.createMigrationToken();
      setNowSec(Math.floor(Date.now() / 1000));
      setTransferCode(data);
    } catch (e) {
      setError(e.message || 'Could not generate transfer code');
    } finally {
      setBusy(false);
    }
  };

  const summary = info?.summary;
  const remaining = codeExpiresAt ? Math.max(0, codeExpiresAt - nowSec) : 0;

  return (
    <div className="space-y-4">
      {error && (
        <div className="p-3 rounded-lg bg-red-950/60 border border-red-800 text-red-200 text-sm">
          {error}
        </div>
      )}
      {notice && (
        <div className="p-3 rounded-lg bg-emerald-950/60 border border-emerald-800 text-emerald-200 text-sm">
          {notice}
        </div>
      )}

      {/* Local Data Summary */}
      <div className="bg-gray-900/60 border border-gray-800 rounded-xl p-4 space-y-3">
        <div className="flex items-center justify-between">
          <div>
            <h4 className="text-sm font-semibold text-gray-100">Full Portable Backup</h4>
            <p className="text-xs text-gray-400">
              Saves, worlds, characters, lorebooks, scenarios, prompt presets, custom modules, theme, and provider settings in one `.zip`.
            </p>
          </div>
        </div>

        {loading ? (
          <p className="text-xs text-gray-500 animate-pulse">Scanning local data…</p>
        ) : summary ? (
          <div className="grid grid-cols-2 sm:grid-cols-6 gap-2 text-center">
            {[
              ['Saves', summary.saves],
              ['Worlds', summary.worlds],
              ['Characters', summary.characters],
              ['Lorebooks', summary.lorebooks],
              ['Scenarios', summary.scenarios],
              ['Custom Mods', summary.custom_modules ?? 0],
            ].map(([label, val]) => (
              <div key={label} className="bg-gray-950/70 border border-gray-800 rounded-lg py-2 px-2">
                <div className="text-base font-bold text-purple-300">{val}</div>
                <div className="text-[11px] text-gray-500">{label}</div>
              </div>
            ))}
          </div>
        ) : null}

        <label className="flex items-center gap-2 text-xs text-gray-300 select-none cursor-pointer">
          <input
            type="checkbox"
            checked={includeSecrets}
            onChange={(e) => setIncludeSecrets(e.target.checked)}
            className="accent-purple-500"
          />
          Include API keys &amp; `.env` (recommended when migrating to the Android app)
        </label>

        <div className="flex flex-wrap gap-2 pt-1">
          <button
            onClick={handleExport}
            disabled={busy}
            className="min-h-10 px-4 py-2 bg-purple-600 hover:bg-purple-500 text-white rounded-lg text-sm font-medium transition-colors disabled:opacity-50"
          >
            Export Full Backup (.zip)
          </button>

          <button
            onClick={() => fileInputRef.current?.click()}
            disabled={busy}
            className="min-h-10 px-4 py-2 bg-gray-800 hover:bg-gray-700 border border-gray-700 text-gray-200 rounded-lg text-sm font-medium transition-colors disabled:opacity-50"
          >
            {busy ? 'Restoring…' : 'Import Backup (.zip)'}
          </button>
          <input
            ref={fileInputRef}
            type="file"
            accept=".zip,application/zip"
            className="hidden"
            onChange={handleImportFile}
          />
        </div>
      </div>

      {/* Live Termux -> Android App Transfer */}
      {!info?.android && (
        <div className="bg-gray-900/60 border border-gray-800 rounded-xl p-4 space-y-3">
          <div>
            <h4 className="text-sm font-semibold text-gray-100">Migrate to Android App (Direct Transfer)</h4>
            <p className="text-xs text-gray-400">
              Running WorldBox in Termux on your phone? Generate a one-time 6-digit code, leave Termux running, and open the WorldBox Android app to pull all saves &amp; settings directly over localhost.
            </p>
          </div>

          {transferCode && remaining > 0 ? (
            <div className="flex flex-col sm:flex-row sm:items-center gap-3 bg-gray-950/80 border border-purple-700/60 rounded-lg p-3">
              <div className="font-mono text-2xl tracking-[0.25em] font-bold text-purple-300">
                {transferCode.code.slice(0, 3)} {transferCode.code.slice(3)}
              </div>
              <div className="text-xs text-gray-400 flex-1">
                Expires in {Math.floor(remaining / 60)}:{String(remaining % 60).padStart(2, '0')} · Single-use
              </div>
              <button
                onClick={handleGenerateCode}
                disabled={busy}
                className="px-3 py-1.5 bg-gray-800 hover:bg-gray-700 text-gray-300 rounded text-xs"
              >
                New Code
              </button>
            </div>
          ) : (
            <button
              onClick={handleGenerateCode}
              disabled={busy}
              className="min-h-10 px-4 py-2 bg-gray-800 hover:bg-gray-700 border border-purple-600/50 text-purple-200 rounded-lg text-sm font-medium transition-colors disabled:opacity-50"
            >
              Generate 6-Digit Transfer Code
            </button>
          )}
        </div>
      )}

      {/* Native Android App & Auto-Update Controls */}
      {androidInfo && (
        <div className="bg-gray-900/60 border border-purple-800/50 rounded-xl p-4 space-y-3">
          <div>
            <h4 className="text-sm font-semibold text-gray-100">Android App &amp; Auto-Updates</h4>
            <p className="text-xs text-gray-400">
              Updates automatically on launch whenever new code is pushed to <code className="text-purple-300">main</code>.
            </p>
          </div>
          <div className="text-xs text-gray-300 space-y-1 font-mono bg-gray-950/70 border border-gray-800 rounded-lg p-3">
            <div>APK version: {androidInfo.apkVersionName || '1.0'} (code {androidInfo.apkVersionCode ?? 1})</div>
            <div>Active build: {(androidInfo.otaCommit || info?.ota_commit || 'bundled').slice(0, 12)}</div>
          </div>
          <div className="flex flex-wrap gap-2">
            <button
              onClick={() => window.WorldBoxAndroid?.checkForUpdatesNow?.()}
              className="min-h-10 px-4 py-2 bg-purple-600 hover:bg-purple-500 text-white rounded-lg text-sm font-medium transition-colors"
            >
              Check for Updates &amp; Restart
            </button>
            <button
              onClick={() => window.dispatchEvent(new CustomEvent('wb:open-changelog'))}
              className="min-h-10 px-4 py-2 bg-gray-800 hover:bg-gray-700 border border-gray-700 text-gray-200 rounded-lg text-sm font-medium transition-colors"
            >
              What&apos;s New
            </button>
            <button
              onClick={() => window.WorldBoxAndroid?.openTermuxMigration?.()}
              className="min-h-10 px-4 py-2 bg-gray-800 hover:bg-gray-700 border border-gray-700 text-gray-200 rounded-lg text-sm font-medium transition-colors"
            >
              Import from Termux
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
