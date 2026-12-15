import test from 'node:test';
import assert from 'node:assert/strict';
import {
  formatDate,
  formatDateTime,
  formatDateTimeToMinute,
  getCurrentTimeMs,
  getTimeSource,
  parseDateTime,
  resetServerTimeCalibration,
  syncServerTime,
  toDatetimeLocalValue,
} from './datetime.ts';

test('无时区后端时间按北京时间解析，不受进程时区影响', () => {
  assert.equal(parseDateTime('2026-07-05 10:00:00')?.toISOString(), '2026-07-05T02:00:00.000Z');
  assert.equal(parseDateTime('2026-07-05T10:00')?.toISOString(), '2026-07-05T02:00:00.000Z');
  assert.equal(formatDateTime('2026-07-05 10:00:00'), '2026-07-05 10:00:00');
  assert.equal(formatDate('2026-07-05 10:00:00'), '2026-07-05');
  assert.equal(formatDateTimeToMinute('2026-07-05 10:07:59'), '2026-07-05 10:07');
});

test('显式偏移与 UTC 时间按绝对时刻解析并统一显示为北京时间', () => {
  assert.equal(parseDateTime('2026-07-05T10:00:00+08:00')?.toISOString(), '2026-07-05T02:00:00.000Z');
  assert.equal(parseDateTime('2026-07-05T02:00:00Z')?.toISOString(), '2026-07-05T02:00:00.000Z');
  assert.equal(parseDateTime('2026-07-05 10:00:00.125+08:00')?.toISOString(), '2026-07-05T02:00:00.125Z');
  assert.equal(parseDateTime('2026-07-04T21:00:00-05:00')?.toISOString(), '2026-07-05T02:00:00.000Z');
  assert.equal(formatDateTime('2026-07-05T02:00:00Z'), '2026-07-05 10:00:00');
  assert.equal(formatDateTimeToMinute('2026-07-05T02:07:59Z'), '2026-07-05 10:07');
  assert.equal(toDatetimeLocalValue('2026-07-05T02:00:00Z'), '2026-07-05T10:00');
});

test('非法日期和空值安全返回空', () => {
  assert.equal(parseDateTime('2026-02-30 10:00:00'), null);
  assert.equal(parseDateTime('not-a-date'), null);
  assert.equal(formatDateTime(null), '—');
  assert.equal(formatDateTimeToMinute(undefined), '—');
  assert.equal(toDatetimeLocalValue(undefined), '');
});

test('服务器 Date 样本无效或过期时回退浏览器时间', () => {
  resetServerTimeCalibration();
  assert.equal(getTimeSource(), 'browser');
  const browserBefore = Date.now();
  const fallback = getCurrentTimeMs();
  assert.ok(Math.abs(fallback - browserBefore) < 50);
  assert.ok(Math.abs(fallback - Date.now()) < 1000);

  syncServerTime(null);
  syncServerTime('not-a-date');
  syncServerTime(new Date(Date.now() - 90 * 1000).toUTCString());
  assert.equal(getTimeSource(), 'browser');
  assert.ok(Math.abs(getCurrentTimeMs() - Date.now()) < 1000);
});

test('有效服务器 Date 样本在当前响应内提供秒级以内校正', () => {
  resetServerTimeCalibration();
  syncServerTime(new Date(Date.now()).toUTCString());
  assert.equal(getTimeSource(), 'server');
  assert.ok(Math.abs(getCurrentTimeMs() - Date.now()) < 1000);

  resetServerTimeCalibration();
  assert.equal(getTimeSource(), 'browser');
});
