import { useId } from "react";
import { useText } from "../text";
import { Button } from "./kit";

/** A list of one-line texts: checks, acceptance criteria, hypotheses. */
export function Lines({ label, hint, value, onChange, placeholder, add, mono }: { label: string; hint?: string; value: string[]; onChange: (v: string[]) => void; placeholder?: string; add: string; mono?: boolean }) {
  const { t } = useText();
  const id = useId();
  const rows = value.length ? value : [""];
  return (
    <fieldset className="lines">
      <legend className="field-label">{label}</legend>
      {hint && <p className="field-hint">{hint}</p>}
      {rows.map((text, i) => (
        <div className="row" key={i}>
          <input id={`${id}-${i}`} className={`input ${mono ? "mono" : ""}`} aria-label={t("lineNumber", { label, n: i + 1 })} value={text} placeholder={i === 0 ? placeholder : undefined} spellCheck={!mono} autoComplete="off"
            onChange={(e) => onChange(rows.map((old, j) => (j === i ? e.target.value : old)))}
            onKeyDown={(e) => { if (e.key === "Enter" && !e.ctrlKey) { e.preventDefault(); if (text.trim()) { onChange([...rows, ""]); requestAnimationFrame(() => document.getElementById(`${id}-${rows.length}`)?.focus()); } } }} />
          {value.length > 0 && <Button kind="quiet" small icon="trash" aria-label={t("removeLine", { text: text || t("emptyLine") })} onClick={() => onChange(rows.filter((_, j) => j !== i))} />}
        </div>
      ))}
      <div><Button kind="quiet" small icon="plus" onClick={() => onChange([...rows, ""])}>{add}</Button></div>
    </fieldset>
  );
}
