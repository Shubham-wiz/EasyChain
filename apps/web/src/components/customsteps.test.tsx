import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, ApiError } from "../lib/api";
import { carryValues, createStep, customWrites, getSetting, renameVariable, setSetting } from "../lib/spec";
import type { CustomStepDetail, CustomStepReview, FlowSpec, FormDiff, RegistryPackage, StepTypeInfo } from "../lib/types";
import { entryKey, findStepInfo, infoForStep, inPalette, useCatalog } from "../state/catalog";
import { useFlow } from "../state/flow";
import { stepSummary } from "./canvas/stepMeta";
import { CustomSteps } from "./CustomSteps";
import { CustomStepVersion, newerThan } from "./inspector/CustomStepVersion";
import { isVisible } from "./inspector/fields";
import { TooltipProvider } from "./ui";

vi.mock("../lib/api", async (original) => ({
  ...(await original<typeof import("../lib/api")>()),
  api: {
    catalog: vi.fn(async () => ({ categories: [], steps: [], providers: [], embedding_models: [] })),
    inbox: vi.fn(async () => []),
    customSteps: vi.fn(),
    customStepRegistry: vi.fn(),
    customStep: vi.fn(),
    createCustomStep: vi.fn(),
    saveCustomStep: vi.fn(),
    testCustomStep: vi.fn(),
    publishCustomStep: vi.fn(),
    shareCustomStep: vi.fn(),
    customStepVersion: vi.fn(),
    installCustomStep: vi.fn(),
    customStepDiff: vi.fn(),
    previewCustomStepFile: vi.fn(),
    importCustomStepFile: vi.fn(),
  },
}));

const mocked = api as unknown as Record<string, ReturnType<typeof vi.fn>>;

const base: StepTypeInfo = {
  type: "custom",
  label: "Custom step",
  technical: "",
  category: "actions",
  icon: "puzzle",
  summary: "",
  beginner: true,
  default_name: "Custom step",
  defaults: { package: "", version: "", values: {} },
  form: [],
  docs: "",
  in_palette: false,
};

function entry(version: string, newest: boolean, extra: Partial<StepTypeInfo> = {}): StepTypeInfo {
  return {
    ...base,
    key: `custom:word-count@${version}`,
    package: "word-count",
    version,
    label: "Word count",
    default_name: "Word count",
    in_palette: newest,
    defaults: { package: "word-count", version, values: { source: "answer", save_as: "word_count" } },
    form: [
      { key: "values.source", label: "Text to count", kind: "field" },
      { key: "values.save_as", label: "Save as", kind: "field_name" },
    ],
    ...extra,
  };
}

const steps = [base, entry("0.1.0", false), entry("0.2.0", true, { defaults: { package: "word-count", version: "0.2.0", values: { source: "answer", times: 2 } } })];

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("custom steps in the catalog", () => {
  it("finds a step's own entry by its package and version", () => {
    expect(entryKey(steps[1])).toBe("custom:word-count@0.1.0");
    expect(entryKey(base)).toBe("custom");
    expect(steps.filter(inPalette).map(entryKey)).toEqual(["custom:word-count@0.2.0"]);
    expect(findStepInfo(steps, "custom:word-count@0.1.0")).toBe(steps[1]);
    expect(findStepInfo(steps, "custom")).toBe(base);
    expect(infoForStep(steps, { type: "custom", settings: { package: "word-count", version: "0.1.0" } })).toBe(steps[1]);
    // Not installed here: the generic entry, so the step still shows.
    expect(infoForStep(steps, { type: "custom", settings: { package: "other", version: "1.0.0" } })).toBe(base);
    expect(infoForStep(steps, undefined)).toBeUndefined();
  });

  it("reads and writes a custom step's values as dotted settings", () => {
    const spec = {
      name: "f",
      steps: [{ id: "count", type: "custom", name: "Count", description: "", settings: { package: "word-count", version: "0.1.0", values: { source: "answer" } } }],
      connections: [],
      canvas: { steps: {}, notes: [] },
    } as unknown as FlowSpec;
    expect(getSetting(spec.steps[0].settings, "values.source")).toBe("answer");
    expect(getSetting(spec.steps[0].settings, "version")).toBe("0.1.0");
    expect(getSetting(undefined, "values.x")).toBeUndefined();
    const next = setSetting(spec, "count", "values.save_as", "n");
    expect(next.steps[0].settings.values).toEqual({ source: "answer", save_as: "n" });
    expect(setSetting(spec, "count", "version", "0.2.0").steps[0].settings.version).toBe("0.2.0");
    const renamed = renameVariable(spec, "count", "values.source", "answer", "reply");
    expect(renamed.steps[0].settings.values).toEqual({ source: "reply" });
    expect(isVisible({ key: "values.n", label: "N", kind: "number", show_if: { "values.mode": "x" } }, { values: { mode: "x" } })).toBe(true);
    expect(isVisible({ key: "values.n", label: "N", kind: "number", show_if: { "values.mode": "x" } }, { values: { mode: "y" } })).toBe(false);
    expect(carryValues({ source: "text", gone: 1 }, { source: "answer", times: 2 })).toEqual({ source: "text", times: 2 });
    expect(stepSummary(spec.steps[0])).toBe("word-count 0.1.0 · answer");
  });

  it("names a new step so its id isn't a field it writes", () => {
    const info = entry("0.1.0", true, { writes: ["{save_as}", "total"] });
    expect(customWrites(info)).toEqual(["word_count", "total"]);
    const spec = { name: "f", steps: [], connections: [], data: [], canvas: { steps: {}, notes: [] } } as unknown as FlowSpec;
    const step = createStep(info, spec);
    expect(step.id).toBe("word_count_2");
    expect(step.settings).toEqual({ package: "word-count", version: "0.1.0", values: { source: "answer", save_as: "word_count" } });
  });

  it("compares versions by number", () => {
    expect(newerThan("0.10.0", "0.9.0")).toBe(true);
    expect(newerThan("1.0.0", "1.0.0")).toBe(false);
    expect(newerThan("0.1.0", "0.2.0")).toBe(false);
  });
});

describe("updating a step to a newer version", () => {
  const spec = {
    name: "f",
    steps: [{ id: "count", type: "custom", name: "Count", description: "", settings: { package: "word-count", version: "0.1.0", values: { source: "reply", save_as: "n" } } }],
    connections: [],
    canvas: { steps: {}, notes: [] },
  } as unknown as FlowSpec;
  beforeEach(() => {
    useCatalog.setState({ catalog: { categories: [], steps, providers: [], embedding_models: [] } as never });
    useFlow.getState().load("f", spec);
  });

  it("shows what changes, and changes nothing until you say so", async () => {
    const diff: FormDiff = {
      from: "0.1.0",
      to: "0.2.0",
      added: [{ key: "times", label: "Times", kind: "number", default: 2 }],
      removed: [{ key: "save_as", label: "Save as", kind: "field_name", default: "word_count" }],
      changed: [],
      reads: { before: ["{source}"], after: ["{source}"] },
      writes: { before: ["{save_as}"], after: ["word_count"] },
      code_changed: true,
      code_js_changed: false,
      network: { before: false, after: false },
      requirements: { before: [], after: [] },
    };
    mocked.customStepDiff.mockResolvedValue(diff);
    render(<CustomStepVersion stepId="count" />);
    expect(screen.getByText(/Version 0.2.0 is installed/)).toBeTruthy();
    fireEvent.click(screen.getByTestId("custom-step-review-update"));
    const shown = await screen.findByTestId("custom-step-diff");
    expect(mocked.customStepDiff).toHaveBeenCalledWith("word-count", "0.1.0", "0.2.0");
    expect(shown.textContent).toContain("New setting “Times” (starts as 2)");
    expect(shown.textContent).toContain("“Save as” is gone");
    expect(shown.textContent).toContain("Sets word_count (was {save_as})");
    expect(shown.textContent).toContain("Its Python code changed");
    expect(useFlow.getState().spec?.steps[0].settings.version).toBe("0.1.0");
    fireEvent.click(screen.getByTestId("custom-step-update"));
    const step = useFlow.getState().spec!.steps[0];
    expect(step.settings.version).toBe("0.2.0");
    expect(step.settings.values).toEqual({ source: "reply", times: 2 });
  });

  it("says when the step's version isn't installed here", () => {
    useFlow.getState().load("f", { ...spec, steps: [{ ...spec.steps[0], settings: { package: "word-count", version: "0.0.9", values: {} } }] });
    render(<CustomStepVersion stepId="count" />);
    expect(screen.getByText("Not installed here")).toBeTruthy();
  });
});

const detail: CustomStepDetail = {
  id: "word-count",
  name: "Word count",
  package: { manifest: { id: "word-count", name: "Word count", version: "0.1.0" }, code: "", code_js: "", tests: [] },
  files: { "step.yaml": "id: word-count\nname: Word count\nversion: 0.1.0\n", "step.py": "def run(data, settings):\n    return {}\n", "tests.yaml": "cases: []\n" },
  problems: [],
  form: [{ key: "values.source", label: "Text to count", kind: "text" }],
  defaults: { values: { source: "answer" } },
  versions: [],
  installed: [],
  flows: [],
};

function page(id: string | null) {
  return render(
    <TooltipProvider>
      <CustomSteps id={id} />
    </TooltipProvider>,
  );
}

describe("the Custom steps page", () => {
  beforeEach(() => {
    mocked.customSteps.mockResolvedValue({ workspace: "default", packages: [{ id: "word-count", name: "Word count", description: "", icon: "puzzle", draft_version: "0.1.0", updated_at: 0, updated_by: null, versions: [] }], installed: [] });
    mocked.customStepRegistry.mockResolvedValue([]);
    mocked.customStep.mockResolvedValue(detail);
  });

  it("makes a step from the working example", async () => {
    mocked.createCustomStep.mockResolvedValue({ id: "page-tools", package: detail.package, files: detail.files });
    page(null);
    fireEvent.click(await screen.findByTestId("new-custom-step"));
    fireEvent.change(screen.getByLabelText("Id"), { target: { value: "Page Tools" } });
    expect((screen.getByLabelText("Id") as HTMLInputElement).value).toBe("page-tools");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Page tools" } });
    fireEvent.click(screen.getByTestId("create-custom-step"));
    await waitFor(() => expect(mocked.createCustomStep).toHaveBeenCalledWith("page-tools", "Page tools"));
    await waitFor(() => expect(window.location.hash).toBe("#/steps/page-tools"));
  });

  it("edits, tests and publishes a step, and shows why publishing was refused", async () => {
    mocked.saveCustomStep.mockResolvedValue({ ...detail, saved: true });
    mocked.testCustomStep.mockResolvedValue({
      results: [
        { name: "Counts", passed: true, failures: [], skipped: [], output: null, checks: [], metrics: { seconds: 0, tokens: 0, cost: null, tools: [] } },
        { name: "Wrong", passed: false, failures: ["output.word_count: expected 9, got 1"], skipped: [], output: null, checks: [], metrics: { seconds: 0, tokens: 0, cost: null, tools: [] } },
      ],
      passed: 1,
      total: 2,
      target: "python",
    });
    mocked.publishCustomStep.mockRejectedValueOnce(
      new ApiError(422, "1 of 2 test case(s) failed, so this version wasn't published.", [], undefined, {
        results: [{ name: "Wrong", passed: false, failures: ["output.word_count: expected 9, got 1"], skipped: [], output: null, checks: [], metrics: {} }],
      }),
    );
    mocked.publishCustomStep.mockResolvedValueOnce({ id: "word-count", version: "0.1.0", tests: { passed: 2, total: 2 }, next_version: "0.1.1" });
    page("word-count");
    const code = await screen.findByTestId("custom-step-file-step.py");
    fireEvent.click(code);
    fireEvent.change(screen.getByLabelText("Contents of step.py"), { target: { value: "def run(data, settings):\n    return {'n': 1}\n" } });
    fireEvent.click(screen.getByTestId("save-custom-step"));
    await waitFor(() => expect(mocked.saveCustomStep).toHaveBeenCalled());
    expect(mocked.saveCustomStep.mock.calls[0][1]["step.py"]).toContain("'n': 1");
    // Its form, as people will see it.
    expect(screen.getByTestId("custom-step-form-preview").textContent).toContain("Text to count");
    fireEvent.click(screen.getByTestId("test-custom-step"));
    expect(await screen.findByText("1/2 passed.")).toBeTruthy();
    expect(screen.getByText("output.word_count: expected 9, got 1")).toBeTruthy();
    fireEvent.click(screen.getByTestId("publish-custom-step"));
    expect(await screen.findByText(/wasn't published/)).toBeTruthy();
    fireEvent.click(screen.getByTestId("publish-custom-step"));
    expect(await screen.findByText(/Published 0.1.0 \(2\/2 tests passed\)/)).toBeTruthy();
    // Without JavaScript, it can be added.
    fireEvent.click(screen.getByText(/Add JavaScript/));
    expect((screen.getByLabelText("Contents of step.js") as HTMLTextAreaElement).value).toContain("function run(data, settings)");
  });

  it("reviews a shared step's code before installing it", async () => {
    const shared: RegistryPackage = {
      id: "page-tools",
      name: "Page tools",
      description: "Cleans pages.",
      icon: "wand",
      category: "actions",
      author: "",
      reads: ["page"],
      writes: ["clean"],
      network: true,
      side_effect: false,
      requirements: [],
      has_js: false,
      workspace: "team-a",
      workspace_name: "Team A",
      mine: false,
      versions: [{ package_id: "page-tools", version: "1.0.0", workspace_id: "team-a", checksum: "x", source: "published", tests: { passed: 3, total: 3 }, published_by: "Ann", published_at: 0, shared: true, shared_by: "Ann", shared_at: 0, installed: false }],
    };
    const review: CustomStepReview = {
      id: "page-tools",
      name: "Page tools",
      version: "1.0.0",
      description: "Cleans pages.",
      icon: "wand",
      category: "actions",
      author: "",
      reads: ["page"],
      writes: ["clean"],
      network: true,
      side_effect: false,
      requirements: ["beautifulsoup4==4.12.3"],
      has_js: false,
      checksum: "x",
      package: { manifest: { id: "page-tools", name: "Page tools", version: "1.0.0" }, code: "", code_js: "", tests: [] },
      files: { "step.yaml": "id: page-tools\n", "step.py": "def run(data, settings):\n    return {'clean': data['page']}\n" },
      problems: [],
      installed: false,
      flows: [],
      registry: { workspace: "team-a", workspace_name: "Team A", mine: false, shared: true, source: "published", tests: { passed: 3, total: 3 }, published_by: "Ann", published_at: 0 },
    };
    mocked.customStepRegistry.mockResolvedValue([shared]);
    mocked.customStepVersion.mockResolvedValue(review);
    mocked.installCustomStep.mockResolvedValue({ installed: true, added: true });
    page(null);
    fireEvent.click(await screen.findByTestId("review-page-tools-1.0.0"));
    const panel = await screen.findByTestId("custom-step-review");
    expect(panel.textContent).toContain("from Team A");
    expect(panel.textContent).toContain("Uses the network");
    expect(panel.textContent).toContain("beautifulsoup4==4.12.3");
    expect(panel.textContent).toContain("export as Python only");
    expect(screen.getByLabelText("Contents of step.py").textContent).toContain("data['page']");
    fireEvent.click(screen.getByTestId("install-custom-step"));
    expect(await screen.findByText(/Installed. It is in the Step library now./)).toBeTruthy();
    expect(mocked.installCustomStep).toHaveBeenCalledWith("page-tools", "1.0.0");
  });

  it("previews a file before importing it, and refuses one owned elsewhere", async () => {
    mocked.previewCustomStepFile.mockResolvedValue({
      id: "page-tools",
      name: "Page tools",
      version: "1.0.0",
      description: "",
      icon: "wand",
      category: "actions",
      author: "",
      reads: [],
      writes: ["clean"],
      network: false,
      side_effect: false,
      requirements: [],
      has_js: true,
      checksum: "x",
      package: { manifest: { id: "page-tools", name: "Page tools", version: "1.0.0" }, code: "", code_js: "", tests: [] },
      files: { "step.py": "def run(data, settings):\n    return {}\n" },
      problems: [],
      outcome: "owned_elsewhere",
      message: "This custom step belongs to another workspace on this server.",
      can_import: false,
    });
    page(null);
    const input = (await screen.findByTestId("custom-step-file")) as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File(["zip"], "page-tools-1.0.0.easystep")] } });
    expect(await screen.findByText(/belongs to another workspace/)).toBeTruthy();
    expect(screen.queryByText("Import and install")).toBeNull();
  });
});
