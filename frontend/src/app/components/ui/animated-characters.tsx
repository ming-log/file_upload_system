import {
  useEffect, useLayoutEffect, useRef, useState, type RefObject,
} from 'react';

interface Pointer { x: number; y: number }
interface Box { left: number; top: number; width: number; height: number }

function useElementBox(ref: RefObject<HTMLElement | null>): Box {
  const [box, setBox] = useState<Box>({ left: 0, top: 0, width: 0, height: 0 });

  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const measure = () => {
      const rect = element.getBoundingClientRect();
      setBox({ left: rect.left, top: rect.top, width: rect.width, height: rect.height });
    };
    measure();
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null;
    observer?.observe(element);
    window.addEventListener('resize', measure, { passive: true });
    window.addEventListener('scroll', measure, { passive: true, capture: true });
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', measure);
      window.removeEventListener('scroll', measure, { capture: true });
    };
  }, [ref]);

  return box;
}

function eyePosition(
  box: Box,
  pointer: Pointer,
  maxDistance: number,
  forceX?: number,
  forceY?: number,
): Pointer {
  if (forceX !== undefined && forceY !== undefined) return { x: forceX, y: forceY };
  if (box.width === 0 || box.height === 0) return { x: 0, y: 0 };
  const centerX = box.left + box.width / 2;
  const centerY = box.top + box.height / 2;
  const deltaX = pointer.x - centerX;
  const deltaY = pointer.y - centerY;
  const distance = Math.min(Math.hypot(deltaX, deltaY), maxDistance);
  const angle = Math.atan2(deltaY, deltaX);
  return { x: Math.cos(angle) * distance, y: Math.sin(angle) * distance };
}

interface PupilProps {
  size?: number;
  maxDistance?: number;
  pupilColor?: string;
  forceLookX?: number;
  forceLookY?: number;
  pointer: Pointer;
}

export const Pupil = ({
  size = 12,
  maxDistance = 5,
  pupilColor = 'black',
  forceLookX,
  forceLookY,
  pointer,
}: PupilProps) => {
  const ref = useRef<HTMLDivElement>(null);
  const box = useElementBox(ref);
  const position = eyePosition(box, pointer, maxDistance, forceLookX, forceLookY);

  return (
    <div
      ref={ref}
      className="rounded-full motion-safe:transition-transform motion-safe:duration-100 motion-safe:ease-out"
      style={{
        width: `${size}px`,
        height: `${size}px`,
        backgroundColor: pupilColor,
        transform: `translate(${position.x}px, ${position.y}px)`,
      }}
    />
  );
};

interface EyeBallProps {
  size?: number;
  pupilSize?: number;
  maxDistance?: number;
  eyeColor?: string;
  pupilColor?: string;
  isBlinking?: boolean;
  forceLookX?: number;
  forceLookY?: number;
  pointer: Pointer;
}

export const EyeBall = ({
  size = 48,
  pupilSize = 16,
  maxDistance = 10,
  eyeColor = 'white',
  pupilColor = 'black',
  isBlinking = false,
  forceLookX,
  forceLookY,
  pointer,
}: EyeBallProps) => {
  const ref = useRef<HTMLDivElement>(null);
  const box = useElementBox(ref);
  const position = eyePosition(box, pointer, maxDistance, forceLookX, forceLookY);

  return (
    <div
      ref={ref}
      className="flex items-center justify-center overflow-hidden rounded-full motion-safe:transition-all motion-safe:duration-150"
      style={{
        width: `${size}px`,
        height: isBlinking ? '2px' : `${size}px`,
        backgroundColor: eyeColor,
      }}
    >
      {!isBlinking && (
        <div
          className="rounded-full motion-safe:transition-transform motion-safe:duration-100 motion-safe:ease-out"
          style={{
            width: `${pupilSize}px`,
            height: `${pupilSize}px`,
            backgroundColor: pupilColor,
            transform: `translate(${position.x}px, ${position.y}px)`,
          }}
        />
      )}
    </div>
  );
};

function useEnabledForEffect() {
  const [enabled, setEnabled] = useState(false);

  useEffect(() => {
    const desktop = window.matchMedia('(min-width: 1024px)');
    const finePointer = window.matchMedia('(pointer: fine)');
    const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
    const update = () => setEnabled(desktop.matches && finePointer.matches && !reducedMotion.matches);
    update();
    desktop.addEventListener('change', update);
    finePointer.addEventListener('change', update);
    reducedMotion.addEventListener('change', update);
    return () => {
      desktop.removeEventListener('change', update);
      finePointer.removeEventListener('change', update);
      reducedMotion.removeEventListener('change', update);
    };
  }, []);

  return enabled;
}

function usePointer(enabled: boolean): Pointer {
  const [pointer, setPointer] = useState<Pointer>({ x: 0, y: 0 });
  const pendingRef = useRef<Pointer>({ x: 0, y: 0 });
  const frameRef = useRef<number | null>(null);

  useEffect(() => {
    if (!enabled) return;
    const handlePointer = (event: PointerEvent) => {
      if (event.pointerType && event.pointerType !== 'mouse') return;
      pendingRef.current = { x: event.clientX, y: event.clientY };
      if (frameRef.current !== null) return;
      frameRef.current = window.requestAnimationFrame(() => {
        frameRef.current = null;
        setPointer(pendingRef.current);
      });
    };
    window.addEventListener('pointermove', handlePointer, { passive: true });
    return () => {
      window.removeEventListener('pointermove', handlePointer);
      if (frameRef.current !== null) window.cancelAnimationFrame(frameRef.current);
    };
  }, [enabled]);

  return pointer;
}

function useBlink(enabled: boolean) {
  const [blinking, setBlinking] = useState(false);

  useEffect(() => {
    if (!enabled) return;
    let blinkTimer = 0;
    let restoreTimer = 0;

    const schedule = () => {
      window.clearTimeout(blinkTimer);
      if (document.hidden) return;
      blinkTimer = window.setTimeout(() => {
        setBlinking(true);
        restoreTimer = window.setTimeout(() => {
          setBlinking(false);
          schedule();
        }, 150);
      }, Math.random() * 4000 + 3000);
    };
    const handleVisibility = () => {
      if (document.hidden) {
        window.clearTimeout(blinkTimer);
        window.clearTimeout(restoreTimer);
        setBlinking(false);
      } else {
        schedule();
      }
    };

    schedule();
    document.addEventListener('visibilitychange', handleVisibility);
    return () => {
      window.clearTimeout(blinkTimer);
      window.clearTimeout(restoreTimer);
      document.removeEventListener('visibilitychange', handleVisibility);
    };
  }, [enabled]);

  return blinking;
}

function usePeek(enabled: boolean, passwordLength: number, showPassword: boolean) {
  const [peeking, setPeeking] = useState(false);

  useEffect(() => {
    if (!enabled || passwordLength <= 0 || !showPassword) {
      setPeeking(false);
      return;
    }
    let startTimer = 0;
    let endTimer = 0;
    const schedule = () => {
      window.clearTimeout(startTimer);
      if (document.hidden) return;
      startTimer = window.setTimeout(() => {
        setPeeking(true);
        endTimer = window.setTimeout(() => {
          setPeeking(false);
          schedule();
        }, 750);
      }, Math.random() * 2600 + 1800);
    };
    const handleVisibility = () => {
      if (document.hidden) {
        window.clearTimeout(startTimer);
        window.clearTimeout(endTimer);
        setPeeking(false);
      } else {
        schedule();
      }
    };
    schedule();
    document.addEventListener('visibilitychange', handleVisibility);
    return () => {
      window.clearTimeout(startTimer);
      window.clearTimeout(endTimer);
      document.removeEventListener('visibilitychange', handleVisibility);
    };
  }, [enabled, passwordLength, showPassword]);

  return peeking;
}

interface AnimatedCharactersProps {
  isTyping?: boolean;
  showPassword?: boolean;
  passwordLength?: number;
}

type CharacterRef = RefObject<HTMLDivElement | null>;

function bodyPosition(ref: CharacterRef, pointer: Pointer) {
  if (!ref.current) return { faceX: 0, faceY: 0, bodySkew: 0 };
  const rect = ref.current.getBoundingClientRect();
  const centerX = rect.left + rect.width / 2;
  const centerY = rect.top + rect.height / 3;
  const deltaX = pointer.x - centerX;
  const deltaY = pointer.y - centerY;
  return {
    faceX: Math.max(-15, Math.min(15, deltaX / 20)),
    faceY: Math.max(-10, Math.min(10, deltaY / 30)),
    bodySkew: Math.max(-6, Math.min(6, -deltaX / 120)),
  };
}

export function AnimatedCharacters({
  isTyping = false,
  showPassword = false,
  passwordLength = 0,
}: AnimatedCharactersProps) {
  const enabled = useEnabledForEffect();
  const pointer = usePointer(enabled);
  const purpleBlinking = useBlink(enabled);
  const blackBlinking = useBlink(enabled);
  const purplePeeking = usePeek(enabled, passwordLength, showPassword);
  const [lookingAtEachOther, setLookingAtEachOther] = useState(false);
  const purpleRef = useRef<HTMLDivElement>(null);
  const blackRef = useRef<HTMLDivElement>(null);
  const yellowRef = useRef<HTMLDivElement>(null);
  const orangeRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!enabled || !isTyping) {
      setLookingAtEachOther(false);
      return;
    }
    setLookingAtEachOther(true);
    const timer = window.setTimeout(() => setLookingAtEachOther(false), 800);
    return () => window.clearTimeout(timer);
  }, [enabled, isTyping]);

  if (!enabled) return null;

  const purplePos = bodyPosition(purpleRef, pointer);
  const blackPos = bodyPosition(blackRef, pointer);
  const yellowPos = bodyPosition(yellowRef, pointer);
  const orangePos = bodyPosition(orangeRef, pointer);
  const revealingPassword = passwordLength > 0 && showPassword;
  const hidingPassword = passwordLength > 0 && !showPassword;

  return (
    <div className="relative" style={{ width: '550px', height: '400px' }} aria-hidden="true">
      <div
        ref={purpleRef}
        className="absolute bottom-0 transition-all duration-700 ease-in-out"
        style={{
          left: '70px',
          width: '180px',
          height: isTyping || hidingPassword ? '440px' : '400px',
          backgroundColor: '#6C3FF5',
          borderRadius: '10px 10px 0 0',
          zIndex: 1,
          transform: revealingPassword
            ? 'skewX(0deg)'
            : isTyping || hidingPassword
              ? `skewX(${(purplePos.bodySkew || 0) - 12}deg) translateX(40px)`
              : `skewX(${purplePos.bodySkew || 0}deg)`,
          transformOrigin: 'bottom center',
        }}
      >
        <div
          className="absolute flex gap-8 transition-all duration-700 ease-in-out"
          style={{
            left: revealingPassword ? '20px' : lookingAtEachOther ? '55px' : `${45 + purplePos.faceX}px`,
            top: revealingPassword ? '35px' : lookingAtEachOther ? '65px' : `${40 + purplePos.faceY}px`,
          }}
        >
          {[0, 1].map(index => (
            <EyeBall
              key={index}
              size={18}
              pupilSize={7}
              maxDistance={5}
              eyeColor="white"
              pupilColor="#2D2D2D"
              isBlinking={purpleBlinking}
              pointer={pointer}
              forceLookX={revealingPassword ? (purplePeeking ? 4 : -4) : lookingAtEachOther ? 3 : undefined}
              forceLookY={revealingPassword ? (purplePeeking ? 5 : -4) : lookingAtEachOther ? 4 : undefined}
            />
          ))}
        </div>
      </div>

      <div
        ref={blackRef}
        className="absolute bottom-0 transition-all duration-700 ease-in-out"
        style={{
          left: '240px',
          width: '120px',
          height: '310px',
          backgroundColor: '#2D2D2D',
          borderRadius: '8px 8px 0 0',
          zIndex: 2,
          transform: revealingPassword
            ? 'skewX(0deg)'
            : lookingAtEachOther
              ? `skewX(${blackPos.bodySkew * 1.5 + 10}deg) translateX(20px)`
              : isTyping || hidingPassword
                ? `skewX(${blackPos.bodySkew * 1.5}deg)`
                : `skewX(${blackPos.bodySkew}deg)`,
          transformOrigin: 'bottom center',
        }}
      >
        <div
          className="absolute flex gap-6 transition-all duration-700 ease-in-out"
          style={{
            left: revealingPassword ? '10px' : lookingAtEachOther ? '32px' : `${26 + blackPos.faceX}px`,
            top: revealingPassword ? '28px' : lookingAtEachOther ? '12px' : `${32 + blackPos.faceY}px`,
          }}
        >
          {[0, 1].map(index => (
            <EyeBall
              key={index}
              size={16}
              pupilSize={6}
              maxDistance={4}
              eyeColor="white"
              pupilColor="#2D2D2D"
              isBlinking={blackBlinking}
              pointer={pointer}
              forceLookX={revealingPassword ? -4 : lookingAtEachOther ? 0 : undefined}
              forceLookY={revealingPassword ? -4 : lookingAtEachOther ? -4 : undefined}
            />
          ))}
        </div>
      </div>

      <div
        ref={orangeRef}
        className="absolute bottom-0 transition-all duration-700 ease-in-out"
        style={{
          left: '0px',
          width: '240px',
          height: '200px',
          zIndex: 3,
          backgroundColor: '#FF9B6B',
          borderRadius: '120px 120px 0 0',
          transform: revealingPassword ? 'skewX(0deg)' : `skewX(${orangePos.bodySkew}deg)`,
          transformOrigin: 'bottom center',
        }}
      >
        <div
          className="absolute flex gap-8 transition-all duration-200 ease-out"
          style={{
            left: revealingPassword ? '50px' : `${82 + orangePos.faceX}px`,
            top: revealingPassword ? '85px' : `${90 + orangePos.faceY}px`,
          }}
        >
          {[0, 1].map(index => (
            <Pupil
              key={index}
              size={12}
              maxDistance={5}
              pupilColor="#2D2D2D"
              pointer={pointer}
              forceLookX={revealingPassword ? -5 : undefined}
              forceLookY={revealingPassword ? -4 : undefined}
            />
          ))}
        </div>
      </div>

      <div
        ref={yellowRef}
        className="absolute bottom-0 transition-all duration-700 ease-in-out"
        style={{
          left: '310px',
          width: '140px',
          height: '230px',
          backgroundColor: '#E8D754',
          borderRadius: '70px 70px 0 0',
          zIndex: 4,
          transform: revealingPassword ? 'skewX(0deg)' : `skewX(${yellowPos.bodySkew}deg)`,
          transformOrigin: 'bottom center',
        }}
      >
        <div
          className="absolute flex gap-6 transition-all duration-200 ease-out"
          style={{
            left: revealingPassword ? '20px' : `${52 + yellowPos.faceX}px`,
            top: revealingPassword ? '35px' : `${40 + yellowPos.faceY}px`,
          }}
        >
          {[0, 1].map(index => (
            <Pupil
              key={index}
              size={12}
              maxDistance={5}
              pupilColor="#2D2D2D"
              pointer={pointer}
              forceLookX={revealingPassword ? -5 : undefined}
              forceLookY={revealingPassword ? -4 : undefined}
            />
          ))}
        </div>
        <div
          className="absolute h-[4px] w-20 rounded-full bg-[#2D2D2D] transition-all duration-200 ease-out"
          style={{
            left: revealingPassword ? '10px' : `${40 + yellowPos.faceX}px`,
            top: revealingPassword ? '88px' : `${88 + yellowPos.faceY}px`,
          }}
        />
      </div>
    </div>
  );
}
