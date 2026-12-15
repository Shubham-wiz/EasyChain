// Editing a flow together (Phase 6.4, docs/collaboration.md): two people signed in, in browsers
// of their own, open one flow; each sees the other and where they are, they edit different steps
// and the same Message box at once and end with the same flow, each one's Undo undoes only their
// own change, they discuss a step in a comment and resolve it, and a Viewer watches it all live
// without being able to change anything. Runs against the server with sign-in on.

import AxeBuilder from "@axe-core/playwright";
import { execFileSync } from "node:child_process";
import { expect, test, type Browser, type Page } from "@playwright/test";

const BASE = `http://127.0.0.1:${process.env.E2E_AUTH_PORT ?? 8126}`;
const PASSWORD = "correct horse battery";

test.use({ baseURL: BASE });

function easychain(args: string[], input?: string): string {
  return execFileSync("uv", ["run", "--project", "../../python", "easychain", ...args, "--home", process.env.E2E_AUTH_HOME!], { encoding: "utf-8", input, stdio: ["pipe", "pipe", "pipe"] }).trim();
}

/** Add someone on the command line (again on a retry: then they're there already). */
function addPerson(email: string, name: string, role: string) {
  try {
    easychain(["users", "add", email, "--name", name, "--role", role, "--password-stdin"], `${PASSWORD}\n`);
  } catch (err) {
    if (!String((err as { stderr?: string }).stderr ?? err).includes("already")) throw err;
  }
}

async function signedIn(browser: Browser, email: string, name: string, role: string): Promise<Page> {
  addPerson(email, name, role);
  const page = await (await browser.newContext({ baseURL: BASE })).newPage();
  await page.goto("/");
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("heading", { name: /Draw your AI app/ })).toBeVisible();
  return page;
}

/** Accessibility of what editing together adds: the top bar (who is here), the canvas (their
 * selections and pointers, comment badges) and the comments panel. */
async function serious(page: Page) {
  let builder = new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]).exclude(".react-flow__minimap");
  builder = builder.include("header").include('[data-testid="canvas"]');
  if (await page.getByTestId("comments-panel").isVisible()) builder = builder.include('[data-testid="comments-panel"]');
  const found = await builder.analyze();
  return found.violations.filter((v) => v.impact === "serious" || v.impact === "critical").map((v) => `${v.id}: ${v.nodes.map((n) => n.target).join(" ")}`);
}

/** Select a step by clicking its card's title. */
async function selectStep(page: Page, id: string) {
  await page.getByTestId(`step-${id}`).click({ position: { x: 60, y: 14 } });
}

const message = (page: Page) => page.getByLabel("Message", { exact: true });

test("two people edit one flow at once; a Viewer watches live", async ({ browser }) => {
  addPerson("olive.collab@example.com", "Olive Collab", "owner");
  const ownerKey = easychain(["keys", "create", "olive.collab@example.com", "--name", "collab e2e"]);
  const owner = await (await browser.newContext({ baseURL: BASE, extraHTTPHeaders: { Authorization: `Bearer ${ownerKey}` } })).request;
  const made = await owner.post("/api/flows", { data: { template: "approve-reply", name: "Reply together" } });
  expect(made.status()).toBe(201);
  const flowId = (await made.json()).id as string;
  const original = (await (await owner.get(`/api/flows/${flowId}`)).json()).spec.steps.find((s: { id: string }) => s.id === "write_prompt").settings.user as string;

  const ann = await signedIn(browser, "ann.collab@example.com", "Ann Archer", "editor");
  const bob = await signedIn(browser, "bob.collab@example.com", "Bob Baker", "editor");
  await ann.goto(`/#/flows/${flowId}`);
  await bob.goto(`/#/flows/${flowId}`);

  // Each sees the other: who is in the flow, which step they have selected, their pointer.
  await expect(ann.getByRole("group", { name: "People in this flow" })).toContainText("Bob Baker");
  await expect(bob.getByRole("group", { name: "People in this flow" })).toContainText("Ann Archer");
  await expect(bob.getByTestId("person-here")).toHaveAttribute("data-name", "Ann Archer");
  await selectStep(ann, "review");
  await expect(bob.getByTestId("presence-review")).toContainText("Ann Archer");
  const canvas = ann.getByTestId("canvas");
  const box = (await canvas.boundingBox())!;
  await ann.mouse.move(box.x + box.width / 2, box.y + box.height - 80);
  await ann.mouse.move(box.x + box.width / 2 + 20, box.y + box.height - 90);
  await expect(bob.getByTestId("remote-pointer")).toHaveAttribute("data-name", "Ann Archer");
  expect(await serious(bob)).toEqual([]);

  // Different steps at once: Ann renames one, Bob another.
  await selectStep(bob, "send");
  await Promise.all([
    ann.getByLabel("Step name").fill("Ann checks it"),
    bob.getByLabel("Step name").fill("Bob sends it"),
  ]);
  await expect(ann.getByTestId("step-send")).toContainText("Bob sends it");
  await expect(bob.getByTestId("step-review")).toContainText("Ann checks it");

  // The same Message box at once: Ann types at the start, Bob at the end.
  await selectStep(ann, "write_prompt");
  await selectStep(bob, "write_prompt");
  await message(ann).click();
  await message(bob).click();
  await ann.keyboard.press("Control+Home");
  await bob.keyboard.press("Control+End");
  await Promise.all([ann.keyboard.type("Hello team. ", { delay: 30 }), bob.keyboard.type(" Thanks!", { delay: 30 })]);
  const merged = `Hello team. ${original} Thanks!`;
  await expect(message(ann)).toHaveValue(merged);
  await expect(message(bob)).toHaveValue(merged);

  // Both end with the same flow, and the file says so.
  await expect(ann.getByTestId("save-state")).toHaveText("Saved");
  await expect(bob.getByTestId("save-state")).toHaveText("Saved");
  await expect
    .poll(async () => {
      const saved = (await (await owner.get(`/api/flows/${flowId}`)).json()).spec;
      const step = (id: string) => saved.steps.find((s: { id: string }) => s.id === id);
      return [step("review").name, step("send").name, step("write_prompt").settings.user];
    })
    .toEqual(["Ann checks it", "Bob sends it", merged]);

  // Ann's Undo undoes Ann's typing, not Bob's.
  await ann.getByRole("button", { name: "Undo", exact: true }).click();
  await expect(message(ann)).toHaveValue(`${original} Thanks!`);
  await expect(message(bob)).toHaveValue(`${original} Thanks!`);
  await expect(ann.getByTestId("step-send")).toContainText("Bob sends it");
  // Bob's Undo undoes his.
  await bob.getByRole("button", { name: "Undo", exact: true }).click();
  await expect(message(bob)).toHaveValue(original);
  await expect(message(ann)).toHaveValue(original);
  await expect(bob.getByTestId("step-review")).toContainText("Ann checks it");

  // A comment on a step: Bob asks, Ann answers and resolves it.
  await selectStep(bob, "review");
  await bob.getByRole("tab", { name: /^Comments/ }).click();
  await bob.getByTestId("new-comment").fill("Is the question clear enough?");
  await bob.getByRole("button", { name: "Comment", exact: true }).click();
  await expect(ann.getByTestId("comment-count-review")).toHaveText("1");
  await ann.getByTestId("comment-count-review").click();
  const thread = ann.getByTestId("comments-panel").getByRole("listitem").filter({ hasText: "Is the question clear enough?" });
  await expect(thread).toContainText("Bob Baker");
  await thread.getByRole("button", { name: "Reply", exact: true }).click();
  await ann.getByLabel("Reply", { exact: true }).fill("Yes, it reads well.");
  await thread.getByRole("button", { name: "Reply", exact: true }).click();
  await expect(bob.getByTestId("comments-panel")).toContainText("Yes, it reads well.");
  await thread.getByRole("button", { name: "Resolve" }).click();
  await expect(bob.getByTestId("comment-count-review")).toHaveCount(0);
  await expect(bob.getByTestId("comments-panel")).toContainText("No comments on this step yet.");
  expect(await serious(ann)).toEqual([]);

  // A Viewer watches: sees the people, the changes as they happen, the comments, and can't
  // change anything.
  const vic = await signedIn(browser, "vic.collab@example.com", "Vic Viewer", "viewer");
  await vic.goto(`/#/flows/${flowId}`);
  await expect(vic.getByTestId("view-only")).toBeVisible();
  await expect(vic.getByRole("group", { name: "People in this flow" })).toContainText("Ann Archer");
  await expect(ann.getByRole("group", { name: "People in this flow" })).toContainText("Vic Viewer");
  await selectStep(ann, "output");
  await ann.getByLabel("Step name").fill("The result");
  await expect(vic.getByTestId("step-output")).toContainText("The result");
  await selectStep(vic, "output");
  await expect(vic.getByTestId("inspector-read-only")).toBeAttached();
  await expect(vic.getByLabel("Step name")).toHaveValue("The result");
  await vic.getByRole("tab", { name: /^Comments/ }).click();
  await expect(vic.getByTestId("comments-read-only")).toContainText("needs Runner or above");
  await expect(vic.getByTestId("new-comment")).toHaveCount(0);
  await expect(vic.getByRole("button", { name: "Undo", exact: true })).toHaveCount(0);
});
