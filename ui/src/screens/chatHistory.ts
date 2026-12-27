import type { ChatMessage, Proposal } from "../api/types.gen";

/** Shows decided proposals in place, even when their message is no longer in the newest page. */
export function applyDecidedProposals(
  messages: readonly ChatMessage[],
  decided: ReadonlyMap<number, Proposal>,
): ChatMessage[] {
  if (!decided.size) return [...messages];
  return messages.map((message) => {
    if (!message.proposals.some((item) => decided.has(item.id))) return message;
    return {
      ...message,
      proposals: message.proposals.map((item) => decided.get(item.id) ?? item),
    };
  });
}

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
