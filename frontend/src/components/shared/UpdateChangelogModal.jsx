import { useCallback, useEffect, useState } from 'react';
import { api } from '../../lib/api';
import { useBackTrap } from '../../hooks/useBackNavigation';

const LAST_SEEN_COMMIT_KEY = 'wb_last_seen_ota_commit';

function formatCommitDate(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

function readLastSeenCommit() {
  try {
    return window.localStorage.getItem(LAST_SEEN_COMMIT_KEY) || '';
  } catch {
    return '';
  }
}

function writeLastSeenCommit(sha) {
  if (!sha) return;
  try {
    window.localStorage.setItem(LAST_SEEN_COMMIT_KEY, sha);
  } catch {
    // Ignore storage errors (private mode / quota).
  }
}

export default function UpdateChangelogModal() {
  const [open, setOpen] = useState(false);
  const [manual, setManual] = useState(false);
  const [loading, setLoading] = useState(false);
  const [currentCommit, setCurrentCommit] = useState('');
  const [prevCommit, setPrevCommit] = useState('');
  const [changelog, setChangelog] = useState(null);

  const dismiss = useCallback(() => {
    if (currentCommit) {
      writeLastSeenCommit(currentCommit);
    }
    setOpen(false);
  }, [currentCommit]);

  useBackTrap(open, dismiss);

  const loadAndShow = useCallback(async ({ fromCommit = '', toCommit = '', isManual = false }) => {
    setManual(isManual);
    setPrevCommit(fromCommit);
    if (toCommit) setCurrentCommit(toCommit);
    setLoading(true);
    setOpen(true);
    try {
      const data = await api.getChangelog({
        fromCommit: fromCommit || undefined,
        toCommit: toCommit || undefined,
        limit: isManual ? 12 : fromCommit ? 15 : 5,
      });
      setChangelog(data);
    } catch {
      setChangelog({
        from_commit: fromCommit,
        to_commit: toCommit || 'main',
        commits: [],
        total_commits: 0,
        compare_url: 'https://github.com/FlippRipp/WorldboxAI/commits/main',
        offline: true,
      });
    } finally {
      setLoading(false);
    }
  }, []);

  // Automatic check once on startup: pop up whenever the running OTA commit changed.
  useEffect(() => {
    let cancelled = false;
    api.getHealth()
      .then((health) => {
        if (cancelled) return;
        const sha = (health?.ota_commit || '').trim();
        if (!sha) return;
        setCurrentCommit(sha);
        const prev = readLastSeenCommit();
        if (prev === sha) return;
        loadAndShow({ fromCommit: prev, toCommit: sha, isManual: false });
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [loadAndShow]);

  // Allow Settings -> Backup & App ("What's New") to open the popup anytime.
  useEffect(() => {
    const onOpen = () => {
      const sha = currentCommit || readLastSeenCommit() || '';
      loadAndShow({ fromCommit: '', toCommit: sha, isManual: true });
    };
    window.addEventListener('wb:open-changelog', onOpen);
    return () => window.removeEventListener('wb:open-changelog', onOpen);
  }, [currentCommit, loadAndShow]);

  if (!open) return null;

  const commits = changelog?.commits || [];
  const toShort = (changelog?.to_commit || currentCommit || 'main').slice(0, 7);
  const fromShort = (changelog?.from_commit || prevCommit || '').slice(0, 7);
  const heading = manual ? "What's New in WorldBox" : 'WorldBox Updated';

  return (
    <div
      className="fixed inset-0 z-[70] flex items-end sm:items-center justify-center bg-black/65 backdrop-blur-[2px] p-3 sm:p-4"
      role="dialog"
      aria-modal="true"
      aria-label={heading}
      onClick={(e) => {
        if (e.target === e.currentTarget) dismiss();
      }}
    >
      <div className="bg-gray-900 border border-purple-500/40 rounded-2xl shadow-2xl w-full max-w-md max-h-[78dvh] flex flex-col overflow-hidden">
        {/* Header */}
        <div className="px-4 py-3.5 border-b border-gray-800 bg-gradient-to-r from-purple-950/60 via-gray-900 to-gray-900 flex items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="text-base" aria-hidden="true">✨</span>
              <h3 className="text-base font-bold text-gray-100 truncate">{heading}</h3>
            </div>
            <div className="mt-0.5 flex items-center gap-1.5 text-[11px] font-mono text-purple-300/90">
              {fromShort && fromShort !== toShort ? (
                <span>{fromShort} → {toShort}</span>
              ) : (
                <span>build {toShort}</span>
              )}
              {!loading && commits.length > 0 && (
                <span className="text-gray-400 font-sans">
                  · {changelog?.total_commits || commits.length}{' '}
                  {(changelog?.total_commits || commits.length) === 1 ? 'change' : 'changes'}
                </span>
              )}
            </div>
          </div>
          <button
            onClick={dismiss}
            className="min-h-10 min-w-10 flex items-center justify-center rounded-lg text-gray-400 hover:text-white hover:bg-gray-800 text-xl leading-none"
            aria-label="Close update notes"
          >
            &times;
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-4 py-3 space-y-2.5">
          {loading ? (
            <div className="py-6 text-center text-xs text-gray-400 animate-pulse">
              Loading what changed…
            </div>
          ) : commits.length > 0 ? (
            commits.map((c) => (
              <div
                key={c.sha || c.title}
                className="bg-gray-950/70 border border-gray-800/90 rounded-xl p-3 space-y-1"
              >
                <div className="text-sm font-medium text-gray-100 leading-snug">
                  {c.title}
                </div>
                {c.body && (
                  <p className="text-xs text-gray-400 whitespace-pre-line leading-relaxed line-clamp-4">
                    {c.body}
                  </p>
                )}
                <div className="flex items-center gap-2 text-[11px] text-gray-500 pt-0.5">
                  {c.short_sha && <span className="font-mono text-purple-400/80">{c.short_sha}</span>}
                  {c.date && <span>· {formatCommitDate(c.date)}</span>}
                </div>
              </div>
            ))
          ) : (
            <div className="py-4 text-center space-y-1.5">
              <p className="text-sm text-gray-200">
                Updated to build <span className="font-mono text-purple-300">{toShort}</span>.
              </p>
              <p className="text-xs text-gray-500">
                {changelog?.offline
                  ? "Couldn't fetch commit notes right now — you can view the full history on GitHub."
                  : 'No additional commit details found for this range.'}
              </p>
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="px-4 py-3 border-t border-gray-800 bg-gray-950/60 flex items-center justify-between gap-3">
          {changelog?.compare_url ? (
            <a
              href={changelog.compare_url}
              target="_blank"
              rel="noreferrer"
              className="text-xs text-purple-400 hover:text-purple-300 hover:underline"
            >
              View on GitHub ↗
            </a>
          ) : (
            <span />
          )}
          <button
            onClick={dismiss}
            className="min-h-10 px-4 py-2 bg-purple-600 hover:bg-purple-500 text-white rounded-lg text-sm font-medium transition-colors"
          >
            Got it
          </button>
        </div>
      </div>
    </div>
  );
}
