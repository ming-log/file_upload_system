import { useCallback, useEffect, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  Download,
  FileArchive,
  FileSpreadsheet,
  Loader2,
  RefreshCw,
  RotateCcw,
  X,
  XCircle,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import { formatDateTime } from '../../datetime';
import { LiveStatusDot } from '../ui/motion-primitives';
import {
  ExportJob,
  ExportScopeType,
  ExportType,
  canCancelExportJob,
  canDownloadExportJob,
  canRetryExportJob,
  exportJobsApi,
  exportStatusLabel,
  formatExportProgress,
  isActiveExportJob,
  startExportDownload,
} from './exportJobs';

interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  scopeType: ExportScopeType;
  scopeId: string;
  scopeName: string;
}

function statusDotClass(job: ExportJob): string {
  if (job.status === 'succeeded') return 'bg-[#34C724]';
  if (job.status === 'partial') return 'bg-[#FF8800]';
  if (job.status === 'failed') return 'bg-[#F54A45]';
  if (job.status === 'cancelled' || job.status === 'expired') return 'bg-[#8F959E]';
  return 'bg-[#3370FF]';
}

function statusTextClass(job: ExportJob): string {
  if (job.status === 'succeeded') return 'text-[#1E7E34]';
  if (job.status === 'partial') return 'text-[#B25E09]';
  if (job.status === 'failed') return 'text-[#C92A2A]';
  return 'text-[#646A73]';
}

export function ExportJobsDialog({ open, onOpenChange, scopeType, scopeId, scopeName }: Props) {
  const [jobs, setJobs] = useState<ExportJob[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [creating, setCreating] = useState<ExportType | null>(null);
  const [actingId, setActingId] = useState<string | null>(null);

  const refresh = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const page = await exportJobsApi.list(undefined, 1, 50);
      setJobs(page.items);
      setError('');
    } catch (refreshError) {
      if (!silent) {
        setError(refreshError instanceof Error ? refreshError.message : '导出历史加载失败，请重试');
      }
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    setError('');
    setNotice('');
    void refresh();
  }, [open, refresh]);

  const hasActive = jobs.some(isActiveExportJob);
  useEffect(() => {
    if (!open || !hasActive) return;
    const timer = window.setInterval(() => { void refresh(true); }, 1500);
    return () => window.clearInterval(timer);
  }, [hasActive, open, refresh]);

  const createJob = async (exportType: ExportType) => {
    if (creating) return;
    setCreating(exportType);
    setError('');
    setNotice('');
    try {
      const job = await exportJobsApi.create({ scopeType, scopeId, exportType });
      setNotice(exportType === 'status'
        ? `已创建“${scopeName}”状态表任务，可关闭窗口稍后回来查看。`
        : `已创建“${scopeName}”全部附件任务，可关闭窗口稍后回来查看。`);
      setJobs(current => [job, ...current.filter(item => item.id !== job.id)]);
    } catch (createError) {
      setError(createError instanceof Error ? createError.message : '创建导出任务失败，请重试');
    } finally {
      setCreating(null);
      void refresh(true);
    }
  };

  const cancelJob = async (job: ExportJob) => {
    setActingId(job.id);
    setError('');
    try {
      const updated = await exportJobsApi.cancel(job.id);
      setJobs(current => current.map(item => item.id === job.id ? updated : item));
      setNotice('已取消导出任务。');
    } catch (actionError) {
      setError(actionError instanceof Error ? actionError.message : '取消任务失败，请重试');
    } finally {
      setActingId(null);
    }
  };

  const retryJob = async (job: ExportJob) => {
    setActingId(job.id);
    setError('');
    try {
      const updated = await exportJobsApi.retry(job.id);
      setJobs(current => current.map(item => item.id === job.id ? updated : item));
      setNotice('任务已重新排队，将由服务器后台重新生成。');
    } catch (actionError) {
      setError(actionError instanceof Error ? actionError.message : '重试任务失败，请稍后再试');
    } finally {
      setActingId(null);
      void refresh(true);
    }
  };

  const downloadJob = async (job: ExportJob) => {
    setActingId(job.id);
    setError('');
    try {
      const token = await exportJobsApi.downloadToken(job.id);
      startExportDownload(token.url);
      setNotice('下载已开始。下载凭据只能使用一次，失效后请重新生成。');
    } catch (downloadError) {
      setError(downloadError instanceof Error ? downloadError.message : '下载失败，请重试');
    } finally {
      setActingId(null);
    }
  };

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/40" />
        <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 flex max-h-[92svh] w-[calc(100vw-1rem)] max-w-3xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden sm:w-[calc(100vw-2rem)]">
          <div className="border-b border-[#EFF0F1] bg-white p-4 sm:p-5">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <Dialog.Title className="flex items-center gap-2 text-lg font-semibold text-[#1F2329]">
                  <FileArchive className="h-5 w-5 text-[#3370FF]" aria-hidden="true" />
                  异步导出
                </Dialog.Title>
                <Dialog.Description className="mt-1 truncate text-sm text-[#646A73]" title={scopeName}>
                  “{scopeName}”可生成全部附件 ZIP，或只生成提交状态表 CSV。
                </Dialog.Description>
              </div>
              <Dialog.Close className="flex h-10 w-10 shrink-0 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]" aria-label="关闭导出任务窗口">
                <X className="h-5 w-5" aria-hidden="true" />
              </Dialog.Close>
            </div>
            <div className="mt-4 grid gap-2 sm:grid-cols-2">
              <button
                type="button"
                onClick={() => void createJob('archive')}
                disabled={!!creating}
                className="flat-btn-primary gap-2 px-3"
              >
                {creating === 'archive' ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <FileArchive className="h-4 w-4" aria-hidden="true" />}
                生成全部附件 ZIP
              </button>
              <button
                type="button"
                onClick={() => void createJob('status')}
                disabled={!!creating}
                className="flat-btn-secondary gap-2 px-3"
              >
                {creating === 'status' ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <FileSpreadsheet className="h-4 w-4" aria-hidden="true" />}
                仅生成状态表 CSV
              </button>
            </div>
            <p className="mt-2 text-xs text-[#646A73]">任务保存在服务器数据库中；关闭窗口、刷新页面或重启服务后可回来恢复历史。</p>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto bg-[#FAFBFC] p-3 sm:p-4">
            {notice && (
              <div role="status" aria-live="polite" className="flat-notice-enter mb-3 rounded-md border border-[#E8F0FF] bg-[#F5F8FF] px-3 py-2 text-sm text-[#245BDB]">
                {notice}
              </div>
            )}
            {error && (
              <div role="alert" className="mb-3 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />{error}
              </div>
            )}

            <div className="mb-3 flex items-center justify-between gap-2">
              <p className="text-sm font-medium text-[#1F2329]">我的导出历史</p>
              <button
                type="button"
                onClick={() => void refresh()}
                disabled={loading}
                className="inline-flex min-h-10 items-center gap-1.5 rounded-md px-2 text-sm text-[#3370FF] hover:bg-[#E8F0FF] disabled:opacity-50"
              >
                <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} aria-hidden="true" />刷新
              </button>
            </div>

            {loading && jobs.length === 0 ? (
              <div role="status" className="flex min-h-44 items-center justify-center gap-2 rounded-lg border border-[#DEE0E3] bg-white text-sm text-[#646A73]">
                <Loader2 className="h-5 w-5 animate-spin text-[#3370FF]" aria-hidden="true" />正在恢复导出历史…
              </div>
            ) : jobs.length === 0 ? (
              <div className="rounded-lg border border-dashed border-[#DEE0E3] bg-white px-4 py-10 text-center">
                <FileArchive className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" aria-hidden="true" />
                <p className="text-sm text-[#646A73]">还没有导出任务；没有学生提交时也可先生成状态表。</p>
              </div>
            ) : (
              <div className="space-y-3">
                {jobs.map(job => {
                  const missing = job.result?.missing || [];
                  const busy = actingId === job.id;
                  return (
                    <article key={job.id} className="rounded-lg border border-[#DEE0E3] bg-white p-4">
                      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <h3 className="break-words text-sm font-medium text-[#1F2329]">{job.scopeName}</h3>
                            <span className={`inline-flex items-center gap-1.5 text-xs ${statusTextClass(job)}`}>
                              <LiveStatusDot colorClass={statusDotClass(job)} pulse={isActiveExportJob(job)} />
                              {job.cancelRequested && job.status === 'running' ? '取消中' : exportStatusLabel(job.status)}
                            </span>
                            <span className="text-xs text-[#8F959E]">{job.exportType === 'status' ? '仅状态表' : '附件 ZIP'}</span>
                          </div>
                          <p className="mt-1 text-xs text-[#8F959E]">
                            创建于 {formatDateTime(job.createdAt)}
                            {job.finishedAt ? ` · 完成于 ${formatDateTime(job.finishedAt)}` : ''}
                            {job.expiresAt ? ` · 文件保留至 ${formatDateTime(job.expiresAt)}` : ''}
                          </p>
                        </div>
                        <button
                          type="button"
                          onClick={() => void downloadJob(job)}
                          disabled={!canDownloadExportJob(job) || busy}
                          className="inline-flex min-h-10 shrink-0 items-center justify-center gap-1.5 rounded-md bg-[#3370FF] px-3 py-2 text-sm font-medium text-white hover:bg-[#245BDB] disabled:cursor-not-allowed disabled:opacity-45"
                        >
                          {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <Download className="h-4 w-4" aria-hidden="true" />}
                          下载
                        </button>
                      </div>

                      <div className="mt-3">
                        <div className="flex items-center justify-between gap-2 text-xs text-[#646A73]">
                          <span>{formatExportProgress(job)}</span>
                          {job.missingCount > 0 && <span className="text-[#B25E09]">缺件 {job.missingCount} 个</span>}
                          {job.attempt > 0 && <span>尝试 {job.attempt}/{job.maxAttempts}</span>}
                        </div>
                        <div className="mt-1 h-2 overflow-hidden rounded-full bg-[#EFF0F1]" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={job.progress}>
                          <div className={`h-full rounded-full transition-[width,background-color] duration-300 ease-out ${job.status === 'partial' || job.status === 'failed' ? 'bg-[#FF8800]' : 'bg-[#3370FF]'}`} style={{ width: `${Math.max(0, Math.min(100, job.progress))}%` }} />
                        </div>
                      </div>

                      {job.errorMessage && (
                        <div className="mt-3 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                          <XCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                          <span>{job.errorMessage}{job.status === 'retrying' ? ' 系统将自动重试。' : ''}</span>
                        </div>
                      )}

                      {missing.length > 0 && (
                        <details className="mt-3 rounded-md border border-[#FFE2C2] bg-[#FFF7ED]">
                          <summary className="cursor-pointer px-3 py-2 text-sm font-medium text-[#B25E09]">
                            查看缺件清单（{job.missingCount}）
                          </summary>
                          <ul className="max-h-48 space-y-1 overflow-y-auto border-t border-[#FFE2C2] px-3 py-2 text-xs text-[#B25E09]">
                            {missing.map((item, index) => (
                              <li key={`${item.assignment || ''}:${item.studentId || ''}:${item.file || ''}:${index}`} className="break-words">
                                <span className="font-medium">{item.assignment ? `${item.assignment} · ` : ''}{item.studentId || '未知学生'} · {item.file || '未知文件'}</span>
                                <span>：{item.reason}</span>
                              </li>
                            ))}
                          </ul>
                        </details>
                      )}

                      <div className="mt-3 flex flex-wrap justify-end gap-2">
                        {canRetryExportJob(job) && (
                          <button
                            type="button"
                            onClick={() => void retryJob(job)}
                            disabled={busy}
                            className="flat-btn-secondary min-h-10 gap-1.5 px-3"
                          >
                            <RotateCcw className="h-4 w-4" aria-hidden="true" />重新生成
                          </button>
                        )}
                        {canCancelExportJob(job) && (
                          <button
                            type="button"
                            onClick={() => void cancelJob(job)}
                            disabled={busy}
                            className="flat-btn-danger min-h-10 gap-1.5 px-3"
                          >
                            <X className="h-4 w-4" aria-hidden="true" />取消任务
                          </button>
                        )}
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </div>

          <div className="flex items-center justify-between gap-3 border-t border-[#EFF0F1] bg-white px-4 py-3 text-xs text-[#8F959E]">
            <span className="inline-flex items-center gap-1"><CheckCircle2 className="h-4 w-4 text-[#34C724]" aria-hidden="true" />下载地址短时有效且仅可使用一次</span>
            <span>历史仅显示当前账号任务</span>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
