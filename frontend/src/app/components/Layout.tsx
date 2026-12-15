import { type ReactNode, useCallback, useState } from 'react';
import {
  Users, GraduationCap, BookCopy, FileText, ClipboardList, Archive,
  LogOut, Menu, X,
} from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';
import { motion } from 'motion/react';
import { useApp } from '../context';
import type { Page } from '../types';
import { SPRING_SNAPPY } from './ui/motion-primitives';

interface NavItem {
  label: string;
  page: Page;
  icon: ReactNode;
}

const adminNav: NavItem[] = [
  { label: '用户管理', page: 'users', icon: <Users className="h-4 w-4" aria-hidden="true" /> },
  { label: '班级管理', page: 'classes', icon: <GraduationCap className="h-4 w-4" aria-hidden="true" /> },
  { label: '课程管理', page: 'courses', icon: <BookCopy className="h-4 w-4" aria-hidden="true" /> },
  { label: '作业管理', page: 'assignments', icon: <ClipboardList className="h-4 w-4" aria-hidden="true" /> },
  { label: '归档管理', page: 'archives', icon: <Archive className="h-4 w-4" aria-hidden="true" /> },
];

const teacherNav: NavItem[] = [
  { label: '班级管理', page: 'classes', icon: <GraduationCap className="h-4 w-4" aria-hidden="true" /> },
  { label: '课程管理', page: 'courses', icon: <BookCopy className="h-4 w-4" aria-hidden="true" /> },
  { label: '作业管理', page: 'assignments', icon: <ClipboardList className="h-4 w-4" aria-hidden="true" /> },
];

const studentNav: NavItem[] = [
  { label: '我的作业', page: 'my-assignments', icon: <FileText className="h-4 w-4" aria-hidden="true" /> },
];

export function Layout({ children }: { children: ReactNode }) {
  const { currentUser, currentPage, navigate, logout } = useApp();
  const [sidebarOpen, setSidebarOpen] = useState(false);

  const handleNavigate = useCallback((page: Page) => {
    navigate(page);
    setSidebarOpen(false);
  }, [navigate]);

  if (!currentUser) return null;

  const navItems =
    currentUser.role === 'admin' ? adminNav :
    currentUser.role === 'teacher' ? teacherNav :
    studentNav;

  const roleLabel =
    currentUser.role === 'admin' ? '管理员' :
    currentUser.role === 'teacher' ? '教师' : '学生';

  const roleDotColor =
    currentUser.role === 'admin' ? 'bg-[#3370FF]' :
    currentUser.role === 'teacher' ? 'bg-[#34C724]' :
    'bg-[#8F959E]';

  const renderSidebar = (pillPrefix: string) => (
    <div className="flex h-full flex-col bg-[#F5F6F7]">
      <div className="px-5 pb-4 pt-5">
        <div className="flex items-center gap-3">
          <div className="h-10 w-10 flex-shrink-0 overflow-hidden rounded-lg border border-[#DEE0E3] bg-white">
            <img src="/logo-128.webp" alt="" className="h-full w-full object-contain" />
          </div>
          <div className="min-w-0">
            <p className="truncate text-sm font-semibold leading-tight text-[#1F2329]">作业提交系统</p>
            <p className="mt-1 text-xs text-[#8F959E]">教学管理</p>
          </div>
        </div>
      </div>

      <nav className="flex-1 space-y-1 overflow-y-auto px-3 py-4" aria-label="主导航">
        {navItems.map(item => {
          const active = currentPage === item.page
            || (item.page === 'classes' && currentPage === 'class-detail');
          return (
            <motion.button
              key={item.page}
              type="button"
              onClick={() => handleNavigate(item.page)}
              aria-current={active ? 'page' : undefined}
              whileHover={{ x: active ? 1 : 2 }}
              whileTap={{ scale: 0.985 }}
              transition={SPRING_SNAPPY}
              className={`relative flex min-h-10 w-full items-center gap-3 overflow-hidden rounded-md px-3 py-2.5 text-left text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 ${
                active
                  ? 'font-medium text-[#3370FF]'
                  : 'text-[#646A73] hover:bg-[#F2F3F5] hover:text-[#1F2329]'
              }`}
            >
              {active && (
                <>
                  <motion.span
                    layoutId={`${pillPrefix}-pill`}
                    className="absolute inset-0 rounded-md bg-[#E8F0FF]"
                    transition={SPRING_SNAPPY}
                    aria-hidden="true"
                  />
                  <motion.span
                    layoutId={`${pillPrefix}-bar`}
                    className="absolute left-0 top-1/2 h-4 w-[3px] -translate-y-1/2 rounded-r-full bg-[#3370FF]"
                    transition={SPRING_SNAPPY}
                    aria-hidden="true"
                  />
                </>
              )}
              <motion.span
                className="relative z-10 inline-flex"
                animate={{ x: active ? 1 : 0 }}
                whileHover={{ rotate: -3 }}
                transition={SPRING_SNAPPY}
                aria-hidden="true"
              >
                {item.icon}
              </motion.span>
              <span className="relative z-10">{item.label}</span>
            </motion.button>
          );
        })}
      </nav>

      <div className="mt-auto border-t border-[#EFF0F1] px-3 pb-4 pt-3">
        <motion.button
          type="button"
          onClick={() => handleNavigate('profile')}
          aria-current={currentPage === 'profile' ? 'page' : undefined}
          whileHover={{ x: 1 }}
          whileTap={{ scale: 0.985 }}
          transition={SPRING_SNAPPY}
          className="relative mb-1 flex min-h-12 w-full items-center gap-3 overflow-hidden rounded-md px-3 py-2.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 hover:bg-[#F2F3F5]"
          aria-label={`打开${currentUser.name || '当前用户'}的个人中心`}
        >
          {currentPage === 'profile' && (
            <>
              <motion.span
                layoutId={`${pillPrefix}-pill`}
                className="absolute inset-0 rounded-md bg-[#E8F0FF]"
                transition={SPRING_SNAPPY}
                aria-hidden="true"
              />
              <motion.span
                layoutId={`${pillPrefix}-bar`}
                className="absolute left-0 top-1/2 h-4 w-[3px] -translate-y-1/2 rounded-r-full bg-[#3370FF]"
                transition={SPRING_SNAPPY}
                aria-hidden="true"
              />
            </>
          )}
          <span className="relative z-10 flex h-9 w-9 flex-shrink-0 items-center justify-center overflow-hidden rounded-full bg-[#3370FF] text-xs text-white">
            {currentUser.avatar ? (
              <img src={currentUser.avatar} alt="" className="h-full w-full object-cover" />
            ) : (
              (currentUser.name || currentUser.account || '?').charAt(0)
            )}
          </span>
          <span className="relative z-10 min-w-0 flex-1">
            <span className="block truncate text-sm font-medium text-[#1F2329]">{currentUser.name || currentUser.account}</span>
            <span className="mt-0.5 inline-flex items-center gap-1.5 text-xs text-[#646A73]"><span className={`flat-status-dot ${roleDotColor}`} aria-hidden="true" />{roleLabel}</span>
          </span>
        </motion.button>
        <button
          type="button"
          onClick={() => {
            setSidebarOpen(false);
            logout();
          }}
          className="flex min-h-10 w-full items-center gap-2 rounded-md px-3 py-2 text-sm text-[#646A73] transition-colors hover:bg-[#F2F3F5] hover:text-[#C92A2A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20"
        >
          <LogOut className="h-4 w-4" aria-hidden="true" />
          退出登录
        </button>
      </div>
    </div>
  );

  return (
    <div className="flex h-screen overflow-hidden bg-white">
      <aside className="hidden w-56 flex-shrink-0 flex-col border-r border-[#DEE0E3] bg-[#F5F6F7] md:flex" aria-label="侧边栏">
        {renderSidebar('desktop-nav')}
      </aside>

      <Dialog.Root open={sidebarOpen} onOpenChange={setSidebarOpen}>
        <Dialog.Portal>
          <Dialog.Overlay className="flat-dialog-overlay fixed inset-0 z-40 bg-[#1F2329]/35 md:hidden" />
          <Dialog.Content className="flat-drawer fixed inset-y-0 left-0 z-50 flex w-[min(14rem,88vw)] flex-col rounded-r-[10px] border-r border-[#DEE0E3] bg-[#F5F6F7] shadow-[0_12px_32px_rgba(31,35,41,0.14)] outline-none md:hidden">
            <Dialog.Title className="sr-only">主导航菜单</Dialog.Title>
            <Dialog.Description className="sr-only">选择页面或退出登录</Dialog.Description>
            <Dialog.Close asChild>
              <button
                type="button"
                className="absolute right-3 top-3 z-10 flex h-10 w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20"
                aria-label="关闭导航菜单"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </Dialog.Close>
            {renderSidebar('mobile-nav')}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
        <header className="flex items-center gap-2 border-b border-[#DEE0E3] bg-white px-3 py-2 md:hidden">
          <button
            type="button"
            onClick={() => setSidebarOpen(true)}
            className="flex h-10 w-10 items-center justify-center rounded-md text-[#646A73] hover:bg-[#F2F3F5] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20"
            aria-label="打开导航菜单"
            aria-expanded={sidebarOpen}
          >
            <Menu className="h-5 w-5" aria-hidden="true" />
          </button>
          <div className="flex min-w-0 items-center gap-2">
            <img src="/logo-128.webp" alt="" className="h-7 w-7 object-contain" />
            <span className="truncate text-sm font-semibold text-[#1F2329]">作业提交系统</span>
          </div>
        </header>

        <main id="main-content" className="flex min-h-full flex-1 flex-col overflow-y-auto bg-white">
          <div className="w-full flex-1">{children}</div>
          <footer className="mt-auto border-t border-[#EFF0F1] bg-white px-4 py-4 text-center text-xs text-[#8F959E]">
            © {new Date().getFullYear()} 作业提交系统
          </footer>
        </main>
      </div>
    </div>
  );
}
