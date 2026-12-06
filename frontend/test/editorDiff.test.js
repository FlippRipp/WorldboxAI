import assert from 'node:assert/strict';
import test from 'node:test';
import { computeLineDiff, revertDraftChange } from '../src/lib/editorDiff.js';

test('computeLineDiff handles unchanged, insert, delete, replace, and empty strings', () => {
  assert.deepEqual(computeLineDiff('', ''), []);
  assert.deepEqual(computeLineDiff('', 'alpha\nbeta'), [
    { type: 'add', text: 'alpha' },
    { type: 'add', text: 'beta' },
  ]);
  assert.deepEqual(computeLineDiff('alpha\nbeta', ''), [
    { type: 'remove', text: 'alpha' },
    { type: 'remove', text: 'beta' },
  ]);

  const ops = computeLineDiff('line1\nold line\nline3', 'line1\nnew line\nextra\nline3');
  assert.deepEqual(ops, [
    { type: 'same', text: 'line1' },
    { type: 'remove', text: 'old line' },
    { type: 'add', text: 'new line' },
    { type: 'add', text: 'extra' },
    { type: 'same', text: 'line3' },
  ]);
});

test('revertDraftChange restores top-level scalars and clears/restores module instructions', () => {
  const draft = {
    name: 'New Title',
    module_instructions: {
      wb_core_rpg: {
        skill_options: 'Custom skills.',
        xp_judgment: 'Strict XP.',
      },
    },
  };

  const revertedName = revertDraftChange(draft, { key: 'name', before: 'Old Title', after: 'New Title' });
  assert.equal(revertedName.name, 'Old Title');

  // Clearing a newly added instruction slot removes both the slot and empty module key
  const singleInstrDraft = {
    module_instructions: { wb_core_rpg: { skill_options: 'Custom skills.' } },
  };
  const clearedInstr = revertDraftChange(singleInstrDraft, {
    key: 'module_instructions.wb_core_rpg.skill_options',
    before: '',
    after: 'Custom skills.',
  });
  assert.deepEqual(clearedInstr.module_instructions, {});

  // Restoring a non-empty previous instruction keeps sibling slots intact
  const restoredInstr = revertDraftChange(draft, {
    key: 'module_instructions.wb_core_rpg.skill_options',
    before: 'Previous skills.',
    after: 'Custom skills.',
  });
  assert.equal(restoredInstr.module_instructions.wb_core_rpg.skill_options, 'Previous skills.');
  assert.equal(restoredInstr.module_instructions.wb_core_rpg.xp_judgment, 'Strict XP.');
});

test('revertDraftChange restores vitality HP, deletes newly added skills, and syncs backstory', () => {
  const draft = {
    backstory: 'Edited backstory',
    enabled_modules: ['wb_core_rpg'],
    module_data: {
      wb_core_rpg: {
        backstory: 'Edited backstory',
        stats: { power: 10, vitality: 16 },
        hp: 114,
        max_hp: 114,
        skills: {
          new_skill: { type: 'active', rating: 5, description: 'New', trigger_words: [] },
          old_skill: { type: 'passive', rating: 8, description: 'Edited', trigger_words: [] },
        },
      },
    },
  };

  const afterVit = revertDraftChange(draft, { key: 'stats.vitality', before: 12, after: 16 });
  assert.equal(afterVit.module_data.wb_core_rpg.stats.vitality, 12);
  assert.equal(afterVit.module_data.wb_core_rpg.max_hp, 12 * 7 + 2);
  assert.equal(afterVit.module_data.wb_core_rpg.hp, 12 * 7 + 2);

  // Reverting a newly added skill (before: null) deletes the key rather than storing null
  const afterDelSkill = revertDraftChange(draft, { key: 'skills.new_skill', before: null });
  assert.equal('new_skill' in afterDelSkill.module_data.wb_core_rpg.skills, false);
  assert.ok('old_skill' in afterDelSkill.module_data.wb_core_rpg.skills);

  // Reverting an edited skill restores the previous skill object
  const prevSkill = { type: 'passive', rating: 4, description: 'Original', trigger_words: [] };
  const afterRestoreSkill = revertDraftChange(draft, { key: 'skills.old_skill', before: prevSkill });
  assert.deepEqual(afterRestoreSkill.module_data.wb_core_rpg.skills.old_skill, prevSkill);

  // Reverting backstory updates both top-level and wb_core_rpg.backstory
  const afterBackstory = revertDraftChange(draft, { key: 'backstory', before: 'Original backstory' });
  assert.equal(afterBackstory.backstory, 'Original backstory');
  assert.equal(afterBackstory.module_data.wb_core_rpg.backstory, 'Original backstory');
});
