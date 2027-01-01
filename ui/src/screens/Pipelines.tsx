import { useEffect, useMemo, useRef, useState } from "react";
import { call, transport, useAction, useQuery } from "../api/client";
import { toApiError, type ApiError } from "../api/transport";
import type { AgentDoc, Issue, PipelineDoc, PipelineGetResult, PipelineRow } from "../api/types.gen";
import { clearDraft, draft, getReturnPoint, saveDraft, setReturnPoint, takeReturnPoint } from "../app/place";
import { usePipeline, useToast } from "../app/shared";
import { format, go } from "../app/route";
import { AgentPanel } from "../pipeline/AgentPanel";
import { Board, nodeName, type BoardViewport } from "../pipeline/Board";
import { connect, insertAfter, insertBeside, isBack, outcomes, remove, setAgent, target, update, writes, type NewNode, type Node } from "../pipeline/model";
import { Stages } from "../pipeline/Stages";
import { getLang, useText } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Check, Dialog, Select, Tag, TextArea, TextField } from "../ui/kit";
import { Confirm, ErrorNote, Loaded, Skeleton } from "../ui/kit-extra";
import { ImportDialog } from "./ImportDialog";
import { isNameTaken, pipelineIdFor, starterPipeline, type PipelineKind } from "./creator";

type EditorView = { selected: string | null; viewport: BoardViewport | null };
const editorViews = new Map<string, EditorView>();

export function Pipelines({ id, creating = false }: { id?: string; creating?: boolean }) {
  const { t } = useText();
  const query = useQuery("pipeline.list", {}, (e) => e.kind === "document" || e.kind === "settings");
  const [importing, setImporting] = useState(false);
  if (id) return <Edit key={id} id={id} />;
  return (
    <div className="pipe-list">
      <header className="row">
        <h1 className="grow">{t("pipelinesTitle")}</h1>
        <Button icon="import" onClick={() => setImporting(true)}>{t("importAction")}</Button>
        <Button kind="primary" icon="plus" onClick={() => go({ at: "new-pipeline" })}>{t("newPipeline")}</Button>
      </header>
      <Loaded query={query}>{({ pipelines, defaults }) => <>
        {(["work", "merge", "research", "subdivide", "plan"] as const).map((kind) => (
          <section className="stack" key={kind}><h2>{t(kind === "work" ? "pipelinesWork" : kind === "merge" ? "pipelinesMerge" : kind === "research" ? "pipelinesResearch" : kind === "plan" ? "pipelinesPlan" : "pipelinesSubdivide")}</h2>
            {pipelines.filter((p) => p.kind === kind).map((p) => <Card key={p.id} p={p} isDefault={kind === "plan" || defaults[kind] === p.id} />)}
          </section>
        ))}
        {creating && <NewPipelineDialog pipelines={pipelines} onClose={() => go({ at: "pipelines" })} />}
      </>}</Loaded>
      {importing && <ImportDialog onClose={() => setImporting(false)} />}
    </div>
  );
}

function NewPipelineDialog({ pipelines, onClose }: { pipelines: PipelineRow[]; onClose: () => void }) {
  const { t, pipelineName } = useText();
  const toast = useToast();
  const [name, setName] = useState("");
  const [kind, setKind] = useState<PipelineKind>("work");
  const [source, setSource] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const id = pipelineIdFor(name);
  const taken = isNameTaken(error);
  const help = kind === "work" ? "pipelineKindWorkHelp" : kind === "research" ? "pipelineKindResearchHelp" : kind === "subdivide" ? "pipelineKindSubdivideHelp" : "pipelineKindMergeHelp";
  const sources = pipelines.filter((p) => p.kind === kind);
  const create = () => void (async () => {
    setBusy(true);
    setError(null);
    try {
      const base = source ? (await call("pipeline.get", { id: source })).doc : starterPipeline(kind, id, name.trim());
      const doc = { ...base, id, name: name.trim(), layout: {} };
      await call("pipeline.save", { doc, base_hash: null });
      clearDraft(id);
      toast(t("pipelineSaved", { name: name.trim() }));
      go({ at: "pipelines", pipeline: id });
    } catch (reason) {
      setError(toApiError(reason));
    } finally {
      setBusy(false);
    }
  })();
  return (
    <Dialog title={t("newPipeline")} onClose={onClose} footer={<><Button onClick={onClose}>{t("back")}</Button><Button kind="primary" busy={busy} disabled={!name.trim()} onClick={create}>{t("create")}</Button></>}>
      <TextField
        label={t("nameLabel")} autoFocus maxLength={60} value={name}
        onChange={(e) => { setName(e.target.value); if (taken) setError(null); }}
        error={taken ? t("pipelineNameTaken") : undefined}
        hint={name.trim() ? <>{t("newPipelineIdHintPre")}<code>{id}</code>{t("newPipelineIdHintPost")}</> : undefined}
      />
      <Select label={t("newPipelineKindLabel")} value={kind} onChange={(e) => { setKind(e.target.value as PipelineKind); setSource(""); if (error) setError(null); }}>
        <option value="work">{t("pipelineKindWork")}</option>
        <option value="research">{t("pipelineKindResearch")}</option>
        <option value="merge">{t("pipelineKindMerge")}</option>
        <option value="subdivide">{t("pipelineKindSubdivide")}</option>
      </Select>
      <p className="small muted">{t(help)}</p>
      <Select label={t("pipelineStartFrom")} value={source} onChange={(e) => { setSource(e.target.value); if (error) setError(null); }}>
        <option value="">{t("pipelineBlank")}</option>
        {sources.map((p) => <option key={p.id} value={p.id}>{pipelineName(p)}</option>)}
      </Select>
      {!taken && <ErrorNote error={error} />}
    </Dialog>
  );
}

function Card({ p, isDefault }: { p: PipelineRow; isDefault: boolean }) {
  const { t, pipelineName } = useText();
  const pipeline = usePipeline({ id: p.id });
  const act = useAction();
  const name = pipelineName(p);
  return (
    <div className="stack">
      <a className="pipe-card sheet" href={format({ at: "pipelines", pipeline: p.id })}>
        <span className="row"><strong className="playing-title">{name}</strong>{p.builtin && <Tag>{t("pipelineBuiltin")}</Tag>}{isDefault && <Tag tone="ok" icon="check">{t("pipelineDefault")}</Tag>}{p.issues.some((i) => i.severity === "error") && <Tag tone="bad" icon="warn">{t("pipelineUnusable")}</Tag>}
          <span className="grow" />{!isDefault && <Button small kind="quiet" busy={act.busy} onClick={(e) => { e.preventDefault(); void act.run(() => call("pipeline.set_default", { kind: p.kind, id: p.id })); }}>{t("pipelineUseDefault")}</Button>}</span>
        {pipeline && <Stages compact stages={pipeline.stages} states={Object.fromEntries(pipeline.stages.flatMap((stage) => stage.slots).map((s) => [s.id, "ok" as const]))} plain label={t("pipelineStagesOf", { name })} />}
      </a>
      <ErrorNote error={act.error} />
    </div>
  );
}

function Edit({ id }: { id: string }) {
  const query = useQuery("pipeline.get", { id });
  const list = useQuery("agent.list", {}, (e) => e.kind === "document");
  const [agentDocs, setAgentDocs] = useState<Record<string, AgentDoc> | null>(null);
  const [failed, setFailed] = useState<ApiError | null>(null);
  const [attempt, setAttempt] = useState(0);
  const ids = list.data?.agents.map((a) => a.id).join(" ");
  useEffect(() => {
    if (!list.data) return;
    if (!ids) { setAgentDocs({}); setFailed(null); return; }
    let live = true;
    setFailed(null);
    void Promise.all(ids.split(" ").map((a) => call("agent.get", { id: a }))).then(
      (all) => { if (live) setAgentDocs(Object.fromEntries(all.map((a) => [a.doc.id, a.doc]))); },
      (reason) => { if (live) setFailed(toApiError(reason)); },
    );
    return () => { live = false; };
  }, [ids, list.data, attempt]);
  return <div className="pipe-page"><Loaded query={query} lines={8}>{(got) => {
    if (agentDocs) return <Editor got={got} agentDocs={agentDocs} />;
    if (failed) return <ErrorNote error={failed} retry={() => setAttempt((n) => n + 1)} />;
    if (list.error) return <ErrorNote error={list.error} retry={list.reload} />;
    return <Skeleton lines={8} />;
  }}</Loaded></div>;
}

function Editor({ got, agentDocs }: { got: PipelineGetResult; agentDocs: Record<string, AgentDoc> }) {
  const { t, pipelineName, issueText } = useText();
  const [boot] = useState(() => {
    const saved = draft(got.doc.id);
    let view: EditorView | null = editorViews.get(got.doc.id) ?? null;
    const point = getReturnPoint<EditorView>();
    if (point && point.route.at === "pipelines" && point.route.pipeline === got.doc.id && point.view) view = point.view;
    return { saved, view };
  });
  const [base, setBase] = useState(boot.saved?.base ?? got);
  const [past, setPast] = useState<PipelineDoc[]>(boot.saved?.past ?? []);
  const [doc, setDocNow] = useState<PipelineDoc>(boot.saved?.doc ?? got.doc);
  const [selected, setSelected] = useState<string | null>(boot.view?.selected ?? null);
  const [restored, setRestored] = useState(!!boot.saved);
  const [issues, setIssues] = useState<Issue[]>(got.issues);
  const [naming, setNaming] = useState(false);
  const viewport = useRef<BoardViewport | null>(boot.view?.viewport ?? null);
  const act = useAction();
  const toast = useToast();
  const listQuery = useQuery("pipeline.list", {}, (e) => e.kind === "document" || e.kind === "settings");
  const agents = useMemo(() => ({ ...got.agents, ...agentDocs }), [got.agents, agentDocs]);
  const setDoc = (next: PipelineDoc) => { setPast((p) => [...p.slice(-49), doc]); setDocNow(next); };
  const undo = () => { const last = past.at(-1); if (last) { setPast(past.slice(0, -1)); setDocNow(last); } };
  const changed = JSON.stringify(doc) !== JSON.stringify(base.doc);
  const errors = issues.filter((i) => i.severity === "error");
  const defaults = listQuery.data?.defaults;
  const isDefault = defaults !== undefined && (base.doc.kind === "plan" || defaults[base.doc.kind] === base.doc.id);
  const defaultBlocked = changed || errors.length > 0;
  const defaultBlockedReason = changed ? t("pipelineDefaultUnsaved") : errors.length > 0 ? t("pipelineDefaultErrors") : undefined;
  const shownName = base.builtin && doc.name === base.doc.name ? pipelineName({ id: base.doc.id, name: doc.name, builtin: true }) : doc.name;
  const node = doc.nodes.find((n) => n.id === selected);
  const removable = (n: Node) => n.type !== "integrate" && n.type !== "report" && n.type !== "merge" && n.type !== "split";
  const select = (next: string | null) => {
    setSelected(next);
    editorViews.set(got.doc.id, { selected: next, viewport: viewport.current });
  };
  const rememberViewport = (next: BoardViewport) => {
    viewport.current = next;
    editorViews.set(got.doc.id, { selected, viewport: next });
  };
  const discard = () => {
    clearDraft(got.doc.id);
    setBase(got);
    setPast([]);
    setDocNow(got.doc);
    setIssues(got.issues);
    setRestored(false);
    if (selected && !got.doc.nodes.some((n) => n.id === selected)) select(null);
  };

  useEffect(() => {
    const point = getReturnPoint();
    if (point && point.route.at === "pipelines" && point.route.pipeline === got.doc.id) takeReturnPoint();
  }, [got.doc.id]);
  useEffect(() => { editorViews.set(got.doc.id, { selected, viewport: viewport.current }); }, [got.doc.id, selected]);
  useEffect(() => { saveDraft(got.doc.id, { base, doc, past }); }, [got.doc.id, base, doc, past]);
  useEffect(() => {
    if (restored && JSON.stringify(doc) === JSON.stringify(base.doc)) setRestored(false);
  }, [restored, doc, base]);
  useEffect(() => {
    let live = true;
    const timer = setTimeout(() => void call("pipeline.validate", { doc }).then((r) => live && setIssues(r.issues), () => {}), 250);
    return () => { live = false; clearTimeout(timer); };
  }, [doc]);
  useEffect(() => {
    const keys = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement;
      if (e.key === "Escape") {
        if (target.closest("dialog")) return;
        if (target.closest(".pipe-side") && target.closest("input, textarea, select, [contenteditable]")) { e.preventDefault(); target.blur(); return; }
        if (!target.closest("input, textarea, select, [contenteditable]")) select(null);
        return;
      }
      if (target.closest("input, textarea, select, dialog, [contenteditable]")) return;
      if (e.key === "z" && e.ctrlKey) { e.preventDefault(); undo(); }
      if (e.key === "Delete" && node && removable(node) && !target.closest(".pipe-side, button, a")) { setDoc(remove(doc, node.id, agents)); select(null); }
    };
    addEventListener("keydown", keys);
    return () => removeEventListener("keydown", keys);
  });

  const save = (as?: { id: string; name: string }) => void act.run(async () => {
    const next = as ? { ...doc, ...as } : doc;
    const { hash } = await call("pipeline.save", { doc: next, base_hash: as ? null : base.hash });
    clearDraft(got.doc.id);
    if (as) clearDraft(as.id);
    setRestored(false);
    toast(t("pipelineSaved", { name: next.name }));
    if (as) { setNaming(false); go({ at: "pipelines", pipeline: as.id }); } else { setBase({ ...base, doc: next, hash }); setPast([]); }
  });
  const pick = (r: { doc: PipelineDoc; id: string }) => { setDoc(r.doc); select(r.id); };
  const editAgent = (agentId: string) => {
    const view: EditorView = { selected, viewport: viewport.current };
    editorViews.set(got.doc.id, view);
    setReturnPoint({ agent: agentId, route: { at: "pipelines", pipeline: got.doc.id }, view });
    go({ at: "agents", agent: agentId });
  };

  return (
    <>
      <header className="row">
        <Button kind="quiet" small icon="left" onClick={() => go({ at: "pipelines" })}>{t("pipelinesTitle")}</Button>
        <h1 className="truncate">{shownName}</h1>{base.builtin && <Tag>{t("pipelineBuiltin")}</Tag>}
        {isDefault && <Tag tone="ok" icon="check">{t("pipelineDefault")}</Tag>}
        <span className="grow" />
        {defaults !== undefined && !isDefault && <Button small busy={act.busy} disabled={defaultBlocked} title={defaultBlockedReason ?? t("pipelineDefaultScope")} onClick={() => void act.run(() => call("pipeline.set_default", { kind: base.doc.kind, id: base.doc.id }))}>{t("pipelineUseDefault")}</Button>}
        <Button small onClick={undo} disabled={!past.length} title="Ctrl+Z">{t("pipelineUndo")}</Button>
        <Button small onClick={() => setDoc({ ...doc, layout: {} })} disabled={!Object.keys(doc.layout).length}>{t("pipelineArrange")}</Button>
        <Button small icon="export" onClick={() => void act.run(() => transport.saveExport("pipeline", base.doc.id, getLang()))}>{t("exportAction")}</Button>
        {!base.builtin && <Confirm small label={t("delete")} ask={t("pipelineDeleteAsk")} busy={act.busy} onYes={() => void act.run(async () => { await call("pipeline.delete", { id: base.doc.id }); clearDraft(got.doc.id); editorViews.delete(got.doc.id); go({ at: "pipelines" }); })} />}
        <Button small onClick={() => { act.clear(); setNaming(true); }}>{base.builtin ? t("pipelineSaveCopy") : t("pipelineSaveAs")}</Button>
        {!base.builtin && <Button small kind="primary" busy={act.busy} disabled={!changed || errors.length > 0} onClick={() => save()}>{t("save")}</Button>}
      </header>
      {restored && <div className="notice draft-notice"><Icon name="edit" /><span className="grow">{t("draftRestored")}</span><Button small onClick={discard}>{t("draftDiscard")}</Button></div>}
      {!naming && <ErrorNote error={act.error} />}
      <div className="pipe-body">
        <div className="board">
          <Board doc={doc} agents={agents} issues={issues} selected={selected} locked={false} onSelect={select}
            initialViewport={boot.view?.viewport ?? null} onViewportChange={rememberViewport}
            onMove={(id, at) => setDocNow((d) => ({ ...d, layout: { ...d.layout, [id]: at } }))} onConnect={(from, on, to) => setDoc(connect(doc, from, on, to))} />
        </div>
        <aside className="pipe-side sheet" aria-label={t("inspectorAria")}>
          {node ? <Inspector key={node.id} doc={doc} node={node} agents={agents} setDoc={setDoc} pick={pick} onEditAgent={editAgent} onRemove={removable(node) ? () => { setDoc(remove(doc, node.id, agents)); select(null); } : undefined} onSelect={select} />
            : <General doc={doc} agents={agents} setDoc={setDoc} builtin={base.builtin && doc.name === base.doc.name} />}
          {issues.length > 0 && <section className="issues"><h3>{errors.length ? t("issuesBlocking") : t("issuesNotes")}</h3>
            {issues.map((i, n) => <button key={n} type="button" className={`issue-${i.severity}`} onClick={() => i.node_id && select(i.node_id)}><Icon name="warn" /><span className="wrap-anywhere">{issueText(i)}</span></button>)}</section>}
        </aside>
      </div>
      {naming && <SaveAs name={base.builtin ? `${shownName} 2` : `${doc.name} 2`} busy={act.busy} blocked={errors.length > 0} error={act.error} onClearError={act.clear} onClose={() => { setNaming(false); act.clear(); }} onSave={save} />}
    </>
  );
}

function SaveAs({ name: first, busy, blocked, error, onClearError, onClose, onSave }: { name: string; busy: boolean; blocked: boolean; error: ApiError | null; onClearError: () => void; onClose: () => void; onSave: (as: { id: string; name: string }) => void }) {
  const { t } = useText();
  const [name, setName] = useState(first);
  const taken = isNameTaken(error);
  return <Dialog title={t("saveAsTitle")} onClose={onClose} footer={<><Button onClick={onClose}>{t("back")}</Button><Button kind="primary" busy={busy} disabled={!name.trim() || blocked} onClick={() => onSave({ id: pipelineIdFor(name), name: name.trim() })}>{t("save")}</Button></>}>
    <TextField label={t("saveAsNameLabel")} autoFocus maxLength={60} value={name} onChange={(e) => { setName(e.target.value); if (taken) onClearError(); }} error={taken ? t("pipelineNameTaken") : undefined} hint={<>{t("saveAsHintPre")}<code>{pipelineIdFor(name)}</code>{t("saveAsHintPost")}</>} />
    {blocked && <p className="field-error">{t("saveAsBlocked")}</p>}{!taken && <ErrorNote error={error} />}
  </Dialog>;
}

function General({ doc, agents, setDoc, builtin }: { doc: PipelineDoc; agents: Record<string, AgentDoc>; setDoc: (d: PipelineDoc) => void; builtin: boolean }) {
  const { t, pieceName, pipelineName, pipelineNodeLabel } = useText();
  const writers = doc.nodes.filter((n) => n.type === "agent" && writes(agents[n.agent]));
  return <>
    <p className="muted">{t("generalHint")}</p>
    <TextField label={t("nameLabel")} maxLength={60} value={builtin ? pipelineName({ id: doc.id, name: doc.name, builtin: true }) : doc.name} onChange={(e) => setDoc({ ...doc, name: e.target.value })} />
    {doc.kind !== "research" && doc.kind !== "subdivide" && doc.kind !== "plan" && <>
      <Select label={t("fixerLabel")} hint={t("fixerHint")} value={doc.fixer ?? ""} onChange={(e) => setDoc({ ...doc, fixer: e.target.value || null })}>{!doc.fixer && <option value="">{t("choose")}</option>}{writers.map((n) => <option key={n.id} value={n.id}>{nodeName(n, agents, pieceName, pipelineNodeLabel)}</option>)}</Select>
      <TextField label={t("buildRoundsLabel")} type="number" min={1} max={10} hint={t("buildRoundsHint")} value={doc.limits.build_rounds} onChange={(e) => setDoc({ ...doc, limits: { ...doc.limits, build_rounds: Number(e.target.value) } })} />
      <TextField label={t("conflictRoundsLabel")} type="number" min={0} max={5} value={doc.limits.conflict_rounds} onChange={(e) => setDoc({ ...doc, limits: { ...doc.limits, conflict_rounds: Number(e.target.value) } })} />
    </>}
  </>;
}

function Inspector({ doc, node, agents, setDoc, pick, onRemove, onSelect, onEditAgent }: {
  doc: PipelineDoc; node: Node; agents: Record<string, AgentDoc>; setDoc: (d: PipelineDoc) => void; pick: (r: { doc: PipelineDoc; id: string }) => void; onRemove: (() => void) | undefined; onSelect: (id: string) => void; onEditAgent: (id: string) => void;
}) {
  const { t, roleName, pieceName, whenName, pipelineNodeLabel } = useText();
  const subdivide = doc.kind === "subdivide";
  const agent = node.type === "agent" ? agents[node.agent] : undefined;
  const baseUsable = Object.values(agents).filter((a) => a.role !== "chat" && a.role !== "intake").sort((a, b) => a.name.localeCompare(b.name));
  const usable = subdivide ? baseUsable.filter((a) => a.role === "splitter") : baseUsable;
  const inGroup = node.type === "agent" && !!node.group;
  const tops = doc.nodes.filter((n) => n.id !== node.id && !(n.type === "agent" && n.group));
  const verdicts = usable.filter((a) => !writes(a) && a.role !== "lead");
  const parallel = !subdivide && (node.type === "group" || (!!agent && !writes(agent) && agent.role !== "lead"));
  const add = (value: string) => {
    const [how, what] = value.split(":") as [string, string];
    if (how === "beside") pick(insertBeside(doc, node.id, what));
    else pick(insertAfter(doc, node.id, (how === "agent" ? { type: "agent", agent: what } : { type: how }) as NewNode, agents));
  };
  const hasForward = outcomes(node, agents).some((on) => !isBack(on));
  const about = node.type === "checks" ? t("aboutChecks") : node.type === "approval" ? t("aboutApproval") : node.type === "integrate" ? t("aboutIntegrate") : node.type === "merge" ? t("aboutMerge") : node.type === "report" ? t("aboutReport") : node.type === "split" ? t("aboutSplit") : node.type === "group" ? t("aboutGroup") : null;
  const agentFields = node.type === "agent" ? <>
    <Select label={t("agentLabel")} value={node.agent} onChange={(e) => setDoc(setAgent(doc, node.id, e.target.value, agents))}>
      {!agent && <option value={node.agent}>{t("agentMissing", { id: node.agent })}</option>}
      {(inGroup ? verdicts : usable).map((a) => <option key={a.id} value={a.id}>{a.name}, {roleName(a.role).toLowerCase()}</option>)}
    </Select>
    {!writes(agent) && agent?.role !== "lead" && <Check checked={node.optional} onChange={(optional) => setDoc(update(doc, node.id, { optional }))}>{t("leaderOptional")}</Check>}
  </> : null;
  const pieceFields = <>
    {node.type === "group" && <TextField label={t("nameLabel")} maxLength={40} value={node.label} onChange={(e) => setDoc(update(doc, node.id, { label: e.target.value }))} />}
    {node.type === "question" && <TextArea label={t("questionPromptLabel")} hint={t("questionPromptHint")} value={node.text} onChange={(e) => setDoc(update(doc, node.id, { text: e.target.value }))} />}
    {node.type === "condition" && <Condition node={node} onChange={(test) => setDoc(update(doc, node.id, { test }))} />}
  </>;
  const tail = <>
    {(hasForward || inGroup || parallel) && <Select label={t("addPieceLabel")} value="" onChange={(e) => e.target.value && add(e.target.value)}>
      <option value="">{t("addPieceChoose")}</option>
      {hasForward && <optgroup label={t("addPieceAfter")}>
        {usable.filter((a) => a.role !== "lead").map((a) => <option key={a.id} value={`agent:${a.id}`}>{a.name}, {roleName(a.role).toLowerCase()}</option>)}
        {subdivide ? <option value="split:">{t("pieceSplit")}</option> : <>
          {!doc.nodes.some((n) => n.type === "checks") && <option value="checks:">{t("pieceChecks")}</option>}
          <option value="approval:">{t("pieceApproval")}</option><option value="question:">{t("pieceQuestion")}</option><option value="condition:">{t("pieceCondition")}</option>
        </>}
      </optgroup>}
      {parallel && <optgroup label={t("addPieceParallel")}>{verdicts.map((a) => <option key={a.id} value={`beside:${a.id}`}>{a.name}, {roleName(a.role).toLowerCase()}</option>)}</optgroup>}
    </Select>}
    {outcomes(node, agents).map((on) => <Select key={on} label={t("outcomeSuffix", { when: whenName(on) })} value={target(doc, node.id, on) ?? ""} onChange={(e) => setDoc(connect(doc, node.id, on, e.target.value || null))}>
      {!target(doc, node.id, on) && <option value="">{t("notConnected")}</option>}{tops.map((n) => <option key={n.id} value={n.id}>{nodeName(n, agents, pieceName, pipelineNodeLabel)}</option>)}
    </Select>)}
    {inGroup && <Button small kind="quiet" onClick={() => onSelect((node as { group: string }).group)}>{t("seeGroup")}</Button>}
  </>;
  if (node.type === "agent" && agent) {
    return (
      <AgentPanel agent={agent} mode="editor" onEdit={() => onEditAgent(agent.id)}
        action={onRemove && <Button small kind="danger" icon="trash" onClick={onRemove}>{t("removePiece")}</Button>}>
        <div className="stack agent-controls">
          {agentFields}
          {tail}
        </div>
      </AgentPanel>
    );
  }
  return <>
    <header className="row"><h2 className="grow">{nodeName(node, agents, pieceName, pipelineNodeLabel)}</h2>{onRemove && <Button small kind="danger" icon="trash" onClick={onRemove}>{t("removePiece")}</Button>}</header>
    {about && <p className="muted">{about}</p>}
    {agentFields}
    {pieceFields}
    {tail}
  </>;
}

type Test = Extract<Node, { type: "condition" }>["test"];
const FIELDS: Record<Test["field"], { label: "fieldTemplate" | "fieldPriority" | "fieldPlanned" | "fieldRound" | "fieldChangedFiles" | "fieldDiffChars"; op: Test["op"]; first: Test["value"] }> = {
  template: { label: "fieldTemplate", op: "in", first: ["bug"] }, priority: { label: "fieldPriority", op: "in", first: ["high"] },
  planned: { label: "fieldPlanned", op: "in", first: ["design"] }, round: { label: "fieldRound", op: "gt", first: 1 },
  changed_files: { label: "fieldChangedFiles", op: "any_glob", first: ["src/*"] }, diff_chars: { label: "fieldDiffChars", op: "gt", first: 20000 },
};
const CHOICES: Partial<Record<Test["field"], readonly string[]>> = {
  template: ["feature", "bug", "refactor", "research"],
  priority: ["high", "normal", "low"],
  planned: ["product", "architect", "design", "qa", "security", "release"],
};
function Condition({ node, onChange }: { node: Extract<Node, { type: "condition" }>; onChange: (t: Test) => void }) {
  const { t, priorityName, templateName, roleName } = useText();
  const { test } = node;
  const list = Array.isArray(test.value) ? test.value : [];
  const choices = CHOICES[test.field];
  const choiceText = (value: string) => test.field === "template" ? templateName(value) : test.field === "priority" ? priorityName(value) : roleName(value);
  return <>
    <Select label={t("conditionWhen")} value={test.field} onChange={(e) => { const field = e.target.value as Test["field"]; onChange({ field, op: FIELDS[field].op, value: FIELDS[field].first }); }}>{(Object.keys(FIELDS) as Test["field"][]).map((f) => <option key={f} value={f}>{t(FIELDS[f].label)}</option>)}</Select>
    {choices ? <div className="stack" style={{ gap: 4 }}>{choices.map((v) => <Check key={v} checked={list.includes(v)} onChange={(on) => onChange({ ...test, value: on ? [...list, v] : list.filter((x) => x !== v) })}>{choiceText(v)}</Check>)}</div>
      : typeof test.value === "number" ? <TextField label={t("conditionAmount")} type="number" min={0} value={test.value} onChange={(e) => onChange({ ...test, value: Number(e.target.value) })} />
      : <TextField label={t("conditionFiles")} className="mono" hint={t("conditionFilesHint")} value={list.join(", ")} onChange={(e) => onChange({ ...test, value: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) })} />}
  </>;
}
