export type StudentSubmissionState =
  | 'pending'
  | 'submitted-open'
  | 'overdue-unsubmitted'
  | 'submitted-overdue'
  | 'deadline-invalid';

export interface FileLike {
  name: string;
  size: number;
  type?: string;
  lastModified?: number;
}

export interface SubmissionPolicy {
  allowedTypes: string[];
  maxFileSizeMB: number;
  /** 旧响应没有整单规则时保持 undefined，由服务端继续兜底。 */
  maxTotalBytes?: number;
  maxFiles?: number;
  maxCommentChars?: number;
}

export type FileIssueKind =
  | 'empty'
  | 'type'
  | 'size'
  | 'duplicate'
  | 'count'
  | 'total'
  | 'invalid';

export interface FileIssue {
  fileName: string;
  kind: FileIssueKind;
  reason: string;
}

export interface AddFilesResult<T extends FileLike> {
  files: T[];
  issues: FileIssue[];
  addedCount: number;
}

export interface SubmissionUsage {
  fileCount: number;
  totalBytes: number;
  commentLength: number;
  countOverflow: boolean;
  totalOverflow: boolean;
  commentOverflow: boolean;
  withinLimits: boolean;
}

export interface SubmissionPolicySource {
  allowedFileTypes: readonly string[];
  maxFileSizeMB: number;
  maxTotalBytes?: number;
  maxFiles?: number;
  maxCommentChars?: number;
}

const MIB = 1024 * 1024;

function validPositiveLimit(value: number | undefined): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) && value > 0
    ? value
    : undefined;
}

/** 只读取作业响应中的规则，不补任何环境默认值。 */
export function submissionPolicyFromAssignment(
  assignment: SubmissionPolicySource,
): SubmissionPolicy {
  return {
    allowedTypes: [...assignment.allowedFileTypes],
    maxFileSizeMB: assignment.maxFileSizeMB,
    maxTotalBytes: validPositiveLimit(assignment.maxTotalBytes),
    maxFiles: validPositiveLimit(assignment.maxFiles),
    maxCommentChars: validPositiveLimit(assignment.maxCommentChars),
  };
}

export function formatByteSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '大小未知';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < MIB) {
    const kib = bytes / 1024;
    return `${Number.isInteger(kib) ? kib : kib.toFixed(1)} KiB`;
  }
  const mib = bytes / MIB;
  return `${Number.isInteger(mib) ? mib : mib.toFixed(1)} MiB`;
}

export function getSubmissionUsage(
  files: readonly FileLike[],
  comment: string,
  policy: SubmissionPolicy,
): SubmissionUsage {
  const fileCount = files.length;
  const totalBytes = files.reduce(
    (total, file) => total + (Number.isFinite(file.size) && file.size > 0 ? file.size : 0),
    0,
  );
  // Python 的 len 按 Unicode 码点计数；Array.from 避免把 emoji 当成两个字符。
  const commentLength = Array.from(comment).length;
  const countOverflow = policy.maxFiles !== undefined && fileCount > policy.maxFiles;
  const totalOverflow = policy.maxTotalBytes !== undefined && totalBytes > policy.maxTotalBytes;
  const commentOverflow = policy.maxCommentChars !== undefined
    && commentLength > policy.maxCommentChars;
  return {
    fileCount,
    totalBytes,
    commentLength,
    countOverflow,
    totalOverflow,
    commentOverflow,
    withinLimits: !countOverflow && !totalOverflow && !commentOverflow,
  };
}

/** 返回首个阻止发送的原因；恰好等于上限不算超限。 */
export function submissionBlockingError(
  files: readonly FileLike[],
  comment: string,
  policy: SubmissionPolicy,
): string | null {
  if (files.length === 0) return '请至少选择一个有效文件。';
  const usage = getSubmissionUsage(files, comment, policy);
  if (usage.countOverflow) {
    return `本次选择了 ${usage.fileCount} 个文件，超过 ${policy.maxFiles} 件上限，请移除多余文件。`;
  }
  if (usage.totalOverflow) {
    return `本次合计 ${formatByteSize(usage.totalBytes)}，超过 ${formatByteSize(policy.maxTotalBytes!)} 整单上限，请移除或更换文件。`;
  }
  if (usage.commentOverflow) {
    return `备注为 ${usage.commentLength} 个字符，超过 ${policy.maxCommentChars} 个字符上限，请删减后再提交。`;
  }
  return null;
}

/**
 * 服务端判定“晚于截止时间”才拒绝，因此截止时刻本身仍按可提交处理。
 * deadlineMs 为 null 表示时间无法解析，不能把它当成可提交的开放状态。
 */
export function getStudentSubmissionState(
  deadlineMs: number | null,
  hasSubmission: boolean,
  nowMs: number,
): StudentSubmissionState {
  if (deadlineMs === null || !Number.isFinite(deadlineMs)) return 'deadline-invalid';
  if (hasSubmission) return nowMs > deadlineMs ? 'submitted-overdue' : 'submitted-open';
  return nowMs > deadlineMs ? 'overdue-unsubmitted' : 'pending';
}

export function canSubmitInState(state: StudentSubmissionState): boolean {
  return state === 'pending' || state === 'submitted-open';
}

export function studentStateRank(state: StudentSubmissionState): number {
  switch (state) {
    case 'pending': return 0;
    case 'submitted-open': return 1;
    case 'overdue-unsubmitted': return 2;
    case 'submitted-overdue': return 3;
    case 'deadline-invalid': return 4;
  }
}

/** 待交优先；同为待交时按截止时间升序。其余状态保持稳定且把已交/已截止放到后面。 */
export function compareStudentStates(
  a: StudentSubmissionState,
  aDeadlineMs: number | null,
  b: StudentSubmissionState,
  bDeadlineMs: number | null,
): number {
  const rank = studentStateRank(a) - studentStateRank(b);
  if (rank !== 0) return rank;
  if (a === 'pending' || a === 'submitted-open') {
    const left = aDeadlineMs ?? Number.POSITIVE_INFINITY;
    const right = bDeadlineMs ?? Number.POSITIVE_INFINITY;
    return left - right;
  }
  const left = aDeadlineMs ?? Number.NEGATIVE_INFINITY;
  const right = bDeadlineMs ?? Number.NEGATIVE_INFINITY;
  return right - left;
}

export function formatRemainingTime(deadlineMs: number, nowMs: number): string {
  const diff = deadlineMs - nowMs;
  if (diff < 0) return '已结束';
  if (diff < 60_000) return '不足 1 分钟';
  const totalMinutes = Math.floor(diff / 60_000);
  const days = Math.floor(totalMinutes / (24 * 60));
  const hours = Math.floor((totalMinutes % (24 * 60)) / 60);
  const minutes = totalMinutes % 60;
  if (days > 0) return `剩余 ${days} 天 ${hours} 小时`;
  if (hours > 0) return `剩余 ${hours} 小时 ${minutes} 分钟`;
  return `剩余 ${minutes} 分钟`;
}

export function fileExtension(name: string): string {
  const lastDot = name.lastIndexOf('.');
  if (lastDot <= 0 || lastDot === name.length - 1) return '';
  return name.slice(lastDot).toLowerCase();
}

export function isAllowedFileType(name: string, allowedTypes: string[]): boolean {
  const allowed = allowedTypes.map(t => t.trim().toLowerCase());
  if (allowed.includes('*')) return true;
  const extension = fileExtension(name);
  return !!extension && allowed.includes(extension);
}

function duplicateKey(file: FileLike): string {
  return `${file.name.trim().toLowerCase()}::${file.size}`;
}

/**
 * 把新选择/拖入的文件合并到现有清单。合法文件继续保留，非法项逐条返回原因；
 * 同名同大小的重复项只保留第一份。整单件数/字节规则来自后端响应，未知时不猜测。
 */
export function addSubmissionFiles<T extends FileLike>(
  existing: T[],
  incoming: T[],
  policy: SubmissionPolicy,
): AddFilesResult<T> {
  const files = [...existing];
  const seen = new Set(files.map(duplicateKey));
  const issues: FileIssue[] = [];
  let addedCount = 0;
  let totalBytes = files.reduce(
    (total, file) => total + (Number.isFinite(file.size) && file.size > 0 ? file.size : 0),
    0,
  );

  for (const file of incoming) {
    const fileName = file?.name || '未命名文件';
    if (!file || !file.name?.trim()) {
      issues.push({ fileName, kind: 'invalid', reason: '文件名为空，未加入提交清单' });
      continue;
    }
    if (!Number.isFinite(file.size) || file.size < 0) {
      issues.push({ fileName, kind: 'invalid', reason: '无法读取文件大小，未加入提交清单' });
      continue;
    }
    if (file.size === 0) {
      issues.push({ fileName, kind: 'empty', reason: '空文件不能提交' });
      continue;
    }
    if (!isAllowedFileType(file.name, policy.allowedTypes)) {
      issues.push({
        fileName,
        kind: 'type',
        reason: `类型不允许（允许：${policy.allowedTypes.join('、') || '未设置'}）`,
      });
      continue;
    }
    const maxBytes = Number(policy.maxFileSizeMB) * MIB;
    if (!Number.isFinite(maxBytes) || maxBytes <= 0) {
      issues.push({ fileName, kind: 'invalid', reason: '单文件大小限制无效，请刷新作业后重试' });
      continue;
    }
    if (file.size > maxBytes) {
      issues.push({
        fileName,
        kind: 'size',
        reason: `超过单文件限制 ${policy.maxFileSizeMB} MiB`,
      });
      continue;
    }
    const key = duplicateKey(file);
    if (seen.has(key)) {
      issues.push({ fileName, kind: 'duplicate', reason: '同名同大小的重复文件，未重复加入' });
      continue;
    }
    if (policy.maxFiles !== undefined && files.length >= policy.maxFiles) {
      issues.push({
        fileName,
        kind: 'count',
        reason: `一次最多提交 ${policy.maxFiles} 个文件，当前清单已满，未加入`,
      });
      continue;
    }
    if (policy.maxTotalBytes !== undefined && totalBytes + file.size > policy.maxTotalBytes) {
      issues.push({
        fileName,
        kind: 'total',
        reason: `加入后合计 ${formatByteSize(totalBytes + file.size)}，超过 ${formatByteSize(policy.maxTotalBytes)} 整单上限，未加入`,
      });
      continue;
    }
    seen.add(key);
    files.push(file);
    totalBytes += file.size;
    addedCount += 1;
  }

  return { files, issues, addedCount };
}

export interface RosterFilterStudent {
  id: string;
  studentId: string;
  name: string;
}

export type RosterFilter = 'all' | 'submitted' | 'missing';

export function filterRoster<T extends RosterFilterStudent>(
  students: T[],
  submittedStudentIds: ReadonlySet<string>,
  filter: RosterFilter,
  query: string,
): T[] {
  const q = query.trim().toLowerCase();
  return students.filter(student => {
    const submitted = submittedStudentIds.has(student.id);
    if (filter === 'submitted' && !submitted) return false;
    if (filter === 'missing' && submitted) return false;
    if (!q) return true;
    return student.name.toLowerCase().includes(q) || student.studentId.toLowerCase().includes(q);
  });
}
