import { useEffect, useRef, useState } from "react";
import { call } from "../../api/client";
import type { ProviderUsageResult } from "../../api/types.gen";
import { toApiError, type ApiError } from "../../api/transport";
import { useText, type TFunction } from "../../text";
import { Button, Tag } from "../../ui/kit";
import { ErrorNote } from "../../ui/kit-extra";

function meterName(t: TFunction, name: ProviderUsageResult["meters"][number]["name"]): string {
  switch (name) {
    case "session": return t("usageMeterSession");
    case "weekly": return t("usageMeterWeekly");
    case "monthly": return t("usageMeterMonthly");
  }
}

function problemText(t: TFunction, problem: NonNullable<ProviderUsageResult["problem"]>): string {
  switch (problem) {
    case "not_offered": return t("usageAccountUnavailable");
    case "no_key": return t("usageAccountNoKey");
    case "refused": return t("modelRefused");
    case "unreachable": return t("usageAccountUnreachable");
    case "timeout": return t("usageAccountTimeout");
    case "bad_reply": return t("usageAccountBadReply");
  }
}

function percentText(percent: number): string {
  return Number.isInteger(percent) ? String(percent) : percent.toFixed(1).replace(/\.0$/, "");
}

function clamp(percent: number): number {
  return Math.max(0, Math.min(100, percent));
}

function ProviderUsageCard({ id }: { id: string }) {
  const { t, ago, dateTime } = useText();
  const [result, setResult] = useState<ProviderUsageResult | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [busy, setBusy] = useState(true);
  const alive = useRef(true);
  const started = useRef(false);
  const sequence = useRef(0);

  const load = (refresh: boolean) => {
    const mine = ++sequence.current;
    setBusy(true);
    setError(null);
    void call("provider.usage", { id, refresh }).then(
      (data) => {
        if (!alive.current || sequence.current !== mine) return;
        setResult(data);
        setBusy(false);
      },
      (reason) => {
        if (!alive.current || sequence.current !== mine) return;
        setError(toApiError(reason));
        setBusy(false);
      },
    );
  };

  useEffect(() => {
    alive.current = true;
    if (!started.current) {
      started.current = true;
      load(false);
    }
    return () => { alive.current = false; };
  }, [id]);

  const hasMeters = result !== null && result.meters.length > 0;
  const problem = result?.problem ? problemText(t, result.problem) : null;
  return (
    <section className="account-provider sheet" aria-label={id}>
      <div className="account-provider-head">
        <h3 className="mono">{id}</h3>
        <Button small busy={busy} aria-label={t("usageAccountRefreshAria", { provider: id })} onClick={() => load(true)}>
          {t("modelRefresh")}
        </Button>
      </div>
      {error && <ErrorNote error={error} retry={() => load(false)} />}
      {!result && busy && <p className="small muted" role="status">{t("usageAccountLoading")}</p>}
      {problem && <p className="small muted">{problem}</p>}
      {result && !hasMeters && !problem && <p className="small muted">{t("usageAccountUnavailable")}</p>}
      {hasMeters && result && (
        <ul className="account-meters">
          {result.meters.map((meter) => {
            const label = meterName(t, meter.name);
            const percent = percentText(meter.percent);
            return (
              <li key={meter.name} className="account-meter" data-limited={meter.limited ? "true" : undefined}>
                <span className="account-meter-name">{label}</span>
                <div
                  className="account-meter-bar" role="progressbar"
                  aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(meter.percent)}
                  aria-label={t("usageAccountMeterAria", { name: label, percent })}
                >
                  <span style={{ width: `${clamp(meter.percent)}%` }} />
                </div>
                <span className="account-meter-percent mono">{percent}%</span>
                <span className="account-meter-reset small muted">
                  {meter.resets_at ? t("usageAccountResets", { when: dateTime(meter.resets_at) }) : t("usageAccountNoReset")}
                </span>
                {meter.limited && <span className="account-meter-limit"><Tag tone="bad" icon="warn">{t("usageAccountLimited")}</Tag></span>}
              </li>
            );
          })}
        </ul>
      )}
      {result?.fetched_at && <p className="small muted">{t("usageAccountReadAt", { ago: ago(result.fetched_at) })}</p>}
    </section>
  );
}

export function AccountUsage({ providers }: { providers: string[] }) {
  const { t } = useText();
  if (!providers.length) return null;
  return (
    <section className="account-usage stack">
      <div className="stack" style={{ gap: 4 }}>
        <h2>{t("usageAccountTitle")}</h2>
        <p className="small muted">{t("usageAccountNote")}</p>
      </div>
      {providers.map((id) => <ProviderUsageCard key={id} id={id} />)}
    </section>
  );
}
