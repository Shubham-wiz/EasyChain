import { expect, test } from "@playwright/test";
import { FAKE_URL, inspect, step } from "./helpers";

// Improving instructions from the Test Set (Phase 6.5): ask for suggestions, see them ranked by
// their Test Run score with a diff, apply one (an edit that can be undone), and find the entry
// in the audit log. The flow's AI Model and the model writing suggestions both call the fake
// OpenAI-compatible server; only the request for suggestions is scripted.
const REFUNDS = {
  name: "Refund answers",
  steps: [
    { id: "input", type: "input", settings: { fields: [{ name: "question" }] } },
    { id: "ask", type: "instructions", name: "Ask", settings: { system: "You answer questions about refunds.", user: "{question}" } },
    { id: "answer_it", type: "ai_model", name: "Answer", settings: { save_as: "answer" } },
    { id: "output", type: "output", settings: { fields: ["answer"] } },
  ],
  connections: [
    { from: "input", to: "ask" },
    { from: "ask", to: "answer_it" },
    { from: "answer_it", to: "output" },
  ],
};
const QUESTIONS = ["How long do refunds take?", "When do I get my money back?", "Refund time for a jacket?", "How many days until my refund lands?"];
const CASES = QUESTIONS.map((question, n) => ({ name: `Refund ${n + 1}`, inputs: { question }, expect: { "output.answer": { contains: "5 to 7 days" } } }));
// The fake model answers with the second paragraph of the message, so this rewrite passes.
const NEW_MESSAGE = "{question}\n\nRefunds take 5 to 7 days.";
const SUGGESTIONS = {
  candidates: [
    { summary: "A firmer role.", system: "You answer questions about refunds. Be brief." },
    { summary: "Says how long refunds take.", user: NEW_MESSAGE },
  ],
};

test("Improve instructions: suggestions are scored, compared and applied as an undoable edit", async ({ page }) => {
  const made = await page.request.post("/api/flows", { data: { spec: REFUNDS } });
  const { id } = await made.json();
  await page.request.put(`/api/flows/${id}/tests`, { data: { cases: CASES, stand_in: false } });
  await page.request.post(`${FAKE_URL}/__script`, {
    data: { turns: [JSON.stringify(SUGGESTIONS)], when: "You improve the instructions of one step" },
  });

  await page.goto(`/#/flows/${id}`);
  await expect(step(page, "answer_it")).toBeVisible();
  await inspect(page, "answer_it");
  await page.getByRole("button", { name: "Improve these instructions", exact: true }).click();

  const panel = page.getByRole("region", { name: "Improve instructions" });
  await expect(panel.getByLabel("Step to improve", { exact: true })).toHaveValue("answer_it");
  await panel.getByLabel("How many suggestions", { exact: true }).selectOption("2");
  await expect(panel.getByTestId("optimise-cost")).toHaveText("4 cases × (2 suggestions + the current text) = 12 case runs. Suggestions by openai:gpt-4.1.");
  await panel.getByRole("button", { name: "Suggest better instructions", exact: true }).click();

  await expect(panel.getByText("Found a better text", { exact: true })).toBeVisible({ timeout: 30_000 });
  const suggestions = panel.getByRole("list", { name: "Suggestions" });
  await expect(suggestions.getByRole("listitem")).toHaveCount(2);
  const best = suggestions.getByRole("listitem").first();
  await expect(best.getByText("Suggestion 2", { exact: true })).toBeVisible();
  await expect(best.getByText("Best", { exact: true })).toBeVisible();
  await expect(best.getByText("Better", { exact: true })).toBeVisible();
  await expect(best.getByText("held out 2/2 · all 4/4", { exact: false })).toBeVisible();
  await expect(suggestions.getByRole("listitem").nth(1).getByText("Same", { exact: true })).toBeVisible();
  await expect(panel.getByText("2 cases shown to the model, 2 held out to score the suggestions fairly. Suggestions by openai:gpt-4.1.")).toBeVisible();

  // Side by side, with each case compared with the current text.
  await best.getByRole("button", { name: "Compare", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("table", { name: "Changes" }).getByText("Refunds take 5 to 7 days.", { exact: true })).toBeVisible();
  await expect(dialog.getByText("Held out", { exact: true })).toHaveCount(2);
  await dialog.getByRole("button", { name: "Apply suggestion 2", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect(panel.getByRole("status")).toHaveText("Applied suggestion 2 to “Ask”. Undo puts the old text back.");

  // The step's Message is the suggestion's, saved; Undo puts the old one back.
  await inspect(page, "ask");
  await expect(page.getByLabel("Message", { exact: true })).toHaveValue(NEW_MESSAGE);
  await expect(page.getByTestId("save-state")).toHaveText(/Saved/);
  const saved = await (await page.request.get(`/api/flows/${id}`)).json();
  expect(saved.spec.steps[1].settings.user).toBe(NEW_MESSAGE);
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await expect(page.getByLabel("Message", { exact: true })).toHaveValue("{question}");
  await expect
    .poll(async () => (await (await page.request.get(`/api/flows/${id}`)).json()).spec.steps[1].settings.user ?? "", { timeout: 10_000 })
    .toBe("{question}");

  // Applying is in the audit log.
  const audit = await (await page.request.get("/api/audit")).json();
  expect(audit.entries.some((e: { action: string; target: string }) => e.action === "flow.optimise_apply" && e.target === id)).toBe(true);
});
