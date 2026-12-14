import { type Ref, useState } from 'react';
import { Lock, Eye, EyeOff } from 'lucide-react';

interface PasswordInputProps {
  id?: string;
  name?: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  className?: string;
  /** 是否显示左侧锁图标（默认 true） */
  withIcon?: boolean;
  autoComplete?: string;
  disabled?: boolean;
  required?: boolean;
  'aria-invalid'?: boolean;
  'aria-describedby'?: string;
  onFocus?: () => void;
  onBlur?: () => void;
  onVisibleChange?: (visible: boolean) => void;
  inputRef?: Ref<HTMLInputElement>;
}

// 统一的密码输入框：左侧锁图标（可选），右侧「显示/隐藏明文」切换按钮。
export function PasswordInput({
  id,
  name,
  value,
  onChange,
  placeholder = '请输入密码',
  className = '',
  withIcon = true,
  autoComplete = 'off',
  disabled = false,
  required = false,
  'aria-invalid': ariaInvalid,
  'aria-describedby': ariaDescribedBy,
  onFocus,
  onBlur,
  onVisibleChange,
  inputRef,
}: PasswordInputProps) {
  const [visible, setVisible] = useState(false);
  const base = withIcon
    ? 'flat-input pl-10 pr-12'
    : 'flat-input pr-12';

  return (
    <div className="relative">
      {withIcon && (
        <Lock className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[#8F959E]" aria-hidden="true" />
      )}
      <input
        ref={inputRef}
        id={id}
        name={name}
        type={visible ? 'text' : 'password'}
        value={value}
        onChange={event => onChange(event.target.value)}
        placeholder={placeholder}
        autoComplete={autoComplete}
        disabled={disabled}
        required={required}
        aria-invalid={ariaInvalid}
        aria-describedby={ariaDescribedBy}
        onFocus={onFocus}
        onBlur={onBlur}
        className={className || base}
      />
      <button
        type="button"
        onClick={() => {
          setVisible(current => {
            const next = !current;
            onVisibleChange?.(next);
            return next;
          });
        }}
        disabled={disabled}
        aria-label={visible ? '隐藏密码' : '显示密码'}
        aria-pressed={visible}
        className="absolute right-0 top-1/2 flex h-11 w-11 -translate-y-1/2 items-center justify-center rounded-md text-[#8F959E] transition-colors hover:bg-[#F2F3F5] hover:text-[#1F2329] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#3370FF]/20 disabled:cursor-not-allowed"
      >
        {visible
          ? <EyeOff className="h-4 w-4" aria-hidden="true" />
          : <Eye className="h-4 w-4" aria-hidden="true" />}
      </button>
    </div>
  );
}
