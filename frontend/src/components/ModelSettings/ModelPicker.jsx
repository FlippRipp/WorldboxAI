import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useBackTrap } from '../../hooks/useBackNavigation';
import { filterModels } from '../../lib/modelSearch';

const PAGE_SIZE = 150;

function ModelPickerDialog({
  onClose,
  title,
  models,
  selectedIds,
  onSelect,
  onClear,
  loading,
  multi,
  placeholder,
}) {
  const [query, setQuery] = useState('');
  const [visibleCount, setVisibleCount] = useState(PAGE_SIZE);
  const [activeIndex, setActiveIndex] = useState(-1);
  const inputRef = useRef(null);
  const listRef = useRef(null);

  useBackTrap(true, onClose);

  useEffect(() => {
    const frame = requestAnimationFrame(() => {
      inputRef.current?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, []);

  useEffect(() => {
    const onKeyDown = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [onClose]);

  const selectedSet = useMemo(() => {
    const set = new Set();
    for (const id of selectedIds || []) {
      const cleaned = String(id || '').trim().toLowerCase();
      if (cleaned) set.add(cleaned);
    }
    return set;
  }, [selectedIds]);

  const filtered = useMemo(() => filterModels(models, query), [models, query]);
  const trimmedQuery = query.trim();

  const exactCatalogMatch = useMemo(() => {
    if (!trimmedQuery) return false;
    const qLower = trimmedQuery.toLowerCase();
    return (models || []).some((m) => {
      const id = typeof m === 'string' ? m : m?.id;
      return typeof id === 'string' && id.trim().toLowerCase() === qLower;
    });
  }, [models, trimmedQuery]);

  const canUseCustom = Boolean(trimmedQuery && !exactCatalogMatch);
  const visibleModels = filtered.slice(0, visibleCount);
  const remainingCount = filtered.length - visibleModels.length;

  const updateQuery = (nextQuery) => {
    setQuery(nextQuery);
    setVisibleCount(PAGE_SIZE);
    setActiveIndex(-1);
    if (listRef.current) {
      listRef.current.scrollTop = 0;
    }
  };

  const chooseModel = (modelId) => {
    onSelect?.(modelId);
    if (!multi) {
      onClose();
    }
  };

  const handleSearchKeyDown = (event) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      if (visibleModels.length > 0) {
        setActiveIndex((prev) => (prev + 1) % visibleModels.length);
      }
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      if (visibleModels.length > 0) {
        setActiveIndex((prev) => (prev <= 0 ? visibleModels.length - 1 : prev - 1));
      }
    } else if (event.key === 'Enter') {
      event.preventDefault();
      if (activeIndex >= 0 && activeIndex < visibleModels.length) {
        chooseModel(visibleModels[activeIndex].id);
      } else if (visibleModels.length === 1 && !canUseCustom) {
        chooseModel(visibleModels[0].id);
      } else if (visibleModels.length === 0 && canUseCustom) {
        chooseModel(trimmedQuery);
      } else if (visibleModels.length > 0) {
        chooseModel(visibleModels[0].id);
      }
    }
  };

  const totalCount = models?.length || 0;

  const modal = (
    <div
      className="fixed inset-0 z-[80] flex items-end sm:items-center justify-center bg-black/75 sm:p-4"
      role="dialog"
      aria-modal="true"
      aria-label={title}
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="bg-gray-900 border-t sm:border border-gray-700 rounded-t-2xl sm:rounded-xl w-full sm:max-w-lg h-[85dvh] sm:h-[78dvh] max-h-[85dvh] shadow-2xl flex flex-col overflow-hidden">
        {/* Header */}
        <div className="shrink-0 px-4 pt-3.5 pb-3 border-b border-gray-800 flex items-center justify-between gap-3">
          <div className="min-w-0">
            <h3 className="text-base font-semibold text-gray-100 truncate">{title}</h3>
            {multi && (
              <p className="text-xs text-gray-400 mt-0.5">
                Tap models to add or remove them from the fallback list.
              </p>
            )}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="min-h-10 min-w-10 rounded-lg hover:bg-gray-800 text-gray-400 hover:text-white flex items-center justify-center shrink-0 transition-colors"
            aria-label={`Close ${title}`}
          >
            ✕
          </button>
        </div>

        {/* Sticky search bar */}
        <div className="shrink-0 p-3 border-b border-gray-800 bg-gray-900/95 space-y-2">
          <div className="relative flex items-center">
            <svg
              className="w-4 h-4 text-gray-500 absolute left-3 pointer-events-none"
              fill="none"
              stroke="currentColor"
              viewBox="0 0 24 24"
              aria-hidden="true"
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth={2}
                d="M21 21l-4.35-4.35m0 0A7.5 7.5 0 105.25 5.25a7.5 7.5 0 0011.4 11.4z"
              />
            </svg>
            <input
              ref={inputRef}
              type="text"
              inputMode="search"
              enterKeyHint="search"
              autoComplete="off"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              value={query}
              onChange={(event) => updateQuery(event.target.value)}
              onKeyDown={handleSearchKeyDown}
              placeholder={placeholder}
              aria-label={`Search ${title}`}
              className="w-full bg-gray-950 border border-gray-700 rounded-lg pl-9 pr-10 py-2.5 text-base sm:text-sm text-gray-100 placeholder:text-gray-500 focus:border-purple-500 focus:outline-none"
            />
            {query && (
              <button
                type="button"
                onClick={() => {
                  updateQuery('');
                  inputRef.current?.focus();
                }}
                aria-label="Clear search"
                className="absolute right-1.5 min-h-9 min-w-9 rounded-md text-gray-400 hover:text-white hover:bg-gray-800 flex items-center justify-center text-xs"
              >
                ✕
              </button>
            )}
          </div>
          <div className="flex items-center justify-between text-xs text-gray-400 px-0.5">
            <span>
              {loading && totalCount === 0
                ? 'Fetching models...'
                : trimmedQuery
                  ? `${filtered.length} of ${totalCount} models`
                  : `${totalCount} models`}
            </span>
            {!multi && onClear && selectedSet.size > 0 && (
              <button
                type="button"
                onClick={() => {
                  onClear();
                  onClose();
                }}
                className="text-gray-400 hover:text-red-300 transition-colors"
              >
                Clear selection
              </button>
            )}
          </div>
        </div>

        {/* Scrollable results */}
        <div ref={listRef} className="flex-1 min-h-0 overflow-y-auto overscroll-contain divide-y divide-gray-800/70">
          {loading && totalCount === 0 ? (
            <div className="px-4 py-8 text-center text-sm text-gray-400">
              Loading models from provider...
            </div>
          ) : (
            <>
              {visibleModels.map((model, index) => {
                const isSelected = selectedSet.has(model.id.toLowerCase());
                const isHighlighted = index === activeIndex;
                return (
                  <button
                    key={model.id}
                    type="button"
                    onClick={() => chooseModel(model.id)}
                    className={`w-full min-h-11 text-left px-4 py-2.5 flex items-center justify-between gap-3 transition-colors ${
                      isSelected
                        ? 'bg-purple-950/60 text-purple-100'
                        : isHighlighted
                          ? 'bg-gray-800 text-gray-100'
                          : 'text-gray-200 hover:bg-gray-800/80 active:bg-gray-800'
                    }`}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="font-mono text-xs sm:text-sm break-all leading-snug">
                        {model.id}
                      </div>
                      {model.name && (
                        <div className="text-xs text-gray-400 truncate mt-0.5">
                          {model.name}
                        </div>
                      )}
                    </div>
                    {isSelected ? (
                      <span className="shrink-0 text-xs font-medium text-purple-300">
                        {multi ? '✓ Added' : '✓'}
                      </span>
                    ) : multi ? (
                      <span className="shrink-0 text-xs text-purple-400">+ Add</span>
                    ) : null}
                  </button>
                );
              })}

              {remainingCount > 0 && (
                <div className="p-3">
                  <button
                    type="button"
                    onClick={() => setVisibleCount((prev) => prev + PAGE_SIZE)}
                    className="w-full min-h-11 px-4 py-2 rounded-lg bg-gray-800 hover:bg-gray-700 text-xs font-medium text-gray-200 transition-colors"
                  >
                    Show more ({remainingCount} remaining)
                  </button>
                </div>
              )}

              {visibleModels.length === 0 && !canUseCustom && (
                <div className="px-4 py-8 text-center text-sm text-gray-500">
                  No models available.
                </div>
              )}

              {canUseCustom && (
                <div className="p-3 bg-gray-900/60">
                  <button
                    type="button"
                    onClick={() => chooseModel(trimmedQuery)}
                    className="w-full min-h-11 text-left px-3.5 py-2.5 rounded-lg border border-dashed border-purple-700/70 bg-purple-950/30 hover:bg-purple-950/50 transition-colors flex items-center justify-between gap-2"
                  >
                    <div className="min-w-0">
                      <div className="text-xs text-purple-300">
                        {multi ? 'Add custom model ID' : 'Use custom model ID'}
                      </div>
                      <div className="font-mono text-xs sm:text-sm text-gray-100 break-all mt-0.5">
                        {trimmedQuery}
                      </div>
                    </div>
                    <span className="shrink-0 text-xs font-medium text-purple-300">Use</span>
                  </button>
                </div>
              )}
            </>
          )}
        </div>

        {/* Footer for multi-select */}
        {multi && (
          <div className="shrink-0 px-4 py-3 border-t border-gray-800 flex items-center justify-between gap-3 bg-gray-900">
            <span className="text-xs text-gray-400">
              {selectedSet.size} fallback {selectedSet.size === 1 ? 'model' : 'models'} selected
            </span>
            <button
              type="button"
              onClick={onClose}
              className="min-h-10 px-4 py-2 rounded-lg bg-purple-600 hover:bg-purple-500 text-sm font-medium text-white transition-colors"
            >
              Done
            </button>
          </div>
        )}
      </div>
    </div>
  );

  return typeof document !== 'undefined' ? createPortal(modal, document.body) : modal;
}

export function ModelPickerModal({
  open,
  onClose,
  title = 'Select Model',
  models = [],
  selectedIds = [],
  onSelect,
  onClear,
  loading = false,
  multi = false,
  placeholder = 'Search by model name or ID (e.g. kimi uncensored)...',
}) {
  if (!open) return null;
  return (
    <ModelPickerDialog
      onClose={onClose}
      title={title}
      models={models}
      selectedIds={selectedIds}
      onSelect={onSelect}
      onClear={onClear}
      loading={loading}
      multi={multi}
      placeholder={placeholder}
    />
  );
}

export default function ModelPicker({
  label,
  models = [],
  value = '',
  onChange,
  loading = false,
  placeholder = 'Select a model...',
  className = '',
}) {
  const [open, setOpen] = useState(false);

  return (
    <div className={className}>
      <button
        type="button"
        aria-label={label}
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(true)}
        className="w-full min-h-[38px] bg-gray-900 border border-gray-700 hover:border-gray-600 rounded px-3 py-2 text-left text-sm focus:border-purple-500 focus:outline-none flex items-center justify-between gap-2 transition-colors"
      >
        <span
          className={`min-w-0 flex-1 font-mono truncate ${
            value ? 'text-gray-200' : 'text-gray-500 font-sans'
          }`}
        >
          {value || placeholder}
        </span>
        <span className="shrink-0 flex items-center gap-1 text-gray-400">
          <svg
            className="w-3.5 h-3.5"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
            aria-hidden="true"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M21 21l-4.35-4.35m0 0A7.5 7.5 0 105.25 5.25a7.5 7.5 0 0011.4 11.4z"
            />
          </svg>
        </span>
      </button>

      <ModelPickerModal
        open={open}
        onClose={() => setOpen(false)}
        title={label}
        models={models}
        selectedIds={value ? [value] : []}
        onSelect={(modelId) => onChange(modelId)}
        onClear={() => onChange('')}
        loading={loading}
      />
    </div>
  );
}
