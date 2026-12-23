import test from 'node:test';
import assert from 'node:assert/strict';
import { splitStageSentences, stripStageHiddenBlocks } from '../src/lib/stageSegments.js';

test('splits multi-sentence prose while respecting abbreviations and tiny lead-ins', () => {
  const text = 'Dr. Vance stepped into the dim room. "Oh!" She caught her breath as the door clicked shut. Outside, rain drummed against the glass.';
  const segs = splitStageSentences(text, { isComplete: true });
  assert.equal(segs.length, 3);
  assert.equal(segs[0].text, 'Dr. Vance stepped into the dim room.');
  assert.equal(segs[1].text, '"Oh!" She caught her breath as the door clicked shut.');
  assert.equal(segs[2].text, 'Outside, rain drummed against the glass.');
  assert.ok(segs.every((s) => s.complete === true));
});

test('splits multi-sentence quotes into individual sentence beats while preserving quote and color wrappers', () => {
  const text = '<pink>"Stay close to me. Don\'t look away."</pink> Her hand rested warmly on his chest.';
  const segs = splitStageSentences(text, { isComplete: true });
  assert.equal(segs.length, 3);
  assert.equal(segs[0].text, '<pink>"Stay close to me."</pink>');
  assert.equal(segs[1].text, '<pink>"Don\'t look away."</pink>');
  assert.equal(segs[2].text, 'Her hand rested warmly on his chest.');
});

test('marks trailing unfinished streaming sentence as complete=false', () => {
  const stream = 'The candle flickered once before going out. In the sudden hush, she leaned';
  const segs = splitStageSentences(stream, { isComplete: false });
  assert.equal(segs.length, 2);
  assert.equal(segs[0].complete, true);
  assert.equal(segs[0].text, 'The candle flickered once before going out.');
  assert.equal(segs[1].complete, false);
  assert.equal(segs[1].text, 'In the sudden hush, she leaned');
});

test('strips hidden details and internal_states blocks cleanly', () => {
  const raw = '<internal_states>mood: tense</internal_states>\n\nWarm candlelight spilled across the table.\n\n<details><summary>Stats</summary>HP: 10</details>';
  assert.ok(!stripStageHiddenBlocks(raw).includes('mood: tense'));
  const segs = splitStageSentences(raw, { isComplete: true });
  assert.equal(segs.length, 1);
  assert.equal(segs[0].text, 'Warm candlelight spilled across the table.');
});

test('holds back partial and unclosed HTML comments during stage streaming until closed', () => {
  const full = 'You step into the hall.\n\n<!-- Hidden note: deferred trait. -->\n\nA bell tolls.';
  const start = full.indexOf('<!--');
  const end = full.indexOf('-->') + 3;

  for (let i = start + 1; i < end; i += 1) {
    const segs = splitStageSentences(full.slice(0, i), { isComplete: false });
    assert.equal(segs.length, 1);
    assert.equal(segs[0].text, 'You step into the hall.');
  }

  const finalSegs = splitStageSentences(full, { isComplete: true });
  assert.deepEqual(finalSegs.map((s) => s.text), ['You step into the hall.', 'A bell tolls.']);
});
