import { memo, useMemo, type KeyboardEvent } from "react";
import {
  BaseEdge, Background, Controls, EdgeLabelRenderer, Handle, MarkerType, Position, ReactFlow, getBezierPath,
  type Connection, type Edge as FlowEdge, type EdgeProps, type Node as FlowNode, type NodeProps,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import type { AgentDoc, Issue, PipelineDoc } from "../api/types.gen";
import { useText, visible } from "../text";
import { RoleIcon } from "../ui/RoleIcon";
import { Icon, type IconName } from "../ui/Icon";
import { GROUP_PAD, MEMBER_Y, isBack, members, outcomes, positions, type Agents, type Node, type Outcome } from "./model";
import { slotModel, type SlotModel } from "./layout";
import "./board.css";

export type BoardViewport = { x: number; y: number; zoom: number };
type FlowAgents = Record<string, Pick<AgentDoc, "role" | "access" | "name" | "models">>;

export const ICON: Record<string, IconName> = { checks: "terminal", integrate: "merge", merge: "merge", approval: "bell", question: "chat", condition: "pipe", report: "file", split: "pipe", group: "agents" };

type PieceData = { node: Node; agents: FlowAgents; out: Outcome[]; bad: boolean; warn: boolean; count: number; locked: boolean; model: SlotModel | null };
type Piece = FlowNode<PieceData, "piece" | "group">;
type WireData = { label: string; back: boolean };
type Wire = FlowEdge<WireData, "wire">;

export const nodeName = (node: Node, agents: Agents, pieceName: (id: string) => string = (id) => id, groupLabel: (label: string, nodeId: string) => string = (label) => label) =>
  node.type === "agent" ? agents[node.agent]?.name ?? node.agent : node.type === "group" ? groupLabel(node.label, node.id) : pieceName(node.type) ?? node.id;

function Handles({ out, inside }: { out: Outcome[]; inside: boolean }) {
  const { outcomeName } = useText();
  if (inside) return null;
  return <>
    <Handle type="target" position={Position.Left} id="in" />
    <Handle type="target" position={Position.Top} id="back" className="handle-back-in" />
    {out.map((on) => <Handle key={on} type="source" id={on} position={isBack(on) ? Position.Top : on === "no" ? Position.Bottom : Position.Right} className={isBack(on) ? "handle-back" : ""} title={outcomeName(on)} />)}
  </>;
}

const PieceView = memo(function PieceView({ data, selected }: NodeProps<Piece>) {
  const { t, pieceName, pipelineNodeLabel } = useText();
  const { node, agents, out, bad, warn } = data;
  const agent = node.type === "agent" ? agents[node.agent] : undefined;
  return (
    <div className={`bp ${selected ? "bp-selected" : ""} ${bad ? "bp-bad" : warn ? "bp-warn" : ""} ${node.type === "agent" && node.optional ? "bp-optional" : ""}`}>
      <Handles out={out} inside={node.type === "agent" && !!node.group} />
      {agent ? <RoleIcon role={agent.role} size={46} /> : <span className="bp-plate"><Icon name={node.type === "agent" ? "warn" : ICON[node.type] ?? "dot"} size={22} /></span>}
      <span className="bp-name">{nodeName(node, agents, pieceName, pipelineNodeLabel)}</span>
      {node.type === "agent" && data.model && <span className="bp-sub" title={data.model.full ? visible(data.model.full) : undefined}>{visible(data.model.short)}</span>}
      {node.type === "agent" && node.optional && <span className="bp-note">{t("boardOptional")}</span>}
    </div>
  );
});

const GroupView = memo(function GroupView({ data, selected }: NodeProps<Piece>) {
  const { pipelineNodeLabel } = useText();
  return <div className={`bp-group ${selected ? "bp-selected" : ""} ${data.bad ? "bp-bad" : ""}`} style={{ height: data.count * MEMBER_Y + GROUP_PAD }}><Handles out={data.out} inside={false} /><span className="bp-group-name">{data.node.type === "group" && pipelineNodeLabel(data.node.label, data.node.id)}</span></div>;
});

function WireView({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, data, markerEnd, selected }: EdgeProps<Wire>) {
  let path: string, x: number, y: number;
  if (data!.back) {
    const lift = 34 + Math.abs(sourceX - targetX) * 0.16;
    const top = Math.min(sourceY, targetY) - lift;
    path = `M${sourceX},${sourceY} C${sourceX},${top} ${targetX},${top} ${targetX},${targetY}`;
    x = (sourceX + targetX) / 2;
    y = (sourceY + targetY) / 8 + top * 0.75;
  } else {
    [path, x, y] = getBezierPath({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition });
  }
  return <>
    <BaseEdge path={path} {...(markerEnd ? { markerEnd } : {})} className={`wire ${data!.back ? "wire-back" : ""} ${selected ? "wire-selected" : ""}`} interactionWidth={18} />
    {data!.label && <EdgeLabelRenderer><span className={`wire-label ${data!.back ? "wire-label-back" : ""}`} style={{ transform: `translate(-50%, -50%) translate(${x}px, ${y}px)` }}>{data!.label}</span></EdgeLabelRenderer>}
  </>;
}

const nodeTypes = { piece: PieceView, group: GroupView };
const edgeTypes = { wire: WireView };

export function toFlow(
  doc: PipelineDoc, agents: FlowAgents, issues: Issue[], selected: string | null, locked: boolean,
  outcomeName: (on: string) => string, pieceName: (id: string) => string, groupLabel: (label: string, nodeId: string) => string,
): { nodes: Piece[]; edges: Wire[] } {
  const at = positions(doc);
  const flagged = (severity: Issue["severity"]) => new Set(issues.filter((i) => i.severity === severity).map((i) => i.node_id));
  const [bad, warn] = [flagged("error"), flagged("warning")];
  const make = (node: Node, position: { x: number; y: number }, extra: Partial<Piece> = {}): Piece => ({
    id: node.id, type: node.type === "group" ? "group" : "piece", position, selected: node.id === selected,
    data: {
      node, agents, out: outcomes(node, agents), bad: bad.has(node.id), warn: warn.has(node.id),
      count: node.type === "group" ? members(doc, node.id).length : 0, locked,
      model: node.type === "agent" ? slotModel({ id: node.id, type: node.type, agent: agents[node.agent] }, []) : null,
    },
    ariaLabel: nodeName(node, agents, pieceName, groupLabel), ...extra,
  });
  const nodes: Piece[] = [];
  // React Flow needs a parent before its children.
  for (const node of doc.nodes) if (at[node.id]) nodes.push(make(node, at[node.id]!));
  for (const group of doc.nodes) if (group.type === "group") members(doc, group.id).forEach((m, i) => nodes.push(make(m, { x: 13, y: GROUP_PAD - 6 + i * MEMBER_Y }, { parentId: group.id, extent: "parent", draggable: false })));
  const edges = doc.edges.map((e): Wire => {
    const back = isBack(e.on) && (at[e.to]?.x ?? 0) <= (at[e.from]?.x ?? 0);
    const obvious = e.on === "ok" || e.on === "answered";
    return {
      id: `${e.from}:${e.on}`, type: "wire", source: e.from, sourceHandle: e.on, target: e.to, targetHandle: back ? "back" : "in",
      data: { label: obvious ? "" : outcomeName(e.on), back }, markerEnd: { type: MarkerType.ArrowClosed, color: back ? "var(--bad)" : "var(--line-2)", width: 16, height: 16 },
    };
  });
  return { nodes, edges };
}

export function Board({ doc, agents, issues, selected, locked, onSelect, onMove, onConnect, initialViewport, onViewportChange }: {
  doc: PipelineDoc; agents: FlowAgents; issues: Issue[]; selected: string | null; locked: boolean;
  onSelect: (id: string | null) => void; onMove: (id: string, at: { x: number; y: number }) => void; onConnect: (from: string, on: Outcome, to: string) => void;
  initialViewport?: BoardViewport | null | undefined; onViewportChange?: ((viewport: BoardViewport) => void) | undefined;
}) {
  const { t, outcomeName, pieceName, pipelineNodeLabel } = useText();
  const flow = useMemo(
    () => toFlow(doc, agents, issues, selected, locked, outcomeName, pieceName, pipelineNodeLabel),
    [doc, agents, issues, selected, locked, outcomeName, pieceName, pipelineNodeLabel],
  );
  const top = (id: string | null) => { const n = doc.nodes.find((x) => x.id === id); return n?.type === "agent" && n.group ? n.group : id; };
  const keys = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const element = (event.target as HTMLElement).closest("[data-id]");
    const id = element?.getAttribute("data-id");
    if (!id || !flow.nodes.some((node) => node.id === id)) return;
    event.preventDefault();
    onSelect(id);
  };
  return (
    <div className="board-flow" onKeyDownCapture={keys}>
      <ReactFlow<Piece, Wire>
        nodes={flow.nodes} edges={flow.edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes}
        defaultViewport={initialViewport ?? undefined} fitView={!initialViewport} fitViewOptions={{ padding: "28px", maxZoom: 1.1 }}
        minZoom={0.3} maxZoom={1.6} nodesDraggable={!locked} nodesConnectable={!locked} deleteKeyCode={null} aria-label={t("pipelineBoardAria")}
        onNodesChange={(changes) => {
          // Only positions belong to the document. Applying the changes to the drawing gives the new ones.
          if (locked) return;
          const before = new Map(flow.nodes.map((n) => [n.id, n.position]));
          for (const n of changes.applyTo(flow.nodes)) {
            const old = before.get(n.id);
            if (!n.parentId && old && (old.x !== n.position.x || old.y !== n.position.y)) onMove(n.id, { x: Math.round(n.position.x), y: Math.round(n.position.y) });
          }
        }}
        onNodeClick={(_, n) => onSelect(n.id)} onPaneClick={() => onSelect(null)} onEdgeClick={(_, e) => onSelect(e.source)}
        onConnect={(c: Connection) => { const to = top(c.target); if (c.source && to && c.sourceHandle && c.source !== to) onConnect(c.source, c.sourceHandle as Outcome, to); }}
        onMoveEnd={(_, viewport) => onViewportChange?.(viewport)}
      >
        <Background color="var(--line)" gap={22} />
        <Controls showInteractive={false} />
      </ReactFlow>
    </div>
  );
}
