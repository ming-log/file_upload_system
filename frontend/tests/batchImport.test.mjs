import test from 'node:test';
import assert from 'node:assert/strict';

import { localizeBatchFailureReason } from '../src/app/components/batchImportErrors.ts';
import {
  createUserCorrectionDrafts,
  mapUserBatchFailures,
  parseUserImport,
  resolveUserCorrectionDrafts,
  rowsForUserRetry,
  successfulUserAccounts,
  validateUserImportRows,
} from '../src/app/components/admin/userBatchImport.ts';
import {
  createStudentCorrectionDrafts,
  mapStudentBatchFailures,
  parseStudentSheet,
  resolveStudentCorrectionDrafts,
  rowsForStudentRetry,
  successfulStudentIds,
  validateStudentImportRows,
} from '../src/app/components/teacher/studentBatchImport.ts';

test('administrator preview keeps visible line numbers and quoted fields', () => {
  const input = [
    '角色,账号,姓名,邮箱,初始密码',
    '教师,teacher01,李老师,li@example.com,secret1',
    '',
    '管理员,"admin,02",副管理员,admin2@example.com,secret2',
  ].join('\n');
  const preview = parseUserImport(input);

  assert.deepEqual(preview.issues, []);
  assert.equal(preview.rows[0].lineNumber, 2);
  assert.equal(preview.rows[1].lineNumber, 4);
  assert.equal(preview.rows[1].account, 'admin,02');
  assert.equal(preview.rows[1].password, 'secret2');
});

test('administrator CSV rejects unclosed quotes and extra columns instead of truncating', () => {
  const preview = parseUserImport([
    '教师,"teacher01,李老师,li@example.com,secret1',
    '教师,teacher02,王老师,wang@example.com,secret2,不应被截断',
  ].join('\n'));

  assert.equal(preview.rows.length, 0);
  assert.equal(preview.issues.length, 2);
  assert.match(preview.issues[0].message, /引号未闭合/);
  assert.match(preview.issues[1].message, /列数必须正好为 5/);
  assert.ok(!preview.rows.some(row => row.password === 'secret2'));
});

test('administrator failures localize server codes and map zero-based request indexes', () => {
  const preview = parseUserImport([
    '教师,teacher01,李老师,li@example.com,secret1',
    '教师,teacher02,王老师,wang@example.com,secret2',
    '教师,teacher03,赵老师,zhao@example.com,secret3',
  ].join('\n'));
  const failures = mapUserBatchFailures(
    { failures: [{ row_id: 1, reason: 'DUPLICATE_ACCOUNT' }] },
    preview.rows,
  );

  assert.equal(failures.length, 1);
  assert.equal(failures[0].lineNumber, 2);
  assert.equal(failures[0].account, 'teacher02');
  assert.equal(failures[0].reason, '账号已存在，或与学生的登录账号冲突');
  assert.deepEqual(
    rowsForUserRetry(preview.rows, failures).map(row => row.account),
    ['teacher02'],
  );
});

test('administrator correction edits only failed rows and preserves original line and password', () => {
  const preview = parseUserImport([
    '教师,teacher01,李老师,li@example.com,secret1',
    '教师,teacher02,王老师,wang@example.com,secret2',
    '教师,teacher03,赵老师,zhao@example.com,secret3',
  ].join('\n'));
  const failures = mapUserBatchFailures(
    { failures: [{ row_id: 1, reason: 'DUPLICATE_ACCOUNT' }] },
    preview.rows,
  );
  const retryRows = rowsForUserRetry(preview.rows, failures);
  const drafts = createUserCorrectionDrafts(retryRows);
  drafts[0] = { ...drafts[0], account: 'teacher02-new' };
  const corrected = resolveUserCorrectionDrafts(drafts);
  const committed = successfulUserAccounts(preview.rows, failures);
  const validated = validateUserImportRows(corrected, [...committed, 'existing-account']);

  assert.equal(corrected.length, 1);
  assert.equal(corrected[0].lineNumber, 2);
  assert.equal(corrected[0].account, 'teacher02-new');
  assert.equal(corrected[0].password, 'secret2');
  assert.deepEqual(validated.issues, []);
  assert.deepEqual(validated.rows.map(row => row.account), ['teacher02-new']);
  assert.deepEqual(committed, ['teacher01', 'teacher03']);
});

test('administrator correction revalidates duplicates within the failed subset', () => {
  const rows = [
    { lineNumber: 7, role: 'teacher', account: 'teacher07', name: '甲', email: 'a@example.com', password: 'secret7' },
    { lineNumber: 9, role: 'teacher', account: 'teacher09', name: '乙', email: 'b@example.com', password: 'secret9' },
  ];
  const result = validateUserImportRows(rows, []);
  const drafts = createUserCorrectionDrafts(result.rows);
  drafts[1] = { ...drafts[1], account: 'teacher07' };
  const validated = validateUserImportRows(resolveUserCorrectionDrafts(drafts), []);

  assert.equal(validated.rows.length, 1);
  assert.equal(validated.rows[0].lineNumber, 7);
  assert.equal(validated.issues[0].lineNumber, 9);
});

test('student preview preserves leading zero and spreadsheet row numbers', () => {
  const preview = parseStudentSheet([
    ['学号', '姓名', '邮箱', '初始密码'],
    ['0012301', '张三', '', 'secret1'],
    ['2026002', '李四', 'li@example.com', 'secret2'],
  ]);

  assert.equal(preview.issues.length, 0);
  assert.equal(preview.rows[0].studentId, '0012301');
  assert.equal(preview.rows[0].lineNumber, 2);
  assert.equal(preview.rows[1].lineNumber, 3);
});

test('student string row_id maps to original spreadsheet row and retries only that row', () => {
  const preview = parseStudentSheet([
    ['学号', '姓名', '邮箱', '初始密码'],
    ['0012301', '张三', '', 'secret1'],
    ['0012302', '李四', '', 'secret2'],
    ['0012303', '王五', '', 'secret3'],
  ]);
  const failures = mapStudentBatchFailures(
    { failures: [{ row_id: '0012302', reason: 'DUPLICATE_STUDENT_ID' }] },
    preview.rows,
  );

  assert.equal(failures[0].lineNumber, 3);
  assert.equal(failures[0].studentId, '0012302');
  assert.equal(failures[0].reason, '该学号在本校已存在');
  assert.deepEqual(
    rowsForStudentRetry(preview.rows, failures).map(row => row.studentId),
    ['0012302'],
  );
});

test('student correction changes only failed row, keeps Excel row and retries it alone', () => {
  const preview = parseStudentSheet([
    ['学号', '姓名', '邮箱', '初始密码'],
    ['0012301', '张三', '', 'secret1'],
    ['0012302', '李四', '', 'secret2'],
    ['0012303', '王五', '', 'secret3'],
  ]);
  const failures = mapStudentBatchFailures(
    { failures: [{ row_id: '0012302', reason: 'DUPLICATE_STUDENT_ID' }] },
    preview.rows,
  );
  const drafts = createStudentCorrectionDrafts(rowsForStudentRetry(preview.rows, failures));
  drafts[0] = { ...drafts[0], studentId: '0012302-new' };
  const corrected = resolveStudentCorrectionDrafts(drafts);
  const committed = successfulStudentIds(preview.rows, failures);
  const validated = validateStudentImportRows(corrected, [...committed, 'existing-id']);

  assert.equal(corrected.length, 1);
  assert.equal(corrected[0].lineNumber, 3);
  assert.equal(corrected[0].studentId, '0012302-new');
  assert.equal(corrected[0].password, 'secret2');
  assert.deepEqual(validated.issues, []);
  assert.deepEqual(validated.rows.map(row => row.studentId), ['0012302-new']);
  assert.deepEqual(committed, ['0012301', '0012303']);
});

test('student validation rejects missing individual passwords and local duplicates', () => {
  const preview = parseStudentSheet([
    ['学号', '姓名', '邮箱', '初始密码'],
    ['001', '张三', '', ''],
    ['002', '李四', '', '12345'],
    ['003', '王五', '', 'secret3'],
    ['003', '王五重复', '', 'secret4'],
  ]);

  assert.equal(preview.rows.length, 1);
  assert.deepEqual(preview.issues.map(issue => issue.lineNumber), [2, 3, 5]);
});

test('unknown English batch codes never leak raw into the UI', () => {
  assert.equal(localizeBatchFailureReason('SOME_NEW_CODE'), '操作失败（SOME_NEW_CODE）');
  assert.equal(localizeBatchFailureReason('DUPLICATE_FUTURE_FIELD'), '数据重复，请检查账号、学号或邮箱是否已存在');
  assert.equal(localizeBatchFailureReason('保存失败'), '保存失败');
});
