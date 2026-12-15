import test from 'node:test';
import assert from 'node:assert/strict';
import {
  isSubmissionDownloadErrorDocument,
  safeArchiveDownloadUrl,
  safeNativeDownloadUrl,
  safeSubmissionDownloadUrl,
  startArchiveDownload,
  startSubmissionDownload,
} from './nativeDownload.ts';

const ORIGIN = 'https://school.example';
const TOKEN = 'A'.repeat(43);

function documentLike({
  text = '',
  contentType = '',
  attributes = {},
  querySelector = () => null,
} = {}) {
  return {
    contentType,
    body: { textContent: text },
    documentElement: {
      textContent: text,
      hasAttribute(name) {
        return Object.hasOwn(attributes, name);
      },
    },
    querySelector,
  };
}

test('原生下载 URL 只接受同源固定路径和 43 位凭据', () => {
  assert.equal(
    safeSubmissionDownloadUrl(`/api/submission-downloads/${TOKEN}`, ORIGIN),
    `/api/submission-downloads/${TOKEN}`,
  );
  assert.equal(
    safeSubmissionDownloadUrl(`/api/submission-downloads/${TOKEN}?download=1`, ORIGIN),
    null,
  );
  assert.equal(
    safeSubmissionDownloadUrl(`/api/submission-downloads/${TOKEN}#fragment`, ORIGIN),
    null,
  );
  assert.equal(safeSubmissionDownloadUrl(`/api/submission-downloads/${TOKEN}x`, ORIGIN), null);
  assert.equal(safeSubmissionDownloadUrl('/api/submission-downloads/short', ORIGIN), null);
  assert.equal(
    safeSubmissionDownloadUrl(`https://school.example/api/submission-downloads/${TOKEN}`, ORIGIN),
    null,
  );
  assert.equal(
    safeSubmissionDownloadUrl(`https://evil.example/api/submission-downloads/${TOKEN}`, ORIGIN),
    null,
  );
  assert.equal(safeSubmissionDownloadUrl(`/api/submissions/1/file?storageId=${TOKEN}`, ORIGIN), null);
});

test('归档原生下载只接受 43 位随机串且不与附件路径混用', () => {
  assert.equal(
    safeArchiveDownloadUrl(`/api/archive-downloads/${TOKEN}`, ORIGIN),
    `/api/archive-downloads/${TOKEN}`,
  );
  assert.equal(
    safeNativeDownloadUrl(`/api/archive-downloads/${TOKEN}`, ORIGIN),
    `/api/archive-downloads/${TOKEN}`,
  );
  assert.equal(safeArchiveDownloadUrl(`/api/submission-downloads/${TOKEN}`, ORIGIN), null);
  assert.equal(safeSubmissionDownloadUrl(`/api/archive-downloads/${TOKEN}`, ORIGIN), null);
  assert.equal(safeArchiveDownloadUrl(`/api/archive-downloads/${TOKEN}?x=1`, ORIGIN), null);
  assert.equal(safeArchiveDownloadUrl(`https://evil.example/api/archive-downloads/${TOKEN}`, ORIGIN), null);
  assert.equal(safeArchiveDownloadUrl('/api/archive-downloads/short', ORIGIN), null);
});

test('iframe 失败识别支持同源 JSON 错误响应', () => {
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({
    contentType: 'application/json',
    text: JSON.stringify({
      detail: { error_code: 'SUBMISSION_DOWNLOAD_USED', message: '下载凭据已使用' },
    }),
  })), true);
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({
    text: JSON.stringify({ error_code: 'FORBIDDEN', message: '无权下载' }),
  })), true);
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({
    contentType: 'application/json',
    text: '{"detail":"Not Found"}',
  })), true);
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({
    contentType: 'application/json',
    text: '{"items":[]}',
  })), false);
});

test('iframe 失败识别支持固定错误标识且忽略普通空白页', () => {
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({
    attributes: { 'data-submission-download-error': '' },
  })), true);
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({
    text: 'SUBMISSION_DOWNLOAD_USED',
    contentType: 'text/plain',
  })), true);
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({
    querySelector: selector => selector.includes('meta[name="submission-download-error"]')
      ? {}
      : null,
  })), true);
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({ text: '' })), false);
  assert.equal(isSubmissionDownloadErrorDocument(documentLike({
    contentType: 'text/html',
    text: '<!doctype html><title>空白页</title>',
  })), false);
});

test('原生下载用隐藏 iframe 触发并仅对可识别错误页提示', () => {
  const listeners = new Map();
  let removed = false;
  let removedSrc = false;
  let appended = false;
  const errorDocument = documentLike({
    contentType: 'application/json',
    text: '{"detail":{"error_code":"SUBMISSION_DOWNLOAD_USED"}}',
  });
  const iframe = {
    style: { cssText: '' },
    tabIndex: 0,
    referrerPolicy: '',
    contentDocument: errorDocument,
    setAttribute() {},
    removeAttribute(name) {
      if (name === 'src') removedSrc = true;
    },
    addEventListener(name, listener) {
      listeners.set(name, listener);
    },
    removeEventListener(name, listener) {
      if (listeners.get(name) === listener) listeners.delete(name);
    },
    remove() {
      removed = true;
    },
  };
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  const previousFetch = globalThis.fetch;
  let fetchCalls = 0;
  globalThis.window = {
    location: { origin: ORIGIN },
    setTimeout: globalThis.setTimeout,
    clearTimeout: globalThis.clearTimeout,
  };
  globalThis.document = {
    body: {
      appendChild(element) {
        assert.equal(element, iframe);
        appended = true;
      },
    },
    createElement(name) {
      assert.equal(name, 'iframe');
      return iframe;
    },
  };
  globalThis.fetch = () => {
    fetchCalls += 1;
    throw new Error('原生下载触发阶段不得预取 GET');
  };

  try {
    let errors = 0;
    const handle = startSubmissionDownload(`/api/submission-downloads/${TOKEN}`, {
      onError: () => { errors += 1; },
      cleanupDelayMs: 60_000,
    });
    assert.equal(appended, true);
    assert.equal(iframe.src, `/api/submission-downloads/${TOKEN}`);
    assert.equal(iframe.referrerPolicy, 'no-referrer');
    assert.equal(fetchCalls, 0);
    listeners.get('load')();
    assert.equal(errors, 1);
    assert.equal(removed, true);
    assert.equal(removedSrc, true);
    handle.cleanup();
    assert.equal(errors, 1);
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
    globalThis.fetch = previousFetch;
  }
});


test('归档下载通过原生 iframe 触发且不会预取 ZIP', () => {
  const listeners = new Map();
  let removed = false;
  let appended = false;
  const iframe = {
    style: { cssText: '' },
    tabIndex: 0,
    referrerPolicy: '',
    contentDocument: documentLike({ text: '' }),
    setAttribute() {},
    removeAttribute() {},
    addEventListener(name, listener) { listeners.set(name, listener); },
    removeEventListener(name, listener) {
      if (listeners.get(name) === listener) listeners.delete(name);
    },
    remove() { removed = true; },
  };
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  const previousFetch = globalThis.fetch;
  let fetchCalls = 0;
  globalThis.window = {
    location: { origin: ORIGIN },
    setTimeout: globalThis.setTimeout,
    clearTimeout: globalThis.clearTimeout,
  };
  globalThis.document = {
    body: { appendChild(element) { assert.equal(element, iframe); appended = true; } },
    createElement() { return iframe; },
  };
  globalThis.fetch = () => {
    fetchCalls += 1;
    throw new Error('原生下载触发阶段不得预取 ZIP');
  };
  try {
    const handle = startArchiveDownload(`/api/archive-downloads/${TOKEN}`, {
      cleanupDelayMs: 60_000,
    });
    assert.equal(appended, true);
    assert.equal(iframe.src, `/api/archive-downloads/${TOKEN}`);
    assert.equal(fetchCalls, 0);
    handle.cleanup();
    assert.equal(removed, true);
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
    globalThis.fetch = previousFetch;
  }
});
