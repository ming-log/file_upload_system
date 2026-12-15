import { Fragment, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  ChevronRight,
  ClipboardList,
  Clock,
  Download,
  Edit2,
  Eye,
  FileText,
  Paperclip,
  Plus,
  Search,
  Trash2,
  Users,
  X,
  XCircle,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import { motion } from 'motion/react';
import { useApp } from '../../context';
import {
  ApiError,
  archivesApi,
  isAuthExpiredError,
  overviewApi,
  submissionsApi,
} from '../../api';
import {
  SERVER_TIME_SYNCED_EVENT,
  formatDateTime,
  getCurrentTimeMs,
  parseDateTime,
  toDatetimeLocalValue,
} from '../../datetime';
import {
  ARCHIVE_DOWNLOAD_FAILURE_MESSAGE,
  ARCHIVE_DOWNLOAD_STARTED_MESSAGE,
  SUBMISSION_DOWNLOAD_FAILURE_MESSAGE,
  SUBMISSION_DOWNLOAD_STARTED_MESSAGE,
  startArchiveDownload,
  startSubmissionDownload,
} from '../../nativeDownload';
import type {
  Assignment, AssignmentArchive, AssignmentRosterResponse, Submission, SubmittedFile,
} from '../../types';
import { FILE_TYPE_OPTIONS } from '../../types';
import { ExportJobsDialog } from './ExportJobsDialog';
import { AssignmentArchivePanel } from '../archive/AssignmentArchivePanel';
import { useAssignmentArchives } from '../archive/useAssignmentArchives';
import {
  archiveHidesOriginalAttachments,
  archiveLocksAssignmentEditing,
  archiveStatusLabel,
  canDownloadArchive,
} from '../archive/archive';
import { LiveStatusDot, SPRING_SNAPPY } from '../ui/motion-primitives';
import {
  matchesAssignmentSearch,
  missingRosterCsv,
  resolveAssignmentDeadlineForSave,
  toggleExclusiveAllowedType,
  validateAssignmentSize,
} from './assignmentManagement';

interface AssignmentForm {
  title: string;
  content: string;
  courseId: string;
  allowedFileTypes: string[];
  maxFileSizeMB: number;
  deadline: string;
}

type RosterFilter = 'all' | 'submitted' | 'missing';

const emptyForm: AssignmentForm = {
  title: '',
  content: '',
  courseId: '',
  allowedFileTypes: ['.pdf', '.docx'],
  maxFileSizeMB: 20,
  deadline: '',
};

function formatFileSize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function useCurrentTime(intervalMs = 30_000) {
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
  return nowMs;
}

function AssignmentStatus({ deadline, nowMs }: { deadline: string; nowMs: number }) {
  const parsed = parseDateTime(deadline);
  if (!parsed) {
    return (
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-xs text-[#B25E09]">
        <LiveStatusDot colorClass="bg-[#FF8800]" />时间异常
      </span>
    );
  }
  const diff = parsed.getTime() - nowMs;
  if (diff < 0) {
    return (
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-xs text-[#C92A2A]">
        <LiveStatusDot colorClass="bg-[#F54A45]" />已截止
      </span>
    );
  }
  if (diff <= 3 * 24 * 60 * 60 * 1000) {
    return (
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-xs text-[#B25E09]">
        <LiveStatusDot colorClass="bg-[#FF8800]" pulse />即将截止
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-xs text-[#1E7E34]">
      <LiveStatusDot colorClass="bg-[#34C724]" pulse />进行中
    </span>
  );
}

function LateStatus({ submission, assignment }: {
  submission: Submission;
  assignment: Assignment;
}) {
  const submittedAt = parseDateTime(submission.submittedAt);
  const deadline = parseDateTime(assignment.deadline);
  const late = !!(submittedAt && deadline && submittedAt.getTime() > deadline.getTime());
  return late ? (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-xs font-medium text-[#B25E09]">
      <span className="flat-status-dot bg-[#FF8800]" aria-hidden="true" />已提交（迟交）
    </span>
  ) : (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-xs font-medium text-[#1E7E34]">
      <span className="flat-status-dot bg-[#34C724]" aria-hidden="true" />已提交
    </span>
  );
}

function errorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) return error.message || fallback;
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

export function AssignmentsPage() {
  const {
    currentUser,
    classes,
    courses,
    assignments,
    addAssignment,
    updateAssignment,
    deleteAssignment,
    selectedAssignmentId,
    navigate,
  } = useApp();
  const nowMs = useCurrentTime();

  const isAdmin = currentUser?.role === 'admin';
  const myCourses = useMemo(() => (
    isAdmin
      ? courses
      : courses.filter(course => course.teacherId === currentUser?.id)
  ), [courses, currentUser?.id, isAdmin]);
  const myAssignments = useMemo(
    () => assignments.filter(assignment => myCourses.some(course => course.id === assignment.courseId)),
    [assignments, myCourses],
  );

  const [editOpen, setEditOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [form, setForm] = useState<AssignmentForm>(emptyForm);
  const [formError, setFormError] = useState('');
  const [saving, setSaving] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState('');
  const [deleting, setDeleting] = useState(false);
  const [search, setSearch] = useState('');
  const [rosterSearch, setRosterSearch] = useState('');
  const [rosterFilter, setRosterFilter] = useState<RosterFilter>('all');
  const [rosterPage, setRosterPage] = useState(1);
  const [rosterData, setRosterData] = useState<AssignmentRosterResponse | null>(null);
  const [rosterLoading, setRosterLoading] = useState(false);
  const [rosterError, setRosterError] = useState('');
  const [rosterRetry, setRosterRetry] = useState(0);
  const [exportScope, setExportScope] = useState<{ type: 'assignment' | 'course'; id: string; name: string } | null>(null);
  const [exportingMissing, setExportingMissing] = useState(false);
  const [downloadingKeys, setDownloadingKeys] = useState<ReadonlySet<string>>(() => new Set());
  const [downloadingArchiveIds, setDownloadingArchiveIds] = useState<ReadonlySet<string>>(() => new Set());
  const [pageNotice, setPageNotice] = useState('');
  const [rosterNotice, setRosterNotice] = useState('');

  const rosterTriggerRef = useRef<HTMLButtonElement | null>(null);
  const editTriggerRef = useRef<HTMLButtonElement | null>(null);
  const deleteTriggerRef = useRef<HTMLButtonElement | null>(null);
  const rosterAbortRef = useRef<AbortController | null>(null);
  const rosterRequestIdRef = useRef(0);
  const downloadLocksRef = useRef(new Set<string>());
  const archiveDownloadLocksRef = useRef(new Set<string>());

  const getCourseName = (courseId: string) =>
    assignments.find(item => item.courseId === courseId)?.courseName
    || courses.find(course => course.id === courseId)?.name
    || '未知课程';

  const getCreatorName = (assignment: Assignment) =>
    assignment.teacherName
    || courses.find(course => course.id === assignment.courseId)?.teacherName
    || '未知';

  const filteredAssignments = useMemo(() => myAssignments.filter(assignment => {
    if (matchesAssignmentSearch({
      title: assignment.title,
      courseName: getCourseName(assignment.courseId),
    }, search)) {
      return true;
    }
    if (isAdmin && search.trim()) {
      return getCreatorName(assignment).toLowerCase().includes(search.trim().toLowerCase());
    }
    return false;
  }), [myAssignments, search, courses, assignments, isAdmin]);

  const archiveTargets = useMemo(() => myAssignments
    .filter(assignment => {
      const deadlineMs = parseDateTime(assignment.deadline)?.getTime();
      return deadlineMs !== undefined && deadlineMs !== null && deadlineMs <= nowMs;
    })
    .map(assignment => ({ id: assignment.id, deadline: assignment.deadline })), [myAssignments, nowMs]);
  const archiveState = useAssignmentArchives(archiveTargets, {
    enabled: !!currentUser && !!currentUser.role,
  });
  const archiveTargetIds = useMemo(
    () => new Set(archiveTargets.map(target => target.id)),
    [archiveTargets],
  );

  const selectedAssignment = assignments.find(assignment => assignment.id === selectedAssignmentId)
    || (rosterData?.assignment.id === selectedAssignmentId ? rosterData.assignment : null);
  const selectedArchive = selectedAssignmentId
    ? archiveState.archives[selectedAssignmentId]
    : undefined;
  const selectedArchiveBlocked = archiveHidesOriginalAttachments(selectedArchive);
  const rosterSummary = rosterData?.summary || { studentCount: 0, submittedCount: 0, missingCount: 0 };
  const rosterItems = rosterData?.items || [];
  const rosterPagination = rosterData?.pagination || null;

  const selectedDeleteAssignment = assignments.find(assignment => assignment.id === deleteConfirm) || null;
  const selectedDeleteArchive = deleteConfirm ? archiveState.archives[deleteConfirm] : undefined;
  const editingAssignment = editingId ? assignments.find(assignment => assignment.id === editingId) : null;

  useEffect(() => {
    if (!selectedAssignmentId) {
      rosterAbortRef.current?.abort();
      rosterRequestIdRef.current += 1;
      setRosterData(null);
      setRosterLoading(false);
      setRosterError('');
      return;
    }
    const requestId = ++rosterRequestIdRef.current;
    rosterAbortRef.current?.abort();
    const controller = new AbortController();
    rosterAbortRef.current = controller;
    setRosterLoading(true);
    setRosterError('');
    const timer = window.setTimeout(() => {
      void overviewApi.assignmentRoster(selectedAssignmentId, {
        status: rosterFilter,
        search: rosterSearch,
        page: rosterPage,
        pageSize: 10,
      }, { signal: controller.signal })
        .then(data => {
          if (controller.signal.aborted || rosterRequestIdRef.current !== requestId) return;
          setRosterData(data);
          setRosterLoading(false);
        })
        .catch(error => {
          if (controller.signal.aborted || rosterRequestIdRef.current !== requestId) return;
          if (isAuthExpiredError(error)) return;
          setRosterError(errorMessage(error, '提交名单加载失败，请重试'));
          setRosterLoading(false);
        });
    }, rosterSearch.trim() ? 250 : 0);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [selectedAssignmentId, rosterFilter, rosterSearch, rosterPage, rosterRetry, currentUser?.id]);

  const downloadBlob = (blob: Blob, filename: string) => {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
  };

  const downloadFile = async (submissionId: string, file: SubmittedFile, studentName: string) => {
    if (!file.storageId) return;
    if (selectedArchiveBlocked) {
      setRosterNotice('作业已正式归档，原单附件下载入口已关闭；请使用归档 ZIP。');
      return;
    }
    const key = `${submissionId}:${file.storageId}`;
    if (downloadLocksRef.current.has(key)) return;
    downloadLocksRef.current.add(key);
    setDownloadingKeys(current => new Set(current).add(key));
    setRosterNotice('');
    try {
      const token = await submissionsApi.createFileDownloadToken(submissionId, file.storageId);
      startSubmissionDownload(token.url, {
        onError: () => setRosterNotice(SUBMISSION_DOWNLOAD_FAILURE_MESSAGE),
      });
      setRosterNotice(SUBMISSION_DOWNLOAD_STARTED_MESSAGE);
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setRosterNotice(errorMessage(error, `下载 ${studentName} 的 ${file.name} 失败，请稍后重试`));
    } finally {
      downloadLocksRef.current.delete(key);
      setDownloadingKeys(current => {
        const next = new Set(current);
        next.delete(key);
        return next;
      });
    }
  };

  const downloadArchive = async (
    archive: AssignmentArchive,
    target: 'page' | 'roster' = 'page',
  ) => {
    if (archiveDownloadLocksRef.current.has(archive.id)) return;
    if (!canDownloadArchive(archive, currentUser?.role || 'teacher', getCurrentTimeMs())) {
      const message = '归档下载权限已到期或当前不可下载，请刷新页面后联系管理员。';
      if (target === 'roster') setRosterNotice(message);
      else setPageNotice(message);
      return;
    }
    archiveDownloadLocksRef.current.add(archive.id);
    setDownloadingArchiveIds(current => new Set(current).add(archive.id));
    if (target === 'roster') setRosterNotice('');
    else setPageNotice('');
    try {
      const token = await archivesApi.downloadToken(archive.id);
      startArchiveDownload(token.url, {
        onError: () => {
          if (target === 'roster') setRosterNotice(ARCHIVE_DOWNLOAD_FAILURE_MESSAGE);
          else setPageNotice(ARCHIVE_DOWNLOAD_FAILURE_MESSAGE);
        },
      });
      if (target === 'roster') setRosterNotice(ARCHIVE_DOWNLOAD_STARTED_MESSAGE);
      else setPageNotice(ARCHIVE_DOWNLOAD_STARTED_MESSAGE);
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      const message = errorMessage(error, '归档下载失败，请稍后重试');
      if (target === 'roster') setRosterNotice(message);
      else setPageNotice(message);
    } finally {
      archiveDownloadLocksRef.current.delete(archive.id);
      setDownloadingArchiveIds(current => {
        const next = new Set(current);
        next.delete(archive.id);
        return next;
      });
    }
  };

  const openExport = (assignment: Assignment) => {
    if (archiveHidesOriginalAttachments(archiveState.archives[assignment.id])) {
      setPageNotice('该作业已正式归档，原临时导出入口已关闭；请下载归档 ZIP。');
      setRosterNotice('该作业已正式归档，原临时导出入口已关闭；请下载归档 ZIP。');
      return;
    }
    setPageNotice('');
    setRosterNotice('');
    setExportScope({ type: 'assignment', id: assignment.id, name: assignment.title });
  };

  const handleExportMissing = async () => {
    if (!selectedAssignment) return;
    const exportedAssignment = selectedAssignment;
    setExportingMissing(true);
    setRosterNotice('');
    try {
      // 搜索框条件不影响全班未交名单；逐页读完服务端结果，确保 CSV 覆盖完整名单。
      const missing: Array<{ studentId: string; name: string }> = [];
      let page = 1;
      let pageCount = 1;
      do {
        const data = await overviewApi.assignmentRoster(exportedAssignment.id, {
          status: 'missing',
          page,
          pageSize: 100,
        });
        missing.push(...data.items.map(item => ({
          studentId: item.student.studentId,
          name: item.student.name,
        })));
        pageCount = data.pagination.pageCount;
        page += 1;
      } while (page <= pageCount);
      const safeTitle = exportedAssignment.title.replace(/[\/:*?"<>|]+/g, '_').slice(0, 80) || '作业';
      const csv = missingRosterCsv(exportedAssignment.title, missing);
      downloadBlob(new Blob([csv], { type: 'text/csv;charset=utf-8' }), `${safeTitle}-未交名单.csv`);
      setRosterNotice(`已导出全班完整未交名单，共 ${missing.length} 条记录。`);
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setRosterNotice(errorMessage(error, '未交名单导出失败，请稍后重试。'));
    } finally {
      setExportingMissing(false);
    }
  };

  const openAdd = () => {
    setForm({ ...emptyForm, allowedFileTypes: [...emptyForm.allowedFileTypes], courseId: myCourses[0]?.id || '' });
    setEditingId(null);
    setFormError('');
    setEditOpen(true);
  };

  const openEdit = (assignment: Assignment, trigger: HTMLButtonElement) => {
    editTriggerRef.current = trigger;
    setForm({
      title: assignment.title,
      content: assignment.content,
      courseId: assignment.courseId,
      allowedFileTypes: assignment.allowedFileTypes.includes('*') ? ['*'] : [...assignment.allowedFileTypes],
      maxFileSizeMB: assignment.maxFileSizeMB,
      deadline: toDatetimeLocalValue(assignment.deadline),
    });
    setEditingId(assignment.id);
    setFormError('');
    setEditOpen(true);
  };

  const closeEdit = () => {
    if (saving) return;
    setEditOpen(false);
    setEditingId(null);
    setFormError('');
  };

  const toggleFileType = (type: string) => {
    setForm(current => ({
      ...current,
      allowedFileTypes: toggleExclusiveAllowedType(current.allowedFileTypes, type),
    }));
  };

  const handleSave = async () => {
    if (saving) return;
    if (!form.title.trim()) { setFormError('请输入作业标题'); return; }
    if (!form.content.trim()) { setFormError('请输入作业内容'); return; }
    if (!form.courseId) { setFormError('请选择关联课程'); return; }
    if (form.allowedFileTypes.length === 0) { setFormError('请至少选择一种文件类型'); return; }
    const originalDeadline = editingAssignment?.deadline ?? null;
    const deadlineResolution = resolveAssignmentDeadlineForSave({
      displayedValue: form.deadline,
      originalDeadline,
      originalDisplayedValue: originalDeadline ? toDatetimeLocalValue(originalDeadline) : '',
      nowMs: getCurrentTimeMs(),
      parseMs: value => parseDateTime(value)?.getTime() ?? null,
    });
    if (deadlineResolution.error) {
      setFormError(deadlineResolution.error);
      return;
    }
    const sizeError = validateAssignmentSize(form.maxFileSizeMB);
    if (sizeError) { setFormError(sizeError); return; }

    setSaving(true);
    setFormError('');
    try {
      const input = {
        ...form,
        title: form.title.trim(),
        content: form.content.trim(),
        deadline: deadlineResolution.deadline,
        allowedFileTypes: form.allowedFileTypes.includes('*') ? ['*'] : [...form.allowedFileTypes],
      };
      if (editingAssignment) {
        await updateAssignment({ ...editingAssignment, ...input });
      } else {
        await addAssignment(input);
      }
      setEditOpen(false);
      setEditingId(null);
      setPageNotice(editingAssignment ? '作业修改已保存。' : '作业已创建。');
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setFormError(errorMessage(error, '保存失败，请检查内容后重试'));
    } finally {
      setSaving(false);
    }
  };

  const openDelete = (assignment: Assignment, trigger: HTMLButtonElement) => {
    deleteTriggerRef.current = trigger;
    setDeleteConfirm(assignment.id);
    setDeleteError('');
  };

  const handleDelete = async () => {
    if (!deleteConfirm || deleting) return;
    setDeleting(true);
    setDeleteError('');
    try {
      await deleteAssignment(deleteConfirm);
      setDeleteConfirm(null);
      setPageNotice('作业已删除。');
    } catch (error) {
      if (isAuthExpiredError(error)) return;
      setDeleteError(errorMessage(error, '删除失败，请稍后重试'));
    } finally {
      setDeleting(false);
    }
  };

  const openRoster = (assignmentId: string, trigger: HTMLButtonElement) => {
    rosterTriggerRef.current = trigger;
    setRosterSearch('');
    setRosterFilter('all');
    setRosterPage(1);
    setRosterData(null);
    setRosterNotice('');
    navigate('assignments', { assignmentId });
  };

  const closeRoster = () => {
    setRosterSearch('');
    setRosterFilter('all');
    setRosterPage(1);
    setRosterData(null);
    setRosterNotice('');
    navigate('assignments');
  };

  const actionButtonClass = 'inline-flex min-h-10 min-w-10 items-center justify-center gap-1.5 rounded-md px-2.5 py-2 text-sm transition-[color,background-color,border-color,transform] focus:outline-none focus:ring-2 focus:ring-[#3370FF]/20 focus:ring-offset-2 active:scale-95 disabled:cursor-not-allowed disabled:opacity-50';

  return (
    <div className="mx-auto max-w-6xl p-4 sm:p-6">
      <div className="mb-5 flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-[#1F2329]">作业管理</h1>
          <p className="mt-1 text-sm text-[#646A73]">创建作业、查看提交进度并下载学生回执</p>
        </div>
        <button
          type="button"
          onClick={openAdd}
          disabled={myCourses.length === 0}
          className="flat-btn-primary gap-1.5 px-4"
        >
          <Plus className="h-4 w-4" aria-hidden="true" />新建作业
        </button>
      </div>

      {pageNotice && (
        <div role="status" aria-live="polite" className="flat-notice-enter mb-4 flex items-start justify-between gap-3 rounded-md border border-[#E8F0FF] bg-[#F5F8FF] px-4 py-3 text-sm text-[#245BDB]">
          <span>{pageNotice}</span>
          <button type="button" onClick={() => setPageNotice('')} className="rounded p-1 hover:bg-[#E8F0FF]" aria-label="关闭页面提示">
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      )}

      {myCourses.length === 0 && (
        <div className="mb-4 flex items-center gap-2 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-4 py-3 text-sm text-[#B25E09]">
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          请先在“课程管理”中创建课程，才能创建作业
        </div>
      )}

      <div className="mb-4">
        <label htmlFor="assignment-search" className="sr-only">搜索作业标题或课程</label>
        <div className="relative max-w-sm">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
          <input
            id="assignment-search"
            type="search"
            placeholder={isAdmin ? '搜索作业标题、课程或创建人…' : '搜索作业标题或课程…'}
            value={search}
            onChange={event => setSearch(event.target.value)}
            className="flat-input py-2 pl-9 pr-3"
          />
        </div>
      </div>

      <div className="overflow-hidden rounded-lg border border-[#DEE0E3] bg-white">
        {/* 1024px 以下使用纵向卡片，避免侧栏占宽后表格挤压。 */}
        <div className="space-y-3 p-3 lg:hidden">
          {filteredAssignments.length === 0 ? (
            <div className="py-10 text-center">
              <ClipboardList className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" aria-hidden="true" />
              <p className="text-sm text-[#646A73]">{search ? '没有找到匹配的作业' : '还没有创建作业'}</p>
            </div>
          ) : filteredAssignments.map(assignment => {
            const submitted = assignment.submittedCount ?? 0;
            const total = assignment.studentCount ?? 0;
            const trackedArchive = archiveTargetIds.has(assignment.id);
            const archive = archiveState.archives[assignment.id];
            const archiveBlocksFiles = archiveHidesOriginalAttachments(archive);
            const archiveLocksEdit = archiveLocksAssignmentEditing(archive);
            return (
              <article key={assignment.id} className="rounded-lg border border-[#DEE0E3] p-4">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <h3 className="break-words font-medium text-[#1F2329]">{assignment.title}</h3>
                    <p className="mt-1 text-sm text-[#646A73]">{getCourseName(assignment.courseId)}</p>
                  </div>
                  <AssignmentStatus deadline={assignment.deadline} nowMs={nowMs} />
                </div>
                <p className="mt-3 whitespace-pre-wrap break-words text-sm text-[#646A73] line-clamp-3">
                  {assignment.content || '无补充说明'}
                </p>
                <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
                  {isAdmin && (
                    <>
                      <dt className="text-[#8F959E]">创建人</dt>
                      <dd className="text-[#646A73]">{getCreatorName(assignment)}</dd>
                    </>
                  )}
                  <dt className="text-[#8F959E]">截止</dt>
                  <dd className="text-[#646A73]">{formatDateTime(assignment.deadline)}</dd>
                  <dt className="text-[#8F959E]">限制</dt>
                  <dd className="break-words text-[#646A73]">
                    {assignment.allowedFileTypes.join('、')}；单文件 ≤ {assignment.maxFileSizeMB} MiB
                  </dd>
                </dl>
                <div className="mt-4 flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={event => openRoster(assignment.id, event.currentTarget)}
                    className={`${actionButtonClass} border border-[#D0D3D6] text-[#1F2329] hover:bg-[#F2F3F5]`}
                    aria-label={`查看 ${assignment.title} 的提交名单，已交 ${submitted}/${total}`}
                  >
                    <Eye className="h-4 w-4 text-[#8F959E]" aria-hidden="true" /><span className="whitespace-nowrap tabular-nums">{submitted} / {total}</span><span className="whitespace-nowrap text-[#646A73]">{submitted >= total ? '已交齐' : `缺 ${Math.max(0, total - submitted)} 人`}</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => openExport(assignment)}
                    disabled={archiveBlocksFiles}
                    className={`${actionButtonClass} border border-[#D0D3D6] text-[#646A73] hover:bg-[#F2F3F5]`}
                    aria-label={archiveBlocksFiles ? `${assignment.title} 已归档，临时导出入口已关闭` : `打开 ${assignment.title} 的异步导出任务`}
                    title={archiveBlocksFiles ? '已正式归档，请下载归档 ZIP' : '可生成附件包或仅状态表'}
                  >
                    <Download className="h-4 w-4" aria-hidden="true" />{archiveBlocksFiles ? '导出已关闭' : '异步导出'}
                  </button>
                  <button
                    type="button"
                    onClick={event => openEdit(assignment, event.currentTarget)}
                    disabled={archiveLocksEdit}
                    className={`${actionButtonClass} border border-[#D0D3D6] text-[#646A73] hover:bg-[#F2F3F5]`}
                    aria-label={archiveLocksEdit ? `${assignment.title} 已进入归档流程，不能编辑` : `编辑作业 ${assignment.title}`}
                    title={archiveLocksEdit ? '归档开始后已锁定延期、重开和覆盖提交' : '编辑作业'}
                  >
                    <Edit2 className="h-4 w-4" aria-hidden="true" />编辑
                  </button>
                  <button
                    type="button"
                    onClick={event => openDelete(assignment, event.currentTarget)}
                    className={`${actionButtonClass} border border-[#F8C4C2] text-[#C92A2A] hover:bg-[#FFF2F1]`}
                    aria-label={`删除作业 ${assignment.title}`}
                  >
                    <Trash2 className="h-4 w-4" aria-hidden="true" />删除
                  </button>
                </div>
                {trackedArchive && (
                  <div className="mt-3">
                    <AssignmentArchivePanel
                      archive={archive}
                      role={currentUser?.role || 'teacher'}
                      nowMs={nowMs}
                      loading={archiveState.loading}
                      error={archiveState.errors[assignment.id]}
                      downloading={!!archive && downloadingArchiveIds.has(archive.id)}
                      onDownload={item => void downloadArchive(item, 'page')}
                      onRetryLoad={archiveState.reload}
                      compact
                    />
                  </div>
                )}
              </article>
            );
          })}
        </div>

        {/* 桌面表格保留，合并标题和课程、限制信息以给截止时间留出空间。 */}
        <div className="hidden lg:block">
          <table className="flat-table w-full table-fixed">
            <thead>
              <tr className="border-b border-[#EFF0F1] bg-[#FAFBFC]">
                <th scope="col" className={`${isAdmin ? 'w-[26%]' : 'w-[30%]'} px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]`}>作业 / 课程</th>
                {isAdmin && (
                  <th scope="col" className="w-[12%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">创建人</th>
                )}
                <th scope="col" className={`${isAdmin ? 'w-[20%]' : 'w-[24%]'} px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]`}>截止时间</th>
                <th scope="col" className="w-[11%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">状态</th>
                <th scope="col" className="w-[16%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">提交进度</th>
                <th scope="col" className="px-4 py-3 text-right text-xs font-medium tracking-wide text-[#8F959E]">操作</th>
              </tr>
            </thead>
            <tbody>
              {filteredAssignments.length === 0 ? (
                <tr>
                  <td colSpan={isAdmin ? 6 : 5} className="py-12 text-center">
                    <ClipboardList className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" aria-hidden="true" />
                    <p className="text-sm text-[#646A73]">{search ? '没有找到匹配的作业' : '还没有创建作业'}</p>
                  </td>
                </tr>
              ) : filteredAssignments.map(assignment => {
                const submitted = assignment.submittedCount ?? 0;
                const total = assignment.studentCount ?? 0;
                const trackedArchive = archiveTargetIds.has(assignment.id);
                const archive = archiveState.archives[assignment.id];
                const archiveBlocksFiles = archiveHidesOriginalAttachments(archive);
                const archiveLocksEdit = archiveLocksAssignmentEditing(archive);
                return (
                  <Fragment key={assignment.id}>
                  <tr className={`${trackedArchive ? '' : 'border-b border-[#EFF0F1]'} transition-colors hover:bg-[#F7F8FA]`}>
                    <td className="px-4 py-3">
                      <p className="truncate text-sm font-medium text-[#1F2329]" title={assignment.title}>{assignment.title}</p>
                      <p className="mt-0.5 truncate text-xs text-[#646A73]">{getCourseName(assignment.courseId)}</p>
                      {assignment.content && (
                        <p className="mt-1 truncate text-xs text-[#8F959E]" title={assignment.content}>{assignment.content}</p>
                      )}
                    </td>
                    {isAdmin && (
                      <td className="truncate px-4 py-3 text-sm text-[#646A73]" title={getCreatorName(assignment)}>
                        {getCreatorName(assignment)}
                      </td>
                    )}
                    <td className="whitespace-nowrap px-4 py-3 text-sm text-[#646A73]">{formatDateTime(assignment.deadline)}</td>
                    <td className="px-4 py-3"><AssignmentStatus deadline={assignment.deadline} nowMs={nowMs} /></td>
                    <td className="px-4 py-3">
                      <button
                        type="button"
                        onClick={event => openRoster(assignment.id, event.currentTarget)}
                        className="inline-flex min-h-10 items-center gap-1.5 whitespace-nowrap rounded-md px-2 text-sm text-[#1F2329] hover:bg-[#F2F3F5] focus:outline-none focus:ring-2 focus:ring-[#3370FF]/20"
                        aria-label={`查看 ${assignment.title} 的提交名单，已交 ${submitted}/${total}`}
                      >
                        <Eye className="h-4 w-4 text-[#8F959E]" aria-hidden="true" /><span className="whitespace-nowrap tabular-nums">{submitted} / {total}</span><span className="whitespace-nowrap text-[#646A73]">{submitted >= total ? '已交齐' : `缺 ${Math.max(0, total - submitted)} 人`}</span>
                      </button>
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex items-center justify-end gap-1">
                        <button
                          type="button"
                          onClick={() => openExport(assignment)}
                          disabled={archiveBlocksFiles}
                          className={`${actionButtonClass} text-[#646A73] hover:bg-[#F2F3F5] hover:text-[#1F2329]`}
                          title={archiveBlocksFiles ? '已正式归档，请下载归档 ZIP' : '打开异步导出任务，可生成附件或仅状态表'}
                          aria-label={archiveBlocksFiles ? `${assignment.title} 已归档，临时导出入口已关闭` : `打开 ${assignment.title} 的异步导出任务`}
                        >
                          <Download className="h-4 w-4" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={event => openEdit(assignment, event.currentTarget)}
                          disabled={archiveLocksEdit}
                          className={`${actionButtonClass} text-[#646A73] hover:bg-[#E8F0FF] hover:text-[#3370FF]`}
                          title={archiveLocksEdit ? '归档开始后已锁定延期、重开和覆盖提交' : '编辑作业'}
                          aria-label={archiveLocksEdit ? `${assignment.title} 已进入归档流程，不能编辑` : `编辑作业 ${assignment.title}`}
                        >
                          <Edit2 className="h-4 w-4" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={event => openDelete(assignment, event.currentTarget)}
                          className={`${actionButtonClass} text-[#646A73] hover:bg-[#FFF2F1] hover:text-[#C92A2A]`}
                          aria-label={`删除作业 ${assignment.title}`}
                        >
                          <Trash2 className="h-4 w-4" aria-hidden="true" />
                        </button>
                      </div>
                    </td>
                  </tr>
                  {trackedArchive && (
                    <tr className="border-b border-[#EFF0F1] bg-white">
                      <td colSpan={isAdmin ? 6 : 5} className="px-4 pb-3 pt-0.5">
                        <AssignmentArchivePanel
                          archive={archive}
                          role={currentUser?.role || 'teacher'}
                          nowMs={nowMs}
                          loading={archiveState.loading}
                          error={archiveState.errors[assignment.id]}
                          downloading={!!archive && downloadingArchiveIds.has(archive.id)}
                          onDownload={item => void downloadArchive(item, 'page')}
                          onRetryLoad={archiveState.reload}
                          compact
                        />
                      </td>
                    </tr>
                  )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
        <div className="border-t border-[#EFF0F1] bg-[#FAFBFC] px-4 py-2.5 text-xs text-[#8F959E]">
          共 {filteredAssignments.length} 个作业
        </div>
      </div>

      {/* 新建/编辑作业 */}
      <Dialog.Root
        open={editOpen}
        onOpenChange={open => {
          if (!open) closeEdit();
          else setEditOpen(true);
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content
            className="flat-dialog fixed left-1/2 top-1/2 z-50 flex max-h-[92svh] w-[calc(100vw-1rem)] max-w-xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden sm:w-[calc(100vw-2rem)]"
            onCloseAutoFocus={event => {
              event.preventDefault();
              editTriggerRef.current?.focus();
            }}
          >
            <div className="flex items-start justify-between gap-3 border-b border-[#EFF0F1] p-4 sm:p-5">
              <div>
                <Dialog.Title className="text-lg font-semibold text-[#1F2329]">{editingId ? '编辑作业' : '新建作业'}</Dialog.Title>
                <Dialog.Description className="mt-1 text-sm text-[#646A73]">
                  保存时会等待服务器响应；失败后保留已填写内容。
                </Dialog.Description>
              </div>
              <button
                type="button"
                onClick={closeEdit}
                disabled={saving}
                className="flex min-h-10 min-w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5] disabled:opacity-50"
                aria-label="关闭作业编辑窗口"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </div>

            <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-4 sm:p-5">
              <div>
                <label htmlFor="assignment-title" className="mb-1 block text-sm font-medium text-[#1F2329]">作业标题 <span className="text-[#F54A45]">*</span></label>
                <input
                  id="assignment-title"
                  type="text"
                  value={form.title}
                  onChange={event => setForm(current => ({ ...current, title: event.target.value }))}
                  aria-invalid={!!formError && !form.title.trim()}
                  placeholder="例：第一次实验报告"
                  disabled={saving}
                  className="flat-input"
                />
              </div>
              <div>
                <label htmlFor="assignment-content" className="mb-1 block text-sm font-medium text-[#1F2329]">完整作业要求 <span className="text-[#F54A45]">*</span></label>
                <textarea
                  id="assignment-content"
                  value={form.content}
                  onChange={event => setForm(current => ({ ...current, content: event.target.value }))}
                  aria-invalid={!!formError && !form.content.trim()}
                  placeholder="写明学生需要完成的内容、交付格式和其他要求…"
                  rows={5}
                  disabled={saving}
                  className="flat-textarea leading-6"
                />
              </div>
              <div>
                <label htmlFor="assignment-course" className="mb-1 block text-sm font-medium text-[#1F2329]">关联课程 <span className="text-[#F54A45]">*</span></label>
                <select
                  id="assignment-course"
                  value={form.courseId}
                  onChange={event => setForm(current => ({ ...current, courseId: event.target.value }))}
                  disabled={saving}
                  className="flat-select"
                >
                  <option value="">请选择课程</option>
                  {myCourses.map(course => {
                    const classInfo = classes.find(item => item.id === course.classId);
                    return <option key={course.id} value={course.id}>{course.name} - {classInfo ? `${classInfo.grade} ${classInfo.major}` : ''}</option>;
                  })}
                </select>
              </div>
              <fieldset>
                <legend className="mb-2 block text-sm font-medium text-[#1F2329]">允许的文件类型 <span className="text-[#F54A45]">*</span></legend>
                <div className="grid grid-cols-2 gap-2">
                  {FILE_TYPE_OPTIONS.map(option => (
                    <label key={option.value} className="flex min-h-11 cursor-pointer items-center gap-2 rounded-md px-1.5 hover:bg-[#F2F3F5]">
                      <input
                        type="checkbox"
                        checked={form.allowedFileTypes.includes(option.value)}
                        onChange={() => toggleFileType(option.value)}
                        disabled={saving}
                        className="h-4 w-4 rounded border-[#D0D3D6] text-[#3370FF] focus:ring-[#3370FF]/20"
                      />
                      <span className="text-sm text-[#646A73]">{option.label}</span>
                    </label>
                  ))}
                </div>
                <p className="mt-1 text-xs text-[#8F959E]">“所有文件”与具体扩展名互斥；勾选一个会自动取消另一类。</p>
                {form.allowedFileTypes.length > 0 && (
                  <div className="mt-2 flex flex-wrap gap-1">
                    {form.allowedFileTypes.map(type => (
                      <span key={type} className="rounded bg-[#F5F6F7] px-2 py-0.5 text-xs text-[#646A73]">{type}</span>
                    ))}
                  </div>
                )}
              </fieldset>
              <div>
                <label htmlFor="assignment-size-number" className="mb-1 block text-sm font-medium text-[#1F2329]">单文件大小限制（MiB） <span className="text-[#F54A45]">*</span></label>
                <div className="flex items-center gap-3">
                  <input
                    id="assignment-size-range"
                    type="range"
                    min={1}
                    max={500}
                    value={form.maxFileSizeMB}
                    onChange={event => setForm(current => ({ ...current, maxFileSizeMB: Number(event.target.value) }))}
                    disabled={saving}
                    aria-label="单文件大小限制滑块"
                    className="min-w-0 flex-1"
                  />
                  <input
                    id="assignment-size-number"
                    type="number"
                    min={1}
                    max={500}
                    value={Number.isFinite(form.maxFileSizeMB) ? form.maxFileSizeMB : ''}
                    onChange={event => setForm(current => ({ ...current, maxFileSizeMB: Number(event.target.value) }))}
                    disabled={saving}
                    aria-describedby="assignment-size-hint"
                    className="flat-input min-h-11 w-20 px-2 py-1 text-center"
                  />
                </div>
                <p id="assignment-size-hint" className="mt-1 text-xs text-[#8F959E]">允许 1–500 MiB；总件数与总量沿用现有服务端规则，本页不新增限制。</p>
              </div>
              <div>
                <label htmlFor="assignment-deadline" className="mb-1 block text-sm font-medium text-[#1F2329]">提交截止时间 <span className="text-[#F54A45]">*</span></label>
                <input
                  id="assignment-deadline"
                  type="datetime-local"
                  value={form.deadline}
                  onChange={event => setForm(current => ({ ...current, deadline: event.target.value }))}
                  disabled={saving}
                  className="flat-input"
                />
                <p className="mt-1 text-xs text-[#8F959E]">时间按北京时间显示和保存；新建或实际修改的截止必须严格晚于当前北京时间。编辑时未改动截止会保留原时间（含秒）。截止时刻本身学生仍可提交。</p>
              </div>
              {formError && (
                <div role="alert" aria-live="assertive" className="flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                  <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />{formError}
                </div>
              )}
            </div>

            <div className="flex gap-2 border-t border-[#EFF0F1] bg-white p-4">
              <button
                type="button"
                onClick={closeEdit}
                disabled={saving}
                className="flat-btn-secondary flex-1 px-4"
              >
                取消
              </button>
              <button
                type="button"
                onClick={handleSave}
                disabled={saving}
                className="flat-btn-primary flex-1 px-4"
              >
                {saving && <span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />}
                {saving ? '保存中…' : editingId ? '保存修改' : '创建作业'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* 教师收作业名单：仅在打开具体名单后按页读取全班左连接结果。 */}
      <Dialog.Root
        open={!!selectedAssignmentId}
        onOpenChange={open => { if (!open) closeRoster(); }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/40" />
          <Dialog.Content
            className="flat-dialog fixed left-1/2 top-1/2 z-50 flex h-[90svh] w-[calc(100vw-1rem)] max-w-5xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden sm:w-[calc(100vw-2rem)]"
            onCloseAutoFocus={event => {
              event.preventDefault();
              rosterTriggerRef.current?.focus();
            }}
          >
            <div className="border-b border-[#EFF0F1] bg-white px-4 py-4 sm:px-5">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <Dialog.Title className="truncate text-lg font-semibold text-[#1F2329]" title={selectedAssignment?.title}>
                    {selectedAssignment?.title || '提交名单'}
                  </Dialog.Title>
                  <Dialog.Description className="mt-1 text-sm text-[#646A73]">
                    已交 {rosterSummary.submittedCount}/{rosterSummary.studentCount} 人
                    {rosterSummary.missingCount > 0 ? ` · 还差 ${rosterSummary.missingCount} 人` : ' · 全部已交'}
                  </Dialog.Description>
                </div>
                <Dialog.Close
                  className="flex min-h-10 min-w-10 shrink-0 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]"
                  aria-label="关闭提交名单"
                >
                  <X className="h-5 w-5" aria-hidden="true" />
                </Dialog.Close>
              </div>

              <div className="mt-3 flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => selectedAssignment && openExport(selectedAssignment)}
                  disabled={!selectedAssignment || selectedArchiveBlocked}
                  className="flat-btn-primary gap-1.5 px-3"
                  aria-label={selectedArchiveBlocked ? '当前作业已归档，临时导出入口已关闭' : '打开当前作业的异步导出任务'}
                  title={selectedArchiveBlocked ? '请使用归档 ZIP 下载' : '可生成附件包或仅状态表'}
                >
                  <Download className="h-4 w-4" aria-hidden="true" />
                  {selectedArchiveBlocked ? '导出已关闭' : '异步导出'}
                </button>
                <button
                  type="button"
                  onClick={handleExportMissing}
                  disabled={!selectedAssignment || exportingMissing || rosterSummary.studentCount === 0}
                  className="flat-btn-secondary gap-1.5 px-3"
                  aria-label="导出全班完整未交学生名单 CSV"
                >
                  <Download className="h-4 w-4" aria-hidden="true" />
                  {exportingMissing ? '导出中…' : `导出全班未交名单 (${rosterSummary.missingCount})`}
                </button>
              </div>
              {selectedAssignmentId && archiveTargetIds.has(selectedAssignmentId) && (
                <div className="mt-3">
                  <AssignmentArchivePanel
                    archive={selectedArchive}
                    role={currentUser?.role || 'teacher'}
                    nowMs={nowMs}
                    loading={archiveState.loading}
                    error={archiveState.errors[selectedAssignmentId]}
                    downloading={!!selectedArchive && downloadingArchiveIds.has(selectedArchive.id)}
                    onDownload={item => void downloadArchive(item, 'roster')}
                    onRetryLoad={archiveState.reload}
                    compact
                  />
                </div>
              )}
            </div>

            <div className="border-b border-[#EFF0F1] bg-white p-3 sm:p-4">
              <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                <div className="relative min-w-0 flex-1">
                  <label htmlFor="roster-search" className="sr-only">搜索学生姓名或学号</label>
                  <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                  <input
                    id="roster-search"
                    type="search"
                    value={rosterSearch}
                    onChange={event => { setRosterSearch(event.target.value); setRosterPage(1); }}
                    placeholder="搜索姓名或学号…"
                    className="flat-input py-2 pl-9 pr-3"
                  />
                </div>
                <div className="grid grid-cols-3 gap-1 rounded-md bg-[#F5F6F7] p-1" aria-label="按提交状态筛选名单">
                  {([
                    ['all', `全部 ${rosterSummary.studentCount}`],
                    ['submitted', `已交 ${rosterSummary.submittedCount}`],
                    ['missing', `未交 ${rosterSummary.missingCount}`],
                  ] as [RosterFilter, string][]).map(([value, label]) => (
                    <button
                      key={value}
                      type="button"
                      aria-pressed={rosterFilter === value}
                      onClick={() => { setRosterFilter(value); setRosterPage(1); }}
                      className={`relative min-h-10 overflow-hidden rounded-md px-2 text-xs font-medium transition-colors ${
                        rosterFilter === value ? 'text-[#3370FF]' : 'text-[#646A73] hover:text-[#1F2329]'
                      }`}
                    >
                      {rosterFilter === value && (
                        <motion.span
                          layoutId="roster-filter-pill"
                          className="absolute inset-0 rounded-md bg-white"
                          transition={SPRING_SNAPPY}
                          aria-hidden="true"
                        />
                      )}
                      <span className="relative z-10">{label}</span>
                    </button>
                  ))}
                </div>
              </div>
              <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-xs text-[#646A73]">
                <p aria-live="polite">
                  {rosterLoading ? '正在读取最新名单…' : `本页 ${rosterItems.length} 人 · 筛选结果 ${rosterPagination?.total ?? 0} 人`}
                  {rosterSearch.trim() ? '（已应用搜索）' : ''}
                </p>
                <p>搜索与筛选在服务端执行，统计始终对应全班。</p>
              </div>
              {rosterNotice && (
                <div role="status" aria-live="polite" className="flat-notice-enter mt-2 rounded-md border border-[#E8F0FF] bg-[#F5F8FF] px-3 py-2 text-sm text-[#245BDB]">
                  {rosterNotice}
                </div>
              )}
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto bg-[#FAFBFC] p-3 sm:p-4">
              {rosterError ? (
                <div role="alert" className="mx-auto max-w-md rounded-lg border border-[#DEE0E3] bg-white p-6 text-center text-sm text-[#C92A2A]">
                  <AlertCircle className="mx-auto mb-2 h-8 w-8" aria-hidden="true" />
                  <p>{rosterError}</p>
                  <button
                    type="button"
                    onClick={() => setRosterRetry(value => value + 1)}
                    className="mt-4 flat-btn-primary px-4"
                  >
                    重试读取名单
                  </button>
                </div>
              ) : rosterLoading && !rosterData ? (
                <div role="status" aria-live="polite" className="flex min-h-56 items-center justify-center gap-2 text-sm text-[#646A73]">
                  <span className="h-5 w-5 animate-spin rounded-full border-2 border-[#D0D3D6] border-t-[#3370FF]" aria-hidden="true" />
                  正在加载提交名单…
                </div>
              ) : rosterSummary.studentCount === 0 ? (
                <div className="py-12 text-center text-[#646A73]">
                  <Users className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" aria-hidden="true" />
                  该班级暂无学生
                </div>
              ) : rosterItems.length === 0 ? (
                <div className="py-12 text-center text-[#646A73]">
                  <Search className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" aria-hidden="true" />
                  当前搜索或筛选下没有学生
                  <button
                    type="button"
                    onClick={() => { setRosterSearch(''); setRosterFilter('all'); setRosterPage(1); }}
                    className="flat-btn-secondary mt-3 w-full sm:mx-auto sm:w-auto"
                  >
                    清除筛选
                  </button>
                </div>
              ) : (
                <>
                  {/* 手机名单：每人卡片，附件折叠。 */}
                  <div className={`space-y-2 lg:hidden ${rosterLoading ? 'opacity-60' : ''}`}>
                    {rosterItems.map(item => {
                      const { student, submission } = item;
                      return (
                        <article key={student.id} className="rounded-lg border border-[#DEE0E3] bg-white p-4">
                          <div className="flex items-start justify-between gap-3">
                            <div className="min-w-0">
                              <p className="font-medium text-[#1F2329]">{student.name}</p>
                              <p className="mt-0.5 break-all font-mono text-xs tabular-nums text-[#646A73]">{student.studentId}</p>
                            </div>
                            {submission && selectedAssignment ? (
                              <LateStatus submission={submission} assignment={selectedAssignment} />
                            ) : (
                              <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-xs text-[#8F959E]">未提交</span>
                            )}
                          </div>
                          {submission ? (
                            <details className="mt-3 rounded-md border border-[#EFF0F1] bg-[#FAFBFC]">
                              <summary className="flex min-h-11 cursor-pointer list-none items-center justify-between px-3 py-2 text-sm text-[#646A73]">
                                <span className="inline-flex items-center gap-1.5">
                                  <Paperclip className="h-4 w-4 text-[#3370FF]" aria-hidden="true" />
                                  {submission.files.length} 个附件 · 提交详情
                                </span>
                                <ChevronRight className="h-4 w-4 text-[#8F959E]" aria-hidden="true" />
                              </summary>
                              <div className="space-y-2 border-t border-[#EFF0F1] p-3">
                                <p className="text-xs text-[#646A73]">提交时间：{formatDateTime(submission.submittedAt)}</p>
                                {submission.files.map((file, index) => {
                                  const key = `${submission.id}:${file.storageId || file.name}`;
                                  const isPreparing = downloadingKeys.has(key);
                                  return (
                                    <button
                                      key={`${key}:${index}`}
                                      type="button"
                                      onClick={() => downloadFile(submission.id, file, student.name)}
                                      disabled={!file.storageId || isPreparing || selectedArchiveBlocked}
                                      className="flex min-h-10 w-full items-center gap-2 rounded-md border border-[#DEE0E3] bg-white px-3 py-2 text-left text-xs text-[#646A73] hover:border-[#3370FF]/50 hover:text-[#3370FF] disabled:cursor-not-allowed disabled:opacity-60"
                                      aria-label={selectedArchiveBlocked ? `${file.name} 随作业归档，单附件下载已关闭` : isPreparing ? `正在准备下载 ${file.name}` : file.storageId ? `下载 ${student.name} 的 ${file.name}` : `${file.name} 无法下载`}
                                    >
                                      <FileText className="h-4 w-4 shrink-0 text-[#3370FF]" aria-hidden="true" />
                                      <span className="min-w-0 flex-1 truncate">
                                        {isPreparing ? '正在准备下载…' : file.name}
                                      </span>
                                      {isPreparing ? (
                                        <span className="h-4 w-4 shrink-0 animate-spin rounded-full border border-[#C9CDD4] border-t-[#3370FF]" aria-hidden="true" />
                                      ) : (
                                        <>
                                          <span className="shrink-0 text-[#8F959E]">{formatFileSize(file.size)}</span>
                                          <Download className="h-4 w-4 shrink-0" aria-hidden="true" />
                                        </>
                                      )}
                                    </button>
                                  );
                                })}
                                <p className="whitespace-pre-wrap break-words text-xs text-[#646A73]">备注：{submission.comment || '未填写'}</p>
                              </div>
                            </details>
                          ) : (
                            <p className="mt-3 text-xs text-[#8F959E]">尚未收到提交，无附件可下载。</p>
                          )}
                        </article>
                      );
                    })}
                  </div>

                  {/* 桌面名单保留粘性表头。 */}
                  <div className={`hidden overflow-x-auto rounded-lg border border-[#DEE0E3] bg-white lg:block ${rosterLoading ? 'opacity-60' : ''}`}>
                    <table className="flat-table w-full min-w-[760px] table-fixed">
                      <thead className="sticky top-0 z-10 border-b border-[#EFF0F1] bg-[#FAFBFC]">
                        <tr>
                          <th scope="col" className="w-[17%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">学号</th>
                          <th scope="col" className="w-[15%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">姓名</th>
                          <th scope="col" className="w-[16%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">状态</th>
                          <th scope="col" className="w-[18%] px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">提交时间</th>
                          <th scope="col" className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">附件 / 备注</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-gray-100">
                        {rosterItems.map(item => {
                          const { student, submission } = item;
                          return (
                            <tr key={student.id} className="hover:bg-[#F2F3F5]">
                              <td className="px-4 py-3 text-sm font-mono text-[#646A73]">{student.studentId}</td>
                              <td className="px-4 py-3 text-sm font-medium text-[#1F2329]">{student.name}</td>
                              <td className="px-4 py-3">
                                {submission && selectedAssignment ? (
                                  <LateStatus submission={submission} assignment={selectedAssignment} />
                                ) : (
                                  <span className="inline-flex inline-flex items-center gap-1.5 whitespace-nowrap text-xs text-[#8F959E] ring-1 ring-gray-200">未提交</span>
                                )}
                              </td>
                              <td className="whitespace-nowrap px-4 py-3 text-sm text-[#646A73]">{submission ? formatDateTime(submission.submittedAt) : '—'}</td>
                              <td className="px-4 py-3">
                                {submission ? (
                                  <div className="space-y-1">
                                    {submission.files.map((file, index) => {
                                      const key = `${submission.id}:${file.storageId || file.name}`;
                                      const isPreparing = downloadingKeys.has(key);
                                      return (
                                        <button
                                          key={`${key}:${index}`}
                                          type="button"
                                          onClick={() => downloadFile(submission.id, file, student.name)}
                                          disabled={!file.storageId || isPreparing || selectedArchiveBlocked}
                                          className="inline-flex min-h-10 max-w-full items-center gap-1.5 rounded-md px-1 text-xs text-[#646A73] hover:bg-[#E8F0FF] hover:text-[#3370FF] disabled:cursor-not-allowed disabled:opacity-60"
                                          aria-label={selectedArchiveBlocked ? `${file.name} 随作业归档，单附件下载已关闭` : isPreparing ? `正在准备下载 ${file.name}` : file.storageId ? `下载 ${student.name} 的 ${file.name}` : `${file.name} 无法下载`}
                                        >
                                          <FileText className="h-3.5 w-3.5 shrink-0 text-[#3370FF]" aria-hidden="true" />
                                          <span className="truncate underline-offset-2 hover:underline">
                                            {isPreparing ? '正在准备下载…' : file.name}
                                          </span>
                                          {isPreparing ? (
                                            <span className="h-3.5 w-3.5 shrink-0 animate-spin rounded-full border border-[#C9CDD4] border-t-[#3370FF]" aria-hidden="true" />
                                          ) : (
                                            <>
                                              <span className="shrink-0 text-[#8F959E]">({formatFileSize(file.size)})</span>
                                              {file.storageId && <Download className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
                                            </>
                                          )}
                                        </button>
                                      );
                                    })}
                                    <p className="whitespace-pre-wrap break-words text-xs text-[#646A73]">备注：{submission.comment || '未填写'}</p>
                                  </div>
                                ) : '—'}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>

                  {rosterPagination && rosterPagination.pageCount > 1 && (
                    <nav className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[#DEE0E3] bg-white px-3 py-2" aria-label="提交名单分页">
                      <span className="text-xs text-[#646A73]">
                        第 {rosterPagination.page} / {rosterPagination.pageCount} 页，共 {rosterPagination.total} 人
                      </span>
                      <div className="flex gap-2">
                        <button
                          type="button"
                          onClick={() => setRosterPage(page => Math.max(1, page - 1))}
                          disabled={!rosterPagination.hasPrevious || rosterLoading}
                          className="flat-btn-secondary min-h-10 px-3"
                        >
                          上一页
                        </button>
                        <button
                          type="button"
                          onClick={() => setRosterPage(page => page + 1)}
                          disabled={!rosterPagination.hasNext || rosterLoading}
                          className="flat-btn-secondary min-h-10 px-3"
                        >
                          下一页
                        </button>
                      </div>
                    </nav>
                  )}
                </>
              )}
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* 删除确认 */}
      <Dialog.Root
        open={!!deleteConfirm}
        onOpenChange={open => {
          if (!open && !deleting) {
            setDeleteConfirm(null);
            setDeleteError('');
          }
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content
            className="flat-dialog fixed left-1/2 top-1/2 z-50 w-[calc(100vw-2rem)] max-w-sm -translate-x-1/2 -translate-y-1/2 p-6"
            onCloseAutoFocus={event => {
              event.preventDefault();
              deleteTriggerRef.current?.focus();
            }}
          >
            <Dialog.Title className="text-lg font-semibold text-[#1F2329]">确认删除作业</Dialog.Title>
            <Dialog.Description className="mt-2 text-sm leading-6 text-[#646A73]">
              将删除“{selectedDeleteAssignment?.title || '该作业'}”及其教学记录。普通删除不会级联删除正式归档或绕过管理员确认，正式归档需由管理员在“归档管理”中彻底删除。
            </Dialog.Description>
            {selectedDeleteArchive && selectedDeleteArchive.status !== 'deleted' && (
              <p className="mt-2 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-xs leading-5 text-[#B25E09]">
                该作业存在归档记录（{archiveStatusLabel(selectedDeleteArchive.status)}）。删除作业不会自动清除归档 ZIP、清理审计或下载凭据。
              </p>
            )}
            {deleteError && (
              <div role="alert" className="mt-3 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">{deleteError}</div>
            )}
            <div className="mt-5 flex gap-2">
              <button
                type="button"
                onClick={() => { if (!deleting) { setDeleteConfirm(null); setDeleteError(''); } }}
                disabled={deleting}
                className="flat-btn-secondary flex-1 px-4"
              >
                取消
              </button>
              <button
                type="button"
                onClick={handleDelete}
                disabled={deleting}
                className="inline-flex min-h-11 flex-1 items-center justify-center gap-2 rounded-md bg-[#F54A45] px-4 py-2 text-sm font-medium text-white hover:bg-[#C92A2A] disabled:cursor-not-allowed disabled:opacity-50"
              >
                {deleting && <span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />}
                {deleting ? '删除中…' : '确认删除'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <ExportJobsDialog
        open={!!exportScope}
        onOpenChange={open => { if (!open) setExportScope(null); }}
        scopeType={exportScope?.type || 'assignment'}
        scopeId={exportScope?.id || ''}
        scopeName={exportScope?.name || ''}
      />
    </div>
  );
}
