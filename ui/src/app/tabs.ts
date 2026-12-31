import { useCallback, useState } from "react";
import type { Project } from "../api/types.gen";

/** Closed tabs are UI state only: they belong to this window on this machine, like theme and language. */
export const CLOSED_TABS_KEY = "closedTabs";

type TabProject = Pick<Project, "doc" | "counts">;

export function readClosed(): string[] {
  try {
    const raw = localStorage.getItem(CLOSED_TABS_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (Array.isArray(parsed) && parsed.every((item) => typeof item === "string")) return parsed;
  } catch { /* no storage or unreadable data */ }
  return [];
}

export function writeClosed(ids: readonly string[]): void {
  try { localStorage.setItem(CLOSED_TABS_KEY, JSON.stringify(ids)); } catch { /* no storage */ }
}

/** Splits the project list in project.list order. Stored ids that are not in the list are ignored, not pruned:
 *  project.list can temporarily skip a project whose file cannot be read. */
export function splitProjects<T extends TabProject>(projects: readonly T[], closed: readonly string[]): { open: T[]; closed: T[] } {
  const hidden = new Set(closed);
  const open: T[] = [];
  const closedProjects: T[] = [];
  for (const project of projects) {
    if (hidden.has(project.doc.id)) closedProjects.push(project);
    else open.push(project);
  }
  return { open, closed: closedProjects };
}

export function addClosed(closed: readonly string[], id: string): string[] {
  return closed.includes(id) ? [...closed] : [...closed, id];
}

export function removeClosed(closed: readonly string[], id: string): string[] {
  return closed.filter((item) => item !== id);
}

/** The tab to show after closing one: its right neighbour, or its left one if there is no right neighbour. */
export function neighbourAfterClose(openIds: readonly string[], closingId: string): string | null {
  const at = openIds.indexOf(closingId);
  if (at < 0) return null;
  return openIds[at + 1] ?? openIds[at - 1] ?? null;
}

/** The project a Ctrl+number shortcut shows: the Nth visible tab, never one that is closed. */
export function tabForShortcut(openProjects: readonly TabProject[], key: string): string | null {
  return /^[1-9]$/.test(key) ? openProjects[Number(key) - 1]?.doc.id ?? null : null;
}

/** The project the welcome route opens: only open tabs, preferring one that needs the user or is running. */
export function welcomeTarget(openProjects: readonly TabProject[]): string | null {
  const chosen = openProjects.find((project) => project.counts.needs_you > 0 || project.counts.running > 0) ?? openProjects[0];
  return chosen?.doc.id ?? null;
}

export type ClosedTabs = {
  closed: string[];
  closeTab: (id: string) => void;
  openTab: (id: string) => void;
};

export function useClosedTabs(): ClosedTabs {
  const [closed, setClosed] = useState<string[]>(readClosed);
  const closeTab = useCallback((id: string) => {
    setClosed((old) => {
      if (old.includes(id)) return old;
      const next = addClosed(old, id);
      writeClosed(next);
      return next;
    });
  }, []);
  const openTab = useCallback((id: string) => {
    setClosed((old) => {
      if (!old.includes(id)) return old;
      const next = removeClosed(old, id);
      writeClosed(next);
      return next;
    });
  }, []);
  return { closed, closeTab, openTab };
}
