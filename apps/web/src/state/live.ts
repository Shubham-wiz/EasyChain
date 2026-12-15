import * as Y from "yjs";
import { create } from "zustand";
import { api, chosenWorkspace } from "../lib/api";
import type { FlowSpec } from "../lib/types";
import { adopt, flowDoc, LOCAL, MINE, onFlowDoc, REMOTE, SEED, useFlow } from "./flow";
import { useUi } from "./ui";

/**
 * Editing a flow together (docs/collaboration.md): this tab's connection to the flow's room on
 * the server (`/api/flows/{id}/live`, server/rooms.py).
 *
 * The room holds the flow as a Yjs document. When the connection opens, this tab takes the
 * room's copy (keeping anything typed meanwhile), then sends each change as a Yjs update and
 * applies everyone else's as they come. The server writes the flow file shortly after changes
 * stop, as an ordinary save. Who is in the flow, and where (selected steps, pointer), comes and
 * goes with the connection and is never stored.
 *
 * - If the connection drops, changes stay here and are sent when it comes back; Yjs merges them
 *   with what others did meanwhile.
 * - If it can't open at all, the editor saves as before (`fallback`): each save sends what
 *   changed since the last one, and the server merges it with others' edits.
 */

export type LiveStatus = "off" | "connecting" | "live" | "offline" | "fallback";

export interface Person {
  name: string;
  initials: string;
  colour: string;
  role: string;
  id?: string | null;
}

export interface Presence {
  s: string;
  person: Person;
  selected: string[];
  pointer: { x: number; y: number } | null;
}

interface LiveState {
  status: LiveStatus;
  /** This tab's id in the room. */
  session: string;
  me: (Person & { can_edit: boolean; can_comment: boolean }) | null;
  /** Everyone else in the flow, by tab. */
  people: Record<string, Presence>;
  /** Something to tell the person (the file changed on disk, live editing isn't available). */
  notice: string | null;
  /** The flow can't be saved as it is (the server says why). */
  problem: { message: string; problems?: string[] } | null;
  /** Goes up when comments change, for the comments panel to fetch them again. */
  comments: number;
  dismissNotice: () => void;
}

const newSession = () => {
  const bytes = new Uint8Array(12);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
};

export const useLive = create<LiveState>()((set) => ({
  status: "off",
  session: newSession(),
  me: null,
  people: {},
  notice: null,
  problem: null,
  comments: 0,
  dismissNotice: () => set({ notice: null }),
}));

const FALLBACK =
  "Live editing isn't available right now (the connection to the server didn't open). Your changes still save as before; reload to see others' changes as they make them.";
// How long the first connection may take before the editor saves the old way.
const CONNECT_TIMEOUT = 5000;
const MAX_BACKOFF = 10_000;
// Pointer moves are sent at most this often.
const POINTER_EVERY = 50;
// A quiet connection says something this often, so proxies don't close it as idle.
const PING_EVERY = 25_000;

const b64 = (data: Uint8Array) => {
  let text = "";
  for (let i = 0; i < data.length; i += 0x8000) text += String.fromCharCode(...data.subarray(i, i + 0x8000));
  return btoa(text);
};
const unb64 = (text: string) => Uint8Array.from(atob(text), (c) => c.charCodeAt(0));

/** Someone's presence as the server sent it, with nothing missing. */
const presenceOf = (m: Partial<Presence>): Presence => ({
  s: String(m.s),
  person: m.person ?? { name: "Someone", initials: "?", colour: "#64748b", role: "" },
  selected: Array.isArray(m.selected) ? m.selected.filter((x) => typeof x === "string") : [],
  pointer: m.pointer && Number.isFinite(m.pointer.x) && Number.isFinite(m.pointer.y) ? m.pointer : null,
});

interface Waiter {
  n: number;
  resolve: () => void;
  reject: (err: Error) => void;
}

class LiveSession {
  socket: WebSocket | null = null;
  stopped = false;
  /** This tab has the room's copy of the flow (its changes go to the room). */
  joined = false;
  /** The flow as loaded (or last saved the old way): edits since then are this tab's. */
  base: FlowSpec | null;
  everConnected = false;
  queue: Uint8Array[] = [];
  /** Updates sent and not yet acknowledged, by number. */
  inflight = new Set<number>();
  n = 0;
  lastAck = 0;
  savedUpto = 0;
  backoff = 500;
  timers: ReturnType<typeof setTimeout>[] = [];
  flushTimer: ReturnType<typeof setTimeout> | null = null;
  waiters: Waiter[] = [];
  unsubscribe: (() => void)[] = [];
  docOff: (() => void) | null = null;
  pointer: { x: number; y: number } | null = null;
  pointerTimer: ReturnType<typeof setTimeout> | null = null;
  pingTimer: ReturnType<typeof setInterval> | null = null;

  constructor(
    readonly flowId: string,
    base: FlowSpec | null,
  ) {
    this.base = base;
  }

  start() {
    useLive.setState({ status: "connecting", people: {}, me: null, notice: null, problem: null });
    this.watchDoc(flowDoc());
    this.unsubscribe.push(onFlowDoc((doc) => this.watchDoc(doc)));
    this.unsubscribe.push(useUi.subscribe((s, prev) => s.selected !== prev.selected && this.sendPresence()));
    this.connect();
    this.timers.push(
      setTimeout(() => {
        if (!this.joined && !this.stopped) this.fallBack();
      }, CONNECT_TIMEOUT),
    );
    this.pingTimer = setInterval(() => this.send({ t: "ping" }), PING_EVERY);
  }

  stop() {
    this.stopped = true;
    this.flush();
    for (const t of this.timers) clearTimeout(t);
    if (this.flushTimer) clearTimeout(this.flushTimer);
    if (this.pointerTimer) clearTimeout(this.pointerTimer);
    if (this.pingTimer) clearInterval(this.pingTimer);
    for (const off of this.unsubscribe) off();
    this.docOff?.();
    const socket = this.socket;
    this.socket = null;
    // Updates already handed to the socket are sent before it closes.
    if (socket && socket.readyState <= WebSocket.OPEN) socket.close(1000);
    for (const w of this.waiters) w.reject(new Error("The flow was closed."));
    this.waiters = [];
    useLive.setState({ status: "off", people: {}, me: null, problem: null });
  }

  private watchDoc(doc: Y.Doc) {
    this.docOff?.();
    const onUpdate = (update: Uint8Array, origin: unknown) => {
      if (!this.joined || origin === REMOTE || origin === MINE || origin === SEED) return;
      this.queue.push(update);
      this.scheduleFlush();
      this.refreshSaveState();
    };
    doc.on("update", onUpdate);
    this.docOff = () => doc.off("update", onUpdate);
  }

  private url() {
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    const params = new URLSearchParams({ session: useLive.getState().session });
    const workspace = chosenWorkspace();
    if (workspace) params.set("workspace", workspace);
    return `${scheme}://${window.location.host}/api/flows/${encodeURIComponent(this.flowId)}/live?${params}`;
  }

  private connect() {
    if (this.stopped) return;
    let socket: WebSocket;
    try {
      socket = new WebSocket(this.url());
    } catch {
      this.retry();
      return;
    }
    this.socket = socket;
    socket.onmessage = (event) => {
      if (this.socket !== socket) return;
      try {
        this.receive(JSON.parse(String(event.data)));
      } catch (err) {
        console.error("Couldn't read a message from the flow's room", err);
      }
    };
    socket.onclose = (event) => {
      if (this.socket !== socket || this.stopped) return;
      this.socket = null;
      if (event.code === 4404) {
        useLive.setState({ status: "off", notice: "This flow doesn't exist any more (it was deleted)." });
        return;
      }
      if (event.code === 4422) {
        // The file can't be read: nothing to join; save the old way (it reports the problem).
        this.fallBack();
        return;
      }
      if (this.joined) useLive.setState({ status: "offline", people: {} });
      else if (this.everConnected) this.fallBack();
      this.refreshSaveState();
      this.retry();
    };
  }

  private retry() {
    if (this.stopped) return;
    const wait = this.backoff;
    this.backoff = Math.min(this.backoff * 2, MAX_BACKOFF);
    this.timers.push(setTimeout(() => this.connect(), wait));
  }

  private fallBack() {
    if (this.joined || this.stopped) return;
    if (useLive.getState().status !== "fallback") useLive.setState({ status: "fallback", notice: FALLBACK });
    // Edits made while connecting are saved the old way now.
    this.refreshSaveState();
  }

  send(message: Record<string, unknown>) {
    if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(message));
  }

  private receive(m: Record<string, unknown>) {
    switch (m.t) {
      case "welcome": {
        this.everConnected = true;
        this.backoff = 500;
        const people: Record<string, Presence> = {};
        for (const p of (m.people as Partial<Presence>[]) ?? []) people[String(p.s)] = presenceOf(p);
        useLive.setState({ me: m.me as LiveState["me"], people, problem: (m.problem as LiveState["problem"]) ?? null });
        const sv = this.joined ? b64(Y.encodeStateVector(flowDoc())) : "";
        this.send({ t: "sync", sv });
        this.sendPresence();
        break;
      }
      case "sync":
        this.synced(unb64(String(m.u)), unb64(String(m.sv)));
        break;
      case "update": {
        const doc = flowDoc();
        if (!this.joined) break; // the sync that follows brings it
        Y.applyUpdate(doc, unb64(String(m.u)), m.for === useLive.getState().session ? MINE : REMOTE);
        break;
      }
      case "ack":
        this.inflight.delete(Number(m.n));
        if (typeof m.id === "number") this.lastAck = Math.max(this.lastAck, m.id);
        this.refreshSaveState();
        break;
      case "refused":
        // This person may not change the flow (any more): take the room's copy again.
        useFlow.getState().setReadOnly(true);
        this.inflight.clear();
        this.queue = [];
        this.joined = false;
        this.base = null;
        useLive.setState({ notice: String(m.message ?? "You can't change this flow.") });
        this.send({ t: "sync", sv: "" });
        break;
      case "saved":
        this.savedUpto = Math.max(this.savedUpto, Number(m.upto) || 0);
        useLive.setState({ problem: null });
        this.refreshSaveState();
        break;
      case "flushed":
        this.savedUpto = Math.max(this.savedUpto, Number(m.upto) || 0);
        for (const w of this.waiters.filter((x) => x.n === m.n)) w.resolve();
        this.waiters = this.waiters.filter((x) => x.n !== m.n);
        this.refreshSaveState();
        break;
      case "presence": {
        const p = presenceOf(m as Partial<Presence>);
        if (p.s === useLive.getState().session) break;
        useLive.setState((s) => ({ people: { ...s.people, [p.s]: p } }));
        break;
      }
      case "leave":
        useLive.setState((s) => {
          const people = { ...s.people };
          delete people[String(m.s)];
          return { people };
        });
        break;
      case "problem":
        useLive.setState({ problem: { message: String(m.message), problems: m.problems as string[] | undefined } });
        this.refreshSaveState();
        break;
      case "notice":
        useLive.setState({ notice: String(m.message) });
        break;
      case "comments":
        useLive.setState((s) => ({ comments: s.comments + 1 }));
        break;
      case "deleted":
        this.stopped = true;
        this.socket?.close(1000);
        useFlow.getState().setReadOnly(true);
        useLive.setState({ status: "off", notice: String(m.message ?? "This flow was deleted."), people: {} });
        break;
      case "error":
        useLive.setState({ notice: String(m.message) });
        // A change the room couldn't keep: connect again; the sync then sends what it lacks.
        if (typeof m.n === "number") this.socket?.close();
        break;
    }
  }

  private synced(update: Uint8Array, roomState: Uint8Array) {
    if (!this.joined) {
      const flow = useFlow.getState();
      if (useLive.getState().status === "fallback" && flow.saveState !== "saved") {
        // Saves the old way are on their way: join once they are done.
        this.socket?.close(1000);
        return;
      }
      this.joined = true;
      // What was typed before the room answered goes in as a change from what was loaded.
      adopt(update, flow.saveState === "saved" ? null : this.base);
      this.base = null;
      useLive.setState({ status: "live", notice: useLive.getState().status === "fallback" ? null : useLive.getState().notice });
      this.flush();
      this.refreshSaveState();
      return;
    }
    // Back after the connection dropped: take what others did, send what the room lacks.
    const doc = flowDoc();
    Y.applyUpdate(doc, update, REMOTE);
    this.queue = [];
    this.inflight.clear();
    const missing = Y.encodeStateAsUpdate(doc, roomState);
    if (missing.length > 2) this.queue.push(missing);
    useLive.setState({ status: "live" });
    this.flush();
    this.refreshSaveState();
  }

  private scheduleFlush() {
    if (this.flushTimer) return;
    this.flushTimer = setTimeout(() => {
      this.flushTimer = null;
      this.flush();
    }, 30);
  }

  /** Send the changes waiting to go. */
  flush() {
    if (this.flushTimer) {
      clearTimeout(this.flushTimer);
      this.flushTimer = null;
    }
    if (!this.queue.length || this.socket?.readyState !== WebSocket.OPEN || !this.joined) return;
    const update = this.queue.length === 1 ? this.queue[0] : Y.mergeUpdates(this.queue);
    this.queue = [];
    const n = ++this.n;
    this.inflight.add(n);
    this.send({ t: "update", u: b64(update), n });
  }

  /** Write the flow's latest changes to its file now. */
  save(): Promise<void> {
    this.flush();
    if (!this.joined || this.socket?.readyState !== WebSocket.OPEN) return Promise.resolve();
    const n = ++this.n;
    return new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.waiters = this.waiters.filter((w) => w.n !== n);
        reject(new Error("The flow wasn't saved in time. Try again in a moment."));
      }, 15_000);
      this.waiters.push({
        n,
        resolve: () => {
          clearTimeout(timer);
          resolve();
        },
        reject: (err) => {
          clearTimeout(timer);
          reject(err);
        },
      });
      this.send({ t: "save", n });
    });
  }

  refreshSaveState() {
    const status = useLive.getState().status;
    if (!this.joined) return; // the old way (or not yet): Editor's background save decides
    const flow = useFlow.getState();
    const problem = useLive.getState().problem;
    const pending = this.queue.length > 0 || this.inflight.size > 0;
    if (problem) flow.setSaveState("error", problem.message);
    else if (status === "offline") flow.setSaveState(pending || flow.saveState !== "saved" ? "unsaved" : "saved");
    else if (pending || this.lastAck > this.savedUpto) flow.setSaveState("saving");
    else flow.setSaveState("saved");
  }

  sendPresence() {
    this.send({ t: "presence", selected: useUi.getState().selected.slice(0, 50), pointer: this.pointer });
  }

  movePointer(point: { x: number; y: number } | null) {
    this.pointer = point;
    if (this.pointerTimer) return;
    this.pointerTimer = setTimeout(() => {
      this.pointerTimer = null;
      this.sendPresence();
    }, POINTER_EVERY);
  }
}

let current: LiveSession | null = null;

/** Join the open flow's room (the Editor calls this once the flow has loaded). */
export function startLive(flowId: string, loaded: FlowSpec | null): () => void {
  current?.stop();
  const session = new LiveSession(flowId, loaded);
  current = session;
  session.start();
  return () => {
    session.stop();
    if (current === session) current = null;
  };
}

/** Whether changes go through the room (not the old save). */
export function isLive(): boolean {
  return !!current?.joined;
}

/** Whether the Editor's background save should save the flow the old way. */
export function savesTheOldWay(): boolean {
  const status = useLive.getState().status;
  return !current?.joined && (status === "off" || status === "fallback");
}

/** The flow as last saved the old way (what the next save's changes are from). */
export function savedBase(): FlowSpec | null {
  return current?.base ?? null;
}

export function setSavedBase(spec: FlowSpec) {
  if (current && !current.joined) current.base = spec;
}

/** Make sure the flow file has every change made here: before something on the server reads it. */
export async function saveNow(): Promise<void> {
  const flow = useFlow.getState();
  if (!flow.flowId || !flow.spec) return;
  if (current?.joined) {
    await current.save();
    return;
  }
  if (flow.saveState === "saved") return;
  const spec = flow.spec;
  await api.saveFlow(flow.flowId, spec, { base: savedBase() });
  setSavedBase(spec);
  if (useFlow.getState().spec === spec) useFlow.getState().setSaveState("saved");
}

/** Where this person's pointer is on the canvas (flow coordinates), or null when it left. */
export function movePointer(point: { x: number; y: number } | null) {
  current?.movePointer(point);
}

/** Send any changes waiting to go now (the page is closing). */
export function flushLive() {
  current?.flush();
}

/** The session id to send with requests that change the flow for this tab (an applied suggestion). */
export function liveSession(): string | null {
  return current?.joined ? useLive.getState().session : null;
}

export { LOCAL };
