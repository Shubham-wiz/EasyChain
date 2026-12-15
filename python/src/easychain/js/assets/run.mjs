// Runs a flow exported to LangGraph.js for Easy Chain's Test Sets (`easychain test --target js`).
//
// It is not part of the export: Easy Chain copies it next to a built project and starts it as
// `node run.mjs <the flow's built module>`. Each line on stdin is a request to run (or resume)
// the flow; it answers with what happened, one JSON record per line, the way LangGraph.js
// streams it: tasks starting and finishing, tool calls, the exit each Decision took, and the
// state at the end. Easy Chain turns these into the same run events a Python run has, so the
// Test Set's checks apply unchanged.

import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";
import { Command, InMemoryStore, MemorySaver } from "@langchain/langgraph";

const flow = await import(pathToFileURL(process.argv[2]).href);
const graph = flow.buildGraph({ checkpointer: new MemorySaver(), store: new InMemoryStore() });

const ROLES = { human: "user", ai: "assistant", system: "system", tool: "tool" };
const MAX_STRING = 20000;

/** A value as plain JSON, the way Easy Chain shows run data (messages as role and content). */
function plain(value, depth = 0) {
  if (depth > 20) return "…";
  if (value === undefined || value === null) return null;
  if (typeof value === "string") {
    return value.length <= MAX_STRING
      ? value
      : `${value.slice(0, MAX_STRING)}… [${value.length - MAX_STRING} more characters]`;
  }
  if (typeof value === "number" || typeof value === "boolean") return value;
  if (typeof value === "bigint") return Number(value);
  if (typeof value === "object" && typeof value.getType === "function" && "content" in value) {
    const type = value.getType();
    const out = { role: ROLES[type] ?? type, content: value.text };
    if (value.tool_calls?.length) out.tool_calls = plain(value.tool_calls, depth + 1);
    return out;
  }
  if (Array.isArray(value)) return value.map((item) => plain(item, depth + 1));
  if (value instanceof Date) return value.toISOString();
  if (typeof value === "object") {
    const out = {};
    for (const [key, item] of Object.entries(value)) out[key] = plain(item, depth + 1);
    return out;
  }
  return String(value);
}

function write(record) {
  process.stdout.write(JSON.stringify(record) + "\n");
}

function asObject(result) {
  if (Array.isArray(result)) {
    // [[key, value], …] in some LangGraph.js versions
    return Object.fromEntries(result.filter((pair) => Array.isArray(pair) && pair.length === 2));
  }
  return result && typeof result === "object" ? result : {};
}

function errorText(error) {
  if (!(error instanceof Error)) return { name: "Error", message: String(error) };
  const found = { name: error.name, message: error.message };
  const status = error.status ?? error.response?.status;
  if (typeof status === "number") found.status = status;
  const code = error.code ?? error.cause?.code;
  if (code) found.code = String(code);
  return found;
}

/** Tokens of each model call, from what LangChain.js reports when the call ends. */
function usageCounter() {
  const calls = [];
  return {
    calls,
    handler: {
      handleLLMEnd(output) {
        const message = output?.generations?.[0]?.[0]?.message;
        const usage = message?.usage_metadata;
        const tokens = output?.llmOutput?.tokenUsage;
        calls.push({
          model: message?.response_metadata?.model_name ?? message?.response_metadata?.model ?? null,
          input_tokens: usage?.input_tokens ?? tokens?.promptTokens ?? 0,
          output_tokens: usage?.output_tokens ?? tokens?.completionTokens ?? 0,
        });
      },
    },
  };
}

async function run(request) {
  const usage = usageCounter();
  const config = {
    configurable: { thread_id: request.thread_id },
    recursionLimit: request.recursion_limit ?? 25,
    streamMode: ["tasks"],
    subgraphs: true,
    callbacks: [usage.handler],
  };
  if (request.max_concurrency) config.maxConcurrency = request.max_concurrency;
  const input = "resume" in request ? new Command({ resume: request.resume }) : request.input;
  // A root task's state when it started: a Decision's exit is picked from it and the update.
  const started = new Map();
  const routers = request.routers ?? {};
  try {
    const stream = await graph.stream(input, config);
    for await (const [ns, mode, payload] of stream) {
      if (mode !== "tasks") continue;
      // An agent's tools node gets each tool call the model asked for (createAgent sends it
      // one call at a time); a call that a limit or a person refused never gets there.
      const call = payload.name === "tools" ? payload.input?.lg_tool_call : undefined;
      if (call && "input" in payload) {
        write({ t: "tool_start", ns, id: payload.id, name: call.name, call_id: call.id ?? null, args: plain(call.args ?? {}) });
        continue;
      }
      if (payload.name === "tools" && ns.length && !("input" in payload)) {
        const result = asObject(payload.result);
        for (const message of result.messages ?? []) {
          if (typeof message?.getType !== "function" || message.getType() !== "tool") continue;
          write({ t: "tool_end", ns, name: message.name, call_id: message.tool_call_id ?? null, result: plain(message.text), status: message.status ?? "success" });
        }
        if (payload.error) write({ t: "tool_end", ns, name: null, call_id: null, error: errorText(payload.error) });
        continue;
      }
      if ("input" in payload) {
        if (!ns.length) started.set(payload.id, payload.input ?? {});
        write({ t: "task_start", ns, id: payload.id, name: payload.name, input: ns.length ? null : plain(payload.input) });
        continue;
      }
      const record = { t: "task_end", ns, id: payload.id, name: payload.name };
      if (payload.error) record.error = errorText(payload.error);
      if (payload.interrupts?.length) {
        record.interrupts = payload.interrupts.map((item) => ({ id: item.id, value: plain(item.value) }));
      }
      const result = asObject(payload.result);
      if (!ns.length) record.result = plain(result);
      write(record);
      const router = routers[payload.name];
      if (!ns.length && router && !payload.error && !payload.interrupts?.length) {
        try {
          const exit = flow[router]({ ...(started.get(payload.id) ?? {}), ...result });
          if (typeof exit === "string") write({ t: "route", step: payload.name, exit });
        } catch {
          // routing errors surface from LangGraph itself
        }
      }
      started.delete(payload.id);
    }
  } catch (error) {
    write({ t: "error", ...errorText(error), usage: usage.calls });
    return;
  }
  const snapshot = await graph.getState({ configurable: { thread_id: request.thread_id } });
  const interrupts = (snapshot.tasks ?? []).flatMap((task) =>
    (task.interrupts ?? []).map((item) => ({ id: item.id, value: plain(item.value), step: task.name })),
  );
  write({
    t: "end",
    values: plain(snapshot.values ?? {}),
    next: [...(snapshot.next ?? [])],
    interrupts,
    usage: usage.calls,
  });
}

// One request at a time, in order; the answer to each ends with an "end" or "error" record.
const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of lines) {
  if (!line.trim()) continue;
  await run(JSON.parse(line));
  write({ t: "ready" });
}
