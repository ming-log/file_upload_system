import { useState } from 'react';
import { AlertCircle, BookCopy, Download, Edit2, Plus, Trash2, X } from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import { useApp } from '../../context';
import { formatDate } from '../../datetime';
import type { Course } from '../../types';
import { ExportJobsDialog } from './ExportJobsDialog';

interface FormData {
  semester: string;
  name: string;
  classId: string;
}

const emptyForm: FormData = { semester: '', name: '', classId: '' };
const BASE_SEMESTERS = [
  '2024春季学期', '2024秋季学期', '2025春季学期', '2025秋季学期',
  '2026春季学期', '2026秋季学期',
];

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export function CoursesPage() {
  const {
    currentUser, classes, courses, assignments, selectedClassId,
    addCourse, updateCourse, deleteCourse,
  } = useApp();

  const myClasses = currentUser?.role === 'admin'
    ? classes
    : classes.filter(clazz => clazz.teacherId === currentUser?.id);
  const myCourses = currentUser?.role === 'admin'
    ? courses
    : courses.filter(course => course.teacherId === currentUser?.id);

  const [editOpen, setEditOpen] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
  const [form, setForm] = useState<FormData>(emptyForm);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [formError, setFormError] = useState('');
  const [deleteError, setDeleteError] = useState('');
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [search, setSearch] = useState('');
  const [semesterFilter, setSemesterFilter] = useState('');
  const [classFilter, setClassFilter] = useState('');
  const [exportScope, setExportScope] = useState<{ id: string; name: string } | null>(null);

  const classById = new Map(classes.map(clazz => [clazz.id, clazz]));
  const semesterOptions = Array.from(new Set([...BASE_SEMESTERS, ...myCourses.map(course => course.semester)]));
  const filtered = myCourses.filter(course => {
    const query = search.trim().toLowerCase();
    const clazz = classById.get(course.classId);
    const searchable = `${course.name} ${course.semester} ${clazz ? `${clazz.grade} ${clazz.major} ${clazz.school}` : ''}`.toLowerCase();
    return (!query || searchable.includes(query))
      && (!semesterFilter || course.semester === semesterFilter)
      && (!classFilter || course.classId === classFilter);
  });

  const deleteTarget = deleteConfirm ? myCourses.find(course => course.id === deleteConfirm) : undefined;
  const deleteAssignments = deleteTarget
    ? assignments.filter(assignment => assignment.courseId === deleteTarget.id)
    : [];

  const openAdd = () => {
    const preferredClassId = selectedClassId && myClasses.some(clazz => clazz.id === selectedClassId)
      ? selectedClassId
      : myClasses[0]?.id || '';
    setForm({ ...emptyForm, classId: preferredClassId });
    setEditingId(null);
    setFormError('');
    setEditOpen(true);
  };

  const openEdit = (course: Course) => {
    setForm({ semester: course.semester, name: course.name, classId: course.classId });
    setEditingId(course.id);
    setFormError('');
    setEditOpen(true);
  };

  const handleSave = async () => {
    if (saving) return;
    const semester = form.semester.trim();
    const name = form.name.trim();
    if (!semester) { setFormError('请输入学期'); return; }
    if (!name) { setFormError('请输入课程名称'); return; }
    if (!form.classId) { setFormError('请选择关联班级'); return; }

    setSaving(true);
    setFormError('');
    try {
      if (editingId) {
        const existing = myCourses.find(course => course.id === editingId);
        if (!existing) throw new Error('课程不存在，请刷新列表后重试');
        await updateCourse({ ...existing, semester, name, classId: form.classId });
      } else {
        await addCourse({ semester, name, classId: form.classId });
      }
      setEditOpen(false);
    } catch (error) {
      setFormError(errorMessage(error, '保存失败，输入内容已保留，请重试'));
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    setDeleteError('');
    try {
      await deleteCourse(deleteTarget.id);
      setDeleteConfirm(null);
    } catch (error) {
      setDeleteError(errorMessage(error, '删除失败，课程未被删除'));
    } finally {
      setDeleting(false);
    }
  };

  const getClassName = (classId: string) => {
    const clazz = classById.get(classId);
    return clazz ? `${clazz.grade} ${clazz.major}` : '未知班级';
  };

  const openExport = (course: Course) => {
    setExportScope({ id: course.id, name: `${course.name} · ${course.semester}` });
  };

  return (
    <div className="mx-auto max-w-6xl p-4 sm:p-6">
      <div className="mb-6 flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-[#1F2329]">课程管理</h1>
          <p className="mt-1 text-sm text-[#646A73]">管理班级的课程和学期信息</p>
        </div>
        <button
          type="button"
          onClick={openAdd}
          disabled={myClasses.length === 0}
          className="flat-btn-primary gap-1.5 px-3 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <Plus className="h-4 w-4" />新建课程
        </button>
      </div>

      <div className="mb-5 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-[#646A73]" aria-label="课程统计">
        <span><strong className="font-medium tabular-nums text-[#1F2329]">{myCourses.length}</strong> 门课程</span>
        <span className="text-[#DEE0E3]" aria-hidden="true">·</span>
        <span><strong className="font-medium tabular-nums text-[#1F2329]">{new Set(myCourses.map(course => course.semester)).size}</strong> 个学期</span>
        <span className="text-[#DEE0E3]" aria-hidden="true">·</span>
        <span><strong className="font-medium tabular-nums text-[#1F2329]">{myClasses.length}</strong> 个班级</span>
      </div>

      {myClasses.length === 0 && (
        <div className="mb-4 flex items-center gap-2 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-4 py-3 text-sm text-[#B25E09]">
          <AlertCircle className="h-4 w-4 flex-shrink-0" />
          请先在“班级管理”中创建班级，才能创建课程。
        </div>
      )}

      <div className="mb-4 grid grid-cols-1 gap-3 md:grid-cols-[minmax(0,1fr)_11rem_14rem]">
        <div>
          <label htmlFor="course-search" className="sr-only">搜索课程</label>
          <input
            id="course-search"
            type="search"
            placeholder="搜索课程名称、学期或班级..."
            value={search}
            onChange={event => setSearch(event.target.value)}
            className="flat-input"
          />
        </div>
        <div>
          <label htmlFor="course-semester-filter" className="sr-only">按学期筛选</label>
          <select
            id="course-semester-filter"
            value={semesterFilter}
            onChange={event => setSemesterFilter(event.target.value)}
            className="flat-select"
          >
            <option value="">全部学期</option>
            {semesterOptions.map(semester => <option key={semester} value={semester}>{semester}</option>)}
          </select>
        </div>
        <div>
          <label htmlFor="course-class-filter" className="sr-only">按班级筛选</label>
          <select
            id="course-class-filter"
            value={classFilter}
            onChange={event => setClassFilter(event.target.value)}
            className="flat-select"
          >
            <option value="">全部班级</option>
            {myClasses.map(clazz => (
              <option key={clazz.id} value={clazz.id}>{clazz.grade} {clazz.major} · {clazz.school}</option>
            ))}
          </select>
        </div>
      </div>

      <div className="overflow-hidden rounded-lg border border-[#DEE0E3] bg-white">
        <div className="hidden overflow-x-auto md:block">
          <table className="flat-table w-full">
            <thead>
              <tr className="border-b border-[#EFF0F1] bg-[#FAFBFC]">
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">课程名称</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">学期</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">关联班级</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">作业数</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">创建时间</th>
                <th className="px-4 py-3 text-right text-xs font-medium tracking-wide text-[#8F959E]">操作</th>
              </tr>
            </thead>
            <tbody>
              {filtered.length === 0 ? (
                <tr>
                  <td colSpan={6} className="py-12 text-center">
                    <BookCopy className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" />
                    <p className="text-sm text-[#646A73]">{search || semesterFilter || classFilter ? '没有匹配的课程' : '还没有创建课程'}</p>
                  </td>
                </tr>
              ) : filtered.map(course => {
                const assignmentCount = assignments.filter(assignment => assignment.courseId === course.id).length;
                return (
                  <tr key={course.id} className="border-b border-[#EFF0F1] hover:bg-[#F2F3F5]">
                    <td className="px-4 py-3 text-sm text-[#1F2329]">{course.name}</td>
                    <td className="px-4 py-3">
                      <span className="rounded bg-[#F5F6F7] px-2 py-1 text-xs text-[#646A73]">{course.semester}</span>
                    </td>
                    <td className="px-4 py-3 text-sm text-[#646A73]">{getClassName(course.classId)}</td>
                    <td className="px-4 py-3 text-sm text-[#646A73]">{assignmentCount}</td>
                    <td className="px-4 py-3 text-sm text-[#646A73]">{formatDate(course.createdAt)}</td>
                    <td className="px-4 py-3">
                      <div className="flex items-center justify-end gap-1">
                        <button
                          type="button"
                          onClick={() => openExport(course)}
                          aria-label={`打开课程 ${course.name} 的异步导出任务`}
                          title={`导出课程 ${course.name}`}
                          className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-[color,background-color,transform] hover:bg-[#E8F0FF] hover:text-[#3370FF] active:scale-95"
                        >
                          <Download className="h-4 w-4" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={() => openEdit(course)}
                          aria-label={`编辑课程 ${course.name}`}
                          title={`编辑课程 ${course.name}`}
                          className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-[color,background-color,transform] hover:bg-[#E8F0FF] hover:text-[#3370FF] active:scale-95"
                        >
                          <Edit2 className="h-4 w-4" />
                        </button>
                        <button
                          type="button"
                          onClick={() => { setDeleteConfirm(course.id); setDeleteError(''); }}
                          aria-label={`删除课程 ${course.name}`}
                          title={`删除课程 ${course.name}`}
                          className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-[color,background-color,transform] hover:bg-[#FFF2F1] hover:text-[#C92A2A] active:scale-95"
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

        <div className="divide-y divide-[#EFF0F1] md:hidden">
          {filtered.length === 0 ? (
            <div className="py-12 text-center">
              <BookCopy className="mx-auto mb-2 h-10 w-10 text-[#C9CDD4]" />
              <p className="text-sm text-[#646A73]">{search || semesterFilter || classFilter ? '没有匹配的课程' : '还没有创建课程'}</p>
            </div>
          ) : filtered.map(course => {
            const assignmentCount = assignments.filter(assignment => assignment.courseId === course.id).length;
            return (
              <article key={course.id} className="p-4">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <h2 className="break-words text-sm font-medium text-[#1F2329]">{course.name}</h2>
                    <p className="mt-1 text-sm text-[#646A73]">{getClassName(course.classId)}</p>
                  </div>
                  <span className="flex-shrink-0 rounded bg-[#F5F6F7] px-2 py-1 text-xs text-[#646A73]">{course.semester}</span>
                </div>
                <p className="mt-2 text-xs text-[#8F959E]">{assignmentCount} 项作业 · 创建于 {formatDate(course.createdAt)}</p>
                <div className="mt-3 flex flex-wrap justify-end gap-2">
                  <button
                    type="button"
                    onClick={() => openExport(course)}
                    aria-label={`打开课程 ${course.name} 的异步导出任务`}
                    className="flat-btn-secondary gap-1.5 px-3"
                  >
                    <Download className="h-4 w-4" aria-hidden="true" />导出
                  </button>
                  <button
                    type="button"
                    onClick={() => openEdit(course)}
                    aria-label={`编辑课程 ${course.name}`}
                    className="flat-btn-secondary gap-1.5 px-3"
                  >
                    <Edit2 className="h-4 w-4" />编辑
                  </button>
                  <button
                    type="button"
                    onClick={() => { setDeleteConfirm(course.id); setDeleteError(''); }}
                    aria-label={`删除课程 ${course.name}`}
                    className="flat-btn-danger gap-1.5 px-3"
                  >
                    <Trash2 className="h-4 w-4" />删除
                  </button>
                </div>
              </article>
            );
          })}
        </div>
        <div className="border-t border-[#EFF0F1] bg-[#FAFBFC] px-4 py-2.5 text-xs text-[#8F959E]">
          当前筛选共 {filtered.length} 门课程
        </div>
      </div>

      <Dialog.Root open={editOpen} onOpenChange={open => { if (!saving) setEditOpen(open); }}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 max-h-[90vh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto p-5 sm:p-6">
            <div className="mb-5 flex items-center justify-between">
              <Dialog.Title className="text-lg font-semibold text-[#1F2329]">{editingId ? '编辑课程' : '新建课程'}</Dialog.Title>
              <Dialog.Close aria-label="关闭课程表单" disabled={saving} className="flex h-10 w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]">
                <X className="h-5 w-5" />
              </Dialog.Close>
            </div>
            <Dialog.Description className="sr-only">填写课程学期、课程名称并选择关联班级。</Dialog.Description>
            <div className="space-y-4">
              <div>
                <label htmlFor="course-form-semester" className="mb-1 block text-sm text-[#646A73]">学期 *</label>
                <select
                  id="course-form-semester-select"
                  value={BASE_SEMESTERS.includes(form.semester) ? form.semester : ''}
                  onChange={event => setForm(current => ({ ...current, semester: event.target.value }))}
                  disabled={saving}
                  className="flat-select"
                >
                  <option value="">选择常用学期</option>
                  {BASE_SEMESTERS.map(semester => <option key={semester} value={semester}>{semester}</option>)}
                </select>
                <input
                  id="course-form-semester"
                  type="text"
                  value={form.semester}
                  onChange={event => setForm(current => ({ ...current, semester: event.target.value }))}
                  placeholder="或手动输入学期名称"
                  disabled={saving}
                  className="mt-2 flat-input"
                />
              </div>
              <div>
                <label htmlFor="course-form-name" className="mb-1 block text-sm text-[#646A73]">课程名称 *</label>
                <input
                  id="course-form-name"
                  type="text"
                  value={form.name}
                  onChange={event => setForm(current => ({ ...current, name: event.target.value }))}
                  placeholder="例：Web 前端开发"
                  disabled={saving}
                  className="flat-input"
                />
              </div>
              <div>
                <label htmlFor="course-form-class" className="mb-1 block text-sm text-[#646A73]">关联班级 *</label>
                <select
                  id="course-form-class"
                  value={form.classId}
                  onChange={event => setForm(current => ({ ...current, classId: event.target.value }))}
                  disabled={saving}
                  className="flat-select"
                >
                  <option value="">请选择班级</option>
                  {myClasses.map(clazz => (
                    <option key={clazz.id} value={clazz.id}>{clazz.grade} {clazz.major} - {clazz.school}</option>
                  ))}
                </select>
              </div>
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
                {saving ? '正在保存…' : editingId ? '保存修改' : '创建课程'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <Dialog.Root open={!!deleteConfirm} onOpenChange={open => { if (!open && !deleting) { setDeleteConfirm(null); setDeleteError(''); } }}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 p-5 sm:p-6">
            <Dialog.Title className="mb-2 text-lg font-semibold text-[#1F2329]">删除课程</Dialog.Title>
            <Dialog.Description className="mb-4 text-sm leading-6 text-[#646A73]">
              {deleteTarget ? (
                <>将删除“{deleteTarget.name}”（{deleteTarget.semester}，{getClassName(deleteTarget.classId)}），并影响 {deleteAssignments.length} 项作业及其全部提交记录。此操作不可撤销。</>
              ) : '目标课程已不存在，请刷新列表。'}
            </Dialog.Description>
            <div className="mb-4 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-sm text-[#B25E09]">
              如只是结束课程，建议先导出作业提交回执和附件，再执行删除。当前页面按需加载作业但未加载提交列表，因此不显示未经加载的提交数量。
            </div>
            {deleteError && <div role="alert" className="flat-notice-enter mb-4 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">{deleteError}</div>}
            <div className="flex gap-3">
              <Dialog.Close disabled={deleting} className="flat-btn-secondary flex-1 px-4">取消</Dialog.Close>
              <button
                type="button"
                onClick={handleDelete}
                disabled={deleting || !deleteTarget}
                className="min-h-11 flex-1 rounded-md bg-[#F54A45] px-4 py-2 text-sm text-white hover:bg-[#C92A2A] disabled:cursor-not-allowed disabled:opacity-60"
              >
                {deleting ? '正在删除…' : '确认删除课程'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <ExportJobsDialog
        open={!!exportScope}
        onOpenChange={open => { if (!open) setExportScope(null); }}
        scopeType="course"
        scopeId={exportScope?.id || ''}
        scopeName={exportScope?.name || ''}
      />
    </div>
  );
}
