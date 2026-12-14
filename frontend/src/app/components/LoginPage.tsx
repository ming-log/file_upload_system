import { useCallback, useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import {
  User, AlertCircle, ShieldCheck, RefreshCw, GraduationCap, School, WifiOff,
} from 'lucide-react';
import { useApp } from '../context';
import { authApi, ApiError } from '../api';
import { PasswordInput } from './ui/PasswordInput';
import { cooldownText, rateLimitMessage, retryAfterSeconds } from '../session';
import { AnimatedCharacters } from './ui/animated-characters';
import { EASE_OUT, SPRING_SNAPPY } from './ui/motion-primitives';

type LoginMode = 'student' | 'teacher';
type LoginField = 'school' | 'studentId' | 'account' | 'password' | 'captcha';

export function LoginPage() {
  const { loginStudent, loginTeacher, sessionNotice } = useApp();
  const [mode, setMode] = useState<LoginMode>('student');

  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [errorField, setErrorField] = useState<LoginField | null>(null);
  const [loading, setLoading] = useState(false);
  const [isTyping, setIsTyping] = useState(false);
  const [showPassword, setShowPassword] = useState(false);

  const [schools, setSchools] = useState<string[]>([]);
  const [schoolsStatus, setSchoolsStatus] = useState<'loading' | 'ready' | 'error'>('loading');
  const [school, setSchool] = useState('');
  const [studentId, setStudentId] = useState('');
  const [captcha, setCaptcha] = useState('');
  const [captchaId, setCaptchaId] = useState('');
  const [captchaImage, setCaptchaImage] = useState('');
  const [captchaStatus, setCaptchaStatus] = useState<'loading' | 'ready' | 'error'>('loading');
  const [captchaError, setCaptchaError] = useState('');
  const [captchaCooldown, setCaptchaCooldown] = useState(0);
  const [loginCooldown, setLoginCooldown] = useState(0);
  const [account, setAccount] = useState('');

  const schoolRef = useRef<HTMLSelectElement>(null);
  const studentIdRef = useRef<HTMLInputElement>(null);
  const accountRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const captchaRef = useRef<HTMLInputElement>(null);
  const schoolsAbortRef = useRef<AbortController | null>(null);
  const captchaAbortRef = useRef<AbortController | null>(null);
  const captchaRequestIdRef = useRef(0);

  const loadSchools = useCallback(async () => {
    schoolsAbortRef.current?.abort();
    const controller = new AbortController();
    schoolsAbortRef.current = controller;
    setSchoolsStatus('loading');
    try {
      const result = await authApi.schools({ signal: controller.signal });
      if (controller.signal.aborted) return;
      setSchools(result);
      setSchool(current => current || (result.length === 1 ? result[0] : ''));
      setSchoolsStatus('ready');
    } catch {
      if (controller.signal.aborted) return;
      setSchools([]);
      setSchoolsStatus('error');
    }
  }, []);

  const refreshCaptcha = useCallback(async () => {
    const requestId = ++captchaRequestIdRef.current;
    captchaAbortRef.current?.abort();
    const controller = new AbortController();
    captchaAbortRef.current = controller;
    setCaptcha('');
    setCaptchaId('');
    setCaptchaImage('');
    setCaptchaStatus('loading');
    setCaptchaError('');
    try {
      const result = await authApi.captcha({ signal: controller.signal });
      if (controller.signal.aborted || requestId !== captchaRequestIdRef.current) return;
      setCaptchaId(result.captchaId);
      setCaptchaImage(result.image);
      setCaptchaStatus('ready');
      setCaptchaCooldown(0);
    } catch (error) {
      if (controller.signal.aborted || requestId !== captchaRequestIdRef.current) return;
      setCaptchaStatus('error');
      if (error instanceof ApiError && error.code === 'RATE_LIMITED') {
        setCaptchaCooldown(retryAfterSeconds(error));
        setCaptchaError(rateLimitMessage(error, '验证码刷新'));
      } else {
        setCaptchaError('验证码加载失败，请点击右侧“刷新验证码”重试');
      }
    }
  }, []);

  useEffect(() => {
    void loadSchools();
    void refreshCaptcha();
    return () => {
      schoolsAbortRef.current?.abort();
      captchaAbortRef.current?.abort();
    };
  }, [loadSchools, refreshCaptcha]);

  useEffect(() => {
    if (loginCooldown <= 0) return;
    const timer = window.setTimeout(() => setLoginCooldown(value => Math.max(0, value - 1)), 1000);
    return () => window.clearTimeout(timer);
  }, [loginCooldown]);

  useEffect(() => {
    if (captchaCooldown <= 0) return;
    const timer = window.setTimeout(() => setCaptchaCooldown(value => Math.max(0, value - 1)), 1000);
    return () => window.clearTimeout(timer);
  }, [captchaCooldown]);

  const clearError = () => {
    setError('');
    setErrorField(null);
  };

  const fail = (field: LoginField, message: string) => {
    setError(message);
    setErrorField(field);
    window.requestAnimationFrame(() => {
      const target = field === 'school' ? schoolRef.current
        : field === 'studentId' ? studentIdRef.current
          : field === 'account' ? accountRef.current
            : field === 'password' ? passwordRef.current
              : captchaRef.current;
      target?.focus();
    });
  };

  const switchMode = (nextMode: LoginMode) => {
    if (nextMode === mode) return;
    setMode(nextMode);
    clearError();
    setPassword('');
    setShowPassword(false);
    setCaptcha('');
    if (nextMode === 'student' && (!captchaId || captchaStatus === 'error')) {
      void refreshCaptcha();
    }
  };

  const handleLoginError = (err: unknown) => {
    if (err instanceof ApiError) {
      if (err.code === 'INVALID_CAPTCHA') {
        fail('captcha', '验证码错误或已过期，请重新输入');
        void refreshCaptcha();
      } else if (err.code === 'INVALID_CREDENTIALS' || err.status === 401) {
        fail('password', mode === 'student'
          ? '学校、学号或密码错误，请重试'
          : '账号或密码错误，请重试');
        if (mode === 'student') void refreshCaptcha();
      } else if (err.code === 'PASSWORD_RESET_REQUIRED') {
        fail('password', '该账号需要重置密码，请联系老师');
        if (mode === 'student') void refreshCaptcha();
      } else if (err.code === 'RATE_LIMITED') {
        const retry = retryAfterSeconds(err, 30);
        setLoginCooldown(retry);
        fail(mode === 'student' ? 'captcha' : 'password',
          `${err.message || rateLimitMessage(err, '登录')}（${cooldownText(retry)}）`);
        if (mode === 'student') void refreshCaptcha();
      } else {
        fail(mode === 'student' ? 'captcha' : 'password', err.message || '登录失败，请重试');
        if (mode === 'student') void refreshCaptcha();
      }
    } else {
      fail(mode === 'student' ? 'captcha' : 'password', '登录失败，请重试');
    }
  };

  const handleStudentSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!school) { fail('school', '请选择学校'); return; }
    if (!studentId.trim()) { fail('studentId', '请输入学号'); return; }
    if (!password) { fail('password', '请输入密码'); return; }
    if (!captcha.trim()) { fail('captcha', '请输入验证码'); return; }
    if (captchaStatus !== 'ready' || !captchaId) {
      fail('captcha', '验证码尚未加载，请先刷新验证码');
      return;
    }
    setLoading(true);
    clearError();
    try {
      await loginStudent(school, studentId.trim(), password, captchaId, captcha.trim());
    } catch (err) {
      handleLoginError(err);
    } finally {
      setLoading(false);
    }
  };

  const handleTeacherSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!account.trim()) { fail('account', '请输入账号'); return; }
    if (!password) { fail('password', '请输入密码'); return; }
    setLoading(true);
    clearError();
    try {
      await loginTeacher(account.trim(), password);
    } catch (err) {
      handleLoginError(err);
    } finally {
      setLoading(false);
    }
  };

  const describedBy = error ? 'login-error' : undefined;
  const inputClass = 'flat-input pl-10 pr-3';
  const typingHandlers = {
    onFocus: () => setIsTyping(true),
    onBlur: () => setIsTyping(false),
  };
  const loginDisabled = loading
    || loginCooldown > 0
    || (mode === 'student' && (captchaStatus !== 'ready' || !captchaId));

  const ErrorMessage = () => error ? (
    <div id="login-error" role="alert" aria-live="assertive" className="flex items-start gap-2 rounded-md border border-[#F8C4C2] bg-[#FFF2F1] px-3 py-2 text-sm text-[#C92A2A]">
      <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />
      <span>{error}</span>
    </div>
  ) : null;

  return (
    <div className="grid min-h-screen overflow-hidden bg-white lg:grid-cols-[minmax(0,1.05fr)_minmax(440px,0.95fr)]">
      <div className="relative hidden overflow-hidden border-r border-[#EFF0F1] bg-[#F5F6F7] lg:flex">
        <div className="relative z-10 flex w-full flex-col justify-between p-10 xl:p-12">
          <div className="inline-flex items-center gap-3">
            <div className="flex h-12 w-12 items-center justify-center overflow-hidden rounded-lg border border-[#DEE0E3] bg-white">
              <img src="/logo-128.webp" alt="" className="h-full w-full object-contain" />
            </div>
            <div>
              <p className="text-lg font-semibold text-[#1F2329]">作业提交系统</p>
              <p className="text-sm text-[#8F959E]">作业提交与教学管理</p>
            </div>
          </div>

          <div className="absolute inset-0 z-10 flex items-center justify-center">
            <div className="relative scale-[0.78] xl:scale-90 2xl:scale-100">
              <AnimatedCharacters
                isTyping={isTyping}
                showPassword={showPassword}
                passwordLength={password.length}
              />
            </div>
          </div>
        </div>
      </div>

      <div className="relative flex min-h-screen items-center justify-center overflow-y-auto bg-white px-4 py-6 sm:px-6 lg:p-10">
        <div className="relative z-10 w-full max-w-[400px]">
          <div className="mb-4 flex justify-center lg:hidden">
            <div className="flex items-center gap-3">
              <div className="h-11 w-11 overflow-hidden rounded-lg border border-[#DEE0E3] bg-white">
                <img src="/logo-128.webp" alt="" className="h-full w-full object-contain" />
              </div>
              <div>
                <p className="text-lg font-semibold text-[#1F2329]">作业提交系统</p>
                <p className="text-xs text-[#8F959E]">作业提交与教学管理</p>
              </div>
            </div>
          </div>

          <div className="mb-6 hidden text-left lg:block">
            <h1 className="text-[28px] font-semibold tracking-[-0.02em] text-[#1F2329]">登录</h1>
            <p className="mt-1 text-sm text-[#8F959E]">学生 / 教师与管理员</p>
          </div>

          <div className="bg-white py-1">
            <div className="mb-6 flex gap-1 rounded-md bg-[#F5F6F7] p-1" role="tablist" aria-label="登录身份">
              <button
                type="button"
                role="tab"
                id="student-tab"
                aria-selected={mode === 'student'}
                aria-controls="student-login-panel"
                onClick={() => switchMode('student')}
                className={`relative flex min-h-11 flex-1 items-center justify-center gap-1.5 overflow-hidden rounded-md text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 ${
                  mode === 'student' ? 'font-medium text-[#3370FF]' : 'text-[#646A73] hover:text-[#1F2329]'
                }`}
              >
                {mode === 'student' && (
                  <motion.span
                    layoutId="login-mode-pill"
                    className="absolute inset-0 rounded-md bg-white"
                    transition={SPRING_SNAPPY}
                    aria-hidden="true"
                  />
                )}
                <GraduationCap className="relative z-10 h-4 w-4" aria-hidden="true" />
                <span className="relative z-10">学生</span>
              </button>
              <button
                type="button"
                role="tab"
                id="teacher-tab"
                aria-selected={mode === 'teacher'}
                aria-controls="teacher-login-panel"
                onClick={() => switchMode('teacher')}
                className={`relative flex min-h-11 flex-1 items-center justify-center gap-1.5 overflow-hidden rounded-md text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 ${
                  mode === 'teacher' ? 'font-medium text-[#3370FF]' : 'text-[#646A73] hover:text-[#1F2329]'
                }`}
              >
                {mode === 'teacher' && (
                  <motion.span
                    layoutId="login-mode-pill"
                    className="absolute inset-0 rounded-md bg-white"
                    transition={SPRING_SNAPPY}
                    aria-hidden="true"
                  />
                )}
                <User className="relative z-10 h-4 w-4" aria-hidden="true" />
                <span className="relative z-10">教师与管理员</span>
              </button>
            </div>

            {sessionNotice && (
              <div className="mb-4 rounded-md border border-[#FFE2C2] bg-[#FFF7ED] px-3 py-2 text-sm text-[#B25E09]" role="status">
                {sessionNotice}
              </div>
            )}

            <AnimatePresence mode="wait" initial={false}>
              {mode === 'student' ? (
              <motion.form
                key="student-login-panel"
                id="student-login-panel"
                role="tabpanel"
                aria-labelledby="student-tab"
                onSubmit={handleStudentSubmit}
                className="space-y-3.5"
                initial={{ opacity: 0, y: 4 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -3 }}
                transition={{ duration: 0.16, ease: EASE_OUT }}
                noValidate
              >
                <div>
                  <label htmlFor="login-school" className="mb-1.5 block text-sm font-medium text-[#1F2329]">学校 <span className="text-[#F54A45]">*</span></label>
                  <div className="relative">
                    <School className="pointer-events-none absolute left-3 top-1/2 z-10 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                    <select
                      ref={schoolRef}
                      id="login-school"
                      name="school"
                      value={school}
                      onChange={event => { setSchool(event.target.value); clearError(); }}
                      disabled={schoolsStatus !== 'ready' || schools.length === 0}
                      required
                      aria-invalid={errorField === 'school'}
                      aria-describedby={[describedBy, 'schools-status'].filter(Boolean).join(' ')}
                      {...typingHandlers}
                      className={`flat-select pl-10 pr-9`}
                    >
                      <option value="">{schoolsStatus === 'loading' ? '正在加载学校…' : '请选择学校'}</option>
                      {schools.map(item => <option key={item} value={item}>{item}</option>)}
                    </select>
                  </div>
                  <div id="schools-status" className="mt-1 text-xs" aria-live="polite">
                    {schoolsStatus === 'loading' && <span className="text-[#8F959E]">正在加载学校列表…</span>}
                    {schoolsStatus === 'error' && (
                      <span className="flex flex-wrap items-center gap-1 text-[#C92A2A]">
                        <WifiOff className="h-3.5 w-3.5" aria-hidden="true" />学校列表加载失败。
                        <button type="button" onClick={() => void loadSchools()} className="min-h-8 rounded px-1 font-medium underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20">重试</button>
                      </span>
                    )}
                    {schoolsStatus === 'ready' && schools.length === 0 && (
                      <span className="text-[#B25E09]">暂无可选学校，请联系老师创建班级</span>
                    )}
                  </div>
                </div>

                <div>
                  <label htmlFor="login-student-id" className="mb-1.5 block text-sm font-medium text-[#1F2329]">学号 <span className="text-[#F54A45]">*</span></label>
                  <div className="relative">
                    <User className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                    <input
                      ref={studentIdRef}
                      id="login-student-id"
                      name="studentId"
                      type="text"
                      value={studentId}
                      onChange={event => { setStudentId(event.target.value); clearError(); }}
                      placeholder="请输入学号"
                      autoComplete="username"
                      required
                      aria-invalid={errorField === 'studentId'}
                      aria-describedby={describedBy}
                      className={inputClass}
                      {...typingHandlers}
                    />
                  </div>
                </div>

                <div>
                  <label htmlFor="login-password" className="mb-1.5 block text-sm font-medium text-[#1F2329]">密码 <span className="text-[#F54A45]">*</span></label>
                  <PasswordInput
                    inputRef={passwordRef}
                    id="login-password"
                    name="password"
                    value={password}
                    onChange={value => { setPassword(value); clearError(); }}
                    placeholder="请输入密码"
                    autoComplete="current-password"
                    required
                    aria-invalid={errorField === 'password'}
                    aria-describedby={describedBy}
                    onFocus={() => setIsTyping(true)}
                    onBlur={() => setIsTyping(false)}
                    onVisibleChange={setShowPassword}
                  />
                </div>

                <div>
                  <label htmlFor="login-captcha" className="mb-1.5 block text-sm font-medium text-[#1F2329]">验证码 <span className="text-[#F54A45]">*</span></label>
                  <div className="flex items-start gap-2">
                    <div className="relative min-w-0 flex-1">
                      <ShieldCheck className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                      <input
                        ref={captchaRef}
                        id="login-captcha"
                        name="captcha"
                        type="text"
                        value={captcha}
                        onChange={event => { setCaptcha(event.target.value); clearError(); }}
                        placeholder="请输入图中字符"
                        autoComplete="off"
                        maxLength={8}
                        required
                        aria-invalid={errorField === 'captcha'}
                        aria-describedby={[describedBy, captchaStatus === 'error' ? 'captcha-status' : ''].filter(Boolean).join(' ') || undefined}
                        className={`${inputClass} uppercase tracking-widest`}
                        {...typingHandlers}
                      />
                    </div>
                    <button
                      type="button"
                      onClick={() => void refreshCaptcha()}
                      disabled={captchaCooldown > 0}
                      aria-label={captchaCooldown > 0 ? `${captchaCooldown} 秒后可刷新验证码` : '刷新验证码'}
                      aria-busy={captchaStatus === 'loading'}
                      className="relative flex h-11 w-[116px] flex-shrink-0 items-center justify-center overflow-hidden rounded-md border border-[#D0D3D6] bg-white transition-colors hover:border-[#8F959E] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      {captchaStatus === 'ready' && captchaImage ? (
                        <img src={captchaImage} alt="验证码图片" className="h-full w-full object-cover" />
                      ) : captchaStatus === 'loading' ? (
                        <RefreshCw className="h-5 w-5 animate-spin text-[#8F959E]" aria-hidden="true" />
                      ) : (
                        <span className="px-2 text-xs text-[#C92A2A]">
                          {captchaCooldown > 0 ? `${captchaCooldown}s 后刷新` : '点击刷新'}
                        </span>
                      )}
                    </button>
                  </div>
                  {captchaStatus === 'error' && (
                    <p id="captcha-status" className="mt-1 text-xs text-[#C92A2A]" role="alert">
                      {captchaError || '验证码加载失败，请点击右侧“刷新验证码”重试'}
                    </p>
                  )}
                </div>

                <ErrorMessage />

                <button
                  type="submit"
                  disabled={loginDisabled}
                  className="flat-btn-primary w-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-60"
                >
                  {loading ? (
                    <><span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />登录中…</>
                  ) : loginCooldown > 0 ? `${loginCooldown}s 后可登录` : '登录'}
                </button>
              </motion.form>
            ) : (
              <motion.form
                key="teacher-login-panel"
                id="teacher-login-panel"
                role="tabpanel"
                aria-labelledby="teacher-tab"
                onSubmit={handleTeacherSubmit}
                className="space-y-4"
                initial={{ opacity: 0, y: 4 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -3 }}
                transition={{ duration: 0.16, ease: EASE_OUT }}
                noValidate
              >
                <div>
                  <label htmlFor="login-account" className="mb-1.5 block text-sm font-medium text-[#1F2329]">账号 <span className="text-[#F54A45]">*</span></label>
                  <div className="relative">
                    <User className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
                    <input
                      ref={accountRef}
                      id="login-account"
                      name="account"
                      type="text"
                      value={account}
                      onChange={event => { setAccount(event.target.value); clearError(); }}
                      placeholder="请输入教师或管理员账号"
                      autoComplete="username"
                      required
                      aria-invalid={errorField === 'account'}
                      aria-describedby={describedBy}
                      className={inputClass}
                      {...typingHandlers}
                    />
                  </div>
                </div>
                <div>
                  <label htmlFor="login-password" className="mb-1.5 block text-sm font-medium text-[#1F2329]">密码 <span className="text-[#F54A45]">*</span></label>
                  <PasswordInput
                    inputRef={passwordRef}
                    id="login-password"
                    name="password"
                    value={password}
                    onChange={value => { setPassword(value); clearError(); }}
                    placeholder="请输入密码"
                    autoComplete="current-password"
                    required
                    aria-invalid={errorField === 'password'}
                    aria-describedby={describedBy}
                    onFocus={() => setIsTyping(true)}
                    onBlur={() => setIsTyping(false)}
                    onVisibleChange={setShowPassword}
                  />
                </div>

                <ErrorMessage />

                <button
                  type="submit"
                  disabled={loginDisabled}
                  className="flat-btn-primary w-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-60"
                >
                  {loading ? (
                    <><span className="h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />登录中…</>
                  ) : loginCooldown > 0 ? `${loginCooldown}s 后可登录` : '登录'}
                </button>
              </motion.form>
              )}
            </AnimatePresence>
          </div>

          <p className="mt-4 text-center text-xs leading-5 text-[#646A73]">
            {mode === 'student'
              ? '学生使用学校、学号与密码登录；首次登录需验证邮箱并设置新密码'
              : '教师与管理员使用账号密码登录'}
          </p>
          <p className="mt-1 text-center text-xs text-[#8F959E]">
            © {new Date().getFullYear()} 作业提交系统
          </p>
        </div>
      </div>
    </div>
  );
}
