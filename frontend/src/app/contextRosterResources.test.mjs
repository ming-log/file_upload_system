import test from 'node:test';
import assert from 'node:assert/strict';

import {
  ClassRosterSelection,
  invalidateClassStudentResources,
} from './context.tsx';

test('A→班级列表→B→班级列表→A 不会复用被覆盖的单数组名册标记', () => {
  const selection = new ClassRosterSelection();
  const loaded = new Set(['classes']);

  assert.equal(selection.enter('A'), true);
  loaded.add('students:A');
  assert.equal(selection.enter('A'), false);

  assert.equal(selection.leave(), true);
  invalidateClassStudentResources(loaded);
  assert.equal(loaded.has('students:A'), false);

  assert.equal(selection.enter('B'), true);
  loaded.add('students:B');
  assert.equal(selection.leave(), true);
  invalidateClassStudentResources(loaded);
  assert.equal(loaded.has('students:B'), false);

  assert.equal(selection.enter('A'), true);
  assert.equal(selection.currentClassId, 'A');
  assert.equal(loaded.has('students:A'), false);
});

test('名册失效只清除 students:classId 标记，不误删其他页面资源', () => {
  const loaded = new Set([
    'classes',
    'students:A',
    'students:B',
    'courses',
    'assignments',
    'student-learning',
  ]);

  invalidateClassStudentResources(loaded);

  assert.deepEqual([...loaded], [
    'classes',
    'courses',
    'assignments',
    'student-learning',
  ]);
});
