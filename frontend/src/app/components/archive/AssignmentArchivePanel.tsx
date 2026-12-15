import {
  AlertCircle,
  CheckCircle2,
  Clock3,
  Download,
  FileArchive,
  LoaderCircle,
  MailCheck,
  RotateCw,
  ShieldAlert,
  Trash2,
} from 'lucide-react';
import type { AssignmentArchive, Role } from '../../types';
import { formatDateTimeToMinute } from '../../datetime';
import {
  archiveCleanupLabel,
  archiveTimestampLabel,
  canDownloadArchive,
  clampArchiveProgress,
  formatArchiveBytes,
  formatArchiveCountdown,
  MISSING_ARCHIVE_HINT,
  MISSING_ARCHIVE_TITLE,
  teacherDownloadExpired,
} from './archive';

interface AssignmentArchivePanelProps {
  archive: AssignmentArchive | null | undefined;
  role: Role;
  nowMs: number;
  loading?: boolean;
  error?: string;
  downloading?: boolean;
  onDownload: (archive: AssignmentArchive) => void;
  onRetryLoad?: () => void;
  compact?: boolean;
}

function Divider() {
  return <span className="text-[#D0D3D6]" aria-hidden="true">·</span>;
}

function StatusPill({
  tone,
  children,
}: {
  tone: 'neutral' | 'blue' | 'green' | 'amber' | 'red';
  children: React.ReactNode;
}) {
  const styles: Record<typeof tone, string> = {
    neutral: 'bg-[#EFF0F1] text-[#646A73]',
    blue: 'bg-[#E8F0FF] text-[#245BDB]',
    green: 'bg-[#E8F8EE] text-[#157A3D]',
    amber: 'bg-[#FFF3E0] text-[#B25E09]',
    red: 'bg-[#FFECEB] text-[#C92A2A]',
  };
  return (
    <span className={`inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium leading-4 ${styles[tone]}`}>
      {children}
    </span>
  );
}

export function AssignmentArchivePanel({
  archive,
  role,
  nowMs,
  loading = false,
  error = '',
  downloading = false,
  onDownload,
  onRetryLoad,
  compact = false,
}: AssignmentArchivePanelProps) {
  if (loading && archive === undefined) {
    return (
      <div
        className="flex items-center gap-2 rounded-md border border-[#EFF0F1] bg-[#FAFBFC] px-3 py-2 text-xs text-[#8F959E]"
        role="status"
      >
        <LoaderCircle className="h-3.5 w-3.5 animate-spin text-[#3370FF]" aria-hidden="true" />
        正在读取归档状态…
      </div>
    );
  }

  if (error && archive === undefined) {
    return (
      <div
        className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#F8D0CE] bg-[#FFF8F7] px-3 py-2 text-xs text-[#C92A2A]"
        role="alert"
      >
        <span className="flex items-center gap-1.5">
          <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          {error}
        </span>
        {onRetryLoad && (
          <button
            type="button"
            onClick={onRetryLoad}
            className="inline-flex h-7 items-center gap-1 rounded-md px-2 font-medium text-[#C92A2A] hover:bg-[#FFECEB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C92A2A]/20"
          >
            <RotateCw className="h-3 w-3" aria-hidden="true" />重试
          </button>
        )}
      </div>
    );
  }

  if (!archive) {
    return (
      <div className={`flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#EBEEF2] bg-[#F8F9FB] ${compact ? 'px-3 py-2' : 'px-4 py-3'}`}>
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs">
          <StatusPill tone="neutral">
            <Clock3 className="h-3 w-3" aria-hidden="true" />
            {MISSING_ARCHIVE_TITLE}
          </StatusPill>
          <span className="text-[#646A73]">{MISSING_ARCHIVE_HINT}</span>
        </div>
        {onRetryLoad && (
          <button
            type="button"
            onClick={onRetryLoad}
            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md px-2 text-xs font-medium text-[#646A73] transition-colors hover:bg-[#EFF0F1] hover:text-[#1F2329] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20"
          >
            <RotateCw className="h-3 w-3" aria-hidden="true" />刷新
          </button>
        )}
      </div>
    );
  }

  if (archive.status === 'queued' || archive.status === 'running') {
    const progress = clampArchiveProgress(archive.progress);
    return (
      <div className={`rounded-md border border-[#DCE7FF] bg-[#F7FAFF] ${compact ? 'px-3 py-2' : 'px-4 py-3'}`}>
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <StatusPill tone="blue">
              <LoaderCircle className="h-3 w-3 animate-spin" aria-hidden="true" />
              {archive.status === 'queued' ? '等待归档' : `正在归档 ${progress}%`}
            </StatusPill>
            {archive.status === 'running' && (
              <div
                className="h-1.5 w-24 overflow-hidden rounded-full bg-[#DCE7FF]"
                role="progressbar"
                aria-label="归档打包进度"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={progress}
              >
                <div className="h-full rounded-full bg-[#3370FF] transition-[width] duration-500" style={{ width: `${progress}%` }} />
              </div>
            )}
            <span className="tabular-nums text-[#646A73]">
              已锁定 {archive.fileCount} 个文件 · {formatArchiveBytes(archive.originalSize)}
            </span>
          </div>
          <span className="text-[#8F959E]">校验完成前保留原件</span>
        </div>
      </div>
    );
  }

  if (archive.status === 'failed') {
    return (
      <div
        className={`flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#F8D0CE] bg-[#FFF8F7] ${compact ? 'px-3 py-2' : 'px-4 py-3'}`}
        role="status"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs">
          <StatusPill tone="red">
            <AlertCircle className="h-3 w-3" aria-hidden="true" />
            归档失败
          </StatusPill>
          <span className="break-words text-[#8F4A46]">
            {archive.errorMessage || '原件与提交回执已保留，请联系管理员查看原因并重试。'}
          </span>
        </div>
        {onRetryLoad && (
          <button
            type="button"
            onClick={onRetryLoad}
            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md px-2 text-xs font-medium text-[#C92A2A] transition-colors hover:bg-[#FFECEB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C92A2A]/20"
          >
            <RotateCw className="h-3 w-3" aria-hidden="true" />刷新
          </button>
        )}
      </div>
    );
  }

  if (archive.status === 'deleting') {
    return (
      <div
        className={`flex items-center gap-2 rounded-md border border-[#F5DFC6] bg-[#FFFBF5] text-xs text-[#B25E09] ${compact ? 'px-3 py-2' : 'px-4 py-3'}`}
        role="status"
      >
        <StatusPill tone="amber">
          <LoaderCircle className="h-3 w-3 animate-spin" aria-hidden="true" />
          删除中
        </StatusPill>
        <span>管理员已发起彻底删除，归档下载已关闭。</span>
      </div>
    );
  }

  if (archive.status === 'deleted') {
    return (
      <div className={`flex items-center gap-2 rounded-md border border-[#EBEEF2] bg-[#F8F9FB] text-xs text-[#646A73] ${compact ? 'px-3 py-2' : 'px-4 py-3'}`}>
        <StatusPill tone="neutral">
          <Trash2 className="h-3 w-3" aria-hidden="true" />
          已删除
        </StatusPill>
        <span>该作业归档已彻底删除，提交记录与审计仍由管理员保留。</span>
      </div>
    );
  }

  const expired = role === 'teacher' && teacherDownloadExpired(archive, nowMs);
  const downloadable = canDownloadArchive(archive, role, nowMs);
  const countdown = formatArchiveCountdown(archive.teacherExpiresAt, nowMs);
  const nearExpiry = !!archive.teacherExpiresAt
    && (() => {
      const expires = Date.parse(archive.teacherExpiresAt);
      return Number.isFinite(expires) && expires - nowMs <= 24 * 60 * 60 * 1000;
    })();

  const containerClass = expired
    ? 'border-[#F8D0CE] bg-[#FFF9F8]'
    : nearExpiry && role === 'teacher'
      ? 'border-[#F5DFC6] bg-[#FFFBF5]'
      : 'border-[#E6E9EF] bg-[#F8FAFC]';

  const cleanupFailed = archive.cleanupStatus === 'failed';
  const sizeSummary = archive.fileCount > 0
    ? `归档 ${formatArchiveBytes(archive.archiveSize)}（原 ${formatArchiveBytes(archive.originalSize)} · ${archive.fileCount} 文件）`
    : `归档 ${formatArchiveBytes(archive.archiveSize)}（仅名单与记录）`;

  if (compact) {
    return (
      <div className={`flex flex-wrap items-center justify-between gap-x-4 gap-y-2 rounded-md border px-3 py-2 ${containerClass}`}>
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-[#646A73]">
          {expired ? (
            <StatusPill tone="red">
              <ShieldAlert className="h-3 w-3" aria-hidden="true" />
              下载已到期
            </StatusPill>
          ) : (
            <StatusPill tone={nearExpiry && role === 'teacher' ? 'amber' : 'green'}>
              <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
              已归档
            </StatusPill>
          )}
          {expired ? (
            <span className="font-medium text-[#C92A2A]">下载权限已到期，请联系管理员</span>
          ) : (
            <span className="tabular-nums text-[#1F2329]">{sizeSummary}</span>
          )}
          <Divider />
          {role === 'teacher' ? (
            <span className={expired ? 'text-[#8F959E]' : nearExpiry ? 'font-medium text-[#B25E09]' : 'text-[#646A73]'}>
              {expired
                ? `已于 ${formatDateTimeToMinute(archive.teacherExpiresAt)} 到期`
                : `下载至 ${formatDateTimeToMinute(archive.teacherExpiresAt)}（${countdown}）`}
            </span>
          ) : (
            <span className="text-[#646A73]">管理员长期保留</span>
          )}
          <Divider />
          <span className={cleanupFailed ? 'font-medium text-[#C92A2A]' : 'text-[#8F959E]'}>
            原件清理：{archiveCleanupLabel(archive.cleanupStatus)}
          </span>
          <Divider />
          <span className="text-[#8F959E]">{archiveTimestampLabel(archive.archivedAt)}</span>
          {archive.reminderSentAt && (
            <>
              <Divider />
              <span className="inline-flex items-center gap-1 text-[#8F959E]">
                <MailCheck className="h-3 w-3" aria-hidden="true" />
                已提醒
              </span>
            </>
          )}
          {!downloadable && role === 'admin' && (
            <>
              <Divider />
              <span className="text-[#B25E09]">当前不可下载</span>
            </>
          )}
          {!downloadable && role === 'teacher' && !expired && (
            <>
              <Divider />
              <span className="text-[#B25E09]">未授权下载，请联系管理员</span>
            </>
          )}
        </div>
        {downloadable && (
          <button
            type="button"
            onClick={() => onDownload(archive)}
            disabled={downloading}
            className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md bg-[#3370FF] px-3 text-xs font-medium text-white transition-colors hover:bg-[#245BDB] disabled:cursor-not-allowed disabled:opacity-60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/30 focus-visible:ring-offset-1"
            aria-label={`下载 ${archive.assignmentTitle} 的归档 ZIP`}
          >
            {downloading
              ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              : <Download className="h-3.5 w-3.5" aria-hidden="true" />}
            {downloading ? '正在签发…' : '下载 ZIP'}
          </button>
        )}
      </div>
    );
  }

  return (
    <div className={`rounded-lg border p-4 ${containerClass}`}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          {expired ? (
            <StatusPill tone="red">
              <ShieldAlert className="h-3 w-3" aria-hidden="true" />
              下载已到期
            </StatusPill>
          ) : (
            <StatusPill tone={nearExpiry && role === 'teacher' ? 'amber' : 'green'}>
              <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
              已归档
            </StatusPill>
          )}
          <span className={`text-sm font-medium ${expired ? 'text-[#C92A2A]' : 'text-[#1F2329]'}`}>
            {expired ? '下载权限已到期，请联系管理员' : sizeSummary}
          </span>
        </div>
        {downloadable && (
          <button
            type="button"
            onClick={() => onDownload(archive)}
            disabled={downloading}
            className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-md bg-[#3370FF] px-3.5 text-xs font-medium text-white transition-colors hover:bg-[#245BDB] disabled:cursor-not-allowed disabled:opacity-60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/30 focus-visible:ring-offset-2"
            aria-label={`下载 ${archive.assignmentTitle} 的归档 ZIP`}
          >
            {downloading
              ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              : <Download className="h-3.5 w-3.5" aria-hidden="true" />}
            {downloading ? '正在签发链接…' : '下载归档 ZIP'}
          </button>
        )}
      </div>
      <div className="mt-2.5 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-[#646A73]">
        <span className="inline-flex items-center gap-1">
          <Clock3 className="h-3.5 w-3.5 text-[#8F959E]" aria-hidden="true" />
          {role === 'teacher' ? `教师下载至 ${formatDateTimeToMinute(archive.teacherExpiresAt)}` : '管理员长期保留'}
        </span>
        {role === 'teacher' && (
          <>
            <Divider />
            <span className={expired ? 'font-medium text-[#C92A2A]' : nearExpiry ? 'font-medium text-[#B25E09]' : ''}>
              {countdown}
            </span>
          </>
        )}
        <Divider />
        <span className={cleanupFailed ? 'font-medium text-[#C92A2A]' : ''}>
          原件清理：{archiveCleanupLabel(archive.cleanupStatus)}
        </span>
        <Divider />
        <span className="inline-flex items-center gap-1 text-[#8F959E]">
          <FileArchive className="h-3.5 w-3.5" aria-hidden="true" />
          {archiveTimestampLabel(archive.archivedAt)}
        </span>
        {archive.reminderSentAt && (
          <>
            <Divider />
            <span className="inline-flex items-center gap-1 text-[#8F959E]">
              <MailCheck className="h-3.5 w-3.5" aria-hidden="true" />
              到期提醒已于 {formatDateTimeToMinute(archive.reminderSentAt)} 发送
            </span>
          </>
        )}
      </div>
      {!downloadable && role === 'admin' && (
        <p className="mt-2 text-xs leading-5 text-[#B25E09]">当前归档不可下载，请查看删除状态或服务端权限判定。</p>
      )}
      {!downloadable && role === 'teacher' && !expired && (
        <p className="mt-2 text-xs leading-5 text-[#B25E09]">服务端当前未授权此下载，请联系管理员核实课程归属。</p>
      )}
    </div>
  );
}
