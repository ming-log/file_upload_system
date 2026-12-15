import test from 'node:test';
import assert from 'node:assert/strict';
import {
  archiveNeedsPolling,
  mapWithConcurrency,
  mergeArchiveOutcomes,
  selectArchivePollTargets,
} from './archivePolling.ts';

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

test('只轮询动态归档和刚截止缺失项，稳定项保留不请求', () => {
  const now = Date.parse('2026-12-15T10:10:00+08:00');
  const targets = [
    { id: 'active', deadline: '2026-12-15 09:00:00' },
    { id: 'stable', deadline: '2026-12-15 09:00:00' },
    { id: 'cleaning', deadline: '2026-12-15 09:00:00' },
    { id: 'recent-missing', deadline: '2026-12-15 10:00:00' },
    { id: 'old-missing', deadline: '2026-12-15 09:00:00' },
    { id: 'future', deadline: '2026-12-15 11:00:00' },
  ];
  const archives = {
    active: archive({ status: 'running', cleanupStatus: 'pending' }),
    stable: archive({ status: 'ready', cleanupStatus: 'completed' }),
    cleaning: archive({ status: 'ready', cleanupStatus: 'running' }),
    'recent-missing': null,
    'old-missing': null,
  };
  assert.deepEqual(
    selectArchivePollTargets(targets, archives, now).map(item => item.id),
    ['active', 'cleaning', 'recent-missing'],
  );
  assert.equal(archiveNeedsPolling(targets[2], archives.cleaning, now), true);
  assert.equal(archiveNeedsPolling(targets[1], archives.stable, now), false);
});

test('合并结果只更新本轮项目并保留稳定快照与既有错误', () => {
  const targets = [
    { id: 'active', deadline: '2026-12-15 09:00:00' },
    { id: 'stable', deadline: '2026-12-15 09:00:00' },
  ];
  const stable = archive({ id: 'stable-archive', assignmentId: 'stable' });
  const active = archive({ id: 'active-archive', assignmentId: 'active', status: 'running' });
  const previous = {
    archives: { active, stable, leaving: archive({ assignmentId: 'leaving' }) },
    errors: { stable: '上次刷新失败' },
  };
  const merged = mergeArchiveOutcomes(targets, previous, [
    { id: 'active', archive: { ...active, progress: 80 } },
    { id: 'active', archive: null },
  ]);
  assert.equal(merged.archives.active, null);
  assert.equal(merged.archives.stable, stable);
  assert.equal(merged.errors.stable, '上次刷新失败');
  assert.equal('leaving' in merged.archives, false);

  const failed = mergeArchiveOutcomes(targets, previous, [
    { id: 'active', error: '网络失败' },
  ]);
  assert.equal(failed.archives.active, active, '失败时必须保留上一次动态快照');
  assert.equal(failed.errors.active, '网络失败');
});

test('首屏请求并发受控且单项失败不阻塞其他结果', async () => {
  let active = 0;
  let peak = 0;
  const started = [];
  const results = await mapWithConcurrency([0, 1, 2, 3, 4, 5, 6], 3, async value => {
    started.push(value);
    active += 1;
    peak = Math.max(peak, active);
    await new Promise(resolve => setTimeout(resolve, 12 - value));
    active -= 1;
    if (value === 2) throw new Error('boom');
    return value * 2;
  });
  assert.equal(peak, 3);
  assert.equal(started.length, 7);
  assert.deepEqual(results.map(item => item.status), [
    'fulfilled', 'fulfilled', 'rejected', 'fulfilled', 'fulfilled', 'fulfilled', 'fulfilled',
  ]);
  assert.equal(results[6].status, 'fulfilled');
  assert.equal(results[6].value, 12);
});
