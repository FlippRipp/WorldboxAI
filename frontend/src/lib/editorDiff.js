// Line diff and surgical field-revert utilities for the Editor Agent drawer.
// Kept dependency-free so both Vite/React and Node unit tests can import it.

function cloneValue(val) {
  if (val === null || val === undefined) return val;
  if (typeof val !== 'object') return val;
  if (typeof structuredClone === 'function') {
    return structuredClone(val);
  }
  return JSON.parse(JSON.stringify(val));
}

/**
 * Compute a line-by-line diff between two strings.
 * Returns an array of `{ type: 'same' | 'remove' | 'add', text: string }`.
 */
export function computeLineDiff(beforeText, afterText) {
  const bStr = beforeText == null ? '' : String(beforeText);
  const aStr = afterText == null ? '' : String(afterText);
  if (!bStr && !aStr) return [];

  const a = bStr === '' ? [] : bStr.split(/\r?\n/);
  const b = aStr === '' ? [] : aStr.split(/\r?\n/);

  if (a.length === 0) {
    return b.map((text) => ({ type: 'add', text }));
  }
  if (b.length === 0) {
    return a.map((text) => ({ type: 'remove', text }));
  }

  // Guard against quadratic memory blowup on massive inputs.
  if (a.length * b.length > 250000) {
    return [
      ...a.map((text) => ({ type: 'remove', text })),
      ...b.map((text) => ({ type: 'add', text })),
    ];
  }

  const m = a.length;
  const n = b.length;
  const stride = n + 1;
  const dp = new Uint32Array((m + 1) * stride);

  for (let i = m - 1; i >= 0; i -= 1) {
    const row = i * stride;
    const nextRow = (i + 1) * stride;
    for (let j = n - 1; j >= 0; j -= 1) {
      if (a[i] === b[j]) {
        dp[row + j] = dp[nextRow + j + 1] + 1;
      } else {
        const down = dp[nextRow + j];
        const right = dp[row + j + 1];
        dp[row + j] = down >= right ? down : right;
      }
    }
  }

  const ops = [];
  let i = 0;
  let j = 0;
  while (i < m && j < n) {
    if (a[i] === b[j]) {
      ops.push({ type: 'same', text: a[i] });
      i += 1;
      j += 1;
    } else if (dp[(i + 1) * stride + j] >= dp[i * stride + (j + 1)]) {
      ops.push({ type: 'remove', text: a[i] });
      i += 1;
    } else {
      ops.push({ type: 'add', text: b[j] });
      j += 1;
    }
  }
  while (i < m) {
    ops.push({ type: 'remove', text: a[i] });
    i += 1;
  }
  while (j < n) {
    ops.push({ type: 'add', text: b[j] });
    j += 1;
  }

  return ops;
}

/**
 * Restore a single field/nested entry inside `draft` back to `change.before`.
 */
export function revertDraftChange(draft, change) {
  const base = draft && typeof draft === 'object' ? draft : {};
  const key = change?.key || '';
  const before = change?.before;

  if (key.startsWith('module_instructions.')) {
    const parts = key.split('.');
    const modId = parts[1];
    const slotId = parts.slice(2).join('.');
    if (!modId || !slotId) return base;

    const nextInstr = { ...(base.module_instructions || {}) };
    const modMap = { ...(nextInstr[modId] || {}) };
    if (before == null || String(before).trim() === '') {
      delete modMap[slotId];
    } else {
      modMap[slotId] = String(before);
    }
    if (Object.keys(modMap).length === 0) {
      delete nextInstr[modId];
    } else {
      nextInstr[modId] = modMap;
    }
    return { ...base, module_instructions: nextInstr };
  }

  if (key.startsWith('stats.')) {
    const stat = key.slice('stats.'.length);
    const md = { ...(base.module_data || {}) };
    const rpg = { ...(md.wb_core_rpg || {}) };
    const stats = { ...(rpg.stats || {}) };
    if (before == null) {
      delete stats[stat];
    } else {
      stats[stat] = before;
    }
    rpg.stats = stats;
    if (stat === 'vitality') {
      const vit = typeof stats.vitality === 'number' ? stats.vitality : 10;
      const maxHp = vit * 7 + 2;
      rpg.max_hp = maxHp;
      rpg.hp = maxHp;
    }
    md.wb_core_rpg = rpg;
    return { ...base, module_data: md };
  }

  if (key.startsWith('skills.')) {
    const skillId = key.slice('skills.'.length);
    const md = { ...(base.module_data || {}) };
    const rpg = { ...(md.wb_core_rpg || {}) };
    const skills = { ...(rpg.skills || {}) };
    if (before == null) {
      delete skills[skillId];
    } else {
      skills[skillId] = cloneValue(before);
    }
    rpg.skills = skills;
    md.wb_core_rpg = rpg;
    return { ...base, module_data: md };
  }

  if (key === 'backstory') {
    const nextVal = before == null ? '' : String(before);
    const next = { ...base, backstory: nextVal };
    if (base.module_data?.wb_core_rpg || (base.enabled_modules || []).includes('wb_core_rpg')) {
      const md = { ...(base.module_data || {}) };
      md.wb_core_rpg = { ...(md.wb_core_rpg || {}), backstory: nextVal };
      next.module_data = md;
    }
    return next;
  }

  if (!key) return base;
  return { ...base, [key]: cloneValue(before) };
}
