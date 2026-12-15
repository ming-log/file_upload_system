// 后端 API 客户端封装。
//
// 所有请求经由 Vite dev server 的 /api 代理转发到 FastAPI（见 vite.config.ts）。
// 会话令牌（JWT）保存在 localStorage，请求时自动附加到 Authorization 头。

import type {
  AuthUser, User, Class, Student, Course, Assignment, Submission, Role,
  UserWriteInput, StudentWriteInput, StudentLearningResponse, ClassSummaryResponse,
  AssignmentSummaryResponse, AssignmentRosterResponse, AssignmentArchiveResponse,
  AdminArchiveListResponse, ArchiveEligibleResponse, ArchiveStatus,
} from './types';
import { syncServerTime } from './datetime';
import {
  advanceUploadProgress,
  quickUploadProgress,
  phaseUploadProgress,
  type TransferSample,
  type UploadProgress,
} from './components/student/uploadProgress';

const TOKEN_KEY = 'auth_token';
export const AUTH_EXPIRED_EVENT = 'app:auth-expired';
const UNAUTHENTICATED_CODE = 'UNAUTHENTICATED';

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null) {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  status: number;
  code?: string;
  details?: unknown;

  constructor(status: number, message: string, code?: string, details?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export function isAuthExpiredError(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  if (error.code) return error.code === UNAUTHENTICATED_CODE;
  return error.status === 401;
}

export function getAuthHeaders(): Record<string, string> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers['Authorization'] = `Bearer ${token}`;
  return headers;
}

function notifyAuthExpired(error: ApiError) {
  if (!isAuthExpiredError(error) || typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT, { detail: error }));
}

function detailMessage(detail: unknown): string | undefined {
  if (typeof detail === 'string' && detail.trim()) return detail.trim();
  if (Array.isArray(detail)) {
    const first = detail[0] as any;
    if (first) {
      const loc = Array.isArray(first.loc)
        ? first.loc.filter((part: unknown) => part !== 'body').join('.')
        : '';
      const raw = typeof first.msg === 'string' ? first.msg : '字段校验失败';
      return loc ? `${loc}：${raw}` : raw;
    }
  }
  if (detail && typeof detail === 'object') {
    const item = detail as any;
    if (typeof item.message === 'string' && item.message.trim()) return item.message.trim();
    if (typeof item.msg === 'string' && item.msg.trim()) return item.msg.trim();
  }
  return undefined;
}

function codeFromData(data: any, status: number): string | undefined {
  const direct = typeof data?.code === 'string' ? data.code : undefined;
  const nested = typeof data?.detail?.error_code === 'string'
    ? data.detail.error_code
    : undefined;
  if (direct || nested) return direct || nested;
  if (status === 413) return 'PAYLOAD_TOO_LARGE';
  if (status === 422) return 'VALIDATION_ERROR';
  if (status === 401) return UNAUTHENTICATED_CODE;
  return undefined;
}

function statusMessage(status: number): string | undefined {
  switch (status) {
    case 0: return '网络连接失败，请检查网络后重试';
    case 400: return '请求内容有误，请检查后重试';
    case 401: return '登录状态已过期，请重新登录';
    case 403: return '当前账号无权执行此操作';
    case 404: return '请求的资源不存在或已被删除';
    case 409: return '数据冲突，请刷新后重试';
    case 413: return '上传内容超过服务器限制，请减少文件数量或大小后重试';
    case 422: return '请求内容未通过校验，请检查填写内容或刷新后重试';
    case 429: return '操作过于频繁，请稍后再试';
    case 502: return '服务暂时不可用，请稍后重试；如为提交操作，请先核对提交回执';
    case 503: return '服务暂时不可用，请稍后重试';
    case 504: return '服务响应超时，请稍后重试；如为提交操作，请先核对提交回执';
    default: return status >= 500 ? '服务器暂时无法处理请求，请稍后重试' : undefined;
  }
}

function apiErrorFromData(
  status: number,
  data: any,
  fallbackMessage: string,
  rawText = '',
): ApiError {
  const detail = data?.detail;
  const message = detailMessage(detail)
    || (typeof data?.message === 'string' ? data.message : undefined)
    || statusMessage(status)
    || resStatusText(status)
    || fallbackMessage;
  const code = codeFromData(data, status);
  const error = new ApiError(status, message, code, detail ?? data ?? rawText);
  notifyAuthExpired(error);
  return error;
}

function resStatusText(status: number): string {
  switch (status) {
    case 400: return 'Bad Request';
    case 401: return 'Unauthorized';
    case 403: return 'Forbidden';
    case 404: return 'Not Found';
    case 413: return 'Payload Too Large';
    case 422: return 'Unprocessable Content';
    case 500: return 'Internal Server Error';
    default: return '';
  }
}

function parseJson(text: string): any {
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

export async function apiErrorFromResponse(
  res: Response,
  fallbackMessage = '请求失败',
): Promise<ApiError> {
  const text = await res.text().catch(() => '');
  return apiErrorFromData(res.status, parseJson(text), fallbackMessage, text);
}

export interface ApiRequestOptions {
  signal?: AbortSignal;
}

const BASE = '/api';

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  options: ApiRequestOptions = {},
): Promise<T> {
  const headers = getAuthHeaders();
  let payload: BodyInit | undefined;
  if (body instanceof FormData) {
    payload = body;
  } else if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }

  try {
    const res = await fetch(`${BASE}${path}`, {
      method,
      headers,
      body: payload,
      signal: options.signal,
    });

    if (res.status === 204) {
      syncServerTime(res.headers.get('Date'));
      return undefined as T;
    }
    const text = await res.text();
    const data = parseJson(text);
    if (!res.ok) {
      throw apiErrorFromData(res.status, data, '请求失败', text);
    }
    if (text && data === null) {
      throw new ApiError(
        res.status,
        '服务器返回了无法识别的响应，请稍后重试',
        'INVALID_RESPONSE',
        text,
      );
    }
    syncServerTime(res.headers.get('Date'));
    return data as T;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (options.signal?.aborted || (error instanceof DOMException && error.name === 'AbortError')) {
      throw new ApiError(0, '请求已取消', 'REQUEST_ABORTED');
    }
    throw new ApiError(0, '网络连接失败，请检查网络后重试', 'NETWORK_ERROR');
  }
}

export const api = {
  get: <T>(p: string, options?: ApiRequestOptions) => request<T>('GET', p, undefined, options),
  post: <T>(p: string, b?: unknown, options?: ApiRequestOptions) => request<T>('POST', p, b, options),
  put: <T>(p: string, b?: unknown, options?: ApiRequestOptions) => request<T>('PUT', p, b, options),
  del: <T>(p: string, options?: ApiRequestOptions) => request<T>('DELETE', p, undefined, options),
};

// --------------------------------------------------------------------------- //
// 业务接口                                                                      //
// --------------------------------------------------------------------------- //

export interface LoginResponse {
  access_token: string;
  token_type: string;
  user: AuthUser;
}

export interface CaptchaResponse {
  captchaId: string;
  image: string;
}

export interface BatchFailure {
  row_id: number | string;
  reason: string;
}

export interface BatchResult {
  success_count: number;
  failure_count: number;
  failures: BatchFailure[];
}

export const authApi = {
  captcha: (options?: ApiRequestOptions) => api.get<CaptchaResponse>('/auth/captcha', options),
  schools: (options?: ApiRequestOptions) => api.get<string[]>('/auth/schools', options),
  loginStudent: (
    school: string,
    studentId: string,
    password: string,
    captchaId?: string,
    captcha?: string,
    options?: ApiRequestOptions,
  ) => api.post<LoginResponse>(
    '/auth/login/student',
    { school, studentId, password, captchaId, captcha },
    options,
  ),
  loginTeacher: (account: string, password: string, options?: ApiRequestOptions) =>
    api.post<LoginResponse>('/auth/login/teacher', { account, password }, options),
  sendEmailCode: (email?: string, options?: ApiRequestOptions) =>
    api.post<{ status: string; email: string }>(
      '/auth/email/send-code',
      email ? { email } : undefined,
      options,
    ),
  verifyEmail: (code: string, newPassword: string, options?: ApiRequestOptions) =>
    api.post<{ status: string; user: AuthUser }>('/auth/email/verify', { code, newPassword }, options),
};

export interface MeProfile {
  id: string;
  role: Role;
  account: string;
  name: string;
  email: string;
  avatar: string;
  emailVerified: boolean;
  studentId?: string;
  classId?: string;
  school?: string;
  className?: string;
}

export const meApi = {
  get: (options?: ApiRequestOptions) => api.get<MeProfile>('/me', options),
  update: (
    data: { name?: string; email?: string; avatar?: string },
    options?: ApiRequestOptions,
  ) => api.put<MeProfile>('/me', data, options),
};

export interface ResetPasswordResult {
  status: string;
  revokedSessions: number;
  access_token?: string | null;
}

export const usersApi = {
  list: (options?: ApiRequestOptions) => api.get<User[]>('/users', options),
  create: (u: UserWriteInput) => api.post<User>('/users', u),
  update: (id: string, u: UserWriteInput) => api.put<User>(`/users/${id}`, u),
  remove: (id: string) => api.del<{ status: string }>(`/users/${id}`),
  resetPassword: async (id: string, newPassword: string) => {
    const result = await api.post<ResetPasswordResult>(`/users/${id}/reset-password`, { newPassword });
    if (result.access_token) setToken(result.access_token);
    return result;
  },
  batch: (records: UserWriteInput[]) =>
    api.post<BatchResult>('/users/batch', { records }),
};

export const classesApi = {
  list: (options?: ApiRequestOptions) => api.get<Class[]>('/classes', options),
  create: (c: { school: string; grade: string; major: string; logo?: string }) =>
    api.post<Class>('/classes', c),
  update: (id: string, c: { school: string; grade: string; major: string; logo?: string }) =>
    api.put<Class>(`/classes/${id}`, c),
  remove: (id: string) => api.del<{ status: string }>(`/classes/${id}`),
  listStudents: (classId: string, options?: ApiRequestOptions) =>
    api.get<Student[]>(`/classes/${classId}/students`, options),
  createStudent: (classId: string, s: StudentWriteInput) =>
    api.post<Student>(`/classes/${classId}/students`, s),
  batchStudents: (classId: string, records: StudentWriteInput[]) =>
    api.post<BatchResult>(`/classes/${classId}/students/batch`, { records }),
};

export const studentsApi = {
  listAll: (options?: ApiRequestOptions) => api.get<Student[]>('/students', options),
  update: (id: string, s: StudentWriteInput) => api.put<Student>(`/students/${id}`, s),
  remove: (id: string) => api.del<{ status: string }>(`/students/${id}`),
  resetPassword: (id: string, newPassword: string) =>
    api.post<ResetPasswordResult>(`/students/${id}/reset-password`, { newPassword }),
};

export const coursesApi = {
  list: (options?: ApiRequestOptions) => api.get<Course[]>('/courses', options),
  create: (c: { semester: string; name: string; classId: string }) =>
    api.post<Course>('/courses', c),
  update: (id: string, c: { semester: string; name: string; classId: string }) =>
    api.put<Course>(`/courses/${id}`, c),
  remove: (id: string) => api.del<{ status: string }>(`/courses/${id}`),
};

export interface AssignmentInput {
  title: string;
  content: string;
  courseId: string;
  allowedFileTypes: string[];
  maxFileSizeMB: number;
  deadline: string;
}

export const assignmentsApi = {
  list: (options?: ApiRequestOptions) => api.get<Assignment[]>('/assignments', options),
  create: (a: AssignmentInput) => api.post<Assignment>('/assignments', a),
  update: (id: string, a: AssignmentInput) => api.put<Assignment>(`/assignments/${id}`, a),
  remove: (id: string) => api.del<{ status: string }>(`/assignments/${id}`),
};

export interface RosterQuery {
  status?: 'all' | 'submitted' | 'missing';
  search?: string;
  page?: number;
  pageSize?: number;
}

export const overviewApi = {
  studentAssignments: async (options?: ApiRequestOptions) => {
    const data = await api.get<StudentLearningResponse>('/me/assignments', options);
    syncServerTime(data.serverNow);
    return data;
  },
  classSummary: async (options?: ApiRequestOptions) => {
    const data = await api.get<ClassSummaryResponse>('/classes/summary', options);
    syncServerTime(data.serverNow);
    return data;
  },
  assignmentSummary: async (options?: ApiRequestOptions) => {
    const data = await api.get<AssignmentSummaryResponse>('/assignments/summary', options);
    syncServerTime(data.serverNow);
    return data;
  },
  assignmentRoster: async (
    assignmentId: string,
    query: RosterQuery = {},
    options?: ApiRequestOptions,
  ) => {
    const params = new URLSearchParams();
    params.set('status', query.status || 'all');
    if (query.search?.trim()) params.set('search', query.search.trim());
    params.set('page', String(query.page || 1));
    params.set('pageSize', String(query.pageSize || 30));
    const data = await api.get<AssignmentRosterResponse>(
      `/assignments/${encodeURIComponent(assignmentId)}/roster?${params.toString()}`,
      options,
    );
    syncServerTime(data.serverNow);
    return data;
  },
};

export interface ArchiveListQuery {
  page?: number;
  pageSize?: number;
  q?: string;
  status?: ArchiveStatus | '';
}

/** 作业归档查询与下载凭据。路径与后端公开契约保持一致。 */
export const archivesApi = {
  assignment: (
    assignmentId: string,
    options?: ApiRequestOptions,
  ) => api.get<AssignmentArchiveResponse>(
    `/assignments/${encodeURIComponent(assignmentId)}/archive`,
    options,
  ),
  downloadToken: (archiveId: string, options?: ApiRequestOptions) =>
    api.post<{ url: string; expiresAt: string }>(
      `/archives/${encodeURIComponent(archiveId)}/download-token`,
      undefined,
      options,
    ),
};

/** 仅管理员可用的归档管理接口。 */
export const adminArchivesApi = {
  list: (query: ArchiveListQuery = {}, options?: ApiRequestOptions) => {
    const params = new URLSearchParams();
    params.set('page', String(Math.max(1, query.page || 1)));
    params.set('pageSize', String(Math.max(1, query.pageSize || 20)));
    params.set('q', query.q?.trim() || '');
    params.set('status', query.status || '');
    return api.get<AdminArchiveListResponse>(
      `/admin/archives?${params.toString()}`,
      options,
    );
  },
  retry: (archiveId: string, options?: ApiRequestOptions) =>
    api.post<unknown>(
      `/admin/archives/${encodeURIComponent(archiveId)}/retry`,
      undefined,
      options,
    ),
  remove: (archiveId: string, options?: ApiRequestOptions) =>
    api.del<unknown>(
      `/admin/archives/${encodeURIComponent(archiveId)}`,
      options,
    ),
  eligible: (options?: ApiRequestOptions) =>
    api.get<ArchiveEligibleResponse>('/admin/archives/eligible', options),
  backfill: (assignmentId: string, options?: ApiRequestOptions) =>
    api.post<unknown>(
      `/admin/assignments/${encodeURIComponent(assignmentId)}/archive`,
      undefined,
      options,
    ),
};

export interface SubmitAssignmentOptions {
  /** 一次回调携带阶段、字节、速度和剩余时间，避免多个事件互相覆盖。 */
  onProgress?: (progress: UploadProgress) => void;
  signal?: AbortSignal;
  operationId?: string;
}

interface ResumableChunkOptions extends ApiRequestOptions {
  onUploadProgress?: (loadedBytes: number, totalBytes: number) => void;
}

export interface ResumableFileSpec {
  clientId: string;
  name: string;
  size: number;
  lastModified: number;
  type: string;
  sha256: string;
}

export interface ResumableUploadedFile {
  fileId: string;
  clientId: string;
  position: number;
  name: string;
  size: number;
  lastModified: number;
  type: string;
  sha256: string;
  chunkSize: number;
  chunkCount: number;
  uploadedChunks: number[];
  missingChunks: number[];
  uploadedBytes: number;
  complete: boolean;
}

export interface ResumableUploadSession {
  uploadId: string;
  operationId: string;
  assignmentId: string;
  status: 'open' | 'committing' | 'completed' | 'cancelled' | 'expired' | 'stale';
  createdAt: string;
  updatedAt: string;
  expiresAt: string;
  serverNow: string;
  limits: {
    chunkSize: number;
    maxChunks: number;
    ttlSeconds: number;
  };
  files: ResumableUploadedFile[];
  uploadedBytes: number;
  totalBytes: number;
  receipt: Submission | null;
  verified?: boolean;
}

export interface ResumableChunkResult {
  duplicate: boolean;
  uploadId: string;
  fileId: string;
  chunkIndex: number;
  uploadedBytes: number;
  file: ResumableUploadedFile;
}

export type ResumableCompleteResult =
  | { status: 'completed'; submission: Submission }
  | { status: 'committing'; uploadId: string; message?: string };

export function newOperationId(): string {
  const cryptoApi = globalThis.crypto;
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') {
    return cryptoApi.randomUUID();
  }
  const random = Math.random().toString(36).slice(2);
  return `op-${Date.now().toString(36)}-${random}`;
}

export const resumableUploadsApi = {
  create: (
    input: { assignmentId: string; operationId: string; files: ResumableFileSpec[] },
    options?: ApiRequestOptions,
  ) => api.post<ResumableUploadSession>('/submissions/resumable', input, options),
  get: (uploadId: string, options?: ApiRequestOptions) =>
    api.get<ResumableUploadSession>(
      `/submissions/resumable/${encodeURIComponent(uploadId)}`,
      options,
    ),
  verify: (uploadId: string, options?: ApiRequestOptions) =>
    api.post<ResumableUploadSession>(
      `/submissions/resumable/${encodeURIComponent(uploadId)}/verify`,
      undefined,
      options,
    ),
  putChunk: (
    uploadId: string,
    fileId: string,
    chunkIndex: number,
    data: Blob,
    sha256: string,
    options?: ApiRequestOptions & {
      onUploadProgress?: (loadedBytes: number, totalBytes: number) => void;
    },
  ) => putResumableChunk(uploadId, fileId, chunkIndex, data, sha256, options),
  complete: (uploadId: string, comment: string, options?: ApiRequestOptions) =>
    api.post<ResumableCompleteResult>(
      `/submissions/resumable/${encodeURIComponent(uploadId)}/complete`,
      { comment },
      options,
    ),
  cancel: (uploadId: string, options?: ApiRequestOptions) =>
    api.del<{ uploadId: string; status: string }>(
      `/submissions/resumable/${encodeURIComponent(uploadId)}`,
      options,
    ),
};

export const submissionsApi = {
  list: (options?: ApiRequestOptions) => api.get<Submission[]>('/submissions', options),
  submit: (
    assignmentId: string,
    files: File[],
    comment: string,
    options?: SubmitAssignmentOptions,
  ) => uploadSubmission(assignmentId, files, comment, options),
  // 下载单个提交文件。storageId 为含 "/" 的分层对象键，必须经查询参数传递（编码后）。
  fileUrl: (submissionId: string, storageId: string) =>
    `${BASE}/submissions/${submissionId}/file?storageId=${encodeURIComponent(storageId)}`,
  createFileDownloadToken: (
    submissionId: string,
    storageId: string,
    options?: ApiRequestOptions,
  ) => api.post<{ url: string; expiresAt: string }>(
    `/submissions/${encodeURIComponent(submissionId)}/file/download-token`,
    { storageId },
    options,
  ),
  // 导出某课程全部提交（ZIP：文件 + 提交状态表）。返回 Blob 以便浏览器下载。
  exportCourse: (courseId: string) => downloadZip(`${BASE}/courses/${courseId}/submissions/export`),
  // 导出某作业全部提交（ZIP：文件 + 提交状态表）。
  exportAssignment: (assignmentId: string) =>
    downloadZip(`${BASE}/assignments/${assignmentId}/submissions/export`),
};

function uploadSubmission(
  assignmentId: string,
  files: File[],
  comment: string,
  options: SubmitAssignmentOptions = {},
): Promise<Submission> {
  return new Promise((resolve, reject) => {
    if (options.signal?.aborted) {
      reject(new ApiError(0, '提交已取消', 'REQUEST_ABORTED'));
      return;
    }

    const xhr = new XMLHttpRequest();
    const fd = new FormData();
    files.forEach(file => fd.append('files', file));
    fd.append('comment', comment);
    fd.append('operationId', options.operationId || newOperationId());

    let settled = false;
    let lastCallbackAt = 0;
    let latestProgress: UploadProgress | null = null;
    const rateSamples: TransferSample[] = [];
    const reportProgress = (next: UploadProgress) => {
      if (!options.onProgress) return;
      latestProgress = advanceUploadProgress(latestProgress, next);
      options.onProgress(latestProgress);
    };
    const cleanup = () => {
      options.signal?.removeEventListener('abort', handleAbort);
      xhr.upload.onprogress = null;
      xhr.upload.onload = null;
      xhr.onload = null;
      xhr.onerror = null;
      xhr.ontimeout = null;
      xhr.onabort = null;
    };
    const finish = (fn: () => void) => {
      if (settled) return;
      settled = true;
      cleanup();
      fn();
    };
    const handleAbort = () => {
      if (settled) return;
      xhr.abort();
      finish(() => reject(new ApiError(0, '提交已取消', 'REQUEST_ABORTED')));
    };

    xhr.open('POST', `${BASE}/assignments/${encodeURIComponent(assignmentId)}/submissions`);
    const headers = getAuthHeaders();
    Object.entries(headers).forEach(([name, value]) => xhr.setRequestHeader(name, value));

    xhr.upload.onprogress = event => {
      if (!options.onProgress || !event.lengthComputable || event.total <= 0) return;
      const nowMs = Date.now();
      // 浏览器可能高频触发 onprogress；限制重绘频率，但每次仍带完整阶段快照。
      if (nowMs - lastCallbackAt < 80 && event.loaded < event.total) return;
      lastCallbackAt = nowMs;
      rateSamples.push({ at: nowMs, sentBytes: event.loaded });
      reportProgress(quickUploadProgress(event.loaded, event.total, {
        nowMs,
        samples: rateSamples,
      }));
    };
    xhr.upload.onload = () => {
      if (settled || !options.onProgress) return;
      // 请求体发完不代表服务端已保存，收到本次响应前不得显示 100%。
      reportProgress(phaseUploadProgress('committing', fdTotalBytes(fd)));
    };
    xhr.onerror = () => finish(() => reject(
      new ApiError(0, '网络连接中断，请重试或在重新登录后核对提交回执', 'NETWORK_ERROR'),
    ));
    xhr.ontimeout = () => finish(() => reject(
      new ApiError(0, '上传超时，请重试或核对提交回执', 'NETWORK_ERROR'),
    ));
    xhr.onabort = () => finish(() => reject(new ApiError(0, '提交已取消', 'REQUEST_ABORTED')));
    xhr.onload = () => {
      const data = parseJson(xhr.responseText);
      if (xhr.status >= 200 && xhr.status < 300) {
        if (!data) {
          finish(() => reject(new ApiError(
            xhr.status,
            '服务器已响应，但回执无法识别，请刷新后核对提交结果',
            'INVALID_RESPONSE',
            xhr.responseText,
          )));
          return;
        }
        syncServerTime(xhr.getResponseHeader('Date'));
        reportProgress(phaseUploadProgress(
          'succeeded',
          Number(data.totalSize) || fdTotalBytes(fd),
        ));
        finish(() => resolve(data as Submission));
        return;
      }
      finish(() => reject(apiErrorFromData(
        xhr.status,
        data,
        '提交失败，请重试',
        xhr.responseText,
      )));
    };

    options.signal?.addEventListener('abort', handleAbort, { once: true });
    xhr.send(fd);
  });
}

function fdTotalBytes(formData: FormData): number {
  let total = 0;
  formData.forEach(value => {
    if (typeof value !== 'string') total += value.size;
  });
  return total;
}

function putResumableChunk(
  uploadId: string,
  fileId: string,
  chunkIndex: number,
  data: Blob,
  sha256: string,
  options: ResumableChunkOptions = {},
): Promise<ResumableChunkResult> {
  return new Promise((resolve, reject) => {
    if (options.signal?.aborted) {
      reject(new ApiError(0, '上传已暂停', 'REQUEST_ABORTED'));
      return;
    }

    const xhr = new XMLHttpRequest();
    let settled = false;
    const cleanup = () => {
      options.signal?.removeEventListener('abort', handleAbort);
      xhr.upload.onprogress = null;
      xhr.upload.onload = null;
      xhr.onload = null;
      xhr.onerror = null;
      xhr.ontimeout = null;
      xhr.onabort = null;
    };
    const finish = (fn: () => void) => {
      if (settled) return;
      settled = true;
      cleanup();
      fn();
    };
    const handleAbort = () => {
      if (settled) return;
      xhr.abort();
      finish(() => reject(new ApiError(0, '上传已暂停', 'REQUEST_ABORTED')));
    };

    xhr.open(
      'PUT',
      `${BASE}/submissions/resumable/${encodeURIComponent(uploadId)}/files/${encodeURIComponent(fileId)}/chunks/${chunkIndex}`,
    );
    const headers = getAuthHeaders();
    headers['Content-Type'] = 'application/octet-stream';
    headers['X-Chunk-SHA256'] = sha256;
    Object.entries(headers).forEach(([name, value]) => xhr.setRequestHeader(name, value));

    xhr.upload.onprogress = event => {
      if (settled || !event.lengthComputable) return;
      const total = event.total > 0 ? event.total : data.size;
      options.onUploadProgress?.(Math.min(total, Math.max(0, event.loaded)), total);
    };
    xhr.upload.onload = () => {
      if (settled) return;
      // 最后一片已经发出，但服务端尚未返回累计确认值。
      options.onUploadProgress?.(data.size, data.size);
    };
    xhr.onerror = () => finish(() => reject(
      new ApiError(0, '网络连接中断，已保存的分片不会丢失', 'NETWORK_ERROR'),
    ));
    xhr.ontimeout = () => finish(() => reject(
      new ApiError(0, '分片上传超时，已保存的分片不会丢失', 'NETWORK_ERROR'),
    ));
    xhr.onabort = () => finish(() => reject(new ApiError(0, '上传已暂停', 'REQUEST_ABORTED')));
    xhr.onload = () => {
      const text = xhr.responseText || '';
      const parsed = parseJson(text);
      if (xhr.status < 200 || xhr.status >= 300) {
        finish(() => reject(apiErrorFromData(xhr.status, parsed, '分片上传失败', text)));
        return;
      }
      if (!parsed) {
        finish(() => reject(new ApiError(
          xhr.status,
          '服务器返回了无法识别的分片结果',
          'INVALID_RESPONSE',
          text,
        )));
        return;
      }
      syncServerTime(xhr.getResponseHeader('Date'));
      finish(() => resolve(parsed as ResumableChunkResult));
    };

    options.signal?.addEventListener('abort', handleAbort, { once: true });
    xhr.send(data);
  });
}

// 通用：带鉴权头请求一个会返回文件流的端点，解析文件名并返回 Blob。
async function downloadZip(url: string): Promise<{ blob: Blob; filename: string }> {
  const headers = getAuthHeaders();
  let res: Response;
  try {
    res = await fetch(url, { headers });
  } catch {
    throw new ApiError(0, '网络连接失败，请稍后重试', 'NETWORK_ERROR');
  }
  if (!res.ok) {
    throw await apiErrorFromResponse(res, '导出失败');
  }
  let filename = '提交汇总.zip';
  const cd = res.headers.get('Content-Disposition') || '';
  const star = /filename\*=UTF-8''([^;]+)/i.exec(cd);
  const plain = /filename="?([^";]+)"?/i.exec(cd);
  if (star) filename = decodeURIComponent(star[1]);
  else if (plain) filename = plain[1];
  const blob = await res.blob();
  syncServerTime(res.headers.get('Date'));
  return { blob, filename };
}
