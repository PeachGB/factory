import {
  useEffect, useId, useRef, type ButtonHTMLAttributes, type ReactNode, type SelectHTMLAttributes,
  type InputHTMLAttributes, type TextareaHTMLAttributes,
} from "react";
import { useText } from "../text";
import { Icon, type IconName } from "./Icon";

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  kind?: "plain" | "primary" | "call" | "danger" | "quiet";
  small?: boolean;
  icon?: IconName;
  busy?: boolean;
};

export function Button({ kind = "plain", small, icon, busy, children, className = "", ...rest }: ButtonProps) {
  const only = icon && !children;
  return (
    <button
      type="button" {...rest} disabled={rest.disabled || busy} aria-busy={busy || undefined}
      className={`btn btn-${kind} ${small ? "btn-small" : ""} ${only ? "btn-icon" : ""} ${className}`}
    >
      {busy ? <Icon name="spin" /> : icon && <Icon name={icon} />}
      {children}
    </button>
  );
}

type FieldProps = { label: string; hint?: ReactNode; error?: string | null; children: (id: string, describedBy: string | undefined) => ReactNode };

export function Field({ label, hint, error, children }: FieldProps) {
  const id = useId();
  const note = error || hint ? `${id}-note` : undefined;
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {children(id, note)}
      {error ? <p id={note} className="field-error" role="alert">{error}</p> : hint && <p id={note} className="field-hint">{hint}</p>}
    </div>
  );
}

type Base = { label: string; hint?: ReactNode; error?: string | null };

export function TextField({ label, hint, error, className = "", ...rest }: Base & InputHTMLAttributes<HTMLInputElement>) {
  return <Field label={label} hint={hint} error={error}>{(id, d) => <input id={id} aria-describedby={d} aria-invalid={!!error || undefined} className={`input ${className}`} autoComplete="off" spellCheck={false} {...rest} />}</Field>;
}

export function TextArea({ label, hint, error, ...rest }: Base & TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return <Field label={label} hint={hint} error={error}>{(id, d) => <textarea id={id} aria-describedby={d} aria-invalid={!!error || undefined} className="textarea" {...rest} />}</Field>;
}

export function Select({ label, hint, error, children, ...rest }: Base & SelectHTMLAttributes<HTMLSelectElement>) {
  return <Field label={label} hint={hint} error={error}>{(id, d) => <select id={id} aria-describedby={d} className="select" {...rest}>{children}</select>}</Field>;
}

export function Check({ checked, onChange, children, disabled }: { checked: boolean; onChange: (v: boolean) => void; children: ReactNode; disabled?: boolean }) {
  return <label className="check"><input type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} /><span>{children}</span></label>;
}

export function Segments<T extends string>({ value, options, onChange, label }: { value: T; options: readonly (readonly [T, string])[]; onChange: (v: T) => void; label: string }) {
  return (
    <div className="segments" role="group" aria-label={label}>
      {options.map(([v, text]) => <button key={v} type="button" aria-pressed={v === value} onClick={() => onChange(v)}>{text}</button>)}
    </div>
  );
}

/** Native <dialog>: focus trap, Escape and inert background come from the platform. */
export function Dialog({ title, onClose, wide, footer, children }: { title: string; onClose: () => void; wide?: boolean; footer?: ReactNode; children: ReactNode }) {
  const { t } = useText();
  const ref = useRef<HTMLDialogElement>(null);
  const id = useId();
  useEffect(() => {
    const node = ref.current!;
    if (!node.open) node.showModal();
    return () => node.close();
  }, []);
  return (
    <dialog ref={ref} className={`dialog ${wide ? "dialog-wide" : ""}`} aria-labelledby={id} onCancel={(e) => { e.preventDefault(); onClose(); }}>
      <div className="dialog-head"><h2 id={id}>{title}</h2><Button kind="quiet" small icon="close" aria-label={t("close")} onClick={onClose} /></div>
      <div className="dialog-body">{children}</div>
      {footer && <div className="dialog-foot">{footer}</div>}
    </dialog>
  );
}

export function Tag({ tone, icon, children }: { tone?: "run" | "ok" | "bad" | "call"; icon?: IconName; children: ReactNode }) {
  return <span className={`tag ${tone ? `tag-${tone}` : ""}`}>{icon && <Icon name={icon} size={13} />}{children}</span>;
}

export function Empty({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return <div className="empty"><h2>{title}</h2>{children && <div>{children}</div>}{action}</div>;
}
