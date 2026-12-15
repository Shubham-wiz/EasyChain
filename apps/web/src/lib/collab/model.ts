/**
 * How a flow lives in a Yjs document while people edit it together (docs/collaboration.md).
 *
 * The same layout as the server's `python/src/easychain/collab/model.py`; the two must agree.
 * Only maps and texts (no arrays): lists of the flow are maps keyed by id with a place number,
 * so two people adding steps at once both keep theirs and nothing is duplicated. Leaves are
 * JSON strings (numbers and objects read the same in Python and here). Long text (instructions,
 * prompts, code, queries) is a Yjs text, so two people can type in one box.
 */
import * as Y from "yjs";
import type { FlowSpec } from "../types";

export const LAYOUT = 1;
/** Settings edited in a text, template, code or SQL box: Yjs texts. */
export const TEXT_KEYS = new Set(["instructions", "system", "user", "body", "url", "code", "code_js", "question", "query"]);
export const ROOTS = ["flow", "steps", "data", "connections", "positions", "notes"] as const;
const ORDER = "#order";
const COLLECTIONS = new Set(["data", "steps", "connections", "canvas"]);
const TOP_ORDER = ["version", "name", "description", "settings", "data", "steps", "connections"];
const STEP_ORDER = ["id", "type", "name", "description", "settings", "run"];
const NOTE_ORDER = ["id", "text"];
// How much text on each side places a change in a text others changed meanwhile.
const CONTEXTS = [32, 16, 8, 4];

type Obj = Record<string, unknown>;
const MISSING: unique symbol = Symbol("missing");
type Maybe = unknown | typeof MISSING;

export const J = (value: unknown): string => JSON.stringify(value);

function unJ(raw: unknown): unknown {
  if (typeof raw !== "string") return raw;
  try {
    return JSON.parse(raw);
  } catch {
    return raw;
  }
}

const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);

/** Equal as JSON values (key order doesn't matter; a missing key and `undefined` are the same). */
export function same(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a)) {
    return Array.isArray(b) && a.length === b.length && a.every((x, i) => same(x, b[i]));
  }
  if (isObj(a) && isObj(b)) {
    const ka = Object.keys(a).filter((k) => a[k] !== undefined);
    const kb = Object.keys(b).filter((k) => b[k] !== undefined);
    return ka.length === kb.length && ka.every((k) => k in b && same(a[k], b[k]));
  }
  return false;
}

/** Field `key` of an object, or MISSING (absent or undefined, as JSON has it). */
function field(obj: unknown, key: string): Maybe {
  if (!isObj(obj) || !(key in obj) || obj[key] === undefined) return MISSING;
  return obj[key];
}

function keysOf(...objs: unknown[]): string[] {
  const keys = new Set<string>();
  for (const obj of objs) if (isObj(obj)) for (const k of Object.keys(obj)) if (obj[k] !== undefined) keys.add(k);
  return [...keys];
}

export function connectionKey(c: Obj): string {
  return `${String(c.from)}->${String(c.to)}${c.exit == null ? "" : `:${String(c.exit)}`}`;
}

export function roots(doc: Y.Doc) {
  return Object.fromEntries(ROOTS.map((name) => [name, doc.getMap<unknown>(name)])) as Record<(typeof ROOTS)[number], Y.Map<unknown>>;
}

// ── reading the flow out of the document ─────────────────────────────────

function leaf(value: unknown): unknown {
  if (value instanceof Y.Text) return value.toString();
  if (value instanceof Y.Map) {
    const out: Obj = {};
    for (const [k, v] of value.entries()) out[k] = leaf(v);
    return out;
  }
  return unJ(value);
}

function place(order: unknown): number {
  const n = typeof order === "number" ? order : Number(order);
  return Number.isFinite(n) ? n : 0;
}

const byPlace = <T,>(a: [number, string, T], b: [number, string, T]) => a[0] - b[0] || (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0);

function orderedValues(root: Y.Map<unknown>): [string, unknown][] {
  const entries: [number, string, unknown][] = [];
  for (const [key, raw] of root.entries()) {
    const entry = unJ(raw);
    if (isObj(entry) && "v" in entry) entries.push([place(entry.o), key, entry.v]);
  }
  return entries.sort(byPlace).map(([, k, v]) => [k, v]);
}

function orderedMaps(root: Y.Map<unknown>): [string, Y.Map<unknown>][] {
  const entries: [number, string, Y.Map<unknown>][] = [];
  for (const [key, item] of root.entries()) if (item instanceof Y.Map) entries.push([place(unJ(item.get(ORDER))), key, item]);
  return entries.sort(byPlace).map(([, k, v]) => [k, v]);
}

function inOrder(fields: Obj, order: string[]): Obj {
  const out: Obj = {};
  for (const k of order) if (k in fields) out[k] = fields[k];
  for (const k of Object.keys(fields).sort()) if (!(k in out)) out[k] = fields[k];
  return out;
}

function item(map: Y.Map<unknown>, order: string[]): Obj {
  const fields: Obj = {};
  for (const [k, v] of map.entries()) if (k !== ORDER) fields[k] = leaf(v);
  return inOrder(fields, order);
}

/** The flow the document holds. */
export function toSpec(doc: Y.Doc): FlowSpec {
  const r = roots(doc);
  const top: Obj = {};
  for (const [k, v] of r.flow.entries()) if (k !== "viewport" && !k.startsWith("#")) top[k] = leaf(v);
  const out = inOrder(top, TOP_ORDER);
  out.data = orderedValues(r.data).map(([, v]) => v);
  out.steps = orderedMaps(r.steps).map(([, m]) => item(m, STEP_ORDER));
  out.connections = orderedValues(r.connections).map(([, v]) => v);
  const canvas: Obj = {
    steps: Object.fromEntries(orderedValues(r.positions)),
    notes: orderedMaps(r.notes).map(([, m]) => item(m, NOTE_ORDER)),
  };
  if (r.flow.has("viewport")) canvas.viewport = unJ(r.flow.get("viewport"));
  out.canvas = canvas;
  return out as unknown as FlowSpec;
}

export function isEmpty(doc: Y.Doc): boolean {
  return Object.values(roots(doc)).every((root) => root.size === 0);
}

// ── writing a change into the document ───────────────────────────────────

const isHigh = (code: number) => code >= 0xd800 && code <= 0xdbff;
const isLow = (code: number) => code >= 0xdc00 && code <= 0xdfff;

/** [start, end, inserted]: replacing old.slice(start, end) by `inserted` makes `next`. Never
 * splits a character made of two UTF-16 units (an emoji). */
export function textChange(old: string, next: string): [number, number, string] {
  const limit = Math.min(old.length, next.length);
  let start = 0;
  while (start < limit && old.charCodeAt(start) === next.charCodeAt(start)) start++;
  if (start > 0 && isHigh(old.charCodeAt(start - 1))) start--;
  let end = 0;
  while (end < limit - start && old.charCodeAt(old.length - 1 - end) === next.charCodeAt(next.length - 1 - end)) end++;
  if (end > 0 && isLow(old.charCodeAt(old.length - end))) end--;
  return [start, old.length - end, next.slice(start, next.length - end)];
}

function replace(text: Y.Text, start: number, end: number, inserted: string) {
  if (end > start) text.delete(start, end - start);
  if (inserted) text.insert(start, inserted);
}

/** Make the text say `next`. Exact when it holds `base`; otherwise the change from `base` to
 * `next` goes where the text around it is found (others' typing stays), and only when it can't
 * be found does `next` replace the whole text. */
export function patchText(text: Y.Text, base: string | null, next: string): boolean {
  const current = text.toString();
  if (current === next) return false;
  if (base === null || current === base) {
    replace(text, ...textChange(current, next));
    return true;
  }
  const [start, end, inserted] = textChange(base, next);
  const removed = base.slice(start, end);
  for (const size of CONTEXTS) {
    const before = base.slice(Math.max(0, start - size), start);
    const after = base.slice(end, end + size);
    for (const [left, right] of [
      [before, after],
      [before, ""],
      ["", after],
    ]) {
      const probe = left + removed + right;
      if (!probe) continue;
      const at = current.indexOf(probe);
      if (at >= 0 && current.indexOf(probe, at + 1) < 0) {
        const begin = at + left.length;
        replace(text, begin, begin + removed.length, inserted);
        return true;
      }
    }
  }
  replace(text, 0, current.length, next);
  return true;
}

/** Both changes to a piece of text: `mine` was typed from `base`, which meanwhile became
 * `current` (someone else's change, an undo). Placed as `patchText` places it. */
export function mergeText(current: string, base: string, mine: string): string {
  if (mine === base) return current;
  if (current === base) return mine;
  const text = new Y.Doc().getText("t");
  text.insert(0, current);
  patchText(text, base, mine);
  return text.toString();
}

function put(target: Y.Map<unknown>, key: string, old: Maybe, next: Maybe, text = false) {
  if (old === MISSING && next === MISSING) return;
  if (old !== MISSING && next !== MISSING && same(old, next)) return; // unchanged: what's there stays
  const current = target.get(key);
  if (next === MISSING) {
    if (target.has(key)) target.delete(key);
    return;
  }
  if (text && typeof next === "string") {
    if (current instanceof Y.Text) patchText(current, typeof old === "string" ? old : null, next);
    else target.set(key, new Y.Text(next));
    return;
  }
  if (typeof current === "string" && same(unJ(current), next)) return;
  target.set(key, J(next));
}

function putSettings(step: Y.Map<unknown>, old: Maybe, next: Maybe) {
  if (!isObj(next)) {
    put(step, "settings", old, next);
    return;
  }
  let settings = step.get("settings");
  let before = isObj(old) ? old : {};
  if (!(settings instanceof Y.Map)) {
    settings = new Y.Map<unknown>();
    step.set("settings", settings);
    before = {};
  }
  for (const key of keysOf(before, next)) put(settings as Y.Map<unknown>, key, field(before, key), field(next, key), TEXT_KEYS.has(key));
}

function putStep(map: Y.Map<unknown>, old: Obj, next: Obj) {
  for (const key of keysOf(old, next)) {
    if (key === "settings") putSettings(map, field(old, key), field(next, key));
    else put(map, key, field(old, key), field(next, key), key === "description");
  }
}

function putNote(map: Y.Map<unknown>, old: Obj, next: Obj) {
  for (const key of keysOf(old, next)) put(map, key, field(old, key), field(next, key), key === "text");
}

/** Place numbers to write: for new keys, between their neighbours'; for every key when the
 * change reorders the ones that were there (or places run out). */
function planPlaces(held: Map<string, number>, oldKeys: string[], newKeys: string[]): Map<string, number> {
  const newSet = new Set(newKeys);
  const kept = new Set(oldKeys.filter((k) => newSet.has(k) && held.has(k)));
  const renumber = () => new Map(newKeys.map((k, i) => [k, i] as [string, number]));
  const a = oldKeys.filter((k) => kept.has(k));
  const b = newKeys.filter((k) => kept.has(k));
  if (a.length !== b.length || a.some((k, i) => k !== b[i])) return renumber();
  const places = new Map<string, number>();
  for (const k of newKeys) if (kept.has(k)) places.set(k, held.get(k)!);
  const planned = new Map<string, number>();
  for (let i = 0; i < newKeys.length; i++) {
    const key = newKeys[i];
    if (places.has(key)) continue;
    const before = newKeys.slice(0, i).reverse().find((k) => places.has(k));
    const after = newKeys.slice(i + 1).find((k) => places.has(k));
    let at: number;
    if (before !== undefined && after !== undefined) {
      const lo = places.get(before)!;
      const hi = places.get(after)!;
      at = (lo + hi) / 2;
      if (!(lo < at && at < hi)) return renumber();
    } else if (before !== undefined) at = places.get(before)! + 1;
    else if (after !== undefined) at = places.get(after)! - 1;
    else at = 0;
    places.set(key, at);
    planned.set(key, at);
  }
  return planned;
}

function syncValues(root: Y.Map<unknown>, old: [string, unknown][], next: [string, unknown][]) {
  const oldMap = new Map(old);
  const newMap = new Map(next);
  for (const key of oldMap.keys()) if (!newMap.has(key) && root.has(key)) root.delete(key);
  const held = new Map<string, number>();
  for (const [key, raw] of root.entries()) {
    const entry = unJ(raw);
    if (isObj(entry)) held.set(key, place(entry.o));
  }
  const planned = planPlaces(held, [...oldMap.keys()], [...newMap.keys()]);
  for (const [key, value] of newMap) {
    const at = planned.get(key);
    if (!oldMap.has(key)) {
      root.set(key, J({ o: at ?? held.size, v: value }));
      continue;
    }
    const entry = root.has(key) ? unJ(root.get(key)) : null;
    if (!isObj(entry)) continue; // removed by someone else meanwhile: removing wins
    const changed = !same(oldMap.get(key), value);
    if (!changed && at === undefined) continue;
    // moving it keeps a change someone else made to it meanwhile
    root.set(key, J({ o: at ?? entry.o ?? 0, v: changed ? value : entry.v }));
  }
}

function syncMaps(root: Y.Map<unknown>, old: [string, Obj][], next: [string, Obj][], write: (m: Y.Map<unknown>, o: Obj, n: Obj) => void) {
  const oldMap = new Map(old);
  const newMap = new Map(next);
  for (const key of oldMap.keys()) if (!newMap.has(key) && root.has(key)) root.delete(key);
  const held = new Map<string, number>();
  for (const [key, m] of root.entries()) if (m instanceof Y.Map) held.set(key, place(unJ(m.get(ORDER))));
  const planned = planPlaces(held, [...oldMap.keys()], [...newMap.keys()]);
  for (const [key, value] of newMap) {
    const before = oldMap.get(key);
    let map: Y.Map<unknown>;
    if (before === undefined) {
      map = new Y.Map<unknown>();
      root.set(key, map);
      write(map, {}, value);
      if (!planned.has(key)) planned.set(key, held.size);
    } else {
      const found = root.get(key);
      if (!(found instanceof Y.Map)) continue; // removed by someone else meanwhile: removing wins
      map = found;
      write(map, before, value);
    }
    if (planned.has(key)) map.set(ORDER, J(planned.get(key)));
  }
}

function listed(items: unknown, key: (item: Obj) => string): [string, Obj][] {
  return Array.isArray(items) ? items.filter(isObj).map((x) => [key(x), x] as [string, Obj]) : [];
}

/**
 * Write the change from `base` to `next` into the document, in one transaction (`origin` says
 * whose it is). With `base` null the document is empty (seeding it).
 */
export function applySpec(doc: Y.Doc, base: FlowSpec | null, next: FlowSpec, origin: unknown = null) {
  const b = (base ?? {}) as unknown as Obj;
  const n = next as unknown as Obj;
  const r = roots(doc);
  doc.transact(() => {
    for (const key of keysOf(b, n)) {
      if (COLLECTIONS.has(key)) continue;
      put(r.flow, key, field(b, key), field(n, key), key === "description");
    }
    const oldCanvas = (isObj(b.canvas) ? b.canvas : {}) as Obj;
    const newCanvas = (isObj(n.canvas) ? n.canvas : {}) as Obj;
    const viewport = (c: Obj): Maybe => (c.viewport == null ? MISSING : c.viewport);
    put(r.flow, "viewport", viewport(oldCanvas), viewport(newCanvas));
    const name = (f: Obj) => String(f.name);
    syncValues(r.data, listed(b.data, name), listed(n.data, name));
    syncValues(r.connections, listed(b.connections, connectionKey), listed(n.connections, connectionKey));
    const positions = (c: Obj): [string, unknown][] => (isObj(c.steps) ? Object.entries(c.steps) : []);
    syncValues(r.positions, positions(oldCanvas), positions(newCanvas));
    const id = (x: Obj) => String(x.id);
    syncMaps(r.steps, listed(b.steps, id), listed(n.steps, id), putStep);
    syncMaps(r.notes, listed(oldCanvas.notes, id), listed(newCanvas.notes, id), putNote);
  }, origin);
}

/** Fill an empty document with a flow. */
export function seedDoc(doc: Y.Doc, spec: FlowSpec, origin: unknown = null) {
  doc.transact(() => {
    applySpec(doc, null, spec, origin);
    doc.getMap("flow").set("#layout", J(LAYOUT));
  }, origin);
}

/**
 * `next` with every part that equals the same part of `prev` replaced by `prev`'s object, so
 * React (and React Flow) only redraw what changed. Steps, notes and connections match by id.
 */
export function share<T>(prev: T, next: T): T {
  return shareValue(prev, next) as T;
}

function shareValue(prev: unknown, next: unknown): unknown {
  if (prev === next) return prev;
  if (Array.isArray(prev) && Array.isArray(next)) {
    const byId = new Map<unknown, unknown>();
    for (const x of prev) if (isObj(x) && "id" in x) byId.set(x.id, x);
    let all = prev.length === next.length;
    const out = next.map((x, i) => {
      const before = isObj(x) && "id" in x && byId.has(x.id) ? byId.get(x.id) : prev[i];
      const shared = shareValue(before, x);
      if (shared !== prev[i]) all = false;
      return shared;
    });
    return all ? prev : out;
  }
  if (isObj(prev) && isObj(next)) {
    const keys = Object.keys(next);
    let all = keys.length === Object.keys(prev).length;
    const out: Obj = {};
    for (const k of keys) {
      out[k] = shareValue(prev[k], next[k]);
      if (out[k] !== prev[k]) all = false;
    }
    return all ? prev : out;
  }
  return same(prev, next) ? prev : next;
}
