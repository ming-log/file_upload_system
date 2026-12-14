import { apiErrorFromResponse, getAuthHeaders } from '../../api';

const BASE = '/api';

export type ExportScopeType = 'assignment' | 'course';
export type ExportType = 'archive' | 'status';
export type ExportJobStatus =
  | 'queued'
  | 'retrying'
  | 'running'
  | 'succeeded'
  | 'partial'
  | 'failed'
  | 'cancelled'
  | 'expired';

export interface ExportMissingItem {
  assignment?: string;
  studentId?: string;
  file?: string;
  archivePath?: string;
  reason: string;
  expectedBytes?: number;
  actualBytes?: number;
}

export interface ExportJob {
  id: string;
  scopeType: ExportScopeType;
  scopeId: string;
  scopeName: string;
  exportType: ExportType;
  status: ExportJobStatus;
  progress: number;
  filesTotal: number;
  filesDone: number;
  missingCount: number;
  attempt: number;
  maxAttempts: number;
  createdAt: string;
  updatedAt: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  expiresAt?: string | null;
  errorCode?: string | null;
  errorMessage?: string | null;
  cancelRequested: boolean;
  downloadable: boolean;
  artifact?: {
    filename: string;
    bytes: number;
    mediaType: string;
  } | null;
  result: {
    generatedAt?: string;
    missingCount?: number;
    missing?: ExportMissingItem[];
  };
}

export interface ExportJobPage {
  items: ExportJob[];
  total: number;
  page: number;
  pageSize: number;
  pageCount: number;
}

export interface CreateExportJobInput {
  scopeType: ExportScopeType;
  scopeId: string;
  exportType: ExportType;
}

async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = getAuthHeaders();
  if (init.body !== undefined) headers['Content-Type'] = 'application/json';
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, { ...init, headers });
  } catch {
    throw new Error('网络连接失败，请稍后重试');
  }
  if (!response.ok) throw await apiErrorFromResponse(response, '导出任务请求失败');
  return await response.json() as T;
}

export const exportJobsApi = {
  list: (status?: ExportJobStatus, page = 1, pageSize = 50) => {
    const params = new URLSearchParams({
      page: String(page),
      pageSize: String(pageSize),
    });
    if (status) params.set('status', status);
    return requestJson<ExportJobPage>(`/export-jobs?${params.toString()}`);
  },
  create: (input: CreateExportJobInput) => requestJson<ExportJob>('/export-jobs', {
    method: 'POST',
    body: JSON.stringify(input),
  }),
  cancel: (jobId: string) => requestJson<ExportJob>(
    `/export-jobs/${encodeURIComponent(jobId)}/cancel`,
    { method: 'POST' },
  ),
  retry: (jobId: string) => requestJson<ExportJob>(
    `/export-jobs/${encodeURIComponent(jobId)}/retry`,
    { method: 'POST' },
  ),
  downloadToken: (jobId: string) => requestJson<{ url: string; expiresAt: string }>(
    `/export-jobs/${encodeURIComponent(jobId)}/download-token`,
    { method: 'POST' },
  ),
};

const STATUS_LABELS: Record<ExportJobStatus, string> = {
  queued: '排队中',
  retrying: '等待重试',
  running: '生成中',
  succeeded: '已完成',
  partial: '部分完成',
  failed: '失败',
  cancelled: '已取消',
  expired: '已过期',
};

export function exportStatusLabel(status: ExportJobStatus): string {
  return STATUS_LABELS[status] || status;
}

export function isActiveExportJob(job: ExportJob): boolean {
  return job.status === 'queued' || job.status === 'retrying' || job.status === 'running';
}

export function canCancelExportJob(job: ExportJob): boolean {
  return isActiveExportJob(job) && !job.cancelRequested;
}

export function canRetryExportJob(job: ExportJob): boolean {
  return job.status === 'failed'
    || job.status === 'cancelled'
    || job.status === 'expired'
    || job.status === 'partial';
}

export function canDownloadExportJob(job: ExportJob): boolean {
  return job.downloadable && (job.status === 'succeeded' || job.status === 'partial');
}

export function formatExportProgress(job: ExportJob): string {
  if (job.filesTotal > 0) return `${job.filesDone}/${job.filesTotal} 个文件`;
  if (job.status === 'queued') return '等待执行';
  if (job.status === 'retrying') return '等待自动重试';
  if (job.status === 'running') return `${Math.max(0, Math.min(99, job.progress))}%`;
  return job.status === 'succeeded' || job.status === 'partial' ? '状态表已生成' : '无附件步骤';
}

export function safeExportDownloadUrl(url: string, origin: string): string | null {
  try {
    const parsed = new URL(url, origin);
    if (parsed.origin !== origin) return null;
    if (!parsed.pathname.startsWith('/api/export-jobs/downloads/')) return null;
    return `${parsed.pathname}${parsed.search}`;
  } catch {
    return null;
  }
}

/** 通过同源一次性 URL 交给浏览器下载，不把导出包读入前端内存。 */
export function startExportDownload(url: string): void {
  const safeUrl = safeExportDownloadUrl(url, window.location.origin);
  if (!safeUrl) throw new Error('下载地址无效，请重新生成任务下载凭据');
  const anchor = document.createElement('a');
  anchor.href = safeUrl;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}
