import { Check, ChevronDown, ChevronRight, Columns2, Loader2, Square, Wand2 } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError } from "../../lib/api";
import { updateSettings } from "../../lib/spec";
import type { DiffRow, OptimisationDetail, OptimisationSummary, OptimiseCandidate, OptimiseScore, OptimiseStatus } from "../../lib/types";
import { cn, timeAgo } from "../../lib/utils";
import { useCan } from "../../state/auth";
import { useFlow } from "../../state/flow";
import { isLive, liveSession, saveNow } from "../../state/live";
import { useUi } from "../../state/ui";
import { Badge, Button, Dialog, Select, Switch } from "../ui";

/** Step types whose instructions can be improved (an AI Model step's are in its Instructions step). */
export const IMPROVABLE = new Set(["instructions", "ai_model", "agent", "deep_agent", "helper"]);

const BUSY: OptimiseStatus[] = ["queued", "running", "cancelling"];
const VERDICT_TONE = { better: "ok", same: "neutral", worse: "danger" } as const;
const VERDICT_LABEL = { better: "Better", same: "Same", worse: "Worse" } as const;
const CHANGE_TONE = { better: "ok", worse: "danger", same: "neutral", new: "accent", gone: "warn" } as const;
const PHASE: Record<string, string> = {
  baseline: "Scoring the current text",
  suggesting: "Asking for suggestions",
  scoring: "Scoring the suggestions",
};

function percent(rate: number | null | undefined) {
  return rate == null ? "–" : `${Math.round(rate * 100)}%`;
}

function messageOf(err: unknown) {
  return err instanceof Error ? err.message : String(err);
}

/** "held out 2/3 · all 4/5 · $0.0012 · 3.1 s" */
export function describeScore(score: OptimiseScore, held: boolean) {
  const parts = [];
  if (held) parts.push(`held out ${score.held_out_passed}/${score.held_out_total}`);
  parts.push(`all ${score.passed}/${score.total}`);
  if (score.cost != null) parts.push(`$${score.cost.toFixed(4)}`);
  parts.push(`${score.seconds.toFixed(1)} s`);
  return parts.join(" · ");
}

function statusBadge(o: OptimisationSummary) {
  if (o.status === "done") {
    const top = o.headline?.top;
    if (o.headline?.best != null) return <Badge tone="ok">Found a better text</Badge>;
    return <Badge tone="neutral">{top ? "Nothing better" : "Done"}</Badge>;
  }
  if (o.status === "error") return <Badge tone="danger">Didn't finish</Badge>;
  if (o.status === "cancelled") return <Badge tone="warn">Stopped</Badge>;
  return (
    <span className="flex items-center gap-1 text-muted">
      <Loader2 size={12} className="animate-spin" /> {o.progress.done}/{o.progress.total}
    </span>
  );
}

function DiffTable({ rows }: { rows: DiffRow[] }) {
  return (
    <table className="w-full table-fixed border-collapse font-mono text-[11px]" aria-label="Changes">
      <thead>
        <tr className="text-left text-muted">
          <th className="w-1/2 px-2 py-1 font-sans font-medium">Now</th>
          <th className="w-1/2 px-2 py-1 font-sans font-medium">Suggested</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={i} data-kind={r.kind} className="align-top">
            <td className={cn("whitespace-pre-wrap break-words px-2 py-0.5", (r.kind === "changed" || r.kind === "removed") && "bg-danger-soft")}>{r.before ?? ""}</td>
            <td className={cn("whitespace-pre-wrap break-words px-2 py-0.5", (r.kind === "changed" || r.kind === "added") && "bg-ok-soft")}>{r.after ?? ""}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function CompareDialog({
  candidate,
  held,
  open,
  onOpenChange,
  apply,
}: {
  candidate: OptimiseCandidate;
  held: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  apply: ReactNode;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title={`Suggestion ${candidate.number}`} description={candidate.summary} wide>
      <div className="space-y-4 p-5 text-xs">
        {candidate.score && (
          <p>
            {candidate.verdict && <Badge tone={VERDICT_TONE[candidate.verdict]}>{VERDICT_LABEL[candidate.verdict]}</Badge>} {describeScore(candidate.score, held)}
          </p>
        )}
        <div className="scroll-thin max-h-[40vh] overflow-auto rounded-lg border border-border">
          <DiffTable rows={candidate.diff} />
        </div>
        {candidate.comparison && (
          <table className="w-full border-collapse" aria-label="Cases compared">
            <thead>
              <tr className="text-left text-muted">
                <th className="px-2 py-1 font-medium">Case</th>
                <th className="px-2 py-1 font-medium">Now</th>
                <th className="px-2 py-1 font-medium">Suggested</th>
                <th className="px-2 py-1 font-medium">Change</th>
              </tr>
            </thead>
            <tbody>
              {candidate.comparison.cases.map((row) => (
                <tr key={row.name} className="border-t border-border">
                  <td className="px-2 py-1">
                    {row.name} {row.held_out && <Badge tone="accent">Held out</Badge>}
                  </td>
                  <td className="px-2 py-1 tabular-nums">{percent(row.before)}</td>
                  <td className="px-2 py-1 tabular-nums">{percent(row.after)}</td>
                  <td className="px-2 py-1">
                    <Badge tone={CHANGE_TONE[row.change]}>{row.change[0].toUpperCase() + row.change.slice(1)}</Badge>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <div className="flex justify-end">{apply}</div>
      </div>
    </Dialog>
  );
}

function Detail({ summary, canEdit, onChange }: { summary: OptimisationSummary; canEdit: boolean; onChange: () => void }) {
  const [detail, setDetail] = useState<OptimisationDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [comparing, setComparing] = useState<number | null>(null);
  const [applying, setApplying] = useState<number | null>(null);
  const flowId = useFlow((s) => s.flowId);
  // Fetch again as it gets on (the list polls while it runs).
  useEffect(() => {
    api
      .optimisation(summary.id)
      .then(setDetail)
      .catch((e) => setError(messageOf(e)));
  }, [summary.id, summary.status, summary.progress.done, summary.phase, summary.applied?.candidate]);
  if (error) return <p className="text-xs text-danger">{error}</p>;
  if (!detail) return <Loader2 size={13} className="animate-spin" />;
  const r = detail.results;
  const held = (r.split?.held_out.length ?? 0) > 0;
  const busy = BUSY.includes(detail.status);
  const candidates = r.candidates ?? [];
  const target = r.target ?? detail.target;

  const applyOne = async (c: OptimiseCandidate) => {
    setApplying(c.number);
    setError(null);
    setNote(null);
    try {
      const flow = useFlow.getState();
      // The server checks the step's saved text: save what's on the canvas first.
      if (flow.flowId === detail.flow_id && flow.spec) await saveNow();
      // Editing together, the server makes the change in the flow's room and it arrives here
      // as this person's change (theirs to undo); otherwise it is made here too.
      const done = await api.applySuggestion(detail.id, c.number, flow.flowId === detail.flow_id ? liveSession() : null);
      const fields = done.fields ?? c.fields;
      const now = useFlow.getState();
      if (now.flowId === detail.flow_id && now.spec && !isLive()) {
        const step = now.spec.steps.find((s) => s.id === done.step);
        const same = step && Object.entries(fields).every(([k, v]) => JSON.stringify(step.settings[k]) === JSON.stringify(v));
        // One undo step, like any edit: Undo puts the old text back (and saves it).
        if (!same) now.apply((s) => updateSettings(s, done.step, fields as Record<string, unknown>));
      }
      setNote(`Applied suggestion ${c.number} to “${target?.name ?? done.step}”. Undo puts the old text back.`);
      setComparing(null);
      onChange();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : messageOf(e));
    } finally {
      setApplying(null);
    }
  };

  const applyButton = (c: OptimiseCandidate) =>
    canEdit && c.status === "done" && flowId === detail.flow_id ? (
      <Button size="sm" variant={detail.applied?.candidate === c.number ? "ghost" : "primary"} disabled={applying !== null} onClick={() => void applyOne(c)}>
        {applying === c.number ? <Loader2 size={12} className="animate-spin" /> : <Check size={12} />} Apply suggestion {c.number}
      </Button>
    ) : null;

  return (
    <div className="space-y-2 text-xs" data-testid={`optimisation-${detail.id}`}>
      {busy && (
        <div className="flex items-center gap-2">
          <Loader2 size={12} className="animate-spin" />
          <span className="flex-1 text-muted">
            {detail.status === "cancelling" ? "Stopping…" : (PHASE[detail.phase ?? ""] ?? "Waiting for a worker")} · {detail.progress.done}/{detail.progress.total} case runs
          </span>
          {canEdit && detail.status !== "cancelling" && (
            <Button
              size="sm"
              variant="outline"
              onClick={async () => {
                try {
                  await api.cancelOptimisation(detail.id);
                } catch (e) {
                  setError(messageOf(e));
                }
                onChange();
              }}
            >
              <Square size={11} /> Stop
            </Button>
          )}
        </div>
      )}
      {detail.status === "error" && detail.error && (
        <p className="text-danger" role="alert">
          {detail.error}
        </p>
      )}
      {detail.status === "cancelled" && <p className="text-muted">Stopped. What it found before stopping is below.</p>}
      {r.baseline?.score && (
        <p>
          <span className="font-medium">Now:</span> {describeScore(r.baseline.score, held)}
        </p>
      )}
      {r.split && (
        <p className="text-muted">
          {held
            ? `${r.split.shown.length} case${r.split.shown.length === 1 ? "" : "s"} shown to the model, ${r.split.held_out.length} held out to score the suggestions fairly.`
            : "Every case was shown to the model."}
          {r.model && ` Suggestions by ${r.canned ? "the stand-in (examples)" : r.model}.`}
        </p>
      )}
      {(r.notes ?? []).map((n) => (
        <p key={n} className="rounded-md border border-border bg-surface-2 p-1.5 text-muted" role="note">
          {n}
        </p>
      ))}
      {(r.left_out ?? []).map((n) => (
        <p key={n} className="text-warn">
          {n}
        </p>
      ))}
      {note && (
        <p className="text-ok" role="status">
          {note}
        </p>
      )}
      {candidates.length > 0 && (
        <ol className="space-y-1.5" aria-label="Suggestions">
          {candidates.map((c) => (
            <li key={c.number} className="rounded-md border border-border p-1.5" data-testid={`suggestion-${c.number}`}>
              <div className="flex items-center gap-1.5">
                <span className="w-4 shrink-0 text-faint tabular-nums">{c.rank ?? "–"}</span>
                <span className="min-w-0 flex-1 font-medium">Suggestion {c.number}</span>
                {r.best === c.number && <Badge tone="ok">Best</Badge>}
                {detail.applied?.candidate === c.number && <Badge tone="accent">Applied</Badge>}
                {c.verdict ? (
                  <Badge tone={VERDICT_TONE[c.verdict]}>{VERDICT_LABEL[c.verdict]}</Badge>
                ) : (
                  <span className="text-muted">{c.status === "running" ? "Scoring…" : "Not scored"}</span>
                )}
              </div>
              <p className="mt-0.5 text-muted">{c.summary}</p>
              {c.score && <p className="tabular-nums">{describeScore(c.score, held)}</p>}
              <div className="mt-1 flex flex-wrap gap-1.5">
                <Button size="sm" variant="outline" onClick={() => setComparing(c.number)}>
                  <Columns2 size={12} /> Compare
                </Button>
                {applyButton(c)}
              </div>
              <CompareDialog candidate={c} held={held} open={comparing === c.number} onOpenChange={(o) => setComparing(o ? c.number : null)} apply={applyButton(c)} />
            </li>
          ))}
        </ol>
      )}
      {detail.status === "done" && candidates.length > 0 && r.best == null && (
        <p className="text-muted">None of the suggestions did better than the current text{held ? " on the held-out cases" : ""}. Keep the text, or add cases and try again.</p>
      )}
    </div>
  );
}

/**
 * Improve a step's instructions from the Test Set (6.5): suggestions, each scored by a Test Run
 * and shown as a diff. Nothing changes until an Editor applies one (an edit that can be undone).
 */
export function Optimise({ flowId, disabled, variables, cases, standIn }: { flowId: string; disabled: boolean; variables: Record<string, string>; cases: number; standIn: boolean }) {
  const canEdit = useCan("editor");
  const spec = useFlow((s) => s.spec);
  const improve = useUi((s) => s.improve);
  const steps = useMemo(() => (spec?.steps ?? []).filter((s) => IMPROVABLE.has(s.type)), [spec]);
  const [step, setStep] = useState("");
  const [candidates, setCandidates] = useState(3);
  const [repeat, setRepeat] = useState(1);
  const [holdOut, setHoldOut] = useState(true);
  const [list, setList] = useState<OptimisationSummary[]>([]);
  const [open, setOpen] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [writer, setWriter] = useState<string | null>(null);
  const ref = useRef<HTMLElement>(null);

  const load = useCallback(() => {
    api
      .optimisations(flowId)
      .then(setList)
      .catch((e) => setError(messageOf(e)));
  }, [flowId]);
  useEffect(load, [load]);
  const busy = list.some((o) => BUSY.includes(o.status));
  useEffect(() => {
    if (!busy) return;
    const timer = window.setInterval(load, 1000);
    return () => window.clearInterval(timer);
  }, [busy, load]);
  useEffect(() => {
    api
      .copilotSettings()
      .then((s) => setWriter(s.using))
      .catch(() => setWriter(null));
  }, []);
  // "Improve these instructions" in the Inspector picks the step and brings this into view.
  useEffect(() => {
    if (!improve) return;
    setStep(improve.step);
    ref.current?.scrollIntoView?.({ block: "start", behavior: "smooth" });
  }, [improve]);
  const chosen = steps.some((s) => s.id === step) ? step : (steps[0]?.id ?? "");
  const runs = cases * (candidates + 1) * repeat;
  const by = standIn ? "the stand-in (example rewrites; the cases run with the stand-in AI)" : (writer ?? "the stand-in (example rewrites: there is no API key)");

  if (steps.length === 0) return null;
  return (
    <section ref={ref} className="space-y-2 border-t border-border pt-3" aria-label="Improve instructions">
      <h3 className="flex items-center gap-1.5 text-sm font-semibold">
        <Wand2 size={14} /> Improve instructions
      </h3>
      <p className="text-xs text-muted">
        Suggest better instructions for a step from this Test Set. Each suggestion is scored with the cases, compared with the current text, and shown as a diff. Nothing changes
        until you apply one.
      </p>
      {cases === 0 && <p className="text-xs text-muted">Add cases and save the Test Set first: the suggestions are scored on them.</p>}
      {canEdit && cases > 0 && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <Select aria-label="Step to improve" className="h-8 w-48 text-xs" value={chosen} onChange={(e) => setStep(e.target.value)}>
              {steps.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name || s.id}
                </option>
              ))}
            </Select>
            <Select aria-label="How many suggestions" className="h-8 w-36 text-xs" value={candidates} onChange={(e) => setCandidates(Number(e.target.value))}>
              {[1, 2, 3, 4, 5].map((n) => (
                <option key={n} value={n}>
                  {n === 1 ? "1 suggestion" : `${n} suggestions`}
                </option>
              ))}
            </Select>
            <Select aria-label="Repeat each case when scoring" className="h-8 w-36 text-xs" value={repeat} onChange={(e) => setRepeat(Number(e.target.value))}>
              {[1, 3, 5].map((n) => (
                <option key={n} value={n}>
                  {n === 1 ? "Each case once" : `Each case ${n} times`}
                </option>
              ))}
            </Select>
          </div>
          <label className="flex items-center gap-2 text-xs">
            <Switch checked={holdOut} label="Hold out half the cases" onCheckedChange={setHoldOut} />
            Hold out half the cases: the model doesn't see them, so they score the suggestions fairly
          </label>
          <p className="text-xs text-muted" data-testid="optimise-cost">
            {cases} cases × ({candidates} suggestions + the current text){repeat > 1 ? ` × ${repeat}` : ""} = {runs} case runs. Suggestions by {by}.
          </p>
          <Button
            size="sm"
            variant="outline"
            disabled={disabled || starting || !chosen}
            onClick={async () => {
              setStarting(true);
              setError(null);
              try {
                // It improves the saved flow: save what's on the canvas first.
                if (useFlow.getState().flowId === flowId) await saveNow();
                const made = await api.startOptimisation(flowId, { step: chosen, candidates, repeat, hold_out: holdOut ? 0.5 : 0, variables });
                setOpen(made.id);
                load();
              } catch (e) {
                setError(messageOf(e));
              } finally {
                setStarting(false);
              }
            }}
          >
            {starting ? <Loader2 size={13} className="animate-spin" /> : <Wand2 size={13} />} Suggest better instructions
          </Button>
        </div>
      )}
      {error && (
        <p className="text-xs text-danger" role="alert">
          {error}
        </p>
      )}
      {list.length === 0 && <p className="text-xs text-faint">No suggestions yet.</p>}
      <ul className="space-y-1.5" aria-label="Optimisations">
        {list.map((o) => (
          <li key={o.id} className="rounded-lg border border-border">
            <button type="button" className="flex w-full items-center gap-1.5 p-2 text-left text-xs" aria-expanded={open === o.id} onClick={() => setOpen(open === o.id ? null : o.id)}>
              {open === o.id ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
              <span className="min-w-0 flex-1 truncate">
                {o.target?.name ?? o.step} · {timeAgo(o.created_at)}
                {o.by ? ` by ${o.by}` : ""}
              </span>
              {o.applied && <Badge tone="accent">Applied</Badge>}
              {statusBadge(o)}
            </button>
            {o.status === "error" && o.error && open !== o.id && <p className="px-2 pb-2 text-xs text-danger">{o.error}</p>}
            {open === o.id && (
              <div className="border-t border-border p-2">
                <Detail summary={o} canEdit={canEdit} onChange={load} />
              </div>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
