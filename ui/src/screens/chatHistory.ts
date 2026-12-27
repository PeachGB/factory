import type { ChatMessage } from "../api/types.gen";

/** Remembers every message already read, so a moving newest page never drops one from the middle. */
export function rememberMessages(
  seen: ReadonlyMap<number, ChatMessage>,
  incoming: readonly ChatMessage[],
): ReadonlyMap<number, ChatMessage> {
  let next: Map<number, ChatMessage> | null = null;
  for (const message of incoming) {
    if (seen.get(message.id) === message) continue;
    next ??= new Map(seen);
    next.set(message.id, message);
  }
  return next ?? seen;
}

/** Oldest first, with the newest copy of each id winning. */
export function mergeChatMessages(...groups: readonly (readonly ChatMessage[])[]): ChatMessage[] {
  const all = new Map<number, ChatMessage>();
  for (const group of groups) for (const message of group) all.set(message.id, message);
  return [...all.values()].sort((a, b) => a.id - b.id);
}
