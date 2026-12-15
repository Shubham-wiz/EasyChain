# Improving instructions

Easy Chain can suggest better instructions for a step, using the flow's
[Test Set](testing.md). Each suggestion is scored by running the cases, compared with the
current text case by case, and shown as a diff. **Nothing changes until you apply one**, and
applying it is an ordinary edit that you can undo.

It works for:

- **Instructions** steps: the role and rules, the message, and the examples;
- **AI Model** steps: the Instructions step that writes the step's prompt;
- **Agent**, **Deep Agent** and **Helper** steps: their role and rules.

## Using it

1. Write a few cases in the **Tests** tab and save the Test Set. The more cases there are, the
   fairer the scores.
2. Select the step and press **Improve these instructions** in the Inspector. You can also
   pick the step under **Improve instructions** in the Tests tab.
3. Choose how many suggestions you want (1 to 5) and how often to run each case. The panel
   says how many case runs that makes and which model writes the suggestions. Then press
   **Suggest better instructions**.
4. It runs on a worker while you keep working, and shows how far it has got. **Stop** ends it
   and keeps what it has found so far.
5. The suggestions are listed best first. Each shows **Better**, **Same** or **Worse** than
   the current text, its score, and what it changes. **Compare** shows the current text and
   the suggestion side by side, with each case's result before and after.
6. **Apply suggestion N** changes the step. Undo (Ctrl/⌘+Z, or the Undo button) puts the old
   text back.

The results are kept, so you can close the panel and come back later. Viewers can see them.
Only Editors can start an optimisation, stop one, or apply a suggestion.

## How it works

1. **The current text is scored.** The Test Set runs against the saved flow, as a
   [Test Run](testing.md#test-runs-and-baselines). This run is kept and listed under
   **Kept Test Runs**.
2. **Some cases are held out.** By default half the cases are kept from the model that writes
   the suggestions. The model never sees a held-out case: not its input, not what it should
   give, not even its name. The suggestions are then ranked by how they do on the held-out
   cases, so a suggestion can't do well just by copying the answers it was shown. Failing and
   passing cases are held out in proportion. Which cases are held out depends only on their
   names, so the same Test Set is split the same way each time.
3. **A model writes suggestions.** It sees the current text, the flow's name and description,
   and for each shown case its input, its checks, the answer the current text gave, and
   whether it passed. It is asked for different ideas: clearer wording, explicit rules, a
   fixed answer format, and few-shot examples made from the shown cases.
4. **Each suggestion is checked.** A suggestion is left out (and the panel says why) when it:
   - drops a `{field}` the step uses,
   - gives the flow a problem it didn't have, such as a `{field}` the flow doesn't have, or
   - is the same as the current text.
5. **Each suggestion is scored** on a copy of the flow, with the same cases. Suggestions are
   ranked by their pass rate on the held-out cases, then on every case, then by cost, then by
   time. The top one is marked **Best** only when it does better than the current text.

**With no hold-out.** Turn off **Hold out half the cases** to show the model every case, for
example when there are only one or two. The scores may then flatter the suggestions, and the
results say so. With a single case and hold-out on, that case is held out and the model sees
none.

## Which model writes the suggestions

It is chosen the same way as the [copilot's](copilot.md#which-model-it-uses): the copilot's
choice, or else the first model whose API key is set.

**The stand-in.** When there is no API key, or the Test Set runs with the stand-in AI, the
stand-in writes the suggestions instead. These are clearly labelled examples (*"Stand-in
example: …"*) that add rules, few-shot examples from the shown cases, or a plain answer format.
This way the feature works offline and in tests, and costs nothing. The stand-in AI ignores the
role and examples when it answers, so these examples usually score the **Same**.

## What it costs

One optimisation runs every case once for the current text and once for each suggestion, as
many times as you asked:

> cases × (suggestions + 1) × repeats

For example, 10 cases × (3 suggestions + the current text) × 1 = 40 case runs, plus one call
to the model that writes the suggestions. It is cheaper when a suggestion is left out, because
that suggestion isn't run.

- **The cap.** One optimisation may run at most 200 cases. A bigger request is refused with
  a message that says how many it would run and what to change. A server can set another cap
  with `EASYCHAIN_OPTIMISE_MAX_RUNS`.
- **Budgets.** The calls go through the [model gateway](gateway.md), so its budgets apply.
  They show in its spending as **Improving instructions**. When a budget runs out, the
  optimisation stops, keeps what it has found, and says so.
- **Caching.** The cases' model calls can use the gateway's answer cache, like a Test Run.
  The request for suggestions never does, so asking again gives new suggestions.

## Applying a suggestion

**Apply** saves any edits on the canvas first, then changes the step's text on the server.
That saves a new version of the flow (*"suggestion N applied"*) and adds an entry to the
[audit log](audit.md) (`flow.optimise_apply`). The canvas then makes the same change as one
undo step. With the flow open, the change goes through it on the server, so people editing it
with you ([collaboration.md](collaboration.md)) see it at once and keep what they typed. Only
you can undo it.

A suggestion is only applied to the text it was written for. If the step's text has changed
since the optimisation started, Apply says so and changes nothing. Start a new optimisation
to improve the text as it is now. Only scored suggestions can be applied.

## On the command line

```bash
easychain optimise support-bot.flow.yaml --step answer_question
easychain optimise support-bot.flow.yaml --step answer_question --candidates 5 --repeat 3 --real-model
easychain optimise support-bot.flow.yaml --step ask --model ollama:qwen2.5:7b
easychain optimise support-bot.flow.yaml --step ask --suggest-with openai:gpt-4.1 --json found.json
```

It prints how the current text did, the suggestions best first (each with the cases that
changed and a unified diff), and changes nothing. To use a suggestion, copy it into the step,
or run the optimisation in the app and apply it there, where it can be undone.

| Option | What it does |
|---|---|
| `--step ID` | The step whose instructions to improve (required) |
| `--tests FILE` | The Test Set (by default `<flow id>.tests.yaml` next to the flow) |
| `--candidates N` | How many suggestions, 1 to 5 (default 3) |
| `--repeat N` | Run each case N times, 1 to 10 (default 1) |
| `--hold-out F` | The share of cases kept from the model, 0 to 0.8 (default 0.5) |
| `--stand-in`, `--real-model` | Run the cases with the stand-in AI, or with the flow's models (default: as the Test Set says) |
| `--model PROVIDER:MODEL` | Run every AI step with this model, and use it to write the suggestions too ([local models](testing.md#with-a-model-on-your-own-computer)) |
| `--suggest-with PROVIDER:MODEL` | The model that writes the suggestions (`stand-in` for the stand-in's examples) |
| `--var NAME=VALUE` | A value for a `${name}` in the cases |
| `--json FILE` | Also write everything it found as JSON |

The exit code is 2 when it can't start (no Test Set, no cases, a step with no instructions,
or more than the cap), 1 when it stops with a problem, and 0 otherwise.

## The API

```
POST /api/flows/{id}/optimisations   (Editors)  ← {step, candidates?: 1-5, repeat?: 1-10, hold_out?: 0-0.8,
                                                   model?, stand_in?, variables?}  → 202 {id, status, version_id}
GET  /api/flows/{id}/optimisations   (Viewers)  → {optimisations: [{id, step, target, status, phase, progress, headline, applied, …}]}
GET  /api/optimisations/{opt_id}     (Viewers)  → … results: {target, original, baseline, split, notes, left_out,
                                                   model, canned, candidates: [{number, rank, summary, fields, diff,
                                                   score, verdict, comparison}], best, spent}
POST /api/optimisations/{opt_id}/cancel  (Editors)  → {status: "cancelled" | "cancelling"}
POST /api/optimisations/{opt_id}/apply   (Editors)  ← {candidate}  → {applied, step, fields, version_id, spec}
```

- An optimisation runs on the flow as it is saved, in the workspace it was started in.
  Another workspace can't see it.
- `model` names the model that writes the suggestions (`"stand-in"` for the stand-in's
  examples). Without it, the copilot's rule applies, as above.
- Starting one gets a `422` that says why when the Test Set has no cases, a `${name}` has no
  value, the step has no instructions, or it would run more than the cap (`"action": "cap"`).
- Apply gets a `409` when the step's text has changed since the optimisation started
  (`"action": "changed"`) or the suggestion wasn't scored.
- Starting, stopping and applying are in the [audit log](audit.md).

## Limits

- An optimisation runs the flow as drawn, not in an [environment](publish.md).
- It improves one step at a time. To improve two steps, run it on each in turn.
- The suggestion model can't be picked in the panel. It uses the copilot's choice (change it
  in the Copilot tab), or `--suggest-with` on the command line.
- Applying rewrites the flow file, so comments in a hand-written YAML file are not kept (as
  with any save from the app).
