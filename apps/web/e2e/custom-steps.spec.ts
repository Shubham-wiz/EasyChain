// Custom steps (Phase 6.2, docs/custom-steps.md): a step made, tested and published in one
// workspace is shared with the server, reviewed and installed in another workspace, added from
// the Step library like a built-in step, and run.

import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { connect, dragFromLibrary, expectNoProblems, inspect, setField, step } from "./helpers";

/** Serious or critical WCAG 2.2 AA problems on the page (as e2e/quality.spec.ts checks). */
async function axe(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]).analyze();
  return results.violations.filter((v) => v.impact === "serious" || v.impact === "critical").map((v) => `${v.id}: ${v.help}`);
}

test("make a custom step, share it, install it in another workspace and run it there", async ({ page }) => {
  test.setTimeout(240_000);
  const stamp = Date.now().toString(36);
  const id = `count-${stamp}`;
  const team = `Readers ${stamp}`;
  const made = await page.request.post("/api/workspaces", { data: { name: team } });
  expect(made.status()).toBe(201);

  // Workspace A (the default): make the step from the working example, test it, publish it.
  await page.goto("/");
  await page.getByTestId("custom-steps-link").click();
  await expect(page.getByRole("heading", { name: "Custom steps", exact: true }).first()).toBeVisible();
  await page.getByTestId("new-custom-step").click();
  await page.getByLabel("Id", { exact: true }).fill(id);
  await page.getByLabel("Name", { exact: true }).fill("Count words");
  await page.getByTestId("create-custom-step").click();
  const editor = page.getByTestId("custom-step-editor");
  await expect(editor).toContainText("Count words");
  await expect(editor.getByTestId("custom-step-form-preview")).toContainText("Text to count");
  await editor.getByTestId("custom-step-file-step.py").click();
  await expect(editor.getByLabel("Contents of step.py", { exact: true })).toHaveValue(/def run\(data, settings\)/);
  await editor.getByTestId("test-custom-step").click();
  await expect(editor.getByRole("status").first()).toContainText("2/2 passed.", { timeout: 90_000 });
  await editor.getByTestId("publish-custom-step").click();
  await expect(editor.getByRole("status").first()).toContainText("Published 0.1.0 (2/2 tests passed)", { timeout: 90_000 });
  const version = editor.getByTestId("custom-step-version-0.1.0");
  await expect(version).toContainText("Installed here");
  await version.getByTestId("share-0.1.0").click();
  await expect(version).toContainText("Shared with every workspace");
  expect(await axe(page)).toEqual([]);

  // Workspace B: review the shared step's code and what it reads and sets, then install it.
  await page.goto("/");
  await page.getByTestId("workspace-switcher").click();
  await page.getByRole("list", { name: "Your workspaces" }).getByRole("button", { name: new RegExp(team) }).click();
  await expect(page.getByTestId("workspace-switcher")).toContainText(team);
  await page.getByTestId("custom-steps-link").click();
  await page.getByTestId(`review-${id}-0.1.0`).click();
  const review = page.getByTestId("custom-step-review");
  await expect(review).toContainText("from Default workspace");
  await expect(review).toContainText("2/2 tests passed");
  await expect(review.getByLabel("Contents of step.py", { exact: true })).toContainText("def run(data, settings)");
  await expect(review).toContainText("{source}");
  await expect(review).toContainText("No network");
  await review.getByTestId("install-custom-step").click();
  await expect(review).toContainText("Installed. It is in the Step library now.");
  await expect(page.getByTestId("custom-steps-installed")).toContainText(id);
  expect(await axe(page)).toEqual([]);

  // A new flow in B: the step is in the Step library with its form, like a built-in step.
  await page.goto("/");
  await page.getByTestId("new-flow").click();
  await expect(step(page, "input")).toBeVisible();
  await inspect(page, "input");
  await setField(page, "Field name", "answer");
  await dragFromLibrary(page, `custom:${id}@0.1.0`, 300, 160);
  await expect(step(page, "count_words")).toBeVisible();
  await expect(page.getByTestId("custom-step-version")).toContainText("0.1.0");
  await expect(page.getByLabel("Save the count as", { exact: true })).toHaveValue("word_count");
  await connect(page, "input", "count_words");
  await connect(page, "count_words", "output");
  await inspect(page, "output");
  await page.getByRole("checkbox", { name: "word_count" }).check();
  await expectNoProblems(page);
  await expect(page.getByTestId("save-state")).toHaveText("Saved", { timeout: 10_000 });

  // Run it: the package's code counts the words (in the sandbox, like a Code step).
  await page.getByTestId("open-run").click();
  await page.getByLabel("answer", { exact: true }).fill("one two three four");
  await page.getByTestId("run-submit").click();
  await expect(page.getByTestId("run-output")).toContainText(/word_count[\s\S]*4/, { timeout: 60_000 });
  await expect(step(page, "count_words")).toHaveAttribute("data-status", "done");

  // The flow pins the version it was built with.
  const flows = await page.request.get("/api/flows", { headers: { "X-EasyChain-Workspace": (await made.json()).id } });
  const flow = (await flows.json())[0];
  const saved = await page.request.get(`/api/flows/${flow.id}`, { headers: { "X-EasyChain-Workspace": (await made.json()).id } });
  const counted = (await saved.json()).spec.steps.find((s: { id: string }) => s.id === "count_words");
  expect(counted.settings).toMatchObject({ package: id, version: "0.1.0" });
});
