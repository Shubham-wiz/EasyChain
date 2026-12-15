import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError } from "../lib/api";
import type { ImportPreview } from "../lib/types";
import { ImportFlowDialog } from "./dialogs/ImportFlowDialog";
import { TooltipProvider } from "./ui";

vi.mock("../lib/api", async (original) => ({
  ...(await original<typeof import("../lib/api")>()),
  api: { previewImport: vi.fn(), importFlow: vi.fn() },
}));

const mocked = api as unknown as Record<"previewImport" | "importFlow", ReturnType<typeof vi.fn>>;

const preview: ImportPreview = {
  format: "langflow",
  format_label: "Langflow export (JSON)",
  name: "Basic Prompting",
  spec: { version: 1, name: "Basic Prompting", steps: [], connections: [], canvas: { steps: {}, notes: [] } } as unknown as ImportPreview["spec"],
  notes: ["“Calculator” (CalculatorComponent) has no Easy Chain step, so it was left out."],
  steps: 4,
  step_types: { input: 1, instructions: 1, ai_model: 1, output: 1 },
  problems: [{ level: "error", message: "Pick the Knowledge Base to search.", step: "search" }],
};

function renderDialog(onImported = vi.fn(), onOpenChange = vi.fn()) {
  render(
    <TooltipProvider>
      <ImportFlowDialog open onOpenChange={onOpenChange} onImported={onImported} />
    </TooltipProvider>,
  );
  return { onImported, onOpenChange };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Import a flow", () => {
  it("reads pasted text, shows what it becomes and what didn't map, then imports it renamed", async () => {
    mocked.previewImport.mockResolvedValue(preview);
    mocked.importFlow.mockResolvedValue({ ...preview, id: "my-prompting" });
    const { onImported, onOpenChange } = renderDialog();
    const read = screen.getByTestId("import-flow-read");
    expect(read).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Flow to import"), { target: { value: '{"data": {"nodes": []}}' } });
    fireEvent.click(read);
    await screen.findByTestId("import-preview");
    expect(mocked.previewImport).toHaveBeenCalledWith({ text: '{"data": {"nodes": []}}', filename: undefined });
    expect(screen.getByText("Langflow export (JSON)")).toBeInTheDocument();
    expect(screen.getByText(/4 steps: 1 instructions, 1 ai model/)).toBeInTheDocument();
    expect(screen.getByText("What didn't map (1)")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Import notes" })).toHaveTextContent("Calculator");
    expect(screen.getByTestId("import-problems")).toHaveTextContent("1 thing to fix in the editor before it runs: Pick the Knowledge Base");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "My prompting" } });
    fireEvent.click(screen.getByTestId("import-flow-confirm"));
    await waitFor(() => expect(onImported).toHaveBeenCalledWith("my-prompting"));
    expect(mocked.importFlow).toHaveBeenCalledWith({ text: '{"data": {"nodes": []}}', filename: undefined, name: "My prompting" });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("reads a chosen file straight away, with its name", async () => {
    mocked.previewImport.mockResolvedValue({ ...preview, notes: [], problems: [], format: "langgraph", format_label: "LangGraph Python code" });
    renderDialog();
    const file = new File(["from langgraph.graph import StateGraph\n"], "graph.py", { type: "text/x-python" });
    // jsdom's File has no text(); browsers do.
    Object.defineProperty(file, "text", { value: async () => "from langgraph.graph import StateGraph\n" });
    fireEvent.change(screen.getByLabelText("File to import"), { target: { files: [file] } });
    await screen.findByTestId("import-all-mapped");
    expect(mocked.previewImport).toHaveBeenCalledWith({ text: "from langgraph.graph import StateGraph\n", filename: "graph.py" });
    expect(screen.getByTestId("import-file-name")).toHaveTextContent("graph.py");
  });

  it("says what went wrong in plain words", async () => {
    mocked.previewImport.mockRejectedValue(new ApiError(422, "This JSON isn't a Langflow or Flowise export."));
    renderDialog();
    fireEvent.change(screen.getByLabelText("Flow to import"), { target: { value: "{}" } });
    fireEvent.click(screen.getByTestId("import-flow-read"));
    expect(await screen.findByRole("alert")).toHaveTextContent("isn't a Langflow or Flowise export");
    expect(screen.queryByTestId("import-preview")).toBeNull();
  });
});
