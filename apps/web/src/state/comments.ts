import { create } from "zustand";
import { api } from "../lib/api";
import type { CommentThread } from "../lib/types";

/** Comments on the open flow's steps (docs/collaboration.md). Kept on the server, not in the
 * flow file; fetched again when someone in the flow changes them. */
interface CommentsState {
  flowId: string | null;
  threads: CommentThread[];
  error: string | null;
  load: (flowId: string) => Promise<void>;
  add: (step: string, body: string, thread?: string) => Promise<void>;
  resolve: (threadId: string, resolved: boolean) => Promise<void>;
  clear: () => void;
}

const message = (err: unknown) => (err instanceof Error ? err.message : String(err));

export const useComments = create<CommentsState>()((set, get) => ({
  flowId: null,
  threads: [],
  error: null,
  load: async (flowId) => {
    if (get().flowId !== flowId) set({ flowId, threads: [], error: null });
    try {
      const threads = await api.comments(flowId);
      if (get().flowId === flowId) set({ threads, error: null });
    } catch (err) {
      if (get().flowId === flowId) set({ error: message(err) });
    }
  },
  add: async (step, body, thread) => {
    const flowId = get().flowId;
    if (!flowId) return;
    const made = await api.addComment(flowId, { step, body, ...(thread ? { thread } : {}) });
    if (get().flowId === flowId) set({ threads: made.threads, error: null });
  },
  resolve: async (threadId, resolved) => {
    const flowId = get().flowId;
    if (!flowId) return;
    const done = await api.resolveComment(flowId, threadId, resolved);
    if (get().flowId === flowId) set({ threads: done.threads, error: null });
  },
  clear: () => set({ flowId: null, threads: [], error: null }),
}));

/** Open (unresolved) threads per step. */
export function openThreadsByStep(threads: CommentThread[]): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const t of threads) if (!t.resolved_at) counts[t.step] = (counts[t.step] ?? 0) + 1;
  return counts;
}
