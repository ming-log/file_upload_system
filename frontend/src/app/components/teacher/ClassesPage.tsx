import { useState } from 'react';
import {
  AlertCircle, ChevronRight, Edit2, GraduationCap, Plus, Trash2, Upload, User, Users, X,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import { motion } from 'motion/react';
import { useApp } from '../../context';
import type { Class } from '../../types';
import { EASE_OUT, SPRING_SNAPPY } from '../ui/motion-primitives';

interface FormData {
  school: string;
  grade: string;
  major: string;
  logo?: string;
}

const emptyForm: FormData = { school: '', grade: '', major: '', logo: undefined };

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export function ClassesPage() {
  const {
    currentUser, classSummaries,
    addClass, updateClass, deleteClass, navigate,
  } = useApp();
  const isAdmin = currentUser?.role === 'admin';
  const myClasses = isAdmin
    ? classSummaries
    : classSummaries.filter(clazz => clazz.teacherId === currentUser?.id);

  const [editOpen, setEditOpen] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
  const [form, setForm] = useState<FormData>(emptyForm);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [formError, setFormError] = useState('');
  const [deleteError, setDeleteError] = useState('');
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [search, setSearch] = useState('');
  const [gradeFilter, setGradeFilter] = useState('');

  const gradeOptions = Array.from(new Set(myClasses.map(clazz => clazz.grade))).sort();
  const filtered = myClasses.filter(clazz => {
    const query = search.trim().toLowerCase();
    const creator = isAdmin ? (clazz.teacherName || '') : '';
    const text = `${clazz.school} ${clazz.grade} ${clazz.major} ${creator}`.toLowerCase();
    return (!query || text.includes(query)) && (!gradeFilter || clazz.grade === gradeFilter);
  });

  const deleteTarget = deleteConfirm ? myClasses.find(clazz => clazz.id === deleteConfirm) : undefined;
  const studentTotal = myClasses.reduce((total, clazz) => total + clazz.studentCount, 0);
  const courseTotal = myClasses.reduce((total, clazz) => total + clazz.courseCount, 0);

  const openAdd = () => {
    setForm({ ...emptyForm });
    setEditingId(null);
    setFormError('');
    setEditOpen(true);
  };

  const openEdit = (clazz: Class) => {
    setForm({ school: clazz.school, grade: clazz.grade, major: clazz.major, logo: clazz.logo });
    setEditingId(clazz.id);
    setFormError('');
    setEditOpen(true);
  };

  const handleLogoUpload = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    if (!file.type.startsWith('image/')) {
      setFormError('请选择图片文件');
      event.target.value = '';
      return;
    }
    if (file.size > 2 * 1024 * 1024) {
      setFormError('图片大小不能超过 2 MB');
      event.target.value = '';
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setForm(current => ({ ...current, logo: reader.result as string }));
      setFormError('');
    };
    reader.onerror = () => setFormError('图片读取失败，请重新选择');
    reader.readAsDataURL(file);
    event.target.value = '';
  };

  const handleSave = async () => {
    if (saving) return;
    const school = form.school.trim();
    const grade = form.grade.trim();
    const major = form.major.trim();
    if (!school) { setFormError('请输入学校名称'); return; }
    if (!grade) { setFormError('请输入年级'); return; }
    if (!major) { setFormError('请输入专业'); return; }

    setSaving(true);
    setFormError('');
    try {
      if (editingId) {
        const existing = myClasses.find(clazz => clazz.id === editingId);
        if (!existing) throw new Error('班级不存在，请刷新列表后重试');
        await updateClass({ ...existing, ...form, school, grade, major });
      } else {
        await addClass({ school, grade, major, logo: form.logo });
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
      await deleteClass(deleteTarget.id);
      setDeleteConfirm(null);
    } catch (error) {
      setDeleteError(errorMessage(error, '删除失败，班级未被删除'));
    } finally {
      setDeleting(false);
    }
  };

  const className = (clazz: Class) => `${clazz.school} ${clazz.grade} ${clazz.major}`;

  return (
    <div className="mx-auto max-w-6xl p-4 sm:p-6">
      <div className="mb-6 flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-[#1F2329]">班级管理</h1>
          <p className="mt-1 text-sm text-[#646A73]">管理您的班级及学生</p>
        </div>
        <button
          type="button"
          onClick={openAdd}
          className="flat-btn-primary gap-1.5 px-3"
        >
          <Plus className="h-4 w-4" />新建班级
        </button>
      </div>

      <div className="mb-5 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-[#646A73]" aria-label="班级统计">
        <span><strong className="font-medium tabular-nums text-[#1F2329]">{myClasses.length}</strong> 个班级</span>
        <span className="text-[#DEE0E3]" aria-hidden="true">·</span>
        <span><strong className="font-medium tabular-nums text-[#1F2329]">{studentTotal}</strong> 名学生</span>
        <span className="text-[#DEE0E3]" aria-hidden="true">·</span>
        <span><strong className="font-medium tabular-nums text-[#1F2329]">{courseTotal}</strong> 门课程</span>
      </div>

      {myClasses.length > 0 && (
        <div className="mb-4 flex flex-col gap-3 sm:flex-row">
          <div className="flex-1">
            <label htmlFor="class-search" className="sr-only">搜索班级</label>
            <input
              id="class-search"
              type="search"
              value={search}
              onChange={event => setSearch(event.target.value)}
              placeholder={isAdmin ? '搜索学校、年级、专业或创建人...' : '搜索学校、年级或专业...'}
              className="flat-input"
            />
          </div>
          <div>
            <label htmlFor="class-grade-filter" className="sr-only">按年级筛选</label>
            <select
              id="class-grade-filter"
              value={gradeFilter}
              onChange={event => setGradeFilter(event.target.value)}
              className="flat-select sm:w-40"
            >
              <option value="">全部年级</option>
              {gradeOptions.map(grade => <option key={grade} value={grade}>{grade}</option>)}
            </select>
          </div>
        </div>
      )}

      {myClasses.length === 0 ? (
        <div className="rounded-lg border border-dashed border-[#DEE0E3] bg-white p-10 text-center sm:p-16">
          <GraduationCap className="mx-auto mb-3 h-12 w-12 text-[#8F959E]" />
          <p className="mb-4 text-[#646A73]">还没有班级，先创建班级，再导入学生名单和创建课程。</p>
          <button type="button" onClick={openAdd} className="flat-btn-primary px-4">
            新建第一个班级
          </button>
        </div>
      ) : filtered.length === 0 ? (
        <div className="rounded-lg border border-dashed border-[#DEE0E3] bg-white p-10 text-center text-[#646A73]">
          没有匹配的班级，请调整搜索或筛选条件。
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {filtered.map((clazz, index) => {
            return (
              <motion.article
                key={clazz.id}
                initial={{ opacity: 0, y: 7 }}
                animate={{ opacity: 1, y: 0 }}
                whileHover={{ y: -2, transition: SPRING_SNAPPY }}
                whileTap={{ scale: 0.995, transition: SPRING_SNAPPY }}
                transition={{ duration: 0.2, ease: EASE_OUT, delay: Math.min(index * 0.035, 0.21) }}
                className="flat-card-interactive group overflow-hidden rounded-lg border border-[#DEE0E3] bg-white"
              >
                <div className="p-5">
                  <div className="mb-3 flex items-start justify-between gap-3">
                    <div className="flex h-10 w-10 items-center justify-center overflow-hidden rounded-lg border border-[#EFF0F1] bg-[#F5F6F7]">
                      {clazz.logo ? (
                        <img src={clazz.logo} alt={`${className(clazz)}班徽`} className="h-full w-full object-cover" />
                      ) : (
                        <GraduationCap className="h-5 w-5 text-[#3370FF]" />
                      )}
                    </div>
                    <div className="flex gap-1">
                      <button
                        type="button"
                        onClick={() => openEdit(clazz)}
                        aria-label={`编辑班级 ${className(clazz)}`}
                        title={`编辑班级 ${className(clazz)}`}
                        className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-colors hover:bg-[#E8F0FF] hover:text-[#3370FF] active:scale-95"
                      >
                        <Edit2 className="h-4 w-4" />
                      </button>
                      <button
                        type="button"
                        onClick={() => { setDeleteConfirm(clazz.id); setDeleteError(''); }}
                        aria-label={`删除班级 ${className(clazz)}`}
                        title={`删除班级 ${className(clazz)}`}
                        className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-colors hover:bg-[#FFF2F1] hover:text-[#C92A2A] active:scale-95"
                      >
                        <Trash2 className="h-4 w-4" />
                      </button>
                    </div>
                  </div>
                  <h2 className="text-base font-semibold text-[#1F2329]">{clazz.grade} {clazz.major}</h2>
                  <p className="mb-3 mt-1 break-words text-sm text-[#646A73]">{clazz.school}</p>
                  <div className="flex flex-wrap gap-x-4 gap-y-1.5 text-sm text-[#646A73]">
                    <span className="flex items-center gap-1"><Users className="h-3.5 w-3.5" />{clazz.studentCount} 名学生</span>
                    <span>{clazz.courseCount} 门课程</span>
                    {isAdmin && (
                      <span className="flex items-center gap-1 text-[#8F959E]">
                        <User className="h-3.5 w-3.5" aria-hidden="true" />
                        {clazz.teacherName || '未知'}
                      </span>
                    )}
                  </div>
                </div>
                <div className="grid grid-cols-2 divide-x divide-[#EFF0F1] border-t border-[#EFF0F1]">
                  <button
                    type="button"
                    onClick={() => navigate('class-detail', { classId: clazz.id })}
                    className="flex min-h-11 items-center justify-center gap-1 px-3 py-2 text-sm text-[#3370FF] hover:bg-[#E8F0FF]"
                  >
                    管理学生 <ChevronRight className="h-4 w-4 transition-transform duration-150 group-hover:translate-x-0.5" />
                  </button>
                  <button
                    type="button"
                    onClick={() => navigate('courses', { classId: clazz.id })}
                    className="flex min-h-11 items-center justify-center gap-1 px-3 py-2 text-sm text-[#3370FF] hover:bg-[#E8F0FF]"
                  >
                    新建课程 <ChevronRight className="h-4 w-4 transition-transform duration-150 group-hover:translate-x-0.5" />
                  </button>
                </div>
              </motion.article>
            );
          })}
        </div>
      )}

      <Dialog.Root open={editOpen} onOpenChange={open => { if (!saving) setEditOpen(open); }}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 max-h-[90vh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto p-5 sm:p-6">
            <div className="mb-5 flex items-center justify-between">
              <Dialog.Title className="text-lg font-semibold text-[#1F2329]">{editingId ? '编辑班级' : '新建班级'}</Dialog.Title>
              <Dialog.Close aria-label="关闭班级表单" className="flex h-10 w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]">
                <X className="h-5 w-5" />
              </Dialog.Close>
            </div>
            <Dialog.Description className="sr-only">填写班级的学校、年级和专业信息。</Dialog.Description>
            <div className="space-y-4">
              {([
                { key: 'school' as const, label: '学校', placeholder: '例：清华大学' },
                { key: 'grade' as const, label: '年级', placeholder: '例：2022级' },
                { key: 'major' as const, label: '专业', placeholder: '例：软件工程' },
              ]).map(field => (
                <div key={field.key}>
                  <label htmlFor={`class-form-${field.key}`} className="mb-1 block text-sm font-medium text-[#1F2329]">{field.label} *</label>
                  <input
                    id={`class-form-${field.key}`}
                    type="text"
                    value={form[field.key]}
                    onChange={event => setForm(current => ({ ...current, [field.key]: event.target.value }))}
                    placeholder={field.placeholder}
                    disabled={saving}
                    className="flat-input"
                  />
                </div>
              ))}
              <div>
                <span className="mb-1 block text-sm font-medium text-[#1F2329]">班级 LOGO（可选）</span>
                <div className="flex items-center gap-3">
                  <div className="flex h-16 w-16 flex-shrink-0 items-center justify-center overflow-hidden rounded-lg border border-[#DEE0E3] bg-[#F5F6F7]">
                    {form.logo ? (
                      <img src={form.logo} alt="班级 LOGO 预览" className="h-full w-full object-cover" />
                    ) : (
                      <GraduationCap className="h-6 w-6 text-[#8F959E]" />
                    )}
                  </div>
                  <div className="min-w-0 flex-1">
                    <label className="flat-btn-secondary cursor-pointer gap-2 px-3">
                      <Upload className="h-4 w-4" />
                      {form.logo ? '更换图片' : '上传图片'}
                      <input type="file" accept="image/*" onChange={handleLogoUpload} disabled={saving} className="sr-only" />
                    </label>
                    {form.logo && (
                      <button type="button" onClick={() => setForm(current => ({ ...current, logo: undefined }))} className="mt-1 min-h-9 text-xs text-[#C92A2A] hover:underline">
                        移除图片
                      </button>
                    )}
                    <p className="mt-1 text-xs text-[#8F959E]">支持 JPG、PNG，不超过 2 MB</p>
                  </div>
                </div>
              </div>
              {formError && (
                <div role="alert" className="flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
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
                {saving ? '正在保存…' : editingId ? '保存修改' : '创建班级'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <Dialog.Root open={!!deleteConfirm} onOpenChange={open => { if (!open && !deleting) { setDeleteConfirm(null); setDeleteError(''); } }}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 p-5 sm:p-6">
            <Dialog.Title className="mb-2 text-lg font-semibold text-[#1F2329]">删除班级</Dialog.Title>
            <Dialog.Description className="mb-4 text-sm leading-6 text-[#646A73]">
              {deleteTarget ? (
                <>将删除“{className(deleteTarget)}”，并影响 {deleteTarget.studentCount} 名学生、{deleteTarget.courseCount} 门课程、{deleteTarget.assignmentCount} 项作业和 {deleteTarget.submissionCount} 条提交记录。此操作不可撤销。</>
              ) : '目标班级已不存在，请刷新列表。'}
            </Dialog.Description>
            <div className="mb-4 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-sm text-[#B25E09]">
              以上数量来自服务端班级摘要。如只是结束本学期教学，建议先导出学生、作业和提交记录，再执行删除。正式作业归档不会随班级删除级联清除，需由管理员在“归档管理”中单独确认彻底删除。
            </div>
            {deleteError && <div role="alert" className="mb-4 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">{deleteError}</div>}
            <div className="flex gap-3">
              <Dialog.Close disabled={deleting} className="flat-btn-secondary flex-1 px-4">取消</Dialog.Close>
              <button
                type="button"
                onClick={handleDelete}
                disabled={deleting || !deleteTarget}
                className="min-h-11 flex-1 rounded-md bg-[#F54A45] px-4 py-2 text-sm text-white hover:bg-[#C92A2A] disabled:cursor-not-allowed disabled:opacity-60"
              >
                {deleting ? '正在删除…' : '确认删除班级'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </div>
  );
}
