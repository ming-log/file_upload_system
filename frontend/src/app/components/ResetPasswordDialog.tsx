import { useEffect, useState } from 'react';
import {
  AlertCircle,
  Check,
  Copy,
  KeyRound,
  RefreshCw,
  X,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import type { ResetPasswordResult } from '../api';
import { PasswordInput } from './ui/PasswordInput';
import { AnimatedCheckmark } from './ui/motion-primitives';

interface ResetPasswordDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  targetName: string;
  targetAccount: string;
  targetRoleLabel: string;
  isSelf?: boolean;
  onConfirm: (newPassword: string) => Promise<ResetPasswordResult>;
}

const UPPER = 'ABCDEFGHJKLMNPQRSTUVWXYZ';
const LOWER = 'abcdefghijkmnopqrstuvwxyz';
const DIGITS = '23456789';
const SYMBOLS = '@#$%&*';

function pickRandomChar(charset: string): string {
  const bytes = new Uint32Array(1);
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes);
    return charset[bytes[0] % charset.length];
  }
  return charset[Math.floor(Math.random() * charset.length)];
}

function generateStrongPassword(length = 12): string {
  const all = UPPER + LOWER + DIGITS + SYMBOLS;
  const chars = [
    pickRandomChar(UPPER),
    pickRandomChar(LOWER),
    pickRandomChar(DIGITS),
    pickRandomChar(SYMBOLS),
  ];
  while (chars.length < length) {
    chars.push(pickRandomChar(all));
  }
  for (let i = chars.length - 1; i > 0; i -= 1) {
    const bytes = new Uint32Array(1);
    const j = typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function'
      ? (crypto.getRandomValues(bytes), bytes[0] % (i + 1))
      : Math.floor(Math.random() * (i + 1));
    [chars[i], chars[j]] = [chars[j], chars[i]];
  }
  return chars.join('');
}

export function ResetPasswordDialog({
  open,
  onOpenChange,
  targetName,
  targetAccount,
  targetRoleLabel,
  isSelf = false,
  onConfirm,
}: ResetPasswordDialogProps) {
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [generatedPreview, setGeneratedPreview] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [doneResult, setDoneResult] = useState<{
    password: string;
    revokedSessions: number;
  } | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!open) {
      setNewPassword('');
      setConfirmPassword('');
      setGeneratedPreview('');
      setError('');
      setDoneResult(null);
      setCopied(false);
    }
  }, [open]);

  const handleOpenChange = (nextOpen: boolean) => {
    if (submitting) return;
    onOpenChange(nextOpen);
  };

  const handleGenerate = () => {
    const pwd = generateStrongPassword(12);
    setNewPassword(pwd);
    setConfirmPassword(pwd);
    setGeneratedPreview(pwd);
    setError('');
    setCopied(false);
  };

  const copyText = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setError('无法自动复制到剪贴板，请手动选中复制。');
    }
  };

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (submitting) return;
    const trimmed = newPassword.trim();
    if (!trimmed) {
      setError('请输入新密码');
      return;
    }
    if (trimmed.length < 6) {
      setError('新密码至少需要 6 位');
      return;
    }
    if (trimmed !== confirmPassword.trim()) {
      setError('两次输入的新密码不一致');
      return;
    }

    setSubmitting(true);
    setError('');
    try {
      const result = await onConfirm(trimmed);
      setDoneResult({
        password: trimmed,
        revokedSessions: result.revokedSessions ?? 0,
      });
      setNewPassword('');
      setConfirmPassword('');
      setGeneratedPreview('');
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : '重置密码失败，请稍后重试');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog.Root open={open} onOpenChange={handleOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-50 bg-[#1F2329]/35" />
        <Dialog.Content className="flat-dialog fixed left-1/2 top-1/2 z-50 max-h-[90vh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto p-5 sm:p-6">
          <div className="mb-4 flex items-start justify-between gap-3">
            <div>
              <Dialog.Title className="flex items-center gap-2 text-lg font-semibold text-[#1F2329]">
                <KeyRound className="h-5 w-5 text-[#3370FF]" aria-hidden="true" />
                重置密码
              </Dialog.Title>
              <Dialog.Description className="mt-1 text-sm text-[#646A73]">
                目标账号：{targetName || targetAccount}
                <span className="ml-1.5 font-mono text-xs text-[#8F959E]">({targetAccount})</span>
                <span className="ml-1.5 rounded bg-[#F5F6F7] px-1.5 py-0.5 text-xs text-[#646A73]">
                  {targetRoleLabel}
                </span>
              </Dialog.Description>
            </div>
            <Dialog.Close
              aria-label="关闭重置密码窗口"
              disabled={submitting}
              className="flex h-10 w-10 shrink-0 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5] disabled:opacity-50"
            >
              <X className="h-5 w-5" aria-hidden="true" />
            </Dialog.Close>
          </div>

          {doneResult ? (
            <div className="space-y-4 py-1">
              <div className="text-center">
                <AnimatedCheckmark className="mx-auto mb-2.5 h-12 w-12 text-[#34C724]" />
                <p className="text-base font-medium text-[#1F2329]">密码已重置</p>
                <p className="mt-1 text-xs text-[#646A73]">
                  {isSelf
                    ? '当前设备已自动续期，其他已登录设备已强制下线。'
                    : doneResult.revokedSessions > 0
                      ? `已强制下线该用户的 ${doneResult.revokedSessions} 个旧登录会话。`
                      : '新密码已立即生效，请将新密码安全转交该用户。'}
                </p>
              </div>

              <div className="rounded-md border border-[#DEE0E3] bg-[#FAFBFC] p-3">
                <div className="mb-1 flex items-center justify-between text-xs text-[#8F959E]">
                  <span>新密码（关闭窗口后不再显示）</span>
                </div>
                <div className="flex items-center justify-between gap-2">
                  <code className="break-all font-mono text-sm font-medium text-[#1F2329]">
                    {doneResult.password}
                  </code>
                  <button
                    type="button"
                    onClick={() => void copyText(doneResult.password)}
                    className="flat-btn-secondary !min-h-8 shrink-0 gap-1 px-2.5 text-xs"
                  >
                    {copied ? (
                      <><Check className="h-3.5 w-3.5 text-[#1E7E34]" aria-hidden="true" />已复制</>
                    ) : (
                      <><Copy className="h-3.5 w-3.5" aria-hidden="true" />复制</>
                    )}
                  </button>
                </div>
              </div>

              <Dialog.Close className="flat-btn-primary w-full px-4">
                完成
              </Dialog.Close>
            </div>
          ) : (
            <form onSubmit={handleSubmit} className="space-y-4" noValidate>
              <div className="rounded-md border border-[#EFF0F1] bg-[#FAFBFC] px-3 py-2 text-xs leading-5 text-[#646A73]">
                {isSelf
                  ? '重置后立即生效：当前设备将自动续期保持登录，其他设备会被下线。'
                  : '重置后立即生效：系统将以新密码覆盖原密码，并强制下线该用户的全部已登录会话。'}
              </div>

              <div>
                <div className="mb-1.5 flex items-center justify-between gap-2">
                  <label htmlFor="reset-password-new" className="text-sm font-medium text-[#1F2329]">
                    新密码 <span className="text-[#F54A45]">*</span>
                  </label>
                  <button
                    type="button"
                    onClick={handleGenerate}
                    disabled={submitting}
                    className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium text-[#3370FF] transition-colors hover:bg-[#E8F0FF] disabled:opacity-50"
                  >
                    <RefreshCw className="h-3 w-3" aria-hidden="true" />随机生成强密码
                  </button>
                </div>
                <PasswordInput
                  id="reset-password-new"
                  value={newPassword}
                  onChange={value => {
                    setNewPassword(value);
                    if (generatedPreview && value !== generatedPreview) setGeneratedPreview('');
                    setError('');
                  }}
                  placeholder="请输入至少 6 位新密码"
                  autoComplete="new-password"
                  disabled={submitting}
                  withIcon={false}
                />
                {generatedPreview && (
                  <div className="mt-1.5 flex items-center justify-between gap-2 rounded border border-[#E8F0FF] bg-[#F5F8FF] px-2.5 py-1.5 text-xs">
                    <span className="truncate font-mono text-[#245BDB]">已生成：{generatedPreview}</span>
                    <button
                      type="button"
                      onClick={() => void copyText(generatedPreview)}
                      className="inline-flex shrink-0 items-center gap-1 font-medium text-[#3370FF] hover:underline"
                    >
                      {copied ? <><Check className="h-3 w-3" />已复制</> : <><Copy className="h-3 w-3" />复制</>}
                    </button>
                  </div>
                )}
              </div>

              <div>
                <label htmlFor="reset-password-confirm" className="mb-1.5 block text-sm font-medium text-[#1F2329]">
                  确认新密码 <span className="text-[#F54A45]">*</span>
                </label>
                <PasswordInput
                  id="reset-password-confirm"
                  value={confirmPassword}
                  onChange={value => {
                    setConfirmPassword(value);
                    setError('');
                  }}
                  placeholder="请再次输入新密码"
                  autoComplete="new-password"
                  disabled={submitting}
                  withIcon={false}
                />
              </div>

              {error && (
                <div role="alert" className="flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
                  <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                  <span>{error}</span>
                </div>
              )}

              <div className="flex gap-2.5 pt-1">
                <Dialog.Close disabled={submitting} className="flat-btn-secondary flex-1 px-4">
                  取消
                </Dialog.Close>
                <button
                  type="submit"
                  disabled={submitting}
                  className="flat-btn-primary flex-1 px-4"
                >
                  {submitting ? '正在重置…' : '确认重置密码'}
                </button>
              </div>
            </form>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
