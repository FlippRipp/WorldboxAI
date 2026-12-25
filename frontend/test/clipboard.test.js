import assert from 'node:assert/strict';
import test from 'node:test';
import { copyTextToClipboard } from '../src/lib/clipboard.js';

function makeMockDocument({ execResult = true, execThrows = false } = {}) {
  const appended = [];
  const removed = [];
  let lastCreated = null;
  const doc = {
    body: {
      appendChild(el) {
        appended.push(el);
      },
      removeChild(el) {
        removed.push(el);
      },
    },
    createElement(tag) {
      assert.equal(tag, 'textarea');
      lastCreated = {
        value: '',
        style: {},
        attrs: {},
        focused: false,
        selected: false,
        selectionRange: null,
        setAttribute(k, v) {
          this.attrs[k] = v;
        },
        focus() {
          this.focused = true;
        },
        select() {
          this.selected = true;
        },
        setSelectionRange(start, end) {
          this.selectionRange = [start, end];
        },
      };
      return lastCreated;
    },
    execCommand(cmd) {
      assert.equal(cmd, 'copy');
      if (execThrows) throw new Error('execCommand failed');
      return execResult;
    },
  };
  return { doc, appended, removed, getLastCreated: () => lastCreated };
}

test('copyTextToClipboard uses navigator.clipboard.writeText when available', async () => {
  let written = null;
  const ok = await copyTextToClipboard('{"id":"abc"}', {
    navigator: {
      clipboard: {
        async writeText(text) {
          written = text;
        },
      },
    },
  });
  assert.equal(ok, true);
  assert.equal(written, '{"id":"abc"}');
});

test('copyTextToClipboard falls back to textarea + execCommand when Clipboard API rejects', async () => {
  const { doc, appended, removed, getLastCreated } = makeMockDocument({ execResult: true });
  const ok = await copyTextToClipboard('{"hello":"world"}', {
    navigator: {
      clipboard: {
        async writeText() {
          throw new Error('NotAllowedError');
        },
      },
    },
    document: doc,
  });
  assert.equal(ok, true);
  const el = getLastCreated();
  assert.equal(el.value, '{"hello":"world"}');
  assert.equal(el.focused, true);
  assert.equal(el.selected, true);
  assert.deepEqual(el.selectionRange, [0, 17]);
  assert.equal(appended.length, 1);
  assert.equal(removed.length, 1);
  assert.equal(appended[0], removed[0]);
});

test('copyTextToClipboard returns false and still cleans up textarea when execCommand fails', async () => {
  const { doc, appended, removed } = makeMockDocument({ execThrows: true });
  const ok = await copyTextToClipboard('test', { document: doc });
  assert.equal(ok, false);
  assert.equal(appended.length, 1);
  assert.equal(removed.length, 1);
});

test('copyTextToClipboard returns false when neither Clipboard API nor document is available', async () => {
  assert.equal(await copyTextToClipboard('test', {}), false);
});
