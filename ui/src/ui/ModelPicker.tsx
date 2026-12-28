import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { call } from "../api/client";
import { toApiError, type ApiError } from "../api/transport";
import type { ProviderInfo, ProviderModel, ProviderModelsResult } from "../api/types.gen";
import { useText, visible } from "../text";
import { Icon } from "./Icon";
import { Button } from "./kit";
import { ErrorNote } from "./kit-extra";
import { modelName, splitModel } from "./modelName";

export const MODEL_REF = /^[^/\s]+\/\S+$/;

export type ModelOption =
  | { kind: "model"; id: string; detail: string | null }
  | { kind: "unlisted"; id: string }
  | { kind: "use"; text: string };

export function pickerOptions({ provider, kind, valueModel, query, result }: {
  provider: string;
  kind: ProviderInfo["kind"];
  valueModel: string;
  query: string;
  result: ProviderModelsResult | null;
}): { options: ModelOption[]; more: number } {
  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  let models: ProviderModel[] = [...(result?.models ?? [])];
  if (kind === "openai") models.sort((a, b) => a.id.localeCompare(b.id));
  models = models.filter((model) => {
    const hay = `${model.id} ${modelName(model.id)} ${model.detail ?? ""}`.toLowerCase();
    return terms.every((term) => hay.includes(term));
  });
  const shown = models.slice(0, 200);
  const options: ModelOption[] = [];
  if (query.trim() === "" && valueModel !== "" && result !== null && !result.models.some((model) => model.id === valueModel)) {
    options.push({ kind: "unlisted", id: valueModel });
  }
  for (const model of shown) options.push({ kind: "model", id: model.id, detail: model.detail ?? null });
  if (query !== "" && provider !== "" && MODEL_REF.test(`${provider}/${query}`) && !result?.models.some((model) => model.id === query)) {
    options.push({ kind: "use", text: query });
  }
  return { options, more: Math.max(0, models.length - shown.length) };
}

type Props = {
  value: string;
  providers: ProviderInfo[];
  n?: number;
  onChange: (value: string) => void;
  providerAria?: string;
  modelAria?: string;
  optionLabel?: (provider: ProviderInfo) => string;
};

/** One provider select and one searchable model button with a native popover. */
export function ModelPicker({ value, providers, n = 1, onChange, providerAria, modelAria, optionLabel }: Props) {
  const { t, ago } = useText();
  const { provider, model } = splitModel(value);
  const info = providers.find((candidate) => candidate.id === provider);
  const baseId = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const listId = `${baseId}-list`;
  const popId = `${baseId}-pop`;
  const buttonRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const searchValue = useRef("");
  const focusOnClose = useRef(false);
  const sequence = useRef(0);
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [active, setActive] = useState(0);
  const [result, setResult] = useState<ProviderModelsResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);

  const loadModels = (id: string, refresh: boolean) => {
    if (!id) {
      setResult(null);
      setLoading(false);
      setError(null);
      return;
    }
    const mine = ++sequence.current;
    setLoading(true);
    setError(null);
    void call("provider.models", { id, refresh }).then(
      (data) => {
        if (sequence.current !== mine) return;
        setResult(data);
        setLoading(false);
      },
      (reason) => {
        if (sequence.current !== mine) return;
        setError(toApiError(reason));
        setLoading(false);
      },
    );
  };

  useEffect(() => {
    const el = popRef.current;
    if (!el) return;
    const onToggle = (event: Event) => {
      const next = (event as ToggleEvent).newState === "open";
      setOpen(next);
      if (next) {
        focusOnClose.current = false;
        searchValue.current = "";
        setSearch("");
        setActive(0);
        setResult(null);
        setError(null);
      } else if (focusOnClose.current) {
        focusOnClose.current = false;
        buttonRef.current?.focus();
      }
    };
    el.addEventListener("toggle", onToggle);
    return () => el.removeEventListener("toggle", onToggle);
  }, []);

  useEffect(() => {
    if (!open) return;
    setResult(null);
    loadModels(provider, false);
    const frame = requestAnimationFrame(() => searchRef.current?.focus());
    return () => {
      cancelAnimationFrame(frame);
      sequence.current += 1;
    };
  }, [open, provider]);

  const place = () => {
    const el = popRef.current;
    const button = buttonRef.current;
    if (!el || !button) return;
    const rect = button.getBoundingClientRect();
    const width = Math.min(360, window.innerWidth - 16);
    el.style.width = `${width}px`;
    el.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))}px`;
    el.style.top = `${Math.max(8, Math.min(rect.bottom + 4, window.innerHeight - 300))}px`;
  };

  const closePopup = () => {
    focusOnClose.current = true;
    const el = popRef.current;
    if (el && typeof el.hidePopover === "function") {
      try {
        el.hidePopover();
        return;
      } catch { /* fall through */ }
    }
    focusOnClose.current = false;
    setOpen(false);
    buttonRef.current?.focus();
  };

  const choose = (option: ModelOption) => {
    let next = "";
    if (option.kind === "model" || option.kind === "unlisted") next = provider ? `${provider}/${option.id}` : option.id;
    else next = provider ? `${provider}/${option.text}` : option.text;
    onChange(next);
    closePopup();
  };

  const { options, more } = pickerOptions({ provider, kind: info?.kind, valueModel: model, query: search, result });

  useEffect(() => {
    if (!result || searchValue.current !== "" || !model) return;
    const found = pickerOptions({ provider, kind: info?.kind, valueModel: model, query: "", result }).options
      .findIndex((option) => (option.kind === "model" || option.kind === "unlisted") && option.id === model);
    setActive(found >= 0 ? found : 0);
  }, [result]);

  useEffect(() => {
    setActive((old) => (options.length ? Math.min(old, options.length - 1) : 0));
  }, [options.length]);

  useEffect(() => {
    if (!open || !options.length) return;
    const el = document.getElementById(`${baseId}-opt-${active}`);
    if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "nearest" });
  }, [active, open, options.length, baseId]);

  const onSearchKey = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (options.length) setActive((old) => Math.min(old + 1, options.length - 1));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (options.length) setActive((old) => Math.max(old - 1, 0));
    } else if (event.key === "Home") {
      event.preventDefault();
      setActive(0);
    } else if (event.key === "End") {
      event.preventDefault();
      setActive(Math.max(0, options.length - 1));
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (options[active]) choose(options[active]);
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closePopup();
    }
  };

  const problemText = (problem: NonNullable<ProviderModelsResult["problem"]>): string => {
    switch (problem) {
      case "no_key": return t("modelNoKey");
      case "refused": return t("modelRefused");
      case "unreachable": return t("modelUnreachable");
      case "timeout": return t("modelTimeout");
      case "bad_reply": return t("modelBadReply");
      case "not_offered": return t("modelNotOffered");
      case "address": return t("modelAddress");
    }
  };

  const status: string[] = [];
  if (loading) status.push(t("modelLoading"));
  if (result?.source === "fixed") status.push(t("modelFixed"));
  if (result?.problem) status.push(problemText(result.problem));
  if (result?.truncated) status.push(t("modelTruncated"));
  if (more > 0) status.push(t("modelMore", { n: more }));
  if (result?.fetched_at) status.push(t("modelOld", { ago: ago(result.fetched_at) }));

  const label = model ? visible(modelName(value)) : t("modelChoose");
  const activeId = options[active] ? `${baseId}-opt-${active}` : undefined;
  const aria = modelAria ?? t("modelN", { n });

  return (
    <div className="model-picker">
      <select className="select" aria-label={providerAria ?? t("providerN", { n })} value={provider}
        onChange={(event) => {
          const next = event.target.value;
          onChange(next ? `${next}/` : "");
        }}>
        {!providers.some((item) => item.id === provider) && <option value={provider}>{provider || t("choose")}</option>}
        {providers.map((item) => <option key={item.id} value={item.id}>{optionLabel ? optionLabel(item) : item.id}</option>)}
      </select>
      <button ref={buttonRef} type="button" className="model-btn" popoverTarget={popId}
        aria-haspopup="dialog" aria-expanded={open} aria-label={`${aria}: ${label}`} title={model ? visible(value) : undefined}
        onClick={place}>
        <span className="truncate">{label}</span><Icon name="down" size={12} />
      </button>
      <div ref={popRef} id={popId} popover="auto" role="dialog" aria-label={t("modelChoose")} className="model-pop"
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            closePopup();
          }
        }}>
        <input ref={searchRef} className="input model-search" role="combobox" aria-label={t("modelSearch")}
          aria-expanded={open} aria-controls={listId} aria-autocomplete="list" aria-activedescendant={activeId}
          placeholder={t("modelSearch")} autoComplete="off" spellCheck={false} value={search}
          onChange={(event) => {
            const next = event.target.value;
            setSearch(next);
            searchValue.current = next;
            setActive(0);
          }}
          onKeyDown={onSearchKey} />
        <div id={listId} className="model-list" role="listbox" aria-label={t("modelSearch")}>
          {options.map((option, index) => (
            <div key={`${option.kind}-${option.kind === "use" ? option.text : option.id}-${index}`} id={`${baseId}-opt-${index}`}
              role="option" aria-selected={index === active} className="model-option"
              onMouseDown={(event) => event.preventDefault()} onMouseEnter={() => setActive(index)}
              onClick={() => choose(option)}>
              {option.kind === "model" && <>
                <span className="mono wrap-anywhere">{visible(option.id)}</span>
                {option.detail && <span className="small muted wrap-anywhere">{visible(option.detail)}</span>}
              </>}
              {option.kind === "unlisted" && <><span>{t("modelNotListed")}</span><code className="wrap-anywhere">{visible(option.id)}</code></>}
              {option.kind === "use" && <span className="wrap-anywhere">{t("modelUse", { text: visible(option.text) })}</span>}
            </div>
          ))}
        </div>
        <div className="small muted model-status" role="status">{status.join(" ")}</div>
        <ErrorNote error={error} />
        <div className="row">
          <span className="grow" />
          <Button small disabled={loading || !provider} onClick={() => loadModels(provider, true)}>{t("modelRefresh")}</Button>
        </div>
      </div>
    </div>
  );
}
