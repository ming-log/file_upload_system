import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import {
  Sha256,
  loadResumeStates,
  queryResumableUploadResult,
  removeResumeState,
  RESUMABLE_AUTO_THRESHOLD_BYTES,
  runResumableUpload,
  saveResumeState,
  shouldUseResumableUpload,
  sha256HexSync,
  verifyReselectedFiles,
} from './resumableUpload.ts';
import { ApiError } from '../../api.ts';

const encoder = new TextEncoder();

function fakeFile(name, bytes, lastModified = 1700000000000, type = 'application/pdf') {
  return {
    name,
    size: bytes.length,
    lastModified,
    type,
    slice(start, end) {
      return new Blob([bytes.slice(start, end)]);
    },
  };
}

function memoryStorage() {
  const values = new Map();
  return {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  };
}

function hashNode(bytes) {
  return createHash('sha256').update(Buffer.from(bytes)).digest('hex');
}

test('客户端 SHA-256 分块实现与标准实现一致', () => {
  assert.equal(
    sha256HexSync(encoder.encode('abc')),
    'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
  );
  assert.equal(
    sha256HexSync(encoder.encode('')),
    'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
  );
  const bytes = new Uint8Array(300_000);
  for (let index = 0; index < bytes.length; index += 1) bytes[index] = index % 251;
  const hasher = new Sha256();
  hasher.update(bytes.subarray(0, 77));
  hasher.update(bytes.subarray(77, 1024));
  hasher.update(bytes.subarray(1024));
  assert.equal(hasher.digestHex(), hashNode(bytes));
});

test('断点状态只保存描述与摘要，可刷新读取和移除', () => {
  const storage = memoryStorage();
  const state = {
    version: 1,
    userId: 'student-1',
    assignmentId: 'assignment-1',
    operationId: 'op-1',
    uploadId: 'upload-1',
    comment: '备注',
    phase: 'paused',
    files: [{
      clientId: 'client-1',
      name: 'report.pdf',
      size: 3,
      lastModified: 1700000000000,
      type: 'application/pdf',
      sha256: 'abc123',
      fileId: 'file-1',
    }],
    updatedAt: 1,
  };
  saveResumeState(state, storage);
  const loaded = loadResumeStates('student-1', storage);
  assert.equal(loaded.length, 1);
  assert.equal(loaded[0].uploadId, 'upload-1');
  assert.equal(JSON.stringify(loaded).includes('auth_token'), false);
  removeResumeState('student-1', 'op-1', storage);
  assert.deepEqual(loadResumeStates('student-1', storage), []);
});

test('刷新后重选同一文件校验摘要，不同内容拒绝续传', async () => {
  const bytes = encoder.encode('abcdefghij');
  const file = fakeFile('report.pdf', bytes);
  const state = {
    version: 1,
    userId: 'student-1',
    assignmentId: 'assignment-1',
    operationId: 'op-1',
    uploadId: 'upload-1',
    comment: '',
    phase: 'paused',
    files: [{
      clientId: 'client-1',
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
    }],
    updatedAt: 1,
  };
  const matched = await verifyReselectedFiles(state, [file]);
  assert.equal(matched[0].spec.clientId, 'client-1');

  const changed = fakeFile('report.pdf', new Uint8Array(bytes), file.lastModified);
  changed.slice = start => new Blob([encoder.encode('XXXXXXXXXX').slice(start)]);
  await assert.rejects(
    () => verifyReselectedFiles(state, [changed]),
    /内容摘要与断点记录不同/,
  );
});

test('8 MiB 阈值保持：恰好 8 MiB 走普通上传，多 1 字节或已有记录走分片续传', () => {
  assert.equal(RESUMABLE_AUTO_THRESHOLD_BYTES, 8 * 1024 * 1024);
  assert.equal(shouldUseResumableUpload(8 * 1024 * 1024), false);
  assert.equal(shouldUseResumableUpload(8 * 1024 * 1024 + 1), true);
  assert.equal(shouldUseResumableUpload(3 * 1024 * 1024 + 5 * 1024 * 1024 + 1), true);
  assert.equal(shouldUseResumableUpload(1024, true), true);
});

test('续传只上传服务端缺失分片并保持幂等操作 ID', async () => {
  const bytes = encoder.encode('abcdefghij');
  const file = fakeFile('report.pdf', bytes);
  const storage = memoryStorage();
  const state = {
    version: 1,
    userId: 'student-1',
    assignmentId: 'assignment-1',
    operationId: 'op-stable',
    uploadId: 'upload-1',
    comment: '说明',
    phase: 'paused',
    files: [{
      clientId: 'client-1',
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
      fileId: 'file-1',
    }],
    updatedAt: 1,
  };
  saveResumeState(state, storage);
  const calls = [];
  const progressEvents = [];
  const session = {
    uploadId: 'upload-1',
    operationId: 'op-stable',
    assignmentId: 'assignment-1',
    status: 'open',
    createdAt: '',
    updatedAt: '',
    expiresAt: '',
    serverNow: '',
    limits: { chunkSize: 4, maxChunks: 20, ttlSeconds: 60 },
    files: [{
      fileId: 'file-1',
      clientId: 'client-1',
      position: 0,
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
      chunkSize: 4,
      chunkCount: 3,
      uploadedChunks: [0],
      missingChunks: [1, 2],
      uploadedBytes: 4,
      complete: false,
    }],
    uploadedBytes: 4,
    totalBytes: 10,
    receipt: null,
  };
  const api = {
    create: async () => { throw new Error('不应新建'); },
    get: async () => session,
    verify: async () => ({ ...session, verified: true }),
    putChunk: async (_uploadId, _fileId, index, _chunk, _sha256, options) => {
      calls.push(index);
      options?.onUploadProgress?.(index === 1 ? 4 : 2, index === 1 ? 4 : 2);
      return { uploadedBytes: index === 1 ? 8 : 10, file: session.files[0] };
    },
    complete: async () => ({
      status: 'completed',
      submission: { id: 'submission-1', assignmentId: 'assignment-1', studentId: 'student-1', files: [], submittedAt: '', comment: '说明' },
    }),
  };
  const result = await runResumableUpload({
    userId: 'student-1',
    assignmentId: 'assignment-1',
    files: [file],
    comment: '说明',
    state,
    api,
    storage,
    onProgress: progress => progressEvents.push(progress),
  });
  assert.deepEqual(calls, [1, 2]);
  assert.equal(result.submission.id, 'submission-1');
  assert.deepEqual(loadResumeStates('student-1', storage), []);
  assert.ok(progressEvents.some(event => event.awaitingConfirmation));
  assert.deepEqual(
    [...new Set(progressEvents.map(event => event.phase))],
    ['preparing', 'uploading', 'verifying', 'committing', 'succeeded'],
  );
  assert.equal(progressEvents.at(-1).percent, 100);
  assert.ok(progressEvents.slice(0, -1).every(event => event.percent < 100));
});

test('complete 响应丢失时保留 committing，并按 uploadId 查询已有回执', async () => {
  const bytes = encoder.encode('abcdefghij');
  const file = fakeFile('report.pdf', bytes);
  const storage = memoryStorage();
  const state = {
    version: 1,
    userId: 'student-1',
    assignmentId: 'assignment-1',
    operationId: 'op-stable',
    uploadId: 'upload-1',
    comment: '说明',
    phase: 'committing',
    files: [{
      clientId: 'client-1',
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
      fileId: 'file-1',
    }],
    updatedAt: 1,
  };
  saveResumeState(state, storage);
  const session = {
    uploadId: 'upload-1',
    operationId: 'op-stable',
    assignmentId: 'assignment-1',
    status: 'open',
    createdAt: '',
    updatedAt: '',
    expiresAt: '',
    serverNow: '',
    limits: { chunkSize: 4, maxChunks: 20, ttlSeconds: 60 },
    files: [{
      fileId: 'file-1',
      clientId: 'client-1',
      position: 0,
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
      chunkSize: 4,
      chunkCount: 3,
      uploadedChunks: [0, 1, 2],
      missingChunks: [],
      uploadedBytes: 10,
      complete: false,
    }],
    uploadedBytes: 10,
    totalBytes: 10,
    receipt: null,
    verified: true,
  };
  const observedStates = [];
  const api = {
    create: async () => { throw new Error('不应新建'); },
    get: async () => session,
    verify: async () => ({ ...session, verified: true }),
    putChunk: async () => { throw new Error('不应补传'); },
    complete: async () => {
      throw new ApiError(0, '网络连接中断', 'NETWORK_ERROR');
    },
  };
  await assert.rejects(
    () => runResumableUpload({
      userId: 'student-1',
      assignmentId: 'assignment-1',
      files: [file],
      comment: '说明',
      state,
      api,
      storage,
      onState: next => observedStates.push(next.phase),
    }),
    error => error instanceof ApiError && error.code === 'COMPLETION_UNCERTAIN',
  );
  assert.equal(observedStates.at(-1), 'committing');

  const submission = {
    id: 'submission-1',
    assignmentId: 'assignment-1',
    studentId: 'student-1',
    files: [],
    submittedAt: '2026-12-15T10:00:00+08:00',
    comment: '说明',
  };
  let queryCount = 0;
  const queried = await queryResumableUploadResult(state, {
    storage,
    pollMs: 1,
    timeoutMs: 50,
    api: {
      ...api,
      get: async () => {
        queryCount += 1;
        return queryCount === 1
          ? { ...session, status: 'committing' }
          : { ...session, status: 'completed', receipt: submission };
      },
    },
  });
  assert.equal(queried.id, 'submission-1');
  assert.equal(queryCount, 2);
  assert.deepEqual(loadResumeStates('student-1', storage), []);
});

test('校验失败保留暂停记录和具体错误，不调用 complete', async () => {
  const bytes = encoder.encode('abcdefghij');
  const file = fakeFile('report.pdf', bytes);
  const storage = memoryStorage();
  const state = {
    version: 1,
    userId: 'student-1',
    assignmentId: 'assignment-1',
    operationId: 'op-stable',
    uploadId: 'upload-1',
    comment: '说明',
    phase: 'paused',
    files: [{
      clientId: 'client-1',
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
      fileId: 'file-1',
    }],
    updatedAt: 1,
  };
  saveResumeState(state, storage);
  const session = {
    uploadId: 'upload-1',
    operationId: 'op-stable',
    assignmentId: 'assignment-1',
    status: 'open',
    createdAt: '',
    updatedAt: '',
    expiresAt: '',
    serverNow: '',
    limits: { chunkSize: 4, maxChunks: 20, ttlSeconds: 60 },
    files: [{
      fileId: 'file-1',
      clientId: 'client-1',
      position: 0,
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
      chunkSize: 4,
      chunkCount: 3,
      uploadedChunks: [0, 1, 2],
      missingChunks: [],
      uploadedBytes: 10,
      complete: false,
    }],
    uploadedBytes: 10,
    totalBytes: 10,
    receipt: null,
  };
  let completeCalls = 0;
  const phases = [];
  const api = {
    create: async () => { throw new Error('不应新建'); },
    get: async () => session,
    verify: async () => {
      throw new ApiError(422, '第 2 个文件摘要校验失败', 'CHUNK_CHECKSUM_MISMATCH');
    },
    putChunk: async () => { throw new Error('不应补传'); },
    complete: async () => { completeCalls += 1; throw new Error('不应保存'); },
  };
  await assert.rejects(
    () => runResumableUpload({
      userId: 'student-1',
      assignmentId: 'assignment-1',
      files: [file],
      comment: '说明',
      state,
      api,
      storage,
      onState: next => phases.push(next.phase),
    }),
    error => error instanceof ApiError
      && error.code === 'CHUNK_CHECKSUM_MISMATCH'
      && /摘要校验失败/.test(error.message),
  );
  assert.equal(completeCalls, 0);
  assert.equal(phases.at(-1), 'paused');
  assert.equal(loadResumeStates('student-1', storage)[0]?.phase, 'paused');
});

test('分片传输中暂停后重读服务端确认位，续传只补缺失片且不重复计数', async () => {
  const bytes = encoder.encode('abcdefghij');
  const file = fakeFile('report.pdf', bytes);
  const storage = memoryStorage();
  const initialState = {
    version: 1,
    userId: 'student-1',
    assignmentId: 'assignment-1',
    operationId: 'op-stable',
    uploadId: 'upload-1',
    comment: '说明',
    phase: 'paused',
    files: [{
      clientId: 'client-1',
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
      fileId: 'file-1',
    }],
    updatedAt: 1,
  };
  saveResumeState(initialState, storage);
  const makeSession = (uploadedChunks, uploadedBytes) => ({
    uploadId: 'upload-1',
    operationId: 'op-stable',
    assignmentId: 'assignment-1',
    status: 'open',
    createdAt: '',
    updatedAt: '',
    expiresAt: '',
    serverNow: '',
    limits: { chunkSize: 4, maxChunks: 20, ttlSeconds: 60 },
    files: [{
      fileId: 'file-1',
      clientId: 'client-1',
      position: 0,
      name: file.name,
      size: file.size,
      lastModified: file.lastModified,
      type: file.type,
      sha256: hashNode(bytes),
      chunkSize: 4,
      chunkCount: 3,
      uploadedChunks,
      missingChunks: [0, 1, 2].filter(index => !uploadedChunks.includes(index)),
      uploadedBytes,
      complete: false,
    }],
    uploadedBytes,
    totalBytes: 10,
    receipt: null,
  });
  const firstSession = makeSession([0], 4);
  const resumedSession = makeSession([0, 1], 8);
  let getCalls = 0;
  let verifyCalls = 0;
  let completeCalls = 0;
  const attemptedChunks = [];
  const progressEvents = [];
  const submission = {
    id: 'submission-1',
    assignmentId: 'assignment-1',
    studentId: 'student-1',
    files: [],
    submittedAt: '2026-12-15T10:00:00+08:00',
    comment: '说明',
  };
  const api = {
    create: async () => { throw new Error('不应新建'); },
    get: async () => {
      getCalls += 1;
      return getCalls <= 2 ? firstSession : resumedSession;
    },
    verify: async () => {
      verifyCalls += 1;
      return { ...resumedSession, verified: true };
    },
    putChunk: async (_uploadId, _fileId, index, _chunk, _sha256, options) => {
      attemptedChunks.push(index);
      if (index === 1) {
        options.onUploadProgress?.(2, 4);
        throw new ApiError(0, '上传已暂停', 'REQUEST_ABORTED');
      }
      options.onUploadProgress?.(2, 2);
      return { uploadedBytes: 10, file: resumedSession.files[0] };
    },
    complete: async () => {
      completeCalls += 1;
      return { status: 'completed', submission };
    },
  };

  await assert.rejects(
    () => runResumableUpload({
      userId: 'student-1',
      assignmentId: 'assignment-1',
      files: [file],
      comment: '说明',
      state: initialState,
      api,
      storage,
      onProgress: progress => progressEvents.push(progress),
    }),
    error => error instanceof ApiError && error.code === 'REQUEST_ABORTED',
  );
  assert.equal(loadResumeStates('student-1', storage)[0]?.phase, 'paused');
  assert.equal(verifyCalls, 0);
  assert.equal(completeCalls, 0);
  assert.ok(progressEvents.some(event => event.confirmedBytes === 4 && event.inFlightBytes === 2));

  const resumedState = loadResumeStates('student-1', storage)[0];
  const result = await runResumableUpload({
    userId: 'student-1',
    assignmentId: 'assignment-1',
    files: [file],
    comment: '说明',
    state: resumedState,
    api,
    storage,
    onProgress: progress => progressEvents.push(progress),
  });
  assert.equal(result.submission.id, 'submission-1');
  assert.deepEqual(attemptedChunks, [1, 2]);
  assert.equal(verifyCalls, 1);
  assert.equal(completeCalls, 1);
  assert.ok(progressEvents.some(event => event.resumedFromBytes === 4));
  assert.ok(progressEvents.slice(-4).every(event => event.percent <= 100));
});
