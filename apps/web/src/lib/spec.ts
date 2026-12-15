// Pure helpers that edit a FlowSpec. Every function returns a new spec and never
// mutates its input, so they are easy to test and play well with undo/redo.

import dagre from "@dagrejs/dagre";
import type { Connection, FlowSpec, Position, Step, StepType, StepTypeInfo } from "./types";

export const NODE_WIDTH = 220;
export const NODE_HEIGHT = 92;
export const DECISION_WIDTH = 240;

const RESERVED_IDS = new Set([
  "data", "graph", "fill", "json", "sys", "os", "re", "httpx", "start", "end", "build_graph",
]);

export function clone<T>(value: T): T {
  return structuredClone(value);
}

export function toIdent(text: string, fallback = "step"): string {
  let id = text
    .toLowerCase()
    .normalize("NFKD")
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 40);
  if (!id || !/^[a-z]/.test(id)) id = `${fallback}${id ? `_${id}` : ""}`;
  return id;
}

/** Names already used by steps or Flow Data fields (they share LangGraph's namespace). */
export function usedNames(spec: FlowSpec, extraFields: string[] = []): Set<string> {
  const names = new Set<string>(RESERVED_IDS);
  for (const step of spec.steps) {
    names.add(step.id);
    const s = step.settings ?? {};
    if (typeof s.save_as === "string") names.add(s.save_as);
    if (typeof s.sources_as === "string") names.add(s.sources_as);
    if (typeof s.save_messages === "string") names.add(s.save_messages);
    if (step.type === "input") for (const f of s.fields ?? []) names.add(f.name);
    if (step.type === "output") for (const f of s.fields ?? []) names.add(f);
  }
  for (const f of spec.data) names.add(f.name);
  for (const f of extraFields) names.add(f);
  if (spec.steps.some((s) => s.type === "input" && s.settings?.mode === "chat")) names.add("messages");
  return names;
}

export function uniqueName(base: string, taken: Set<string>): string {
  if (!taken.has(base)) return base;
  let n = 2;
  while (taken.has(`${base}_${n}`)) n += 1;
  return `${base}_${n}`;
}

/** The Flow Data fields a custom step writes with its default values ("{save_as}" → its value). */
export function customWrites(info: StepTypeInfo): string[] {
  const values = ((info.defaults as { values?: Record<string, unknown> }).values ?? {}) as Record<string, unknown>;
  return (info.writes ?? []).map((w) => {
    const ref = /^\{([a-z_][a-z0-9_]*)\}$/.exec(w);
    return ref ? String(values[ref[1]] ?? "") : w;
  });
}

export function createStep(info: StepTypeInfo, spec: FlowSpec, extraFields: string[] = []): Step {
  // A step's id can't be a Flow Data field, its own included ("Word count" writes word_count).
  const taken = usedNames(spec, [...extraFields, ...(info.type === "custom" ? customWrites(info) : [])]);
  const settings = clone(info.defaults) as Record<string, unknown>;
  const name = info.default_name;
  let baseId = toIdent(name);
  if (info.type === "input" || info.type === "output") baseId = info.type;
  const id = uniqueName(baseId, taken);
  return { id, type: info.type, name, description: "", settings };
}

export function getStep(spec: FlowSpec, id: string): Step | undefined {
  return spec.steps.find((s) => s.id === id);
}

export function addStep(spec: FlowSpec, step: Step, position: Position, connectFrom?: { step: string; exit?: string | null }): FlowSpec {
  const next = clone(spec);
  next.steps.push(step);
  next.canvas.steps[step.id] = position;
  if (connectFrom && !canConnect(next, connectFrom.step, step.id, connectFrom.exit ?? null)) {
    next.connections.push({ from: connectFrom.step, to: step.id, exit: connectFrom.exit ?? null });
  }
  return next;
}

export function updateStep(spec: FlowSpec, id: string, patch: Partial<Omit<Step, "id" | "type">>): FlowSpec {
  const next = clone(spec);
  const step = next.steps.find((s) => s.id === id);
  if (step) Object.assign(step, patch);
  return next;
}

/** A setting's value; "values.mode" reads one key inside an object setting (a custom step's
 * form values). */
export function getSetting(settings: Record<string, unknown> | undefined, key: string): any {
  if (!settings) return undefined;
  const dot = key.indexOf(".");
  if (dot < 0) return settings[key];
  const inner = settings[key.slice(0, dot)];
  return inner && typeof inner === "object" ? (inner as Record<string, unknown>)[key.slice(dot + 1)] : undefined;
}

/** Set one setting ("values.mode": one key inside an object setting). */
export function setSetting(spec: FlowSpec, id: string, key: string, value: unknown): FlowSpec {
  const dot = key.indexOf(".");
  if (dot < 0) return updateSettings(spec, id, { [key]: value });
  const outer = key.slice(0, dot);
  const current = (getStep(spec, id)?.settings[outer] ?? {}) as Record<string, unknown>;
  return updateSettings(spec, id, { [outer]: { ...current, [key.slice(dot + 1)]: value } });
}

/** A custom step's form values moved to another version: keep what is still on its form, and
 * take the new form's defaults for the rest (custom_steps.carry_values in Python). */
export function carryValues(values: Record<string, unknown>, defaults: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(defaults)) out[key] = key in values ? values[key] : value;
  return out;
}

export function updateSettings(spec: FlowSpec, id: string, patch: Record<string, unknown>): FlowSpec {
  const next = clone(spec);
  const step = next.steps.find((s) => s.id === id);
  if (!step) return spec;
  step.settings = { ...step.settings, ...patch };
  const old = getStep(spec, id)!;
  if (
    (hasExits(old) || hasExits(step)) &&
    ("exits" in patch || "otherwise" in patch || "options" in patch || "kind" in patch)
  ) {
    next.connections = reattachExits(next.connections, id, exitLabels(old), exitLabels(step));
  }
  return next;
}

/**
 * Keep a step's connections on the right exits after its exits change. Connections follow
 * labels, not positions: an exit that only moved keeps its connection, a renamed exit takes
 * its connection along, and a deleted exit's connection goes too.
 */
function reattachExits(connections: Connection[], id: string, before: string[], after: string[]): Connection[] {
  const removed = before.filter((label) => !after.includes(label));
  const added = after.filter((label) => !before.includes(label));
  const renamed = removed.length === added.length;
  return connections.flatMap((conn) => {
    if (conn.from !== id || conn.exit == null) return [conn];
    if (after.length === 0) return [{ ...conn, exit: null }]; // now a step with one way out
    if (after.includes(conn.exit)) return [conn];
    const idx = removed.indexOf(conn.exit);
    if (renamed && idx !== -1) return [{ ...conn, exit: added[idx] }];
    return [];
  });
}

export const EACH_ITEM = "Each item";
export const WHEN_DONE = "When done";

/** The labelled exits a step leaves by (a step without exits has one plain way out). */
export function exitLabels(step: Step): string[] {
  const s = step.settings ?? {};
  switch (step.type) {
    case "decision":
      return [...((s.exits ?? []) as { label: string }[]).map((e) => e.label), s.otherwise ?? "Otherwise"];
    case "jump":
      return [...((s.exits ?? []) as { label: string }[]).map((e) => e.label), s.otherwise ?? "Next"];
    case "ask_human":
      if (s.kind === "choose") return Array.from(new Set((s.options ?? []) as string[]));
      if (s.kind === "answer") return [];
      return ["Approved", "Rejected"];
    case "for_each":
      return [EACH_ITEM, WHEN_DONE];
    default:
      return [];
  }
}

export function hasExits(step: Step): boolean {
  return exitLabels(step).length > 0;
}

// ── agent tools ───────────────────────────────────────────────────────────

/** Step types an Agent can use as tools. */
export const TOOL_TYPES = new Set<StepType>(["http_request", "code", "subflow", "knowledge_search", "sql_query", "mcp_tool", "memory"]);

/** Step types that have tools: Agents, Deep Agents and Helpers. */
export const HAS_TOOLS = new Set<StepType>(["agent", "deep_agent", "helper"]);

/** The Agent (Deep Agent or Helper) that uses a step as a tool, if any. */
export function toolOf(spec: FlowSpec, stepId: string): string | null {
  const agent = spec.steps.find((s) => HAS_TOOLS.has(s.type) && ((s.settings.tools ?? []) as string[]).includes(stepId));
  return agent?.id ?? null;
}

/** The Deep Agent a Helper works for, if any. */
export function helperOf(spec: FlowSpec, stepId: string): string | null {
  const lead = spec.steps.find((s) => s.type === "deep_agent" && ((s.settings.helpers ?? []) as string[]).includes(stepId));
  return lead?.id ?? null;
}

/** Why a step can't become an Agent's tool, or null when it can. */
export function canAddTool(spec: FlowSpec, toolId: string, agentId: string): string | null {
  const tool = getStep(spec, toolId);
  const agent = getStep(spec, agentId);
  if (!tool || !agent) return "That step no longer exists.";
  if (!HAS_TOOLS.has(agent.type)) return "Only an Agent, a Deep Agent or a Helper has tools.";
  if (!TOOL_TYPES.has(tool.type)) return "Tools can be Web request, Code, Sub-flow, Knowledge Base search, Database query, MCP tool and Memory steps.";
  if (((agent.settings.tools ?? []) as string[]).includes(toolId)) return "The agent already has this tool.";
  if (spec.connections.some((c) => c.from === toolId || c.to === toolId))
    return "A tool only runs when the agent calls it. Remove this step's connections first.";
  return null;
}

export function addTool(spec: FlowSpec, agentId: string, toolId: string): FlowSpec {
  if (canAddTool(spec, toolId, agentId)) return spec;
  const next = clone(spec);
  const agent = next.steps.find((s) => s.id === agentId)!;
  agent.settings = { ...agent.settings, tools: [...((agent.settings.tools ?? []) as string[]), toolId] };
  return next;
}

export function removeTool(spec: FlowSpec, agentId: string, toolId: string): FlowSpec {
  const next = clone(spec);
  const agent = next.steps.find((s) => s.id === agentId);
  if (!agent) return spec;
  const tools = ((agent.settings.tools ?? []) as string[]).filter((t) => t !== toolId);
  const approve = ((agent.settings.addons?.approve_tools ?? []) as string[]).filter((t) => t !== toolId);
  agent.settings = { ...agent.settings, tools, addons: { ...(agent.settings.addons ?? {}), approve_tools: approve } };
  return next;
}

/** Why a step can't join a Deep Agent's Helpers, or null when it can. */
export function canAddHelper(spec: FlowSpec, helperId: string, leadId: string): string | null {
  const helper = getStep(spec, helperId);
  const lead = getStep(spec, leadId);
  if (!helper || !lead) return "That step no longer exists.";
  if (lead.type !== "deep_agent") return "Only a Deep Agent has Helpers.";
  if (helper.type !== "helper") return "Only a Helper step can join a Deep Agent's Helpers.";
  const owner = helperOf(spec, helperId);
  if (owner === leadId) return "It's already one of this Deep Agent's Helpers.";
  if (owner) return `This Helper already works for “${getStep(spec, owner)?.name || owner}”. A Helper belongs to one Deep Agent.`;
  return null;
}

export function addHelper(spec: FlowSpec, leadId: string, helperId: string): FlowSpec {
  if (canAddHelper(spec, helperId, leadId)) return spec;
  const next = clone(spec);
  const lead = next.steps.find((s) => s.id === leadId)!;
  lead.settings = { ...lead.settings, helpers: [...((lead.settings.helpers ?? []) as string[]), helperId] };
  return next;
}

export function removeHelper(spec: FlowSpec, leadId: string, helperId: string): FlowSpec {
  const next = clone(spec);
  const lead = next.steps.find((s) => s.id === leadId);
  if (!lead) return spec;
  lead.settings = { ...lead.settings, helpers: ((lead.settings.helpers ?? []) as string[]).filter((h) => h !== helperId) };
  return next;
}

/** Why a connection is not allowed, or null when it is fine. */
export function canConnect(spec: FlowSpec, from: string, to: string, exit: string | null): string | null {
  const source = getStep(spec, from);
  const target = getStep(spec, to);
  if (!source || !target) return "That step no longer exists.";
  if (from === to) return "A step can't connect to itself.";
  for (const id of [from, to]) {
    const agent = toolOf(spec, id);
    if (agent) return `“${getStep(spec, id)?.name || id}” is a tool of the agent “${getStep(spec, agent)?.name || agent}”; it runs when the agent calls it.`;
    if (getStep(spec, id)?.type === "helper")
      return "A Helper works when its Deep Agent hands it a task. Connect it to a Deep Agent's Helpers handle instead.";
  }
  if (target.type === "input") return "Nothing can lead into Input; it's where runs start.";
  if (source.type === "output") return "Output is the end of the flow.";
  if (source.type === "input" && target.type === "output") return "Put at least one step between Input and Output.";
  if (hasExits(source) && !exit) return "Drag from one of the step's exits.";
  if (hasExits(source) && spec.connections.some((c) => c.from === from && c.exit === exit))
    return `The exit “${exit}” already leads somewhere. Delete that connection first.`;
  if (source.type === "for_each" && exit === EACH_ITEM) {
    if (target.type === "output" || hasExits(target) || target.type === "for_each")
      return "“Each item” leads to one action, AI or Sub-flow step. To choose per item, use a Sub-flow.";
    if (spec.connections.some((c) => c.to === to)) return "That step already has a way in; the step run per item can't have another.";
  }
  const body = spec.connections.find((c) => c.to === from && c.exit === EACH_ITEM);
  if (body) return "This step runs once per item, so it can't lead on. Connect the For Each's “When done” exit instead.";
  if (spec.connections.some((c) => c.to === to && c.exit === EACH_ITEM))
    return "This step runs once per item for a For Each; nothing else can lead into it.";
  if (spec.connections.some((c) => c.from === from && c.to === to && (c.exit ?? null) === (exit ?? null)))
    return "These steps are already connected.";
  return null;
}

export function connect(spec: FlowSpec, from: string, to: string, exit: string | null = null): FlowSpec {
  if (canConnect(spec, from, to, exit)) return spec;
  const next = clone(spec);
  next.connections.push({ from, to, exit });
  return next;
}

export function sameConnection(a: Connection, b: Connection): boolean {
  return a.from === b.from && a.to === b.to && (a.exit ?? null) === (b.exit ?? null);
}

export function removeConnection(spec: FlowSpec, conn: Connection): FlowSpec {
  const next = clone(spec);
  next.connections = next.connections.filter((c) => !sameConnection(c, conn));
  return next;
}

export function removeSteps(spec: FlowSpec, ids: string[]): FlowSpec {
  const drop = new Set(ids);
  const next = clone(spec);
  next.steps = next.steps.filter((s) => !drop.has(s.id));
  next.connections = next.connections.filter((c) => !drop.has(c.from) && !drop.has(c.to));
  for (const step of next.steps) {
    const keep = (list: string[] | undefined) => (list ?? []).filter((t) => !drop.has(t));
    if (HAS_TOOLS.has(step.type) && ((step.settings.tools ?? []) as string[]).some((t) => drop.has(t))) {
      step.settings = {
        ...step.settings,
        tools: keep(step.settings.tools),
        addons: { ...(step.settings.addons ?? {}), approve_tools: keep(step.settings.addons?.approve_tools) },
      };
    }
    if (step.type === "deep_agent" && ((step.settings.helpers ?? []) as string[]).some((h) => drop.has(h))) {
      step.settings = { ...step.settings, helpers: keep(step.settings.helpers) };
    }
  }
  for (const id of ids) delete next.canvas.steps[id];
  return next;
}

export function moveSteps(spec: FlowSpec, positions: Record<string, Position>): FlowSpec {
  const next = clone(spec);
  for (const [id, pos] of Object.entries(positions)) {
    next.canvas.steps[id] = { x: Math.round(pos.x), y: Math.round(pos.y) };
  }
  return next;
}

export function renameStepId(spec: FlowSpec, from: string, to: string): FlowSpec {
  if (from === to || !getStep(spec, from) || getStep(spec, to)) return spec;
  const next = clone(spec);
  for (const step of next.steps) if (step.id === from) step.id = to;
  for (const step of next.steps) {
    if (!HAS_TOOLS.has(step.type)) continue;
    const rename = (list: string[] | undefined) => (list ?? []).map((t) => (t === from ? to : t));
    step.settings = {
      ...step.settings,
      tools: rename(step.settings.tools),
      addons: { ...(step.settings.addons ?? {}), approve_tools: rename(step.settings.addons?.approve_tools) },
    };
    if (step.type === "deep_agent") step.settings = { ...step.settings, helpers: rename(step.settings.helpers) };
  }
  for (const conn of next.connections) {
    if (conn.from === from) conn.from = to;
    if (conn.to === from) conn.to = to;
  }
  if (next.canvas.steps[from]) {
    next.canvas.steps[to] = next.canvas.steps[from];
    delete next.canvas.steps[from];
  }
  return next;
}

/** Put a new step between a step and everything that currently leads into it. */
export function insertBefore(spec: FlowSpec, beforeId: string, step: Step): FlowSpec {
  const target = spec.canvas.steps[beforeId] ?? { x: 0, y: 0 };
  let next = clone(spec);
  next.steps.push(step);
  next.canvas.steps[step.id] = { x: target.x - NODE_WIDTH - 60, y: target.y };
  for (const conn of next.connections) if (conn.to === beforeId) conn.to = step.id;
  next.connections.push({ from: step.id, to: beforeId, exit: null });
  // Shift the target and everything to its right to make room.
  next = shiftRight(next, target.x, NODE_WIDTH + 60, step.id);
  return next;
}

function shiftRight(spec: FlowSpec, fromX: number, by: number, except: string): FlowSpec {
  for (const [id, pos] of Object.entries(spec.canvas.steps)) {
    if (id !== except && pos.x >= fromX) spec.canvas.steps[id] = { x: pos.x + by, y: pos.y };
  }
  return spec;
}

/** Replace {from} with {to} in a template setting, or a field reference equal to `from`. */
export function renameVariable(spec: FlowSpec, stepId: string, setting: string, from: string, to: string): FlowSpec {
  const step = getStep(spec, stepId);
  if (!step) return spec;
  const value = getSetting(step.settings, setting);
  if (typeof value === "string") {
    const replaced = value.includes(`{${from}}`) ? value.split(`{${from}}`).join(`{${to}}`) : value === from ? to : value;
    return setSetting(spec, stepId, setting, replaced);
  }
  if (setting === "headers" && value && typeof value === "object") {
    const headers = Object.fromEntries(
      Object.entries(value as Record<string, string>).map(([k, v]) => [k, v.split(`{${from}}`).join(`{${to}}`)]),
    );
    return updateSettings(spec, stepId, { headers });
  }
  if (setting === "exits" && Array.isArray(value)) {
    const exits = value.map((ex) =>
      ex.when?.field === from ? { ...ex, when: { ...ex.when, field: to } } : ex,
    );
    return updateSettings(spec, stepId, { exits });
  }
  return spec;
}

/** Lay out steps left to right with dagre. */
export function autoLayout(spec: FlowSpec): FlowSpec {
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: "LR", nodesep: 50, ranksep: 90, marginx: 20, marginy: 20 });
  g.setDefaultEdgeLabel(() => ({}));
  for (const step of spec.steps) {
    const exits = exitLabels(step).length;
    g.setNode(step.id, {
      width: exits ? DECISION_WIDTH : NODE_WIDTH,
      height: exits ? 80 + exits * 26 : NODE_HEIGHT,
    });
  }
  for (const c of spec.connections) if (getStep(spec, c.from) && getStep(spec, c.to)) g.setEdge(c.from, c.to);
  dagre.layout(g);
  const positions: Record<string, Position> = {};
  for (const step of spec.steps) {
    const node = g.node(step.id);
    if (node) positions[step.id] = { x: node.x - node.width / 2, y: node.y - node.height / 2 };
  }
  return moveSteps(spec, positions);
}

/** A free spot to the right of the right-most step. */
export function nextFreePosition(spec: FlowSpec): Position {
  const xs = Object.values(spec.canvas.steps);
  if (!xs.length) return { x: 0, y: 120 };
  const maxX = Math.max(...xs.map((p) => p.x));
  const ys = xs.filter((p) => p.x === maxX).map((p) => p.y);
  return { x: maxX + NODE_WIDTH + 60, y: ys[0] ?? 120 };
}

export interface Clipboard {
  steps: Step[];
  connections: Connection[];
  positions: Record<string, Position>;
}

export function copySteps(spec: FlowSpec, ids: string[]): Clipboard {
  // A flow has one Input step, so it is never copied (nor are its connections).
  const steps = spec.steps.filter((s) => ids.includes(s.id) && s.type !== "input");
  const keep = new Set(steps.map((s) => s.id));
  return {
    steps: clone(steps),
    connections: clone(spec.connections.filter((c) => keep.has(c.from) && keep.has(c.to))),
    positions: Object.fromEntries(
      [...keep].filter((id) => spec.canvas.steps[id]).map((id) => [id, spec.canvas.steps[id]]),
    ),
  };
}

/** Paste copied steps with fresh ids; returns the new spec and the pasted ids. */
export function pasteSteps(spec: FlowSpec, clip: Clipboard, offset = 40): { spec: FlowSpec; ids: string[] } {
  const next = clone(spec);
  const taken = usedNames(next);
  const remap: Record<string, string> = {};
  for (const step of clip.steps) {
    const id = uniqueName(step.id, taken);
    taken.add(id);
    remap[step.id] = id;
    next.steps.push({ ...clone(step), id });
    const pos = clip.positions[step.id] ?? { x: 0, y: 0 };
    next.canvas.steps[id] = { x: pos.x + offset, y: pos.y + offset };
  }
  for (const conn of clip.connections) {
    if (!remap[conn.from] || !remap[conn.to]) continue;
    next.connections.push({ ...conn, from: remap[conn.from], to: remap[conn.to] });
  }
  // A pasted agent uses the pasted copies of its tools; tools that weren't copied stay with the
  // original agent (a step is the tool of one agent).
  for (const id of Object.values(remap)) {
    const step = next.steps.find((s) => s.id === id)!;
    if (!HAS_TOOLS.has(step.type)) continue;
    const copied = (list: string[] | undefined) => (list ?? []).filter((t) => remap[t]).map((t) => remap[t]);
    step.settings = {
      ...step.settings,
      tools: copied(step.settings.tools),
      addons: { ...(step.settings.addons ?? {}), approve_tools: copied(step.settings.addons?.approve_tools) },
    };
    // A pasted Deep Agent works with the pasted copies of its Helpers (a Helper has one).
    if (step.type === "deep_agent") step.settings = { ...step.settings, helpers: copied(step.settings.helpers) };
  }
  return { spec: next, ids: Object.values(remap) };
}

export const STEP_TYPES_WITH_OUTPUT: StepType[] = [
  "ai_model",
  "instructions",
  "http_request",
  "code",
  "subflow",
  "agent",
  "deep_agent",
  "knowledge_search",
  "sql_query",
  "mcp_tool",
];

/** Insert a multi-agent pattern (a template's steps, without its Input and Output) below the
 * flow, with the Flow Data fields it uses. The new steps aren't connected to the flow yet. */
export function insertPattern(spec: FlowSpec, pattern: FlowSpec): { spec: FlowSpec; ids: string[] } {
  const steps = pattern.steps.filter((s) => s.type !== "input" && s.type !== "output");
  const keep = new Set(steps.map((s) => s.id));
  const own = Object.values(spec.canvas.steps);
  const top = own.length ? Math.max(...own.map((p) => p.y)) + NODE_HEIGHT + 160 : 0;
  const left = own.length ? Math.min(...own.map((p) => p.x)) : 0;
  const theirs = steps.map((s) => pattern.canvas.steps[s.id] ?? { x: 0, y: 0 });
  const minX = Math.min(...theirs.map((p) => p.x));
  const minY = Math.min(...theirs.map((p) => p.y));
  const positions: Record<string, Position> = {};
  steps.forEach((s, i) => (positions[s.id] = { x: theirs[i].x - minX + left, y: theirs[i].y - minY + top }));
  const clip: Clipboard = { steps, connections: pattern.connections.filter((c) => keep.has(c.from) && keep.has(c.to)), positions };
  const pasted = pasteSteps(spec, clip, 0);
  const known = new Set(pasted.spec.data.map((d) => d.name));
  pasted.spec.data = [...pasted.spec.data, ...pattern.data.filter((d) => !known.has(d.name))];
  return pasted;
}

/** Add a new Helper to a Deep Agent, placed under it (to the right of its tools). */
export function addHelperStep(spec: FlowSpec, leadId: string, step: Step): FlowSpec {
  const at = spec.canvas.steps[leadId] ?? { x: 0, y: 0 };
  const lead = getStep(spec, leadId);
  const tools = ((lead?.settings.tools ?? []) as string[]).length;
  const count = ((lead?.settings.helpers ?? []) as string[]).length;
  const next = addStep(spec, step, { x: at.x + 140 + (tools + count) * (NODE_WIDTH + 30), y: at.y + 220 });
  return addHelper(next, leadId, step.id);
}

/** Add a new step as an Agent's tool, placed under the agent. */
export function addToolStep(spec: FlowSpec, agentId: string, step: Step): FlowSpec {
  const at = spec.canvas.steps[agentId] ?? { x: 0, y: 0 };
  const count = ((getStep(spec, agentId)?.settings.tools ?? []) as string[]).length;
  const next = addStep(spec, step, { x: at.x - 120 + count * (NODE_WIDTH + 30), y: at.y + 220 });
  return addTool(next, agentId, step.id);
}

/** Steps and Flow Data from an OpenAPI import: new ids where they clash, positioned in a row. */
export function addImportedSteps(spec: FlowSpec, steps: Step[], data: FlowSpec["data"], agentId?: string | null): FlowSpec {
  let next = clone(spec);
  const known = new Set(next.data.map((f) => f.name));
  for (const field of data) if (!known.has(field.name)) next.data.push({ ...field, update: field.update ?? "replace", type: field.type ?? "text", description: field.description ?? "" });
  const origin = agentId ? (spec.canvas.steps[agentId] ?? { x: 0, y: 0 }) : nextFreePosition(spec);
  steps.forEach((step, i) => {
    const position = agentId
      ? { x: origin.x - 120 + i * (NODE_WIDTH + 30), y: origin.y + 220 }
      : { x: origin.x + i * (NODE_WIDTH + 30), y: origin.y + 200 };
    next = addStep(next, { ...step, name: step.name ?? step.id, description: step.description ?? "" }, position);
    if (agentId) next = addTool(next, agentId, step.id);
  });
  return next;
}

/** Flow Data fields declared in the Flow Data panel. */
export function setDataFields(spec: FlowSpec, data: FlowSpec["data"]): FlowSpec {
  return { ...clone(spec), data: clone(data) };
}

export function setFlowSettings(spec: FlowSpec, patch: Record<string, unknown>): FlowSpec {
  const next = clone(spec);
  next.settings = { ...(next.settings ?? {}), ...patch };
  for (const [k, v] of Object.entries(next.settings)) if (v === null || v === undefined || v === "") delete (next.settings as Record<string, unknown>)[k];
  return next;
}

export function setRunPolicy(spec: FlowSpec, id: string, patch: Record<string, unknown>): FlowSpec {
  const next = clone(spec);
  const step = next.steps.find((s) => s.id === id);
  if (!step) return spec;
  const policy: Record<string, unknown> = { ...(step.run ?? {}), ...patch };
  for (const [k, v] of Object.entries(policy)) if (v === null || v === undefined || v === "" || v === false || v === 0) delete policy[k];
  if (Object.keys(policy).length) step.run = policy;
  else delete step.run;
  return next;
}
