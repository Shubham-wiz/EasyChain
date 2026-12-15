import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../../lib/api";
import type { AuthStatus, FlowSpec, OptimisationDetail, OptimisationSummary, OptimiseScore, Role } from "../../lib/types";
import { useAuth } from "../../state/auth";
import { useFlow } from "../../state/flow";
import { useUi } from "../../state/ui";
import { TooltipProvider } from "../ui";
import { Optimise } from "./Optimise";

vi.mock("../../lib/api", async (original) => ({
  ...(await original<typeof import("../../lib/api")>()),
  api: {
    optimisations: vi.fn(),
    optimisation: vi.fn(),
    startOptimisation: vi.fn(),
    cancelOptimisation: vi.fn(),
    applySuggestion: vi.fn(),
    copilotSettings: vi.fn(),
    saveFlow: vi.fn(),
  },
}));

type Fn = ReturnType<typeof vi.fn>;
const mocked = api as unknown as Record<"optimisations" | "optimisation" | "startOptimisation" | "cancelOptimisation" | "applySuggestion" | "copilotSettings" | "saveFlow", Fn>;

const spec: FlowSpec = {
  version: 1,
  name: "Refunds",
  description: "",
  data: [],
  steps: [
    { id: "input", type: "input", name: "Input", description: "", settings: { mode: "form", fields: [{ name: "question" }] } },
    { id: "ask", type: "instructions", name: "Ask", description: "", settings: { system: "You answer questions about refunds.", user: "{question}" } },
    { id: "answer_it", type: "ai_model", name: "Answer", description: "", settings: { save_as: "answer" } },
    { id: "output", type: "output", name: "Output", description: "", settings: { fields: ["answer"] } },
  ],
  connections: [],
  canvas: { steps: {}, notes: [] },
};

const score = (extra: Partial<OptimiseScore> = {}): OptimiseScore => ({
  held_out: 0,
  all: 0.2,
  held_out_passed: 0,
  held_out_total: 3,
  passed: 1,
  total: 5,
  cost: 0.0012,
  seconds: 2,
  ...extra,
});

const summary = (extra: Partial<OptimisationSummary> = {}): OptimisationSummary => ({
  id: "o1",
  flow_id: "refunds",
  step: "answer_it",
  target: { step: "ask", asked: "answer_it", type: "instructions", name: "Ask" },
  version_id: "v1",
  status: "done",
  phase: "done",
  settings: { candidates: 2, repeat: 1, hold_out: 0.5, model: "openai:gpt-4.1", stand_in: false },
  progress: { done: 15, total: 15 },
  by: "Olive",
  created_at: Date.now() / 1000,
  finished_at: Date.now() / 1000,
  error: null,
  applied: null,
  headline: { baseline: score(), best: 2, top: { number: 2, score: score({ held_out: 1, held_out_passed: 3, all: 1, passed: 5 }), verdict: "better" }, candidates: 2 },
  ...extra,
});

const NEW_USER = "{question}\n\nRefunds take 5 to 7 days.";

const detail = (extra: Partial<OptimisationSummary> = {}): OptimisationDetail => ({
  ...summary(extra),
  results: {
    target: { step: "ask", asked: "answer_it", type: "instructions", name: "Ask" },
    original: { fields: { system: "You answer questions about refunds.", user: "{question}", examples: [] }, text: "Role and rules:\nYou answer questions about refunds.\n\nMessage:\n{question}" },
    baseline: { cases: [], score: score(), test_run_id: "t1" },
    split: { shown: ["Refund 2", "Refund 3"], held_out: ["Refund 1", "Refund 4", "Greets"] },
    notes: [],
    left_out: ["Suggestion 3 was left out: it leaves out {question}, which the step uses."],
    model: "openai:gpt-4.1",
    canned: false,
    best: 2,
    candidates: [
      {
        number: 2,
        rank: 1,
        summary: "Says how long refunds take.",
        fields: { system: "You answer questions about refunds.", user: NEW_USER, examples: [] },
        text: "",
        diff: [
          { kind: "same", before: "Message:", after: "Message:" },
          { kind: "added", before: null, after: "Refunds take 5 to 7 days." },
        ],
        status: "done",
        score: score({ held_out: 1, held_out_passed: 3, all: 1, passed: 5 }),
        verdict: "better",
        comparison: {
          cases: [
            { name: "Refund 1", change: "better", before: 0, after: 1, held_out: true },
            { name: "Refund 2", change: "better", before: 0, after: 1, held_out: false },
          ],
          better: 2,
          worse: 0,
          same: 0,
        },
      },
      {
        number: 1,
        rank: 2,
        summary: "A firmer role.",
        fields: { system: "Be brief.", user: "{question}", examples: [] },
        text: "",
        diff: [{ kind: "changed", before: "You answer questions about refunds.", after: "Be brief." }],
        status: "done",
        score: score(),
        verdict: "same",
      },
    ],
  },
});

const roles: AuthStatus["roles"] = (["viewer", "runner", "editor", "owner"] as Role[]).map((id) => ({ id, label: id }));

function signedInAs(role: Role) {
  useAuth.setState({
    status: { mode: "on", signed_in: true, setup_needed: false, roles, me: { id: "u1", email: `${role}@example.com`, name: "", role, role_label: role, via: "session", workspace: "default" } },
  });
}

function show(props: Partial<Parameters<typeof Optimise>[0]> = {}) {
  return render(
    <TooltipProvider>
      <Optimise flowId="refunds" disabled={false} variables={{}} cases={5} standIn={false} {...props} />
    </TooltipProvider>,
  );
}

beforeEach(() => {
  useFlow.getState().load("refunds", structuredClone(spec));
  mocked.copilotSettings.mockResolvedValue({ model: null, using: "openai:gpt-4.1" });
  mocked.saveFlow.mockResolvedValue({});
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useAuth.setState({ status: null, error: null });
  useFlow.getState().setReadOnly(false);
});

describe("improving instructions", () => {
  it("says what an optimisation will run and starts one for the chosen step", async () => {
    mocked.optimisations.mockResolvedValueOnce([]).mockResolvedValue([summary({ status: "running", phase: "baseline", headline: null, progress: { done: 2, total: 15 } })]);
    mocked.startOptimisation.mockResolvedValue({ id: "o1", status: "queued", version_id: "v1" });
    mocked.cancelOptimisation.mockResolvedValue({ status: "cancelling" });
    mocked.optimisation.mockResolvedValue({ ...detail({ status: "running", phase: "baseline", progress: { done: 2, total: 15 } }), results: {} });
    show();
    expect(await screen.findByText("No suggestions yet.")).toBeTruthy();
    expect(screen.getByTestId("optimise-cost").textContent).toBe("5 cases × (3 suggestions + the current text) = 20 case runs. Suggestions by openai:gpt-4.1.");
    fireEvent.change(screen.getByLabelText("Step to improve"), { target: { value: "answer_it" } });
    fireEvent.change(screen.getByLabelText("How many suggestions"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "Suggest better instructions" }));
    await waitFor(() =>
      expect(mocked.startOptimisation).toHaveBeenCalledWith("refunds", { step: "answer_it", candidates: 2, repeat: 1, hold_out: 0.5, variables: {} }),
    );
    expect(await screen.findByText("Scoring the current text · 2/15 case runs")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(mocked.cancelOptimisation).toHaveBeenCalledWith("o1"));
  });

  it("ranks the suggestions, compares one side by side, and applies it as an edit that can be undone", async () => {
    mocked.optimisations.mockResolvedValue([summary()]);
    mocked.optimisation.mockResolvedValue(detail());
    mocked.applySuggestion.mockResolvedValue({ applied: 2, step: "ask", fields: { system: "You answer questions about refunds.", user: NEW_USER, examples: [] }, version_id: "v2" });
    show();
    expect(await screen.findByText("Found a better text")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { expanded: false }));
    const list = await screen.findByRole("list", { name: "Suggestions" });
    const items = within(list).getAllByRole("listitem");
    expect(items.map((i) => within(i).getAllByText(/^Suggestion \d$/)[0].textContent)).toEqual(["Suggestion 2", "Suggestion 1"]);
    expect(within(items[0]).getByText("Best")).toBeTruthy();
    expect(within(items[0]).getByText("held out 3/3 · all 5/5 · $0.0012 · 2.0 s")).toBeTruthy();
    expect(screen.getByText("2 cases shown to the model, 3 held out to score the suggestions fairly. Suggestions by openai:gpt-4.1.")).toBeTruthy();
    expect(screen.getByText("Suggestion 3 was left out: it leaves out {question}, which the step uses.")).toBeTruthy();

    fireEvent.click(within(items[0]).getByRole("button", { name: "Compare" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Refunds take 5 to 7 days.")).toBeTruthy();
    expect(within(dialog).getByText("Held out")).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Apply suggestion 2" }));
    await waitFor(() => expect(mocked.applySuggestion).toHaveBeenCalledWith("o1", 2));
    await waitFor(() => expect(useFlow.getState().spec?.steps[1].settings.user).toBe(NEW_USER));
    expect(await screen.findByText("Applied suggestion 2 to “Ask”. Undo puts the old text back.")).toBeTruthy();
    expect(useFlow.getState().saveState).toBe("unsaved");
    useFlow.temporal.getState().undo();
    expect(useFlow.getState().spec?.steps[1].settings.user).toBe("{question}");
  });

  it("saves edits on the canvas before applying, and says when the text changed", async () => {
    mocked.optimisations.mockResolvedValue([summary()]);
    mocked.optimisation.mockResolvedValue(detail());
    const { ApiError } = await vi.importActual<typeof import("../../lib/api")>("../../lib/api");
    mocked.applySuggestion.mockRejectedValue(new ApiError(409, "The instructions of “Ask” changed since this optimisation started."));
    useFlow.getState().apply((s) => ({ ...s, name: "Refunds 2" }));
    show();
    fireEvent.click(await screen.findByRole("button", { expanded: false }));
    const list = await screen.findByRole("list", { name: "Suggestions" });
    fireEvent.click(within(list).getAllByRole("button", { name: "Apply suggestion 1" })[0]);
    await waitFor(() => expect(mocked.saveFlow).toHaveBeenCalled());
    expect(await screen.findByText("The instructions of “Ask” changed since this optimisation started.")).toBeTruthy();
    expect(useFlow.getState().spec?.steps[1].settings.system).toBe("You answer questions about refunds.");
  });

  it("lets Viewers see the results but not start or apply", async () => {
    signedInAs("viewer");
    mocked.optimisations.mockResolvedValue([summary()]);
    mocked.optimisation.mockResolvedValue(detail());
    show();
    fireEvent.click(await screen.findByRole("button", { expanded: false }));
    expect(await screen.findByRole("list", { name: "Suggestions" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Suggest better instructions" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Apply suggestion/ })).toBeNull();
  });

  it("opens on the step the Inspector asked for, and says the stand-in writes offline suggestions", async () => {
    mocked.optimisations.mockResolvedValue([]);
    useUi.getState().improveInstructions("answer_it");
    expect(useUi.getState().rightTab).toBe("tests");
    show({ standIn: true, cases: 0 });
    expect(await screen.findByText("Add cases and save the Test Set first: the suggestions are scored on them.")).toBeTruthy();
    cleanup();
    show({ standIn: true });
    expect((await screen.findByLabelText<HTMLSelectElement>("Step to improve")).value).toBe("answer_it");
    expect(screen.getByTestId("optimise-cost").textContent).toContain("Suggestions by the stand-in (example rewrites; the cases run with the stand-in AI).");
  });
});
