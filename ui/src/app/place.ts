import type { PipelineDoc, PipelineGetResult } from "../api/types.gen";
import type { Route } from "./route";

export type PipelineDraft = { base: PipelineGetResult; doc: PipelineDoc; past: PipelineDoc[] };
const drafts = new Map<string, PipelineDraft>();

export function draft(id: string): PipelineDraft | undefined {
  return drafts.get(id);
}

export function saveDraft(id: string, value: PipelineDraft): void {
  if (JSON.stringify(value.doc) === JSON.stringify(value.base.doc)) drafts.delete(id);
  else drafts.set(id, value);
}

export function clearDraft(id: string): void {
  drafts.delete(id);
}

const typed = new Map<string, string>();

/** What the user is writing for one question of one ticket. It stays while the window is open, until it is sent or emptied. */
export function typedText(key: string): string {
  return typed.get(key) ?? "";
}

export function keepTyped(key: string, text: string): void {
  if (text) typed.set(key, text);
  else typed.delete(key);
}

export type ReturnPoint<View = unknown> = { agent: string; route: Route; view: View };
let returnPoint: ReturnPoint<unknown> | null = null;

export function setReturnPoint<View>(point: ReturnPoint<View>): void {
  returnPoint = point;
}

export function getReturnPoint<View = unknown>(agent?: string): ReturnPoint<View> | null {
  if (!returnPoint) return null;
  if (agent !== undefined && returnPoint.agent !== agent) return null;
  return returnPoint as ReturnPoint<View>;
}

export function takeReturnPoint<View = unknown>(agent?: string): ReturnPoint<View> | null {
  const point = getReturnPoint<View>(agent);
  if (point && (agent === undefined || returnPoint?.agent === agent)) returnPoint = null;
  return point;
}

export function clearReturnPoint(): void {
  returnPoint = null;
}
