import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  Download,
  FileText,
  Paperclip,
  Send,
  ShieldAlert,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import { motion } from 'motion/react';
import { useApp } from '../../context';
import {
  ApiError,
  apiErrorFromResponse,
  getAuthHeaders,
  isAuthExpiredError,
  submissionsApi,
} from '../../api';
import {
  SERVER_TIME_SYNCED_EVENT,
  formatDateTime,
  getCurrentTimeMs,
  parseDateTime,
  syncServerTime,
} from '../../datetime';
import type { Assignment, Submission, SubmittedFile } from '../../types';
import {
  AnimatedCheckmark,
  EASE_OUT,
  LiveStatusDot,
  SPRING_SNAPPY,
  triggerSubtleConfetti,
} from '../ui/motion-primitives';
import {
  addSubmissionFiles,
  canSubmitInState,
  compareStudentStates,
  formatByteSize,
  formatRemainingTime,
  getStudentSubmissionState,
  getSubmissionUsage,
  submissionBlockingError,
  submissionPolicyFromAssignment,
  type FileIssue,
  type StudentSubmissionState,
} from './assignmentSubmission';
import {
  ResumeMatchError,
  cancelResumableUpload,
  latestResumeStateForAssignment,
  loadResumeStates,
  runResumableUpload,
  verifyReselectedFiles,
  type PersistedResumeState,
} from './resumableUpload';

const THREE_DAYS_MS = 3 * 24 * 60 * 60 * 1000;
const RESUMABLE_AUTO_THRESHOLD_BYTES = 8 * 1024 * 1024;
type StudentFilter = 'all' | 'pending' | 'submitted' | 'overdue';
type UploadMode = 'quick' | 'resumable';
type SubmitWithProgress = (
  assignmentId: string,
  files: File[],
  comment: string,
  options?: {
    onProgress?: (percent: number) => void;
    signal?: AbortSignal;
  },
) => Promise<Submission>;

function pageErrorText(error: unknown, fallback: string): string {
  if (error instanceof ApiError) return error.message || fallback;
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

function submissionRuleLabels(assignment: Assignment): string[] {
  const labels = [
    `允许：${assignment.allowedFileTypes.join('、') || '未设置'}`,
    `单件 ≤ ${assignment.maxFileSizeMB} MiB`,
  ];
  if (assignment.maxTotalBytes !== undefined) {
    labels.push(`合计 ≤ ${formatByteSize(assignment.maxTotalBytes)}`);
  }
  if (assignment.maxFiles !== undefined) labels.push(`最多 ${assignment.maxFiles} 件`);
  if (assignment.maxCommentChars !== undefined) {
    labels.push(`备注 ≤ ${assignment.maxCommentChars} 字`);
  }
  return labels;
}

function useCurrentTime(intervalMs = 15_000) {
  const [nowMs, setNowMs] = useState(() => getCurrentTimeMs());
  useEffect(() => {
    const refresh = () => setNowMs(getCurrentTimeMs());
    const timer = window.setInterval(refresh, intervalMs);
    const onVisibility = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    window.addEventListener('focus', refresh);
    window.addEventListener(SERVER_TIME_SYNCED_EVENT, refresh);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', refresh);
      window.removeEventListener(SERVER_TIME_SYNCED_EVENT, refresh);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [intervalMs]);
  return [nowMs, () => setNowMs(getCurrentTimeMs())] as const;
}

function SubmissionReceiptView({
  submission,
  onDownload,
  downloadingKey,
  compact = false,
}: {
  submission: Submission;
  onDownload: (submissionId: string, file: SubmittedFile) => void;
  downloadingKey: string | null;
  compact?: boolean;
}) {
  if (compact) {
    const trimmedComment = submission.comment?.trim();
    return (
      <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1.5 rounded-md border border-[#EFF0F1] border-l-2 border-l-[#34C724] bg-[#FAFBFC] px-2.5 py-1.5 text-xs">
        <span className="inline-flex shrink-0 items-center gap-1 font-medium text-[#1E7E34]">
          <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
          已交于 <span className="tabular-nums">{formatDateTime(submission.submittedAt)}</span>
        </span>
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {submission.files.map(file => {
            const key = `${submission.id}:${file.storageId || file.name}`;
            return (
              <button
                key={key}
                type="button"
                onClick={() => onDownload(submission.id, file)}
                disabled={!file.storageId || downloadingKey === key}
                title={file.storageId ? `下载 ${file.name}` : '该历史附件没有可下载的存储标识'}
                aria-label={file.storageId ? `下载已提交文件 ${file.name}` : `${file.name} 无法下载`}
                className="inline-flex max-w-[260px] items-center gap-1 rounded border border-[#DEE0E3] bg-white px-2 py-0.5 text-left text-xs text-[#1F2329] transition-colors hover:border-[#3370FF]/50 hover:text-[#3370FF] disabled:cursor-not-allowed disabled:opacity-60"
              >
                <Paperclip className="h-3 w-3 shrink-0 text-[#8F959E]" aria-hidden="true" />
                <span className="truncate">{file.name}</span>
                <span className="shrink-0 tabular-nums text-[#8F959E]">({formatByteSize(file.size)})</span>
                {file.storageId && <Download className="h-3 w-3 shrink-0 text-[#8F959E]" aria-hidden="true" />}
              </button>
            );
          })}
        </div>
        {trimmedComment && (
          <span className="max-w-full truncate text-[#646A73]" title={`备注：${trimmedComment}`}>
            备注：{trimmedComment}
          </span>
        )}
      </div>
    );
  }

  return (
    <div className="rounded-lg border border-[#EFF0F1] border-l-2 border-l-[#34C724] bg-[#FAFBFC] p-4">
      <div className="flex items-center gap-2 text-sm font-medium text-[#1E7E34]">
        <AnimatedCheckmark className="h-4 w-4" strokeWidth={4} />
        提交回执
      </div>
      <p className="mt-1 text-xs text-[#646A73]">
        服务器保存时间：<span className="font-medium tabular-nums">{formatDateTime(submission.submittedAt)}</span>
      </p>
      <div className="mt-2 flex flex-wrap gap-2">
        {submission.files.map(file => {
          const key = `${submission.id}:${file.storageId || file.name}`;
          return (
            <button
              key={key}
              type="button"
              onClick={() => onDownload(submission.id, file)}
              disabled={!file.storageId || downloadingKey === key}
              title={file.storageId ? `下载 ${file.name}` : '该历史附件没有可下载的存储标识'}
              aria-label={file.storageId ? `下载已提交文件 ${file.name}` : `${file.name} 无法下载`}
              className="inline-flex min-h-8 max-w-full items-center gap-1 rounded-md border border-[#DEE0E3] bg-white px-2.5 py-1 text-left text-xs text-[#1F2329] transition-colors hover:border-[#3370FF]/50 hover:text-[#3370FF] disabled:cursor-not-allowed disabled:opacity-60"
            >
              <Paperclip className="h-3.5 w-3.5 shrink-0 text-[#8F959E]" aria-hidden="true" />
              <span className="truncate">{file.name}</span>
              <span className="shrink-0 tabular-nums text-[#8F959E]">({formatByteSize(file.size)})</span>
              {file.storageId && <Download className="h-3.5 w-3.5 shrink-0 text-[#8F959E]" aria-hidden="true" />}
            </button>
          );
        })}
      </div>
      <p className="mt-2 whitespace-pre-wrap break-words text-xs text-[#646A73]">
        备注：{submission.comment || '未填写'}
      </p>
    </div>
  );
}

export function MyAssignmentsPage() {
  const {
    currentUser,
    courses,
    assignments,
    submissions,
    students,
    submitAssignment,
    retryPage,
  } = useApp();
  const [nowMs, refreshNow] = useCurrentTime();

  const student = students.find(s => s.id === currentUser?.id);
  const classId = student?.classId || currentUser?.classId;
  const myCourses = useMemo(
    () => courses.filter(course => course.classId === classId),
    [courses, classId],
  );

  const getMySubmission = (assignmentId: string) =>
    submissions.find(s => s.assignmentId === assignmentId && s.studentId === currentUser?.id);

  const getState = (assignment: Assignment): StudentSubmissionState => {
    const deadlineMs = parseDateTime(assignment.deadline)?.getTime() ?? null;
    return getStudentSubmissionState(deadlineMs, !!getMySubmission(assignment.id), nowMs);
  };

  const decoratedAssignments = useMemo(() => {
    return assignments
      .filter(assignment => myCourses.some(course => course.id === assignment.courseId))
      .map(assignment => {
        const deadlineMs = parseDateTime(assignment.deadline)?.getTime() ?? null;
        const submission = submissions.find(
          item => item.assignmentId === assignment.id && item.studentId === currentUser?.id,
        );
        const state = getStudentSubmissionState(deadlineMs, !!submission, nowMs);
        return { assignment, submission, deadlineMs, state };
      })
      .sort((a, b) => compareStudentStates(a.state, a.deadlineMs, b.state, b.deadlineMs));
  }, [assignments, myCourses, submissions, currentUser?.id, nowMs]);

  const [activeFilter, setActiveFilter] = useState<StudentFilter>('all');
  const [detailsAssignmentId, setDetailsAssignmentId] = useState<string | null>(null);
  const [submitOpen, setSubmitOpen] = useState(false);
  const [selectedAssignmentId, setSelectedAssignmentId] = useState<string | null>(null);
  const [comment, setComment] = useState('');
  const [files, setFiles] = useState<File[]>([]);
  const [fileIssues, setFileIssues] = useState<FileIssue[]>([]);
  const [fileNotice, setFileNotice] = useState('');
  const [submissionError, setSubmissionError] = useState('');
  const [pageNotice, setPageNotice] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [progress, setProgress] = useState<number | null>(null);
  const [cancelConfirm, setCancelConfirm] = useState(false);
  const [abandonConfirm, setAbandonConfirm] = useState(false);
  const [cleanupResumeConfirm, setCleanupResumeConfirm] = useState(false);
  const [receipt, setReceipt] = useState<Submission | null>(null);
  const [receiptNeedsRefresh, setReceiptNeedsRefresh] = useState(false);
  const [resultUncertain, setResultUncertain] = useState(false);
  const [canOverrideUncertain, setCanOverrideUncertain] = useState(false);
  const [checkingReceipt, setCheckingReceipt] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);
  const [resumeState, setResumeState] = useState<PersistedResumeState | null>(null);
  const [pendingResumes, setPendingResumes] = useState<PersistedResumeState[]>([]);
  const [verifyingResumeFiles, setVerifyingResumeFiles] = useState(false);
  const [resumeMatchError, setResumeMatchError] = useState('');
  const [resumableBytes, setResumableBytes] = useState<{ uploaded: number; total: number } | null>(null);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const operationRef = useRef(0);
  const abortControllerRef = useRef<AbortController | null>(null);
  const submittingRef = useRef(false);
  const baselineSubmissionRef = useRef<Submission | undefined>(undefined);
  const celebratedReceiptRef = useRef<string | null>(null);
  const submitWithProgress = submitAssignment as unknown as SubmitWithProgress;

  useEffect(() => {
    if (!receipt || celebratedReceiptRef.current === receipt.id) return;
    celebratedReceiptRef.current = receipt.id;
    void triggerSubtleConfetti();
  }, [receipt]);

  useEffect(() => {
    if (!currentUser?.id) {
      setPendingResumes([]);
      return;
    }
    setPendingResumes(loadResumeStates(currentUser.id));
  }, [currentUser?.id]);

  const latestPendingResume = pendingResumes[0] || null;
  const latestPendingAssignment = latestPendingResume
    ? assignments.find(item => item.id === latestPendingResume.assignmentId) || null
    : null;

  const selectedAssignment = assignments.find(item => item.id === selectedAssignmentId) || null;
  const detailsAssignment = assignments.find(item => item.id === detailsAssignmentId) || null;
  const existingSubmission = selectedAssignment ? getMySubmission(selectedAssignment.id) : undefined;
  const selectedPolicy = useMemo(
    () => selectedAssignment ? submissionPolicyFromAssignment(selectedAssignment) : null,
    [selectedAssignment],
  );
  const selectedUsage = useMemo(
    () => selectedPolicy
      ? getSubmissionUsage(files, comment, selectedPolicy)
      : { fileCount: files.length, totalBytes: 0, commentLength: comment.length, countOverflow: false, totalOverflow: false, commentOverflow: false, withinLimits: true },
    [files, comment, selectedPolicy],
  );
  const selectedBlockingError = selectedPolicy
    ? submissionBlockingError(files, comment, selectedPolicy)
    : null;
  const uploadMode: UploadMode =
    resumeState || selectedUsage.totalBytes > RESUMABLE_AUTO_THRESHOLD_BYTES
      ? 'resumable'
      : 'quick';

  const stats = {
    total: decoratedAssignments.length,
    submitted: decoratedAssignments.filter(item =>
      item.state === 'submitted-open' || item.state === 'submitted-overdue').length,
    pending: decoratedAssignments.filter(item => item.state === 'pending').length,
    overdue: decoratedAssignments.filter(item => item.state === 'overdue-unsubmitted').length,
  };

  const filterItems = (state: StudentSubmissionState) => {
    if (activeFilter === 'all') return true;
    if (activeFilter === 'pending') return state === 'pending';
    if (activeFilter === 'submitted') return state === 'submitted-open' || state === 'submitted-overdue';
    return state === 'overdue-unsubmitted';
  };

  const courseGroups = myCourses
    .map(course => ({
      course,
      items: decoratedAssignments.filter(item =>
        item.assignment.courseId === course.id && filterItems(item.state)),
    }))
    .filter(group => group.items.length > 0)
    .sort((a, b) => compareStudentStates(
      a.items[0].state,
      a.items[0].deadlineMs,
      b.items[0].state,
      b.items[0].deadlineMs,
    ));

  const closeSubmission = (notice?: string) => {
    const refreshAfterClose = receiptNeedsRefresh;
    operationRef.current += 1;
    submittingRef.current = false;
    abortControllerRef.current?.abort();
    abortControllerRef.current = null;
    setSubmitOpen(false);
    setSelectedAssignmentId(null);
    setComment('');
    setFiles([]);
    setFileIssues([]);
    setFileNotice('');
    setSubmissionError('');
    setProgress(null);
    setSubmitting(false);
    setCancelConfirm(false);
    setCleanupResumeConfirm(false);
    setReceipt(null);
    setReceiptNeedsRefresh(false);
    setResultUncertain(false);
    setCanOverrideUncertain(false);
    setCheckingReceipt(false);
    setAbandonConfirm(false);
    setResumeState(null);
    setVerifyingResumeFiles(false);
    setResumeMatchError('');
    setResumableBytes(null);
    if (currentUser?.id) setPendingResumes(loadResumeStates(currentUser.id));
    baselineSubmissionRef.current = undefined;
    setDragActive(false);
    if (notice) setPageNotice(notice);
    // 保持在回执窗口内，直到学生主动关闭后再刷新页面摘要，避免整页进入加载态
    // 把刚拿到的服务端回执立即卸载。
    if (refreshAfterClose) void retryPage().catch(() => undefined);
  };

  const requestCloseSubmission = () => {
    if (submittingRef.current) {
      setCancelConfirm(true);
      return;
    }
    if (resultUncertain) {
      setAbandonConfirm(true);
      return;
    }
    closeSubmission();
  };

  const openSubmit = (assignment: Assignment) => {
    refreshNow();
    const deadlineMs = parseDateTime(assignment.deadline)?.getTime() ?? null;
    const state = getStudentSubmissionState(deadlineMs, !!getMySubmission(assignment.id), getCurrentTimeMs());
    if (!canSubmitInState(state)) {
      setDetailsAssignmentId(assignment.id);
      return;
    }
    operationRef.current += 1;
    const savedResume = currentUser?.id
      ? latestResumeStateForAssignment(loadResumeStates(currentUser.id), assignment.id)
      : null;
    setSelectedAssignmentId(assignment.id);
    setResumeState(savedResume);
    setComment(savedResume?.comment || '');
    setResumeMatchError('');
    setResumableBytes(null);
    setFiles([]);
    setFileIssues([]);
    setFileNotice(savedResume
      ? '检测到未完成上传。请重新选择原来的全部文件，核对一致后只补传尚未完成的部分。'
      : '');
    setSubmissionError('');
    setProgress(null);
    setCancelConfirm(false);
    setReceipt(null);
    setReceiptNeedsRefresh(false);
    setResultUncertain(false);
    setCanOverrideUncertain(false);
    setCheckingReceipt(false);
    setAbandonConfirm(false);
    baselineSubmissionRef.current = getMySubmission(assignment.id);
    setPageNotice('');
    setSubmitOpen(true);
  };

  const handleIncomingFiles = (incoming: File[]) => {
    if (!selectedAssignment || incoming.length === 0) return;
    if (resumeState) {
      setVerifyingResumeFiles(true);
      setResumeMatchError('');
      setSubmissionError('');
      setFileNotice('正在核对原文件，请勿关闭窗口…');
      void verifyReselectedFiles(resumeState, incoming, (hashed, total) => {
        setProgress(total > 0 ? Math.min(99, Math.round((hashed / total) * 10)) : null);
      }).then(prepared => {
        setFiles(prepared.map(item => item.file));
        setFileIssues([]);
        setFileNotice(`原文件核对一致（共 ${prepared.length} 个），接下来只补传尚未上传的部分。`);
        setProgress(null);
      }).catch(error => {
        setFiles([]);
        setProgress(null);
        setResumeMatchError(
          error instanceof ResumeMatchError
            ? `${error.message}。请原样重新选择同一批文件。`
            : pageErrorText(error, '重新选择文件校验失败，请重试。'),
        );
        setFileNotice('所选文件与上次上传不一致，本次尚未上传任何内容。');
      }).finally(() => {
        setVerifyingResumeFiles(false);
      });
      return;
    }
    const result = addSubmissionFiles(
      files,
      incoming,
      submissionPolicyFromAssignment(selectedAssignment),
    );
    setFiles(result.files);
    setFileIssues(result.issues);
    const willUseResumable = result.files.reduce((sum, file) => sum + file.size, 0) > RESUMABLE_AUTO_THRESHOLD_BYTES;
    if (result.addedCount > 0) {
      if (result.issues.length > 0) {
        setFileNotice(`已加入 ${result.addedCount} 个有效文件，${result.issues.length} 个问题文件未加入。`);
      } else if (willUseResumable) {
        setFileNotice(`已加入 ${result.addedCount} 个文件，总大小超过 8 MiB，系统已自动切换为断点续传。`);
      } else {
        setFileNotice('');
      }
    } else {
      setFileNotice(result.issues.length > 0 ? '没有新增有效文件，请按下方原因调整。' : '没有新增文件。');
    }
  };

  const handleFileSelect = (event: React.ChangeEvent<HTMLInputElement>) => {
    handleIncomingFiles(Array.from(event.target.files || []));
    event.target.value = '';
  };

  const handleDrop = (event: React.DragEvent<HTMLButtonElement>) => {
    event.preventDefault();
    setDragActive(false);
    handleIncomingFiles(Array.from(event.dataTransfer.files || []));
  };

  const removeFile = (index: number) => {
    setFiles(previous => previous.filter((_, fileIndex) => fileIndex !== index));
    if (resumeState) {
      setFileNotice('已移除文件；断点续传必须原样选择整批文件，请重新选择后再继续。');
      setResumeMatchError('断点续传文件清单必须与原操作一致。');
    } else {
      setFileNotice('文件已从本次提交清单移除。');
    }
    setSubmissionError('');
  };

  const downloadFile = async (submissionId: string, file: SubmittedFile) => {
    if (!file.storageId) return;
    const key = `${submissionId}:${file.storageId}`;
    setDownloadingKey(key);
    setPageNotice('');
    try {
      const response = await fetch(submissionsApi.fileUrl(submissionId, file.storageId), {
        headers: getAuthHeaders(),
      });
      if (!response.ok) throw await apiErrorFromResponse(response, '下载失败');
      syncServerTime(response.headers.get('Date'));
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = file.name;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 0);
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setPageNotice(error instanceof ApiError ? error.message || '下载失败' : '下载失败，请稍后重试');
    } finally {
      setDownloadingKey(null);
    }
  };

  const handleSubmit = async () => {
    if (submittingRef.current || !selectedAssignment || !currentUser) return;
    const policy = submissionPolicyFromAssignment(selectedAssignment);
    const limitError = submissionBlockingError(files, comment, policy);
    if (limitError) {
      setSubmissionError(limitError);
      return;
    }

    const deadlineMs = parseDateTime(selectedAssignment.deadline)?.getTime() ?? null;
    const latestState = getStudentSubmissionState(
      deadlineMs,
      !!getMySubmission(selectedAssignment.id),
      getCurrentTimeMs(),
    );
    refreshNow();
    if (!canSubmitInState(latestState)) {
      setSubmissionError(
        latestState === 'deadline-invalid'
          ? '截止时间无法读取，已阻止提交。请刷新页面或联系教师。'
          : '已超过截止时间，服务器不会再接收本次提交。原回执不会被改动。',
      );
      return;
    }

    const operationId = ++operationRef.current;
    submittingRef.current = true;
    const controller = new AbortController();
    abortControllerRef.current = controller;
    setSubmitting(true);
    setCancelConfirm(false);
    setSubmissionError('');
    setProgress(null);

    try {
      let result = await submitWithProgress(
        selectedAssignment.id,
        files,
        comment,
        {
          onProgress: percent => {
            if (operationRef.current !== operationId) return;
            const normalized = Math.max(0, Math.min(100, Math.round(percent)));
            setProgress(normalized);
          },
          signal: controller.signal,
        },
      );

      // 兼容上下文尚未返回响应对象的短窗口：只从服务端读取回执，绝不以本地时间伪造服务端时间。
      if (!result) {
        const latestSubmissions = await submissionsApi.list();
        result = latestSubmissions.find(item =>
          item.assignmentId === selectedAssignment.id && item.studentId === currentUser.id,
        ) as Submission;
      }

      if (operationRef.current !== operationId) return;
      if (!result) {
        setResultUncertain(true);
        setCanOverrideUncertain(false);
        setSubmissionError('无法确认服务器是否已保存本次提交。请先重新读取回执，确认后再决定是否重交；本次文件与备注已保留。');
      } else {
        setReceipt(result);
        setResultUncertain(false);
        setCanOverrideUncertain(false);
        setAbandonConfirm(false);
        setProgress(100);
        setFiles([]);
        setFileIssues([]);
        setFileNotice('');
        setSubmissionError('');
      }
    } catch (error) {
      if (operationRef.current !== operationId) return;
      if ((error instanceof DOMException && error.name === 'AbortError')
        || (error instanceof ApiError && error.code === 'REQUEST_ABORTED')) {
        setResultUncertain(true);
        setCanOverrideUncertain(false);
        setSubmissionError('已停止等待上传结果。服务器可能已经收到并保存本次提交，当前无法确认；请先重新读取回执，确认后再决定是否重交。本次文件与备注已保留。');
        setProgress(null);
        return;
      }
      if (isAuthExpiredError(error)) return;
      if (error instanceof ApiError && error.code === 'DEADLINE_PASSED') {
        setSubmissionError('已超过截止时间，服务器未接收本次提交。正在刷新作业状态，原回执不会被改动。');
        setProgress(null);
        void retryPage().catch(() => undefined);
        return;
      }
      const message = error instanceof ApiError
        ? error.message
        : error instanceof Error
          ? error.message
          : '提交失败，请检查网络后重试';
      const uncertain = !(error instanceof ApiError)
        || error.status === 0
        || error.status >= 500
        || error.code === 'NETWORK_ERROR'
        || error.code === 'INVALID_RESPONSE';
      setResultUncertain(uncertain);
      setCanOverrideUncertain(false);
      setSubmissionError(uncertain
        ? '提交结果无法确认：服务器可能已经保存本次提交。请先重新读取回执，确认后再决定是否重交；本次文件与备注已保留。'
        : `${message || '提交失败，请重试'}。本次文件与备注已保留。`);
      setProgress(null);
    } finally {
      if (operationRef.current === operationId) {
        abortControllerRef.current = null;
        submittingRef.current = false;
        setSubmitting(false);
      }
    }
  };

  const openResumeUpload = (state: PersistedResumeState) => {
    const assignment = assignments.find(item => item.id === state.assignmentId);
    if (!assignment) {
      setPageNotice('该断点上传对应的作业已不存在，无法继续。');
      return;
    }
    openSubmit(assignment);
    setResumeState(state);
    setComment(state.comment);
    setFileNotice(`检测到未完成上传：请重新选择原来的 ${state.files.length} 个文件，核对一致后继续。`);
  };

  const handleResumableSubmit = async () => {
    if (submittingRef.current || !selectedAssignment || !currentUser) return;
    if (resumeState && files.length === 0) {
      setSubmissionError('请先重新选择上次上传的全部原文件，页面核对一致后才能继续。');
      return;
    }
    if (verifyingResumeFiles) {
      setSubmissionError('正在校验重新选择的文件，请稍候。');
      return;
    }
    const policy = submissionPolicyFromAssignment(selectedAssignment);
    const limitError = submissionBlockingError(files, comment, policy);
    if (limitError) {
      setSubmissionError(limitError);
      return;
    }
    if (resumeState && files.length !== resumeState.files.length) {
      setSubmissionError('继续上传时必须选择与上次记录数量相同的整批文件。');
      return;
    }
    const deadlineMs = parseDateTime(selectedAssignment.deadline)?.getTime() ?? null;
    const latestState = getStudentSubmissionState(
      deadlineMs,
      !!getMySubmission(selectedAssignment.id),
      getCurrentTimeMs(),
    );
    refreshNow();
    if (!canSubmitInState(latestState)) {
      setSubmissionError(
        latestState === 'deadline-invalid'
          ? '截止时间无法读取，已阻止提交。请刷新页面或联系教师。'
          : '已超过截止时间，服务器不会再接收本次提交。原回执不会被改动。',
      );
      return;
    }

    const operationId = ++operationRef.current;
    const controller = new AbortController();
    abortControllerRef.current = controller;
    submittingRef.current = true;
    setSubmitting(true);
    setCancelConfirm(false);
    setSubmissionError('');
    setResumeMatchError('');
    setProgress(0);
    setResumableBytes(null);

    try {
      const result = await runResumableUpload({
        userId: currentUser.id,
        assignmentId: selectedAssignment.id,
        files,
        comment,
        state: resumeState,
        signal: controller.signal,
        onState: next => {
          if (operationRef.current !== operationId) return;
          setResumeState(next);
          setPendingResumes(loadResumeStates(currentUser.id));
        },
        onProgress: (uploaded, total, phase) => {
          if (operationRef.current !== operationId) return;
          setResumableBytes({ uploaded, total });
          if (phase === 'verify' && total > 0) {
            setProgress(Math.min(10, Math.round((uploaded / total) * 10)));
          } else if (total > 0) {
            setProgress(Math.max(10, Math.min(99, Math.round((uploaded / total) * 100))));
          }
        },
      });
      if (operationRef.current !== operationId) return;
      setResumeState(null);
      setReceipt(result.submission);
      setReceiptNeedsRefresh(true);
      setResultUncertain(false);
      setCanOverrideUncertain(false);
      setAbandonConfirm(false);
      setProgress(100);
      setFiles([]);
      setFileIssues([]);
      setFileNotice('');
      setResumeMatchError('');
      setSubmissionError('');
      setPendingResumes(loadResumeStates(currentUser.id));
    } catch (error) {
      if (operationRef.current !== operationId) return;
      if ((error instanceof DOMException && error.name === 'AbortError')
        || (error instanceof ApiError && error.code === 'REQUEST_ABORTED')) {
        setResultUncertain(false);
        setCanOverrideUncertain(false);
        setProgress(null);
        setSubmissionError('上传已暂停。已经上传的部分保存在服务器，文件和备注仍保留在当前窗口；可点击“继续断点上传”。刷新后请重新选择原来的整批文件。');
        return;
      }
      if (isAuthExpiredError(error)) return;
      if (error instanceof ResumeMatchError) {
        setFiles([]);
        setResumeMatchError(`${error.message}。请重新选择与上次完全相同的文件。`);
        setProgress(null);
        return;
      }
      const code = error instanceof ApiError ? error.code : undefined;
      if (code === 'RESUME_UPLOAD_EXPIRED' || code === 'RESUME_UPLOAD_CANCELLED'
        || code === 'STALE_UPLOAD' || code === 'RESUME_OPERATION_CONFLICT') {
        if (resumeState) {
          cancelResumableUpload(resumeState).catch(() => undefined);
        }
        setResumeState(null);
        setPendingResumes(loadResumeStates(currentUser.id));
        setResultUncertain(false);
        setCanOverrideUncertain(false);
        setProgress(null);
        setSubmissionError(pageErrorText(error, '断点上传已失效，请重新选择文件提交。'));
        return;
      }
      const message = pageErrorText(
        error,
        '断点上传失败。已经上传的内容仍保存在服务器，可重新选择原文件后继续。',
      );
      setResultUncertain(false);
      setCanOverrideUncertain(false);
      setProgress(null);
      setSubmissionError(`${message} 已保存的内容不会丢失。`);
    } finally {
      if (operationRef.current === operationId) {
        abortControllerRef.current = null;
        submittingRef.current = false;
        setSubmitting(false);
      }
    }
  };

  const cancelResumeAndCleanup = async () => {
    if (!resumeState || submittingRef.current) return;
    setSubmitting(true);
    setSubmissionError('');
    try {
      await cancelResumableUpload(resumeState);
      setPendingResumes(currentUser?.id ? loadResumeStates(currentUser.id) : []);
      closeSubmission('已取消本次断点上传，服务器上的未完成内容已清理。');
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setSubmissionError(pageErrorText(error, '取消断点上传失败，请稍后重试。'));
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  const stopWaitingForReceipt = () => {
    abortControllerRef.current?.abort();
    submittingRef.current = false;
    setSubmitting(false);
    setProgress(null);
    setCancelConfirm(false);
    setAbandonConfirm(false);
    if (uploadMode === 'resumable' && resumeState) {
      setResultUncertain(false);
      setCanOverrideUncertain(false);
      setSubmissionError('上传已暂停。已经上传的内容保存在服务器，文件和备注仍保留；点击“继续断点上传”即可只补传未完成的部分。');
      return;
    }
    setResultUncertain(true);
    setCanOverrideUncertain(false);
    setSubmissionError('已停止等待上传结果。服务器可能已经收到并保存本次提交，当前无法确认；请先重新读取回执，确认后再决定是否重交。本次文件与备注已保留。');
  };

  const readLatestReceipt = async () => {
    if (!selectedAssignment || !currentUser || checkingReceipt) return;
    setCheckingReceipt(true);
    setSubmissionError('');
    try {
      const latestSubmissions = await submissionsApi.list();
      const matches = latestSubmissions
        .filter(item => item.assignmentId === selectedAssignment.id && item.studentId === currentUser.id)
        .sort((a, b) => (parseDateTime(b.submittedAt)?.getTime() ?? 0) - (parseDateTime(a.submittedAt)?.getTime() ?? 0));
      const latest = matches[0];
      const baseline = baselineSubmissionRef.current;
      const receiptChanged = !!latest && (!baseline
        || latest.id !== baseline.id
        || latest.submittedAt !== baseline.submittedAt);
      if (receiptChanged) {
        setReceipt(latest);
        setReceiptNeedsRefresh(true);
        setResultUncertain(false);
        setCanOverrideUncertain(false);
        setProgress(100);
        setFiles([]);
        setFileIssues([]);
        setFileNotice('');
      } else if (latest) {
        setCanOverrideUncertain(true);
        setSubmissionError('已重新读取。当前服务端仍显示提交前的原回执，本次提交尚未被确认。若刚刚中止或断网，请稍候再次读取，避免服务器仍在保存时重复提交；确认不再等待后，才允许重新提交。');
      } else {
        setCanOverrideUncertain(true);
        setSubmissionError('已重新读取，服务端当前未找到这项作业的提交记录。若刚刚中止或断网，请稍候再次读取，避免服务端仍在保存时重复提交；确认未接收后，才允许重新提交。');
      }
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setCanOverrideUncertain(false);
      setSubmissionError(pageErrorText(error, '重新读取回执失败，请检查网络后重试。服务器状态仍未确认，请不要重复提交。'));
    } finally {
      setCheckingReceipt(false);
    }
  };

  const allowRetryAfterUncertainty = () => {
    if (!canOverrideUncertain) return;
    setResultUncertain(false);
    setCanOverrideUncertain(false);
    setAbandonConfirm(false);
    setSubmissionError('已结束回执核对并允许重新提交。请先检查本次文件与备注，确认无误后再提交。');
  };

  const statusConfig: Record<StudentSubmissionState, {
    label: string;
    dot: string;
    text: string;
  }> = {
    pending: {
      label: '待提交',
      dot: 'bg-[#3370FF]',
      text: 'text-[#3370FF]',
    },
    'submitted-open': {
      label: '已交 · 可替换',
      dot: 'bg-[#34C724]',
      text: 'text-[#1E7E34]',
    },
    'overdue-unsubmitted': {
      label: '已截止未交',
      dot: 'bg-[#F54A45]',
      text: 'text-[#C92A2A]',
    },
    'submitted-overdue': {
      label: '已交 · 已截止',
      dot: 'bg-[#8F959E]',
      text: 'text-[#646A73]',
    },
    'deadline-invalid': {
      label: '时间待确认',
      dot: 'bg-[#FF8800]',
      text: 'text-[#B25E09]',
    },
  };

  const filterOptions: { key: StudentFilter; label: string; count: number }[] = [
    { key: 'all', label: '全部作业', count: stats.total },
    { key: 'pending', label: '待提交', count: stats.pending },
    { key: 'submitted', label: '已提交', count: stats.submitted },
    { key: 'overdue', label: '已截止未交', count: stats.overdue },
  ];

  return (
    <div className="mx-auto max-w-5xl p-4 sm:p-6">
      <div className="mb-5">
        <h1 className="text-2xl font-semibold text-[#1F2329]">我的作业</h1>
        <p className="mt-1 text-sm text-[#646A73]">查看完整要求、提交作业并下载自己的回执</p>
      </div>

      {pageNotice && (
        <div
          role="status"
          aria-live="polite"
          className="flat-notice-enter mb-4 flex items-start justify-between gap-3 rounded-md border border-[#E8F0FF] bg-[#F5F8FF] px-4 py-3 text-sm text-[#245BDB]"
        >
          <span>{pageNotice}</span>
          <button
            type="button"
            onClick={() => setPageNotice('')}
            className="rounded p-1 hover:bg-[#E8F0FF]"
            aria-label="关闭页面提示"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      )}

      {latestPendingResume && latestPendingAssignment && !submitOpen && (
        <div
          role="status"
          className="mb-4 flex flex-col gap-3 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] p-4 text-sm text-[#B25E09] sm:flex-row sm:items-center sm:justify-between"
        >
          <div className="flex min-w-0 items-start gap-2">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <div>
              <p className="font-medium">有未完成的断点上传：{latestPendingAssignment.title}</p>
              <p className="mt-1 text-xs">
                {latestPendingResume.files.length} 个文件，最后更新于 {formatDateTime(new Date(latestPendingResume.updatedAt).toISOString())}。刷新后需要重新选择原来的整批文件。
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => openResumeUpload(latestPendingResume)}
            className="flat-btn-primary min-h-10 shrink-0 px-4"
          >
            重新选择并继续
          </button>
        </div>
      )}

      <div className="mb-6 flex flex-wrap items-center gap-x-6 gap-y-1 border-b border-[#EFF0F1]" aria-label="按提交状态筛选作业">
        {filterOptions.map(option => {
          const selected = activeFilter === option.key;
          return (
            <button
              key={option.key}
              type="button"
              aria-pressed={selected}
              onClick={() => setActiveFilter(option.key)}
              className={`relative -mb-px inline-flex min-h-11 items-center gap-1.5 px-0.5 text-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 ${
                selected
                  ? 'font-medium text-[#3370FF]'
                  : 'text-[#646A73] hover:text-[#1F2329]'
              }`}
            >
              {selected && (
                <motion.span
                  layoutId="student-filter-underline"
                  className="absolute -bottom-px left-0 right-0 h-0.5 rounded-full bg-[#3370FF]"
                  transition={SPRING_SNAPPY}
                  aria-hidden="true"
                />
              )}
              <span>{option.label}</span>
              <span className={`tabular-nums ${selected ? 'text-[#3370FF]' : 'text-[#8F959E]'}`}>{option.count}</span>
            </button>
          );
        })}
      </div>

      {courseGroups.length === 0 ? (
        <div className="rounded-lg border border-dashed border-[#DEE0E3] bg-white p-12 text-center">
          <FileText className="mx-auto mb-3 h-12 w-12 text-[#C9CDD4]" aria-hidden="true" />
          <p className="text-[#646A73]">
            {activeFilter === 'all' ? '暂无作业' : '当前筛选下没有作业'}
          </p>
          <p className="mt-1 text-sm text-[#8F959E]">
            {activeFilter === 'all' ? '老师布置作业后会显示在这里。' : '可切换上方状态查看全部作业。'}
          </p>
        </div>
      ) : (
        <div className="space-y-5">
          {courseGroups.map(({ course, items }) => (
            <section key={course.id} aria-labelledby={`course-${course.id}`}>
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <h2 id={`course-${course.id}`} className="text-sm font-semibold text-[#1F2329]">{course.name}</h2>
                <span className="rounded bg-[#F5F6F7] px-2 py-0.5 text-xs text-[#646A73]">
                  {course.semester}
                </span>
                <span className="text-xs text-[#8F959E]">{items.length} 项作业</span>
              </div>
              <div className="overflow-hidden rounded-lg border border-[#DEE0E3] bg-white divide-y divide-[#EFF0F1]">
                {items.map(({ assignment, submission, deadlineMs, state }, index) => {
                  const config = statusConfig[state];
                  const canSubmit = canSubmitInState(state);
                  const isSubmitted = !!submission;
                  const isSoon = state === 'pending'
                    && deadlineMs !== null
                    && deadlineMs > nowMs
                    && deadlineMs - nowMs < THREE_DAYS_MS;
                  const allowedSummary = assignment.allowedFileTypes.includes('*')
                    ? '不限格式'
                    : assignment.allowedFileTypes.join(' / ') || '未设置';
                  return (
                    <motion.article
                      key={assignment.id}
                      initial={{ opacity: 0, y: 5 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ duration: 0.18, ease: EASE_OUT, delay: Math.min(index * 0.03, 0.18) }}
                      className="px-4 py-3 transition-colors hover:bg-[#FAFBFC]"
                    >
                      <div className="flex flex-col gap-2.5 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
                            <h3 className="text-[15px] font-medium text-[#1F2329]">{assignment.title}</h3>
                            <span className={`inline-flex items-center gap-1.5 text-xs ${config.text}`}>
                              <LiveStatusDot colorClass={config.dot} pulse={state === 'pending'} />
                              {config.label}
                            </span>
                            {isSoon && (
                              <span className="text-xs font-medium text-[#B25E09]">
                                {formatRemainingTime(deadlineMs, nowMs)}
                              </span>
                            )}
                          </div>

                          {assignment.content && (
                            <p className="mt-0.5 truncate text-xs leading-5 text-[#646A73]" title={assignment.content}>
                              {assignment.content}
                            </p>
                          )}

                          <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs tabular-nums text-[#8F959E]">
                            <span className="inline-flex items-center gap-1 text-[#646A73]">
                              <Clock className="h-3.5 w-3.5 text-[#8F959E]" aria-hidden="true" />
                              截止 {formatDateTime(assignment.deadline)}
                            </span>
                            <span>{allowedSummary}</span>
                            <span>单件 ≤ {assignment.maxFileSizeMB} MiB</span>
                            {assignment.maxFiles !== undefined && (
                              <span>最多 {assignment.maxFiles} 件</span>
                            )}
                          </div>
                        </div>

                        <div className="flex shrink-0 items-center gap-1.5">
                          {canSubmit && (
                            <button
                              type="button"
                              onClick={() => setDetailsAssignmentId(assignment.id)}
                              className="inline-flex min-h-9 items-center justify-center rounded-md px-2.5 py-1.5 text-xs font-medium text-[#646A73] transition-colors hover:bg-[#F2F3F5] hover:text-[#1F2329] focus:outline-none focus:ring-2 focus:ring-[#3370FF]/20"
                            >
                              查看要求
                            </button>
                          )}
                          {canSubmit ? (
                            <button
                              type="button"
                              onClick={() => openSubmit(assignment)}
                              className="flat-btn-primary !min-h-9 gap-1.5 px-3.5 text-xs sm:text-sm"
                            >
                              <Upload className="h-3.5 w-3.5" aria-hidden="true" />
                              {isSubmitted ? '替换提交' : '提交作业'}
                            </button>
                          ) : (
                            <button
                              type="button"
                              onClick={() => setDetailsAssignmentId(assignment.id)}
                              className="flat-btn-secondary !min-h-9 gap-1.5 px-3 text-xs sm:text-sm"
                            >
                              <FileText className="h-3.5 w-3.5" aria-hidden="true" />
                              {isSubmitted ? '查看回执' : '查看要求'}
                            </button>
                          )}
                        </div>
                      </div>

                      {submission && (
                        <div className="mt-2.5">
                          <SubmissionReceiptView
                            submission={submission}
                            onDownload={downloadFile}
                            downloadingKey={downloadingKey}
                            compact
                          />
                        </div>
                      )}
                    </motion.article>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      )}

      {/* 完整、只读的作业要求与当前回执 */}
      <Dialog.Root
        open={!!detailsAssignment}
        onOpenChange={open => { if (!open) setDetailsAssignmentId(null); }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 flex max-h-[90svh] w-[calc(100vw-2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden">
            <div className="flex items-start justify-between gap-3 border-b border-[#EFF0F1] p-5">
              <div>
                <Dialog.Title className="text-lg font-semibold text-[#1F2329]">
                  {detailsAssignment?.title || '作业要求'}
                </Dialog.Title>
                <Dialog.Description className="mt-1 text-sm text-[#646A73]">
                  截止时间：{formatDateTime(detailsAssignment?.deadline)}
                </Dialog.Description>
              </div>
              <Dialog.Close
                className="flex min-h-10 min-w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]"
                aria-label="关闭作业要求"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </Dialog.Close>
            </div>
            <div className="overflow-y-auto p-5">
              {detailsAssignment && (() => {
                const state = getState(detailsAssignment);
                const submission = getMySubmission(detailsAssignment.id);
                return (
                  <div className="space-y-4">
                    <div>
                      <h3 className="text-sm font-medium text-[#1F2329]">完整要求</h3>
                      <p className="mt-2 whitespace-pre-wrap break-words text-sm leading-6 text-[#646A73]">
                        {detailsAssignment.content || '教师未填写额外要求。'}
                      </p>
                    </div>
                    <div className="rounded-md border border-[#EFF0F1] bg-[#FAFBFC] p-3.5 text-xs text-[#646A73]">
                      <div className="flex flex-wrap items-center gap-1.5 tabular-nums">
                        <span className="inline-flex items-center gap-1 rounded border border-[#DEE0E3] bg-white px-2 py-0.5 font-medium text-[#1F2329]">
                          {statusConfig[state].label}
                        </span>
                        {submissionRuleLabels(detailsAssignment).map(label => (
                          <span key={label} className="rounded border border-[#EFF0F1] bg-white px-2 py-0.5">
                            {label}
                          </span>
                        ))}
                      </div>
                      <p className="mt-2 leading-5 text-[#8F959E]">
                        截止时刻前（含截止时刻）可提交；最终以服务器收到完整提交并校验时间为准。
                      </p>
                    </div>
                    {submission ? (
                      <SubmissionReceiptView
                        submission={submission}
                        onDownload={downloadFile}
                        downloadingKey={downloadingKey}
                      />
                    ) : (
                      <div className="rounded-md border border-[#EFF0F1] bg-[#FAFBFC] p-4 text-sm text-[#646A73]">
                        当前没有已保存的提交回执。
                      </div>
                    )}
                    {state === 'deadline-invalid' && (
                      <p role="alert" className="rounded-md border border-[#FFE2C2] bg-[#FFF7ED] p-3 text-sm text-[#B25E09]">
                        截止时间无法读取，已禁用提交。请刷新页面；若问题持续，请联系教师。
                      </p>
                    )}
                  </div>
                );
              })()}
            </div>
            <div className="flex justify-end border-t border-[#EFF0F1] p-4">
              <Dialog.Close className="flat-btn-secondary px-4">
                关闭
              </Dialog.Close>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* 提交/替换弹窗 */}
      <Dialog.Root
        open={submitOpen}
        onOpenChange={open => {
          if (!open) requestCloseSubmission();
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/40" />
          <Dialog.Content
            className="flat-dialog fixed left-1/2 top-1/2 z-50 flex max-h-[92svh] w-[calc(100vw-1rem)] max-w-xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden sm:w-[calc(100vw-2rem)]"
            onInteractOutside={event => {
              if (submitting) event.preventDefault();
            }}
          >
            <div className="flex items-start justify-between gap-3 border-b border-[#EFF0F1] p-4 sm:p-5">
              <div className="min-w-0">
                <Dialog.Title className="text-lg font-semibold text-[#1F2329]">
                  {receipt ? '提交回执' : existingSubmission ? '替换全部提交' : '提交作业'}
                </Dialog.Title>
                <Dialog.Description className="mt-1 truncate text-sm text-[#646A73]">
                  {receipt ? '提交已完成，以下结果由服务器保存' : selectedAssignment?.title}
                </Dialog.Description>
              </div>
              <button
                type="button"
                onClick={requestCloseSubmission}
                className="flex min-h-10 min-w-10 shrink-0 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]"
                aria-label={submitting ? '停止上传并查看处理选项' : '关闭提交窗口'}
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto p-4 sm:p-5">
              {receipt ? (
                <div className="py-2">
                  <div className="mb-5 text-center">
                    <AnimatedCheckmark className="mx-auto mb-3 h-14 w-14 text-[#34C724]" />
                    <h3 className="text-lg font-medium text-[#1E7E34]">提交已完成</h3>
                    <p className="mt-1 text-sm text-[#646A73]">请保留以下回执。</p>
                  </div>
                  <SubmissionReceiptView
                    submission={receipt}
                    onDownload={downloadFile}
                    downloadingKey={downloadingKey}
                  />
                </div>
              ) : selectedAssignment && (
                <div className="space-y-4">
                  {!canSubmitInState(getState(selectedAssignment)) && (
                    <div role="alert" className="rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">
                      当前已不能重新提交。请查看完整要求或已保存回执；最终状态以服务器判定为准。
                    </div>
                  )}
                  <div className="rounded-md border border-[#EFF0F1] bg-[#FAFBFC] px-3.5 py-2.5">
                    <p className="whitespace-pre-wrap break-words text-sm leading-5 text-[#1F2329] line-clamp-3">
                      {selectedAssignment.content || '教师未填写额外要求。'}
                    </p>
                    <div className="mt-2 flex flex-wrap items-center gap-1.5 text-xs tabular-nums text-[#646A73]">
                      <span className="inline-flex items-center gap-1 rounded border border-[#EFF0F1] bg-white px-2 py-0.5 text-[#1F2329]">
                        <Clock className="h-3 w-3 text-[#8F959E]" aria-hidden="true" />
                        截止 {formatDateTime(selectedAssignment.deadline)}
                      </span>
                      {submissionRuleLabels(selectedAssignment).map(label => (
                        <span key={label} className="rounded border border-[#EFF0F1] bg-white px-2 py-0.5">
                          {label}
                        </span>
                      ))}
                    </div>
                    {(selectedAssignment.maxTotalBytes === undefined
                      || selectedAssignment.maxFiles === undefined
                      || selectedAssignment.maxCommentChars === undefined) && (
                      <p className="mt-1.5 text-xs text-[#8F959E]">
                        文件数量、总大小或备注上限以服务器最终校验为准。
                      </p>
                    )}
                  </div>

                  {existingSubmission && (
                    <div className="rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-xs text-[#B25E09]">
                      <div className="flex items-start gap-2">
                        <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                        <span>
                          <span className="font-medium">替换提交提醒：</span>
                          成功后将替换原 {existingSubmission.files.length} 个文件及备注，旧文件不会保留。
                        </span>
                      </div>
                    </div>
                  )}

                  {resumeState && (
                    <div className="rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2.5 text-xs text-[#B25E09]">
                      <p className="font-medium text-sm">检测到未完成的断点上传</p>
                      <p className="mt-1 leading-5">
                        服务器已保留上次上传的部分内容。请重新选择原来的 {resumeState.files.length} 个文件，核对一致后将自动只补传未完成的部分。
                      </p>
                    </div>
                  )}

                  <div>
                    <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                      <label htmlFor="submission-files" className="text-sm font-medium text-[#1F2329]">
                        {resumeState ? '重新选择原来的整批文件' : '本次提交文件'} <span className="text-[#F54A45]">*</span>
                      </label>
                      <span
                        aria-live="polite"
                        className={`text-xs tabular-nums ${
                          selectedUsage.countOverflow || selectedUsage.totalOverflow
                            ? 'font-medium text-[#C92A2A]'
                            : 'text-[#8F959E]'
                        }`}
                      >
                        已选 {selectedUsage.fileCount}
                        {selectedPolicy?.maxFiles !== undefined && ` / ${selectedPolicy.maxFiles}`} 件 ·{' '}
                        {formatByteSize(selectedUsage.totalBytes)}
                        {selectedPolicy?.maxTotalBytes !== undefined
                          && ` / ${formatByteSize(selectedPolicy.maxTotalBytes)}`}
                      </span>
                    </div>

                    <motion.button
                      type="button"
                      id="submission-files"
                      aria-describedby="submission-file-hint submission-file-feedback"
                      onClick={() => fileInputRef.current?.click()}
                      onDragEnter={event => { event.preventDefault(); setDragActive(true); }}
                      onDragOver={event => { event.preventDefault(); setDragActive(true); }}
                      onDragLeave={event => {
                        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragActive(false);
                      }}
                      onDrop={handleDrop}
                      disabled={submitting || verifyingResumeFiles}
                      animate={{ scale: dragActive ? 1.01 : 1 }}
                      transition={SPRING_SNAPPY}
                      className={`w-full rounded-lg border border-dashed transition-colors focus:outline-none focus:ring-2 focus:ring-[#3370FF]/20 focus:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-60 ${
                        dragActive
                          ? 'border-[#3370FF] bg-[#F5F8FF]'
                          : 'border-[#D0D3D6] bg-[#FAFBFC] hover:border-[#8F959E] hover:bg-[#F5F6F7]'
                      } ${
                        files.length > 0 && !resumeState
                          ? 'flex items-center justify-between gap-3 px-3.5 py-2.5 text-left'
                          : 'flex min-h-[104px] flex-col items-center justify-center px-4 py-4 text-center'
                      }`}
                    >
                      {files.length > 0 && !resumeState ? (
                        <>
                          <span className="inline-flex items-center gap-2 text-sm font-medium text-[#1F2329]">
                            <Upload className="h-4 w-4 text-[#3370FF]" aria-hidden="true" />
                            继续添加或拖放文件
                          </span>
                          <span id="submission-file-hint" className="text-xs text-[#8F959E]">
                            支持多选，自动识别大文件断点续传
                          </span>
                        </>
                      ) : (
                        <>
                          <motion.span
                            className="mb-1.5 inline-flex"
                            animate={{ y: dragActive ? -2 : 0, scale: dragActive ? 1.06 : 1 }}
                            transition={SPRING_SNAPPY}
                            aria-hidden="true"
                          >
                            <Upload className="h-6 w-6 text-[#3370FF]" />
                          </motion.span>
                          <span className="text-sm font-medium text-[#1F2329]">
                            {verifyingResumeFiles
                              ? '正在核对原文件…'
                              : resumeState
                                ? '重新选择断点记录中的全部文件'
                                : '选择文件或拖放到这里'}
                          </span>
                          <span id="submission-file-hint" className="mt-0.5 text-xs text-[#8F959E]">
                            {resumeState
                              ? '必须与上次记录逐项一致；核对后自动补传未完成部分'
                              : '支持多选；系统按文件大小自动选择快速直传或断点续传'}
                          </span>
                        </>
                      )}
                    </motion.button>
                    <input
                      ref={fileInputRef}
                      type="file"
                      multiple
                      className="hidden"
                      onChange={handleFileSelect}
                      disabled={submitting || verifyingResumeFiles}
                      accept={selectedAssignment.allowedFileTypes.includes('*')
                        ? undefined
                        : selectedAssignment.allowedFileTypes.join(',')}
                      tabIndex={-1}
                    />

                    <div id="submission-file-feedback" aria-live="polite">
                      {fileNotice && <p className="mt-1.5 text-xs text-[#646A73]">{fileNotice}</p>}
                      {(selectedUsage.countOverflow || selectedUsage.totalOverflow) && selectedBlockingError && (
                        <p role="alert" className="mt-1.5 text-xs font-medium text-[#C92A2A]">{selectedBlockingError}</p>
                      )}
                      {resumeMatchError && (
                        <p role="alert" className="mt-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-2.5 text-xs font-medium text-[#C92A2A]">
                          {resumeMatchError}
                        </p>
                      )}
                      {fileIssues.length > 0 && (
                        <div className="mt-2 space-y-1 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] p-2.5" role="status">
                          {fileIssues.map((issue, index) => (
                            <p key={`${issue.fileName}-${issue.kind}-${index}`} className="flex gap-1.5 text-xs text-[#B25E09]">
                              <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                              <span><span className="font-medium">{issue.fileName}</span>：{issue.reason}</span>
                            </p>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>

                  {files.length > 0 && (
                    <div>
                      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                        <h3 className="text-xs font-medium text-[#646A73]">
                          本次提交清单（{files.length} 个文件）
                        </h3>
                        <span
                          className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-medium ${
                            uploadMode === 'resumable'
                              ? 'bg-[#E8F0FF] text-[#245BDB]'
                              : 'bg-[#F5F6F7] text-[#646A73]'
                          }`}
                        >
                          {uploadMode === 'resumable'
                            ? '系统已自动启用断点续传（支持暂停与续传）'
                            : '系统将使用快速直传'}
                        </span>
                      </div>
                      <ul className="max-h-40 divide-y divide-[#EFF0F1] overflow-y-auto rounded-md border border-[#DEE0E3] bg-white">
                        {files.map((file, index) => (
                          <li
                            key={`${file.name}-${file.size}-${file.lastModified}-${index}`}
                            className="flex items-center gap-2 px-3 py-1.5 transition-colors hover:bg-[#FAFBFC]"
                          >
                            <Paperclip className="h-3.5 w-3.5 shrink-0 text-[#3370FF]" aria-hidden="true" />
                            <span className="min-w-0 flex-1 truncate text-[13px] text-[#1F2329]" title={file.name}>
                              {file.name}
                            </span>
                            <span className="shrink-0 text-xs tabular-nums text-[#8F959E]">
                              {formatByteSize(file.size)}
                            </span>
                            <button
                              type="button"
                              onClick={() => removeFile(index)}
                              disabled={submitting}
                              className="flex h-7 w-7 shrink-0 items-center justify-center rounded text-[#8F959E] transition-colors hover:bg-[#FFF2F1] hover:text-[#C92A2A] active:scale-95 disabled:opacity-50"
                              aria-label={`从本次提交中移除 ${file.name}`}
                            >
                              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                            </button>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}

                  <div>
                    <div className="mb-1 flex items-center justify-between gap-2">
                      <label htmlFor="submission-comment" className="text-sm font-medium text-[#1F2329]">
                        本次备注（可选）
                      </label>
                      {selectedPolicy?.maxCommentChars !== undefined && (
                        <span
                          id="submission-comment-help"
                          className={`text-xs tabular-nums ${selectedUsage.commentOverflow ? 'font-medium text-[#C92A2A]' : 'text-[#8F959E]'}`}
                        >
                          {selectedUsage.commentLength} / {selectedPolicy.maxCommentChars} 字
                        </span>
                      )}
                    </div>
                    <textarea
                      id="submission-comment"
                      value={comment}
                      onChange={event => {
                        setComment(event.target.value);
                        setSubmissionError('');
                      }}
                      aria-invalid={selectedUsage.commentOverflow || undefined}
                      aria-describedby={selectedPolicy?.maxCommentChars !== undefined ? 'submission-comment-help' : undefined}
                      placeholder={existingSubmission ? '填写补充说明；提交成功后将替换旧备注。' : '填写作业说明或补充内容（可选）'}
                      rows={2}
                      disabled={submitting}
                      className="flat-textarea"
                    />
                    {selectedUsage.commentOverflow && (
                      <p role="alert" className="mt-1 text-xs font-medium text-[#C92A2A]">
                        备注超过 {selectedPolicy?.maxCommentChars} 字，请删减后再提交。
                      </p>
                    )}
                  </div>

                  <p className="text-xs leading-5 text-[#8F959E]">
                    截止时刻前可提交；最终以服务器保存结果为准。
                  </p>

                  {submitting && (
                    <div className="rounded-md border border-[#E8F0FF] bg-[#F5F8FF] p-3" aria-live="polite">
                      <div className="flex items-center justify-between text-sm text-[#245BDB]">
                        <span>
                          {progress === 100
                            ? '服务器正在校验并保存…'
                            : uploadMode === 'resumable'
                              ? progress === null
                                ? '断点上传处理中…'
                                : `断点上传 ${progress}%`
                              : progress === null
                                ? '正在上传…'
                                : `正在上传 ${progress}%`}
                        </span>
                        {progress !== null && <span>{progress}%</span>}
                      </div>
                      <div
                        className="mt-2 h-2 overflow-hidden rounded-full bg-[#E8F0FF]"
                        role="progressbar"
                        aria-label="上传进度"
                        aria-valuemin={0}
                        aria-valuemax={100}
                        aria-valuenow={progress ?? undefined}
                      >
                        <div
                          className={`h-full rounded-full bg-[#3370FF] transition-[width] duration-300 ease-out ${progress === null ? 'w-1/3 animate-pulse' : ''}`}
                          style={progress === null ? undefined : { width: `${progress}%` }}
                        />
                      </div>
                      {uploadMode === 'resumable' && resumableBytes && (
                        <p className="mt-2 text-xs text-[#245BDB]">
                          服务器已接收 {formatByteSize(resumableBytes.uploaded)} / {formatByteSize(resumableBytes.total)}；尚未完成的部分会在继续时自动补传。
                        </p>
                      )}
                    </div>
                  )}

                  {submissionError && (
                    <div role="alert" className="whitespace-pre-wrap rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">
                      {submissionError}
                    </div>
                  )}
                </div>
              )}
            </div>

            <div className="border-t border-[#EFF0F1] bg-white p-4">
              {cleanupResumeConfirm ? (
                <div role="alertdialog" aria-label="确认取消断点上传" className="rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3">
                  <p className="text-sm text-[#C92A2A]">取消会删除服务器上本次未完成上传保存的全部内容，且不能恢复。已完成的作业提交不会被删除。</p>
                  <div className="mt-3 flex flex-col gap-2 sm:flex-row">
                    <button
                      type="button"
                      autoFocus
                      onClick={() => setCleanupResumeConfirm(false)}
                      className="flat-btn-danger flex-1 px-3"
                    >
                      保留断点并返回
                    </button>
                    <button
                      type="button"
                      onClick={() => { void cancelResumeAndCleanup(); }}
                      disabled={submitting}
                      className="min-h-11 flex-1 rounded-md bg-[#F54A45] px-3 py-2 text-sm text-white hover:bg-[#C92A2A] disabled:opacity-50"
                    >
                      确认取消并清理
                    </button>
                  </div>
                </div>
              ) : cancelConfirm ? (
                <div role="alertdialog" aria-label="确认取消上传" className="rounded-md border border-[#FFE2C2] bg-[#FFF7ED] p-3">
                  <p className="text-sm text-[#B25E09]">
                    {uploadMode === 'resumable' && resumeState
                      ? '暂停后已上传的部分会保留在服务器，当前文件与备注也不会清空；之后可继续上传，刷新后需重新选择原文件。'
                      : '停止等待后，服务器可能已经收到或仍会保存本次提交，结果并不确定。文件与备注会继续保留，请在窗口内重新读取回执后再决定是否重交。'}
                  </p>
                  <div className="mt-3 flex gap-2">
                    <button
                      type="button"
                      autoFocus
                      onClick={() => setCancelConfirm(false)}
                      className="flat-btn-secondary flex-1 px-3 text-[#B25E09]"
                    >
                      继续上传
                    </button>
                    <button
                      type="button"
                      onClick={stopWaitingForReceipt}
                      className="min-h-11 flex-1 rounded-md bg-[#FF8800] px-3 py-2 text-sm text-white hover:bg-[#B25E09]"
                    >
                      停止等待并保留文件
                    </button>
                  </div>
                </div>
              ) : abandonConfirm ? (
                <div role="alertdialog" aria-label="确认放弃本次文件" className="rounded-md border border-[#FFE2C2] bg-[#FFF7ED] p-3">
                  <p className="text-sm text-[#B25E09]">
                    {resumeState
                      ? '关闭窗口不会清理服务器上已上传的部分；页面会保留继续上传入口，可重新选择原文件继续。确定关闭吗？'
                      : '关闭窗口会丢弃本次已选文件与备注，之后只能从服务端回执核对提交结果。确定放弃吗？'}
                  </p>
                  <div className="mt-3 flex flex-col gap-2 sm:flex-row">
                    <button
                      type="button"
                      autoFocus
                      onClick={() => setAbandonConfirm(false)}
                      className="flat-btn-secondary flex-1 px-3 text-[#B25E09]"
                    >
                      返回继续核对
                    </button>
                    <button
                      type="button"
                      onClick={() => closeSubmission()}
                      className="min-h-11 flex-1 rounded-md bg-[#F54A45] px-3 py-2 text-sm text-white hover:bg-[#C92A2A]"
                    >
                      确认放弃并关闭
                    </button>
                  </div>
                </div>
              ) : resultUncertain ? (
                <div className="space-y-2">
                  <div className="flex flex-col gap-2 sm:flex-row">
                    <button
                      type="button"
                      onClick={readLatestReceipt}
                      disabled={checkingReceipt}
                      className="flat-btn-primary flex-1 px-4"
                    >
                      {checkingReceipt && <span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />}
                      {checkingReceipt ? '正在读取回执…' : '重新读取回执'}
                    </button>
                    {canOverrideUncertain && (
                      <button
                        type="button"
                        onClick={allowRetryAfterUncertainty}
                        className="flat-btn-secondary flex-1 px-4 text-[#B25E09]"
                      >
                        确认未接收，允许重新提交
                      </button>
                    )}
                  </div>
                  <button
                    type="button"
                    onClick={() => closeSubmission()}
                    className="flat-btn-secondary w-full px-4"
                  >
                    放弃本次文件并关闭
                  </button>
                </div>
              ) : receipt ? (
                <button
                  type="button"
                  onClick={() => closeSubmission()}
                  className="flat-btn-primary w-full px-4"
                >
                  关闭
                </button>
              ) : (
                <div className="space-y-2">
                  {resumeState && !submitting && (
                    <button
                      type="button"
                      onClick={() => setCleanupResumeConfirm(true)}
                      className="flat-btn-danger min-h-10 w-full px-3 text-xs"
                    >
                      取消本次续传并清理服务器暂存内容
                    </button>
                  )}
                  <div className="flex gap-2">
                    <button
                      type="button"
                      onClick={requestCloseSubmission}
                      className="flat-btn-secondary flex-1 px-4"
                    >
                      {submitting ? (uploadMode === 'resumable' ? '暂停上传' : '取消上传') : '取消'}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        if (uploadMode === 'resumable') void handleResumableSubmit();
                        else void handleSubmit();
                      }}
                      disabled={
                        submitting
                        || verifyingResumeFiles
                        || !selectedAssignment
                        || files.length === 0
                        || selectedBlockingError !== null
                        || !canSubmitInState(getState(selectedAssignment))
                        || (!!resumeState && files.length !== resumeState.files.length)
                      }
                      className="flat-btn-primary flex-1 px-4"
                    >
                      {submitting ? (
                        <>
                          <span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />
                          {uploadMode === 'resumable' ? '断点上传中…' : '提交中…'}
                        </>
                      ) : (
                        <>
                          <Send className="h-4 w-4" aria-hidden="true" />
                          {resumeState
                            ? '继续断点上传'
                            : existingSubmission
                              ? '确认替换全部'
                              : '确认提交'}
                        </>
                      )}
                    </button>
                  </div>
                </div>
              )}
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </div>
  );
}
