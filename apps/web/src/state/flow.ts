import * as Y from "yjs";
import { create } from "zustand";
import { applySpec, ROOTS, same, seedDoc, share, toSpec } from "../lib/collab/model";
import type { FlowSpec } from "../lib/types";

/**
 * The open flow. It lives in a Yjs document (lib/collab/model.ts), so that when several people
 * edit it at once (state/live.ts) their changes merge, and each person's Undo only undoes
 * their own changes. `spec` is the document read out as a flow, for the rest of the app.
 */

/** Whose change a document transaction is: */
export const LOCAL = "local"; // this person's edit
export const REMOTE = "remote"; // someone else's (or the room's)
export const MINE = "mine"; // made by the server for this person (an applied suggestion): theirs to undo
export const SEED = "seed"; // filling the document when the flow opens

// Typing in one field within this long is one undo step.
const MERGE_WINDOW = 1500;
let lastMerge: { key: string | null; at: number } = { key: null, at: 0 };

export type SaveState = "saved" | "saving" | "unsaved" | "error";

interface FlowState {
  flowId: string | null;
  spec: FlowSpec | null;
  saveState: SaveState;
  saveError: string | null;
  /** The signed-in person's role can't change flows: edits are ignored (and the app hides them). */
  readOnly: boolean;
  canUndo: boolean;
  canRedo: boolean;
  setReadOnly: (readOnly: boolean) => void;
  load: (flowId: string, spec: FlowSpec) => void;
  /**
   * Apply an edit as one undo step. Edits that pass the same `mergeKey` in quick
   * succession (typing in one field) share a single undo step.
   */
  apply: (edit: (spec: FlowSpec) => FlowSpec, mergeKey?: string) => void;
  setSaveState: (state: SaveState, error?: string | null) => void;
  close: () => void;
}

let doc = new Y.Doc();
let undoManager: Y.UndoManager | null = null;
let detach: (() => void) | null = null;
const docListeners = new Set<(doc: Y.Doc) => void>();

export const useFlow = create<FlowState>()((set, get) => ({
  flowId: null,
  spec: null,
  saveState: "saved",
  saveError: null,
  readOnly: false,
  canUndo: false,
  canRedo: false,
  setReadOnly: (readOnly) => set({ readOnly }),
  load: (flowId, spec) => {
    lastMerge = { key: null, at: 0 };
    const fresh = new Y.Doc();
    seedDoc(fresh, spec, SEED);
    set({ flowId, spec, saveState: "saved", saveError: null });
    attach(fresh, spec);
  },
  apply: (edit, mergeKey) => {
    const spec = get().spec;
    if (!spec || get().readOnly) return;
    const next = edit(spec);
    if (next === spec || same(spec, next)) return;
    const now = Date.now();
    const merge = !!mergeKey && mergeKey === lastMerge.key && now - lastMerge.at < MERGE_WINDOW;
    lastMerge = { key: mergeKey ?? null, at: now };
    if (!merge) undoManager?.stopCapturing();
    set({ spec: next, saveState: "unsaved" });
    applySpec(doc, spec, next, LOCAL);
  },
  setSaveState: (saveState, saveError = null) => set({ saveState, saveError }),
  close: () => set({ flowId: null, spec: null }),
}));

/** Use `next` as the flow's document from now on (the open flow, or the room's copy of it). */
function attach(next: Y.Doc, spec?: FlowSpec) {
  detach?.();
  doc = next;
  const manager = new Y.UndoManager(
    ROOTS.map((name) => next.getMap(name)),
    { trackedOrigins: new Set<unknown>([LOCAL, MINE]), captureTimeout: MERGE_WINDOW },
  );
  undoManager = manager;
  const stacks = () => useFlow.setState({ canUndo: manager.undoStack.length > 0, canRedo: manager.redoStack.length > 0 });
  manager.on("stack-item-added", stacks);
  manager.on("stack-item-popped", stacks);
  manager.on("stack-cleared", stacks);
  const changed = (tr: Y.Transaction) => {
    // A local edit already set the spec; everything else is read out of the document.
    if (tr.origin === LOCAL || tr.origin === SEED || tr.changed.size === 0) return;
    const prev = useFlow.getState().spec;
    useFlow.setState({ spec: prev ? share(prev, toSpec(next)) : toSpec(next) });
    if (tr.origin === manager) useFlow.setState({ saveState: "unsaved" });
  };
  next.on("afterTransaction", changed);
  detach = () => {
    next.off("afterTransaction", changed);
    manager.destroy();
  };
  if (spec === undefined) {
    const prev = useFlow.getState().spec;
    useFlow.setState({ spec: prev ? share(prev, toSpec(next)) : toSpec(next) });
  }
  stacks();
  for (const listener of docListeners) listener(next);
}

/** The open flow's document. */
export function flowDoc(): Y.Doc {
  return doc;
}

/** Called with the new document whenever the open flow's document is replaced. */
export function onFlowDoc(listener: (doc: Y.Doc) => void): () => void {
  docListeners.add(listener);
  return () => docListeners.delete(listener);
}

/**
 * Switch to the room's copy of the flow (`state`: the whole room as one Yjs update), keeping
 * what this person changed since `base` (what they loaded). The undo history starts afresh.
 */
export function adopt(state: Uint8Array, base: FlowSpec | null) {
  const mine = useFlow.getState().spec;
  const room = new Y.Doc();
  Y.applyUpdate(room, state, REMOTE);
  lastMerge = { key: null, at: 0 };
  attach(room);
  if (base && mine && !useFlow.getState().readOnly) {
    // Edits made before the room answered: written as a change from what was loaded.
    const theirs = useFlow.getState().spec;
    applySpec(room, base, mine, LOCAL);
    useFlow.setState({ spec: share(theirs ?? mine, toSpec(room)) });
    undoManager?.clear();
  }
}

export function undo() {
  lastMerge = { key: null, at: 0 };
  if (useFlow.getState().readOnly) return;
  undoManager?.undo();
}

export function redo() {
  lastMerge = { key: null, at: 0 };
  if (useFlow.getState().readOnly) return;
  undoManager?.redo();
}
