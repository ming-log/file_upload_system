import test from 'node:test';
import assert from 'node:assert/strict';

import {
  acceptSessionRotation,
  cooldownText,
  logoutNotice,
  rateLimitMessage,
  retryAfterSeconds,
  sessionDeviceLabel,
  verificationFailureMessage,
} from './session.ts';
import { ApiError, getToken } from './api.ts';

test('读取统一错误体中的服务端重试秒数并向上取整', () => {
  const error = new ApiError(429, 'too many', 'RATE_LIMITED', {
    error_code: 'RATE_LIMITED',
    details: { retry_after_seconds: 12.2 },
  });
  assert.equal(retryAfterSeconds(error), 13);
  assert.match(rateLimitMessage(error, '登录'), /13 秒后重试/);
  assert.equal(cooldownText(13, '重发'), '13 秒后可重发');
});

test('验证码失败保留可用尝试次数或明确要求重新发送', () => {
  const retryable = new ApiError(400, '验证码错误', 'INVALID_CAPTCHA', {
    details: { attempts_remaining: 3 },
  });
  assert.match(verificationFailureMessage(retryable), /还可尝试 3 次/);
  const exhausted = new ApiError(400, '验证码错误次数过多', 'INVALID_CAPTCHA', {
    details: { attempts_remaining: 0 },
  });
  assert.match(verificationFailureMessage(exhausted), /请重新发送验证码/);
});

test('未知网络错误使用明确的最小冷却，不伪装成立即恢复', () => {
  assert.equal(retryAfterSeconds(new Error('offline'), 7), 7);
  assert.equal(retryAfterSeconds(new ApiError(0, 'offline', 'NETWORK_ERROR'), 5), 5);
});

test('离线登出提示说明服务端会话可能仍保留', () => {
  assert.match(logoutNotice('offline'), /无法连接服务器.*服务器会话可能保留/);
  assert.match(logoutNotice('unconfirmed'), /未能确认服务器会话已撤销/);
  assert.match(logoutNotice('revoked'), /会话已撤销/);
  assert.match(logoutNotice('unauthenticated'), /登录已失效/);
});

test('会话轮换先写入新令牌再交给上下文刷新资料', () => {
  const previous = globalThis.localStorage;
  const values = new Map();
  globalThis.localStorage = {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
    clear: () => values.clear(),
    key: () => null,
    get length() { return values.size; },
  };
  try {
    const user = acceptSessionRotation({
      status: 'ok',
      user: { id: 'u1', role: 'student', account: 'S1', name: '学生', email: 's@example.com' },
      access_token: 'new-token',
    });
    assert.equal(user.id, 'u1');
    assert.equal(values.get('auth_token'), 'new-token');
    // 模拟验证成功后刷新页面：启动读取必须继续拿到轮换后的令牌。
    assert.equal(getToken(), 'new-token');
  } finally {
    if (previous === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = previous;
  }
});

test('缺少轮换令牌时明确失败，避免继续使用已撤销的旧令牌', () => {
  assert.throws(
    () => acceptSessionRotation({
      status: 'ok',
      user: { id: 'u1', role: 'student', account: 'S1', name: '学生', email: 's@example.com' },
    }),
    /没有返回新会话令牌/,
  );
});

test('设备标签只展示浏览器与系统类别', () => {
  assert.equal(
    sessionDeviceLabel('Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/131.0'),
    'Chrome · Windows',
  );
  assert.equal(
    sessionDeviceLabel('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) AppleWebKit/605.1 Safari/605.1'),
    'Safari · iOS',
  );
});
