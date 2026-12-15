// 统一时间处理工具。
//
// 后端业务时间均为北京时间。历史接口可能返回不带偏移的
// `YYYY-MM-DD HH:MM:SS`，新接口可能返回带 `+08:00` 或 `Z` 的 ISO 时间。
// 前端必须把无偏移时间显式视为 Asia/Shanghai，而不能交给浏览器按本地时区猜测。

const SHANGHAI_OFFSET_MS = 8 * 60 * 60 * 1000;
const DATE_TIME_RE = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?$/;
const ZONED_RE = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|[+-]\d{2}:?\d{2})$/;

function daysInMonth(year: number, month: number): number {
  return new Date(Date.UTC(year, month, 0)).getUTCDate();
}

function validWallTime(
  year: number,
  month: number,
  day: number,
  hour: number,
  minute: number,
  second: number,
): boolean {
  return year >= 1
    && month >= 1 && month <= 12
    && day >= 1 && day <= daysInMonth(year, month)
    && hour >= 0 && hour <= 23
    && minute >= 0 && minute <= 59
    && second >= 0 && second <= 59;
}

function milliseconds(fraction?: string): number {
  return fraction ? Number(`0.${fraction}`) * 1000 : 0;
}

function parseMatch(match: RegExpExecArray, zoned: boolean): Date | null {
  const [, y, mo, da, h, mi, s = '0', fraction, zone] = match;
  const year = Number(y);
  const month = Number(mo);
  const day = Number(da);
  const hour = Number(h);
  const minute = Number(mi);
  const second = Number(s);
  if (!validWallTime(year, month, day, hour, minute, second)) return null;

  const ms = Math.floor(milliseconds(fraction));
  if (!zoned) {
    // 数值即北京墙钟时间，换算成绝对时间时减去 +08:00。
    return new Date(Date.UTC(year, month - 1, day, hour, minute, second, ms) - SHANGHAI_OFFSET_MS);
  }

  let offset = zone;
  if (offset === 'Z') offset = '+00:00';
  else if (/^[+-]\d{4}$/.test(offset)) offset = `${offset.slice(0, 3)}:${offset.slice(3)}`;
  const date = new Date(`${y}-${mo}-${da}T${h}:${mi}:${s}.${String(Math.round(ms)).padStart(3, '0')}${offset}`);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** 将后端时间解析为绝对 Date；无偏移输入固定按北京时间解释。 */
export function parseDateTime(value?: string | null): Date | null {
  if (!value) return null;
  const text = value.trim();
  if (!text) return null;

  let match = ZONED_RE.exec(text);
  if (match) return parseMatch(match, true);

  match = DATE_TIME_RE.exec(text);
  if (match) return parseMatch(match, false);

  // 兼容其它由后端扩展的合法 ISO 形态（例如仅日期），避免静默当作可提交。
  const fallback = new Date(text);
  return Number.isNaN(fallback.getTime()) ? null : fallback;
}

function pad(n: number, length = 2): string {
  return String(n).padStart(length, '0');
}

interface ShanghaiParts {
  year: number;
  month: number;
  day: number;
  hour: number;
  minute: number;
  second: number;
}

function toShanghaiParts(date: Date): ShanghaiParts {
  const formatter = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  });
  const values: Record<string, number> = {};
  for (const part of formatter.formatToParts(date)) {
    if (part.type !== 'literal') values[part.type] = Number(part.value);
  }
  return {
    year: values.year,
    month: values.month,
    day: values.day,
    hour: values.hour,
    minute: values.minute,
    second: values.second,
  };
}

/** 显示为北京时间 `YYYY-MM-DD HH:MM:SS`。 */
export function formatDateTime(value?: string | null): string {
  const date = parseDateTime(value);
  if (!date) return '—';
  const p = toShanghaiParts(date);
  return `${pad(p.year, 4)}-${pad(p.month)}-${pad(p.day)} ${pad(p.hour)}:${pad(p.minute)}:${pad(p.second)}`;
}

/** 显示为北京时间 `YYYY-MM-DD HH:MM`，用于归档权限等需精确到分钟的业务展示。 */
export function formatDateTimeToMinute(value?: string | null): string {
  const date = parseDateTime(value);
  if (!date) return '—';
  const p = toShanghaiParts(date);
  return `${pad(p.year, 4)}-${pad(p.month)}-${pad(p.day)} ${pad(p.hour)}:${pad(p.minute)}`;
}

/** 显示为北京日期 `YYYY-MM-DD`。 */
export function formatDate(value?: string | null): string {
  const date = parseDateTime(value);
  if (!date) return '—';
  const p = toShanghaiParts(date);
  return `${pad(p.year, 4)}-${pad(p.month)}-${pad(p.day)}`;
}

/** 将绝对时间转换为北京时间表单值 `<input type="datetime-local">`。 */
export function toDatetimeLocalValue(value?: string | null): string {
  const date = parseDateTime(value);
  if (!date) return '';
  const p = toShanghaiParts(date);
  return `${pad(p.year, 4)}-${pad(p.month)}-${pad(p.day)}T${pad(p.hour)}:${pad(p.minute)}`;
}

// HTTP Date 响应头只有秒级精度。服务端实际发送时刻位于该秒的
// [整秒, 整秒+999ms] 区间，取中点可将单纯由头精度造成的误差控制在 500ms。
const SERVER_DATE_HEADER_HALF_SECOND_MS = 500;
// Date 响应头来自刚刚完成的业务响应；与浏览器时钟相差过大时视为缓存/伪造样本。
// 该窗口只用于拒绝明显过期样本，真实校时仍以服务端时间为准。
const SERVER_SAMPLE_MAX_SKEW_MS = 60 * 1000;
export const SERVER_TIME_SYNCED_EVENT = 'app:server-time-synced';

let serverClockOffsetMs = 0;
let clockSource: 'browser' | 'server' = 'browser';

/** 由 api.ts 在成功业务响应后调用；null、无效或明显过期的样本会被忽略。 */
export function syncServerTime(value: string | null): void {
  if (!value) return;
  const text = value.trim();
  if (!text) return;
  const parsedMs = Date.parse(text);
  if (!Number.isFinite(parsedMs)) return;

  const year = new Date(parsedMs).getUTCFullYear();
  if (year < 2000 || year > 2100) return;

  const receivedAtMs = Date.now();
  // 过旧或明显来自未来的 Date 头不能作为当前响应的时钟样本。
  if (Math.abs(receivedAtMs - parsedMs) > SERVER_SAMPLE_MAX_SKEW_MS) return;

  serverClockOffsetMs = (parsedMs + SERVER_DATE_HEADER_HALF_SECOND_MS) - receivedAtMs;
  clockSource = 'server';

  if (typeof window !== 'undefined') {
    window.dispatchEvent(new Event(SERVER_TIME_SYNCED_EVENT));
  }
}

/** 页面读取“当前时间”的统一入口；无有效样本时自动回退浏览器时钟。 */
export function getCurrentTimeMs(): number {
  return Date.now() + serverClockOffsetMs;
}

export function getTimeSource(): 'browser' | 'server' {
  return clockSource;
}

/** 仅测试使用：恢复浏览器时钟来源并清除校时偏移。 */
export function resetServerTimeCalibration(): void {
  serverClockOffsetMs = 0;
  clockSource = 'browser';
}
