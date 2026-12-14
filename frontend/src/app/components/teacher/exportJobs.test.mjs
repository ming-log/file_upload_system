import test from 'node:test';
import assert from 'node:assert/strict';
import {
  canCancelExportJob,
  canDownloadExportJob,
  canRetryExportJob,
  exportStatusLabel,
  formatExportProgress,
  isActiveExportJob,
  safeExportDownloadUrl,
} from './exportJobs.ts';

function job(overrides = {}) {
  return {
    id: 'j1',
    scopeType: 'assignment',
    scopeId: 'a1',
    scopeName: '作业一',
    exportType: 'archive',
    status: 'queued',
    progress: 0,
    filesTotal: 0,
    filesDone: 0,
    missingCount: 0,
    attempt: 0,
    maxAttempts: 3,
    createdAt: '2026-12-14T12:00:00',
    updatedAt: '2026-12-14T12:00:00',
    cancelRequested: false,
    downloadable: false,
    result: {},
    ...overrides,
  };
}

test('导出状态与动作判定', () => {
  const queued = job();
  assert.equal(isActiveExportJob(queued), true);
  assert.equal(canCancelExportJob(queued), true);
  assert.equal(canDownloadExportJob(queued), false);
  assert.equal(exportStatusLabel(queued.status), '排队中');

  const partial = job({ status: 'partial', downloadable: true, progress: 100, missingCount: 2 });
  assert.equal(isActiveExportJob(partial), false);
  assert.equal(canRetryExportJob(partial), true);
  assert.equal(canDownloadExportJob(partial), true);
  assert.equal(exportStatusLabel(partial.status), '部分完成');
});

test('导出进度文案覆盖无附件状态表与文件进度', () => {
  assert.equal(formatExportProgress(job({ status: 'running', progress: 47 })), '47%');
  assert.equal(formatExportProgress(job({ status: 'running', filesDone: 3, filesTotal: 7 })), '3/7 个文件');
  assert.equal(formatExportProgress(job({ status: 'succeeded', exportType: 'status' })), '状态表已生成');
});

test('下载 URL 只允许同源一次性导出端点', () => {
  assert.equal(
    safeExportDownloadUrl('/api/export-jobs/downloads/abc?x=1', 'https://school.example'),
    '/api/export-jobs/downloads/abc?x=1',
  );
  assert.equal(safeExportDownloadUrl('https://evil.example/api/export-jobs/downloads/abc', 'https://school.example'), null);
  assert.equal(safeExportDownloadUrl('/api/submissions/1/file', 'https://school.example'), null);
  assert.equal(safeExportDownloadUrl('javascript:alert(1)', 'https://school.example'), null);
});
