import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import { toApiError, type ApiError } from "../api/transport";
import type { ChatMessage, Project, Proposal } from "../api/types.gen";
import { format } from "../app/route";
import { useText, visible } from "../text";
import { Icon } from "../ui/Icon";
import { RoleIcon } from "../ui/RoleIcon";
import { applyDecidedProposals, mergeChatMessages, rememberMessages } from "./chatHistory";
import { ChatCoordinator, hasGenerating, modelForProvider } from "./chatSession";
import { Button, Tag, TextField } from "../ui/kit";
import { Confirm, ErrorNote, Loaded, Skeleton } from "../ui/kit-extra";
import { ModelPicker } from "../ui/ModelPicker";
import { splitModel } from "../ui/modelName";
import { ModelText } from "../ui/ModelText";
import { useStill } from "../ui/useStill";

export function modelPick(ref: string, currentProvider: string, defaultModel: string): { provider: string; model: string; save: boolean } {
  const next = splitModel(ref);
  const model = next.provider !== currentProvider ? modelForProvider(next.provider, defaultModel) : next.model;
  return { provider: next.provider, model, save: model !== "" };
}

export function Chat({ project }: { project: Project }) {
  const { t, dateTime } = useText();
  const id = project.doc.id;
  const threads = useQuery("chat.threads", { project_id: id }, (e) => e.kind === "chat" || e.kind === "job");
  const providers = useQuery("provider.list", {}, (e) => e.kind === "settings").data?.providers ?? [];
  const chatAgent = useQuery("agent.get", { id: "chat" }, (e) => e.kind === "document" && (!e.data?.id || e.data.id === "chat")).data;
  const [thread, setThread] = useState<string | null | undefined>(undefined);
  const [text, setText] = useState("");
  const [sent, setSent] = useState(0);
  const send = useAction();
  const modelAct = useAction();
  const list = threads.data?.threads;
  const current = thread === undefined ? list?.[0]?.id ?? null : thread;
  const currentInfo = list?.find((item) => item.id === current);
  const defaultModel = chatAgent?.doc.models[0] ?? "";
  const effectiveModel = currentInfo?.model ?? defaultModel;
  const [provider, setProvider] = useState("");
  const [modelName, setModelName] = useState("");
  const ioRef = useRef({
    createThread: async () => "", setModel: async (_id: string, _model: string | null) => {},
    sendMessage: async (_id: string, _text: string) => {}, reloadThreads: () => {},
  });
  ioRef.current = {
    createThread: async () => {
      const created = await call("chat.create", { project_id: id });
      setThread(created.id);
      return created.id;
    },
    setModel: async (threadId, model) => { await call("chat.set_model", { thread_id: threadId, model }); },
    sendMessage: async (threadId, body) => { await call("chat.send", { thread_id: threadId, text: body }); },
    reloadThreads: () => threads.reload(),
  };
  const coordinator = useRef<ChatCoordinator | null>(null);
  if (!coordinator.current) {
    coordinator.current = new ChatCoordinator({
      createThread: () => ioRef.current.createThread(),
      setModel: (threadId, model) => ioRef.current.setModel(threadId, model),
      sendMessage: (threadId, body) => ioRef.current.sendMessage(threadId, body),
      reloadThreads: () => ioRef.current.reloadThreads(),
    });
  }
  useEffect(() => { coordinator.current?.setCurrent(current ?? null); }, [current]);
  useEffect(() => {
    if (!effectiveModel) return;
    const saved = splitModel(effectiveModel);
    setProvider(saved.provider);
    setModelName(saved.model);
  }, [current, effectiveModel]);
  const pick = (next: string | null) => { setThread(next); setText(""); send.clear(); modelAct.clear(); };
  const submit = (value?: string) => {
    const body = (value ?? text).trim();
    if (!body || !modelName.trim()) return;
    void send.run(async () => {
      const target = await coordinator.current!.send(body, {
        provider, model: modelName, savedModel: currentInfo?.model ?? null, defaultModel,
      });
      if (!current) setThread(target);
      if (value === undefined) setText("");
      if (current) setSent((n) => n + 1);
    });
  };
  const saveModel = (nextProvider: string, nextModel: string, reset = false) => {
    void modelAct.run(() => coordinator.current!.saveModel(nextProvider, nextModel, reset));
  };
  const pickModel = (ref: string) => {
    const next = modelPick(ref, provider, defaultModel);
    setProvider(next.provider);
    setModelName(next.model);
    if (next.save) saveModel(next.provider, next.model);
  };
  const archive = () => {
    if (!current) return;
    void modelAct.run(async () => {
      await call("chat.archive", { thread_id: current });
      const next = list?.find((item) => item.id !== current);
      setThread(next?.id ?? null);
      threads.reload();
    });
  };
  const providerOff = (pid: string) => {
    const found = providers.find((p) => p.id === pid);
    return !!found && (found.key === "missing" || found.claude?.signed_in === false);
  };
  const providerLabel = (pid: string, base = undefined as string | undefined) => {
    const found = providers.find((p) => p.id === pid);
    if (!found) return base ?? pid;
    const off = found.key === "missing" || found.claude?.signed_in === false;
    return off ? `${base ?? pid} · ${found.claude ? t("signedOut") : t("chatModelUnavailable")}` : (base ?? pid);
  };
  const labelFor = (item: { id: string; title: string; last_at: string; pending_job_id?: string | null }) =>
    `${item.title || t("chatUntitled")} · ${dateTime(item.last_at)}${item.pending_job_id ? ` · ${t("chatGenerating")}` : ""}`;
  const anyGenerating = hasGenerating(list);
  return (
    <aside className="chat sheet" aria-label={t("chatAsideAria")}>
      <header className="row chat-head">
        <h2 className="grow">{t("chatTitle")}</h2>
        {anyGenerating && <Tag tone="run" icon="spin">{t("chatGenerating")}</Tag>}
        {current && <Button kind="quiet" small icon="plus" onClick={() => pick(null)}>{t("chatNew")}</Button>}
        {current && <Confirm kind="quiet" small label={t("chatArchive")} ask={t("chatArchiveAsk")} busy={modelAct.busy} onYes={archive} />}
      </header>
      {list && list.length > 0 && (
        <div className="chat-history">
          <select className="select" aria-label={t("chatConversationAria")} value={current ?? ""} onChange={(e) => pick(e.target.value || null)}>
            <option value="">{t("chatNewConversation")}</option>
            {list.map((item) => <option key={item.id} value={item.id}>{labelFor(item)}</option>)}
          </select>
        </div>
      )}
      <div className="chat-model">
        <span className="field-label">{t("chatModelLabel")}</span>
        <div className="row" style={{ flexWrap: "wrap", gap: 6 }}>
          <ModelPicker value={provider ? `${provider}/${modelName}` : ""} providers={providers} n={1}
            providerAria={t("chatModelProvider")} modelAria={t("chatModelName")}
            optionLabel={(p) => providerLabel(p.id)} onChange={pickModel} />
          {currentInfo?.model && <Button small kind="quiet" onClick={() => saveModel(provider, "", true)}>{t("chatModelReset")}</Button>}
          {provider && providerOff(provider) && <Tag tone="bad" icon="key">{t("chatModelUnavailable")}</Tag>}
        </div>
        {!currentInfo?.model && defaultModel && <p className="field-hint">{t("chatModelDefault", { model: defaultModel })}</p>}
        <ErrorNote error={modelAct.error} />
      </div>
      <ErrorNote error={send.error} />
      <Loaded query={threads}>{() => <Thread key={current ?? "new"} project={project} thread={current} text={text} setText={setText} submit={submit} sendBusy={send.busy} sent={sent} modelReady={!!modelName.trim()} />}</Loaded>
    </aside>
  );
}

function Thread({ project, thread, text, setText, submit, sendBusy, sent, modelReady }: {
  project: Project; thread: string | null; text: string; setText: (value: string) => void;
  submit: (value?: string) => void; sendBusy: boolean; sent: number; modelReady: boolean;
}) {
  const { t, backendText } = useText();
  const query = useQuery("chat.messages", thread ? { thread_id: thread, limit: 100 } : null, (e) => (e.kind === "chat" && e.data.thread_id === thread) || e.kind === "job");
  const { reload } = query;
  const [older, setOlder] = useState<ChatMessage[]>([]);
  const [seen, setSeen] = useState<ReadonlyMap<number, ChatMessage>>(() => new Map());
  const [decided, setDecided] = useState<ReadonlyMap<number, Proposal>>(() => new Map());
  const [noMore, setNoMore] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderError, setOlderError] = useState<ApiError | null>(null);
  const act = useAction();
  const box = useRef<HTMLDivElement>(null);
  const lines = useRef<HTMLDivElement>(null);
  const still = useStill(lines);
  const stick = useRef(true);
  const prepend = useRef<{ height: number; top: number } | null>(null);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => { if (sent > 0 && thread) reload(); }, [sent, thread, reload]);
  const page = useMemo(() => query.data?.messages ?? [], [query.data]);
  useEffect(() => {
    if (!query.data) return;
    setSeen((old) => rememberMessages(old, page));
  }, [query.data, page]);
  const merged = useMemo(() => mergeChatMessages([...seen.values()], older, page), [seen, older, page]);
  const messages = useMemo(() => applyDecidedProposals(merged, decided), [merged, decided]);
  const rememberDecided = (proposal: Proposal) => {
    setDecided((old) => new Map(old).set(proposal.id, proposal));
  };
  const job = query.data?.pending_job;
  const thinking = job?.state === "queued" || job?.state === "running";
  const lastUser = [...messages].reverse().find((m) => m.author === "user");
  const canOlder = !noMore && messages.length > 0 && (older.length > 0 || page.length >= 100);
  const loadOlder = () => {
    if (!thread || loadingOlder || !canOlder || !messages.length) return;
    const first = messages[0]!.id;
    const beforeHeight = box.current?.scrollHeight ?? 0;
    const beforeTop = box.current?.scrollTop ?? 0;
    setLoadingOlder(true);
    setOlderError(null);
    void call("chat.messages", { thread_id: thread, before: first, limit: 100 }).then(
      (data) => {
        if (!alive.current) return;
        if (data.messages.length < 100) setNoMore(true);
        if (data.messages.length) {
          prepend.current = { height: beforeHeight, top: beforeTop };
          setOlder((all) => [...data.messages, ...all]);
        }
      },
      (reason) => { if (alive.current) setOlderError(toApiError(reason)); },
    ).finally(() => { if (alive.current) setLoadingOlder(false); });
  };
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    const jump = prepend.current;
    if (jump) {
      el.scrollTop = el.scrollHeight - jump.height + jump.top;
      prepend.current = null;
    } else if (stick.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [messages.length, thinking]);
  const stop = (jobId: string) => void act.run(async () => { await call("job.cancel", { id: jobId }); reload(); });
  return (
    <>
      <div className="chat-lines" ref={box} tabIndex={0} aria-live="polite"
        onScroll={(e) => {
          const target = e.currentTarget;
          stick.current = target.scrollHeight - target.scrollTop - target.clientHeight < 40;
          if (target.scrollTop < 40 && canOlder && !loadingOlder) loadOlder();
        }}>
        <div className="chat-lines-in" ref={lines}>
        {!messages.length && !query.loading && !older.length && (
          <div className="chat-hello">
            <RoleIcon role="chat" size={56} />
            <p>{t("chatHelloPrefix")} <strong>{project.doc.name}</strong>{t("chatHelloSuffix")}</p>
          </div>
        )}
        <ErrorNote error={query.error} retry={query.reload} />
        {query.loading && !messages.length && <Skeleton lines={3} />}
        {loadingOlder && <p className="muted small" role="status">{t("chatLoadingOlder")}</p>}
        {olderError && <ErrorNote error={olderError} retry={loadOlder} />}
        {messages.map((m) => <Message key={m.id} m={m} project={project} still={still} onDecided={rememberDecided} />)}
        {thinking && <p className="row muted small" role="status"><Icon name="spin" />{t("chatThinking")}<Button kind="quiet" small disabled={!still} onClick={() => stop(job!.id)}>{t("chatStop")}</Button></p>}
        {job?.state === "failed" && <div className="notice notice-bad"><Icon name="warn" /><span className="grow wrap-anywhere small">{t("chatFailed")} {backendText(job.error ?? "")}</span>{lastUser && <Button small busy={sendBusy} onClick={() => submit(lastUser.text)}>{t("retry")}</Button>}</div>}
        <ErrorNote error={act.error} />
        </div>
      </div>
      <form className="chat-form" onSubmit={(e) => { e.preventDefault(); if (text.trim() && modelReady && !thinking && !sendBusy) submit(); }}>
        <textarea className="textarea" aria-label={t("chatMessageAria")} rows={2} placeholder={t("chatMessagePlaceholder")} value={text} maxLength={30000} onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); if (text.trim() && modelReady && !thinking && !sendBusy) submit(); } }} />
        <Button kind="primary" icon="send" type="submit" aria-label={t("chatSend")} busy={sendBusy} disabled={!text.trim() || !modelReady || thinking} />
      </form>
    </>
  );
}

function Message({ m, project, still, onDecided }: { m: ChatMessage; project: Project; still: boolean; onDecided: (proposal: Proposal) => void }) {
  const { t } = useText();
  return (
    <article className={`message message-${m.author}`}>
      <span className="sr-only">{m.author === "user" ? t("chatYou") : t("chatFactory")}</span>
      {m.author === "user" ? <p className="wrap-anywhere selectable" style={{ whiteSpace: "pre-wrap" }}>{m.text}</p> : <ModelText>{m.text}</ModelText>}
      {m.proposals.map((p) => <ProposalCard key={p.id} p={p} project={project} still={still} onDecided={onDecided} />)}
    </article>
  );
}

function ProposalCard({ p, project, still, onDecided }: { p: Proposal; project: Project; still: boolean; onDecided: (proposal: Proposal) => void }) {
  const { t, priorityName, templateName, ticketTitle } = useText();
  const act = useAction();
  const params = p.params as { title?: string; template?: string; priority?: string; fields?: Record<string, unknown>; assumptions?: string[]; text?: string; id?: string; start?: boolean; now?: boolean };
  const [title, setTitle] = useState(params.title ?? "");
  const pending = p.state === "pending";
  const target = useQuery("ticket.get", params.id ? { id: params.id } : null);
  const made = p.result as { id?: string; ticket_id?: string } | null | undefined;
  const madeId = typeof made?.id === "string" ? made.id : typeof made?.ticket_id === "string" ? made.ticket_id : params.id;
  const confirm = () => void act.run(async () => {
    const answer = await call("proposal.confirm", { id: p.id, params: params.title !== undefined && title !== params.title ? { ...p.params, title } : null });
    onDecided(answer.proposal);
  });
  const dismiss = () => void act.run(async () => {
    onDecided(await call("proposal.dismiss", { id: p.id }));
  });
  const what = (kind: Proposal["kind"]): [string, string] => {
    switch (kind) {
      case "ticket.create": return [t("proposalCreate"), t("proposalCreateAction")];
      case "ticket.change": return [t("proposalChange"), t("proposalChangeAction")];
      case "ticket.start": return [t("proposalStart"), t("proposalStartAction")];
      case "ticket.cancel": return [t("proposalCancel"), t("proposalCancelAction")];
      case "ticket.retry": return [t("proposalRetry"), t("proposalRetryAction")];
      case "ticket.priority": return [t("proposalPriority"), t("proposalPriorityAction")];
    }
  };
  const fieldLabel = (key: string) => {
    switch (key) {
      case "description": return t("fieldDescription");
      case "acceptance": return t("fieldAcceptance");
      case "motivation": return t("fieldMotivation");
      case "context": return t("fieldContext");
      case "actual": return t("fieldActual");
      case "expected": return t("fieldExpected");
      case "steps": return t("fieldSteps");
      case "target": return t("fieldTarget");
      case "question": return t("fieldQuestion");
      case "hypotheses": return t("fieldHypotheses");
      case "scope": return t("fieldScope");
      default: return key;
    }
  };
  const stateText = [params.template && templateName(params.template), params.priority && t("proposalPrioritySummary", { priority: priorityName(params.priority) }), params.start && t("proposalStartNow"), params.now && t("proposalInterruptNow")].filter(Boolean).join(", ");
  return (
    <section className="proposal" aria-label={what(p.kind)[0]}>
      <h3>{what(p.kind)[0]}</h3>
      {params.id && <p className="wrap-anywhere">«{target.data ? visible(ticketTitle(target.data.ticket.title, target.data.ticket.kind)) : params.id}»</p>}
      {params.title !== undefined && (pending ? <TextField label={t("proposalTitleLabel")} value={title} onChange={(e) => setTitle(e.target.value)} hint={visible(title) !== title ? <span className="wrap-anywhere">{visible(title)}</span> : undefined} /> : <p><strong className="wrap-anywhere">{visible(params.title)}</strong></p>)}
      <p className="small muted">{stateText}</p>
      {params.text && <p className="well wrap-anywhere">{visible(params.text)}</p>}
      {Object.entries(params.fields ?? {}).map(([k, v]) => (Array.isArray(v) ? v.length > 0 : !!v) && (
        <div key={k}><p className="field-label">{fieldLabel(k)}</p>{Array.isArray(v) ? <ul className="bullets">{v.map((x, i) => <li key={i} className="wrap-anywhere">{visible(String(x))}</li>)}</ul> : <p className="wrap-anywhere" style={{ whiteSpace: "pre-wrap" }}>{visible(String(v))}</p>}</div>
      ))}
      {!!params.assumptions?.length && <div><p className="field-label">{t("proposalAssumptions")}</p><ul className="bullets">{params.assumptions.map((a, i) => <li key={i} className="wrap-anywhere">{visible(a)}</li>)}</ul></div>}
      {pending ? <div className="row"><Button small kind="primary" busy={act.busy} disabled={!still} onClick={confirm}>{what(p.kind)[1]}</Button><Button small kind="quiet" disabled={act.busy || !still} onClick={dismiss}>{t("proposalDismiss")}</Button></div>
        : p.state === "confirmed" ? <p className="row"><Tag tone="ok" icon="check">{t("proposalDone")}</Tag>{madeId && <a href={format({ at: "ticket", project: project.doc.id, ticket: madeId })}>{t("viewTicket")}</a>}</p>
        : <Tag icon="cross">{t("proposalDiscarded")}</Tag>}
      <ErrorNote error={act.error} />
    </section>
  );
}
