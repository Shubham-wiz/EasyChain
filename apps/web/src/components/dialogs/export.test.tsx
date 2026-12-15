import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, withTarget } from "../../lib/api";
import type { CompileResult, FlowSpec } from "../../lib/types";
import { useFlow } from "../../state/flow";
import { useUi } from "../../state/ui";
import { TooltipProvider } from "../ui";
import { ExportDialog } from "./ExportDialog";

vi.mock("../../lib/api", async (original) => ({
  ...(await original<typeof import("../../lib/api")>()),
  api: { compile: vi.fn(), exportZip: vi.fn(), flowYaml: vi.fn() },
  download: vi.fn(),
}));

const mocked = api as unknown as Record<"compile" | "exportZip", ReturnType<typeof vi.fn>>;

const spec: FlowSpec = {
  version: 1,
  name: "Count words",
  description: "",
  data: [],
  steps: [
    { id: "input", type: "input", name: "Input", description: "", settings: { fields: [{ name: "text" }] } },
    { id: "count", type: "code", name: "Count", description: "", settings: {} },
    { id: "output", type: "output", name: "Output", description: "", settings: {} },
  ],
  connections: [
    { from: "input", to: "count", exit: null },
    { from: "count", to: "output", exit: null },
  ],
  canvas: { steps: {}, notes: [] },
};

const python: CompileResult = {
  source: "def count(data):\n    ...\n",
  module_name: "count_words",
  snippets: {},
  requirements: ["langgraph==1.2.12"],
  issues: [],
};

const js: CompileResult = {
  source: "export async function count(data: FlowState): Promise<FlowUpdate> {}\n",
  module_name: "count_words",
  requirements: ["@langchain/langgraph@1.8.1", "langchain@1.6.12"],
  files: { "src/count_words.ts": "…" },
  issues: [
    {
      level: "error",
      code: "js_code_missing",
      message: "This Code step is written in Python. The LangGraph.js export needs the same function in JavaScript.",
      step: "count",
      setting: "code_js",
    },
  ],
  target: "js",
};

function show() {
  render(
    <TooltipProvider>
      <ExportDialog />
    </TooltipProvider>,
  );
}

beforeEach(() => {
  useFlow.getState().load("count-words", spec);
  useUi.getState().setExportOpen(true);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useUi.getState().setExportOpen(false);
});

describe("Export dialog", () => {
  it("exports Python by default", async () => {
    mocked.compile.mockResolvedValue(python);
    show();
    expect(await screen.findByText("Export as Python")).toBeTruthy();
    await waitFor(() => expect(mocked.compile).toHaveBeenCalledWith(spec, "count-words", "python"));
    expect((await screen.findByTestId("export-requirements")).textContent).toContain("requirements.txt");
    expect(screen.getByTestId("export-zip")).toHaveProperty("disabled", false);
  });

  it("offers LangGraph.js and shows what stops a JavaScript export", async () => {
    mocked.compile.mockImplementation(async (_spec: FlowSpec, _flow: string, target: string) => (target === "js" ? js : python));
    show();
    await screen.findByText("Export as Python");
    const tab = screen.getByRole("tab", { name: "LangGraph.js (TypeScript)" });
    fireEvent.mouseDown(tab);
    fireEvent.click(tab);
    expect(await screen.findByText("Export as LangGraph.js")).toBeTruthy();
    await waitFor(() => expect(mocked.compile).toHaveBeenLastCalledWith(spec, "count-words", "js"));
    const problems = await screen.findByTestId("export-problems");
    expect(problems.textContent).toContain("Fix these problems to export as LangGraph.js");
    expect(problems.textContent).toContain("needs the same function in JavaScript");
    expect(screen.getByTestId("export-zip")).toHaveProperty("disabled", true);
  });

  it("downloads the LangGraph.js project when it has no problems", async () => {
    mocked.compile.mockImplementation(async (_spec: FlowSpec, _flow: string, target: string) =>
      target === "js" ? { ...js, issues: [] } : python,
    );
    mocked.exportZip.mockResolvedValue(new Blob(["zip"]));
    show();
    await screen.findByText("Export as Python");
    const tab = screen.getByRole("tab", { name: "LangGraph.js (TypeScript)" });
    fireEvent.mouseDown(tab);
    fireEvent.click(tab);
    await screen.findByText("Export as LangGraph.js");
    expect((await screen.findByTestId("export-requirements")).textContent).toContain("package.json");
    await waitFor(() => expect(screen.getByTestId("export-zip")).toHaveProperty("disabled", false));
    fireEvent.click(screen.getByTestId("export-zip"));
    await waitFor(() => expect(mocked.exportZip).toHaveBeenCalledWith(spec, "count-words", "js"));
    expect(screen.getByRole("button", { name: /count_words\.ts/ })).toBeTruthy();
  });
});

describe("withTarget", () => {
  it("adds target=js to a query and leaves Python out", () => {
    expect(withTarget("", "python")).toBe("");
    expect(withTarget("", "js")).toBe("?target=js");
    expect(withTarget("?flow_id=a", "js")).toBe("?flow_id=a&target=js");
  });
});
