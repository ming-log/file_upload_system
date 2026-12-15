import test from 'node:test';
import assert from 'node:assert/strict';
import { adminArchivesApi, archivesApi } from '../../api.ts';

const calls = [];

function response(body) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}

test.beforeEach(() => {
  calls.length = 0;
  globalThis.localStorage = {
    getItem(key) {
      return key === 'auth_token' ? 'test-token' : null;
    },
    setItem() {},
    removeItem() {},
  };
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    if (String(url).includes('/admin/archives?')) return response({ items: [], total: 0 });
    if (String(url).endsWith('/eligible')) return response({ items: [] });
    if (String(url).includes('/download-token')) {
      return response({
        url: `/api/archive-downloads/${'A'.repeat(43)}`,
        expiresAt: '2026-12-20T00:00:00+08:00',
      });
    }
    if (init.method === 'GET' && String(url).includes('/archive')) {
      return response({ archive: null });
    }
    return response({ status: 'ok' });
  };
});

test('作业归档查询与下载凭据使用文档路径', async () => {
  const found = await archivesApi.assignment('assignment/1');
  assert.equal(found.archive, null);
  assert.equal(calls[0].url, '/api/assignments/assignment%2F1/archive');
  assert.equal(calls[0].init.method, 'GET');
  assert.equal(calls[0].init.headers.Authorization, 'Bearer test-token');

  const token = await archivesApi.downloadToken('archive/1');
  assert.equal(token.url, `/api/archive-downloads/${'A'.repeat(43)}`);
  assert.equal(calls[1].url, '/api/archives/archive%2F1/download-token');
  assert.equal(calls[1].init.method, 'POST');
  assert.equal(calls[1].init.body, undefined);
});

test('管理员归档列表查询、重试、删除、预览与补归档路径符合契约', async () => {
  await adminArchivesApi.list({
    page: 2,
    pageSize: 20,
    q: '数据库 李老师',
    status: 'ready',
  });
  assert.equal(
    calls[0].url,
    '/api/admin/archives?page=2&pageSize=20&q=%E6%95%B0%E6%8D%AE%E5%BA%93+%E6%9D%8E%E8%80%81%E5%B8%88&status=ready',
  );

  await adminArchivesApi.retry('archive/1');
  assert.equal(calls[1].url, '/api/admin/archives/archive%2F1/retry');
  assert.equal(calls[1].init.method, 'POST');
  assert.equal(calls[1].init.body, undefined);

  await adminArchivesApi.remove('archive/1');
  assert.equal(calls[2].url, '/api/admin/archives/archive%2F1');
  assert.equal(calls[2].init.method, 'DELETE');
  assert.equal(calls[2].init.body, undefined);

  await adminArchivesApi.eligible();
  assert.equal(calls[3].url, '/api/admin/archives/eligible');
  assert.equal(calls[3].init.method, 'GET');

  await adminArchivesApi.backfill('assignment/1');
  assert.equal(calls[4].url, '/api/admin/assignments/assignment%2F1/archive');
  assert.equal(calls[4].init.method, 'POST');
  assert.equal(calls[4].init.body, undefined);
});
