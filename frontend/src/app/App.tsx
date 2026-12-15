import {
  Component, lazy, Suspense, type ErrorInfo, type ReactNode,
} from 'react';
import { BrowserRouter, Navigate, Route, Routes, useLocation } from 'react-router';
import { MotionConfig } from 'motion/react';
import { AlertTriangle, LoaderCircle, RefreshCw, WifiOff } from 'lucide-react';
import { AppProvider, useApp } from './context';
import { LoginPage } from './components/LoginPage';
import { EmailVerificationGate } from './components/student/EmailVerificationGate';
import { PageTransition } from './components/ui/motion-primitives';

const Layout = lazy(() => import('./components/Layout').then(module => ({ default: module.Layout })));
const UsersPage = lazy(() => import('./components/admin/UsersPage').then(module => ({ default: module.UsersPage })));
const ArchivesPage = lazy(() => import('./components/admin/ArchivesPage').then(module => ({ default: module.ArchivesPage })));
const ClassesPage = lazy(() => import('./components/teacher/ClassesPage').then(module => ({ default: module.ClassesPage })));
const ClassDetailPage = lazy(() => import('./components/teacher/ClassDetailPage').then(module => ({ default: module.ClassDetailPage })));
const CoursesPage = lazy(() => import('./components/teacher/CoursesPage').then(module => ({ default: module.CoursesPage })));
const AssignmentsPage = lazy(() => import('./components/teacher/AssignmentsPage').then(module => ({ default: module.AssignmentsPage })));
const MyAssignmentsPage = lazy(() => import('./components/student/MyAssignmentsPage').then(module => ({ default: module.MyAssignmentsPage })));
const ProfilePage = lazy(() => import('./components/ProfilePage').then(module => ({ default: module.ProfilePage })));

function homePath(role: string): string {
  if (role === 'admin') return '/users';
  if (role === 'teacher') return '/classes';
  return '/my-assignments';
}

function BrandMark({ compact = false }: { compact?: boolean }) {
  return (
    <div className="flex items-center justify-center gap-3" aria-label="作业提交系统">
      <div className={`${compact ? 'h-10 w-10' : 'h-14 w-14'} overflow-hidden rounded-lg border border-[#DEE0E3] bg-white`}>
        <img src="/logo-128.webp" alt="" className="h-full w-full object-contain" />
      </div>
      <div className="text-left">
        <p className="text-lg font-semibold text-[#1F2329]">作业提交系统</p>
        <p className="text-xs text-[#8F959E]">作业提交与教学管理</p>
      </div>
    </div>
  );
}

function SessionChecking() {
  return (
    <div className="flex min-h-screen items-center justify-center bg-[#F5F6F7] p-6">
      <div className="text-center" role="status" aria-live="polite">
        <BrandMark />
        <div className="mt-6 inline-flex items-center gap-2 text-sm text-[#646A73]">
          <LoaderCircle className="h-4 w-4 animate-spin text-[#3370FF]" />
          正在验证登录状态…
        </div>
      </div>
    </div>
  );
}

function SessionFailure() {
  const { sessionError, retrySession, logout } = useApp();
  return (
    <div className="flex min-h-screen items-center justify-center bg-[#F5F6F7] p-6">
      <section className="w-full max-w-md rounded-[10px] border border-[#DEE0E3] bg-white p-7 text-center" role="alert">
        <WifiOff className="mx-auto h-10 w-10 text-[#FF8800]" />
        <h1 className="mt-4 text-xl font-semibold text-[#1F2329]">暂时无法验证登录状态</h1>
        <p className="mt-2 text-sm leading-6 text-[#646A73]">{sessionError || '请检查网络后重试。'}</p>
        <div className="mt-6 flex justify-center gap-3">
          <button
            type="button"
            onClick={retrySession}
            className="inline-flex min-h-11 items-center gap-2 flat-btn-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 focus-visible:ring-offset-2"
          >
            <RefreshCw className="h-4 w-4" />重新验证
          </button>
          <button
            type="button"
            onClick={logout}
            className="min-h-11 flat-btn-secondary text-[#646A73] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20"
          >
            返回登录
          </button>
        </div>
      </section>
    </div>
  );
}

function PageFallback() {
  return (
    <div className="flex min-h-[55vh] items-center justify-center p-6" role="status" aria-live="polite">
      <div className="text-center text-sm text-[#646A73]">
        <LoaderCircle className="mx-auto mb-3 h-7 w-7 animate-spin text-[#3370FF]" />
        正在加载页面…
      </div>
    </div>
  );
}

function PageDataFallback() {
  const { retryPage, pageDataState } = useApp();
  if (pageDataState.status === 'loading') return <PageFallback />;
  if (pageDataState.status !== 'error') return null;
  return (
    <div className="mx-auto max-w-xl p-6" role="alert">
      <div className="rounded-lg border border-[#DEE0E3] bg-white p-6 text-center">
        <AlertTriangle className="mx-auto h-9 w-9 text-[#FF8800]" />
        <h1 className="mt-3 text-lg font-semibold text-[#1F2329]">页面数据加载失败</h1>
        <p className="mt-2 text-sm leading-6 text-[#646A73]">{pageDataState.error}</p>
        <button
          type="button"
          onClick={() => void retryPage()}
          className="mt-5 inline-flex min-h-11 items-center gap-2 flat-btn-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 focus-visible:ring-offset-2"
        >
          <RefreshCw className="h-4 w-4" />重试加载
        </button>
      </div>
    </div>
  );
}

function PageBody({ children }: { children: ReactNode }) {
  const { pageDataState, retryPage, dismissRefreshError } = useApp();
  if (pageDataState.status === 'idle' || pageDataState.status === 'loading') {
    return <PageFallback />;
  }
  if (pageDataState.status === 'error') {
    return <PageDataFallback />;
  }
  return (
    <>
      {(pageDataState.refreshing || pageDataState.refreshError) && (
        <div className="sticky top-0 z-20 border-b border-[#DEE0E3] bg-[#FAFBFC] px-4 py-2 text-sm text-[#646A73]" role="status" aria-live="polite">
          <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-2">
            <span className="flex items-center gap-2">
              {pageDataState.refreshing && <LoaderCircle className="h-4 w-4 animate-spin" />}
              {pageDataState.refreshing ? '正在同步最新数据…' : pageDataState.refreshError}
            </span>
            {pageDataState.refreshError && (
              <span className="flex items-center gap-2">
                <button type="button" onClick={() => void retryPage()} className="min-h-9 rounded-md px-2 font-medium underline">
                  重试读取
                </button>
                <button type="button" onClick={dismissRefreshError} className="min-h-9 rounded-md px-2 text-[#3370FF]">
                  关闭
                </button>
              </span>
            )}
          </div>
        </div>
      )}
      {children}
    </>
  );
}

interface ErrorBoundaryProps { children: ReactNode }
interface ErrorBoundaryState { error: Error | null }

class PageErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('页面渲染失败', error, info);
  }

  render() {
    if (!this.state.error) return this.props.children;
    return (
      <div className="mx-auto max-w-xl p-6" role="alert">
        <div className="rounded-lg border border-[#DEE0E3] bg-white p-6 text-center">
          <AlertTriangle className="mx-auto h-9 w-9 text-[#C92A2A]" />
          <h1 className="mt-3 text-lg font-semibold text-[#1F2329]">页面暂时无法显示</h1>
          <p className="mt-2 text-sm text-[#646A73]">页面发生异常，您的已保存数据不会因此丢失。</p>
          <button
            type="button"
            onClick={() => window.location.reload()}
            className="mt-5 min-h-11 flat-btn-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 focus-visible:ring-offset-2"
          >
            重新加载页面
          </button>
        </div>
      </div>
    );
  }
}

function AdminOnly({ children }: { children: ReactNode }) {
  const { currentUser } = useApp();
  if (currentUser?.role !== 'admin') {
    return <Navigate to={currentUser ? homePath(currentUser.role) : '/login'} replace />;
  }
  return <>{children}</>;
}

function AppRoutes() {
  const { currentUser } = useApp();
  const { pathname } = useLocation();
  if (!currentUser) return null;

  return (
    <PageBody>
      <PageErrorBoundary>
        <Suspense fallback={<PageFallback />}>
          <PageTransition transitionKey={pathname.split('/')[1] || 'home'}>
            <Routes>
              <Route path="/users" element={<UsersPage />} />
              <Route path="/archives" element={<AdminOnly><ArchivesPage /></AdminOnly>} />
              <Route path="/classes" element={<ClassesPage />} />
              <Route path="/classes/:classId" element={<ClassDetailPage />} />
              <Route path="/courses" element={<CoursesPage />} />
              <Route path="/assignments" element={<AssignmentsPage />} />
              <Route path="/assignments/:assignmentId/submissions" element={<AssignmentsPage />} />
              <Route path="/my-assignments" element={<MyAssignmentsPage />} />
              <Route path="/profile" element={<ProfilePage />} />
              <Route path="*" element={<Navigate to={homePath(currentUser.role)} replace />} />
            </Routes>
          </PageTransition>
        </Suspense>
      </PageErrorBoundary>
    </PageBody>
  );
}

function AppContent() {
  const { currentUser, sessionStatus } = useApp();

  if (sessionStatus === 'checking') return <SessionChecking />;
  if (sessionStatus === 'error') return <SessionFailure />;
  if (!currentUser) return <LoginPage />;

  if (currentUser.role === 'student' && currentUser.emailVerified === false) {
    return <EmailVerificationGate />;
  }

  return (
    <Suspense fallback={<PageFallback />}>
      <Layout>
        <PageErrorBoundary>
          <AppRoutes />
        </PageErrorBoundary>
      </Layout>
    </Suspense>
  );
}

export default function App() {
  return (
    <MotionConfig reducedMotion="user">
      <BrowserRouter>
        <AppProvider>
          <AppContent />
        </AppProvider>
      </BrowserRouter>
    </MotionConfig>
  );
}
