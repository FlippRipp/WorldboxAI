import { useState, useEffect, useRef, useCallback } from 'react';
import { api } from '../../lib/api';
import { storage } from '../../lib/storage';
import { computeLineDiff, revertDraftChange } from '../../lib/editorDiff';
import { useBackTrap } from '../../hooks/useBackNavigation';
import MarkdownRenderer from './MarkdownRenderer';

const MAX_UNDO_STACK = 25;

const SURFACE_WELCOME = {
  scenario: {
    intro:
      'Discuss your scenario setup, inspect built-in module prompts (like the skill menu), or ask me to edit fields directly on your draft. Nothing is saved to disk until you click **Save Scenario**.',
    chips: [
      'Explain what the Core RPG skill prompts do right now',
      'Review my scenario description and opening prompt',
      'Tune the skill menu prompts to fit this setting',
    ],
  },
  new_story: {
    intro:
      'Discuss your new story setup, compare scenarios/worlds/characters, or ask me to customize modules and prompts before clicking **Create**.',
    chips: [
      'Review how my selected scenario and module prompts fit together',
      'Suggest tweaks to the skill menu for this story',
      'Recommend Plot Likes/Dislikes for this setup',
    ],
  },
  story_settings: {
    intro:
      'Discuss how this ongoing story is going, inspect recent turns, or ask me to adjust style, active modules, and unlocked module prompts on your draft before you click **Save**.',
    chips: [
      'Read recent story turns and review current skill prompts',
      'Adjust narrative voice or pacing for where the story is now',
      'Check what settings or instructions are locked here',
    ],
  },
  character: {
    intro:
      'Brainstorm or refine this character’s identity, appearance, backstory, stats, and starting skills — or inspect a saved scenario to tailor them for it. Nothing saves until you click **Save Character**.',
    chips: [
      'Build stats and starting skills from my concept',
      'Expand my short appearance into a physical description',
      'Check saved scenarios and tailor this character for one',
    ],
  },
};

function cloneObj(val) {
  if (val == null) return val;
  if (typeof structuredClone === 'function') return structuredClone(val);
  return JSON.parse(JSON.stringify(val));
}

function loadChatState(storageKey) {
  if (!storageKey) return { messages: [], undoStack: [] };
  try {
    const raw = storage.getItem(storageKey);
    if (!raw) return { messages: [], undoStack: [] };
    const parsed = JSON.parse(raw);
    return {
      messages: Array.isArray(parsed?.messages) ? parsed.messages : [],
      undoStack: Array.isArray(parsed?.undoStack) ? parsed.undoStack : [],
    };
  } catch {
    return { messages: [], undoStack: [] };
  }
}

function persistChatState(storageKey, messages, undoStack) {
  if (!storageKey) return;
  const trimmedUndo = undoStack.slice(-MAX_UNDO_STACK);
  for (let keepUndo = trimmedUndo.length; keepUndo >= 0; keepUndo -= 5) {
    try {
      storage.setItem(
        storageKey,
        JSON.stringify({ messages, undoStack: keepUndo > 0 ? trimmedUndo.slice(-keepUndo) : [] })
      );
      return;
    } catch {
      // Retry with fewer snapshots if localStorage is near quota.
    }
  }
  try {
    storage.setItem(storageKey, JSON.stringify({ messages: messages.slice(-20), undoStack: [] }));
  } catch {
    // Ignore if storage is completely unavailable.
  }
}

export function clearAgentChatStorage(storageKey) {
  if (!storageKey) return;
  try {
    storage.removeItem(storageKey);
  } catch {
    // Ignore storage errors.
  }
}

function ChangeDiffCard({ change, defaultExpanded, onRevert }) {
  const [expanded, setExpanded] = useState(defaultExpanded);
  const isDiffable = change.kind === 'multiline' || change.kind === 'skill';
  const diffLines = isDiffable && expanded
    ? computeLineDiff(change.before_display, change.after_display)
    : [];

  return (
    <div className="rounded-lg border border-gray-700/80 bg-gray-900/70 p-2 text-xs space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <span className="font-medium text-gray-200 truncate">{change.label}</span>
        <div className="flex items-center gap-1.5 shrink-0">
          {isDiffable && (
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              className="px-1.5 py-0.5 rounded border border-gray-700 text-[11px] text-gray-400 hover:text-gray-200 hover:bg-gray-800 transition-colors"
            >
              {expanded ? 'Hide diff' : 'Diff'}
            </button>
          )}
          <button
            type="button"
            disabled={!!change.reverted}
            onClick={onRevert}
            className={`px-2 py-0.5 rounded border text-[11px] transition-colors ${
              change.reverted
                ? 'border-gray-700 text-gray-500 bg-gray-800/40 cursor-default'
                : 'border-amber-700/60 text-amber-300 bg-amber-950/30 hover:bg-amber-900/40'
            }`}
          >
            {change.reverted ? 'Reverted' : 'Revert'}
          </button>
        </div>
      </div>

      {!isDiffable && (
        <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
          <span className="px-1.5 py-0.5 rounded bg-red-950/50 text-red-300 line-through break-all">
            {change.before_display}
          </span>
          <span className="text-gray-500">→</span>
          <span className="px-1.5 py-0.5 rounded bg-emerald-950/50 text-emerald-300 break-all">
            {change.after_display}
          </span>
        </div>
      )}

      {isDiffable && expanded && (
        <pre className="rounded bg-gray-950/80 border border-gray-800 p-2 overflow-x-auto text-[11px] leading-relaxed font-mono whitespace-pre-wrap break-words max-h-60 overflow-y-auto book-scroll">
          {diffLines.map((op, idx) => (
            <div
              key={idx}
              className={
                op.type === 'remove'
                  ? 'bg-red-950/60 text-red-300 px-1 -mx-1'
                  : op.type === 'add'
                    ? 'bg-emerald-950/60 text-emerald-300 px-1 -mx-1'
                    : 'text-gray-400'
              }
            >
              {op.type === 'remove' ? '- ' : op.type === 'add' ? '+ ' : '  '}
              {op.text}
            </div>
          ))}
        </pre>
      )}
    </div>
  );
}

export default function EditorAgentDrawer({
  isOpen,
  onClose,
  surface,
  title = 'Editor Agent',
  subtitle = 'Discuss or edit fields in your unsaved draft',
  storageKey,
  draft,
  meta = {},
  onApplyDraft,
  zIndexClass = 'z-50',
}) {
  const [messages, setMessages] = useState(() => loadChatState(storageKey).messages);
  const [undoStack, setUndoStack] = useState(() => loadChatState(storageKey).undoStack);
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [errorState, setErrorState] = useState(null);

  const activeStorageKeyRef = useRef(storageKey);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const metaRef = useRef(meta);
  metaRef.current = meta;
  const scrollRef = useRef(null);
  const inputRef = useRef(null);

  useBackTrap(isOpen, onClose);

  // Hydrate conversation state whenever storageKey switches (e.g. different scenario/save).
  useEffect(() => {
    if (activeStorageKeyRef.current === storageKey) return;
    const loaded = loadChatState(storageKey);
    activeStorageKeyRef.current = storageKey;
    setMessages(loaded.messages);
    setUndoStack(loaded.undoStack);
    setErrorState(null);
  }, [storageKey]);

  // Persist conversation + undo stack to localStorage.
  useEffect(() => {
    if (activeStorageKeyRef.current !== storageKey) return;
    persistChatState(storageKey, messages, undoStack);
  }, [storageKey, messages, undoStack]);

  // Capture-phase Escape dismisses only the drawer without closing parent modals.
  useEffect(() => {
    if (!isOpen) return undefined;
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        onClose?.();
      }
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [isOpen, onClose]);

  useEffect(() => {
    if (!isOpen) return;
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [isOpen, messages, busy, errorState]);

  const adjustInputHeight = useCallback(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(140, Math.max(40, el.scrollHeight))}px`;
  }, []);

  useEffect(() => {
    adjustInputHeight();
  }, [input, adjustInputHeight]);

  const sendMessage = async (overrideText = null) => {
    const raw = overrideText != null ? String(overrideText) : input;
    const trimmed = raw.trim();
    if (!trimmed || busy) return;

    const priorMessages = messages;
    const snapshot = {
      draft: cloneObj(draftRef.current),
      meta: cloneObj(metaRef.current),
      historyLen: priorMessages.length,
      userMessage: trimmed,
    };

    const historyPayload = priorMessages
      .filter((m) => m.role === 'user' || m.role === 'assistant')
      .map((m) => ({ role: m.role, content: m.content || '' }));

    const userMsg = {
      id: `u_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      role: 'user',
      content: trimmed,
    };

    setErrorState(null);
    setMessages([...priorMessages, userMsg]);
    if (overrideText == null) setInput('');
    setBusy(true);

    try {
      const res = await api.editorAgentChat({
        surface,
        message: trimmed,
        history: historyPayload,
        draft: draftRef.current || {},
        meta: metaRef.current || {},
      });

      const hasDraftChanges = Array.isArray(res.changes) && res.changes.length > 0;
      const metaChanged = JSON.stringify(res.meta || {}) !== JSON.stringify(metaRef.current || {});
      if (hasDraftChanges || metaChanged) {
        onApplyDraft?.(res.draft, res.meta);
      }

      const assistantMsg = {
        id: `a_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
        role: 'assistant',
        content: res.reply || 'Done.',
        quick_replies: Array.isArray(res.quick_replies) ? res.quick_replies : [],
        changes: Array.isArray(res.changes) ? res.changes : [],
        tool_log: Array.isArray(res.tool_log) ? res.tool_log : [],
        warnings: Array.isArray(res.warnings) ? res.warnings : [],
        refusal_retries: Array.isArray(res.refusal_retries) ? res.refusal_retries : [],
      };

      setMessages((prev) => [...prev, assistantMsg]);
      setUndoStack((prev) => [...prev, snapshot].slice(-MAX_UNDO_STACK));
    } catch (err) {
      // Restore messages and keep prompt in input so nothing is lost on failure/refusal.
      setMessages(priorMessages);
      if (overrideText == null) setInput(trimmed);
      setErrorState({
        message: err?.message || 'Agent request failed.',
        refusal: err?.refusal || null,
        failedText: trimmed,
      });
    } finally {
      setBusy(false);
    }
  };

  const handleUndo = () => {
    if (busy || undoStack.length === 0) return;
    const snap = undoStack[undoStack.length - 1];
    onApplyDraft?.(snap.draft, snap.meta);
    setUndoStack((prev) => prev.slice(0, -1));
    setMessages((prev) => prev.slice(0, snap.historyLen));
    setErrorState(null);
    setInput(snap.userMessage || '');
    setTimeout(() => inputRef.current?.focus(), 0);
  };

  const handleRevertField = (msgId, changeIndex, change) => {
    if (busy || change.reverted) return;
    const nextDraft = revertDraftChange(draftRef.current, change);
    onApplyDraft?.(nextDraft, metaRef.current);
    setMessages((prev) =>
      prev.map((m) => {
        if (m.id !== msgId) return m;
        const nextChanges = (m.changes || []).map((c, idx) =>
          idx === changeIndex ? { ...c, reverted: true } : c
        );
        return { ...m, changes: nextChanges };
      })
    );
  };

  const handleClear = () => {
    if (busy) return;
    setMessages([]);
    setUndoStack([]);
    setErrorState(null);
    clearAgentChatStorage(storageKey);
  };

  if (!isOpen) return null;

  const welcome = SURFACE_WELCOME[surface] || SURFACE_WELCOME.scenario;
  const lastAssistantIdx = (() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      if (messages[i].role === 'assistant') return i;
    }
    return -1;
  })();

  return (
    <aside
      role="dialog"
      aria-modal="false"
      aria-label={title}
      className={`fixed inset-0 lg:inset-y-0 lg:left-auto lg:right-0 lg:w-[440px] xl:w-[480px] ${zIndexClass} flex flex-col bg-gray-900 border-l border-gray-700 shadow-2xl animate-slide-in-right`}
    >
      <div className="px-4 py-3 border-b border-gray-700 bg-gray-950/90 flex items-center justify-between gap-2 shrink-0">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-sm font-semibold text-gray-100 truncate">{title}</span>
            <span className="text-[10px] px-1.5 py-0.5 rounded bg-purple-900/50 border border-purple-700/60 text-purple-300">
              Unsaved draft
            </span>
          </div>
          <p className="text-xs text-gray-500 truncate">{subtitle}</p>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          {messages.length > 0 && (
            <button
              type="button"
              onClick={handleClear}
              disabled={busy}
              className="px-2.5 py-1.5 rounded-lg border border-gray-700 text-xs text-gray-400 hover:text-gray-200 hover:bg-gray-800 disabled:opacity-50 transition-colors"
              title="Clear chat history (keeps your form fields)"
            >
              Clear
            </button>
          )}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close Agent"
            className="min-h-10 min-w-10 px-2.5 py-1.5 rounded-lg border border-gray-700 text-xs text-gray-300 hover:bg-gray-800 transition-colors flex items-center justify-center gap-1"
          >
            <span className="lg:hidden">Back</span>
            <span>✕</span>
          </button>
        </div>
      </div>

      <div ref={scrollRef} className="flex-1 overflow-y-auto p-4 space-y-4 book-scroll">
        {messages.length === 0 && (
          <div className="rounded-xl border border-gray-700/80 bg-gray-800/40 p-3.5 space-y-3 text-sm text-gray-300">
            <MarkdownRenderer content={welcome.intro} />
            <div className="flex flex-wrap gap-1.5">
              {welcome.chips.map((chip) => (
                <button
                  key={chip}
                  type="button"
                  disabled={busy}
                  onClick={() => sendMessage(chip)}
                  className="text-left px-2.5 py-1.5 rounded-lg border border-purple-700/50 bg-purple-950/30 hover:bg-purple-900/40 text-xs text-purple-200 transition-colors disabled:opacity-50"
                >
                  {chip}
                </button>
              ))}
            </div>
          </div>
        )}

        {messages.map((msg, idx) => {
          if (msg.role === 'user') {
            return (
              <div key={msg.id} className="flex justify-end">
                <div className="max-w-[88%] rounded-xl px-3.5 py-2.5 bg-purple-900/40 border border-purple-700/60 text-sm text-gray-100 whitespace-pre-wrap break-words">
                  {msg.content}
                </div>
              </div>
            );
          }

          const hasRefusalNotice =
            (msg.refusal_retries && msg.refusal_retries.length > 0) ||
            (msg.warnings && msg.warnings.length > 0);
          const showChips = idx === lastAssistantIdx && Array.isArray(msg.quick_replies) && msg.quick_replies.length > 0;

          return (
            <div key={msg.id} className="space-y-2">
              <div className="rounded-xl px-3.5 py-2.5 bg-gray-800/70 border border-gray-700 text-sm text-gray-200 space-y-2">
                <MarkdownRenderer content={msg.content || ''} />

                {hasRefusalNotice && (
                  <details className="rounded-lg border border-amber-700/50 bg-amber-950/25 px-2.5 py-1.5 text-xs text-amber-200">
                    <summary className="cursor-pointer font-medium">
                      ⚠ Guard notice ({(msg.refusal_retries || []).length} retry, {(msg.warnings || []).length} warning)
                    </summary>
                    <div className="mt-1.5 space-y-1 text-[11px] text-amber-300/90">
                      {(msg.warnings || []).map((w, wi) => (
                        <div key={wi}>{w}</div>
                      ))}
                      {(msg.refusal_retries || []).map((rr, ri) => (
                        <div key={ri} className="font-mono break-all">
                          Attempt {rr.attempt}: {rr.provider || 'provider'}:{rr.model} [{rr.finish_reason}] — {rr.reason}
                        </div>
                      ))}
                    </div>
                  </details>
                )}

                {Array.isArray(msg.tool_log) && msg.tool_log.length > 0 && (
                  <details className="text-xs text-gray-400">
                    <summary className="cursor-pointer hover:text-gray-300 select-none">
                      Activity: {msg.tool_log.length} tool call{msg.tool_log.length === 1 ? '' : 's'}
                    </summary>
                    <ul className="mt-1 space-y-0.5 pl-3 border-l border-gray-700 text-[11px]">
                      {msg.tool_log.map((t, ti) => (
                        <li key={ti} className={t.status === 'error' ? 'text-red-300' : 'text-gray-400'}>
                          <span className="font-mono text-gray-300">{t.tool}</span>: {t.summary}
                        </li>
                      ))}
                    </ul>
                  </details>
                )}

                {Array.isArray(msg.changes) && msg.changes.length > 0 && (
                  <div className="space-y-1.5 pt-1 border-t border-gray-700/70">
                    <div className="text-[11px] font-medium text-emerald-300/90">
                      Applied to draft ({msg.changes.length} field{msg.changes.length === 1 ? '' : 's'})
                    </div>
                    {msg.changes.map((chg, ci) => (
                      <ChangeDiffCard
                        key={`${chg.key}_${ci}`}
                        change={chg}
                        defaultExpanded={msg.changes.length <= 4}
                        onRevert={() => handleRevertField(msg.id, ci, chg)}
                      />
                    ))}
                  </div>
                )}
              </div>

              {showChips && (
                <div className="flex flex-wrap gap-1.5">
                  {msg.quick_replies.map((chip) => (
                    <button
                      key={chip}
                      type="button"
                      disabled={busy}
                      onClick={() => sendMessage(chip)}
                      className="text-left px-2.5 py-1 rounded-lg border border-gray-700 bg-gray-800/60 hover:border-purple-600 hover:bg-purple-950/30 text-xs text-gray-300 transition-colors disabled:opacity-50"
                    >
                      {chip}
                    </button>
                  ))}
                </div>
              )}
            </div>
          );
        })}

        {busy && (
          <div className="flex items-center gap-2 text-xs text-gray-400 px-1">
            <span className="inline-block w-3.5 h-3.5 border-2 border-purple-400/30 border-t-purple-400 rounded-full animate-spin" />
            <span>Thinking…</span>
          </div>
        )}

        {errorState && (
          <div className="rounded-xl border border-red-800/70 bg-red-950/30 p-3 text-xs space-y-2">
            <div className="font-medium text-red-300">
              {errorState.refusal ? 'Blocked / Refused by Provider (No Fallback)' : 'Agent Error'}
            </div>
            <p className="text-red-200/90 break-words">{errorState.message}</p>
            {errorState.refusal && (
              <div className="rounded bg-gray-950/70 border border-red-900/50 p-2 font-mono text-[11px] text-red-200/80 space-y-0.5 break-all">
                <div>provider: {errorState.refusal.provider || '(unknown)'}</div>
                <div>model: {errorState.refusal.model || '(unknown)'}</div>
                <div>finish_reason: {errorState.refusal.finish_reason || '(unknown)'}</div>
                <div>retried: {String(Boolean(errorState.refusal.retried))}</div>
                {Array.isArray(errorState.refusal.attempts) && errorState.refusal.attempts.map((a, idx) => (
                  <div key={idx}>
                    attempt {a.attempt}: [{a.finish_reason}] {a.reason}
                  </div>
                ))}
              </div>
            )}
            <div className="flex items-center gap-2">
              {errorState.failedText && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => sendMessage(errorState.failedText)}
                  className="px-2.5 py-1 rounded bg-red-800/70 hover:bg-red-700 text-white text-xs transition-colors"
                >
                  Retry
                </button>
              )}
              <button
                type="button"
                onClick={() => setErrorState(null)}
                className="px-2.5 py-1 rounded border border-gray-700 text-gray-300 hover:bg-gray-800 text-xs transition-colors"
              >
                Dismiss
              </button>
            </div>
          </div>
        )}
      </div>

      <div className="p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))] border-t border-gray-700 bg-gray-950/90 shrink-0 space-y-2">
        <div className="flex items-end gap-2">
          <button
            type="button"
            onClick={handleUndo}
            disabled={busy || undoStack.length === 0}
            title={undoStack.length > 0 ? 'Undo last agent turn and restore previous draft' : 'Nothing to undo'}
            className="min-h-10 px-2.5 py-2 rounded-lg border border-gray-700 bg-gray-800 hover:bg-gray-700 disabled:opacity-40 disabled:cursor-not-allowed text-xs text-gray-300 whitespace-nowrap shrink-0 transition-colors"
          >
            ↩ Undo
          </button>
          <textarea
            ref={inputRef}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                sendMessage();
              }
            }}
            placeholder="Ask a question or request an edit…"
            rows={1}
            disabled={busy}
            className="flex-1 min-w-0 bg-gray-800 border border-gray-700 rounded-lg px-3 py-2 text-sm text-gray-200 placeholder-gray-500 focus:outline-none focus:border-purple-500 resize-none book-scroll"
          />
          <button
            type="button"
            onClick={() => sendMessage()}
            disabled={busy || !input.trim()}
            className="min-h-10 px-3.5 py-2 rounded-lg bg-purple-700 hover:bg-purple-600 disabled:opacity-50 disabled:cursor-not-allowed text-xs font-medium text-white whitespace-nowrap shrink-0 transition-colors"
          >
            {busy ? 'Thinking…' : 'Send'}
          </button>
        </div>
      </div>
    </aside>
  );
}
