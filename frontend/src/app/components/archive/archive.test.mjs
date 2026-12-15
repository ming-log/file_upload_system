import test from 'node:test';
import assert from 'node:assert/strict';
import {
  archiveCleanupLabel,
  archiveEmailStatus,
  archiveHidesOriginalAttachments,
  archiveLocksAssignmentEditing,
  archiveStatusLabel,
  archiveTimestampLabel,
  canDownloadArchive,
  canPermanentlyDeleteArchive,
  canRetryArchive,
  clampArchiveProgress,
  formatArchiveBytes,
  formatArchiveCountdown,
  isActiveArchiveStatus,
  isArchiveChanging,
  isTeacherReminderDue,
  MISSING_ARCHIVE_HINT,
  MISSING_ARCHIVE_TITLE,
  shouldPollMissingArchive,
  studentArchiveHint,
} from './archive.ts';

const NOW = Date.parse('2026-12-23T00:00:00Z');

function archive(overrides = {}) {
  return {
    id: 'archive-1',
    assignmentId: 'assignment-1',
    courseId: 'course-1',
    assignmentTitle: '期末报告',
    courseName: '数据库',
    teacherName: '李老师',
    status: 'ready',
    progress: 100,
    archiveSize: 1024,
    originalSize: 2048,
    fileCount: 3,
    archivedAt: '2026-12-16T00:05:00+08:00',
    teacherExpiresAt: '2026-12-23T08:05:00+08:00',
    cleanupStatus: 'completed',
    reminderSentAt: null,
    errorMessage: null,
    canDownload: true,
    ...overrides,
  };
}

test('归档状态与原件入口关闭规则固定且可读', () => {
  assert.equal(archiveStatusLabel('queued'), '等待归档');
  assert.equal(archiveStatusLabel('deleted'), '已彻底删除');
  assert.equal(archiveTimestampLabel('2026-12-16T00:05:00+08:00'), '已归档 2026-12-16 00:05');
  assert.doesNotMatch(archiveTimestampLabel('2026-12-16T00:05:00+08:00'), /下载|归档可下载/);
  assert.equal(MISSING_ARCHIVE_TITLE, '尚未生成归档');
  assert.doesNotMatch(MISSING_ARCHIVE_HINT, /自动排队|自动处理/);
  assert.equal(isActiveArchiveStatus('running'), true);
  assert.equal(isActiveArchiveStatus('ready'), false);
  assert.equal(isArchiveChanging(archive({ status: 'ready', cleanupStatus: 'running' })), true);
  assert.equal(isArchiveChanging(archive({ status: 'ready', cleanupStatus: 'completed' })), false);
  assert.equal(archiveHidesOriginalAttachments(archive({ status: 'ready' })), true);
  assert.equal(archiveHidesOriginalAttachments(archive({ status: 'deleting' })), true);
  assert.equal(archiveHidesOriginalAttachments(archive({ status: 'failed' })), false);
  assert.equal(archiveLocksAssignmentEditing(archive({ status: 'queued' })), true);
  assert.equal(archiveLocksAssignmentEditing(archive({ status: 'ready' })), true);
  assert.equal(archiveLocksAssignmentEditing(archive({ status: 'failed' })), false);
  assert.equal(canRetryArchive(archive({ status: 'failed' })), true);
  assert.equal(canRetryArchive(archive({ status: 'ready', cleanupStatus: 'partial_failed' })), true);
  assert.equal(canRetryArchive(archive({ status: 'ready', cleanupStatus: 'retry' })), true);
  assert.equal(canRetryArchive(archive({ status: 'ready', cleanupStatus: 'completed' })), false);
});

test('彻底删除仅允许正式 ready 归档，失败与未发布态只能重试', () => {
  assert.equal(canPermanentlyDeleteArchive(archive({ status: 'ready' })), true);
  for (const status of ['queued', 'running', 'failed', 'deleting', 'deleted']) {
    assert.equal(
      canPermanentlyDeleteArchive(archive({ status })),
      false,
      `${status} 不应显示或执行彻底删除`,
    );
  }
  assert.equal(canPermanentlyDeleteArchive(null), false);
  assert.equal(canRetryArchive(archive({ status: 'failed', cleanupStatus: 'failed' })), true);
  assert.equal(canRetryArchive(archive({ status: 'queued', cleanupStatus: 'pending' })), false);
});

test('下载权限同时校验状态、服务端标记与教师绝对到期时间', () => {
  const justBefore = Date.parse('2026-12-23T08:05:00+08:00') - 1;
  const atExpiry = Date.parse('2026-12-23T08:05:00+08:00');
  assert.equal(canDownloadArchive(archive(), 'teacher', justBefore), true);
  assert.equal(canDownloadArchive(archive(), 'teacher', atExpiry), false);
  assert.equal(canDownloadArchive(archive(), 'admin', atExpiry), true);
  assert.equal(canDownloadArchive(archive({ canDownload: false }), 'admin', justBefore), false);
  assert.equal(canDownloadArchive(archive(), 'student', justBefore), false);
  assert.equal(canDownloadArchive(archive({ status: 'running' }), 'teacher', justBefore), false);
});

test('倒计时精确到分钟并在到期瞬间失效', () => {
  const expires = '2026-12-23T08:05:00+08:00';
  assert.equal(
    formatArchiveCountdown(expires, Date.parse('2026-12-22T08:05:00+08:00')),
    '剩余 1 天 0 小时 0 分钟',
  );
  assert.equal(
    formatArchiveCountdown(expires, Date.parse('2026-12-23T07:04:01+08:00')),
    '剩余 1 小时 1 分钟',
  );
  assert.equal(
    formatArchiveCountdown(expires, Date.parse('2026-12-23T08:05:00+08:00')),
    '下载权限已到期',
  );
  assert.equal(formatArchiveCountdown(null, NOW), '到期时间无效');
});

test('提醒窗口、清理和邮件状态有明确展示', () => {
  const finalDay = archive({
    teacherExpiresAt: '2026-12-23T08:05:00+08:00',
  });
  assert.equal(isTeacherReminderDue(finalDay, Date.parse('2026-12-22T08:05:00+08:00')), true);
  assert.equal(isTeacherReminderDue(finalDay, Date.parse('2026-12-22T08:04:59+08:00')), false);
  assert.equal(isTeacherReminderDue({ ...finalDay, reminderSentAt: '2026-12-22T08:06:00+08:00' }, NOW), false);
  assert.equal(archiveCleanupLabel('partial_failed'), '部分清理失败');
  assert.equal(archiveCleanupLabel('completed'), '清理完成');
  assert.equal(archiveCleanupLabel('deferred'), '等待清理重试');
  assert.equal(archiveEmailStatus(finalDay), '提醒未发送');
  assert.equal(archiveEmailStatus({ ...finalDay, reminderSentAt: '2026-12-22T08:06:00+08:00' }), '提醒已发送');
});

test('进度钳制、历史缺失轮询和学生提示不会越权', () => {
  assert.equal(clampArchiveProgress(-1), 0);
  assert.equal(clampArchiveProgress(38.6), 39);
  assert.equal(clampArchiveProgress(180), 100);
  assert.equal(formatArchiveBytes(1024 * 1024), '1.0 MB');
  assert.equal(formatArchiveBytes(Number.NaN), '未知大小');
  assert.equal(shouldPollMissingArchive('2026-12-15 10:00:00', Date.parse('2026-12-15T10:10:00+08:00')), true);
  assert.equal(shouldPollMissingArchive('2026-12-15 10:00:00', Date.parse('2026-12-15T10:16:00+08:00')), false);
  assert.equal(shouldPollMissingArchive('2026-12-15 10:00:00', Date.parse('2026-12-15T09:59:00+08:00')), false);
  assert.match(studentArchiveHint(archive(), '2026-12-15 10:00:00', NOW), /单附件下载已关闭/);
  assert.equal(studentArchiveHint(null, '2026-12-15 10:00:00', NOW), null);
  assert.match(
    studentArchiveHint(null, '2026-12-15 10:00:00', Date.parse('2026-12-15T10:10:00+08:00')),
    /尚未生成归档|历史作业请联系管理员补归档/,
  );
});
