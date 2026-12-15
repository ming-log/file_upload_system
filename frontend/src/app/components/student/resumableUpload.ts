/**
 * 学生大文件断点续传客户端。
 *
 * 浏览器只保存操作 ID、文件描述、摘要和上传 ID；不保存 File 正文或登录令牌。
 * 刷新后必须重新选择同一批文件，客户端重新计算 SHA-256 并与暂存描述逐项比对，
 * 匹配成功后只上传服务器缺失的分片。所有分片和完成请求都携带同一个幂等操作 ID。
 */

import {
  ApiError,
  newOperationId,
  resumableUploadsApi,
  type ApiRequestOptions,
  type ResumableChunkResult,
  type ResumableCompleteResult,
  type ResumableFileSpec,
  type ResumableUploadSession,
} from '../../api';
import type { Submission } from '../../types';
import {
  advanceUploadProgress,
  phaseUploadProgress,
  preparingUploadProgress,
  uploadingUploadProgress,
  type TransferSample,
  type UploadProgress,
} from './uploadProgress';

export const RESUMABLE_AUTO_THRESHOLD_BYTES = 8 * 1024 * 1024;

/** 已有续传记录始终继续；新一批文件严格超过 8 MiB 才自动分片。 */
export function shouldUseResumableUpload(totalBytes: number, resuming = false): boolean {
  return resuming || (Number.isFinite(totalBytes) && totalBytes > RESUMABLE_AUTO_THRESHOLD_BYTES);
}

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5,
  0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
  0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
  0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
  0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
  0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3,
  0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5,
  0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
  0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

function rotr(value: number, shift: number): number {
  return (value >>> shift) | (value << (32 - shift));
}

export class Sha256 {
  private readonly state = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  private readonly buffer = new Uint8Array(64);
  private readonly words = new Uint32Array(64);
  private bufferLength = 0;
  private bytesHashed = 0;

  update(data: Uint8Array): this {
    let offset = 0;
    this.bytesHashed += data.length;
    if (this.bufferLength > 0) {
      const needed = Math.min(64 - this.bufferLength, data.length);
      this.buffer.set(data.subarray(0, needed), this.bufferLength);
      this.bufferLength += needed;
      offset += needed;
      if (this.bufferLength === 64) {
        this.compress(this.buffer, 0);
        this.bufferLength = 0;
      }
    }
    while (offset + 64 <= data.length) {
      this.compress(data, offset);
      offset += 64;
    }
    if (offset < data.length) {
      this.buffer.set(data.subarray(offset), 0);
      this.bufferLength = data.length - offset;
    }
    return this;
  }

  digestHex(): string {
    const lengthLow = (this.bytesHashed * 8) >>> 0;
    const lengthHigh = Math.floor(this.bytesHashed / 0x20000000) >>> 0;
    const tailLength = this.bufferLength < 56 ? 56 - this.bufferLength : 120 - this.bufferLength;
    const tail = new Uint8Array(tailLength + 8);
    tail[0] = 0x80;
    const view = new DataView(tail.buffer);
    view.setUint32(tail.length - 8, lengthHigh, false);
    view.setUint32(tail.length - 4, lengthLow, false);
    // update() 会再次增加 bytesHashed，但长度字段已在填充前取好。
    this.update(tail);
    return Array.from(this.state, value => value.toString(16).padStart(8, '0')).join('');
  }

  private compress(block: Uint8Array, offset: number): void {
    const view = new DataView(block.buffer, block.byteOffset + offset, 64);
    for (let index = 0; index < 16; index += 1) {
      this.words[index] = view.getUint32(index * 4, false);
    }
    for (let index = 16; index < 64; index += 1) {
      const w15 = this.words[index - 15];
      const w2 = this.words[index - 2];
      const s0 = rotr(w15, 7) ^ rotr(w15, 18) ^ (w15 >>> 3);
      const s1 = rotr(w2, 17) ^ rotr(w2, 19) ^ (w2 >>> 10);
      this.words[index] = (this.words[index - 16] + s0 + this.words[index - 7] + s1) >>> 0;
    }

    let a = this.state[0];
    let b = this.state[1];
    let c = this.state[2];
    let d = this.state[3];
    let e = this.state[4];
    let f = this.state[5];
    let g = this.state[6];
    let h = this.state[7];
    for (let index = 0; index < 64; index += 1) {
      const s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const choice = (e & f) ^ (~e & g);
      const temp1 = (h + s1 + choice + SHA256_K[index] + this.words[index]) >>> 0;
      const s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const majority = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (s0 + majority) >>> 0;
      h = g;
      g = f;
      f = e;
      e = (d + temp1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + temp2) >>> 0;
    }
    this.state[0] = (this.state[0] + a) >>> 0;
    this.state[1] = (this.state[1] + b) >>> 0;
    this.state[2] = (this.state[2] + c) >>> 0;
    this.state[3] = (this.state[3] + d) >>> 0;
    this.state[4] = (this.state[4] + e) >>> 0;
    this.state[5] = (this.state[5] + f) >>> 0;
    this.state[6] = (this.state[6] + g) >>> 0;
    this.state[7] = (this.state[7] + h) >>> 0;
  }
}

export function sha256HexSync(data: Uint8Array | ArrayBuffer): string {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
  return new Sha256().update(bytes).digestHex();
}

export async function hashBlob(
  blob: Blob,
  onProgress?: (hashedBytes: number, totalBytes: number) => void,
  sliceBytes = 4 * 1024 * 1024,
): Promise<string> {
  const hasher = new Sha256();
  let offset = 0;
  while (offset < blob.size) {
    const end = Math.min(blob.size, offset + Math.max(1024, sliceBytes));
    const bytes = new Uint8Array(await blob.slice(offset, end).arrayBuffer());
    hasher.update(bytes);
    offset = end;
    onProgress?.(offset, blob.size);
  }
  return hasher.digestHex();
}

export interface PreparedResumableFile {
  file: File;
  spec: ResumableFileSpec;
}

export async function prepareResumableFiles(
  files: readonly File[],
  onProgress?: (hashedBytes: number, totalBytes: number) => void,
): Promise<PreparedResumableFile[]> {
  const total = files.reduce((sum, file) => sum + file.size, 0);
  let hashed = 0;
  const prepared: PreparedResumableFile[] = [];
  for (const file of files) {
    const sha256 = await hashBlob(file, delta => {
      onProgress?.(hashed + delta, total);
    });
    prepared.push({
      file,
      spec: {
        clientId: newOperationId(),
        name: file.name,
        size: file.size,
        lastModified: file.lastModified || 0,
        type: file.type || 'application/octet-stream',
        sha256,
      },
    });
    hashed += file.size;
    onProgress?.(hashed, total);
  }
  return prepared;
}

export interface ResumeFileState extends ResumableFileSpec {
  fileId?: string;
}

export interface PersistedResumeState {
  version: 1;
  userId: string;
  assignmentId: string;
  operationId: string;
  uploadId?: string;
  comment: string;
  phase: 'prepared' | 'uploading' | 'paused' | 'committing';
  files: ResumeFileState[];
  updatedAt: number;
}

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

const STORAGE_PREFIX = 'homework.resumable.v1.';

function browserSessionStorage(): StorageLike | null {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage : null;
  } catch {
    return null;
  }
}

function resumeStorageKey(userId: string): string {
  return `${STORAGE_PREFIX}${userId}`;
}

function isPersistedResumeState(value: unknown): value is PersistedResumeState {
  if (!value || typeof value !== 'object') return false;
  const item = value as Partial<PersistedResumeState>;
  return item.version === 1
    && typeof item.userId === 'string'
    && typeof item.assignmentId === 'string'
    && typeof item.operationId === 'string'
    && typeof item.comment === 'string'
    && Array.isArray(item.files)
    && (item.phase === 'prepared' || item.phase === 'uploading'
      || item.phase === 'paused' || item.phase === 'committing');
}

export function loadResumeStates(
  userId: string,
  storage: StorageLike | null = browserSessionStorage(),
): PersistedResumeState[] {
  if (!storage) return [];
  try {
    const parsed = JSON.parse(storage.getItem(resumeStorageKey(userId)) || '[]');
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(isPersistedResumeState);
  } catch {
    return [];
  }
}

export function saveResumeState(
  state: PersistedResumeState,
  storage: StorageLike | null = browserSessionStorage(),
): void {
  if (!storage) return;
  const states = loadResumeStates(state.userId, storage);
  const next = states.filter(item => item.operationId !== state.operationId);
  next.push({ ...state, updatedAt: Date.now() });
  next.sort((left, right) => right.updatedAt - left.updatedAt);
  storage.setItem(resumeStorageKey(state.userId), JSON.stringify(next.slice(0, 20)));
}

export function removeResumeState(
  userId: string,
  operationId: string,
  storage: StorageLike | null = browserSessionStorage(),
): void {
  if (!storage) return;
  const next = loadResumeStates(userId, storage)
    .filter(item => item.operationId !== operationId);
  if (next.length === 0) storage.removeItem(resumeStorageKey(userId));
  else storage.setItem(resumeStorageKey(userId), JSON.stringify(next));
}

export class ResumeMatchError extends Error {
  readonly mismatches: string[];

  constructor(mismatches: string[]) {
    super(mismatches.join('；') || '重新选择的文件与断点记录不一致');
    this.name = 'ResumeMatchError';
    this.mismatches = mismatches;
  }
}

function sameFileDescription(file: File, spec: ResumeFileState): boolean {
  return file.name === spec.name
    && file.size === spec.size
    && (file.lastModified || 0) === spec.lastModified
    && (file.type || 'application/octet-stream') === spec.type;
}

export async function verifyReselectedFiles(
  state: PersistedResumeState,
  files: readonly File[],
  onProgress?: (hashedBytes: number, totalBytes: number) => void,
): Promise<PreparedResumableFile[]> {
  if (files.length !== state.files.length) {
    throw new ResumeMatchError([
      `断点记录包含 ${state.files.length} 个文件，本次选择了 ${files.length} 个`,
    ]);
  }
  const total = files.reduce((sum, file) => sum + file.size, 0);
  let hashed = 0;
  const prepared: PreparedResumableFile[] = [];
  const mismatches: string[] = [];
  for (let index = 0; index < files.length; index += 1) {
    const file = files[index];
    const expected = state.files[index];
    if (!sameFileDescription(file, expected)) {
      mismatches.push(`${file.name} 的名称、大小或修改时间与断点记录不同`);
      hashed += file.size;
      onProgress?.(hashed, total);
      continue;
    }
    const sha256 = await hashBlob(file, delta => onProgress?.(hashed + delta, total));
    if (sha256 !== expected.sha256) {
      mismatches.push(`${file.name} 的内容摘要与断点记录不同`);
    } else {
      prepared.push({
        file,
        spec: {
          clientId: expected.clientId,
          name: expected.name,
          size: expected.size,
          lastModified: expected.lastModified,
          type: expected.type,
          sha256: expected.sha256,
        },
      });
    }
    hashed += file.size;
    onProgress?.(hashed, total);
  }
  if (mismatches.length > 0) throw new ResumeMatchError(mismatches);
  return prepared;
}

export interface ResumableTransferApi {
  create: typeof resumableUploadsApi.create;
  get: typeof resumableUploadsApi.get;
  verify: typeof resumableUploadsApi.verify;
  putChunk: typeof resumableUploadsApi.putChunk;
  complete: typeof resumableUploadsApi.complete;
  cancel: typeof resumableUploadsApi.cancel;
}

export interface RunResumableUploadOptions {
  userId: string;
  assignmentId: string;
  files: readonly File[];
  comment: string;
  state?: PersistedResumeState | null;
  signal?: AbortSignal;
  onProgress?: (progress: UploadProgress) => void;
  onState?: (state: PersistedResumeState) => void;
  api?: ResumableTransferApi;
  storage?: StorageLike | null;
}

export interface RunResumableUploadResult {
  submission: Submission;
  state: PersistedResumeState;
}

function abortError(): ApiError {
  return new ApiError(0, '上传已暂停，已传分片已保存在服务器', 'REQUEST_ABORTED');
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortError());
      return;
    }
    const timer = globalThis.setTimeout(resolve, ms);
    signal?.addEventListener('abort', () => {
      globalThis.clearTimeout(timer);
      reject(abortError());
    }, { once: true });
  });
}

function updateState(
  state: PersistedResumeState,
  patch: Partial<PersistedResumeState>,
  options: RunResumableUploadOptions,
): PersistedResumeState {
  const next = { ...state, ...patch, updatedAt: Date.now() };
  saveResumeState(next, options.storage);
  options.onState?.(next);
  return next;
}

function stateFiles(
  prepared: readonly PreparedResumableFile[],
  session?: ResumableUploadSession,
): ResumeFileState[] {
  return prepared.map((item, index) => ({
    ...item.spec,
    fileId: session?.files[index]?.fileId,
  }));
}

async function waitForCompletion(
  api: ResumableTransferApi,
  uploadId: string,
  first: ResumableCompleteResult,
  comment: string,
  signal?: AbortSignal,
): Promise<Submission> {
  let result = first;
  for (let attempt = 0; attempt < 240; attempt += 1) {
    if (result.status === 'completed') return result.submission;
    const session = await api.get(uploadId, { signal });
    if (session.status === 'completed' && session.receipt) return session.receipt;
    if (session.status === 'expired' || session.status === 'cancelled' || session.status === 'stale') {
      throw new ApiError(409, '断点上传已结束，请重新选择文件提交', 'RESUME_NOT_ACTIVE');
    }
    await sleep(1000, signal);
    const retry = await api.complete(uploadId, comment, { signal });
    result = retry;
  }
  throw new ApiError(504, '服务器仍在保存提交，请稍后查询回执', 'COMPLETION_TIMEOUT');
}

export async function runResumableUpload(
  options: RunResumableUploadOptions,
): Promise<RunResumableUploadResult> {
  const api = options.api || resumableUploadsApi;
  const signal = options.signal;
  if (signal?.aborted) throw abortError();

  let progress: UploadProgress | null = null;
  const emitProgress = (next: UploadProgress) => {
    progress = advanceUploadProgress(progress, next);
    options.onProgress?.(progress);
  };

  let state = options.state || null;
  const resuming = !!state;
  let prepared: PreparedResumableFile[];
  if (state) {
    prepared = await verifyReselectedFiles(state, options.files, (hashed, total) => {
      emitProgress(preparingUploadProgress(hashed, total, true));
    });
  } else {
    prepared = await prepareResumableFiles(options.files, (hashed, total) => {
      emitProgress(preparingUploadProgress(hashed, total));
    });
    state = {
      version: 1,
      userId: options.userId,
      assignmentId: options.assignmentId,
      operationId: newOperationId(),
      comment: options.comment,
      phase: 'prepared',
      files: stateFiles(prepared),
      updatedAt: Date.now(),
    };
    saveResumeState(state, options.storage);
    options.onState?.(state);
  }

  if (state.assignmentId !== options.assignmentId || state.userId !== options.userId) {
    throw new ApiError(409, '断点记录与当前学生或作业不匹配', 'RESUME_CONTEXT_MISMATCH');
  }
  if (signal?.aborted) throw abortError();
  if (state.comment !== options.comment) {
    state = updateState(state, { comment: options.comment }, options);
  }

  let completionStarted = false;
  try {
    let session: ResumableUploadSession;
    if (state.uploadId) {
      session = await api.get(state.uploadId, { signal });
    } else {
      session = await api.create({
        assignmentId: options.assignmentId,
        operationId: state.operationId,
        files: prepared.map(item => item.spec),
      }, { signal });
      state = updateState(state, {
        uploadId: session.uploadId,
        files: stateFiles(prepared, session),
      }, options);
    }
    if (session.status === 'completed' && session.receipt) {
      removeResumeState(options.userId, state.operationId, options.storage);
      emitProgress(phaseUploadProgress(
        'succeeded',
        session.totalBytes,
        { resuming, resumedFromBytes: session.uploadedBytes },
      ));
      return { submission: session.receipt, state };
    }
    state = updateState(state, {
      uploadId: session.uploadId,
      files: stateFiles(prepared, session),
      phase: 'uploading',
    }, options);

    // 先以服务端已传状态为准；刷新恢复或上次响应丢失都不会重复覆盖已就绪分片。
    session = await api.get(session.uploadId, { signal });
    const total = session.totalBytes || prepared.reduce((sum, item) => sum + item.file.size, 0);
    let confirmed = Math.max(0, session.uploadedBytes || 0);
    let inFlight = 0;
    const resumedFromBytes = resuming && confirmed > 0 ? confirmed : undefined;
    const rateSamples: TransferSample[] = [];
    const reportUpload = (estimateRate = true) => emitProgress(uploadingUploadProgress(
      confirmed,
      inFlight,
      total,
      {
        resuming,
        resumedFromBytes,
        samples: rateSamples,
        estimateRate,
      },
    ));
    reportUpload(false);

    for (let fileIndex = 0; fileIndex < prepared.length; fileIndex += 1) {
      const local = prepared[fileIndex].file;
      const remote = session.files.find(item => item.clientId === prepared[fileIndex].spec.clientId)
        || session.files[fileIndex];
      if (!remote) throw new ApiError(409, '服务器缺少断点文件记录', 'RESUME_FILE_MISSING');
      const uploadedSet = new Set(remote.uploadedChunks);
      for (let index = 0; index < remote.chunkCount; index += 1) {
        if (uploadedSet.has(index)) continue;
        if (signal?.aborted) throw abortError();
        const start = index * remote.chunkSize;
        const end = Math.min(local.size, start + remote.chunkSize);
        const chunk = local.slice(start, end);
        const digest = sha256HexSync(await chunk.arrayBuffer());

        // 重试同一片时从零采样并只把本片已发量计入 inFlight，不能沿用旧高值。
        inFlight = 0;
        rateSamples.length = 0;
        rateSamples.push({ at: Date.now(), sentBytes: confirmed });
        reportUpload(false);
        let result: ResumableChunkResult;
        result = await api.putChunk(
          session.uploadId,
          remote.fileId,
          index,
          chunk,
          digest,
          {
            signal,
            onUploadProgress: (loaded, chunkTotal) => {
              if (signal?.aborted) return;
              inFlight = Math.min(chunk.size, chunkTotal, Math.max(0, loaded));
              const nowMs = Date.now();
              rateSamples.push({ at: nowMs, sentBytes: confirmed + inFlight });
              emitProgress(uploadingUploadProgress(confirmed, inFlight, total, {
                resuming,
                resumedFromBytes,
                samples: rateSamples,
                nowMs,
              }));
            },
          },
        );
        confirmed = Math.max(confirmed, result.uploadedBytes);
        inFlight = 0;
        rateSamples.push({ at: Date.now(), sentBytes: confirmed });
        emitProgress(uploadingUploadProgress(confirmed, 0, total, {
          resuming,
          resumedFromBytes,
          samples: rateSamples,
          estimateRate: false,
        }));
        state = updateState(state, { phase: 'uploading' }, options);
      }
    }

    // 所有分片均已拿到服务端累计确认后才进入校验，95% 是阶段标记。
    emitProgress(phaseUploadProgress('verifying', total, { resuming, resumedFromBytes }));
    session = await api.verify(session.uploadId, { signal });
    state = updateState(state, { phase: 'committing' }, options);
    emitProgress(phaseUploadProgress('committing', total, { resuming, resumedFromBytes }));

    completionStarted = true;
    const completed = await api.complete(session.uploadId, options.comment, { signal });
    const submission = await waitForCompletion(
      api,
      session.uploadId,
      completed,
      options.comment,
      signal,
    );
    emitProgress(phaseUploadProgress('succeeded', total, { resuming, resumedFromBytes }));
    removeResumeState(options.userId, state.operationId, options.storage);
    return { submission, state };
  } catch (error) {
    if (state) {
      if (completionStarted && isUncertainCompletionError(error)) {
        // complete 可能已到达服务器；保持 committing，提供按 uploadId 查询回执的入口。
        state = updateState(state, { phase: 'committing' }, options);
        throw new ApiError(
          0,
          '提交结果待确认，服务器可能正在保存本次作业',
          'COMPLETION_UNCERTAIN',
          error,
        );
      }
      state = updateState(state, { phase: 'paused' }, options);
    }
    throw error;
  }
}

function isUncertainCompletionError(error: unknown): boolean {
  if (!(error instanceof ApiError)) return true;
  return error.status === 0
    || error.status >= 500
    || error.code === 'REQUEST_ABORTED'
    || error.code === 'NETWORK_ERROR'
    || error.code === 'INVALID_RESPONSE'
    || error.code === 'COMPLETION_TIMEOUT';
}

export async function queryResumableUploadResult(
  state: PersistedResumeState,
  options: {
    api?: ResumableTransferApi;
    signal?: AbortSignal;
    timeoutMs?: number;
    pollMs?: number;
    storage?: StorageLike | null;
  } = {},
): Promise<Submission> {
  if (!state.uploadId) {
    throw new ApiError(409, '没有可查询的断点上传标识', 'RESUME_UPLOAD_MISSING');
  }
  const api = options.api || resumableUploadsApi;
  const timeoutMs = options.timeoutMs ?? 60_000;
  const pollMs = options.pollMs ?? 1_000;
  const deadline = Date.now() + timeoutMs;
  while (true) {
    if (options.signal?.aborted) throw abortError();
    const session = await api.get(state.uploadId, { signal: options.signal });
    if (session.status === 'completed' && session.receipt) {
      removeResumeState(state.userId, state.operationId, options.storage);
      return session.receipt;
    }
    if (session.status === 'expired' || session.status === 'cancelled' || session.status === 'stale') {
      throw new ApiError(409, '断点上传已结束，请重新选择文件提交', 'RESUME_NOT_ACTIVE');
    }
    if (session.status !== 'committing') {
      throw new ApiError(
        409,
        '服务器尚未进入保存阶段，请重新点击继续上传',
        'RESUME_COMPLETION_NOT_STARTED',
      );
    }
    if (Date.now() >= deadline) {
      throw new ApiError(504, '服务器仍在保存作业，请稍后再次查询提交结果', 'COMPLETION_TIMEOUT');
    }
    await sleep(pollMs, options.signal);
  }
}

export async function cancelResumableUpload(
  state: PersistedResumeState,
  options: {
    api?: ResumableTransferApi;
    storage?: StorageLike | null;
    signal?: AbortSignal;
  } = {},
): Promise<void> {
  const api = options.api || resumableUploadsApi;
  if (state.uploadId) {
    try {
      await api.cancel(state.uploadId, { signal: options.signal });
    } catch (error) {
      if (!(error instanceof ApiError) || (error.status !== 404 && error.status !== 410)) {
        throw error;
      }
    }
  }
  removeResumeState(state.userId, state.operationId, options.storage);
}

export function latestResumeStateForAssignment(
  states: readonly PersistedResumeState[],
  assignmentId: string,
): PersistedResumeState | null {
  return [...states]
    .filter(state => state.assignmentId === assignmentId)
    .sort((left, right) => right.updatedAt - left.updatedAt)[0] || null;
}

export type { ApiRequestOptions, ResumableCompleteResult };
