import test from 'node:test';
import assert from 'node:assert/strict';
import { parseDateTime } from '../../datetime.ts';
import {
  csvCell,
  filterAssignmentRoster,
  isValidDeadlineValue,
  matchesAssignmentSearch,
  missingRosterCsv,
  resolveAssignmentDeadlineForSave,
  toggleExclusiveAllowedType,
  validateAssignmentSize,
} from './assignmentManagement.ts';

test('作业搜索覆盖标题与课程名称', () => {
  const item = { title: '第一次实验报告', courseName: '数据结构' };
  assert.equal(matchesAssignmentSearch(item, '实验'), true);
  assert.equal(matchesAssignmentSearch(item, '数据'), true);
  assert.equal(matchesAssignmentSearch(item, '算法'), false);
  assert.equal(matchesAssignmentSearch(item, '  '), true);
});

test('选择所有文件会与扩展名互斥', () => {
  assert.deepEqual(toggleExclusiveAllowedType(['.pdf', '.docx'], '*'), ['*']);
  assert.deepEqual(toggleExclusiveAllowedType(['*'], '.pdf'), ['.pdf']);
});

test('单文件大小只接受 1–500 MiB', () => {
  assert.equal(validateAssignmentSize(1), null);
  assert.equal(validateAssignmentSize(500), null);
  assert.equal(validateAssignmentSize(0.99), '单个文件大小限制须为 1–500 MiB');
  assert.equal(validateAssignmentSize(501), '单个文件大小限制须为 1–500 MiB');
  assert.notEqual(validateAssignmentSize(Number.NaN), null);
  assert.equal(isValidDeadlineValue('2026-07-05T10:00'), true);
  assert.equal(isValidDeadlineValue(''), false);
});

test('教师名单筛选保持原顺序并可搜索', () => {
  const students = [
    { id: '1', studentId: '2026001', name: '张三' },
    { id: '2', studentId: '2026002', name: '李四' },
    { id: '3', studentId: '2026003', name: '王五' },
  ];
  const submitted = new Set(['1', '3']);
  assert.deepEqual(filterAssignmentRoster(students, submitted, 'missing', '').map(s => s.id), ['2']);
  assert.deepEqual(filterAssignmentRoster(students, submitted, 'submitted', '').map(s => s.id), ['1', '3']);
  assert.deepEqual(filterAssignmentRoster(students, submitted, 'all', '2026003').map(s => s.id), ['3']);
});

test('未交名单 CSV 转义公式和引号', () => {
  assert.equal(csvCell('=HYPERLINK("x")'), '"\'=HYPERLINK(""x"")"');
  const csv = missingRosterCsv('作业,一', [{ studentId: '+2026001', name: '张三' }]);
  assert.match(csv, /^﻿"作业","学号","姓名","提交状态"/);
  assert.match(csv, /"作业,一","'\+2026001","张三","未提交"/);
});

test('编辑未改截止时保留原始秒，即使历史截止已过期', () => {
  const result = resolveAssignmentDeadlineForSave({
    displayedValue: '2026-07-05T10:00',
    originalDeadline: '2026-07-05 10:00:42',
    originalDisplayedValue: '2026-07-05T10:00',
    nowMs: parseDateTime('2026-07-05T10:00:50')?.getTime() ?? 0,
    parseMs: value => parseDateTime(value)?.getTime() ?? null,
  });
  assert.equal(result.error, null);
  assert.equal(result.keptOriginal, true);
  assert.equal(result.deadline, '2026-07-05 10:00:42');
});

test('新建或实际修改截止必须严格晚于当前时间', () => {
  const parseMs = value => parseDateTime(value)?.getTime() ?? null;
  const nowMs = parseDateTime('2026-07-05T10:00:00')?.getTime() ?? 0;
  const past = resolveAssignmentDeadlineForSave({
    displayedValue: '2026-07-05T09:59',
    originalDeadline: null,
    originalDisplayedValue: '',
    nowMs,
    parseMs,
  });
  assert.match(past.error || '', /晚于当前/);

  const equal = resolveAssignmentDeadlineForSave({
    displayedValue: '2026-07-05T10:00',
    originalDeadline: null,
    originalDisplayedValue: '',
    nowMs,
    parseMs,
  });
  assert.match(equal.error || '', /晚于当前/);

  const future = resolveAssignmentDeadlineForSave({
    displayedValue: '2026-07-05T10:01',
    originalDeadline: null,
    originalDisplayedValue: '',
    nowMs,
    parseMs,
  });
  assert.equal(future.error, null);
  assert.equal(future.deadline, '2026-07-05T10:01');
  assert.equal(future.keptOriginal, false);
});
