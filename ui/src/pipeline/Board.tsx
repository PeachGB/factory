import { memo, useMemo } from "react";
import {
  BaseEdge, Background, Controls, EdgeLabelRenderer, Handle, MarkerType, Position, ReactFlow, getBezierPath,
  type Connection, type Edge as FlowEdge, type EdgeProps, type Node as FlowNode, type NodeProps,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import type { Issue, PipelineDoc } from "../api/types.gen";
import { Figure } from "../crew/Figure";
import { PIECE } from "../text/es";
import { Icon, type IconName } from "../ui/Icon";
import { GROUP_PAD, MEMBER_Y, isBack, members, outcomes, positions, type Agents, type Node, type Outcome } from "./model";
import "./board.css";

export const SAY: Record<Outcome, string> = {
  ok: "listo", accept: "acepta", reject: "rechaza", pass: "pasan", fail: "fallan", yes: "sí", no: "no", answered: "contestada",
  approved: "aprobado", rejected: "rechazado", clean: "sin conflicto", conflict: "conflicto",
};
export const ICON: Record<string, IconName> = { checks: "terminal", integrate: "merge", merge: "merge", approval: "bell", question: "chat", condition: "pipe", report: "file", group: "crew" };

type PieceData = { node: Node; agents: Agents; out: Outcome[]; bad: boolean; warn: boolean; count: number; locked: boolean };
type Piece = FlowNode<PieceData, "piece" | "rod">;
type WireData = { label: string; back: boolean };
type Wire = FlowEdge<WireData, "wire">;

export const nodeName = (node: Node, agents: Agents) => (node.type === "agent" ? agents[node.agent]?.name ?? node.agent : node.type === "group" ? node.label : PIECE[node.type] ?? node.id);

function Handles({ out, inside }: { out: Outcome[]; inside: boolean }) {
  if (inside) return null;
  return <>
    <Handle type="target" position={Position.Left} id="in" />
    <Handle type="target" position={Position.Top} id="back" className="handle-back-in" />
    {out.map((on) => <Handle key={on} type="source" id={on} position={isBack(on) ? Position.Top : on === "no" ? Position.Bottom : Position.Right} className={isBack(on) ? "handle-back" : ""} title={SAY[on]} />)}
  </>;
}

const PieceView = memo(function PieceView({ data, selected }: NodeProps<Piece>) {
  const { node, agents, out, bad, warn } = data;
  const agent = node.type === "agent" ? agents[node.agent] : undefined;
  return (
    <div className={`bp ${selected ? "bp-selected" : ""} ${bad ? "bp-bad" : warn ? "bp-warn" : ""} ${node.type === "agent" && node.optional ? "bp-optional" : ""}`}>
      <Handles out={out} inside={node.type === "agent" && !!node.group} />
      {agent ? <Figure look={agent.look} size={62} /> : <span className="bp-plate"><Icon name={node.type === "agent" ? "warn" : ICON[node.type] ?? "dot"} size={22} /></span>}
      <span className="bp-name">{nodeName(node, agents)}</span>
      {node.type === "agent" && node.optional && <span className="bp-note">si hace falta</span>}
    </div>
  );
});

const RodView = memo(function RodView({ data, selected }: NodeProps<Piece>) {
  return <div className={`rod ${selected ? "bp-selected" : ""} ${data.bad ? "bp-bad" : ""}`} style={{ height: data.count * MEMBER_Y + GROUP_PAD }}><Handles out={data.out} inside={false} /><span className="rod-name">{data.node.type === "group" && data.node.label}</span></div>;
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

const nodeTypes = { piece: PieceView, rod: RodView };
const edgeTypes = { wire: WireView };

export function toFlow(doc: PipelineDoc, agents: Agents, issues: Issue[], selected: string | null, locked: boolean): { nodes: Piece[]; edges: Wire[] } {
  const at = positions(doc);
  const flagged = (severity: Issue["severity"]) => new Set(issues.filter((i) => i.severity === severity).map((i) => i.node_id));
  const [bad, warn] = [flagged("error"), flagged("warning")];
  const make = (node: Node, position: { x: number; y: number }, extra: Partial<Piece> = {}): Piece => ({
    id: node.id, type: node.type === "group" ? "rod" : "piece", position, selected: node.id === selected,
    data: { node, agents, out: outcomes(node, agents), bad: bad.has(node.id), warn: warn.has(node.id), count: node.type === "group" ? members(doc, node.id).length : 0, locked },
    ariaLabel: nodeName(node, agents), ...extra,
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
      data: { label: obvious ? "" : SAY[e.on], back }, markerEnd: { type: MarkerType.ArrowClosed, color: back ? "#ffb4a6" : "#f2f6f4", width: 16, height: 16 },
    };
  });
  return { nodes, edges };
}

export function Board({ doc, agents, issues, selected, locked, onSelect, onMove, onConnect }: {
  doc: PipelineDoc; agents: Agents; issues: Issue[]; selected: string | null; locked: boolean;
  onSelect: (id: string | null) => void; onMove: (id: string, at: { x: number; y: number }) => void; onConnect: (from: string, on: Outcome, to: string) => void;
}) {
  const flow = useMemo(() => toFlow(doc, agents, issues, selected, locked), [doc, agents, issues, selected, locked]);
  const top = (id: string | null) => { const n = doc.nodes.find((x) => x.id === id); return n?.type === "agent" && n.group ? n.group : id; };
  return (
    <ReactFlow<Piece, Wire>
      nodes={flow.nodes} edges={flow.edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes} fitView fitViewOptions={{ padding: "28px", maxZoom: 1.1 }}
      minZoom={0.3} maxZoom={1.6} nodesDraggable={!locked} nodesConnectable={!locked} deleteKeyCode={null} aria-label="Dibujo de la pipeline"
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
    >
      <Background color="rgb(255 255 255 / 0.12)" gap={22} />
      <Controls showInteractive={false} />
    </ReactFlow>
  );
}
