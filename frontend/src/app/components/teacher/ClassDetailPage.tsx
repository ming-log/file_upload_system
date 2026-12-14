import { useState } from 'react';
import {
  AlertCircle, Check, ChevronLeft, Download, Edit2, FileSpreadsheet,
  KeyRound, Plus, Trash2, Upload, UserPlus, Users, X,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import { useApp } from '../../context';
import { studentsApi, type BatchResult } from '../../api';
import { PasswordInput } from '../ui/PasswordInput';
import { ResetPasswordDialog } from '../ResetPasswordDialog';
import type { Student } from '../../types';
import {
  createStudentCorrectionDrafts,
  mapStudentBatchFailures,
  parseStudentSheet,
  resolveStudentCorrectionDrafts,
  rowsForStudentRetry,
  successfulStudentIds,
  validateStudentImportRows,
  type MappedStudentFailure,
  type StudentCorrectionDraft,
  type StudentImportIssue,
  type StudentImportRow,
} from './studentBatchImport';

interface FormData {
  studentId: string;
  name: string;
  email: string;
  password: string;
}

const emptyForm: FormData = { studentId: '', name: '', email: '', password: '' };
type BulkStage = 'select' | 'preview' | 'result' | 'correction' | 'correction-preview';

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export function ClassDetailPage() {
  const {
    classes, students, selectedClassId, navigate,
    addStudent, updateStudent, deleteStudent, bulkAddStudents,
  } = useApp();
  const cls = classes.find(clazz => clazz.id === selectedClassId);
  const classStudents = students.filter(student => student.classId === selectedClassId);

  const [editOpen, setEditOpen] = useState(false);
  const [bulkOpen, setBulkOpen] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
  const [resetTarget, setResetTarget] = useState<Student | null>(null);
  const [form, setForm] = useState<FormData>(emptyForm);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [formError, setFormError] = useState('');
  const [deleteError, setDeleteError] = useState('');
  const [search, setSearch] = useState('');
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [bulkStage, setBulkStage] = useState<BulkStage>('select');
  const [bulkError, setBulkError] = useState('');
  const [bulkFileName, setBulkFileName] = useState('');
  const [bulkRows, setBulkRows] = useState<StudentImportRow[]>([]);
  const [bulkIssues, setBulkIssues] = useState<StudentImportIssue[]>([]);
  const [bulkSentRows, setBulkSentRows] = useState<StudentImportRow[]>([]);
  const [bulkFailures, setBulkFailures] = useState<MappedStudentFailure[]>([]);
  const [bulkCorrectionRows, setBulkCorrectionRows] = useState<StudentCorrectionDraft[]>([]);
  const [bulkResult, setBulkResult] = useState<BatchResult | null>(null);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [fileBusy, setFileBusy] = useState(false);
  const [templateBusy, setTemplateBusy] = useState(false);

  if (!cls) {
    return (
      <div className="p-6 text-center">
        <p className="text-[#646A73]">班级不存在或无权访问</p>
        <button type="button" onClick={() => navigate('classes')} className="mt-3 min-h-11 text-sm text-[#3370FF] hover:underline">返回班级列表</button>
      </div>
    );
  }

  const filtered = classStudents.filter(student => {
    const query = search.trim().toLowerCase();
    return !query
      || student.studentId.toLowerCase().includes(query)
      || student.name.toLowerCase().includes(query)
      || (student.email || '').toLowerCase().includes(query);
  });

  const deleteTarget = deleteConfirm ? classStudents.find(student => student.id === deleteConfirm) : undefined;
  const sameSchoolClassIds = new Set(classes.filter(item => item.school === cls.school).map(item => item.id));
  const sameSchoolStudentIds = students
    .filter(student => sameSchoolClassIds.has(student.classId))
    .map(student => student.studentId);

  const resetBulk = () => {
    setBulkStage('select');
    setBulkError('');
    setBulkFileName('');
    setBulkRows([]);
    setBulkIssues([]);
    setBulkSentRows([]);
    setBulkFailures([]);
    setBulkCorrectionRows([]);
    setBulkResult(null);
  };

  const handleEditOpenChange = (open: boolean) => {
    if (saving) return;
    setEditOpen(open);
    if (!open) {
      setForm(current => ({ ...current, password: '' }));
      setFormError('');
    }
  };

  const openAdd = () => {
    setForm({ ...emptyForm });
    setEditingId(null);
    setFormError('');
    setEditOpen(true);
  };

  const openEdit = (student: Student) => {
    // Password is intentionally not read from the read model. Empty means "keep current password".
    setForm({ studentId: student.studentId, name: student.name, email: student.email || '', password: '' });
    setEditingId(student.id);
    setFormError('');
    setEditOpen(true);
  };

  const handleSave = async () => {
    if (saving) return;
    const studentId = form.studentId.trim();
    const name = form.name.trim();
    const email = form.email.trim();
    const password = form.password.trim();

    if (!studentId) { setFormError('学号不能为空'); return; }
    if (!name) { setFormError('姓名不能为空'); return; }
    if (email && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) { setFormError('邮箱格式不正确'); return; }
    if (!editingId && password.length < 6) {
      setFormError('请为这个学生填写至少 6 位的独立初始密码');
      return;
    }
    if (editingId && password && password.length < 6) {
      setFormError('新密码至少需要 6 位；留空则保留原密码');
      return;
    }

    // Only compare visible students from the same school. The server makes the final decision.
    const duplicate = students.find(student =>
      student.id !== editingId
      && student.studentId === studentId
      && sameSchoolClassIds.has(student.classId),
    );
    if (duplicate) { setFormError('该学号在本校已存在'); return; }

    setSaving(true);
    setFormError('');
    try {
      if (editingId) {
        const existing = classStudents.find(student => student.id === editingId);
        if (!existing) throw new Error('学生不存在，请刷新列表后重试');
        await updateStudent({
          ...existing,
          ...form,
          studentId,
          name,
          email,
          password,
        });
      } else {
        await addStudent({
          studentId,
          name,
          email,
          password,
          classId: cls.id,
        });
      }
      setForm(current => ({ ...current, password: '' }));
      setEditOpen(false);
    } catch (error) {
      setFormError(errorMessage(error, '保存失败，输入内容已保留，请重试'));
    } finally {
      setSaving(false);
    }
  };

  const handleDownloadTemplate = async () => {
    if (templateBusy) return;
    setTemplateBusy(true);
    setBulkError('');
    try {
      // xlsx is loaded only when this action is used, keeping it out of the entry bundle.
      const XLSX = await import('xlsx');
      const rows = [
        ['学号', '姓名', '邮箱', '初始密码'],
        ['2022001', '张三', '', 'Edu@2026'],
        ['2022002', '李四', 'lisi@example.com', 'Learn#2026'],
      ];
      const worksheet = XLSX.utils.aoa_to_sheet(rows);
      worksheet['!cols'] = [{ wch: 20 }, { wch: 14 }, { wch: 30 }, { wch: 18 }];
      const range = XLSX.utils.decode_range(worksheet['!ref'] || 'A1:D3');
      for (let row = range.s.r; row <= range.e.r; row += 1) {
        for (let column = range.s.c; column <= range.e.c; column += 1) {
          const cell = worksheet[XLSX.utils.encode_cell({ r: row, c: column })];
          if (cell) cell.z = '@';
        }
      }
      const workbook = XLSX.utils.book_new();
      XLSX.utils.book_append_sheet(workbook, worksheet, '学生导入模板');
      XLSX.writeFile(workbook, '学生导入模板.xlsx');
    } catch (error) {
      setBulkError(errorMessage(error, '模板生成失败，请稍后重试'));
    } finally {
      setTemplateBusy(false);
    }
  };

  const handleExcelFile = async (file: File | undefined) => {
    if (!file || fileBusy || bulkBusy) return;
    setFileBusy(true);
    setBulkError('');
    setBulkResult(null);
    setBulkFailures([]);
    setBulkFileName(file.name);
    try {
      const XLSX = await import('xlsx');
      const workbook = XLSX.read(await file.arrayBuffer(), { type: 'array' });
      const firstSheet = workbook.Sheets[workbook.SheetNames[0]];
      if (!firstSheet) throw new Error('Excel 中没有工作表');
      const matrix = XLSX.utils.sheet_to_json<unknown[]>(firstSheet, {
        header: 1,
        defval: '',
        raw: false,
        blankrows: true,
      });
      const preview = parseStudentSheet(matrix, sameSchoolStudentIds);
      setBulkRows(preview.rows);
      setBulkIssues(preview.issues);
      setBulkStage('preview');
    } catch (error) {
      setBulkRows([]);
      setBulkIssues([]);
      setBulkStage('select');
      setBulkError(errorMessage(error, 'Excel 文件读取失败，请确认使用 .xlsx 模板'));
    } finally {
      setFileBusy(false);
    }
  };

  const runStudentImport = async (rows: StudentImportRow[]) => {
    if (!rows.length || bulkBusy) return;
    setBulkBusy(true);
    setBulkError('');
    try {
      const result = await bulkAddStudents(
        rows.map(row => ({
          studentId: row.studentId,
          name: row.name,
          email: row.email,
          password: row.password,
          classId: cls.id,
        })),
        cls.id,
      );
      if (!result || typeof result.success_count !== 'number' || !Array.isArray(result.failures)) {
        throw new Error('服务器未返回可确认的导入结果，请刷新名单核对后重试');
      }
      setBulkSentRows(rows);
      setBulkFailures(mapStudentBatchFailures(result, rows));
      setBulkResult(result);
      setBulkStage('result');
    } catch (error) {
      setBulkError(errorMessage(error, '批量导入失败，已解析内容保持不变，请重试'));
    } finally {
      setBulkBusy(false);
    }
  };

  const beginFailureCorrection = () => {
    const rows = rowsForStudentRetry(bulkSentRows, bulkFailures);
    if (!rows.length) {
      setBulkError('未能确定失败行，请关闭弹窗后重新选择文件');
      return;
    }
    setBulkCorrectionRows(createStudentCorrectionDrafts(rows));
    setBulkIssues([]);
    setBulkError('');
    setBulkStage('correction');
  };

  const validateFailureCorrection = () => {
    const effectiveRows = resolveStudentCorrectionDrafts(bulkCorrectionRows);
    const committedStudentIds = successfulStudentIds(bulkSentRows, bulkFailures);
    const preview = validateStudentImportRows(
      effectiveRows,
      [...sameSchoolStudentIds, ...committedStudentIds],
    );
    setBulkRows(preview.rows);
    setBulkIssues(preview.issues);
    setBulkError('');
    setBulkStage('correction-preview');
  };

  const updateCorrectionRow = (
    lineNumber: number,
    field: keyof Omit<StudentCorrectionDraft, 'lineNumber' | 'originalPassword'>,
    value: string,
  ) => {
    setBulkCorrectionRows(current => current.map(row =>
      row.lineNumber === lineNumber ? { ...row, [field]: value } : row,
    ));
  };

  const handleDelete = async () => {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    setDeleteError('');
    try {
      await deleteStudent(deleteTarget.id);
      setDeleteConfirm(null);
    } catch (error) {
      setDeleteError(errorMessage(error, '删除失败，学生未被删除'));
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="mx-auto max-w-6xl p-4 sm:p-6">
      <button
        type="button"
        onClick={() => navigate('classes')}
        className="mb-4 inline-flex min-h-9 items-center gap-1 rounded-md text-sm text-[#646A73] transition-colors hover:bg-[#F2F3F5] hover:text-[#1F2329]"
      >
        <ChevronLeft className="h-4 w-4" />班级管理
      </button>

      <div className="mb-5 flex flex-col gap-4 border-b border-[#EFF0F1] pb-5 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-[#1F2329]">{cls.grade} {cls.major}</h1>
          <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-[#646A73]">
            <span className="break-words">{cls.school}</span>
            <span className="text-[#DEE0E3]" aria-hidden="true">·</span>
            <span className="inline-flex items-center gap-1.5"><Users className="h-4 w-4 text-[#8F959E]" aria-hidden="true" /><span className="tabular-nums">{classStudents.length}</span> 名学生</span>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => { resetBulk(); setBulkOpen(true); }}
            className="flat-btn-secondary gap-1.5 px-3"
          >
            <Upload className="h-4 w-4" />批量导入
          </button>
          <button
            type="button"
            onClick={openAdd}
            className="flat-btn-primary gap-1.5 px-3"
          >
            <Plus className="h-4 w-4" />添加学生
          </button>
        </div>
      </div>

      <div className="mb-4">
        <label htmlFor="student-search" className="sr-only">搜索学生</label>
        <input
          id="student-search"
          type="search"
          placeholder="搜索学号、姓名或邮箱..."
          value={search}
          onChange={event => setSearch(event.target.value)}
          className="flat-input sm:max-w-sm"
        />
      </div>

      <div className="overflow-hidden rounded-lg border border-[#DEE0E3] bg-white">
        <div className="hidden overflow-x-auto md:block">
          <table className="flat-table w-full">
            <thead>
              <tr className="border-b border-[#EFF0F1] bg-[#FAFBFC]">
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">学号</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">姓名</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">邮箱</th>
                <th className="px-4 py-3 text-right text-xs font-medium tracking-wide text-[#8F959E]">操作</th>
              </tr>
            </thead>
            <tbody>
              {filtered.length === 0 ? (
                <tr>
                  <td colSpan={4} className="py-12 text-center">
                    <Users className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" />
                    <p className="text-sm text-[#646A73]">{search ? '没有找到匹配的学生' : '还没有添加学生'}</p>
                  </td>
                </tr>
              ) : filtered.map(student => (
                <tr key={student.id} className="border-b border-[#EFF0F1] hover:bg-[#F2F3F5]">
                  <td className="px-4 py-3 font-mono text-sm tabular-nums text-[#1F2329]">{student.studentId}</td>
                  <td className="px-4 py-3 text-sm text-[#1F2329]">{student.name}</td>
                  <td className="px-4 py-3 text-sm text-[#646A73]">{student.email || '—'}</td>
                  <td className="px-4 py-3">
                    <div className="flex items-center justify-end gap-1">
                      <button
                        type="button"
                        onClick={() => setResetTarget(student)}
                        aria-label={`重置学生 ${student.name} ${student.studentId} 的密码`}
                        title={`重置学生 ${student.name} 的密码`}
                        className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-[color,background-color,transform] hover:bg-[#FFF7ED] hover:text-[#B25E09] active:scale-95"
                      >
                        <KeyRound className="h-4 w-4" />
                      </button>
                      <button
                        type="button"
                        onClick={() => openEdit(student)}
                        aria-label={`编辑学生 ${student.name} ${student.studentId}`}
                        title={`编辑学生 ${student.name} ${student.studentId}`}
                        className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-[color,background-color,transform] hover:bg-[#E8F0FF] hover:text-[#3370FF] active:scale-95"
                      >
                        <Edit2 className="h-4 w-4" />
                      </button>
                      <button
                        type="button"
                        onClick={() => { setDeleteConfirm(student.id); setDeleteError(''); }}
                        aria-label={`删除学生 ${student.name} ${student.studentId}`}
                        title={`删除学生 ${student.name} ${student.studentId}`}
                        className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-[color,background-color,transform] hover:bg-[#FFF2F1] hover:text-[#C92A2A] active:scale-95"
                      >
                        <Trash2 className="h-4 w-4" />
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="divide-y divide-[#EFF0F1] md:hidden">
          {filtered.length === 0 ? (
            <div className="py-12 text-center">
              <Users className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" />
              <p className="text-sm text-[#646A73]">{search ? '没有找到匹配的学生' : '还没有添加学生'}</p>
            </div>
          ) : filtered.map(student => (
            <article key={student.id} className="p-4">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <p className="break-all font-mono text-sm tabular-nums text-[#1F2329]">{student.studentId}</p>
                  <p className="mt-1 text-sm text-[#1F2329]">{student.name}</p>
                </div>
                <div className="flex gap-1">
                  <button
                    type="button"
                    onClick={() => setResetTarget(student)}
                    aria-label={`重置学生 ${student.name} ${student.studentId} 的密码`}
                    title={`重置学生 ${student.name} 的密码`}
                    className="flex h-10 w-10 items-center justify-center rounded-md border border-[#D0D3D6] text-[#646A73] transition-transform hover:border-[#FFE2C2] hover:bg-[#FFF7ED] hover:text-[#B25E09] active:scale-95"
                  >
                    <KeyRound className="h-4 w-4" />
                  </button>
                  <button
                    type="button"
                    onClick={() => openEdit(student)}
                    aria-label={`编辑学生 ${student.name} ${student.studentId}`}
                    className="flex h-10 w-10 items-center justify-center rounded-md border border-[#D0D3D6] text-[#646A73] transition-transform active:scale-95"
                  >
                    <Edit2 className="h-4 w-4" />
                  </button>
                  <button
                    type="button"
                    onClick={() => { setDeleteConfirm(student.id); setDeleteError(''); }}
                    aria-label={`删除学生 ${student.name} ${student.studentId}`}
                    className="flex h-10 w-10 items-center justify-center rounded-md border border-[#F8C4C2] text-[#C92A2A] transition-transform active:scale-95"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                </div>
              </div>
              <p className="mt-2 break-all text-sm text-[#646A73]">{student.email || '未填写邮箱'}</p>
            </article>
          ))}
        </div>
        <div className="border-t border-[#EFF0F1] bg-[#FAFBFC] px-4 py-2.5 text-xs text-[#8F959E]">
          当前筛选共 {filtered.length} 名学生
        </div>
      </div>

      <Dialog.Root open={editOpen} onOpenChange={handleEditOpenChange}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 max-h-[90vh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto p-5 sm:p-6">
            <div className="mb-5 flex items-center justify-between">
              <Dialog.Title className="flex items-center gap-2 text-lg font-semibold text-[#1F2329]">
                <UserPlus className="h-5 w-5 text-[#3370FF]" />
                {editingId ? '编辑学生' : '添加学生'}
              </Dialog.Title>
              <Dialog.Close aria-label="关闭学生表单" disabled={saving} className="flex h-10 w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]">
                <X className="h-5 w-5" />
              </Dialog.Close>
            </div>
            <Dialog.Description className="sr-only">填写学生学号、姓名、可选邮箱和独立初始密码。编辑时留空密码表示不修改。</Dialog.Description>
            <div className="space-y-4">
              <div>
                <label htmlFor="student-form-id" className="mb-1 block text-sm font-medium text-[#1F2329]">学号 *</label>
                <input
                  id="student-form-id"
                  type="text"
                  value={form.studentId}
                  onChange={event => setForm(current => ({ ...current, studentId: event.target.value }))}
                  placeholder="例：2022001"
                  disabled={saving}
                  className="flat-input"
                />
              </div>
              <div>
                <label htmlFor="student-form-name" className="mb-1 block text-sm font-medium text-[#1F2329]">姓名 *</label>
                <input
                  id="student-form-name"
                  type="text"
                  value={form.name}
                  onChange={event => setForm(current => ({ ...current, name: event.target.value }))}
                  placeholder="学生真实姓名"
                  disabled={saving}
                  className="flat-input"
                />
              </div>
              <div>
                <label htmlFor="student-form-email" className="mb-1 block text-sm font-medium text-[#1F2329]">邮箱（可选）</label>
                <input
                  id="student-form-email"
                  type="email"
                  value={form.email}
                  onChange={event => setForm(current => ({ ...current, email: event.target.value }))}
                  placeholder="电子邮箱"
                  disabled={saving}
                  className="flat-input"
                />
              </div>
              <label className="block text-sm text-[#1F2329]">
                <span className="mb-1 block">{editingId ? '新密码（可选）' : '独立初始密码 *'}</span>
                <PasswordInput
                  value={form.password}
                  onChange={value => setForm(current => ({ ...current, password: value }))}
                  placeholder={editingId ? '留空则不修改密码' : '至少 6 位，例如 Learn#2026'}
                  autoComplete="new-password"
                  disabled={saving}
                  withIcon={false}
                />
              </label>
              <p className="text-xs text-[#8F959E]">
                {editingId ? '留空会保留现有密码；页面不会回填或展示密码。' : '每位学生必须使用自己的初始密码，不提供统一默认口令。'}
              </p>
              {formError && (
                <div role="alert" className="flat-notice-enter flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                  <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />{formError}
                </div>
              )}
            </div>
            <div className="mt-6 flex gap-3">
              <Dialog.Close disabled={saving} className="flat-btn-secondary flex-1 px-4">取消</Dialog.Close>
              <button
                type="button"
                onClick={handleSave}
                disabled={saving}
                className="flat-btn-primary flex-1 px-4"
              >
                {saving ? '正在保存…' : editingId ? '保存修改' : '添加学生'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <Dialog.Root
        open={bulkOpen}
        onOpenChange={open => {
          if (bulkBusy || fileBusy) return;
          setBulkOpen(open);
          if (!open) resetBulk();
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 max-h-[92vh] w-[calc(100%-2rem)] max-w-3xl -translate-x-1/2 -translate-y-1/2 overflow-y-auto p-5 sm:p-6">
            <div className="mb-4 flex items-center justify-between">
              <Dialog.Title className="flex items-center gap-2 text-lg font-semibold text-[#1F2329]">
                <Upload className="h-5 w-5 text-[#3370FF]" />批量导入学生
              </Dialog.Title>
              <Dialog.Close aria-label="关闭批量导入" disabled={bulkBusy || fileBusy} className="flex h-10 w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]">
                <X className="h-5 w-5" />
              </Dialog.Close>
            </div>
            <Dialog.Description className="mb-3 text-sm text-[#646A73]">
              选择 Excel 后先检查行号、重复学号和密码，再确认导入。只重试失败行，不重复创建已成功的记录。
            </Dialog.Description>

            {bulkStage === 'select' && (
              <>
                <div className="mb-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <button
                    type="button"
                    onClick={handleDownloadTemplate}
                    disabled={templateBusy || fileBusy}
                    className="flat-btn-secondary gap-2 px-3 py-3"
                  >
                    <Download className="h-4 w-4" />{templateBusy ? '正在生成…' : '下载 Excel 模板'}
                  </button>
                  <label className="flat-btn-secondary cursor-pointer gap-2 px-3 py-3">
                    <Upload className="h-4 w-4" />{fileBusy ? '正在读取…' : '选择 Excel'}
                    <input
                      type="file"
                      accept=".xlsx,.xls"
                      disabled={fileBusy || bulkBusy}
                      className="sr-only"
                      onChange={event => {
                        const file = event.target.files?.[0];
                        event.target.value = '';
                        handleExcelFile(file);
                      }}
                    />
                  </label>
                </div>
                <div className="rounded-md border border-[#EFF0F1] bg-[#FAFBFC] p-3 text-xs leading-6 text-[#646A73]">
                  <div className="mb-1 flex items-center gap-2 font-medium text-[#1F2329]">
                    <FileSpreadsheet className="h-4 w-4 text-[#34C724]" />模板列：学号、姓名、邮箱、初始密码
                  </div>
                  <p>学号、姓名和每位学生各自的初始密码必填；邮箱可选。</p>
                  <p>请把学号列设为文本格式以保留前导零。同校学号必须唯一，不同学校可使用相同学号。</p>
                </div>
                {bulkFileName && <p className="mt-2 break-all text-sm text-[#646A73]">当前文件：{bulkFileName}</p>}
                {bulkError && (
                  <div role="alert" className="flat-notice-enter mt-3 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                    <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />{bulkError}
                  </div>
                )}
              </>
            )}

            {(bulkStage === 'preview' || bulkStage === 'correction-preview') && (
              <>
                <div className="mb-3 rounded-md border border-[#E8F0FF] bg-[#F5F8FF] px-3 py-2 text-sm text-[#245BDB]">
                  {bulkStage === 'correction-preview' ? '失败行已重新校验：' : `${bulkFileName}：`}
                  {bulkStage === 'correction-preview' ? `可重试 ${bulkRows.length} 条失败记录` : `可导入 ${bulkRows.length} 条`}，本地检查发现 {bulkIssues.length} 个问题。
                </div>
                {bulkIssues.length > 0 && (
                  <div role="alert" className="flat-notice-enter mb-3 max-h-40 overflow-y-auto rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">
                    {bulkIssues.map((issue, index) => (
                      <p key={`${issue.lineNumber}-${issue.studentId || ''}-${index}`}>
                        Excel 第 {issue.lineNumber} 行{issue.studentId ? `（${issue.studentId}）` : ''}：{issue.message}
                      </p>
                    ))}
                  </div>
                )}
                <div className="max-h-64 overflow-auto rounded-md border border-[#EFF0F1]">
                  <table className="flat-table min-w-[600px]">
                    <thead className="sticky top-0 bg-[#FAFBFC] text-left text-xs text-[#8F959E]">
                      <tr>
                        <th className="px-3 py-2">Excel 行号</th>
                        <th className="px-3 py-2">学号</th>
                        <th className="px-3 py-2">姓名</th>
                        <th className="px-3 py-2">邮箱</th>
                      </tr>
                    </thead>
                    <tbody>
                      {bulkRows.map(row => (
                        <tr key={`${row.lineNumber}-${row.studentId}`} className="border-t border-[#EFF0F1]">
                          <td className="px-3 py-2 text-[#646A73]">{row.lineNumber}</td>
                          <td className="px-3 py-2 font-mono tabular-nums text-[#1F2329]">{row.studentId}</td>
                          <td className="px-3 py-2 text-[#1F2329]">{row.name}</td>
                          <td className="px-3 py-2 text-[#646A73]">{row.email || '—'}</td>
                        </tr>
                      ))}
                      {bulkRows.length === 0 && (
                        <tr><td colSpan={4} className="px-3 py-8 text-center text-[#8F959E]">没有可导入的行</td></tr>
                      )}
                    </tbody>
                  </table>
                </div>
                <p className="mt-2 text-xs text-[#8F959E]">密码只用于本次创建，不会显示在预览或结果中。</p>
                {bulkError && (
                  <div role="alert" className="flat-notice-enter mt-3 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                    <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />{bulkError}
                  </div>
                )}
                <div className="mt-5 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
                  <button
                    type="button"
                    onClick={() => {
                      if (bulkStage === 'correction-preview') {
                        setBulkStage('correction');
                      } else {
                        setBulkStage('select');
                        setBulkRows([]);
                        setBulkIssues([]);
                        setBulkError('');
                      }
                    }}
                    disabled={bulkBusy}
                    className="flat-btn-secondary px-4"
                  >
                    {bulkStage === 'correction-preview' ? '返回修正失败行' : '重新选择文件'}
                  </button>
                  <button
                    type="button"
                    onClick={() => runStudentImport(bulkRows)}
                    disabled={bulkBusy || bulkRows.length === 0 || bulkIssues.length > 0}
                    className="flat-btn-primary px-4"
                  >
                    {bulkBusy ? '正在导入…' : `确认导入 ${bulkRows.length} 名学生`}
                  </button>
                </div>
              </>
            )}

            {bulkStage === 'correction' && (
              <>
                <div className="mb-3 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-sm text-[#B25E09]">
                  仅修正并重试上次失败的 {bulkCorrectionRows.length} 行记录，已成功记录不会再次提交；Excel 原行号保持不变。
                </div>
                <div className="mb-3 max-h-24 overflow-y-auto rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">
                  {bulkFailures.map((failure, index) => (
                    <p key={`${failure.rowIndex}-${failure.lineNumber}-${index}`}>
                      Excel 第 {failure.lineNumber || '未知'} 行：{failure.reason}
                    </p>
                  ))}
                </div>
                <div className="max-h-[52vh] overflow-auto rounded-md border border-[#EFF0F1]">
                  <table className="flat-table min-w-[850px]">
                    <thead className="sticky top-0 bg-[#FAFBFC] text-left text-xs text-[#8F959E]">
                      <tr>
                        <th className="px-3 py-2">Excel 行号</th>
                        <th className="px-3 py-2">学号</th>
                        <th className="px-3 py-2">姓名</th>
                        <th className="px-3 py-2">邮箱</th>
                        <th className="px-3 py-2">新密码</th>
                      </tr>
                    </thead>
                    <tbody>
                      {bulkCorrectionRows.map(row => (
                        <tr key={row.lineNumber} className="border-t border-[#EFF0F1] align-top">
                          <td className="px-3 py-2 font-mono text-[#646A73]">{row.lineNumber}</td>
                          <td className="px-3 py-2">
                            <input
                              aria-label={`Excel 第 ${row.lineNumber} 行学号`}
                              value={row.studentId}
                              onChange={event => updateCorrectionRow(row.lineNumber, 'studentId', event.target.value)}
                              className="flat-input min-h-10 w-36 px-2 font-mono tabular-nums"
                            />
                          </td>
                          <td className="px-3 py-2">
                            <input
                              aria-label={`Excel 第 ${row.lineNumber} 行姓名`}
                              value={row.name}
                              onChange={event => updateCorrectionRow(row.lineNumber, 'name', event.target.value)}
                              className="flat-input min-h-10 w-32 px-2"
                            />
                          </td>
                          <td className="px-3 py-2">
                            <input
                              aria-label={`Excel 第 ${row.lineNumber} 行邮箱`}
                              type="email"
                              value={row.email}
                              onChange={event => updateCorrectionRow(row.lineNumber, 'email', event.target.value)}
                              className="flat-input min-h-10 w-52 px-2"
                            />
                          </td>
                          <td className="px-3 py-2">
                            <input
                              aria-label={`Excel 第 ${row.lineNumber} 行新密码`}
                              type="password"
                              value={row.password}
                              onChange={event => updateCorrectionRow(row.lineNumber, 'password', event.target.value)}
                              placeholder="留空保留上次密码"
                              autoComplete="new-password"
                              className="flat-input min-h-10 w-44 px-2"
                            />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <p className="mt-2 text-xs text-[#8F959E]">
                  密码输入框留空会保留该失败行上次输入的密码；若失败原因与密码强度有关，请重新输入。关闭弹窗会清除这些口令状态。
                </p>
                {bulkError && (
                  <div role="alert" className="flat-notice-enter mt-3 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                    <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />{bulkError}
                  </div>
                )}
                <div className="mt-5 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
                  <button
                    type="button"
                    onClick={() => setBulkStage('result')}
                    disabled={bulkBusy}
                    className="flat-btn-secondary px-4"
                  >
                    返回结果
                  </button>
                  <button
                    type="button"
                    onClick={validateFailureCorrection}
                    disabled={bulkBusy || bulkCorrectionRows.length === 0}
                    className="flat-btn-primary px-4"
                  >
                    重新校验并预览
                  </button>
                </div>
              </>
            )}

            {bulkStage === 'result' && bulkResult && (
              <>
                <div aria-live="polite" className="mb-3 grid grid-cols-2 gap-3">
                  <div className="rounded-md border border-[#D6F5D0] bg-[#F2FCF0] p-3">
                    <p className="text-2xl font-semibold tabular-nums text-[#1E7E34]">{bulkResult.success_count}</p>
                    <p className="text-sm text-[#1E7E34]">后端确认成功</p>
                  </div>
                  <div className="rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3">
                    <p className="text-2xl font-semibold tabular-nums text-[#C92A2A]">{bulkResult.failure_count}</p>
                    <p className="text-sm text-[#C92A2A]">失败</p>
                  </div>
                </div>
                {bulkFailures.length === 0 ? (
                  <div className="flex items-center gap-2 rounded-md border border-[#D6F5D0] bg-[#F2FCF0] px-3 py-3 text-sm text-[#1E7E34]">
                    <Check className="h-4 w-4" />本批次已全部导入成功。
                  </div>
                ) : (
                  <div className="max-h-56 overflow-y-auto rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">
                    {bulkFailures.map((failure, index) => (
                      <p key={`${failure.rowIndex}-${failure.studentId || ''}-${index}`}>
                        Excel 第 {failure.lineNumber || '未知'} 行{failure.studentId ? `（${failure.studentId}）` : ''}：{failure.reason}
                      </p>
                    ))}
                  </div>
                )}
                {bulkError && (
                  <div role="alert" className="flat-notice-enter mt-3 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                    <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />{bulkError}
                  </div>
                )}
                <div className="mt-5 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
                  <button
                    type="button"
                    onClick={() => { setBulkStage('select'); setBulkRows([]); setBulkIssues([]); setBulkError(''); }}
                    disabled={bulkBusy}
                    className="flat-btn-secondary px-4"
                  >
                    选择修正后的文件
                  </button>
                  {bulkFailures.length > 0 && (
                    <button
                      type="button"
                      onClick={beginFailureCorrection}
                      disabled={bulkBusy}
                      className="flat-btn-primary px-4"
                    >
                      修正 {bulkFailures.length} 行失败记录
                    </button>
                  )}
                  <Dialog.Close disabled={bulkBusy} className="flat-btn-secondary px-4">完成</Dialog.Close>
                </div>
              </>
            )}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <Dialog.Root open={!!deleteConfirm} onOpenChange={open => { if (!open && !deleting) { setDeleteConfirm(null); setDeleteError(''); } }}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 p-5 sm:p-6">
            <Dialog.Title className="mb-2 text-lg font-semibold text-[#1F2329]">删除学生</Dialog.Title>
            <Dialog.Description className="mb-4 text-sm leading-6 text-[#646A73]">
              {deleteTarget ? (
                <>将删除 {deleteTarget.name}（学号 {deleteTarget.studentId}），该生的提交记录也会一并受到影响。此操作不可撤销。</>
              ) : '目标学生已不存在，请刷新名单。'}
            </Dialog.Description>
            <div className="mb-4 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-sm text-[#B25E09]">
              删除前请确认已导出需要保留的回执和附件。当前页面未加载提交列表，因此不显示未经加载的提交数量。
            </div>
            {deleteError && <div role="alert" className="flat-notice-enter mb-4 rounded-lg bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">{deleteError}</div>}
            <div className="flex gap-3">
              <Dialog.Close disabled={deleting} className="flat-btn-secondary flex-1 px-4">取消</Dialog.Close>
              <button
                type="button"
                onClick={handleDelete}
                disabled={deleting || !deleteTarget}
                className="min-h-11 flex-1 rounded-md bg-[#F54A45] px-4 py-2 text-sm text-white hover:bg-[#C92A2A] disabled:cursor-not-allowed disabled:opacity-60"
              >
                {deleting ? '正在删除…' : '确认删除学生'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <ResetPasswordDialog
        open={!!resetTarget}
        onOpenChange={open => { if (!open) setResetTarget(null); }}
        targetName={resetTarget?.name || ''}
        targetAccount={resetTarget?.studentId || ''}
        targetRoleLabel="学生"
        onConfirm={newPassword => {
          if (!resetTarget) return Promise.reject(new Error('目标学生不存在'));
          return studentsApi.resetPassword(resetTarget.id, newPassword);
        }}
      />
    </div>
  );
}
