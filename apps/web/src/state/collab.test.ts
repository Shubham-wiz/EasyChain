import { beforeEach, describe, expect, it } from "vitest";
import * as Y from "yjs";
import { applySpec, toSpec } from "../lib/collab/model";
import type { FlowSpec } from "../lib/types";
import { adopt, flowDoc, MINE, redo, REMOTE, undo, useFlow } from "./flow";

const spec = {
  version: 1,
  name: "A",
  description: "",
  data: [],
  steps: [
    { id: "one", type: "code", name: "One", settings: { code: "1" } },
    { id: "two", type: "code", name: "Two", settings: { code: "2" } },
  ],
  connections: [],
  canvas: { steps: {}, notes: [] },
} as unknown as FlowSpec;

/** Someone else's change, made on their own copy of the document. */
function theirChange(change: (s: FlowSpec) => void): Uint8Array {
  const theirs = new Y.Doc();
  Y.applyUpdate(theirs, Y.encodeStateAsUpdate(flowDoc()));
  const before = Y.encodeStateVector(theirs);
  const base = toSpec(theirs);
  const next = structuredClone(base);
  change(next);
  applySpec(theirs, base, next);
  return Y.encodeStateAsUpdate(theirs, before);
}

const name = (id: string) => useFlow.getState().spec!.steps.find((s) => s.id === id)!.name;

describe("editing together: the flow store", () => {
  beforeEach(() => useFlow.getState().load("f", spec));

  it("shows others' changes, and Undo only undoes this person's own", () => {
    useFlow.getState().apply((s) => ({ ...s, steps: s.steps.map((x) => (x.id === "one" ? { ...x, name: "Mine" } : x)) }));
    const unchanged = useFlow.getState().spec!.steps[0];
    Y.applyUpdate(flowDoc(), theirChange((s) => (s.steps[1].name = "Theirs")), REMOTE);
    expect(name("two")).toBe("Theirs");
    expect(useFlow.getState().spec!.steps[0]).toBe(unchanged); // what didn't change isn't redrawn
    undo();
    expect(name("one")).toBe("One");
    expect(name("two")).toBe("Theirs");
    redo();
    expect(name("one")).toBe("Mine");
    expect(useFlow.getState().saveState).toBe("unsaved");
  });

  it("undoes a change the server made for this person (an applied suggestion)", () => {
    expect(useFlow.getState().canUndo).toBe(false);
    Y.applyUpdate(flowDoc(), theirChange((s) => (s.steps[0].settings.code = "better")), MINE);
    expect(useFlow.getState().spec!.steps[0].settings.code).toBe("better");
    expect(useFlow.getState().canUndo).toBe(true);
    undo();
    expect(useFlow.getState().spec!.steps[0].settings.code).toBe("1");
  });

  it("takes the room's copy and keeps what was typed before it arrived", () => {
    const loaded = useFlow.getState().spec!;
    const room = new Y.Doc();
    Y.applyUpdate(room, Y.encodeStateAsUpdate(flowDoc()));
    const before = toSpec(room);
    const roomNext = structuredClone(before);
    roomNext.steps[1].name = "Changed in the room";
    applySpec(room, before, roomNext);
    useFlow.getState().apply((s) => ({ ...s, steps: s.steps.map((x) => (x.id === "one" ? { ...x, name: "Typed early" } : x)) }));
    adopt(Y.encodeStateAsUpdate(room), loaded);
    expect(name("one")).toBe("Typed early");
    expect(name("two")).toBe("Changed in the room");
    expect(flowDoc()).not.toBe(room);
  });

  it("ignores edits from a role that can't change flows", () => {
    useFlow.getState().setReadOnly(true);
    useFlow.getState().apply((s) => ({ ...s, name: "Nope" }));
    expect(useFlow.getState().spec!.name).toBe("A");
    useFlow.getState().setReadOnly(false);
  });
});
