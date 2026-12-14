import type { ReactNode } from 'react';
import { motion, useReducedMotion } from 'motion/react';

export const SPRING_SNAPPY = {
  type: 'spring' as const,
  stiffness: 520,
  damping: 38,
  mass: 0.8,
};

export const EASE_OUT = [0.22, 1, 0.36, 1] as const;

export function PageTransition({
  transitionKey,
  children,
}: {
  transitionKey: string;
  children: ReactNode;
}) {
  return (
    <motion.div
      key={transitionKey}
      className="min-h-full"
      initial={{ opacity: 0, y: 6 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.2, ease: EASE_OUT }}
    >
      {children}
    </motion.div>
  );
}

export function LiveStatusDot({
  colorClass,
  pulse = false,
  className = '',
}: {
  colorClass: string;
  pulse?: boolean;
  className?: string;
}) {
  return (
    <span className={`relative inline-flex h-1.5 w-1.5 flex-none items-center justify-center ${className}`} aria-hidden="true">
      {pulse && <span className={`flat-status-pulse absolute inset-0 rounded-full ${colorClass}`} />}
      <span className={`relative h-1.5 w-1.5 rounded-full ${colorClass}`} />
    </span>
  );
}

export function AnimatedCheckmark({
  className = '',
  strokeWidth = 3.2,
}: {
  className?: string;
  strokeWidth?: number;
}) {
  const reduceMotion = useReducedMotion();
  const drawTransition = reduceMotion
    ? { duration: 0 }
    : { duration: 0.48, ease: EASE_OUT };

  return (
    <svg
      viewBox="0 0 52 52"
      fill="none"
      aria-hidden="true"
      focusable="false"
      className={className}
    >
      <motion.circle
        cx="26"
        cy="26"
        r="22"
        stroke="currentColor"
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        initial={reduceMotion ? false : { pathLength: 0, opacity: 0.45 }}
        animate={{ pathLength: 1, opacity: 1 }}
        transition={drawTransition}
      />
      <motion.path
        d="m15 27 7.2 7.1L38 18.8"
        stroke="currentColor"
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeLinejoin="round"
        initial={reduceMotion ? false : { pathLength: 0, opacity: 0.55 }}
        animate={{ pathLength: 1, opacity: 1 }}
        transition={reduceMotion ? { duration: 0 } : { ...drawTransition, delay: 0.24 }}
      />
    </svg>
  );
}

export async function triggerSubtleConfetti() {
  if (typeof window === 'undefined') return;
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;

  try {
    const { default: confetti } = await import('canvas-confetti');
    void confetti({
      particleCount: 28,
      spread: 52,
      startVelocity: 25,
      gravity: 0.78,
      ticks: 95,
      scalar: 0.72,
      origin: { x: 0.5, y: 0.58 },
      colors: ['#3370FF', '#34C724', '#FF8800', '#E8F0FF', '#FFFFFF'],
      disableForReducedMotion: true,
      zIndex: 80,
    });
  } catch {
    // 庆祝效果只是增强信息，加载或执行失败时不影响提交回执。
  }
}
