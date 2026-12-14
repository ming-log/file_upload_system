import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import {
  Sha256,
  loadResumeStates,
  removeResumeState,
  runResumableUpload,
  saveResumeState,
  sha256HexSync,
  verifyReselectedFiles,
} from './resumableUpload.ts';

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
    putChunk: async (_uploadId, _fileId, index) => {
      calls.push(index);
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
  });
  assert.deepEqual(calls, [1, 2]);
  assert.equal(result.submission.id, 'submission-1');
  assert.deepEqual(loadResumeStates('student-1', storage), []);
});
