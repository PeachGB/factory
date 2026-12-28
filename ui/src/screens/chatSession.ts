/** Shared thread creation and ordered model/send work for the chat composer. */
export function splitModel(ref: string): { provider: string; model: string } {
  const cut = ref.indexOf("/");
  return cut < 0 ? { provider: ref, model: "" } : { provider: ref.slice(0, cut), model: ref.slice(cut + 1) };
}

export function modelForProvider(provider: string, defaultModel: string): string {
  if (!provider) return "";
  const fallback = splitModel(defaultModel);
  return provider === fallback.provider ? fallback.model : "";
}

export function completeModel(provider: string, model: string): string | null {
  const p = provider.trim();
  const m = model.trim();
  return p && m ? `${p}/${m}` : null;
}

export type ChatIO = {
  createThread: () => Promise<string>;
  setModel: (threadId: string, model: string | null) => Promise<void>;
  sendMessage: (threadId: string, text: string) => Promise<void>;
  reloadThreads: () => void;
};

export class ChatCoordinator {
  private threadId: string | null;
  private createdForNewChat: string | null = null;
  private creating: Promise<string> | null = null;
  private queue: Promise<void> = Promise.resolve();

  constructor(private readonly io: ChatIO, threadId: string | null = null) {
    this.threadId = threadId;
  }

  setCurrent(threadId: string | null) {
    if (threadId !== this.threadId) {
      this.threadId = threadId;
      this.createdForNewChat = null;
    }
  }

  /** Only called from inside the serialized queue, with the null captured at click time. */
  private threadForQueued(captured: string | null): Promise<string> {
    if (captured !== null) return Promise.resolve(captured);
    if (this.createdForNewChat !== null) return Promise.resolve(this.createdForNewChat);
    if (!this.creating) {
      this.creating = this.io.createThread()
        .then((id) => {
          this.createdForNewChat = id;
          if (this.threadId === null) this.threadId = id;
          this.io.reloadThreads();
          return id;
        })
        .finally(() => { this.creating = null; });
    }
    return this.creating;
  }

  /** Saves nothing until both provider and model are present (unless resetting to default). */
  saveModel(provider: string, model: string, reset = false): Promise<void> {
    const ref = reset ? null : completeModel(provider, model);
    if (!reset && ref === null) return Promise.resolve();
    const captured = this.threadId;
    const task = this.queue.then(async () => {
      const id = await this.threadForQueued(captured);
      await this.io.setModel(id, ref);
      this.io.reloadThreads();
    });
    this.queue = task.catch(() => {});
    return task;
  }

  /** Creates one shared thread if needed, waits for any model save, and only then sends. */
  send(text: string, draft: { provider: string; model: string; savedModel?: string | null; defaultModel: string }): Promise<string> {
    const ref = completeModel(draft.provider, draft.model);
    const currentRef = draft.savedModel ?? draft.defaultModel;
    const shouldSave = ref !== null && ref !== currentRef;
    const captured = this.threadId;
    const task = this.queue.then(async () => {
      const id = await this.threadForQueued(captured);
      if (shouldSave) {
        await this.io.setModel(id, ref);
        this.io.reloadThreads();
      }
      await this.io.sendMessage(id, text);
      return id;
    });
    this.queue = task.then(() => {}, () => {});
    return task;
  }
}

/** Marker shown in the chat header without opening the thread selector. */
export function hasGenerating(threads: readonly { pending_job_id?: string | null }[] | undefined): boolean {
  return !!threads?.some((item) => !!item.pending_job_id);
}
