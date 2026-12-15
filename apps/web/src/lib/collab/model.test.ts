import { describe, expect, it } from "vitest";
import * as Y from "yjs";
import type { FlowSpec } from "../types";
import fixture from "./fixture.json";
import { applySpec, mergeText, patchText, seedDoc, share, textChange, toSpec, TEXT_KEYS } from "./model";

const unb64 = (text: string) => Uint8Array.from(atob(text), (c) => c.charCodeAt(0));
/** The server writes out "no viewport" as null; here it is left out. */
const asHere = (spec: object) => ({ ...spec, canvas: { ...(spec as FlowSpec).canvas, viewport: (spec as FlowSpec).canvas.viewport ?? undefined } });

const flow = (): FlowSpec =>
  ({
    version: 1,
    name: "Support reply",
    description: "Drafts a reply",
    settings: { max_steps: 25 },
    data: [{ name: "email", type: "text" }],
    steps: [
      { id: "input", type: "input", name: "Input", settings: { fields: [{ name: "email" }] } },
      { id: "write", type: "instructions", name: "Write", settings: { system: "Be kind.", user: "Reply to {email}" } },
      { id: "check", type: "decision", name: "Check", settings: { conditions: [{ when: "x", exit: "Yes" }], otherwise: "No" } },
      { id: "output", type: "output", name: "Output", settings: { fields: ["reply"] } },
    ],
    connections: [
      { from: "input", to: "write", exit: null },
      { from: "write", to: "check", exit: null },
      { from: "check", to: "output", exit: "Yes" },
    ],
    canvas: { steps: { input: { x: 0, y: 0 }, write: { x: 260, y: 0 } }, notes: [{ id: "n1", text: "Hello", x: 1, y: 2, width: 200, height: 100 }], viewport: { x: 0, y: 0, zoom: 1 } },
  }) as unknown as FlowSpec;

const copyOf = (doc: Y.Doc) => {
  const other = new Y.Doc();
  Y.applyUpdate(other, Y.encodeStateAsUpdate(doc));
  return other;
};

const sync = (a: Y.Doc, b: Y.Doc) => {
  Y.applyUpdate(b, Y.encodeStateAsUpdate(a, Y.encodeStateVector(b)));
  Y.applyUpdate(a, Y.encodeStateAsUpdate(b, Y.encodeStateVector(a)));
};

const edit = (doc: Y.Doc, change: (spec: FlowSpec) => void) => {
  const base = toSpec(doc);
  const next = structuredClone(base);
  change(next);
  applySpec(doc, base, next);
};

const step = (spec: FlowSpec, id: string) => spec.steps.find((s) => s.id === id)!;

describe("the shared document of a flow", () => {
  it("gives back the flow it was filled with", () => {
    const doc = new Y.Doc();
    seedDoc(doc, flow());
    expect(toSpec(doc)).toEqual(flow());
    expect(toSpec(copyOf(doc))).toEqual(flow());
    expect(doc.getMap("steps").get("write")).toBeInstanceOf(Y.Map);
    expect((doc.getMap("steps").get("write") as Y.Map<unknown>).get("settings")).toBeInstanceOf(Y.Map);
  });

  it("reads what the server's model writes (and the server reads its changes)", () => {
    const doc = new Y.Doc();
    Y.applyUpdate(doc, unb64(fixture.seeded));
    expect(toSpec(doc)).toEqual(asHere(fixture.spec));
    Y.applyUpdate(doc, unb64(fixture.change));
    expect(toSpec(doc)).toEqual(asHere(fixture.edited));
    expect(step(toSpec(doc), "write_prompt").settings.user).toMatch(/^Café 😀 Write a reply/);
    // An edit here on top of the server's copy reads back the same.
    edit(doc, (s) => {
      step(s, "write_prompt").settings.user = String(step(s, "write_prompt").settings.user).replace("😀", "😀🎉");
    });
    expect(step(toSpec(copyOf(doc)), "write_prompt").settings.user).toMatch(/^Café 😀🎉 Write/);
  });

  it("merges edits two people make at once without losing or doubling anything", () => {
    const start = new Y.Doc();
    seedDoc(start, flow());
    const ann = copyOf(start);
    const bob = copyOf(start);
    edit(ann, (s) => {
      step(s, "write").settings.user = "Dear team: " + String(step(s, "write").settings.user);
      step(s, "check").name = "Ann's check";
      s.steps.splice(1, 0, { id: "tidy", type: "code", name: "Tidy", settings: { code: "x" } } as never);
    });
    edit(bob, (s) => {
      step(s, "write").settings.user = String(step(s, "write").settings.user) + " Thanks!";
      step(s, "output").name = "Bob's output";
      s.steps.push({ id: "log", type: "code", name: "Log", settings: { code: "y" } } as never);
      s.connections.push({ from: "check", to: "log", exit: "No" });
    });
    sync(ann, bob);
    const merged = toSpec(ann);
    expect(merged).toEqual(toSpec(bob));
    expect(step(merged, "write").settings.user).toBe("Dear team: Reply to {email} Thanks!");
    expect(step(merged, "check").name).toBe("Ann's check");
    expect(step(merged, "output").name).toBe("Bob's output");
    expect(merged.steps.map((s) => s.id)).toEqual(["input", "tidy", "write", "check", "output", "log"]);
    expect(merged.connections).toContainEqual({ from: "check", to: "log", exit: "No" });
  });

  it("keeps emoji whole and places an old copy's change by the text around it", () => {
    expect(textChange("a😀b", "a😃b")).toEqual([1, 3, "😃"]);
    const doc = new Y.Doc();
    const text = new Y.Text("Line one.\nLine two.\nLine three.");
    doc.getMap("m").set("t", text);
    const base = text.toString();
    patchText(text, null, "Ann first. " + base);
    patchText(text, base, base.replace("Line two.", "Line 2!"));
    expect(text.toString()).toBe("Ann first. Line one.\nLine 2!\nLine three.");
  });

  it("merges what was typed in a box with a change made to it meanwhile", () => {
    expect(mergeText("Dear Sam, hello", "Dear Sam", "Dear Sam")).toBe("Dear Sam, hello");
    expect(mergeText("Dear Sam", "Dear Sam", "Dear Sam!")).toBe("Dear Sam!");
    expect(mergeText("Hi. Dear Sam", "Dear Sam", "Dear Sam, thanks")).toBe("Hi. Dear Sam, thanks");
    // nothing to place it by: what was typed wins
    expect(mergeText("xyz", "abc", "abd")).toBe("abd");
  });

  it("lists the same long-text settings as the server", () => {
    expect([...TEXT_KEYS].sort()).toEqual(["body", "code", "code_js", "instructions", "query", "question", "system", "url", "user"]);
  });

  it("keeps the objects of parts that didn't change, so only they redraw", () => {
    const before = flow();
    const after = structuredClone(before);
    after.steps[1].name = "Changed";
    const shared = share(before, after);
    expect(shared.steps[0]).toBe(before.steps[0]);
    expect(shared.steps[1]).not.toBe(before.steps[1]);
    expect(shared.connections).toBe(before.connections);
    expect(share(before, structuredClone(before))).toBe(before);
  });
});
