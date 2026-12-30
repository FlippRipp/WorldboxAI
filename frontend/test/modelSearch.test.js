import assert from 'node:assert/strict';
import test from 'node:test';
import {
  filterModels,
  normalizeModelEntry,
  parseFallbackModels,
  toggleFallbackModel,
} from '../src/lib/modelSearch.js';

const SAMPLE_MODELS = [
  { id: 'anthropic/claude-sonnet-4', name: 'Claude Sonnet 4' },
  { id: 'astorias/kimi-k3.1-pro-uncensored', name: 'Kimi K3.1 Pro Uncensored (Astorias)' },
  { id: 'moonshotai/kimi-k3.1-pro', name: 'Kimi K3.1 Pro' },
  { id: 'moonshotai/kimi-k3.2-flash', name: 'Kimi K3.2 Flash' },
  { id: 'openuncensored/kimi-k3.1-pro-uncensored', name: 'Kimi K3.1 Pro Uncensored (OpenUncensored)' },
  { id: 'TEE/kimi-k3.1-pro-uncensored', name: 'Phala: Kimi K3.1 Pro Uncensored' },
  { id: 'yetalabs/kimi-k3.1-pro-abliterated', name: 'Kimi K3.1 Pro Abliterated (YetaLabs)' },
];

test('searching unprefixed model slug surfaces all author-prefixed variants first', () => {
  const results = filterModels(SAMPLE_MODELS, 'kimi-k3.1-pro-uncensored');
  assert.deepEqual(
    results.map((m) => m.id),
    [
      'astorias/kimi-k3.1-pro-uncensored',
      'openuncensored/kimi-k3.1-pro-uncensored',
      'TEE/kimi-k3.1-pro-uncensored',
    ],
  );
});

test('multi-term search matches across model ID and display name', () => {
  const uncensored = filterModels(SAMPLE_MODELS, 'kimi uncensored');
  assert.deepEqual(
    uncensored.map((m) => m.id),
    [
      'astorias/kimi-k3.1-pro-uncensored',
      'openuncensored/kimi-k3.1-pro-uncensored',
      'TEE/kimi-k3.1-pro-uncensored',
    ],
  );

  const phala = filterModels(SAMPLE_MODELS, 'phala kimi');
  assert.deepEqual(phala.map((m) => m.id), ['TEE/kimi-k3.1-pro-uncensored']);
});

test('empty query preserves catalog order and normalizes string or object entries', () => {
  const results = filterModels(['openai/gpt-4o', { id: 'google/gemini-4-argon', name: 'google/gemini-4-argon' }], '   ');
  assert.deepEqual(results, [
    { id: 'openai/gpt-4o', name: '' },
    { id: 'google/gemini-4-argon', name: '' },
  ]);
  assert.equal(normalizeModelEntry(null), null);
  assert.equal(normalizeModelEntry({ id: '   ' }), null);
});

test('exact and prefix slug matches outrank mid-string matches', () => {
  const models = [
    { id: 'vendor/super-kimi-k3.1-pro-extended', name: 'Super Kimi' },
    { id: 'moonshotai/kimi-k3.1-pro-highspeed', name: 'Kimi K3.1 Pro Highspeed' },
    { id: 'moonshotai/kimi-k3.1-pro', name: 'Kimi K3.1 Pro' },
  ];
  const results = filterModels(models, 'kimi-k3.1-pro');
  assert.deepEqual(results.map((m) => m.id), [
    'moonshotai/kimi-k3.1-pro',
    'moonshotai/kimi-k3.1-pro-highspeed',
    'vendor/super-kimi-k3.1-pro-extended',
  ]);
});

test('parseFallbackModels and toggleFallbackModel handle CSV editing cleanly', () => {
  assert.deepEqual(parseFallbackModels(' a/b , , c/d '), ['a/b', 'c/d']);
  assert.equal(toggleFallbackModel('', 'astorias/kimi-k3.1-pro-uncensored'), 'astorias/kimi-k3.1-pro-uncensored');
  assert.equal(
    toggleFallbackModel('astorias/kimi-k3.1-pro-uncensored', 'TEE/kimi-k3.1-pro-uncensored'),
    'astorias/kimi-k3.1-pro-uncensored, TEE/kimi-k3.1-pro-uncensored',
  );
  // Toggling an existing model (case-insensitively) removes it.
  assert.equal(
    toggleFallbackModel('astorias/kimi-k3.1-pro-uncensored, TEE/kimi-k3.1-pro-uncensored', 'tee/kimi-k3.1-pro-uncensored'),
    'astorias/kimi-k3.1-pro-uncensored',
  );
});
