import test from 'node:test';
import assert from 'node:assert/strict';
import {
  addSubmissionFiles,
  canSubmitInState,
  compareStudentStates,
  filterRoster,
  formatByteSize,
  getStudentSubmissionState,
  getSubmissionUsage,
  submissionBlockingError,
  submissionPolicyFromAssignment,
} from './assignmentSubmission.ts';

const deadline = Date.parse('2026-07-05T10:00:00+08:00');
const MiB = 1024 * 1024;

function fakeFile(name, size, type = 'application/pdf') {
  return { name, size, type, lastModified: 1 };
}

test('四种提交状态及截止时刻边界', () => {
  assert.equal(getStudentSubmissionState(deadline, false, deadline - 1), 'pending');
  assert.equal(getStudentSubmissionState(deadline, false, deadline), 'pending');
  assert.equal(getStudentSubmissionState(deadline, true, deadline), 'submitted-open');
  assert.equal(getStudentSubmissionState(deadline, false, deadline + 1), 'overdue-unsubmitted');
  assert.equal(getStudentSubmissionState(deadline, true, deadline + 1), 'submitted-overdue');
  assert.equal(canSubmitInState('pending'), true);
  assert.equal(canSubmitInState('submitted-open'), true);
  assert.equal(canSubmitInState('overdue-unsubmitted'), false);
  assert.equal(canSubmitInState('submitted-overdue'), false);
});

test('截止时间无法解析时禁用提交', () => {
  assert.equal(getStudentSubmissionState(null, false, Date.now()), 'deadline-invalid');
  assert.equal(canSubmitInState('deadline-invalid'), false);
});

test('待交作业优先且开放作业按截止时间升序', () => {
  const values = [
    ['submitted-overdue', deadline - 100],
    ['overdue-unsubmitted', deadline - 200],
    ['submitted-open', deadline + 300],
    ['pending', deadline + 200],
    ['pending', deadline + 100],
  ];
  values.sort((a, b) => compareStudentStates(a[0], a[1], b[0], b[1]));
  assert.deepEqual(values.map(v => `${v[0]}:${v[1]}`), [
    `pending:${deadline + 100}`,
    `pending:${deadline + 200}`,
    `submitted-open:${deadline + 300}`,
    `overdue-unsubmitted:${deadline - 200}`,
    `submitted-overdue:${deadline - 100}`,
  ]);
});

test('混选保留合法文件并逐项说明空文件、类型、大小和重复项', () => {
  const valid = new File(['ok'], 'report.pdf', { type: 'application/pdf' });
  const result = addSubmissionFiles([valid], [
    new File([''], 'empty.pdf'),
    new File(['plain'], 'notes.txt'),
    new File([new Uint8Array(1024 * 1024 + 1)], 'large.pdf'),
    new File(['ok'], 'report.pdf'),
    new File(['image'], 'cover.png'),
  ], { allowedTypes: ['.pdf', '.png'], maxFileSizeMB: 1 });

  assert.deepEqual(result.files.map(f => f.name), ['report.pdf', 'cover.png']);
  assert.equal(result.addedCount, 1);
  assert.deepEqual(result.issues.map(i => i.kind), ['empty', 'type', 'size', 'duplicate']);
});

test('自定义整单规则在件数、总量和备注的恰好边界允许，超出一项即阻止', () => {
  const policy = {
    allowedTypes: ['.pdf'],
    maxFileSizeMB: 5,
    maxTotalBytes: 8 * MiB,
    maxFiles: 2,
    maxCommentChars: 4,
  };
  const first = fakeFile('part-1.pdf', 4 * MiB);
  const second = fakeFile('part-2.pdf', 4 * MiB);
  const result = addSubmissionFiles([], [first, second], policy);

  assert.deepEqual(result.files.map(file => file.name), ['part-1.pdf', 'part-2.pdf']);
  const exact = getSubmissionUsage(result.files, '边界备注', policy);
  assert.equal(exact.fileCount, 2);
  assert.equal(exact.totalBytes, 8 * MiB);
  assert.equal(exact.commentLength, 4);
  assert.equal(exact.withinLimits, true);
  assert.equal(submissionBlockingError(result.files, '边界备注', policy), null);

  const overflow = getSubmissionUsage(result.files, '边界备注!', policy);
  assert.equal(overflow.commentOverflow, true);
  assert.match(submissionBlockingError(result.files, '边界备注!', policy), /超过 4 个字符上限/);

  const emojiBoundary = getSubmissionUsage(result.files, '😀😀😀😀', policy);
  assert.equal(emojiBoundary.commentLength, 4);
  assert.equal(emojiBoundary.commentOverflow, false);
});

test('混选时合规文件保留，件数和整单超限项逐项说明原因', () => {
  const policy = {
    allowedTypes: ['.pdf'],
    maxFileSizeMB: 5,
    maxTotalBytes: 8 * MiB,
    maxFiles: 3,
  };
  const existing = fakeFile('existing.pdf', 3 * MiB);
  const result = addSubmissionFiles([existing], [
    fakeFile('exact.pdf', 4 * MiB),
    fakeFile('too-much.pdf', 2 * MiB),
    fakeFile('third.pdf', 1),
    fakeFile('fourth.pdf', 1),
    fakeFile('notes.txt', 1),
  ], policy);

  assert.deepEqual(result.files.map(file => file.name), ['existing.pdf', 'exact.pdf', 'third.pdf']);
  assert.deepEqual(result.issues.map(issue => [issue.fileName, issue.kind]), [
    ['too-much.pdf', 'total'],
    ['fourth.pdf', 'count'],
    ['notes.txt', 'type'],
  ]);
  assert.match(result.issues[0].reason, /超过 8 MiB 整单上限/);
  assert.match(result.issues[1].reason, /最多提交 3 个文件/);
});

test('移除已选文件后可重新选择并保持在同一边界内', () => {
  const policy = {
    allowedTypes: ['.pdf'],
    maxFileSizeMB: 5,
    maxTotalBytes: 8 * MiB,
    maxFiles: 2,
    maxCommentChars: 20,
  };
  const first = fakeFile('one.pdf', 4 * MiB);
  const second = fakeFile('two.pdf', 4 * MiB);
  const third = fakeFile('three.pdf', 4 * MiB);

  const full = addSubmissionFiles([first], [second, third], policy);
  assert.deepEqual(full.files.map(file => file.name), ['one.pdf', 'two.pdf']);
  assert.equal(full.issues[0].kind, 'count');

  const afterRemoval = addSubmissionFiles(full.files.slice(1), [third], policy);
  assert.deepEqual(afterRemoval.files.map(file => file.name), ['two.pdf', 'three.pdf']);
  assert.equal(afterRemoval.issues.length, 0);
  assert.equal(getSubmissionUsage(afterRemoval.files, '', policy).withinLimits, true);
});

test('旧响应缺少整单字段时不猜测环境默认值', () => {
  const policy = submissionPolicyFromAssignment({
    allowedFileTypes: ['.pdf'],
    maxFileSizeMB: 5,
  });
  assert.equal(policy.maxTotalBytes, undefined);
  assert.equal(policy.maxFiles, undefined);
  assert.equal(policy.maxCommentChars, undefined);

  const files = [fakeFile('a.pdf', 4 * MiB), fakeFile('b.pdf', 4 * MiB), fakeFile('c.pdf', 4 * MiB)];
  const result = addSubmissionFiles([], files, policy);
  assert.equal(result.files.length, 3);
  assert.equal(result.issues.length, 0);
  assert.equal(getSubmissionUsage(result.files, '旧响应备注', policy).withinLimits, true);
  assert.equal(formatByteSize(8 * MiB), '8 MiB');
});

test('教师名单支持未交/已交筛选和学号姓名搜索', () => {
  const students = [
    { id: '1', studentId: '2026001', name: '张三' },
    { id: '2', studentId: '2026002', name: '李四' },
    { id: '3', studentId: '2026003', name: 'Alice' },
  ];
  const submitted = new Set(['1']);
  assert.deepEqual(filterRoster(students, submitted, 'missing', '').map(s => s.id), ['2', '3']);
  assert.deepEqual(filterRoster(students, submitted, 'submitted', '').map(s => s.id), ['1']);
  assert.deepEqual(filterRoster(students, submitted, 'all', '2026002').map(s => s.id), ['2']);
  assert.deepEqual(filterRoster(students, submitted, 'all', 'alice').map(s => s.id), ['3']);
});
