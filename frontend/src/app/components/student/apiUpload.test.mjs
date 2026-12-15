import test from 'node:test';
import assert from 'node:assert/strict';
import { resumableUploadsApi, submissionsApi } from '../../api.ts';

const values = new Map();
globalThis.localStorage = {
  getItem: key => values.get(key) ?? null,
  setItem: (key, value) => values.set(key, String(value)),
  removeItem: key => values.delete(key),
};
localStorage.setItem('auth_token', 'test-token');

class FakeXMLHttpRequest {
  static instances = [];

  constructor() {
    this.upload = {};
    this.headers = {};
    this.status = 200;
    this.responseText = '';
    FakeXMLHttpRequest.instances.push(this);
  }

  open(method, url) {
    this.method = method;
    this.url = url;
  }

  setRequestHeader(name, value) {
    this.headers[name] = value;
  }

  getResponseHeader(name) {
    return name.toLowerCase() === 'date' ? new Date().toUTCString() : null;
  }

  send(body) {
    this.body = body;
    queueMicrotask(() => {
      this.upload.onprogress?.({
        lengthComputable: true,
        loaded: 2,
        total: 4,
      });
      this.upload.onprogress?.({
        lengthComputable: true,
        loaded: 4,
        total: 4,
      });
      this.upload.onload?.();
      this.status = this.responseStatus ?? 200;
      this.responseText = this.responseBody ?? '';
      this.onload?.();
    });
  }

  abort() {
    this.onabort?.();
  }
}

globalThis.XMLHttpRequest = FakeXMLHttpRequest;

test('分片 PUT 使用 XHR 上报片内进度、保留鉴权与摘要头，并在结束后清理监听器', async () => {
  const xhr = {
    responseBody: JSON.stringify({
      duplicate: false,
      uploadId: 'upload-1',
      fileId: 'file-1',
      chunkIndex: 0,
      uploadedBytes: 4,
      file: { uploadedBytes: 4 },
    }),
  };
  FakeXMLHttpRequest.prototype.send = function send(body) {
    this.body = body;
    this.upload.onprogress?.({ lengthComputable: true, loaded: 2, total: 4 });
    this.upload.onprogress?.({ lengthComputable: true, loaded: 4, total: 4 });
    this.upload.onload?.();
    this.status = 200;
    this.responseText = xhr.responseBody;
    this.onload?.();
  };

  const events = [];
  const result = await resumableUploadsApi.putChunk(
    'upload-1',
    'file-1',
    0,
    new Blob([new Uint8Array(4)]),
    'abc123',
    { onUploadProgress: (loaded, total) => events.push([loaded, total]) },
  );

  const request = FakeXMLHttpRequest.instances.at(-1);
  assert.equal(request.method, 'PUT');
  assert.match(request.url, /\/submissions\/resumable\/upload-1\/files\/file-1\/chunks\/0$/);
  assert.equal(request.headers.Authorization, 'Bearer test-token');
  assert.equal(request.headers['X-Chunk-SHA256'], 'abc123');
  assert.deepEqual(events, [[2, 4], [4, 4], [4, 4]]);
  assert.equal(result.uploadedBytes, 4);
  assert.equal(request.upload.onprogress, null);
  assert.equal(request.upload.onload, null);
  assert.equal(request.onload, null);
});

test('普通上传在请求体发完时进入保存阶段，收到回执后才报告 100', async () => {
  FakeXMLHttpRequest.prototype.send = function send(body) {
    this.body = body;
    this.upload.onprogress?.({ lengthComputable: true, loaded: 2, total: 4 });
    this.upload.onload?.();
    this.status = 200;
    this.responseText = JSON.stringify({
      id: 'submission-1',
      assignmentId: 'assignment-1',
      studentId: 'student-1',
      files: [],
      submittedAt: '2026-12-15T10:00:00+08:00',
      comment: '',
      totalSize: 4,
    });
    this.onload?.();
  };

  const progress = [];
  const result = await submissionsApi.submit(
    'assignment-1',
    [new File(['abcd'], 'report.pdf', { type: 'application/pdf' })],
    '',
    { onProgress: event => progress.push(event), operationId: 'op-test' },
  );

  const request = FakeXMLHttpRequest.instances.at(-1);
  assert.equal(request.body.get('operationId'), 'op-test');
  assert.equal(result.id, 'submission-1');
  assert.deepEqual(progress.map(event => event.phase), ['uploading', 'committing', 'succeeded']);
  assert.ok(progress[0].percent <= 95);
  assert.equal(progress[1].percent, 99);
  assert.equal(progress[2].percent, 100);
});
