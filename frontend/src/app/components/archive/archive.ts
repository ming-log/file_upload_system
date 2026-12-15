import { formatDateTimeToMinute, parseDateTime } from '../../datetime';
import type { ArchiveStatus, AssignmentArchive, Role } from '../../types';

export const MISSING_ARCHIVE_TITLE = '尚未生成归档';
export const MISSING_ARCHIVE_HINT = '当前没有归档记录。历史作业请联系管理员补归档。';

export const ARCHIVE_STATUS_OPTIONS: ReadonlyArray<{ value: ArchiveStatus; label: string }> = [
  { value: 'queued', label: '等待归档' },
  { value: 'running', label: '正在归档' },
  { value: 'ready', label: '归档可下载' },
  { value: 'failed', label: '归档失败' },
  { value: 'deleting', label: '正在彻底删除' },
  { value: 'deleted', label: '已彻底删除' },
];

const ACTIVE_STATUSES = new Set<ArchiveStatus>(['queued', 'running', 'deleting']);
const CLOSED_ORIGINAL_STATUSES = new Set<ArchiveStatus>(['ready', 'deleting', 'deleted']);
const LOCKED_EDITING_STATUSES = new Set<ArchiveStatus>(['queued', 'running', 'ready', 'deleting', 'deleted']);

export function archiveStatusLabel(status: ArchiveStatus | null | undefined): string {
  return ARCHIVE_STATUS_OPTIONS.find(item => item.value === status)?.label || '状态未知';
}

/** 归档卡片底部只展示事实时间，不再重复可变或可能误导的下载状态。 */
export function archiveTimestampLabel(archivedAt: string | null | undefined): string {
  return `已归档 ${formatDateTimeToMinute(archivedAt)}`;
}

export function isActiveArchiveStatus(status: ArchiveStatus | null | undefined): boolean {
  return !!status && ACTIVE_STATUSES.has(status);
}

/** 归档状态或原件清理处于活动阶段时需要短轮询，避免 ready 后的清理状态停滞。 */
export function isArchiveChanging(archive: AssignmentArchive | null | undefined): boolean {
  if (!archive) return false;
  if (isActiveArchiveStatus(archive.status)) return true;
  return ['pending', 'running', 'retry', 'deferred', 'interrupted']
    .includes((archive.cleanupStatus || '').toLowerCase());
}

/** 正式归档发布后关闭单附件入口；失败时原件保留，仍允许原有教学权限下载。 */
export function archiveHidesOriginalAttachments(
  archive: AssignmentArchive | null | undefined,
): boolean {
  return !!archive && CLOSED_ORIGINAL_STATUSES.has(archive.status);
}

/** 首版归档开始后锁定延期、重开和覆盖提交；失败阶段允许修复后重试。 */
export function archiveLocksAssignmentEditing(
  archive: AssignmentArchive | null | undefined,
): boolean {
  return !!archive && LOCKED_EDITING_STATUSES.has(archive.status);
}

export function clampArchiveProgress(progress: number): number {
  if (!Number.isFinite(progress)) return 0;
  return Math.min(100, Math.max(0, Math.round(progress)));
}

/** 下载必须同时满足服务端 canDownload 与客户端绝对时间判断。 */
export function canDownloadArchive(
  archive: AssignmentArchive | null | undefined,
  role: Role,
  nowMs: number,
): boolean {
  if (!archive || archive.status !== 'ready' || !archive.canDownload) return false;
  if (role === 'admin') return true;
  if (role !== 'teacher') return false;
  const expiresAtMs = parseDateTime(archive.teacherExpiresAt)?.getTime();
  return expiresAtMs !== undefined && expiresAtMs !== null && nowMs < expiresAtMs;
}

export function teacherDownloadExpired(
  archive: AssignmentArchive | null | undefined,
  nowMs: number,
): boolean {
  if (!archive || archive.status !== 'ready' || !archive.teacherExpiresAt) return false;
  const expiresAtMs = parseDateTime(archive.teacherExpiresAt)?.getTime();
  return expiresAtMs === undefined || expiresAtMs === null || nowMs >= expiresAtMs;
}

/** 返回精确到分钟的倒计时；等于到期时刻即视为已到期。 */
export function formatArchiveCountdown(
  expiresAt: string | null | undefined,
  nowMs: number,
): string {
  const expiresAtMs = parseDateTime(expiresAt)?.getTime();
  if (expiresAtMs === undefined || expiresAtMs === null) return '到期时间无效';
  const remainingMs = expiresAtMs - nowMs;
  if (remainingMs <= 0) return '下载权限已到期';
  const remainingMinutes = Math.ceil(remainingMs / 60_000);
  if (remainingMinutes < 1) return '剩余不足 1 分钟';
  const days = Math.floor(remainingMinutes / (24 * 60));
  const hours = Math.floor((remainingMinutes % (24 * 60)) / 60);
  const minutes = remainingMinutes % 60;
  if (days > 0) return `剩余 ${days} 天 ${hours} 小时 ${minutes} 分钟`;
  if (hours > 0) return `剩余 ${hours} 小时 ${minutes} 分钟`;
  return `剩余 ${minutes} 分钟`;
}

export function isTeacherReminderDue(
  archive: AssignmentArchive | null | undefined,
  nowMs: number,
): boolean {
  if (!archive || archive.status !== 'ready' || archive.reminderSentAt) return false;
  const expiresAtMs = parseDateTime(archive.teacherExpiresAt)?.getTime();
  if (expiresAtMs === undefined || expiresAtMs === null) return false;
  return nowMs >= expiresAtMs - 24 * 60 * 60 * 1000 && nowMs < expiresAtMs;
}

export function archiveCleanupLabel(value: string | null | undefined): string {
  const normalized = (value || '').trim().toLowerCase();
  switch (normalized) {
    case '':
    case 'none':
    case 'not_started':
    case 'pending':
    case 'queued':
      return '待清理';
    case 'running':
    case 'cleaning':
    case 'in_progress':
      return '清理中';
    case 'ready':
    case 'completed':
    case 'complete':
    case 'done':
    case 'cleaned':
      return '清理完成';
    case 'partial':
    case 'partial_failed':
    case 'failed':
      return '部分清理失败';
    case 'retry':
    case 'deferred':
      return '等待清理重试';
    case 'interrupted':
      return '等待恢复清理';
    case 'skipped':
    case 'not_required':
      return '无需清理';
    default:
      return value || '状态未知';
  }
}

export function archiveEmailStatus(archive: AssignmentArchive): string {
  if (archive.reminderSentAt) return '提醒已发送';
  if (archive.status === 'ready' && !archive.teacherExpiresAt) return '无有效到期时间';
  return '提醒未发送';
}

/** 截止后尚未取到归档记录时，仅在刚过截止的窗口内短轮询，避免历史作业永久轮询。 */
export function shouldPollMissingArchive(
  deadline: string,
  nowMs: number,
  windowMs = 15 * 60 * 1000,
): boolean {
  const deadlineMs = parseDateTime(deadline)?.getTime();
  if (deadlineMs === undefined || deadlineMs === null || nowMs < deadlineMs) return false;
  return nowMs - deadlineMs <= Math.max(0, windowMs);
}

export function studentArchiveHint(
  archive: AssignmentArchive | null | undefined,
  deadline: string,
  nowMs: number,
): string | null {
  if (archive) {
    switch (archive.status) {
      case 'queued':
        return '作业已截止，系统已排队生成正式归档。';
      case 'running':
        return `系统正在生成正式归档（${clampArchiveProgress(archive.progress)}%）。`;
      case 'ready':
      case 'deleting':
      case 'deleted':
        return '作业已归档，单附件下载已关闭；提交回执中的文件名、大小和时间仍会保留。';
      case 'failed':
        return '正式归档暂未完成，已保存的提交回执不会丢失。';
    }
  }
  return shouldPollMissingArchive(deadline, nowMs)
    ? `作业已截止。${MISSING_ARCHIVE_HINT}`
    : null;
}

export function formatArchiveBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '未知大小';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function canRetryArchive(archive: AssignmentArchive | null | undefined): boolean {
  if (!archive) return false;
  const cleanup = (archive.cleanupStatus || '').toLowerCase();
  return archive.status === 'failed'
    || cleanup.includes('fail')
    || cleanup === 'partial'
    || cleanup === 'retry'
    || cleanup === 'deferred';
}

/** 仅已发布且仍为 ready 的归档允许彻底删除；failed 等未发布态只能先重试。 */
export function canPermanentlyDeleteArchive(
  archive: AssignmentArchive | null | undefined,
): boolean {
  return archive?.status === 'ready';
}
