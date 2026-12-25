import { useEffect, useRef, useState } from 'react';
import { copyTextToClipboard } from '../../lib/clipboard';

const TYPE_COLORS = {
  decision:       { bg: 'bg-cyan-900/30', text: 'text-cyan-300', border: 'border-cyan-700/50', icon: '⚡' },
  storyteller:    { bg: 'bg-purple-900/30', text: 'text-purple-300', border: 'border-purple-700/50', icon: '📖' },
  reader:         { bg: 'bg-blue-900/30', text: 'text-blue-300', border: 'border-blue-700/50', icon: '📊' },
  embedding:      { bg: 'bg-gray-800/30', text: 'text-gray-400', border: 'border-gray-700/50', icon: '🧬' },
  librarian:      { bg: 'bg-emerald-900/30', text: 'text-emerald-300', border: 'border-emerald-700/50', icon: '📚' },
  world_build:    { bg: 'bg-orange-900/30', text: 'text-orange-300', border: 'border-orange-700/50', icon: '🌍' },
  world_ideation: { bg: 'bg-orange-900/30', text: 'text-orange-300', border: 'border-orange-700/50', icon: '🌍' },
  character_build:{ bg: 'bg-pink-900/30', text: 'text-pink-300', border: 'border-pink-700/50', icon: '👤' },
  module_fast:    { bg: 'bg-yellow-900/30', text: 'text-yellow-300', border: 'border-yellow-700/50', icon: '⚡' },
  search:         { bg: 'bg-teal-900/30', text: 'text-teal-300', border: 'border-teal-700/50', icon: '🔎' },
  image_gen:      { bg: 'bg-fuchsia-900/30', text: 'text-fuchsia-300', border: 'border-fuchsia-700/50', icon: '🖼️' },
  diagnostic:     { bg: 'bg-red-900/30', text: 'text-red-300', border: 'border-red-700/50', icon: '🔧' },
};

// Per-role styling for the split input messages.
const ROLE_COLORS = {
  system:    { text: 'text-amber-300', dot: 'bg-amber-400' },
  user:      { text: 'text-sky-300', dot: 'bg-sky-400' },
  assistant: { text: 'text-emerald-300', dot: 'bg-emerald-400' },
  tool:      { text: 'text-violet-300', dot: 'bg-violet-400' },
};

function roleColors(role) {
  return ROLE_COLORS[role] || { text: 'text-gray-400', dot: 'bg-gray-500' };
}

function formatDuration(ms) {
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function formatTimestamp(ts) {
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function formatTokens(tIn, tOut) {
  if (!tIn && !tOut) return '';
  return `⬆${tIn || 0} ⬇${tOut || 0}`;
}

function formatCallCost(cost) {
  if (cost == null || cost <= 0) return '';
  if (cost >= 0.01) return `$${cost.toFixed(4)}`;
  return `$${cost.toFixed(6)}`;
}

export default function LLMCallCard({ call, expanded, onToggle }) {
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef(null);

  useEffect(() => () => {
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
  }, []);

  const handleCopy = async () => {
    const ok = await copyTextToClipboard(JSON.stringify(call, null, 2));
    if (!ok) return;
    setCopied(true);
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => {
      setCopied(false);
      copyTimerRef.current = null;
    }, 1500);
  };

  const colors = TYPE_COLORS[call.call_type] || TYPE_COLORS.storyteller;
  const isRunning = call.status === 'running';
  const isCancelled = call.status === 'cancelled';
  const hasError = !!call.error;

  const hasCacheStats = call.cache_read_tokens != null && call.tokens_in > 0;
  const cacheRead = hasCacheStats ? Math.min(Math.max(0, call.cache_read_tokens), call.tokens_in) : 0;
  const cacheMiss = hasCacheStats
    ? (call.cache_miss_tokens != null ? call.cache_miss_tokens : Math.max(0, call.tokens_in - cacheRead))
    : 0;
  const cacheWrite = hasCacheStats ? Math.max(0, call.cache_write_tokens || 0) : 0;
  const cacheHitRate = hasCacheStats ? cacheRead / call.tokens_in : null;
  const cacheMissRate = hasCacheStats ? cacheMiss / call.tokens_in : null;

  return (
    <div className={`border ${hasError ? 'border-red-700/80 bg-red-950/20' : colors.border} ${colors.bg} rounded-lg overflow-hidden ${isRunning ? 'ring-1 ring-amber-500/40' : ''}`}>
      {/* Collapsed row */}
      <div className="flex items-center hover:bg-white/5 transition-colors">
        <button
          type="button"
          onClick={onToggle}
          aria-expanded={expanded}
          className="flex-1 min-w-0 flex items-center gap-2 pl-3 pr-1 py-2 text-left"
        >
          <span className="text-sm">{colors.icon}</span>
          <span className={`text-xs font-medium ${colors.text} min-w-0`}>{call.call_label}</span>
          <span className="text-xs text-gray-500 truncate flex-1">{call.model}</span>
          {call.module_source && (
            <span className="text-[10px] bg-gray-800 px-1.5 py-0.5 rounded text-gray-400">
              {call.module_source}
            </span>
          )}
          {hasError && <span className="text-xs text-red-400">ERR</span>}
          {isCancelled && <span className="text-[10px] text-gray-400 uppercase">stopped</span>}
          {/* Status / duration */}
          {isRunning ? (
            <span className="flex items-center gap-1 text-[10px] text-amber-300 w-16 justify-end">
              <svg className="w-3 h-3 animate-spin" fill="none" viewBox="0 0 24 24">
                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.4 0 5.4 0 12h4z" />
              </svg>
              running
            </span>
          ) : (
            <>
              <span className="text-[10px] text-gray-500 w-10 text-right">{formatDuration(call.duration_ms)}</span>
              <span className="text-[10px] text-gray-600 w-16 text-right">{formatTokens(call.tokens_in, call.tokens_out)}</span>
              {hasCacheStats && (
                <span
                  className={`text-[10px] font-mono px-1 py-0.5 rounded border shrink-0 ${
                    cacheRead === 0
                      ? 'bg-rose-950/60 border-rose-800/60 text-rose-300'
                      : cacheHitRate >= 0.6
                        ? 'bg-cyan-950/60 border-cyan-800/60 text-cyan-300'
                        : 'bg-amber-950/60 border-amber-800/60 text-amber-300'
                  }`}
                  title={`Prompt cache: ${cacheRead.toLocaleString()} hit (${(cacheHitRate * 100).toFixed(1)}%) · ${cacheMiss.toLocaleString()} miss (${(cacheMissRate * 100).toFixed(1)}%)${cacheWrite > 0 ? ` · ${cacheWrite.toLocaleString()} write` : ''}`}
                >
                  {cacheRead === 0 ? 'MISS' : `C:${Math.round(cacheHitRate * 100)}%`}
                </span>
              )}
              {call.estimated_cost_usd > 0 && (
                <span className="text-[10px] font-mono text-emerald-400/90 w-16 text-right">
                  {formatCallCost(call.estimated_cost_usd)}
                </span>
              )}
            </>
          )}
        </button>
        <button
          type="button"
          onClick={handleCopy}
          className="shrink-0 p-1.5 rounded text-gray-500 hover:text-gray-200 hover:bg-white/10 transition-colors"
          aria-label="Copy call as JSON"
          title={copied ? 'Copied JSON' : 'Copy call as JSON'}
        >
          {copied ? (
            <svg className="w-3.5 h-3.5 text-green-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
            </svg>
          ) : (
            <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" />
            </svg>
          )}
        </button>
        <button
          type="button"
          onClick={onToggle}
          tabIndex={-1}
          aria-hidden="true"
          className="shrink-0 pl-1 pr-3 py-2 text-gray-500 hover:text-gray-300 transition-colors"
        >
          <svg className={`w-3 h-3 transition-transform ${expanded ? 'rotate-180' : ''}`} fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
          </svg>
        </button>
      </div>

      {/* Expanded detail */}
      {expanded && (
        <div className="px-3 pb-3 space-y-2 border-t border-white/5">
          {/* Meta */}
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-[10px] text-gray-500 pt-2">
            <span>ID: {call.id}</span>
            <span>Time: {formatTimestamp(call.timestamp)}</span>
            <span>Step: {call.step}</span>
            <span>Model: {call.model}</span>
            {call.decision_outcome && <span>Decision: {call.decision_outcome}</span>}
            {call.fallback_reason && <span>Fallback: {call.fallback_reason}</span>}
            {call.decision_parent_id && <span>Decision source: {call.decision_parent_id}</span>}
            {hasCacheStats && (
              <span className={`font-mono ${cacheRead === 0 ? 'text-rose-300' : cacheHitRate >= 0.6 ? 'text-cyan-300' : 'text-amber-300'}`}>
                Cache: {cacheRead.toLocaleString()} hit ({(cacheHitRate * 100).toFixed(1)}%) · {cacheMiss.toLocaleString()} miss ({(cacheMissRate * 100).toFixed(1)}%)
                {cacheWrite > 0 ? ` · ${cacheWrite.toLocaleString()} write` : ''}
              </span>
            )}
            {call.estimated_cost_usd != null && (
              <span className="text-emerald-400/90 font-mono">
                Cost: ${call.estimated_cost_usd.toFixed(6)}
                {call.cost_source === 'reported'
                  ? ' (provider reported)'
                  : call.pricing_date
                    ? ` (rates ${call.pricing_date}; output free)`
                    : call.cost_source === 'priced'
                      ? ' (estimated)'
                      : ''}
              </span>
            )}
            {call.streaming && <span className="text-purple-400">Streaming</span>}
            {isRunning && <span className="text-amber-300">In progress…</span>}
            {isCancelled && <span className="text-gray-400">Stopped by user</span>}
          </div>

          {/* Error */}
          {hasError && (
            <div className="text-xs text-red-400 bg-red-950/40 rounded p-2 border border-red-800/50">
              {call.error}
            </div>
          )}

          {/* Input */}
          <div>
            <div className="text-[10px] text-gray-600 mb-1">Input</div>
            <InputView input={call.full_input} fallback={call.input_summary} />
          </div>

          {/* Reasoning (model chain-of-thought, when the provider emits it) */}
          {!hasError && call.reasoning && (
            <div>
              <div className="text-[10px] text-gray-600 mb-1 flex items-center gap-1">
                <span>🧠</span> Reasoning
              </div>
              <pre className="text-[11px] text-indigo-200/90 bg-indigo-950/30 border border-indigo-800/40 rounded p-2 overflow-x-auto max-h-40 whitespace-pre-wrap break-words font-mono leading-relaxed italic">
                {call.reasoning}
              </pre>
            </div>
          )}

          {/* Output */}
          {!hasError && (
            <div>
              <div className="text-[10px] text-gray-600 mb-1">Output</div>
              {(call.full_output || call.output_summary) ? (
                <pre className="text-[11px] text-gray-300 bg-black/30 rounded p-2 overflow-x-auto max-h-40 whitespace-pre-wrap break-all font-mono leading-relaxed">
                  {call.full_output || call.output_summary}
                </pre>
              ) : (
                <div className="text-[11px] text-gray-500 italic bg-black/30 rounded p-2">
                  {isRunning ? 'Waiting for response…' : isCancelled ? '(stopped before a response arrived)' : '(no output)'}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// Renders the input. When it's a list of chat messages, each message is shown
// as its own block labeled with its role; otherwise it falls back to plain text.
function InputView({ input, fallback }) {
  if (Array.isArray(input) && input.length > 0) {
    return (
      <div className="space-y-1.5">
        {input.map((m, i) => {
          const role = (m && m.role) || '?';
          const content = m && typeof m === 'object' ? (m.content ?? '') : String(m);
          const rc = roleColors(role);
          return (
            <div key={i} className="bg-black/30 rounded p-2">
              <div className="flex items-center gap-1.5 mb-1">
                <span className={`w-1.5 h-1.5 rounded-full ${rc.dot}`} />
                <span className={`text-[10px] font-semibold uppercase tracking-wide ${rc.text}`}>{role}</span>
              </div>
              <pre className="text-[11px] text-gray-300 overflow-x-auto max-h-40 whitespace-pre-wrap break-words font-mono leading-relaxed">
                {typeof content === 'string' ? content : JSON.stringify(content, null, 2)}
              </pre>
            </div>
          );
        })}
      </div>
    );
  }

  const text = typeof input === 'string'
    ? input
    : input != null
      ? JSON.stringify(input, null, 2)
      : (fallback || '');

  if (!text) return <div className="text-[11px] text-gray-500 italic bg-black/30 rounded p-2">(no input)</div>;

  return (
    <pre className="text-[11px] text-gray-300 bg-black/30 rounded p-2 overflow-x-auto max-h-40 whitespace-pre-wrap break-all font-mono leading-relaxed">
      {text}
    </pre>
  );
}
