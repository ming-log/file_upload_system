export type UploadPhase =
  | 'preparing'
  | 'uploading'
  | 'verifying'
  | 'committing'
  | 'succeeded';

export interface UploadProgress {
  phase: UploadPhase;
  /** 阶段内统一计算的显示进度；提交回执到达前不会等于 100。 */
  percent: number | null;
  totalBytes: number | null;
  /** SHA-256 本地检查量，只用于 preparing。 */
  localBytes?: number;
  /** 服务端已确认的分片累计量。 */
  confirmedBytes?: number;
  /** 当前 XHR 分片已发送、但服务端尚未确认的量。 */
  inFlightBytes?: number;
  /** 最近 3 秒估算；样本不足或在等待服务端处理时为 null。 */
  speedBytesPerSecond?: number | null;
  remainingMs?: number | null;
  awaitingConfirmation?: boolean;
  resuming?: boolean;
  resumedFromBytes?: number;
}

export interface TransferSample {
  at: number;
  sentBytes: number;
}

const RATE_WINDOW_MS = 3000;
const MIN_RATE_WINDOW_MS = 500;

function validTotal(totalBytes: number): number | null {
  return Number.isFinite(totalBytes) && totalBytes > 0 ? totalBytes : null;
}

function validBytes(bytes: number): number {
  return Number.isFinite(bytes) && bytes > 0 ? bytes : 0;
}

export function preparingUploadProgress(
  hashedBytes: number,
  totalBytes: number,
  resuming = false,
): UploadProgress {
  const total = validTotal(totalBytes);
  const hashed = Math.min(validBytes(hashedBytes), total ?? Number.POSITIVE_INFINITY);
  return {
    phase: 'preparing',
    percent: total === null ? null : Math.min(5, Math.floor(5 * hashed / total)),
    totalBytes: total,
    localBytes: hashed,
    resuming,
  };
}

export function estimateTransferRate(
  samples: readonly TransferSample[],
  sentBytes: number,
  totalBytes: number,
  nowMs: number,
): { speedBytesPerSecond: number; remainingMs: number } | null {
  const total = validTotal(totalBytes);
  if (total === null || sentBytes >= total || samples.length < 2) return null;

  const recent = samples
    .filter(sample => Number.isFinite(sample.at) && Number.isFinite(sample.sentBytes)
      && sample.at <= nowMs && nowMs - sample.at <= RATE_WINDOW_MS)
    .sort((left, right) => left.at - right.at);
  if (recent.length < 2) return null;

  const first = recent[0];
  const last = recent[recent.length - 1];
  const elapsedMs = last.at - first.at;
  const transferredBytes = last.sentBytes - first.sentBytes;
  if (elapsedMs < MIN_RATE_WINDOW_MS || transferredBytes <= 0) return null;

  const speedBytesPerSecond = transferredBytes / (elapsedMs / 1000);
  if (!Number.isFinite(speedBytesPerSecond) || speedBytesPerSecond <= 0) return null;
  return {
    speedBytesPerSecond,
    remainingMs: Math.max(0, Math.ceil((total - sentBytes) / speedBytesPerSecond * 1000)),
  };
}

export function uploadingUploadProgress(
  confirmedBytes: number,
  inFlightBytes: number,
  totalBytes: number,
  options: {
    resuming?: boolean;
    resumedFromBytes?: number;
    samples?: readonly TransferSample[];
    nowMs?: number;
    estimateRate?: boolean;
  } = {},
): UploadProgress {
  const total = validTotal(totalBytes);
  const confirmed = validBytes(confirmedBytes);
  const inFlight = total === null
    ? validBytes(inFlightBytes)
    : Math.min(validBytes(inFlightBytes), total);
  const sent = total === null
    ? confirmed + inFlight
    : Math.min(total, confirmed + inFlight);
  const awaitingConfirmation = total !== null && sent >= total && inFlight > 0;
  const rate = options.estimateRate === false || awaitingConfirmation || total === null
    ? null
    : estimateTransferRate(options.samples || [], sent, total, options.nowMs ?? Date.now());

  return {
    phase: 'uploading',
    percent: total === null ? null : Math.min(95, 5 + Math.floor(90 * sent / total)),
    totalBytes: total,
    confirmedBytes: confirmed,
    inFlightBytes: inFlight,
    speedBytesPerSecond: rate?.speedBytesPerSecond ?? null,
    remainingMs: rate?.remainingMs ?? null,
    awaitingConfirmation,
    resuming: options.resuming,
    resumedFromBytes: options.resumedFromBytes,
  };
}

export function phaseUploadProgress(
  phase: 'verifying' | 'committing' | 'succeeded',
  totalBytes: number,
  options: { resuming?: boolean; resumedFromBytes?: number } = {},
): UploadProgress {
  const total = validTotal(totalBytes);
  const confirmed = phase === 'verifying' && total !== null ? total : undefined;
  const percent = phase === 'verifying' ? 95 : phase === 'committing' ? 99 : 100;
  return {
    phase,
    percent,
    totalBytes: total,
    confirmedBytes: confirmed,
    inFlightBytes: 0,
    speedBytesPerSecond: null,
    remainingMs: null,
    awaitingConfirmation: false,
    resuming: options.resuming,
    resumedFromBytes: options.resumedFromBytes,
  };
}

export function quickUploadProgress(
  sentBytes: number,
  totalBytes: number,
  options: { nowMs?: number; samples?: readonly TransferSample[] } = {},
): UploadProgress {
  const total = validTotal(totalBytes);
  const sent = total === null
    ? validBytes(sentBytes)
    : Math.min(validBytes(sentBytes), total);
  const rate = total === null
    ? null
    : estimateTransferRate(options.samples || [], sent, total, options.nowMs ?? Date.now());
  return {
    phase: 'uploading',
    percent: total === null ? null : Math.min(95, Math.floor(95 * sent / total)),
    totalBytes: total,
    confirmedBytes: undefined,
    inFlightBytes: sent,
    speedBytesPerSecond: rate?.speedBytesPerSecond ?? null,
    remainingMs: rate?.remainingMs ?? null,
    awaitingConfirmation: false,
  };
}

const PHASE_RANK: Record<UploadPhase, number> = {
  preparing: 0,
  uploading: 1,
  verifying: 2,
  committing: 3,
  succeeded: 4,
};

/** 丢弃中止请求或重复确认带来的迟到进度，保证单次提交内阶段和百分比不回退。 */
export function advanceUploadProgress(
  previous: UploadProgress | null,
  next: UploadProgress,
): UploadProgress {
  if (!previous) return next;
  if (PHASE_RANK[next.phase] < PHASE_RANK[previous.phase]) return previous;
  if (next.percent === null || previous.percent === null) return next;
  return {
    ...next,
    percent: Math.min(100, Math.max(previous.percent, next.percent)),
  };
}

interface ReceiptOperationSource {
  operationId?: unknown;
  files?: readonly unknown[];
}

/** 兼容 list 的文件级 operationId 与提交响应可能附带的顶层 operationId。 */
export function receiptOperationIds(receipt: ReceiptOperationSource | null | undefined): string[] {
  if (!receipt) return [];
  const values = [
    receipt.operationId,
    ...(receipt.files || []).map(file =>
      file && typeof file === 'object'
        ? (file as { operationId?: unknown }).operationId
        : undefined),
  ].filter((operationId): operationId is string =>
    typeof operationId === 'string' && operationId.length > 0);
  return [...new Set(values)];
}

export interface ReceiptIdentity {
  id: string;
  submittedAt: string;
  /** 后端 list 会把提交文件原样返回；普通与断点上传文件均带 operationId。 */
  operationIds?: readonly string[];
}

/**
 * 判断 list 中的回执是否属于本次提交。
 *
 * 有 operationId 时必须精确匹配，不能被时间变化覆盖；仅对未暴露 operationId
 * 的历史回执退回“相对提交前基线发生变化”的兼容判断。首次提交没有基线，因此
 * 只能依靠本次 operationId 恢复。
 */
export function isConfirmedSubmissionReceipt(
  latest: ReceiptIdentity | null | undefined,
  baseline: ReceiptIdentity | null | undefined,
  expectedOperationId?: string | null,
): boolean {
  if (!latest) return false;
  const operationIds = (latest.operationIds || [])
    .filter(operationId => typeof operationId === 'string' && operationId.length > 0);
  if (expectedOperationId) {
    if (operationIds.length > 0) {
      return operationIds.every(operationId => operationId === expectedOperationId);
    }
    // 兼容尚无 operationId 的旧回执格式，但首次提交无基线时仍不能猜测成功。
    if (!baseline) return false;
  } else if (!baseline) {
    return false;
  }
  return latest.id !== baseline.id || latest.submittedAt !== baseline.submittedAt;
}

export interface QuickSubmissionRequestOptions {
  operationId: string;
  onProgress: (progress: UploadProgress) => void;
  signal?: AbortSignal;
}

/** 页面必须把本次幂等 ID 与实际 XHR 请求绑定，而不是让 API 层另生成一个。 */
export function buildQuickSubmissionRequestOptions(
  operationId: string,
  onProgress: (progress: UploadProgress) => void,
  signal?: AbortSignal,
): QuickSubmissionRequestOptions {
  return { operationId, onProgress, signal };
}
