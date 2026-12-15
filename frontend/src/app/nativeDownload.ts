const SUBMISSION_DOWNLOAD_PATH =
  /^\/api\/submission-downloads\/[A-Za-z0-9_-]{43}$/;
const ARCHIVE_DOWNLOAD_PATH =
  /^\/api\/archive-downloads\/[A-Za-z0-9_-]{43}$/;

const DOWNLOAD_ERROR_MARKERS = [
  'submission-download-error',
  'submission_download_error',
  'SUBMISSION_DOWNLOAD_ERROR',
  'SUBMISSION_DOWNLOAD_FAILED',
  'archive-download-error',
  'archive_download_error',
  'ARCHIVE_DOWNLOAD_ERROR',
  'ARCHIVE_DOWNLOAD_FAILED',
];

const DEFAULT_FRAME_CLEANUP_MS = 30 * 60 * 1000;

export const SUBMISSION_DOWNLOAD_FAILURE_MESSAGE =
  '下载未开始，请重新点击下载。';
export const SUBMISSION_DOWNLOAD_STARTED_MESSAGE =
  '已发起下载，请在浏览器下载列表查看进度；如未出现下载任务，请重新点击附件。';
export const ARCHIVE_DOWNLOAD_FAILURE_MESSAGE =
  '归档下载未开始，请重新点击下载。';
export const ARCHIVE_DOWNLOAD_STARTED_MESSAGE =
  '已发起归档 ZIP 下载，请在浏览器下载列表查看进度。';

export interface NativeDownloadOptions {
  origin?: string;
  onError?: () => void;
  cleanupDelayMs?: number;
}

export interface NativeDownloadHandle {
  url: string;
  cleanup: () => void;
}

/**
 * 只接受签发接口返回的相对下载地址。查询串、片段、额外路径或其他源都拒绝，
 * 避免把一次性凭据交给非预期地址。
 */
export function safeSubmissionDownloadUrl(value: string, origin: string): string | null {
  return safeDownloadPath(value, origin, SUBMISSION_DOWNLOAD_PATH);
}

export function safeArchiveDownloadUrl(value: string, origin: string): string | null {
  return safeDownloadPath(value, origin, ARCHIVE_DOWNLOAD_PATH);
}

/** 仅供前端把已验证的一次性 URL 交给原生下载，不读取响应正文。 */
export function safeNativeDownloadUrl(value: string, origin: string): string | null {
  return safeSubmissionDownloadUrl(value, origin) || safeArchiveDownloadUrl(value, origin);
}

function safeDownloadPath(value: string, origin: string, pattern: RegExp): string | null {
  if (!pattern.test(value)) return null;
  try {
    const parsed = new URL(value, origin);
    if (parsed.origin !== origin) return null;
    if (parsed.search || parsed.hash) return null;
    if (parsed.pathname !== value) return null;
    return parsed.pathname;
  } catch {
    return null;
  }
}

function isApiErrorPayload(value: unknown): boolean {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const payload = value as Record<string, unknown>;
  return 'detail' in payload
    || 'error_code' in payload
    || 'code' in payload
    || 'message' in payload;
}

function hasDownloadErrorMarker(documentLike: Document): boolean {
  const root = documentLike.documentElement;
  if (root?.hasAttribute('data-submission-download-error')) return true;
  if (root?.hasAttribute('data-archive-download-error')) return true;
  if (root?.hasAttribute('data-download-error')) return true;
  if (documentLike.querySelector(
    '[data-submission-download-error], [data-archive-download-error], [data-download-error], meta[name="submission-download-error"], meta[name="archive-download-error"]',
  )) return true;

  const text = (documentLike.body?.textContent
    || documentLike.documentElement?.textContent
    || '').trim();
  if (!text) return false;
  if (DOWNLOAD_ERROR_MARKERS.some(marker => text.includes(marker))) return true;
  if (/\b(?:SUBMISSION|ARCHIVE)_DOWNLOAD_[A-Z_]+\b/.test(text)) return true;

  const contentType = (documentLike as Document & { contentType?: string }).contentType || '';
  const mayBeJson = contentType.toLowerCase().includes('json')
    || (text.startsWith('{') && text.endsWith('}'));
  if (!mayBeJson) return false;
  try {
    return isApiErrorPayload(JSON.parse(text));
  } catch {
    return false;
  }
}

/**
 * 判断 iframe 当前展示的是否为下载错误响应。调用方必须先确认 iframe 与当前页同源。
 * 下载成功的响应由浏览器接管，不会把附件正文渲染到 iframe。
 */
export function isSubmissionDownloadErrorDocument(documentLike: Document): boolean {
  return hasDownloadErrorMarker(documentLike);
}

/**
 * 用隐藏 iframe 触发浏览器原生下载。成功下载通常不触发 load，因此不能在 load
 * 回调里判断成功；只有可识别的同源错误页面才回调失败。iframe 延迟回收，避免在
 * 浏览器接管下载前取消慢首包请求。
 */
export function startSubmissionDownload(
  value: string,
  options: NativeDownloadOptions = {},
): NativeDownloadHandle {
  const origin = options.origin || window.location.origin;
  const url = safeSubmissionDownloadUrl(value, origin);
  if (!url) throw new Error('下载地址无效，请重新点击下载。');
  return startVerifiedNativeDownload(url, options, '作业附件下载');
}

/** 归档与单附件共用隐藏 iframe 原生下载，不把 ZIP 读入前端内存。 */
export function startArchiveDownload(
  value: string,
  options: NativeDownloadOptions = {},
): NativeDownloadHandle {
  const origin = options.origin || window.location.origin;
  const url = safeArchiveDownloadUrl(value, origin);
  if (!url) throw new Error('归档下载地址无效，请重新点击下载。');
  return startVerifiedNativeDownload(url, options, '作业归档下载');
}

function startVerifiedNativeDownload(
  url: string,
  options: NativeDownloadOptions,
  iframeTitle: string,
): NativeDownloadHandle {
  if (typeof document === 'undefined' || !document.body) {
    throw new Error('当前浏览器不支持原生下载。');
  }

  const iframe = document.createElement('iframe');
  iframe.title = iframeTitle;
  iframe.referrerPolicy = 'no-referrer';
  iframe.setAttribute('aria-hidden', 'true');
  iframe.tabIndex = -1;
  iframe.style.cssText = [
    'position:fixed',
    'left:0',
    'top:0',
    'width:1px',
    'height:1px',
    'opacity:0',
    'pointer-events:none',
    'border:0',
  ].join(';');

  let cleaned = false;
  const cleanup = () => {
    if (cleaned) return;
    cleaned = true;
    window.clearTimeout(cleanupTimer);
    iframe.removeEventListener('load', handleLoad);
    iframe.removeAttribute('src');
    iframe.remove();
  };
  const handleLoad = () => {
    if (cleaned) return;
    let contentDocument: Document | null = null;
    try {
      contentDocument = iframe.contentDocument;
    } catch {
      return;
    }
    if (contentDocument && isSubmissionDownloadErrorDocument(contentDocument)) {
      options.onError?.();
      cleanup();
    }
  };

  const cleanupTimer = window.setTimeout(
    cleanup,
    Math.max(0, options.cleanupDelayMs ?? DEFAULT_FRAME_CLEANUP_MS),
  );
  iframe.addEventListener('load', handleLoad);
  document.body.appendChild(iframe);
  iframe.src = url;

  return { url, cleanup };
}
