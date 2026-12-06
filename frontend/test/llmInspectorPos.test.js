import assert from 'node:assert/strict';
import test from 'node:test';
import {
  clampInspectorPosition,
  defaultInspectorPosition,
  parseSavedInspectorPosition,
} from '../src/lib/llmInspectorPos.js';

test('defaultInspectorPosition uses desktop offset on >=1024px and lifted offset on mobile', () => {
  assert.deepEqual(defaultInspectorPosition(1280, 800), { x: 16, y: 16 });
  assert.deepEqual(defaultInspectorPosition(1024, 800), { x: 16, y: 16 });
  assert.deepEqual(defaultInspectorPosition(1023, 800), { x: 16, y: 80 });
  assert.deepEqual(defaultInspectorPosition(390, 844), { x: 16, y: 80 });
});

test('defaultInspectorPosition clamps cleanly on tiny viewports', () => {
  assert.deepEqual(defaultInspectorPosition(40, 100), { x: 8, y: 40 });
  assert.deepEqual(defaultInspectorPosition(40, 50), { x: 8, y: 8 });
});

test('clampInspectorPosition keeps coords inside viewport and supports full-width drag', () => {
  assert.deepEqual(clampInspectorPosition({ x: -20, y: -5 }, 1280, 800), { x: 8, y: 8 });

  // Dragging beyond the old 400px cap across a wide viewport
  assert.deepEqual(clampInspectorPosition({ x: 900, y: 200 }, 1280, 800), { x: 900, y: 200 });
  assert.deepEqual(clampInspectorPosition({ x: 2000, y: 2000 }, 1280, 800), { x: 1208, y: 740 });

  // Respects measured button dimensions
  assert.deepEqual(
    clampInspectorPosition({ x: 1200, y: 780 }, 1280, 800, 100, 50),
    { x: 1172, y: 726 },
  );

  // Falls back cleanly when measured button dimensions are missing or non-positive
  assert.deepEqual(
    clampInspectorPosition({ x: 2000, y: 2000 }, 1280, 800, 0, undefined),
    { x: 1208, y: 740 },
  );
  assert.deepEqual(
    clampInspectorPosition({ x: 2000, y: 2000 }, 1280, 800, Number.NaN, -10),
    { x: 1208, y: 740 },
  );

  // Re-clamps when viewport shrinks
  assert.deepEqual(clampInspectorPosition({ x: 900, y: 700 }, 600, 400), { x: 528, y: 340 });
});

test('parseSavedInspectorPosition parses and clamps valid coords and rejects malformed input', () => {
  assert.deepEqual(
    parseSavedInspectorPosition('{"x":500,"y":120}', 1280, 800),
    { x: 500, y: 120 },
  );
  assert.deepEqual(
    parseSavedInspectorPosition('{"x":5000,"y":5000}', 1280, 800),
    { x: 1208, y: 740 },
  );

  for (const invalid of [
    null,
    undefined,
    '',
    '{bad json',
    'null',
    '42',
    '"text"',
    '[]',
    '{"x":100}',
    '{"y":100}',
    '{"x":"100","y":50}',
    '{"x":null,"y":50}',
    JSON.stringify({ x: Number.NaN, y: 10 }),
    JSON.stringify({ x: Infinity, y: 10 }),
  ]) {
    assert.deepEqual(
      parseSavedInspectorPosition(invalid, 1280, 800),
      { x: 16, y: 16 },
      `expected desktop default for ${String(invalid)}`,
    );
    assert.deepEqual(
      parseSavedInspectorPosition(invalid, 390, 844),
      { x: 16, y: 80 },
      `expected mobile default for ${String(invalid)}`,
    );
  }
});
