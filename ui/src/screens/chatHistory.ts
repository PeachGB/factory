import type { ChatMessage, Proposal } from "../api/types.gen";

function replaceProposal(message: ChatMessage, proposal: Proposal): ChatMessage {
  if (!message.proposals.some((item) => item.id === proposal.id)) return message;
  return {
    ...message,
    proposals: message.proposals.map((item) => (item.id === proposal.id ? proposal : item)),
  };
}

/** Updates one decided proposal wherever the remembered messages still hold it. */
export function updateRememberedProposal(
  seen: ReadonlyMap<number, ChatMessage>,
  proposal: Proposal,
): ReadonlyMap<number, ChatMessage> {
  let next: Map<number, ChatMessage> | null = null;
  for (const [id, message] of seen) {
    const revised = replaceProposal(message, proposal);
    if (revised === message) continue;
    next ??= new Map(seen);
    next.set(id, revised);
  }
  return next ?? seen;
}

export function updateProposalInMessages(
  messages: readonly ChatMessage[],
  proposal: Proposal,
): ChatMessage[] {
  return messages.map((message) => replaceProposal(message, proposal));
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
