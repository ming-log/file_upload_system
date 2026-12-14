import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Mail, Camera, Save, AlertCircle, Check, ShieldCheck, Send, KeyRound, RefreshCw,
  MonitorSmartphone, LogOut, Trash2,
} from 'lucide-react';
import { useApp } from '../context';
import { meApi, authApi, ApiError, type MeProfile } from '../api';
import {
  acceptSessionRotation, cooldownText, retryAfterSeconds, sessionApi, sessionDeviceLabel,
  verificationFailureMessage, type SessionInfo,
} from '../session';
import { PasswordInput } from './ui/PasswordInput';

export function ProfilePage() {
  const { currentUser, setCurrentUser, logout } = useApp();
  const [profile, setProfile] = useState<MeProfile | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');

  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [avatar, setAvatar] = useState('');
  const [savingInfo, setSavingInfo] = useState(false);
  const [infoError, setInfoError] = useState('');
  const [infoSuccess, setInfoSuccess] = useState('');

  // 换绑邮箱是独立验证码流程：验证成功前 profile/email 始终保持原地址。
  const [emailChangeOpen, setEmailChangeOpen] = useState(false);
  const [pendingEmail, setPendingEmail] = useState('');
  const [emailCode, setEmailCode] = useState('');
  const [emailNewPassword, setEmailNewPassword] = useState('');
  const [emailConfirmPassword, setEmailConfirmPassword] = useState('');
  const [emailCodeSentTo, setEmailCodeSentTo] = useState('');
  const [sendingEmailCode, setSendingEmailCode] = useState(false);
  const [verifyingEmailChange, setVerifyingEmailChange] = useState(false);
  const [emailChangeError, setEmailChangeError] = useState('');
  const [emailChangeInfo, setEmailChangeInfo] = useState('');
  const [emailChangeSuccess, setEmailChangeSuccess] = useState('');
  const [emailCooldown, setEmailCooldown] = useState(0);

  const [code, setCode] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [sending, setSending] = useState(false);
  const [changing, setChanging] = useState(false);
  const [pwError, setPwError] = useState('');
  const [pwSuccess, setPwSuccess] = useState('');
  const [pwInfo, setPwInfo] = useState('');
  const [cooldown, setCooldown] = useState(0);
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(true);
  const [sessionsError, setSessionsError] = useState('');
  const [revokingSessionId, setRevokingSessionId] = useState('');
  const [revokingOthers, setRevokingOthers] = useState(false);
  const [sessionsNotice, setSessionsNotice] = useState('');
  const avatarInputRef = useRef<HTMLInputElement>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setLoadError('');
    try {
      const result = await meApi.get({ signal });
      if (signal?.aborted) return;
      setProfile(result);
      setName(result.name);
      setEmail(result.email);
      setAvatar(result.avatar || '');
    } catch (error) {
      if (signal?.aborted) return;
      setLoadError(error instanceof ApiError ? error.message : '个人信息加载失败，请稍后重试');
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  const loadSessions = useCallback(async (signal?: AbortSignal) => {
    setSessionsLoading(true);
    setSessionsError('');
    try {
      const result = await sessionApi.list({ signal });
      if (signal?.aborted) return;
      setSessions(result.items);
    } catch (error) {
      if (signal?.aborted) return;
      setSessionsError(error instanceof ApiError ? error.message : '登录设备加载失败，请稍后重试');
    } finally {
      if (!signal?.aborted) setSessionsLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    void loadSessions(controller.signal);
    return () => controller.abort();
  }, [load, loadSessions]);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setTimeout(() => setCooldown(value => Math.max(0, value - 1)), 1000);
    return () => window.clearTimeout(timer);
  }, [cooldown]);

  useEffect(() => {
    if (emailCooldown <= 0) return;
    const timer = window.setTimeout(() => setEmailCooldown(value => Math.max(0, value - 1)), 1000);
    return () => window.clearTimeout(timer);
  }, [emailCooldown]);

  const isStudent = profile?.role === 'student';

  const handleAvatarSelect = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    setInfoError('');
    if (!file.type.startsWith('image/')) { setInfoError('请选择图片文件'); return; }
    if (file.size > 1024 * 1024) { setInfoError('头像不能超过 1MB'); return; }
    const reader = new FileReader();
    reader.onload = () => setAvatar(reader.result as string);
    reader.onerror = () => setInfoError('图片读取失败，请重新选择');
    reader.readAsDataURL(file);
  };

  const handleSaveInfo = async () => {
    setInfoError('');
    setInfoSuccess('');
    setSavingInfo(true);
    try {
      // 邮箱不会随基本信息保存；必须走下方独立验证码换绑流程。
      const updated = await meApi.update({
        name: isStudent ? undefined : name.trim(),
        avatar,
      });
      setProfile(updated);
      setName(updated.name);
      setAvatar(updated.avatar || '');
      setInfoSuccess('姓名与头像已保存。');
      if (currentUser) {
        setCurrentUser({
          ...currentUser,
          name: updated.name,
          email: updated.email,
          avatar: updated.avatar,
          emailVerified: updated.emailVerified,
        });
      }
    } catch (error) {
      setInfoError(error instanceof ApiError ? (error.message || '保存失败') : '保存失败，请重试');
    } finally {
      setSavingInfo(false);
    }
  };

  const validateNewEmail = (): string | null => {
    const target = pendingEmail.trim();
    if (!target) return '请输入新邮箱';
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(target)) return '新邮箱格式不正确';
    if (target.toLowerCase() === (profile?.email || '').trim().toLowerCase()) return '新邮箱不能与当前邮箱相同';
    return null;
  };

  const cancelEmailChange = () => {
    setEmailChangeOpen(false);
    setPendingEmail('');
    setEmailCode('');
    setEmailNewPassword('');
    setEmailConfirmPassword('');
    setEmailCodeSentTo('');
    setEmailChangeError('');
    setEmailChangeInfo('');
  };

  const handleSendEmailChangeCode = async () => {
    if (!profile) { setEmailChangeError('个人信息尚未加载完成'); return; }
    setEmailChangeError('');
    setEmailChangeInfo('');
    setEmailChangeSuccess('');
    const validationError = validateNewEmail();
    if (validationError) { setEmailChangeError(validationError); return; }
    setSendingEmailCode(true);
    try {
      const result = await authApi.sendEmailCode(pendingEmail.trim());
      setEmailCodeSentTo(pendingEmail.trim());
      setEmailChangeInfo(`验证码已发送至 ${result.email}；在验证成功前，当前邮箱 ${profile.email} 不会改变。`);
      setEmailCooldown(60);
    } catch (error) {
      if (error instanceof ApiError) {
        setEmailChangeError(error.message || '验证码发送失败');
        if (error.code === 'RATE_LIMITED') {
          setEmailCooldown(retryAfterSeconds(error, 60));
          setEmailChangeInfo(cooldownText(retryAfterSeconds(error, 60), '重发'));
        }
      } else {
        setEmailChangeError('验证码发送失败，请稍后重试');
      }
    } finally {
      setSendingEmailCode(false);
    }
  };

  const handleVerifyEmailChange = async () => {
    if (!profile) { setEmailChangeError('个人信息尚未加载完成'); return; }
    setEmailChangeError('');
    setEmailChangeInfo('');
    setEmailChangeSuccess('');
    const validationError = validateNewEmail();
    if (validationError) { setEmailChangeError(validationError); return; }
    if (!emailCodeSentTo || emailCodeSentTo.toLowerCase() !== pendingEmail.trim().toLowerCase()) {
      setEmailChangeError('请先向当前填写的新邮箱发送验证码');
      return;
    }
    if (!emailCode.trim()) { setEmailChangeError('请输入邮箱验证码'); return; }
    if (emailNewPassword.length < 6) { setEmailChangeError('换绑时需设置至少 6 位的新登录密码'); return; }
    if (emailNewPassword !== emailConfirmPassword) { setEmailChangeError('两次输入的新登录密码不一致'); return; }
    setVerifyingEmailChange(true);
    try {
      const verified = await sessionApi.verifyEmailAndRotate(emailCode.trim(), emailNewPassword);
      // 后端已撤销旧会话并返回新令牌；先切换令牌，再读取新身份。
      acceptSessionRotation(verified);
      let refreshed: MeProfile | null = null;
      try {
        refreshed = await meApi.get();
      } catch {
        // 验证请求已经成功，不能把随后读取详情失败误报成换绑失败。
        refreshed = null;
      }
      const updatedProfile: MeProfile = refreshed || {
        ...profile,
        name: verified.user.name,
        email: verified.user.email,
        avatar: verified.user.avatar || '',
        emailVerified: verified.user.emailVerified ?? true,
      };
      setProfile(updatedProfile);
      setName(updatedProfile.name);
      setEmail(updatedProfile.email);
      setAvatar(updatedProfile.avatar || '');
      if (currentUser) {
        setCurrentUser({
          ...currentUser,
          name: updatedProfile.name,
          email: updatedProfile.email,
          avatar: updatedProfile.avatar,
          emailVerified: updatedProfile.emailVerified,
        });
      }
      setEmailChangeSuccess(
        refreshed
          ? `邮箱已更换为 ${updatedProfile.email}，登录密码也已按本次设置更新。`
          : `邮箱已更换为 ${updatedProfile.email}，密码已更新；个人信息详情暂时未同步，刷新页面即可重新读取。`,
      );
      cancelEmailChange();
      await loadSessions();
    } catch (error) {
      setEmailChangeError(error instanceof ApiError
        ? `${verificationFailureMessage(error, '换绑失败')}；原邮箱保持不变`
        : '换绑失败，原邮箱保持不变');
    } finally {
      setVerifyingEmailChange(false);
    }
  };

  const handleSendCode = async () => {
    setPwError('');
    setPwInfo('');
    setSending(true);
    try {
      const result = await authApi.sendEmailCode();
      setPwInfo(`验证码已发送至 ${result.email}，10 分钟内有效`);
      setCooldown(60);
    } catch (error) {
      if (error instanceof ApiError) {
        setPwError(error.message || '验证码发送失败');
        if (error.code === 'RATE_LIMITED') {
          const retry = retryAfterSeconds(error, 60);
          setCooldown(retry);
          setPwInfo(cooldownText(retry, '重发'));
        }
      } else {
        setPwError('验证码发送失败，请稍后重试');
      }
    } finally {
      setSending(false);
    }
  };

  const handleChangePassword = async () => {
    setPwError('');
    setPwSuccess('');
    if (!code.trim()) { setPwError('请输入邮箱验证码'); return; }
    if (newPassword.length < 6) { setPwError('新密码至少 6 位'); return; }
    if (newPassword !== confirmPassword) { setPwError('两次输入的密码不一致'); return; }
    setChanging(true);
    try {
      const result = await sessionApi.verifyEmailAndRotate(code.trim(), newPassword);
      acceptSessionRotation(result);
      setPwSuccess('密码修改成功；其他设备的会话已撤销，本机登录已安全续期。');
      setCode('');
      setNewPassword('');
      setConfirmPassword('');
      if (currentUser) {
        setCurrentUser({ ...currentUser, ...result.user, emailVerified: result.user.emailVerified });
      }
      await loadSessions();
    } catch (error) {
      setPwError(error instanceof ApiError
        ? verificationFailureMessage(error, '修改失败，请重试')
        : '修改失败，请重试');
    } finally {
      setChanging(false);
    }
  };

  const handleRevokeSession = async (session: SessionInfo) => {
    if (session.current) {
      await logout();
      return;
    }
    setRevokingSessionId(session.id);
    setSessionsError('');
    setSessionsNotice('');
    try {
      await sessionApi.revoke(session.id);
      setSessionsNotice('该设备的登录会话已撤销。');
      await loadSessions();
    } catch (error) {
      setSessionsError(error instanceof ApiError ? (error.message || '撤销失败') : '撤销失败，请稍后重试');
    } finally {
      setRevokingSessionId('');
    }
  };

  const handleRevokeOthers = async () => {
    setRevokingOthers(true);
    setSessionsError('');
    setSessionsNotice('');
    try {
      const result = await sessionApi.revokeOthers();
      const count = result.revokedCount ?? 0;
      setSessionsNotice(count > 0 ? `已撤销其他 ${count} 个会话。` : '没有其他需要撤销的会话。');
      await loadSessions();
    } catch (error) {
      setSessionsError(error instanceof ApiError ? (error.message || '撤销失败') : '撤销失败，请稍后重试');
    } finally {
      setRevokingOthers(false);
    }
  };

  const inputClass = 'flat-input';
  const readonlyClass = 'flat-input cursor-not-allowed bg-[#FAFBFC] text-[#646A73]';

  if (loading) {
    return (
      <div className="mx-auto max-w-3xl px-4 py-6 sm:px-6">
        <div className="flex items-center justify-center py-20 text-[#646A73]" role="status" aria-live="polite">
          <span className="mr-2 h-5 w-5 animate-spin rounded-full border-2 border-[#D0D3D6] border-t-[#3370FF]" aria-hidden="true" />
          正在加载个人信息…
        </div>
      </div>
    );
  }

  if (loadError || !profile) {
    return (
      <div className="mx-auto max-w-xl p-6" role="alert">
        <div className="rounded-lg border border-[#DEE0E3] bg-white p-6 text-center">
          <AlertCircle className="mx-auto h-9 w-9 text-[#FF8800]" />
          <h1 className="mt-3 text-lg font-semibold text-[#1F2329]">个人信息加载失败</h1>
          <p className="mt-2 text-sm text-[#646A73]">{loadError || '请稍后重试'}</p>
          <button
            type="button"
            onClick={() => void load()}
            className="mt-5 flat-btn-primary"
          >
            <RefreshCw className="h-4 w-4" />重试
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto w-full max-w-3xl px-4 py-5 sm:px-6 sm:py-6">
      <div className="mb-2 border-b border-[#EFF0F1] pb-5">
        <h1 className="text-2xl font-semibold text-[#1F2329]">个人中心</h1>
        <p className="mt-1 text-sm text-[#646A73]">管理头像、基本信息、邮箱验证状态与登录密码</p>
      </div>

      <section className="border-b border-[#EFF0F1] py-6" aria-labelledby="basic-info-title">
        <h2 id="basic-info-title" className="mb-5 text-base font-semibold text-[#1F2329]">基本信息</h2>

        <div className="mb-6 flex items-center gap-4">
          <div className="relative">
            <div className="flex h-[72px] w-[72px] items-center justify-center overflow-hidden rounded-full border border-[#DEE0E3] bg-[#F5F6F7]">
              {avatar ? (
                <img src={avatar} alt="当前头像预览" className="h-full w-full object-cover" />
              ) : (
                <span className="text-xl font-medium text-[#3370FF]">{(profile.name || profile.account || '?').charAt(0)}</span>
              )}
            </div>
            <button
              type="button"
              onClick={() => avatarInputRef.current?.click()}
              className="absolute -bottom-1 -right-1 flex h-8 w-8 items-center justify-center rounded-full border-2 border-white bg-[#3370FF] text-white transition-[background-color,transform] hover:bg-[#245BDB] active:scale-95 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 focus-visible:ring-offset-2"
              aria-label="选择新头像"
            >
              <Camera className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
            <input ref={avatarInputRef} type="file" accept="image/*" className="sr-only" onChange={handleAvatarSelect} />
          </div>
          <div className="text-sm text-[#646A73]">
            <p>选择新头像后会随基本信息一起保存</p>
            <p className="mt-1 text-xs text-[#8F959E]">支持 JPG、PNG，不超过 1MB</p>
            {avatar && (
              <button type="button" onClick={() => setAvatar('')} className="mt-1 min-h-9 text-xs text-[#C92A2A] underline">
                移除头像
              </button>
            )}
          </div>
        </div>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div>
            <label htmlFor="profile-account" className="mb-1.5 block text-sm font-medium text-[#1F2329]">{isStudent ? '学号' : '账号'}</label>
            <input id="profile-account" type="text" value={isStudent ? (profile.studentId || '') : profile.account} readOnly className={readonlyClass} />
          </div>

          <div>
            <label htmlFor="profile-name" className="mb-1.5 block text-sm font-medium text-[#1F2329]">姓名</label>
            {isStudent ? (
              <input id="profile-name" type="text" value={profile.name} readOnly className={readonlyClass} />
            ) : (
              <input id="profile-name" type="text" value={name} onChange={event => setName(event.target.value)} className={inputClass} placeholder="请输入姓名" autoComplete="name" />
            )}
          </div>

          {isStudent && (
            <>
              <div>
                <label htmlFor="profile-school" className="mb-1.5 block text-sm font-medium text-[#1F2329]">学校</label>
                <input id="profile-school" type="text" value={profile.school || ''} readOnly className={readonlyClass} />
              </div>
              <div>
                <label htmlFor="profile-class" className="mb-1.5 block text-sm font-medium text-[#1F2329]">班级</label>
                <input id="profile-class" type="text" value={profile.className || ''} readOnly className={readonlyClass} />
              </div>
            </>
          )}

          <div className="md:col-span-2 rounded-lg border border-[#EFF0F1] bg-[#FAFBFC] p-4">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0 flex-1">
                <label htmlFor="profile-email" className="mb-1.5 flex flex-wrap items-center gap-1.5 text-sm font-medium text-[#1F2329]">
                  <Mail className="h-4 w-4 text-[#8F959E]" aria-hidden="true" />当前邮箱
                  {profile.emailVerified ? (
                    <span className="inline-flex items-center gap-1.5 text-xs text-[#1E7E34]"><span className="flat-status-dot bg-[#34C724]" aria-hidden="true" />已验证</span>
                  ) : (
                    <span className="inline-flex items-center gap-1.5 text-xs text-[#B25E09]"><span className="flat-status-dot bg-[#FF8800]" aria-hidden="true" />未验证</span>
                  )}
                </label>
                <input id="profile-email" type="email" value={email} readOnly className={readonlyClass} />
              </div>
              {!emailChangeOpen && (
                <button
                  type="button"
                  onClick={() => {
                    setEmailChangeOpen(true);
                    setPendingEmail('');
                    setEmailCode('');
                    setEmailNewPassword('');
                    setEmailConfirmPassword('');
                    setEmailCodeSentTo('');
                    setEmailChangeError('');
                    setEmailChangeInfo('');
                    setEmailChangeSuccess('');
                  }}
                  className="flat-btn-secondary px-4"
                >
                  更换邮箱
                </button>
              )}
            </div>
            <p className="mt-2 text-xs leading-5 text-[#646A73]">换绑必须通过新邮箱验证码；验证成功前，当前邮箱和登录状态保持不变。</p>

            {emailChangeSuccess && (
              <div className="mt-3 flex items-start gap-2 rounded-md border border-[#D6F5D0] bg-[#F2FCF0] px-3 py-2 text-sm text-[#1E7E34]" role="status" aria-live="polite">
                <Check className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />{emailChangeSuccess}
              </div>
            )}

            {emailChangeOpen && (
              <div className="mt-4 space-y-3 rounded-lg border border-[#DEE0E3] bg-white p-4">
                <div>
                  <label htmlFor="email-change-new" className="mb-1.5 block text-sm font-medium text-[#1F2329]">新邮箱 <span className="text-[#F54A45]">*</span></label>
                  <div className="flex flex-col gap-2 sm:flex-row">
                    <input
                      id="email-change-new"
                      type="email"
                      value={pendingEmail}
                      onChange={event => {
                        setPendingEmail(event.target.value);
                        setEmailCodeSentTo('');
                        setEmailChangeError('');
                        setEmailChangeInfo('');
                      }}
                      placeholder="请输入要换绑的新邮箱"
                      autoComplete="email"
                      className={inputClass}
                    />
                    <button
                      type="button"
                      onClick={() => void handleSendEmailChangeCode()}
                      disabled={sendingEmailCode || emailCooldown > 0}
                      className="flat-btn-primary shrink-0 px-3 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      <Send className="h-4 w-4" aria-hidden="true" />
                      {emailCooldown > 0 ? `${emailCooldown}s 后重发` : (emailCodeSentTo ? '重新发送' : '发送验证码')}
                    </button>
                  </div>
                </div>

                {emailChangeInfo && (
                  <div className="rounded-md border border-[#E8F0FF] bg-[#F5F8FF] px-3 py-2 text-sm leading-6 text-[#245BDB]" role="status" aria-live="polite">{emailChangeInfo}</div>
                )}
                {emailChangeError && (
                  <div className="rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]" role="alert" aria-live="assertive">{emailChangeError}</div>
                )}

                <div>
                  <label htmlFor="email-change-code" className="mb-1.5 block text-sm font-medium text-[#1F2329]">新邮箱验证码 <span className="text-[#F54A45]">*</span></label>
                  <div className="relative">
                    <ShieldCheck className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                    <input
                      id="email-change-code"
                      type="text"
                      value={emailCode}
                      onChange={event => setEmailCode(event.target.value)}
                      placeholder="请输入 6 位验证码"
                      maxLength={6}
                      autoComplete="one-time-code"
                      className="flat-input pl-10 tracking-widest"
                    />
                  </div>
                </div>
                <div>
                  <label htmlFor="email-change-password" className="mb-1.5 block text-sm font-medium text-[#1F2329]">新登录密码 <span className="text-[#F54A45]">*</span></label>
                  <PasswordInput id="email-change-password" value={emailNewPassword} onChange={setEmailNewPassword} placeholder="至少 6 位；换绑成功后立即生效" autoComplete="new-password" />
                </div>
                <div>
                  <label htmlFor="email-change-confirm" className="mb-1.5 block text-sm font-medium text-[#1F2329]">确认新登录密码 <span className="text-[#F54A45]">*</span></label>
                  <PasswordInput id="email-change-confirm" value={emailConfirmPassword} onChange={setEmailConfirmPassword} placeholder="再次输入新登录密码" autoComplete="new-password" />
                </div>
                <p className="text-xs leading-5 text-[#646A73]">这是“更换邮箱”流程，会同时按上面的新密码更新登录密码；只修改密码请使用下方独立表单。</p>
                <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
                  <button type="button" onClick={cancelEmailChange} disabled={verifyingEmailChange} className="flat-btn-secondary px-4">取消，保留原邮箱</button>
                  <button type="button" onClick={() => void handleVerifyEmailChange()} disabled={verifyingEmailChange} className="flat-btn-primary px-4 disabled:cursor-not-allowed disabled:opacity-60">
                    {verifyingEmailChange ? <><span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />验证中…</> : '验证并更换邮箱'}
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>

        {infoError && (
          <div className="mt-4 flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]" role="alert" aria-live="assertive">
            <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />{infoError}
          </div>
        )}
        {infoSuccess && (
          <div className="mt-4 flex items-start gap-2 rounded-md border border-[#D6F5D0] bg-[#F2FCF0] px-3 py-2 text-sm text-[#1E7E34]" role="status" aria-live="polite">
            <Check className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />{infoSuccess}
          </div>
        )}

        <div className="mt-5">
          <button type="button" onClick={() => void handleSaveInfo()} disabled={savingInfo}
            className="inline-flex min-h-11 items-center gap-1.5 rounded-md bg-[#3370FF] px-4 py-2 text-sm text-white transition-colors hover:bg-[#245BDB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 disabled:cursor-not-allowed disabled:opacity-60">
            {savingInfo ? (
              <><span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />保存中…</>
            ) : (
              <><Save className="h-4 w-4" aria-hidden="true" />保存基本信息</>
            )}
          </button>
        </div>
      </section>

      <section className="border-b border-[#EFF0F1] py-6" aria-labelledby="sessions-title">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 id="sessions-title" className="flex items-center gap-2 text-base font-semibold text-[#1F2329]">
              <MonitorSmartphone className="h-4 w-4 text-[#3370FF]" aria-hidden="true" />登录设备
            </h2>
            <p className="mt-1 text-sm text-[#646A73]">令牌由服务器登记；撤销后对应设备立即失效。</p>
          </div>
          <button
            type="button"
            onClick={() => void handleRevokeOthers()}
            disabled={revokingOthers || sessionsLoading || sessions.every(item => item.current)}
            className="flat-btn-danger px-3"
          >
            <Trash2 className="h-4 w-4" aria-hidden="true" />
            {revokingOthers ? '撤销中…' : '撤销其他所有会话'}
          </button>
        </div>

        {sessionsNotice && (
          <div className="mt-3 rounded-md border border-[#D6F5D0] bg-[#F2FCF0] px-3 py-2 text-sm text-[#1E7E34]" role="status" aria-live="polite">{sessionsNotice}</div>
        )}
        {sessionsError && (
          <div className="mt-3 flex flex-wrap items-center gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]" role="alert">
            <AlertCircle className="h-4 w-4" aria-hidden="true" />{sessionsError}
            <button type="button" onClick={() => void loadSessions()} className="min-h-8 font-medium underline">重新读取</button>
          </div>
        )}

        {sessionsLoading ? (
          <div className="mt-4 flex items-center gap-2 py-4 text-sm text-[#646A73]" role="status" aria-live="polite">
            <span className="h-4 w-4 animate-spin rounded-full border-2 border-[#D0D3D6] border-t-[#3370FF]" aria-hidden="true" />正在读取登录设备…
          </div>
        ) : sessions.length === 0 ? (
          sessionsError ? null : <p className="mt-4 rounded-md bg-[#FAFBFC] px-3 py-3 text-sm text-[#646A73]">当前没有可显示的有效会话。</p>
        ) : (
          <ul className="mt-4 divide-y divide-[#EFF0F1] border-y border-[#EFF0F1]">
            {sessions.map(session => (
              <li key={session.id} className="flex flex-col gap-3 px-0 py-3 sm:flex-row sm:items-center sm:justify-between">
                <div className="min-w-0">
                  <p className="text-sm font-medium text-[#1F2329]">
                    {sessionDeviceLabel(session.userAgent)}
                    {session.current && <span className="ml-2 inline-flex items-center gap-1 text-xs text-[#3370FF]"><span className="flat-status-dot bg-[#3370FF]" aria-hidden="true" />当前设备</span>}
                  </p>
                  <p className="mt-1 text-xs text-[#646A73]">
                    登录时间 {new Date(session.createdAt).toLocaleString('zh-CN')} · 到期 {new Date(session.expiresAt).toLocaleString('zh-CN')}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => void handleRevokeSession(session)}
                  disabled={revokingSessionId === session.id}
                  className={`inline-flex min-h-10 items-center justify-center gap-1.5 rounded-md border px-3 py-2 text-sm transition-transform active:scale-95 disabled:opacity-50 ${
                    session.current
                      ? 'border-[#D0D3D6] text-[#646A73] hover:bg-[#F2F3F5]'
                      : 'border-[#F8C4C2] text-[#C92A2A] hover:bg-[#FFF2F1]'
                  }`}
                >
                  {session.current
                    ? <><LogOut className="h-4 w-4" aria-hidden="true" />退出当前会话</>
                    : <><Trash2 className="h-4 w-4" aria-hidden="true" />{revokingSessionId === session.id ? '撤销中…' : '撤销'}</>}
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="py-6" aria-labelledby="password-title">
        <h2 id="password-title" className="mb-1 flex items-center gap-2 text-base font-semibold text-[#1F2329]">
          <KeyRound className="h-4 w-4 text-[#3370FF]" aria-hidden="true" />修改密码
        </h2>
        <p className="mb-5 text-sm text-[#646A73]">为保障安全，修改密码需通过当前邮箱验证</p>

        <div className="space-y-4">
          <div>
            <label htmlFor="profile-code" className="mb-1.5 block text-sm font-medium text-[#1F2329]">邮箱验证码</label>
            <div className="flex items-start gap-2">
              <div className="relative min-w-0 flex-1">
                <ShieldCheck className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                <input id="profile-code" type="text" value={code} onChange={event => setCode(event.target.value)} placeholder="请输入 6 位验证码" maxLength={6} autoComplete="one-time-code"
                  className="flat-input pl-10 tracking-widest" />
              </div>
              <button type="button" onClick={() => void handleSendCode()} disabled={sending || cooldown > 0}
                className="flat-btn-primary shrink-0 whitespace-nowrap px-3 disabled:cursor-not-allowed disabled:opacity-50">
                {sending ? (
                  <span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />
                ) : (
                  <Send className="h-4 w-4" aria-hidden="true" />
                )}
                {cooldown > 0 ? `${cooldown}s` : '发送验证码'}
              </button>
            </div>
          </div>
          <div>
            <label htmlFor="profile-new-password" className="mb-1.5 block text-sm font-medium text-[#1F2329]">新密码</label>
            <PasswordInput id="profile-new-password" value={newPassword} onChange={setNewPassword} placeholder="至少 6 位" autoComplete="new-password" />
          </div>
          <div>
            <label htmlFor="profile-confirm-password" className="mb-1.5 block text-sm font-medium text-[#1F2329]">确认新密码</label>
            <PasswordInput id="profile-confirm-password" value={confirmPassword} onChange={setConfirmPassword} placeholder="再次输入新密码" autoComplete="new-password" />
          </div>

          {pwInfo && (
            <div className="flex items-start gap-2 rounded-md border border-[#E8F0FF] bg-[#F5F8FF] px-3 py-2 text-sm text-[#245BDB]" role="status" aria-live="polite">
              <Mail className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />{pwInfo}
            </div>
          )}
          {pwError && (
            <div className="flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]" role="alert" aria-live="assertive">
              <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />{pwError}
            </div>
          )}
          {pwSuccess && (
            <div className="flex items-start gap-2 rounded-md border border-[#D6F5D0] bg-[#F2FCF0] px-3 py-2 text-sm text-[#1E7E34]" role="status" aria-live="polite">
              <Check className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />{pwSuccess}
            </div>
          )}

          <button type="button" onClick={() => void handleChangePassword()} disabled={changing}
            className="inline-flex min-h-11 items-center gap-1.5 rounded-md bg-[#3370FF] px-4 py-2 text-sm text-white transition-colors hover:bg-[#245BDB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 disabled:cursor-not-allowed disabled:opacity-60">
            {changing ? (
              <><span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />提交中…</>
            ) : (
              <><KeyRound className="h-4 w-4" aria-hidden="true" />确认修改密码</>
            )}
          </button>
        </div>
      </section>
    </div>
  );
}
