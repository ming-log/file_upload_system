import { useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  Archive,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock3,
  Download,
  FileArchive,
  History,
  LoaderCircle,
  Mail,
  RefreshCw,
  RotateCw,
  Search,
  ShieldAlert,
  Trash2,
  X,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import {
  adminArchivesApi,
  archivesApi,
  isAuthExpiredError,
  type ArchiveListQuery,
} from '../../api';
import {
  SERVER_TIME_SYNCED_EVENT,
  formatDateTimeToMinute,
  getCurrentTimeMs,
} from '../../datetime';
import {
  ARCHIVE_DOWNLOAD_FAILURE_MESSAGE,
  ARCHIVE_DOWNLOAD_STARTED_MESSAGE,
  startArchiveDownload,
} from '../../nativeDownload';
import type {
  ArchiveEligibleAssignment,
  ArchiveStatus,
  AssignmentArchive,
} from '../../types';
import {
  ARCHIVE_STATUS_OPTIONS,
  archiveCleanupLabel,
  archiveEmailStatus,
  archiveStatusLabel,
  canDownloadArchive,
  canPermanentlyDeleteArchive,
  canRetryArchive,
  clampArchiveProgress,
  formatArchiveBytes,
  isArchiveChanging,
  isTeacherReminderDue,
} from '../archive/archive';

const PAGE_SIZE = 20;
type Notice = { type: 'success' | 'error'; text: string };

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function useArchiveClock() {
  const [nowMs, setNowMs] = useState(() => getCurrentTimeMs());
  useEffect(() => {
    const refresh = () => setNowMs(getCurrentTimeMs());
    const timer = window.setInterval(refresh, 30_000);
    window.addEventListener('focus', refresh);
    window.addEventListener(SERVER_TIME_SYNCED_EVENT, refresh);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', refresh);
      window.removeEventListener(SERVER_TIME_SYNCED_EVENT, refresh);
    };
  }, []);
  return nowMs;
}

function StatusBadge({ archive }: { archive: AssignmentArchive }) {
  const color =
    archive.status === 'ready' ? 'bg-[#34C724]' :
    archive.status === 'failed' ? 'bg-[#F54A45]' :
    archive.status === 'deleting' || archive.status === 'deleted' ? 'bg-[#8F959E]' :
    'bg-[#3370FF]';
  return (
    <div>
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-xs font-medium text-[#1F2329]">
        <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${color}`} aria-hidden="true" />
        {archiveStatusLabel(archive.status)}
      </span>
      {(archive.status === 'queued' || archive.status === 'running') && (
        <div className="mt-1.5 flex items-center gap-2">
          <div className="h-1.5 w-20 overflow-hidden rounded-full bg-[#E8F0FF]" aria-hidden="true">
            <div className="h-full bg-[#3370FF]" style={{ width: `${clampArchiveProgress(archive.progress)}%` }} />
          </div>
          <span className="text-xs tabular-nums text-[#646A73]">{clampArchiveProgress(archive.progress)}%</span>
        </div>
      )}
    </div>
  );
}

function ArchiveFacts({ archive }: { archive: AssignmentArchive }) {
  return (
    <div className="space-y-1 text-xs leading-5 text-[#646A73]">
      <p>ZIP <span className="tabular-nums text-[#1F2329]">{formatArchiveBytes(archive.archiveSize)}</span></p>
      <p>原件 <span className="tabular-nums">{formatArchiveBytes(archive.originalSize)}</span> · {archive.fileCount} 个文件</p>
    </div>
  );
}

function Timeline({ archive }: { archive: AssignmentArchive }) {
  return (
    <div className="space-y-1 text-xs leading-5 text-[#646A73]">
      <p><span className="text-[#8F959E]">归档：</span>{formatDateTimeToMinute(archive.archivedAt)}</p>
      <p><span className="text-[#8F959E]">教师到期：</span>{formatDateTimeToMinute(archive.teacherExpiresAt)}</p>
    </div>
  );
}

function CleanupFacts({ archive }: { archive: AssignmentArchive }) {
  const failed = archive.cleanupStatus.toLowerCase().includes('fail') || archive.status === 'failed';
  return (
    <div className="space-y-1 text-xs leading-5">
      <p className={failed ? 'font-medium text-[#C92A2A]' : 'text-[#646A73]'}>
        清理：{archiveCleanupLabel(archive.cleanupStatus)}
      </p>
      {archive.errorMessage && (
        <p className="max-w-[240px] break-words text-[#C92A2A]" title={archive.errorMessage}>
          {archive.errorMessage}
        </p>
      )}
    </div>
  );
}

function ReminderFacts({ archive, nowMs }: { archive: AssignmentArchive; nowMs: number }) {
  const reminderDue = isTeacherReminderDue(archive, nowMs);
  return (
    <div className="space-y-1 text-xs leading-5 text-[#646A73]">
      <p className={`inline-flex items-center gap-1 ${reminderDue ? 'font-medium text-[#B25E09]' : ''}`}>
        <Mail className="h-3.5 w-3.5 text-[#8F959E]" aria-hidden="true" />
        {reminderDue ? '最后 24 小时，提醒待发送' : archiveEmailStatus(archive)}
      </p>
      <p className="text-[#8F959E]">{formatDateTimeToMinute(archive.reminderSentAt)}</p>
    </div>
  );
}

export function ArchivesPage() {
  const nowMs = useArchiveClock();
  const [search, setSearch] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState<ArchiveStatus | ''>('');
  const [page, setPage] = useState(1);
  const [items, setItems] = useState<AssignmentArchive[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState('');
  const [refreshNonce, setRefreshNonce] = useState(0);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [downloadingIds, setDownloadingIds] = useState<ReadonlySet<string>>(() => new Set());
  const [retryingIds, setRetryingIds] = useState<ReadonlySet<string>>(() => new Set());

  const [backfillOpen, setBackfillOpen] = useState(false);
  const [eligible, setEligible] = useState<ArchiveEligibleAssignment[] | null>(null);
  const [eligibleLoading, setEligibleLoading] = useState(false);
  const [eligibleError, setEligibleError] = useState('');
  const [eligibleNonce, setEligibleNonce] = useState(0);
  const [backfillingIds, setBackfillingIds] = useState<ReadonlySet<string>>(() => new Set());

  const [deleteTarget, setDeleteTarget] = useState<AssignmentArchive | null>(null);
  const [deleteStage, setDeleteStage] = useState<'warning' | 'final'>('warning');
  const [deleteAcknowledged, setDeleteAcknowledged] = useState(false);
  const [deleteError, setDeleteError] = useState('');
  const [deleting, setDeleting] = useState(false);

  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const activeOnPage = useMemo(
    () => items.filter(item => isArchiveChanging(item)).length,
    [items],
  );

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedSearch(search.trim());
      setPage(1);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [search]);

  useEffect(() => {
    setPage(1);
  }, [statusFilter]);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    setListError('');
    const query: ArchiveListQuery = {
      page,
      pageSize: PAGE_SIZE,
      q: debouncedSearch,
      status: statusFilter,
    };
    adminArchivesApi.list(query, { signal: controller.signal })
      .then(data => {
        if (!active || controller.signal.aborted) return;
        if (!data || !Array.isArray(data.items) || typeof data.total !== 'number') {
          throw new Error('服务器未返回可识别的归档列表');
        }
        setItems(data.items);
        setTotal(Math.max(0, data.total));
      })
      .catch(error => {
        if (!active || controller.signal.aborted) return;
        if (isAuthExpiredError(error)) return;
        setListError(errorMessage(error, '归档列表加载失败，请稍后重试'));
      })
      .finally(() => {
        if (active && !controller.signal.aborted) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [debouncedSearch, page, refreshNonce, statusFilter]);

  useEffect(() => {
    if (page > pageCount && page > 1) {
      setPage(pageCount);
    }
  }, [page, pageCount]);

  useEffect(() => {
    if (activeOnPage === 0) return;
    const timer = window.setTimeout(() => setRefreshNonce(value => value + 1), 4_000);
    return () => window.clearTimeout(timer);
  }, [activeOnPage, items]);

  useEffect(() => {
    if (!backfillOpen) return;
    const controller = new AbortController();
    let active = true;
    setEligibleLoading(true);
    setEligibleError('');
    adminArchivesApi.eligible({ signal: controller.signal })
      .then(data => {
        if (!active || controller.signal.aborted) return;
        if (!data || !Array.isArray(data.items)) {
          throw new Error('服务器未返回可识别的补归档预览');
        }
        setEligible(data.items);
      })
      .catch(error => {
        if (!active || controller.signal.aborted) return;
        if (isAuthExpiredError(error)) return;
        setEligibleError(errorMessage(error, '历史可补归档作业加载失败，请稍后重试'));
      })
      .finally(() => {
        if (active && !controller.signal.aborted) setEligibleLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [backfillOpen, eligibleNonce]);

  const refresh = () => setRefreshNonce(value => value + 1);

  const downloadArchive = async (archive: AssignmentArchive) => {
    if (downloadingIds.has(archive.id)) return;
    if (!canDownloadArchive(archive, 'admin', getCurrentTimeMs())) {
      setNotice({ type: 'error', text: '当前归档不可下载，请刷新列表确认最新状态。' });
      return;
    }
    setDownloadingIds(current => new Set(current).add(archive.id));
    setNotice(null);
    try {
      const token = await archivesApi.downloadToken(archive.id);
      startArchiveDownload(token.url, {
        onError: () => setNotice({ type: 'error', text: ARCHIVE_DOWNLOAD_FAILURE_MESSAGE }),
      });
      setNotice({ type: 'success', text: ARCHIVE_DOWNLOAD_STARTED_MESSAGE });
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setNotice({ type: 'error', text: errorMessage(error, '归档下载失败，请稍后重试') });
    } finally {
      setDownloadingIds(current => {
        const next = new Set(current);
        next.delete(archive.id);
        return next;
      });
    }
  };

  const retryArchive = async (archive: AssignmentArchive) => {
    if (retryingIds.has(archive.id)) return;
    setRetryingIds(current => new Set(current).add(archive.id));
    setNotice(null);
    try {
      await adminArchivesApi.retry(archive.id);
      setNotice({ type: 'success', text: `已提交“${archive.assignmentTitle}”的重试任务，列表状态即将刷新。` });
      refresh();
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setNotice({ type: 'error', text: errorMessage(error, '重试失败，请稍后重试') });
    } finally {
      setRetryingIds(current => {
        const next = new Set(current);
        next.delete(archive.id);
        return next;
      });
    }
  };

  const openDelete = (archive: AssignmentArchive) => {
    if (!canPermanentlyDeleteArchive(archive)) return;
    setDeleteTarget(archive);
    setDeleteStage('warning');
    setDeleteAcknowledged(false);
    setDeleteError('');
  };

  const closeDelete = () => {
    if (deleting) return;
    setDeleteTarget(null);
    setDeleteStage('warning');
    setDeleteAcknowledged(false);
    setDeleteError('');
  };

  const confirmDelete = async () => {
    if (!deleteTarget || deleting || deleteStage !== 'final') return;
    setDeleting(true);
    setDeleteError('');
    try {
      await adminArchivesApi.remove(deleteTarget.id);
      setNotice({ type: 'success', text: '已进入彻底删除流程，在途下载结束后继续清理；完成前请保持关注。' });
      setDeleteTarget(null);
      setDeleteStage('warning');
      setDeleteAcknowledged(false);
      setDeleteError('');
      refresh();
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setDeleteError(errorMessage(error, '彻底删除失败，归档仍保留，请稍后重试'));
    } finally {
      setDeleting(false);
    }
  };

  const backfill = async (assignment: ArchiveEligibleAssignment) => {
    if (backfillingIds.has(assignment.assignmentId)) return;
    setBackfillingIds(current => new Set(current).add(assignment.assignmentId));
    setEligibleError('');
    try {
      await adminArchivesApi.backfill(assignment.assignmentId);
      setEligible(current => current?.filter(item => item.assignmentId !== assignment.assignmentId) || []);
      setNotice({ type: 'success', text: `已将“${assignment.assignmentTitle}”加入补归档队列。` });
      refresh();
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setEligibleError(errorMessage(error, '补归档失败，该作业仍保留在预览列表中'));
    } finally {
      setBackfillingIds(current => {
        const next = new Set(current);
        next.delete(assignment.assignmentId);
        return next;
      });
    }
  };

  const openBackfill = () => {
    setEligible(null);
    setEligibleError('');
    setBackfillOpen(true);
  };

  return (
    <div className="mx-auto max-w-7xl p-4 sm:p-6">
      <div className="mb-5 flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-[#1F2329]">归档管理</h1>
          <p className="mt-1 text-sm text-[#646A73]">查询正式归档、下载、重试失败任务并确认彻底删除</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button type="button" onClick={refresh} disabled={loading} className="flat-btn-secondary gap-1.5 px-3">
            <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} aria-hidden="true" />刷新
          </button>
          <button type="button" onClick={openBackfill} className="flat-btn-primary gap-1.5 px-3">
            <History className="h-4 w-4" aria-hidden="true" />历史补归档
          </button>
        </div>
      </div>

      {notice && (
        <div
          role={notice.type === 'error' ? 'alert' : 'status'}
          aria-live="polite"
          className={`flat-notice-enter mb-4 flex items-start justify-between gap-3 rounded-md border px-4 py-3 text-sm ${
            notice.type === 'error'
              ? 'border-[#F8C4C2] bg-[#FFF2F1] text-[#C92A2A]'
              : 'border-[#E8F0FF] bg-[#F5F8FF] text-[#245BDB]'
          }`}
        >
          <span>{notice.text}</span>
          <button type="button" onClick={() => setNotice(null)} className="rounded p-1 hover:bg-white/70" aria-label="关闭提示">
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      )}

      <div className="mb-4 rounded-lg border border-[#DEE0E3] bg-white p-3 sm:p-4">
        <div className="flex flex-col gap-3 md:flex-row md:items-center">
          <div className="relative min-w-0 flex-1">
            <label htmlFor="archive-search" className="sr-only">搜索课程、教师或作业</label>
            <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
            <input
              id="archive-search"
              type="search"
              value={search}
              onChange={event => setSearch(event.target.value)}
              placeholder="搜索课程、教师或作业…"
              className="flat-input py-2 pl-9 pr-3"
            />
          </div>
          <div>
            <label htmlFor="archive-status-filter" className="sr-only">按归档状态筛选</label>
            <select
              id="archive-status-filter"
              value={statusFilter}
              onChange={event => setStatusFilter(event.target.value as ArchiveStatus | '')}
              className="flat-select md:w-44"
            >
              <option value="">全部状态</option>
              {ARCHIVE_STATUS_OPTIONS.map(option => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </select>
          </div>
          <p className="text-xs text-[#646A73] md:ml-auto" aria-live="polite">
            共 <strong className="font-medium tabular-nums text-[#1F2329]">{total}</strong> 条
            {activeOnPage > 0 && ` · 本页 ${activeOnPage} 条处理中`}
          </p>
        </div>
      </div>

      {listError && (
        <div role="alert" className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-4 py-3 text-sm text-[#C92A2A]">
          <span className="flex items-center gap-2"><AlertCircle className="h-4 w-4" aria-hidden="true" />{listError}</span>
          <button type="button" onClick={refresh} className="flat-btn-secondary min-h-9 px-3">重新读取</button>
        </div>
      )}

      <div className="overflow-hidden rounded-lg border border-[#DEE0E3] bg-white">
        <div className="hidden overflow-x-auto lg:block">
          <table className="flat-table w-full min-w-[1040px] table-fixed">
            <thead>
              <tr className="border-b border-[#EFF0F1] bg-[#FAFBFC]">
                <th className="w-[23%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">作业 / 课程 / 教师</th>
                <th className="w-[12%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">状态</th>
                <th className="w-[13%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">大小 / 文件数</th>
                <th className="w-[17%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">时间</th>
                <th className="w-[14%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">清理 / 失败</th>
                <th className="w-[12%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">邮件提醒</th>
                <th className="px-4 py-3 text-right text-xs font-medium tracking-wide text-[#8F959E]">操作</th>
              </tr>
            </thead>
            <tbody>
              {loading && items.length === 0 ? (
                <tr><td colSpan={7} className="py-14 text-center text-sm text-[#646A73]"><LoaderCircle className="mx-auto mb-2 h-6 w-6 animate-spin text-[#3370FF]" />正在读取归档列表…</td></tr>
              ) : items.length === 0 ? (
                <tr><td colSpan={7} className="py-14 text-center"><FileArchive className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" /><p className="text-sm text-[#646A73]">没有匹配的归档记录</p></td></tr>
              ) : items.map(archive => {
                const busy = downloadingIds.has(archive.id) || retryingIds.has(archive.id);
                const downloadable = canDownloadArchive(archive, 'admin', nowMs);
                const retryable = canRetryArchive(archive);
                const deletable = canPermanentlyDeleteArchive(archive);
                return (
                  <tr key={archive.id} className="border-b border-[#EFF0F1] align-top transition-colors hover:bg-[#FAFBFC]">
                    <td className="px-4 py-3">
                      <p className="break-words text-sm font-medium text-[#1F2329]">{archive.assignmentTitle}</p>
                      <p className="mt-1 text-xs text-[#646A73]">{archive.courseName}</p>
                      <p className="mt-0.5 text-xs text-[#8F959E]">教师：{archive.teacherName}</p>
                    </td>
                    <td className="px-4 py-3"><StatusBadge archive={archive} /></td>
                    <td className="px-4 py-3"><ArchiveFacts archive={archive} /></td>
                    <td className="px-4 py-3"><Timeline archive={archive} /></td>
                    <td className="px-4 py-3"><CleanupFacts archive={archive} /></td>
                    <td className="px-4 py-3"><ReminderFacts archive={archive} nowMs={nowMs} /></td>
                    <td className="px-4 py-3">
                      <div className="flex items-center justify-end gap-1">
                        <button
                          type="button"
                          onClick={() => void downloadArchive(archive)}
                          disabled={!downloadable || busy}
                          className="flex h-10 w-10 items-center justify-center rounded-md text-[#3370FF] hover:bg-[#E8F0FF] disabled:cursor-not-allowed disabled:text-[#C9CDD4]"
                          title={downloadable ? '下载归档 ZIP' : '当前不可下载'}
                          aria-label={`下载 ${archive.assignmentTitle} 的归档 ZIP`}
                        >
                          {downloadingIds.has(archive.id) ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}
                        </button>
                        {retryable && (
                          <button
                            type="button"
                            onClick={() => void retryArchive(archive)}
                            disabled={busy}
                            className="flex h-10 w-10 items-center justify-center rounded-md text-[#B25E09] hover:bg-[#FFF7ED] disabled:cursor-not-allowed disabled:opacity-50"
                            title="重试失败阶段"
                            aria-label={`重试 ${archive.assignmentTitle} 的归档失败任务`}
                          >
                            {retryingIds.has(archive.id) ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <RotateCw className="h-4 w-4" />}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => openDelete(archive)}
                          disabled={!deletable || busy}
                          className="flex h-10 w-10 items-center justify-center rounded-md text-[#C92A2A] hover:bg-[#FFF2F1] disabled:cursor-not-allowed disabled:text-[#C9CDD4]"
                          title={deletable ? '彻底删除归档' : '当前状态不能彻底删除'}
                          aria-label={`彻底删除 ${archive.assignmentTitle} 的归档`}
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        <div className="divide-y divide-[#EFF0F1] lg:hidden">
          {loading && items.length === 0 ? (
            <div className="flex min-h-44 items-center justify-center gap-2 text-sm text-[#646A73]"><LoaderCircle className="h-5 w-5 animate-spin text-[#3370FF]" />正在读取归档列表…</div>
          ) : items.length === 0 ? (
            <div className="py-14 text-center"><FileArchive className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" /><p className="text-sm text-[#646A73]">没有匹配的归档记录</p></div>
          ) : items.map(archive => {
            const downloadable = canDownloadArchive(archive, 'admin', nowMs);
            const retryable = canRetryArchive(archive);
            const deletable = canPermanentlyDeleteArchive(archive);
            return (
              <article key={archive.id} className="p-4">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <h2 className="break-words text-sm font-medium text-[#1F2329]">{archive.assignmentTitle}</h2>
                    <p className="mt-1 text-xs text-[#646A73]">{archive.courseName} · {archive.teacherName}</p>
                  </div>
                  <StatusBadge archive={archive} />
                </div>
                <div className="mt-3 grid grid-cols-2 gap-3 rounded-md bg-[#FAFBFC] p-3">
                  <ArchiveFacts archive={archive} />
                  <Timeline archive={archive} />
                  <CleanupFacts archive={archive} />
                  <ReminderFacts archive={archive} nowMs={nowMs} />
                </div>
                <div className="mt-3 flex flex-wrap justify-end gap-2">
                  <button
                    type="button"
                    onClick={() => void downloadArchive(archive)}
                    disabled={!downloadable || downloadingIds.has(archive.id)}
                    className="flat-btn-secondary gap-1.5 px-3"
                    aria-label={`下载 ${archive.assignmentTitle} 的归档 ZIP`}
                  >
                    {downloadingIds.has(archive.id) ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}下载
                  </button>
                  {retryable && (
                    <button
                      type="button"
                      onClick={() => void retryArchive(archive)}
                      disabled={retryingIds.has(archive.id)}
                      className="flat-btn-secondary gap-1.5 px-3 text-[#B25E09]"
                      aria-label={`重试 ${archive.assignmentTitle} 的归档失败任务`}
                    >
                      {retryingIds.has(archive.id) ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <RotateCw className="h-4 w-4" />}重试
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => openDelete(archive)}
                    disabled={!deletable}
                    className="flat-btn-danger gap-1.5 px-3"
                    aria-label={`彻底删除 ${archive.assignmentTitle} 的归档`}
                  >
                    <Trash2 className="h-4 w-4" />彻底删除
                  </button>
                </div>
              </article>
            );
          })}
        </div>

        <div className="flex flex-col gap-2 border-t border-[#EFF0F1] bg-[#FAFBFC] px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
          <p className="text-xs text-[#646A73]">
            第 {page} / {pageCount} 页 · 每页 {PAGE_SIZE} 条 · 共 {total} 条
          </p>
          <div className="flex gap-2">
            <button type="button" onClick={() => setPage(value => Math.max(1, value - 1))} disabled={page <= 1 || loading} className="flat-btn-secondary min-h-9 gap-1 px-3">
              <ChevronLeft className="h-4 w-4" />上一页
            </button>
            <button type="button" onClick={() => setPage(value => Math.min(pageCount, value + 1))} disabled={page >= pageCount || loading} className="flat-btn-secondary min-h-9 gap-1 px-3">
              下一页<ChevronRight className="h-4 w-4" />
            </button>
          </div>
        </div>
      </div>

      <Dialog.Root
        open={backfillOpen}
        onOpenChange={open => {
          if (!open && backfillingIds.size === 0) setBackfillOpen(false);
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/40" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 flex max-h-[90svh] w-[calc(100vw-1rem)] max-w-2xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden sm:w-[calc(100vw-2rem)]">
            <div className="flex items-start justify-between gap-3 border-b border-[#EFF0F1] p-4 sm:p-5">
              <div>
                <Dialog.Title className="flex items-center gap-2 text-lg font-semibold text-[#1F2329]">
                  <History className="h-5 w-5 text-[#3370FF]" />历史补归档
                </Dialog.Title>
                <Dialog.Description className="mt-1 text-sm text-[#646A73]">
                  上线前已截止的作业不会自动处理。确认后按同一归档流程排队，并获得完整 7 天教师下载期。
                </Dialog.Description>
              </div>
              <Dialog.Close disabled={backfillingIds.size > 0} className="flex min-h-10 min-w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]" aria-label="关闭历史补归档">
                <X className="h-5 w-5" />
              </Dialog.Close>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto p-4 sm:p-5">
              {eligibleError && (
                <div role="alert" className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                  <span>{eligibleError}</span>
                  <button type="button" onClick={() => setEligibleNonce(value => value + 1)} className="min-h-9 rounded px-2 font-medium underline">重试读取</button>
                </div>
              )}
              {eligibleLoading && !eligible ? (
                <div className="flex min-h-44 items-center justify-center gap-2 text-sm text-[#646A73]"><LoaderCircle className="h-5 w-5 animate-spin text-[#3370FF]" />正在检查可补归档作业…</div>
              ) : eligible?.length === 0 ? (
                <div className="py-10 text-center">
                  <CheckCircle2 className="mx-auto mb-2 h-9 w-9 text-[#34C724]" />
                  <p className="text-sm text-[#646A73]">当前没有需要补归档的已截止作业</p>
                </div>
              ) : (
                <div className="space-y-2">
                  {eligible?.map(item => (
                    <article key={item.assignmentId} className="flex flex-col gap-3 rounded-lg border border-[#DEE0E3] p-3 sm:flex-row sm:items-center sm:justify-between">
                      <div className="min-w-0">
                        <p className="break-words text-sm font-medium text-[#1F2329]">{item.assignmentTitle}</p>
                        <p className="mt-1 text-xs text-[#646A73]">{item.courseName}</p>
                        <p className="mt-1 inline-flex items-center gap-1 text-xs text-[#8F959E]">
                          <Clock3 className="h-3.5 w-3.5" />截止 {formatDateTimeToMinute(item.deadline)}
                        </p>
                      </div>
                      <button
                        type="button"
                        onClick={() => void backfill(item)}
                        disabled={backfillingIds.has(item.assignmentId)}
                        className="flat-btn-primary min-h-9 shrink-0 gap-1.5 px-3"
                      >
                        {backfillingIds.has(item.assignmentId) ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Archive className="h-4 w-4" />}
                        {backfillingIds.has(item.assignmentId) ? '正在排队…' : '加入补归档'}
                      </button>
                    </article>
                  ))}
                </div>
              )}
            </div>
            <div className="flex justify-end border-t border-[#EFF0F1] p-4">
              <Dialog.Close disabled={backfillingIds.size > 0} className="flat-btn-secondary px-4">关闭</Dialog.Close>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <Dialog.Root open={!!deleteTarget} onOpenChange={open => { if (!open) closeDelete(); }}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/45" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 max-h-[90svh] w-[calc(100vw-2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 overflow-y-auto p-5 sm:p-6">
            <div className="mb-4 flex items-start justify-between gap-3">
              <div>
                <Dialog.Title className="flex items-center gap-2 text-lg font-semibold text-[#C92A2A]">
                  <ShieldAlert className="h-5 w-5" />彻底删除作业归档
                </Dialog.Title>
                <Dialog.Description className="mt-1 text-sm leading-6 text-[#646A73]">
                  此操作仅由管理员执行，数据库中的提交记录、名单快照和删除审计会保留。
                </Dialog.Description>
              </div>
              <button type="button" onClick={closeDelete} disabled={deleting} className="flex min-h-10 min-w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]" aria-label="关闭彻底删除确认">
                <X className="h-5 w-5" />
              </button>
            </div>

            {deleteTarget && (
              <div className="space-y-3">
                <div className="rounded-md border border-[#EFF0F1] bg-[#FAFBFC] p-3 text-sm text-[#646A73]">
                  <p><span className="text-[#8F959E]">课程：</span>{deleteTarget.courseName}</p>
                  <p className="mt-1"><span className="text-[#8F959E]">作业：</span><span className="font-medium text-[#1F2329]">{deleteTarget.assignmentTitle}</span></p>
                  <p className="mt-1"><span className="text-[#8F959E]">文件：</span>{deleteTarget.fileCount} 个 · ZIP {formatArchiveBytes(deleteTarget.archiveSize)} · 原件 {formatArchiveBytes(deleteTarget.originalSize)}</p>
                </div>

                {deleteStage === 'warning' ? (
                  <>
                    <div className="rounded-md border border-[#FFE2C2] bg-[#FFF7ED] p-3 text-sm leading-6 text-[#B25E09]">
                      系统将拒绝新的下载，等待已经开始的传输结束，然后清理归档 ZIP、尚未清理的专属原件和临时副本。归档对象删除后无法从本系统恢复；独立备份按备份保留策略处理。
                    </div>
                    <label className="flex cursor-pointer items-start gap-2 rounded-md border border-[#DEE0E3] p-3 text-sm leading-5 text-[#646A73]">
                      <input
                        type="checkbox"
                        checked={deleteAcknowledged}
                        onChange={event => setDeleteAcknowledged(event.target.checked)}
                        className="mt-0.5 h-4 w-4 rounded border-[#D0D3D6] text-[#C92A2A] focus:ring-[#C92A2A]/20"
                      />
                      <span>我已知晓彻底删除不可恢复，且该作业不会被自动重新归档。</span>
                    </label>
                    <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
                      <button type="button" onClick={closeDelete} className="flat-btn-secondary px-4">取消</button>
                      <button
                        type="button"
                        onClick={() => setDeleteStage('final')}
                        disabled={!deleteAcknowledged}
                        className="inline-flex min-h-11 items-center justify-center rounded-md bg-[#F54A45] px-4 py-2 text-sm font-medium text-white hover:bg-[#C92A2A] disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        继续彻底删除
                      </button>
                    </div>
                  </>
                ) : (
                  <>
                    <div className="rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm font-medium leading-6 text-[#C92A2A]">
                      最终确认：这是第二次确认。点击下方按钮后立即进入“正在彻底删除”，不可撤销。
                    </div>
                    {deleteError && <div role="alert" className="rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">{deleteError}</div>}
                    <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-between">
                      <button type="button" onClick={() => setDeleteStage('warning')} disabled={deleting} className="flat-btn-secondary px-4">返回上一步</button>
                      <button
                        type="button"
                        onClick={() => void confirmDelete()}
                        disabled={deleting}
                        className="inline-flex min-h-11 items-center justify-center gap-2 rounded-md bg-[#C92A2A] px-4 py-2 text-sm font-medium text-white hover:bg-[#A61E1E] disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        {deleting ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Trash2 className="h-4 w-4" />}
                        {deleting ? '正在提交…' : '确认彻底删除'}
                      </button>
                    </div>
                  </>
                )}
              </div>
            )}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </div>
  );
}
