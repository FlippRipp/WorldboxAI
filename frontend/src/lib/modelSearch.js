/**
 * Normalize a model entry (either string or { id, name? }) into a consistent shape.
 */
export function normalizeModelEntry(entry) {
  if (typeof entry === 'string') {
    const id = entry.trim();
    return id ? { id, name: '' } : null;
  }
  if (!entry || typeof entry !== 'object') return null;
  const id = typeof entry.id === 'string' ? entry.id.trim() : '';
  if (!id) return null;
  const rawName = typeof entry.name === 'string' ? entry.name.trim() : '';
  const name = rawName && rawName !== id ? rawName : '';
  return { ...entry, id, name };
}

function modelSlug(idLower) {
  const slashIdx = idLower.lastIndexOf('/');
  return slashIdx >= 0 ? idLower.slice(slashIdx + 1) : idLower;
}

function matchRank(idLower, nameLower, fullQuery) {
  const slug = modelSlug(idLower);
  if (idLower === fullQuery || slug === fullQuery) return 0;
  if (idLower.startsWith(fullQuery) || slug.startsWith(fullQuery)) return 1;
  if (idLower.includes(fullQuery)) return 2;
  if (nameLower && nameLower.includes(fullQuery)) return 3;
  return 4;
}

/**
 * Filter and rank provider models by a free-text search query.
 *
 * Matches space-separated tokens case-insensitively across both the model ID
 * (including author prefixes and suffixes) and optional display name. Exact
 * and prefix matches on the unprefixed model slug rank first, so searching
 * "kimi-k3.1-pro-uncensored" surfaces "astorias/kimi-k3.1-pro-uncensored"
 * immediately even though its ID starts with "astorias/".
 */
export function filterModels(models, query) {
  const normalized = [];
  for (const item of models || []) {
    const entry = normalizeModelEntry(item);
    if (entry) normalized.push(entry);
  }

  const trimmed = String(query || '').trim().toLowerCase();
  if (!trimmed) return normalized;

  const tokens = trimmed.split(/\s+/).filter(Boolean);
  const scored = [];

  for (const entry of normalized) {
    const idLower = entry.id.toLowerCase();
    const nameLower = entry.name ? entry.name.toLowerCase() : '';
    const haystack = nameLower ? `${idLower} ${nameLower}` : idLower;

    if (!tokens.every((token) => haystack.includes(token))) continue;

    scored.push({
      entry,
      rank: matchRank(idLower, nameLower, trimmed),
      idLower,
    });
  }

  scored.sort((a, b) => {
    if (a.rank !== b.rank) return a.rank - b.rank;
    return a.idLower.localeCompare(b.idLower);
  });

  return scored.map((item) => item.entry);
}

/**
 * Parse a comma-separated fallback models string into trimmed non-empty IDs.
 */
export function parseFallbackModels(csv) {
  return String(csv || '')
    .split(',')
    .map((part) => part.trim())
    .filter(Boolean);
}

/**
 * Toggle a model ID inside a comma-separated fallback list (case-insensitive
 * duplicate check). Appends the model if missing, or removes it if present.
 */
export function toggleFallbackModel(csv, modelId) {
  const target = String(modelId || '').trim();
  if (!target) return String(csv || '');
  const targetLower = target.toLowerCase();
  const existing = parseFallbackModels(csv);
  const without = existing.filter((item) => item.toLowerCase() !== targetLower);
  if (without.length !== existing.length) {
    return without.join(', ');
  }
  return [...existing, target].join(', ');
}
