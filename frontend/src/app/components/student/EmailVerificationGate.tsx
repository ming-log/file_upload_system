import { useEffect, useRef, useState } from 'react';
import { Mail, MailCheck, AlertCircle, ShieldCheck, LogOut, Send } from 'lucide-react';
import { useApp } from '../../context';
import { authApi, ApiError } from '../../api';
import {
  acceptSessionRotation, retryAfterSeconds, sessionApi, verificationFailureMessage,
} from '../../session';
import { PasswordInput } from '../ui/PasswordInput';

type VerifyField = 'email' | 'code' | 'password' | 'confirmPassword';

// 学生首次登录后的强制邮箱验证 + 改密界面。
// 流程：必要时先绑定邮箱 -> 发送验证码 -> 输入验证码 + 新密码 -> 校验通过后进入应用。
export function EmailVerificationGate() {
  const { currentUser, onEmailVerified, logout } = useApp();
  const [email, setEmail] = useState(currentUser?.email || '');
  const [maskedEmail, setMaskedEmail] = useState('');
  const [code, setCode] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [error, setError] = useState('');
  const [errorField, setErrorField] = useState<VerifyField | null>(null);
  const [info, setInfo] = useState('');
  const [sending, setSending] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [cooldown, setCooldown] = useState(0);

  const emailRef = useRef<HTMLInputElement>(null);
  const codeRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const confirmRef = useRef<HTMLInputElement>(null);
  const emailLocked = Boolean(currentUser?.email);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setTimeout(() => setCooldown(value => Math.max(0, value - 1)), 1000);
    return () => window.clearTimeout(timer);
  }, [cooldown]);

  const fail = (field: VerifyField, message: string) => {
    setError(message);
    setErrorField(field);
    window.requestAnimationFrame(() => {
      const target = field === 'email' ? emailRef.current
        : field === 'code' ? codeRef.current
          : field === 'password' ? passwordRef.current
            : confirmRef.current;
      target?.focus();
    });
  };

  const clearError = () => {
    setError('');
    setErrorField(null);
  };

  const handleSendCode = async () => {
    clearError();
    setInfo('');
    const targetEmail = email.trim();
    if (!emailLocked) {
      if (!targetEmail) { fail('email', '请输入邮箱'); return; }
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(targetEmail)) {
        fail('email', '邮箱格式不正确');
        return;
      }
    }
    setSending(true);
    try {
      const result = await authApi.sendEmailCode(emailLocked ? undefined : targetEmail);
      setMaskedEmail(result.email);
      setInfo(`验证码已发送至 ${result.email}，10 分钟内有效`);
      setCooldown(60);
      window.requestAnimationFrame(() => codeRef.current?.focus());
    } catch (err) {
      if (err instanceof ApiError && err.code === 'RATE_LIMITED') {
        setCooldown(retryAfterSeconds(err, 60));
      }
      fail('code', err instanceof ApiError ? (err.message || '验证码发送失败') : '验证码发送失败，请稍后重试');
    } finally {
      setSending(false);
    }
  };

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    clearError();
    if (!code.trim()) { fail('code', '请输入邮箱验证码'); return; }
    if (newPassword.length < 6) { fail('password', '新密码至少 6 位'); return; }
    if (newPassword !== confirmPassword) { fail('confirmPassword', '两次输入的密码不一致'); return; }
    setSubmitting(true);
    try {
      const result = await sessionApi.verifyEmailAndRotate(code.trim(), newPassword);
      // 后端已在同一事务撤销旧会话；必须先保存新令牌，随后 /me 才会成功。
      const user = acceptSessionRotation(result);
      await onEmailVerified(user);
    } catch (err) {
      fail('code', err instanceof ApiError
        ? verificationFailureMessage(err, '验证失败')
        : '验证失败，请重试');
    } finally {
      setSubmitting(false);
    }
  };

  const inputClass = 'flat-input pl-10 pr-3';
  const describedBy = error ? 'verify-error' : undefined;

  return (
    <div className="flex min-h-screen items-center justify-center bg-[#F5F6F7] p-4 sm:p-6">
      <div className="w-full max-w-md">
        <div className="mb-5 text-center">
          <div className="mb-3 inline-flex h-12 w-12 items-center justify-center rounded-lg bg-[#E8F0FF]">
            <MailCheck className="h-6 w-6 text-[#3370FF]" aria-hidden="true" />
          </div>
          <h1 className="text-2xl font-semibold text-[#1F2329]">验证邮箱并设置新密码</h1>
          <p className="mt-1 text-sm text-[#646A73]">完成后才能进入作业系统</p>
        </div>

        <div className="rounded-lg border border-[#DEE0E3] bg-white p-5 sm:p-7">
          <div className="mb-5 rounded-md border border-[#DEE0E3] bg-[#FAFBFC] px-4 py-3 text-sm leading-6 text-[#646A73]">
            您好，{currentUser?.name}。为保障账号安全，请先验证邮箱并修改初始密码。
            {emailLocked && <span className="mt-1 block">绑定邮箱：{maskedEmail || currentUser?.email}</span>}
          </div>

          <form onSubmit={handleSubmit} className="space-y-4" noValidate>
            {!emailLocked && (
              <div>
                <label htmlFor="verify-email" className="mb-1.5 block text-sm font-medium text-[#1F2329]">绑定邮箱 <span className="text-[#F54A45]">*</span></label>
                <div className="relative">
                  <Mail className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                  <input
                    ref={emailRef}
                    id="verify-email"
                    type="email"
                    value={email}
                    onChange={event => { setEmail(event.target.value); setInfo(''); clearError(); }}
                    placeholder="请输入可接收验证码的邮箱"
                    autoComplete="email"
                    required
                    aria-invalid={errorField === 'email'}
                    aria-describedby={describedBy}
                    className={inputClass}
                  />
                </div>
              </div>
            )}

            <div>
              <label htmlFor="verify-code" className="mb-1.5 block text-sm font-medium text-[#1F2329]">邮箱验证码 <span className="text-[#F54A45]">*</span></label>
              <div className="flex items-start gap-2">
                <div className="relative min-w-0 flex-1">
                  <ShieldCheck className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                  <input
                    ref={codeRef}
                    id="verify-code"
                    type="text"
                    value={code}
                    onChange={event => { setCode(event.target.value); clearError(); }}
                    placeholder="请输入 6 位验证码"
                    autoComplete="one-time-code"
                    maxLength={6}
                    required
                    aria-invalid={errorField === 'code'}
                    aria-describedby={describedBy}
                    className={`${inputClass} tracking-widest`}
                  />
                </div>
                <button
                  type="button"
                  onClick={() => void handleSendCode()}
                  disabled={sending || cooldown > 0}
                  className="flat-btn-primary shrink-0 whitespace-nowrap px-3 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {sending ? (
                    <span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />
                  ) : (
                    <Send className="h-4 w-4" aria-hidden="true" />
                  )}
                  {cooldown > 0 ? `${cooldown}s` : (maskedEmail ? '重新发送' : '发送验证码')}
                </button>
              </div>
            </div>

            <div>
              <label htmlFor="verify-new-password" className="mb-1.5 block text-sm font-medium text-[#1F2329]">新密码 <span className="text-[#F54A45]">*</span></label>
              <PasswordInput
                inputRef={passwordRef}
                id="verify-new-password"
                value={newPassword}
                onChange={value => { setNewPassword(value); clearError(); }}
                placeholder="至少 6 位"
                autoComplete="new-password"
                required
                aria-invalid={errorField === 'password'}
                aria-describedby={describedBy}
              />
            </div>
            <div>
              <label htmlFor="verify-confirm-password" className="mb-1.5 block text-sm font-medium text-[#1F2329]">确认新密码 <span className="text-[#F54A45]">*</span></label>
              <PasswordInput
                inputRef={confirmRef}
                id="verify-confirm-password"
                value={confirmPassword}
                onChange={value => { setConfirmPassword(value); clearError(); }}
                placeholder="再次输入新密码"
                autoComplete="new-password"
                required
                aria-invalid={errorField === 'confirmPassword'}
                aria-describedby={describedBy}
              />
            </div>

            {info && (
              <div className="flat-notice-enter flex items-start gap-2 rounded-md border border-[#D6F5D0] bg-[#F2FCF0] px-3 py-2 text-sm text-[#1E7E34]" role="status" aria-live="polite">
                <MailCheck className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />{info}
              </div>
            )}
            {error && (
              <div id="verify-error" className="flat-notice-enter flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]" role="alert" aria-live="assertive">
                <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />{error}
              </div>
            )}

            <button type="submit" disabled={submitting}
              className="flat-btn-primary w-full disabled:cursor-not-allowed disabled:opacity-60">
              {submitting ? (
                <><span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />验证中…</>
              ) : '完成验证并进入'}
            </button>
          </form>
        </div>

        <button type="button" onClick={logout} className="mt-4 flex min-h-11 w-full items-center justify-center gap-1.5 text-sm text-[#646A73] transition-colors hover:text-[#C92A2A]">
          <LogOut className="h-4 w-4" aria-hidden="true" />退出登录
        </button>
      </div>
    </div>
  );
}
