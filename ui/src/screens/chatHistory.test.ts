import { describe, expect, it } from "vitest";
import type { ChatMessage } from "../api/types.gen";
import { mergeChatMessages, rememberMessages, updateProposalInMessages, updateRememberedProposal } from "./chatHistory";

const msg = (id: number): ChatMessage => ({ id, author: "user", text: `message ${id}`, created_at: "2026-12-27T00:00:00Z", proposals: [] });
const range = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, i) => msg(from + i));

describe("chat history", () => {
  it("keeps a message from the middle after the newest page moves on", () => {
    let seen: ReadonlyMap<number, ChatMessage> = new Map();
    const older = range(51, 150);
    seen = rememberMessages(seen, range(151, 250));
    expect(mergeChatMessages([...seen.values()], older, range(151, 250)).length).toBe(200);

    // A new message shifts the 100-message page from 151..250 to 152..251.
    seen = rememberMessages(seen, range(152, 251));
    const shown = mergeChatMessages([...seen.values()], older, range(152, 251));
    expect(shown.map((m) => m.id)).toEqual(range(51, 251).map((m) => m.id));
  });

  it("deduplicates overlapping pages and keeps the newest copy", () => {
    const updated = { ...msg(2), text: "echo" };
    expect(mergeChatMessages([msg(1), msg(2)], [updated]).map((m) => m.text)).toEqual(["message 1", "echo"]);
    expect(rememberMessages(new Map([[1, msg(1)]]), [msg(1)])).toBeInstanceOf(Map);
  });

  it("updates a decided proposal in the remembered messages", () => {
    const proposal = { id: 7, kind: "ticket.create" as const, params: {}, state: "pending" as const };
    const message = { ...msg(1), proposals: [proposal] };
    const decided = { ...proposal, state: "dismissed" as const };
    const seen = updateRememberedProposal(new Map([[1, message]]), decided);
    expect(seen.get(1)?.proposals[0]?.state).toBe("dismissed");
    expect(updateProposalInMessages([message], decided)[0]?.proposals[0]?.state).toBe("dismissed");
  });
});
