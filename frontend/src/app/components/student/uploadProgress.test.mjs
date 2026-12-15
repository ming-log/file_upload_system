import test from 'node:test';
import assert from 'node:assert/strict';
import {
  advanceUploadProgress,
  buildQuickSubmissionRequestOptions,
  estimateTransferRate,
  isConfirmedSubmissionReceipt,
  phaseUploadProgress,
  preparingUploadProgress,
  quickUploadProgress,
  receiptOperationIds,
  uploadingUploadProgress,
} from './uploadProgress.ts';

test('检查阶段只显示本地检查量，且总进度不超过 5%', () => {
  const start = preparingUploadProgress(0, 100);
  assert.equal(start.phase, 'preparing');
  assert.equal(start.percent, 0);
  assert.equal(start.localBytes, 0);
  assert.equal(start.confirmedBytes, undefined);

  const half = preparingUploadProgress(50, 100);
  assert.equal(half.phase, 'preparing');
  assert.equal(half.percent, 2);
  assert.equal(half.localBytes, 50);

  const done = preparingUploadProgress(100, 100);
  assert.equal(done.percent, 5);
  assert.equal(done.phase, 'preparing');
});

test('分片传输把已确认量与当前片已发量分开，末片未确认时不提前进入校验', () => {
  const inFlight = uploadingUploadProgress(40, 8, 100, { estimateRate: false });
  assert.equal(inFlight.phase, 'uploading');
  assert.equal(inFlight.percent, 48);
  assert.equal(inFlight.confirmedBytes, 40);
  assert.equal(inFlight.inFlightBytes, 8);
  assert.equal(inFlight.awaitingConfirmation, false);

  const lastSent = uploadingUploadProgress(40, 60, 100, { estimateRate: false });
  assert.equal(lastSent.phase, 'uploading');
  assert.equal(lastSent.percent, 95);
  assert.equal(lastSent.awaitingConfirmation, true);
  assert.notEqual(lastSent.percent, 100);
});

test('校验、保存和回执阶段固定为 95、99、100，提交前绝不显示 100', () => {
  const verifying = phaseUploadProgress('verifying', 100);
  const committing = phaseUploadProgress('committing', 100);
  const succeeded = phaseUploadProgress('succeeded', 100);
  assert.equal(verifying.phase, 'verifying');
  assert.equal(verifying.percent, 95);
  assert.equal(verifying.confirmedBytes, 100);
  assert.equal(committing.phase, 'committing');
  assert.equal(committing.percent, 99);
  assert.equal(succeeded.phase, 'succeeded');
  assert.equal(succeeded.percent, 100);
});

test('迟到事件不会让阶段或百分比回退', () => {
  const committing = phaseUploadProgress('committing', 100);
  const lateUpload = uploadingUploadProgress(20, 4, 100, { estimateRate: false });
  assert.equal(advanceUploadProgress(committing, lateUpload), committing);

  const uploading = uploadingUploadProgress(30, 0, 100, { estimateRate: false });
  const later = advanceUploadProgress(uploading, uploadingUploadProgress(20, 0, 100, { estimateRate: false }));
  assert.equal(later.phase, 'uploading');
  assert.equal(later.percent, uploading.percent);
});

test('速度只用最近 3 秒增量估算，样本不足或已发完时不展示', () => {
  const samples = [
    { at: 0, sentBytes: 100 },
    { at: 1000, sentBytes: 1_100 },
    { at: 2000, sentBytes: 2_100 },
  ];
  const withinWindow = estimateTransferRate(samples, 2_100, 10_100, 2500);
  assert.ok(withinWindow);
  assert.equal(Math.round(withinWindow.speedBytesPerSecond), 1000);
  assert.ok(withinWindow.remainingMs > 3000);

  assert.equal(estimateTransferRate(samples.slice(0, 1), 100, 10_100, 2000), null);
  assert.equal(estimateTransferRate(samples, 2_100, 10_100, 5500), null);
  assert.equal(estimateTransferRate(samples, 10_100, 10_100, 2500), null);
});

test('普通上传请求体比例映射到 0–95，未知总量只保留活动状态', () => {
  assert.equal(quickUploadProgress(0, 200).percent, 0);
  assert.equal(quickUploadProgress(100, 200).percent, 47);
  assert.equal(quickUploadProgress(200, 200).percent, 95);
  assert.equal(quickUploadProgress(200, 200).phase, 'uploading');

  const unknown = quickUploadProgress(42, 0);
  assert.equal(unknown.percent, null);
  assert.equal(unknown.totalBytes, null);
  assert.equal(unknown.phase, 'uploading');
});

test('首次提交无基线时可凭本次 operationId 恢复，旧回执和时间变化不能误判', () => {
  const baseline = {
    id: 'old-submission',
    submittedAt: '2026-12-15T09:00:00+08:00',
    operationIds: ['old-operation'],
  };
  assert.equal(isConfirmedSubmissionReceipt(
    {
      id: 'first-submission',
      submittedAt: '2026-12-15T10:00:00+08:00',
      operationIds: ['quick-operation-1'],
    },
    undefined,
    'quick-operation-1',
  ), true);

  assert.equal(isConfirmedSubmissionReceipt(
    {
      id: 'different-submission',
      submittedAt: '2026-12-15T09:01:00+08:00',
      operationIds: ['some-other-operation'],
    },
    baseline,
    'quick-operation-1',
  ), false);

  assert.equal(isConfirmedSubmissionReceipt(
    {
      id: 'old-submission',
      submittedAt: baseline.submittedAt,
      operationIds: baseline.operationIds,
    },
    baseline,
    'quick-operation-1',
  ), false);

  assert.equal(isConfirmedSubmissionReceipt(
    {
      id: 'old-submission',
      submittedAt: '2026-12-15T09:01:00+08:00',
      operationIds: [],
    },
    baseline,
    'quick-operation-1',
  ), true, '未知 operationId 的旧格式仍可用基线变化兼容');

  assert.equal(isConfirmedSubmissionReceipt(
    {
      id: 'legacy-first-submission',
      submittedAt: '2026-12-15T10:00:00+08:00',
      operationIds: [],
    },
    undefined,
    'quick-operation-1',
  ), false, '首次提交且服务端未暴露 operationId 时不能猜成功');

  assert.equal(isConfirmedSubmissionReceipt(
    {
      id: 'submission-with-mixed-files',
      submittedAt: '2026-12-15T10:00:00+08:00',
      operationIds: ['quick-operation-1', 'different-operation'],
    },
    undefined,
    'quick-operation-1',
  ), false);
});

test('普通上传请求选项绑定页面生成的同一个 operationId', () => {
  const onProgress = () => undefined;
  const controller = new AbortController();
  const options = buildQuickSubmissionRequestOptions('submission-op-1', onProgress, controller.signal);
  assert.equal(options.operationId, 'submission-op-1');
  assert.equal(options.onProgress, onProgress);
  assert.equal(options.signal, controller.signal);
});


test('后端 list 的文件级 operationId 可用于普通与断点上传回执核对', () => {
  assert.deepEqual(receiptOperationIds({
    id: 'quick-submission',
    files: [
      { name: 'a.pdf', operationId: 'quick-operation-1' },
      { name: 'b.pdf', operationId: 'quick-operation-1' },
    ],
  }), ['quick-operation-1']);
  assert.deepEqual(receiptOperationIds({
    id: 'resumable-submission',
    files: [{ name: 'large.pdf', operationId: 'resumable-operation-1', resumableUploadId: 'upload-1' }],
  }), ['resumable-operation-1']);
  assert.deepEqual(receiptOperationIds({
    id: 'direct-response',
    operationId: 'top-level-operation',
    files: [],
  }), ['top-level-operation']);
});
