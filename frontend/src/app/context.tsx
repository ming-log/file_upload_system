import React, {
  createContext, useCallback, useContext, useEffect, useMemo, useRef, useState,
} from 'react';
import { useLocation, useNavigate } from 'react-router';
import type {
  AuthUser, User, Class, ClassSummary, Student, Course, Assignment, Submission,
  Page, PageDataState, SessionStatus, UserWriteInput, StudentWriteInput,
} from './types';
import {
  AUTH_EXPIRED_EVENT, ApiError, setToken, getToken, isAuthExpiredError,
  authApi, meApi, usersApi, classesApi, studentsApi, coursesApi, assignmentsApi, submissionsApi,
  overviewApi, type BatchResult, type MeProfile, type SubmitAssignmentOptions,
} from './api';
import { logoutNotice, revokeCurrentSession } from './session';

const CURRENT_USER_KEY = 'currentUser';
const AUTH_EXPIRED_MESSAGE = '登录状态已过期，请重新登录';

type ResourceKey = 'users' | 'classes' | 'students' | 'courses' | 'assignments' | 'submissions' | 'student-learning';

interface ResourceRequest {
  key: ResourceKey;
  classId?: string;
}

interface ResourcePayload {
  users?: User[];
  classes?: ClassSummary[];
  students?: Student[];
  courses?: Course[];
  assignments?: Assignment[];
  submissions?: Submission[];
}

export function resourceCacheKey(resource: ResourceRequest): string {
  return resource.classId ? `${resource.key}:${resource.classId}` : resource.key;
}

/** 只保留当前班级名册标记；离开或切换到另一班时必须重新读取。 */
export class ClassRosterSelection {
  private activeClassId: string | null = null;

  enter(classId: string): boolean {
    if (this.activeClassId === classId) return false;
    this.activeClassId = classId;
    return true;
  }

  leave(): boolean {
    if (this.activeClassId === null) return false;
    this.activeClassId = null;
    return true;
  }

  get currentClassId(): string | null {
    return this.activeClassId;
  }
}

export function invalidateClassStudentResources(loaded: Set<string>): void {
  for (const key of loaded) {
    if (key.startsWith('students:')) loaded.delete(key);
  }
}

const EMPTY_PAGE_STATE: PageDataState = {
  status: 'idle',
  error: null,
  refreshing: false,
  refreshError: null,
};

function loadCachedUser(): AuthUser | null {
  try {
    const raw = localStorage.getItem(CURRENT_USER_KEY);
    return raw ? JSON.parse(raw) as AuthUser : null;
  } catch {
    return null;
  }
}

function persistUser(user: AuthUser | null) {
  if (user) localStorage.setItem(CURRENT_USER_KEY, JSON.stringify(user));
  else localStorage.removeItem(CURRENT_USER_KEY);
}

function profileToAuthUser(profile: MeProfile): AuthUser {
  return {
    id: profile.id,
    role: profile.role,
    account: profile.account,
    name: profile.name,
    email: profile.email,
    avatar: profile.avatar,
    emailVerified: profile.emailVerified,
    studentId: profile.studentId,
    classId: profile.classId,
    school: profile.school,
    className: profile.className,
  };
}

function initialPageFor(user: AuthUser | null): Page {
  if (!user) return 'login';
  if (user.role === 'admin') return 'users';
  if (user.role === 'teacher') return 'classes';
  return 'my-assignments';
}

function pageFromPath(pathname: string): Page | null {
  if (pathname === '/login') return 'login';
  if (pathname === '/users') return 'users';
  if (pathname === '/archives') return 'archives';
  if (pathname === '/classes') return 'classes';
  if (/^\/classes\/[^/]+\/?$/.test(pathname)) return 'class-detail';
  if (pathname === '/courses') return 'courses';
  if (pathname === '/assignments' || /^\/assignments\/[^/]+\/submissions\/?$/.test(pathname)) {
    return 'assignments';
  }
  if (pathname === '/my-assignments') return 'my-assignments';
  if (pathname === '/profile') return 'profile';
  return null;
}

function classIdFromRoute(pathname: string, search: string): string | null {
  const match = /^\/classes\/([^/]+)\/?$/.exec(pathname);
  if (match) {
    try { return decodeURIComponent(match[1]); } catch { return match[1]; }
  }
  return new URLSearchParams(search).get('classId');
}

function assignmentIdFromRoute(pathname: string, search: string): string | null {
  const match = /^\/assignments\/([^/]+)\/submissions\/?$/.exec(pathname);
  if (match) {
    try { return decodeURIComponent(match[1]); } catch { return match[1]; }
  }
  return new URLSearchParams(search).get('assignment');
}

function pagePath(page: Page, opts?: { classId?: string; assignmentId?: string }): string {
  switch (page) {
    case 'users': return '/users';
    case 'archives': return '/archives';
    case 'classes': return '/classes';
    case 'class-detail':
      return opts?.classId ? `/classes/${encodeURIComponent(opts.classId)}` : '/classes';
    case 'courses':
      return opts?.classId ? `/courses?classId=${encodeURIComponent(opts.classId)}` : '/courses';
    case 'assignments':
      return opts?.assignmentId
        ? `/assignments/${encodeURIComponent(opts.assignmentId)}/submissions`
        : '/assignments';
    case 'my-assignments': return '/my-assignments';
    case 'profile': return '/profile';
    default: return '/login';
  }
}

function canAccessPage(user: AuthUser, page: Page): boolean {
  if (page === 'profile') return true;
  if (user.role === 'admin') {
    return page === 'users' || page === 'archives' || page === 'classes' || page === 'class-detail'
      || page === 'courses' || page === 'assignments';
  }
  if (user.role === 'teacher') {
    return page === 'classes' || page === 'class-detail' || page === 'courses' || page === 'assignments';
  }
  return page === 'my-assignments';
}

function resourcesForPage(page: Page, classId?: string | null): ResourceRequest[] {
  switch (page) {
    case 'users': return [{ key: 'users' }];
    case 'archives': return [];
    case 'classes': return [{ key: 'classes' }];
    case 'class-detail':
      return classId ? [{ key: 'classes' }, { key: 'students', classId }] : [{ key: 'classes' }];
    case 'courses': return [{ key: 'classes' }, { key: 'courses' }, { key: 'assignments' }];
    case 'assignments': return [{ key: 'classes' }, { key: 'courses' }, { key: 'assignments' }];
    case 'my-assignments': return [{ key: 'student-learning' }];
    default: return [];
  }
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof ApiError ? (error.message || fallback) : fallback;
}

function throwValidation(message: string, code: string): never {
  throw new ApiError(400, message, code);
}

function mergeBatchFailures(
  originalRows: Array<{ password?: string; studentId?: string }>,
  validIndexes: number[],
  backend: BatchResult,
  localFailures: BatchResult['failures'],
): BatchResult {
  const mapped = backend.failures.map(failure => {
    if (typeof failure.row_id === 'number' && validIndexes[failure.row_id] !== undefined) {
      return { ...failure, row_id: validIndexes[failure.row_id] };
    }
    return failure;
  });
  const failures = [...localFailures, ...mapped].sort((a, b) => {
    if (typeof a.row_id === 'number' && typeof b.row_id === 'number') return a.row_id - b.row_id;
    return String(a.row_id).localeCompare(String(b.row_id), 'zh-CN');
  });
  return {
    success_count: backend.success_count,
    failure_count: localFailures.length + backend.failure_count,
    failures,
  };
}

interface AppContextType {
  currentUser: AuthUser | null;
  users: User[];
  classes: Class[];
  classSummaries: ClassSummary[];
  students: Student[];
  courses: Course[];
  assignments: Assignment[];
  submissions: Submission[];
  currentPage: Page;
  selectedClassId: string | null;
  selectedAssignmentId: string | null;
  loading: boolean;
  sessionStatus: SessionStatus;
  sessionError: string | null;
  sessionNotice: string | null;
  pageDataState: PageDataState;
  retrySession: () => void;
  retryPage: () => Promise<void>;
  dismissRefreshError: () => void;

  login: (account: string, password: string, captchaId?: string, captcha?: string) => Promise<boolean>;
  loginStudent: (school: string, studentId: string, password: string, captchaId?: string, captcha?: string) => Promise<boolean>;
  loginTeacher: (account: string, password: string) => Promise<boolean>;
  setCurrentUser: (user: AuthUser) => void;
  onEmailVerified: (user: AuthUser) => Promise<void>;
  logout: () => Promise<void>;
  navigate: (page: Page, opts?: { classId?: string; assignmentId?: string }) => void;

  addUser: (u: Omit<User, 'id' | 'createdAt'>) => Promise<void>;
  updateUser: (u: User) => Promise<void>;
  deleteUser: (id: string) => Promise<void>;
  bulkAddUsers: (rows: Omit<User, 'id' | 'createdAt'>[]) => Promise<BatchResult>;

  addClass: (c: Omit<Class, 'id' | 'createdAt' | 'teacherId'>) => Promise<void>;
  updateClass: (c: Class) => Promise<void>;
  deleteClass: (id: string) => Promise<void>;

  addStudent: (s: Omit<Student, 'id'>) => Promise<void>;
  updateStudent: (s: Student) => Promise<void>;
  deleteStudent: (id: string) => Promise<void>;
  bulkAddStudents: (rows: Omit<Student, 'id'>[], classId: string) => Promise<BatchResult>;

  addCourse: (c: Omit<Course, 'id' | 'createdAt' | 'teacherId'>) => Promise<void>;
  updateCourse: (c: Course) => Promise<void>;
  deleteCourse: (id: string) => Promise<void>;

  addAssignment: (a: Omit<Assignment, 'id' | 'createdAt'>) => Promise<void>;
  updateAssignment: (a: Assignment) => Promise<void>;
  deleteAssignment: (id: string) => Promise<void>;

  submitAssignment: (
    assignmentId: string,
    files: File[],
    comment: string,
    options?: SubmitAssignmentOptions,
  ) => Promise<Submission>;
}

const AppContext = createContext<AppContextType | null>(null);

export function AppProvider({ children }: { children: React.ReactNode }) {
  const location = useLocation();
  const routerNavigate = useNavigate();
  const initialTokenRef = useRef(getToken());
  const [currentUser, setCurrentUserState] = useState<AuthUser | null>(
    () => initialTokenRef.current ? loadCachedUser() : null,
  );
  const [users, setUsers] = useState<User[]>([]);
  const [classes, setClasses] = useState<Class[]>([]);
  const [classSummaries, setClassSummaries] = useState<ClassSummary[]>([]);
  const [students, setStudents] = useState<Student[]>([]);
  const [courses, setCourses] = useState<Course[]>([]);
  const [assignments, setAssignments] = useState<Assignment[]>([]);
  const [submissions, setSubmissions] = useState<Submission[]>([]);
  const [sessionStatus, setSessionStatus] = useState<SessionStatus>(
    initialTokenRef.current ? 'checking' : 'anonymous',
  );
  const [sessionError, setSessionError] = useState<string | null>(null);
  const [sessionNotice, setSessionNotice] = useState<string | null>(null);
  const [sessionRetryNonce, setSessionRetryNonce] = useState(0);
  const [pageDataState, setPageDataState] = useState<PageDataState>(EMPTY_PAGE_STATE);

  const sessionEpochRef = useRef(0);
  const sessionAbortRef = useRef<AbortController | null>(null);
  const pageAbortRef = useRef<AbortController | null>(null);
  const refreshAbortRef = useRef<AbortController | null>(null);
  const pageRequestIdRef = useRef(0);
  const loadedResourcesRef = useRef<Set<string>>(new Set());
  const rosterSelectionRef = useRef(new ClassRosterSelection());
  const activeUserIdRef = useRef<string | null>(currentUser?.id ?? null);

  const requestedPage = pageFromPath(location.pathname);
  const selectedClassId = classIdFromRoute(location.pathname, location.search);
  const selectedAssignmentId = assignmentIdFromRoute(location.pathname, location.search);
  const currentPage: Page = useMemo(() => {
    if (!currentUser || !requestedPage || requestedPage === 'login') {
      return currentUser ? initialPageFor(currentUser) : 'login';
    }
    return canAccessPage(currentUser, requestedPage)
      ? requestedPage
      : initialPageFor(currentUser);
  }, [currentUser, requestedPage]);

  const resetCollections = useCallback(() => {
    pageRequestIdRef.current += 1;
    pageAbortRef.current?.abort();
    refreshAbortRef.current?.abort();
    loadedResourcesRef.current = new Set();
    rosterSelectionRef.current = new ClassRosterSelection();
    setUsers([]);
    setClasses([]);
    setClassSummaries([]);
    setStudents([]);
    setCourses([]);
    setAssignments([]);
    setSubmissions([]);
    setPageDataState(EMPTY_PAGE_STATE);
  }, []);

  const invalidateClassRoster = useCallback((classId: string) => {
    invalidateClassStudentResources(loadedResourcesRef.current);
    if (selectedClassId === classId) setStudents([]);
  }, [selectedClassId]);

  const commitAuthenticatedUser = useCallback((user: AuthUser) => {
    const identityChanged = activeUserIdRef.current !== user.id;
    if (identityChanged) resetCollections();
    activeUserIdRef.current = user.id;
    persistUser(user);
    setCurrentUserState(user);
    setSessionError(null);
    setSessionNotice(null);
    setSessionStatus('authenticated');
  }, [resetCollections]);

  const clearSession = useCallback((notice?: string) => {
    sessionEpochRef.current += 1;
    sessionAbortRef.current?.abort();
    resetCollections();
    setToken(null);
    persistUser(null);
    activeUserIdRef.current = null;
    setCurrentUserState(null);
    setSessionStatus('anonymous');
    setSessionError(null);
    setSessionNotice(notice ?? null);
    routerNavigate('/login', { replace: true });
  }, [resetCollections, routerNavigate]);

  // 会话恢复只以 /me 为准；缓存用户只用于避免启动时闪屏，不用于授权或取数。
  useEffect(() => {
    const token = getToken();
    if (!token) {
      persistUser(null);
      setCurrentUserState(null);
      setSessionStatus('anonymous');
      if (location.pathname !== '/login') routerNavigate('/login', { replace: true });
      return;
    }

    let active = true;
    const epoch = ++sessionEpochRef.current;
    const controller = new AbortController();
    sessionAbortRef.current?.abort();
    sessionAbortRef.current = controller;
    setSessionStatus('checking');
    setSessionError(null);

    meApi.get({ signal: controller.signal })
      .then(profile => {
        if (!active || epoch !== sessionEpochRef.current) return;
        const user = profileToAuthUser(profile);
        commitAuthenticatedUser(user);
        const pathPage = pageFromPath(window.location.pathname);
        if (!pathPage || pathPage === 'login' || !canAccessPage(user, pathPage)) {
          routerNavigate(pagePath(initialPageFor(user)), { replace: true });
        }
      })
      .catch(error => {
        if (!active || controller.signal.aborted || epoch !== sessionEpochRef.current) return;
        if (isAuthExpiredError(error)) {
          // 只有服务端明确判定会话无效才删除令牌。网络/503/504 等暂时故障必须保留
          // token 和当前站内目标，允许用户在原页面重试 /me。
          setToken(null);
          persistUser(null);
          resetCollections();
          setCurrentUserState(null);
          setSessionStatus('anonymous');
          setSessionNotice(AUTH_EXPIRED_MESSAGE);
          routerNavigate('/login', { replace: true });
          return;
        }
        setSessionError(errorMessage(error, '无法验证当前登录状态，请检查网络后重试'));
        setSessionStatus('error');
      });

    return () => {
      active = false;
      controller.abort();
    };
    // location/routerNavigate intentionally omitted: this is the one-time boot check,
    // while the deep link is read from window.location at completion time.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionRetryNonce, commitAuthenticatedUser, resetCollections]);

  useEffect(() => {
    const handleAuthExpired = () => clearSession(AUTH_EXPIRED_MESSAGE);
    window.addEventListener(AUTH_EXPIRED_EVENT, handleAuthExpired);
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, handleAuthExpired);
  }, [clearSession]);

  const fetchResource = useCallback(async (
    resource: ResourceRequest,
    signal: AbortSignal,
  ): Promise<ResourcePayload> => {
    switch (resource.key) {
      case 'users':
        return { users: await usersApi.list({ signal }) };
      case 'classes': {
        const data = await overviewApi.classSummary({ signal });
        return { classes: data.classes };
      }
      case 'students':
        if (!resource.classId) return { students: [] };
        return { students: await classesApi.listStudents(resource.classId, { signal }) };
      case 'courses':
        return { courses: await coursesApi.list({ signal }) };
      case 'assignments': {
        const data = await overviewApi.assignmentSummary({ signal });
        return { assignments: data.assignments };
      }
      case 'submissions':
        return { submissions: await submissionsApi.list({ signal }) };
      case 'student-learning': {
        const data = await overviewApi.studentAssignments({ signal });
        return {
          courses: data.courses,
          assignments: data.assignments,
          submissions: data.submissions,
        };
      }
    }
  }, []);

  const applyResourcePayload = useCallback((payload: ResourcePayload) => {
    if (payload.users !== undefined) setUsers(payload.users);
    if (payload.classes !== undefined) {
      setClasses(payload.classes);
      setClassSummaries(payload.classes);
    }
    if (payload.students !== undefined) setStudents(payload.students);
    if (payload.courses !== undefined) setCourses(payload.courses);
    if (payload.assignments !== undefined) setAssignments(payload.assignments);
    if (payload.submissions !== undefined) setSubmissions(payload.submissions);
  }, []);

  const loadCurrentPage = useCallback(async () => {
    if (!currentUser || sessionStatus !== 'authenticated') return;
    if (currentUser.role === 'student' && currentUser.emailVerified === false) {
      setPageDataState({ ...EMPTY_PAGE_STATE, status: 'idle' });
      return;
    }

    const requestId = ++pageRequestIdRef.current;
    pageAbortRef.current?.abort();
    if (currentPage === 'class-detail' && selectedClassId) {
      if (rosterSelectionRef.current.enter(selectedClassId)) {
        invalidateClassStudentResources(loadedResourcesRef.current);
        setStudents([]);
      }
    } else if (rosterSelectionRef.current.leave()) {
      // 单数组名册只允许服务于当前班级，离开详情后不保留可复用的已加载标记。
      invalidateClassStudentResources(loadedResourcesRef.current);
      setStudents([]);
    }
    const required = resourcesForPage(currentPage, selectedClassId);
    const missing = required.filter(resource => !loadedResourcesRef.current.has(resourceCacheKey(resource)));
    if (missing.length === 0) {
      setPageDataState(prev => ({
        ...prev,
        status: 'ready',
        error: null,
        refreshing: false,
        refreshError: null,
      }));
      return;
    }

    const controller = new AbortController();
    pageAbortRef.current = controller;
    setPageDataState(prev => ({
      ...prev,
      status: 'loading',
      error: null,
      refreshing: false,
      refreshError: null,
    }));

    try {
      const userAtStart = currentUser.id;
      const payloads = await Promise.all(
        missing.map(resource => fetchResource(resource, controller.signal)),
      );
      if (
        controller.signal.aborted
        || requestId !== pageRequestIdRef.current
        || activeUserIdRef.current !== userAtStart
      ) return;
      payloads.forEach(applyResourcePayload);
      missing.forEach(resource => loadedResourcesRef.current.add(resourceCacheKey(resource)));
      setPageDataState(prev => ({ ...prev, status: 'ready', error: null }));
    } catch (error) {
      if (controller.signal.aborted || requestId !== pageRequestIdRef.current) return;
      if (isAuthExpiredError(error)) return;
      setPageDataState(prev => ({
        ...prev,
        status: 'error',
        error: errorMessage(error, '页面数据加载失败，请稍后重试'),
        refreshing: false,
      }));
    }
  }, [applyResourcePayload, currentPage, currentUser, fetchResource, selectedClassId, sessionStatus]);

  useEffect(() => {
    void loadCurrentPage();
  }, [loadCurrentPage]);

  const refreshResources = useCallback(async (resources: ResourceRequest[]) => {
    if (resources.length === 0) return;
    refreshAbortRef.current?.abort();
    const controller = new AbortController();
    refreshAbortRef.current = controller;
    const userAtStart = activeUserIdRef.current;
    const pageAtStart = pageRequestIdRef.current;
    // 写入已成功，旧摘要先失去“已加载”资格；即使刷新失败，后续重试或切页也会重新取数。
    resources.forEach(resource => loadedResourcesRef.current.delete(resourceCacheKey(resource)));
    setPageDataState(prev => ({ ...prev, refreshing: true, refreshError: null }));
    try {
      const payloads = await Promise.all(
        resources.map(resource => fetchResource(resource, controller.signal)),
      );
      if (
        controller.signal.aborted
        || activeUserIdRef.current !== userAtStart
        || pageRequestIdRef.current !== pageAtStart
      ) return;
      payloads.forEach(applyResourcePayload);
      resources.forEach(resource => loadedResourcesRef.current.add(resourceCacheKey(resource)));
      setPageDataState(prev => ({ ...prev, refreshing: false, refreshError: null }));
    } catch (error) {
      if (controller.signal.aborted || pageRequestIdRef.current !== pageAtStart) return;
      if (isAuthExpiredError(error)) return;
      setPageDataState(prev => ({
        ...prev,
        refreshing: false,
        refreshError: `已保存，但列表刷新失败：${errorMessage(error, '请稍后重试')}`,
      }));
    }
  }, [applyResourcePayload, fetchResource]);

  const dismissRefreshError = useCallback(() => {
    setPageDataState(prev => ({ ...prev, refreshError: null }));
  }, []);

  const finishLogin = useCallback(async (res: { access_token: string }) => {
    const epoch = ++sessionEpochRef.current;
    sessionAbortRef.current?.abort();
    resetCollections();
    setToken(res.access_token);
    setSessionStatus('checking');
    setSessionError(null);
    try {
      const profile = await meApi.get();
      if (epoch !== sessionEpochRef.current) {
        throw new ApiError(0, '登录请求已被新的会话替代', 'SESSION_SUPERSEDED');
      }
      const user = profileToAuthUser(profile);
      commitAuthenticatedUser(user);
      routerNavigate(pagePath(initialPageFor(user)), { replace: true });
      return true;
    } catch (error) {
      if (epoch === sessionEpochRef.current) {
        if (isAuthExpiredError(error)) {
          setToken(null);
          persistUser(null);
          activeUserIdRef.current = null;
          setCurrentUserState(null);
          setSessionStatus('anonymous');
        } else {
          // 登录接口已签发 token，但后续 /me 因网络或服务端暂时错误未完成时，
          // 保留 token 并进入可重试的会话错误态，避免用户无谓地重新输入密码。
          setSessionError(errorMessage(error, '登录成功，但暂时无法验证登录状态，请重试'));
          setSessionStatus('error');
        }
      }
      throw error;
    }
  }, [commitAuthenticatedUser, resetCollections, routerNavigate]);

  const loginStudent = useCallback(async (
    school: string,
    studentId: string,
    password: string,
    captchaId?: string,
    captcha?: string,
  ): Promise<boolean> => {
    const res = await authApi.loginStudent(school, studentId, password, captchaId, captcha);
    return finishLogin(res);
  }, [finishLogin]);

  const loginTeacher = useCallback(async (account: string, password: string): Promise<boolean> => {
    const res = await authApi.loginTeacher(account, password);
    return finishLogin(res);
  }, [finishLogin]);

  const login = useCallback(
    (account: string, password: string, _captchaId?: string, _captcha?: string) =>
      loginTeacher(account, password),
    [loginTeacher],
  );

  const onEmailVerified = useCallback(async (verifiedUser: AuthUser) => {
    let user = verifiedUser;
    try {
      const profile = await meApi.get();
      if (!profile.emailVerified) {
        throw new ApiError(422, '邮箱尚未完成验证，请重试', 'EMAIL_NOT_VERIFIED');
      }
      user = profileToAuthUser(profile);
    } catch (error) {
      // 验证接口已成功且新令牌已写入；随后 /me 的网络/暂时故障不能误报为验证失败。
      if (isAuthExpiredError(error)) throw error;
      if (error instanceof ApiError && error.code === 'EMAIL_NOT_VERIFIED') throw error;
    }
    commitAuthenticatedUser(user);
    routerNavigate(pagePath(initialPageFor(user)), { replace: true });
  }, [commitAuthenticatedUser, routerNavigate]);

  const logout = useCallback(async () => {
    // 离线时必须仍清除本机凭证，但提示中明确服务器会话可能尚未撤销。
    const outcome = await revokeCurrentSession();
    clearSession(logoutNotice(outcome));
  }, [clearSession]);

  const navigate = useCallback((
    page: Page,
    opts?: { classId?: string; assignmentId?: string },
  ) => {
    if (!currentUser) {
      routerNavigate('/login');
      return;
    }
    if (!canAccessPage(currentUser, page)) {
      routerNavigate(pagePath(initialPageFor(currentUser)), { replace: true });
      return;
    }
    routerNavigate(pagePath(page, opts));
  }, [currentUser, routerNavigate]);

  const setCurrentUser = useCallback((user: AuthUser) => {
    if (activeUserIdRef.current !== user.id) resetCollections();
    activeUserIdRef.current = user.id;
    persistUser(user);
    setCurrentUserState(user);
  }, [resetCollections]);

  const retrySession = useCallback(() => {
    setSessionRetryNonce(value => value + 1);
  }, []);

  const requireInitialPassword = (
    password: string | undefined,
    message = '请为该人员设置至少 6 位的独立初始密码',
  ) => {
    const normalized = password?.trim() || '';
    if (normalized.length < 6) throwValidation(message, 'INVALID_INITIAL_PASSWORD');
    return normalized;
  };

  // ---- Users ----
  const addUser = useCallback(async (u: Omit<User, 'id' | 'createdAt'>) => {
    const password = requireInitialPassword(u.password);
    await usersApi.create({ ...u, password });
    await refreshResources([{ key: 'users' }]);
  }, [refreshResources]);

  const updateUser = useCallback(async (u: User) => {
    const payload: UserWriteInput = {
      role: u.role,
      account: u.account,
      name: u.name,
      email: u.email,
      ...(u.password?.trim()
        ? { password: requireInitialPassword(u.password, '新密码至少 6 位；留空则保留原密码') }
        : {}),
    };
    await usersApi.update(u.id, payload);
    await refreshResources([{ key: 'users' }]);
  }, [refreshResources]);

  const deleteUser = useCallback(async (id: string) => {
    await usersApi.remove(id);
    await refreshResources([{ key: 'users' }]);
  }, [refreshResources]);

  const bulkAddUsers = useCallback(async (
    rows: Omit<User, 'id' | 'createdAt'>[],
  ): Promise<BatchResult> => {
    const validIndexes: number[] = [];
    const localFailures: BatchResult['failures'] = [];
    const records: UserWriteInput[] = [];
    rows.forEach((row, index) => {
      const password = row.password?.trim() || '';
      if (password.length < 6) {
        localFailures.push({ row_id: index, reason: '初始密码至少 6 位，且不能使用统一默认密码' });
        return;
      }
      validIndexes.push(index);
      records.push({ ...row, password });
    });

    const backend = records.length > 0
      ? await usersApi.batch(records)
      : { success_count: 0, failure_count: 0, failures: [] };
    const result = mergeBatchFailures(rows, validIndexes, backend, localFailures);
    if (result.success_count > 0) await refreshResources([{ key: 'users' }]);
    return result;
  }, [refreshResources]);

  // ---- Classes ----
  const addClass = useCallback(async (c: Omit<Class, 'id' | 'createdAt' | 'teacherId'>) => {
    await classesApi.create({ school: c.school, grade: c.grade, major: c.major, logo: c.logo });
    await refreshResources([{ key: 'classes' }]);
  }, [refreshResources]);

  const updateClass = useCallback(async (c: Class) => {
    await classesApi.update(c.id, { school: c.school, grade: c.grade, major: c.major, logo: c.logo });
    await refreshResources([{ key: 'classes' }]);
  }, [refreshResources]);

  const deleteClass = useCallback(async (id: string) => {
    await classesApi.remove(id);
    invalidateClassRoster(id);
    const related: ResourceRequest[] = [
      { key: 'classes' },
      { key: 'students', classId: id },
      { key: 'courses' },
      { key: 'assignments' },
      { key: 'submissions' },
      { key: 'student-learning' },
    ];
    related.forEach(resource => loadedResourcesRef.current.delete(resourceCacheKey(resource)));
    await refreshResources([{ key: 'classes' }]);
  }, [invalidateClassRoster, refreshResources]);

  // ---- Students ----
  const addStudent = useCallback(async (s: Omit<Student, 'id'>) => {
    const password = requireInitialPassword(s.password);
    await classesApi.createStudent(s.classId, {
      studentId: s.studentId,
      name: s.name,
      email: s.email,
      password,
    });
    invalidateClassRoster(s.classId);
    await refreshResources([
      { key: 'classes' },
      { key: 'students', classId: s.classId },
    ]);
  }, [invalidateClassRoster, refreshResources]);

  const updateStudent = useCallback(async (s: Student) => {
    const payload: StudentWriteInput = {
      studentId: s.studentId,
      name: s.name,
      email: s.email,
      ...(s.password?.trim()
        ? { password: requireInitialPassword(s.password, '新密码至少 6 位；留空则保留原密码') }
        : {}),
    };
    await studentsApi.update(s.id, payload);
    const classId = s.classId || selectedClassId;
    if (classId) {
      invalidateClassRoster(classId);
      await refreshResources([
        { key: 'classes' },
        { key: 'students', classId },
      ]);
    } else {
      await refreshResources([{ key: 'classes' }]);
    }
  }, [invalidateClassRoster, refreshResources, selectedClassId]);

  const deleteStudent = useCallback(async (id: string) => {
    await studentsApi.remove(id);
    if (selectedClassId) {
      invalidateClassRoster(selectedClassId);
      await refreshResources([
        { key: 'classes' },
        { key: 'students', classId: selectedClassId },
      ]);
    } else {
      await refreshResources([{ key: 'classes' }]);
    }
  }, [invalidateClassRoster, refreshResources, selectedClassId]);

  const bulkAddStudents = useCallback(async (
    rows: Omit<Student, 'id'>[],
    classId: string,
  ): Promise<BatchResult> => {
    const validIndexes: number[] = [];
    const localFailures: BatchResult['failures'] = [];
    const records: StudentWriteInput[] = [];
    rows.forEach((row, index) => {
      const password = row.password?.trim() || '';
      if (password.length < 6) {
        localFailures.push({
          row_id: row.studentId || index,
          reason: '初始密码至少 6 位，且不能使用统一默认密码',
        });
        return;
      }
      validIndexes.push(index);
      records.push({
        studentId: row.studentId,
        name: row.name,
        email: row.email,
        password,
      });
    });

    const backend = records.length > 0
      ? await classesApi.batchStudents(classId, records)
      : { success_count: 0, failure_count: 0, failures: [] };
    const result = mergeBatchFailures(rows, validIndexes, backend, localFailures);
    if (result.success_count > 0) {
      invalidateClassRoster(classId);
      await refreshResources([
        { key: 'classes' },
        { key: 'students', classId },
      ]);
    }
    return result;
  }, [invalidateClassRoster, refreshResources]);

  // ---- Courses ----
  const addCourse = useCallback(async (
    c: Omit<Course, 'id' | 'createdAt' | 'teacherId'>,
  ) => {
    await coursesApi.create({ semester: c.semester, name: c.name, classId: c.classId });
    await refreshResources([
      { key: 'classes' },
      { key: 'courses' },
      { key: 'assignments' },
    ]);
  }, [refreshResources]);

  const updateCourse = useCallback(async (c: Course) => {
    await coursesApi.update(c.id, { semester: c.semester, name: c.name, classId: c.classId });
    await refreshResources([
      { key: 'classes' },
      { key: 'courses' },
      { key: 'assignments' },
    ]);
  }, [refreshResources]);

  const deleteCourse = useCallback(async (id: string) => {
    await coursesApi.remove(id);
    await refreshResources([
      { key: 'classes' },
      { key: 'courses' },
      { key: 'assignments' },
      { key: 'submissions' },
    ]);
  }, [refreshResources]);

  // ---- Assignments ----
  const addAssignment = useCallback(async (a: Omit<Assignment, 'id' | 'createdAt'>) => {
    await assignmentsApi.create({
      title: a.title,
      content: a.content,
      courseId: a.courseId,
      allowedFileTypes: a.allowedFileTypes,
      maxFileSizeMB: a.maxFileSizeMB,
      deadline: a.deadline,
    });
    await refreshResources([
      { key: 'classes' },
      { key: 'assignments' },
    ]);
  }, [refreshResources]);

  const updateAssignment = useCallback(async (a: Assignment) => {
    await assignmentsApi.update(a.id, {
      title: a.title,
      content: a.content,
      courseId: a.courseId,
      allowedFileTypes: a.allowedFileTypes,
      maxFileSizeMB: a.maxFileSizeMB,
      deadline: a.deadline,
    });
    await refreshResources([
      { key: 'classes' },
      { key: 'assignments' },
    ]);
  }, [refreshResources]);

  const deleteAssignment = useCallback(async (id: string) => {
    await assignmentsApi.remove(id);
    await refreshResources([
      { key: 'classes' },
      { key: 'assignments' },
      { key: 'submissions' },
    ]);
  }, [refreshResources]);

  // ---- Submissions ----
  const submitAssignment = useCallback(async (
    assignmentId: string,
    files: File[],
    comment: string,
    options?: SubmitAssignmentOptions,
  ): Promise<Submission> => {
    const submission = await submissionsApi.submit(assignmentId, files, comment, options);
    setSubmissions(prev => {
      const remaining = prev.filter(item => !(
        item.assignmentId === submission.assignmentId && item.studentId === submission.studentId
      ));
      return [...remaining, submission];
    });
    loadedResourcesRef.current.add('submissions');
    return submission;
  }, []);

  const retryPage = useCallback(async () => {
    if (!currentUser) return;
    resourcesForPage(currentPage, selectedClassId)
      .forEach(resource => loadedResourcesRef.current.delete(resourceCacheKey(resource)));
    setPageDataState(prev => ({ ...prev, status: 'idle', error: null, refreshError: null }));
    await loadCurrentPage();
  }, [currentPage, currentUser, loadCurrentPage, selectedClassId]);

  const loading = pageDataState.status === 'loading';

  return (
    <AppContext.Provider value={{
      currentUser, users, classes, classSummaries, students, courses, assignments, submissions,
      currentPage, selectedClassId, selectedAssignmentId, loading,
      sessionStatus, sessionError, sessionNotice, pageDataState,
      retrySession, retryPage, dismissRefreshError,
      login, loginStudent, loginTeacher, setCurrentUser, onEmailVerified, logout, navigate,
      addUser, updateUser, deleteUser, bulkAddUsers,
      addClass, updateClass, deleteClass,
      addStudent, updateStudent, deleteStudent, bulkAddStudents,
      addCourse, updateCourse, deleteCourse,
      addAssignment, updateAssignment, deleteAssignment,
      submitAssignment,
    }}>
      {children}
    </AppContext.Provider>
  );
}

export function useApp() {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp must be used within AppProvider');
  return ctx;
}
