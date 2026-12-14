import { useState } from 'react';
import {
  AlertCircle, Check, Edit2, KeyRound, Plus, Trash2, Upload, UserPlus, Users, X,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import { useApp } from '../../context';
import { usersApi, type BatchResult } from '../../api';
import { formatDate } from '../../datetime';
import { PasswordInput } from '../ui/PasswordInput';
import { ResetPasswordDialog } from '../ResetPasswordDialog';
import type { User } from '../../types';
import {
  createUserCorrectionDrafts,
  mapUserBatchFailures,
  parseUserImport,
  resolveUserCorrectionDrafts,
  rowsForUserRetry,
  successfulUserAccounts,
  toUserBatchInputs,
  validateUserImportRows,
  type ImportIssue,
  type MappedImportFailure,
  type UserCorrectionDraft,
  type UserImportRow,
} from './userBatchImport';

const ROLES = [
  { value: 'admin', label: '管理员', color: 'bg-[#3370FF]' },
  { value: 'teacher', label: '教师', color: 'bg-[#34C724]' },
] as const;

function RoleBadge({ role }: { role: string }) {
  const r = ROLES.find(item => item.value === role);
  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-[#646A73]">
      <span className={`flat-status-dot ${r?.color || 'bg-[#8F959E]'}`} aria-hidden="true" />
      {r?.label || role}
    </span>
  );
}

interface UserFormData {
  role: 'admin' | 'teacher';
  account: string;
  name: string;
  email: string;
  password: string;
}

const emptyForm: UserFormData = {
  role: 'teacher',
  account: '',
  name: '',
  email: '',
  password: '',
};

type BulkStage = 'input' | 'preview' | 'result' | 'correction' | 'correction-preview';

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export function UsersPage() {
  const { currentUser, users, addUser, updateUser, deleteUser, bulkAddUsers } = useApp();
  const [editOpen, setEditOpen] = useState(false);
  const [bulkOpen, setBulkOpen] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
  const [resetTarget, setResetTarget] = useState<User | null>(null);
  const [form, setForm] = useState<UserFormData>(emptyForm);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [bulkText, setBulkText] = useState('');
  const [bulkError, setBulkError] = useState('');
  const [formError, setFormError] = useState('');
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState('');
  const [search, setSearch] = useState('');
  const [roleFilter, setRoleFilter] = useState('');
  const [bulkStage, setBulkStage] = useState<BulkStage>('input');
  const [bulkRows, setBulkRows] = useState<UserImportRow[]>([]);
  const [bulkIssues, setBulkIssues] = useState<ImportIssue[]>([]);
  const [bulkSentRows, setBulkSentRows] = useState<UserImportRow[]>([]);
  const [bulkFailures, setBulkFailures] = useState<MappedImportFailure[]>([]);
  const [bulkCorrectionRows, setBulkCorrectionRows] = useState<UserCorrectionDraft[]>([]);
  const [bulkResult, setBulkResult] = useState<BatchResult | null>(null);
  const [bulkBusy, setBulkBusy] = useState(false);

  const filtered = users.filter(u => {
    const q = search.trim().toLowerCase();
    const matchSearch = !q
      || u.account.toLowerCase().includes(q)
      || u.name.toLowerCase().includes(q)
      || (u.email || '').toLowerCase().includes(q);
    const matchRole = !roleFilter || u.role === roleFilter;
    return matchSearch && matchRole;
  });

  const deleteTarget = deleteConfirm ? users.find(user => user.id === deleteConfirm) : undefined;
  const adminCount = users.filter(user => user.role === 'admin').length;
  const isLastAdmin = deleteTarget?.role === 'admin' && adminCount <= 1;

  const resetBulk = () => {
    setBulkText('');
    setBulkError('');
    setBulkStage('input');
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

  const openEdit = (user: User) => {
    // Read models no longer contain passwords. Leaving this empty preserves the existing password.
    setForm({
      role: user.role,
      account: user.account,
      name: user.name,
      email: user.email || '',
      password: '',
    });
    setEditingId(user.id);
    setFormError('');
    setEditOpen(true);
  };

  const handleSave = async () => {
    if (saving) return;
    const account = form.account.trim();
    const name = form.name.trim();
    const email = form.email.trim();

    if (!account) { setFormError('账号不能为空'); return; }
    if (!name) { setFormError('姓名不能为空'); return; }
    if (!email) { setFormError('邮箱不能为空'); return; }
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) { setFormError('邮箱格式不正确'); return; }
    if (!editingId && form.password.trim().length < 6) {
      setFormError('请为这个新用户填写至少 6 位的独立初始密码');
      return;
    }
    if (editingId && form.password && form.password.trim().length < 6) {
      setFormError('新密码至少需要 6 位；留空则保留原密码');
      return;
    }

    const duplicate = users.find(user => user.account === account && user.id !== editingId);
    if (duplicate) { setFormError('该账号已存在'); return; }

    setSaving(true);
    setFormError('');
    try {
      if (editingId) {
        const existing = users.find(user => user.id === editingId);
        if (!existing) throw new Error('用户不存在，请刷新列表后重试');
        await updateUser({
          ...existing,
          ...form,
          account,
          name,
          email,
          password: form.password.trim(),
        });
      } else {
        await addUser({
          role: form.role,
          account,
          name,
          email,
          password: form.password.trim(),
        });
      }
      setForm(current => ({ ...current, password: '' }));
      setEditOpen(false);
    } catch (error) {
      setFormError(errorMessage(error, '保存失败，请检查网络后重试'));
    } finally {
      setSaving(false);
    }
  };

  const handlePreviewBulk = () => {
    const preview = parseUserImport(bulkText, users.map(user => user.account));
    setBulkRows(preview.rows);
    setBulkIssues(preview.issues);
    setBulkResult(null);
    setBulkFailures([]);
    setBulkError('');
    setBulkStage('preview');
  };

  const runBulkImport = async (rows: UserImportRow[]) => {
    if (!rows.length || bulkBusy) return;
    setBulkBusy(true);
    setBulkError('');
    try {
      const result = await bulkAddUsers(toUserBatchInputs(rows));
      if (!result || typeof result.success_count !== 'number' || !Array.isArray(result.failures)) {
        throw new Error('服务器未返回可确认的批量导入结果，请刷新列表核对后重试');
      }
      setBulkSentRows(rows);
      setBulkFailures(mapUserBatchFailures(result, rows));
      setBulkResult(result);
      setBulkStage('result');
    } catch (error) {
      setBulkError(errorMessage(error, '批量创建失败，输入内容已保留，请重试'));
    } finally {
      setBulkBusy(false);
    }
  };

  const beginFailureCorrection = () => {
    const rows = rowsForUserRetry(bulkSentRows, bulkFailures);
    if (!rows.length) {
      setBulkError('未能确定失败行，请关闭弹窗后重新导入');
      return;
    }
    setBulkCorrectionRows(createUserCorrectionDrafts(rows));
    setBulkIssues([]);
    setBulkError('');
    setBulkStage('correction');
  };

  const validateFailureCorrection = () => {
    const effectiveRows = resolveUserCorrectionDrafts(bulkCorrectionRows);
    const committedAccounts = successfulUserAccounts(bulkSentRows, bulkFailures);
    const preview = validateUserImportRows(
      effectiveRows,
      [...users.map(user => user.account), ...committedAccounts],
    );
    setBulkRows(preview.rows);
    setBulkIssues(preview.issues);
    setBulkError('');
    setBulkStage('correction-preview');
  };

  const updateCorrectionRow = (
    lineNumber: number,
    field: keyof Omit<UserCorrectionDraft, 'lineNumber' | 'originalPassword'>,
    value: string,
  ) => {
    setBulkCorrectionRows(current => current.map(row =>
      row.lineNumber === lineNumber ? { ...row, [field]: value } : row,
    ));
  };

  const handleDelete = async () => {
    if (!deleteTarget || deleting || isLastAdmin) return;
    setDeleting(true);
    setDeleteError('');
    try {
      await deleteUser(deleteTarget.id);
      setDeleteConfirm(null);
    } catch (error) {
      setDeleteError(errorMessage(error, '删除失败，用户未被删除'));
    } finally {
      setDeleting(false);
    }
  };

  const teacherCount = users.filter(user => user.role === 'teacher').length;

  return (
    <div className="mx-auto max-w-6xl p-4 sm:p-6">
      <div className="mb-6 flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-[#1F2329]">用户管理</h1>
          <p className="mt-1 text-sm text-[#646A73]">管理系统中的管理员和教师账号</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => { resetBulk(); setBulkOpen(true); }}
            className="flat-btn-secondary gap-1.5 px-3"
          >
            <Upload className="h-4 w-4" />批量创建
          </button>
          <button
            type="button"
            onClick={openAdd}
            className="flat-btn-primary gap-1.5 px-3"
          >
            <Plus className="h-4 w-4" />新增用户
          </button>
        </div>
      </div>

      <div className="mb-5 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-[#646A73]" aria-label="用户统计">
        <span>全部用户 <strong className="font-medium tabular-nums text-[#1F2329]">{users.length}</strong></span>
        <span className="text-[#DEE0E3]" aria-hidden="true">·</span>
        <span>管理员 <strong className="font-medium tabular-nums text-[#1F2329]">{adminCount}</strong></span>
        <span className="text-[#DEE0E3]" aria-hidden="true">·</span>
        <span>教师 <strong className="font-medium tabular-nums text-[#1F2329]">{teacherCount}</strong></span>
      </div>

      <div className="mb-4 flex flex-col gap-3 sm:flex-row">
        <div className="flex-1">
          <label htmlFor="user-search" className="sr-only">搜索用户</label>
          <input
            id="user-search"
            type="search"
            placeholder="搜索账号、姓名或邮箱..."
            value={search}
            onChange={event => setSearch(event.target.value)}
            className="flat-input"
          />
        </div>
        <div>
          <label htmlFor="user-role-filter" className="sr-only">按角色筛选</label>
          <select
            id="user-role-filter"
            value={roleFilter}
            onChange={event => setRoleFilter(event.target.value)}
            className="flat-select sm:w-40"
          >
            <option value="">全部角色</option>
            <option value="admin">管理员</option>
            <option value="teacher">教师</option>
          </select>
        </div>
      </div>

      <div className="overflow-hidden rounded-lg border border-[#DEE0E3] bg-white">
        <div className="hidden overflow-x-auto md:block">
          <table className="flat-table w-full">
            <thead>
              <tr className="border-b border-[#EFF0F1] bg-[#FAFBFC]">
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">账号</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">姓名</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">角色</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">邮箱</th>
                <th className="px-4 py-3 text-left text-xs font-medium tracking-wide text-[#8F959E]">创建时间</th>
                <th className="px-4 py-3 text-right text-xs font-medium tracking-wide text-[#8F959E]">操作</th>
              </tr>
            </thead>
            <tbody>
              {filtered.length === 0 ? (
                <tr><td colSpan={6} className="py-12 text-center text-[#8F959E]">没有匹配的用户</td></tr>
              ) : filtered.map(user => (
                <tr key={user.id} className="border-b border-[#EFF0F1] transition-colors hover:bg-[#F2F3F5]">
                  <td className="px-4 py-3 font-mono text-sm tabular-nums text-[#1F2329]">{user.account}</td>
                  <td className="px-4 py-3 text-sm text-[#1F2329]">{user.name}</td>
                  <td className="px-4 py-3"><RoleBadge role={user.role} /></td>
                  <td className="px-4 py-3 text-sm text-[#646A73]">{user.email || '—'}</td>
                  <td className="px-4 py-3 text-sm text-[#646A73]">{formatDate(user.createdAt)}</td>
                  <td className="px-4 py-3">
                    <div className="flex items-center justify-end gap-1">
                      <button
                        type="button"
                        onClick={() => setResetTarget(user)}
                        aria-label={`重置用户 ${user.account} 的密码`}
                        title={`重置用户 ${user.account} 的密码`}
                        className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-[color,background-color,transform] hover:bg-[#FFF7ED] hover:text-[#B25E09] active:scale-95"
                      >
                        <KeyRound className="h-4 w-4" />
                      </button>
                      <button
                        type="button"
                        onClick={() => openEdit(user)}
                        aria-label={`编辑用户 ${user.account}`}
                        title={`编辑用户 ${user.account}`}
                        className="flex h-10 w-10 items-center justify-center rounded-md text-[#8F959E] transition-[color,background-color,transform] hover:bg-[#E8F0FF] hover:text-[#3370FF] active:scale-95"
                      >
                        <Edit2 className="h-4 w-4" />
                      </button>
                      <button
                        type="button"
                        onClick={() => { setDeleteConfirm(user.id); setDeleteError(''); }}
                        aria-label={`删除用户 ${user.account}`}
                        title={`删除用户 ${user.account}`}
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
            <p className="py-12 text-center text-sm text-[#8F959E]">没有匹配的用户</p>
          ) : filtered.map(user => (
            <article key={user.id} className="p-4">
              <div className="mb-2 flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <p className="break-all font-mono text-sm font-medium tabular-nums text-[#1F2329]">{user.account}</p>
                  <p className="mt-1 text-sm text-[#1F2329]">{user.name}</p>
                </div>
                <RoleBadge role={user.role} />
              </div>
              <p className="break-all text-sm text-[#646A73]">{user.email || '未填写邮箱'}</p>
              <p className="mt-1 text-xs text-[#8F959E]">创建于 {formatDate(user.createdAt)}</p>
              <div className="mt-3 flex flex-wrap justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setResetTarget(user)}
                  aria-label={`重置用户 ${user.account} 的密码`}
                  className="flat-btn-secondary gap-1.5 px-3"
                >
                  <KeyRound className="h-4 w-4" />重置密码
                </button>
                <button
                  type="button"
                  onClick={() => openEdit(user)}
                  aria-label={`编辑用户 ${user.account}`}
                  className="flat-btn-secondary gap-1.5 px-3"
                >
                  <Edit2 className="h-4 w-4" />编辑
                </button>
                <button
                  type="button"
                  onClick={() => { setDeleteConfirm(user.id); setDeleteError(''); }}
                  aria-label={`删除用户 ${user.account}`}
                  className="flat-btn-danger gap-1.5 px-3"
                >
                  <Trash2 className="h-4 w-4" />删除
                </button>
              </div>
            </article>
          ))}
        </div>
        <div className="border-t border-[#EFF0F1] bg-[#FAFBFC] px-4 py-2.5 text-xs text-[#8F959E]">
          当前筛选共 {filtered.length} 条记录
        </div>
      </div>

      <Dialog.Root open={editOpen} onOpenChange={handleEditOpenChange}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 max-h-[90vh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto p-5 sm:p-6">
            <div className="mb-5 flex items-center justify-between">
              <Dialog.Title className="flex items-center gap-2 text-lg font-semibold text-[#1F2329]">
                <UserPlus className="h-5 w-5 text-[#3370FF]" />
                {editingId ? '编辑用户' : '新增用户'}
              </Dialog.Title>
              <Dialog.Close aria-label="关闭用户表单" className="flex h-10 w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]">
                <X className="h-5 w-5" />
              </Dialog.Close>
            </div>
            <Dialog.Description className="sr-only">
              填写用户基本信息。新用户必须设置独立初始密码，编辑时留空密码表示不修改。
            </Dialog.Description>
            <div className="space-y-4">
              <div>
                <label htmlFor="user-form-role" className="mb-1 block text-sm font-medium text-[#1F2329]">角色 *</label>
                <select
                  id="user-form-role"
                  value={form.role}
                  onChange={event => setForm(current => ({ ...current, role: event.target.value as 'admin' | 'teacher' }))}
                  disabled={saving}
                  className="flat-select"
                >
                  <option value="teacher">教师</option>
                  <option value="admin">管理员</option>
                </select>
              </div>
              <div>
                <label htmlFor="user-form-account" className="mb-1 block text-sm font-medium text-[#1F2329]">账号 *</label>
                <input
                  id="user-form-account"
                  type="text"
                  value={form.account}
                  onChange={event => setForm(current => ({ ...current, account: event.target.value }))}
                  placeholder="登录账号"
                  disabled={saving}
                  className="flat-input"
                />
              </div>
              <div>
                <label htmlFor="user-form-name" className="mb-1 block text-sm font-medium text-[#1F2329]">姓名 *</label>
                <input
                  id="user-form-name"
                  type="text"
                  value={form.name}
                  onChange={event => setForm(current => ({ ...current, name: event.target.value }))}
                  placeholder="真实姓名"
                  disabled={saving}
                  className="flat-input"
                />
              </div>
              <div>
                <label htmlFor="user-form-email" className="mb-1 block text-sm font-medium text-[#1F2329]">邮箱 *</label>
                <input
                  id="user-form-email"
                  type="email"
                  value={form.email}
                  onChange={event => setForm(current => ({ ...current, email: event.target.value }))}
                  placeholder="电子邮箱"
                  disabled={saving}
                  className="flat-input"
                />
              </div>
              <label className="block text-sm text-[#646A73]">
                <span className="mb-1 block">{editingId ? '新密码（可选）' : '独立初始密码 *'}</span>
                <PasswordInput
                  value={form.password}
                  onChange={value => setForm(current => ({ ...current, password: value }))}
                  placeholder={editingId ? '留空则不修改密码' : '至少 6 位，例如 Edu@2026'}
                  autoComplete="new-password"
                  disabled={saving}
                  withIcon={false}
                />
              </label>
              <p className="text-xs text-[#8F959E]">
                {editingId ? '留空会保留现有密码；读取接口不会回填或展示密码。' : '每位用户必须设置自己的初始密码，不能使用统一默认口令。'}
              </p>
              {formError && (
                <div role="alert" className="flat-notice-enter flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                  <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />{formError}
                </div>
              )}
            </div>
            <div className="mt-6 flex gap-3">
              <Dialog.Close disabled={saving} className="flat-btn-secondary flex-1 px-4">
                取消
              </Dialog.Close>
              <button
                type="button"
                onClick={handleSave}
                disabled={saving}
                className="flat-btn-primary flex-1 px-4"
              >
                {saving ? '正在保存…' : editingId ? '保存修改' : '创建用户'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <Dialog.Root
        open={bulkOpen}
        onOpenChange={open => {
          if (bulkBusy) return;
          setBulkOpen(open);
          if (!open) resetBulk();
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
          <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 max-h-[92vh] w-[calc(100%-2rem)] max-w-2xl -translate-x-1/2 -translate-y-1/2 overflow-y-auto p-5 sm:p-6">
            <div className="mb-4 flex items-center justify-between">
              <Dialog.Title className="flex items-center gap-2 text-lg font-semibold text-[#1F2329]">
                <Upload className="h-5 w-5 text-[#3370FF]" />批量创建用户
              </Dialog.Title>
              <Dialog.Close aria-label="关闭批量创建" disabled={bulkBusy} className="flex h-10 w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5]">
                <X className="h-5 w-5" />
              </Dialog.Close>
            </div>
            <Dialog.Description className="mb-3 text-sm text-[#646A73]">
              先解析预览，再确认创建。账号重复或格式错误的行不会被悄悄计入成功数。
            </Dialog.Description>

            {bulkStage === 'input' && (
              <>
                <div className="mb-3 rounded-md border border-[#EFF0F1] bg-[#FAFBFC] p-3 text-xs leading-6 text-[#646A73]">
                  每行格式：<span className="font-mono">角色,账号,姓名,邮箱,初始密码</span><br />
                  角色填写“教师”或“管理员”；每条记录必须填写至少 6 位的独立密码。<br />
                  示例：<span className="font-mono break-all">教师,teacher002,李老师,li@school.edu,Edu@2026</span>
                </div>
                <label htmlFor="bulk-user-input" className="mb-1 block text-sm font-medium text-[#1F2329]">待创建记录</label>
                <textarea
                  id="bulk-user-input"
                  value={bulkText}
                  onChange={event => { setBulkText(event.target.value); setBulkError(''); }}
                  placeholder="每行一条记录..."
                  rows={9}
                  className="flat-textarea font-mono"
                />
                {bulkError && (
                  <div role="alert" className="flat-notice-enter mt-3 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                    <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />{bulkError}
                  </div>
                )}
                <div className="mt-5 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
                  <Dialog.Close disabled={bulkBusy} className="flat-btn-secondary px-4">取消</Dialog.Close>
                  <button
                    type="button"
                    onClick={handlePreviewBulk}
                    disabled={!bulkText.trim()}
                    className="flat-btn-primary px-4"
                  >
                    解析并预览
                  </button>
                </div>
              </>
            )}

            {(bulkStage === 'preview' || bulkStage === 'correction-preview') && (
              <>
                <div className="mb-3 rounded-md border border-[#E8F0FF] bg-[#F5F8FF] px-3 py-2 text-sm text-[#245BDB]">
                  {bulkStage === 'correction-preview' ? '失败行已重新校验：' : '将创建 '}
                  {bulkStage === 'correction-preview' ? `可重试 ${bulkRows.length} 条失败记录` : `${bulkRows.length} 条记录`}；本地检查发现 {bulkIssues.length} 个问题。
                </div>
                {bulkIssues.length > 0 && (
                  <div role="alert" className="flat-notice-enter mb-3 max-h-36 overflow-y-auto rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">
                    {bulkIssues.map(issue => (
                      <p key={`${issue.lineNumber}-${issue.message}`}>第 {issue.lineNumber} 行：{issue.message}</p>
                    ))}
                  </div>
                )}
                <div className="max-h-64 overflow-auto rounded-md border border-[#EFF0F1]">
                  <table className="flat-table min-w-[620px]">
                    <thead className="sticky top-0 bg-[#FAFBFC] text-left text-xs text-[#8F959E]">
                      <tr>
                        <th className="px-3 py-2">原行号</th>
                        <th className="px-3 py-2">角色</th>
                        <th className="px-3 py-2">账号</th>
                        <th className="px-3 py-2">姓名</th>
                        <th className="px-3 py-2">邮箱</th>
                      </tr>
                    </thead>
                    <tbody>
                      {bulkRows.map(row => (
                        <tr key={`${row.lineNumber}-${row.account}`} className="border-t border-[#EFF0F1]">
                          <td className="px-3 py-2 text-[#646A73]">{row.lineNumber}</td>
                          <td className="px-3 py-2"><RoleBadge role={row.role} /></td>
                          <td className="px-3 py-2 font-mono tabular-nums text-[#1F2329]">{row.account}</td>
                          <td className="px-3 py-2 text-[#1F2329]">{row.name}</td>
                          <td className="px-3 py-2 text-[#646A73]">{row.email}</td>
                        </tr>
                      ))}
                      {bulkRows.length === 0 && (
                        <tr><td colSpan={5} className="px-3 py-8 text-center text-[#8F959E]">没有可提交的记录</td></tr>
                      )}
                    </tbody>
                  </table>
                </div>
                <p className="mt-2 text-xs text-[#8F959E]">密码仅用于本次创建，不会在预览、结果或读取接口中显示。</p>
                {bulkError && (
                  <div role="alert" className="flat-notice-enter mt-3 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                    <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />{bulkError}
                  </div>
                )}
                <div className="mt-5 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
                  <button
                    type="button"
                    onClick={() => setBulkStage(bulkStage === 'correction-preview' ? 'correction' : 'input')}
                    disabled={bulkBusy}
                    className="flat-btn-secondary px-4"
                  >
                    {bulkStage === 'correction-preview' ? '返回修正失败行' : '返回修改'}
                  </button>
                  <button
                    type="button"
                    onClick={() => runBulkImport(bulkRows)}
                    disabled={bulkBusy || bulkRows.length === 0 || bulkIssues.length > 0}
                    className="flat-btn-primary px-4"
                  >
                    {bulkBusy ? '正在创建…' : `确认创建 ${bulkRows.length} 条`}
                  </button>
                </div>
              </>
            )}

            {bulkStage === 'correction' && (
              <>
                <div className="mb-3 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-sm text-[#B25E09]">
                  仅修正并重试上次失败的 {bulkCorrectionRows.length} 条记录，已成功记录不会再次提交；原行号保持不变。
                </div>
                <div className="mb-3 max-h-24 overflow-y-auto rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">
                  {bulkFailures.map((failure, index) => (
                    <p key={`${failure.rowIndex}-${failure.lineNumber}-${index}`}>
                      原第 {failure.lineNumber || '未知'} 行：{failure.reason}
                    </p>
                  ))}
                </div>
                <div className="max-h-[52vh] overflow-auto rounded-md border border-[#EFF0F1]">
                  <table className="flat-table min-w-[980px]">
                    <thead className="sticky top-0 bg-[#FAFBFC] text-left text-xs text-[#8F959E]">
                      <tr>
                        <th className="px-3 py-2">原行号</th>
                        <th className="px-3 py-2">角色</th>
                        <th className="px-3 py-2">账号</th>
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
                            <select
                              aria-label={`第 ${row.lineNumber} 行角色`}
                              value={row.role}
                              onChange={event => updateCorrectionRow(row.lineNumber, 'role', event.target.value)}
                              className="flat-select min-h-10 px-2"
                            >
                              <option value="teacher">教师</option>
                              <option value="admin">管理员</option>
                            </select>
                          </td>
                          <td className="px-3 py-2">
                            <input
                              aria-label={`第 ${row.lineNumber} 行账号`}
                              value={row.account}
                              onChange={event => updateCorrectionRow(row.lineNumber, 'account', event.target.value)}
                              className="flat-input min-h-10 w-36 px-2 font-mono tabular-nums"
                            />
                          </td>
                          <td className="px-3 py-2">
                            <input
                              aria-label={`第 ${row.lineNumber} 行姓名`}
                              value={row.name}
                              onChange={event => updateCorrectionRow(row.lineNumber, 'name', event.target.value)}
                              className="flat-input min-h-10 w-32 px-2"
                            />
                          </td>
                          <td className="px-3 py-2">
                            <input
                              aria-label={`第 ${row.lineNumber} 行邮箱`}
                              type="email"
                              value={row.email}
                              onChange={event => updateCorrectionRow(row.lineNumber, 'email', event.target.value)}
                              className="flat-input min-h-10 w-52 px-2"
                            />
                          </td>
                          <td className="px-3 py-2">
                            <input
                              aria-label={`第 ${row.lineNumber} 行新密码`}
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
                    <Check className="h-4 w-4" />本批次已全部创建成功。
                  </div>
                ) : (
                  <div className="max-h-56 overflow-y-auto rounded-md border border-[#F8C4C2] bg-[#FFF2F1] p-3 text-sm text-[#C92A2A]">
                    {bulkFailures.map((failure, index) => (
                      <p key={`${failure.rowIndex}-${failure.account}-${index}`}>
                        原第 {failure.lineNumber || '未知'} 行（{failure.account}）：{failure.reason}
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
                    onClick={() => setBulkStage('input')}
                    disabled={bulkBusy}
                    className="flat-btn-secondary px-4"
                  >
                    返回编辑
                  </button>
                  {bulkFailures.length > 0 && (
                    <button
                      type="button"
                      onClick={beginFailureCorrection}
                      disabled={bulkBusy}
                      className="flat-btn-primary px-4"
                    >
                      修正 {bulkFailures.length} 条失败记录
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
            <Dialog.Title className="mb-2 text-lg font-semibold text-[#1F2329]">删除用户</Dialog.Title>
            <Dialog.Description className="mb-4 text-sm leading-6 text-[#646A73]">
              {deleteTarget ? (
                <>将删除 {deleteTarget.name}（{deleteTarget.account}，{deleteTarget.role === 'admin' ? '管理员' : '教师'}）。该用户将立即无法登录，操作不可撤销。</>
              ) : '目标用户已不存在，请刷新列表。'}
            </Dialog.Description>
            {isLastAdmin && (
              <div className="mb-4 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-sm text-[#B25E09]">系统必须保留至少一位管理员，不能删除最后一位管理员。</div>
            )}
            {deleteTarget?.role === 'teacher' && (
              <div className="mb-4 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-sm text-[#B25E09]">
                教师如仍负责班级或课程，服务端会拒绝删除并要求先移交。用户页按需加载，不显示未经加载的班级或课程数量。
              </div>
            )}
            {deleteError && <div role="alert" className="flat-notice-enter mb-4 rounded-lg bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">{deleteError}</div>}
            <div className="flex gap-3">
              <Dialog.Close disabled={deleting} className="flat-btn-secondary flex-1 px-4">取消</Dialog.Close>
              <button
                type="button"
                onClick={handleDelete}
                disabled={deleting || !deleteTarget || isLastAdmin}
                className="min-h-11 flex-1 rounded-md bg-[#F54A45] px-4 py-2 text-sm text-white hover:bg-[#C92A2A] disabled:cursor-not-allowed disabled:opacity-60"
              >
                {deleting ? '正在删除…' : '确认删除'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <ResetPasswordDialog
        open={!!resetTarget}
        onOpenChange={open => { if (!open) setResetTarget(null); }}
        targetName={resetTarget?.name || ''}
        targetAccount={resetTarget?.account || ''}
        targetRoleLabel={resetTarget?.role === 'admin' ? '管理员' : '教师'}
        isSelf={!!resetTarget && resetTarget.id === currentUser?.id}
        onConfirm={newPassword => {
          if (!resetTarget) return Promise.reject(new Error('目标用户不存在'));
          return usersApi.resetPassword(resetTarget.id, newPassword);
        }}
      />
    </div>
  );
}
