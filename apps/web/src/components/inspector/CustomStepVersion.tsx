// A custom step's package and version, in the step's settings (docs/custom-steps.md). A step
// keeps the version it was added with; when a newer one is installed, it offers "Update to …"
// and shows what changes on the form first. Nothing changes until you say so.

import { ArrowUpCircle, ExternalLink, Loader2, Puzzle } from "lucide-react";
import { useState } from "react";
import { api, ApiError } from "../../lib/api";
import { carryValues, updateSettings } from "../../lib/spec";
import type { FormDiff } from "../../lib/types";
import { useCan } from "../../state/auth";
import { useInstalledVersions } from "../../state/catalog";
import { useFlow } from "../../state/flow";
import { Badge, Button } from "../ui";

function versionKey(version: string): number[] {
  return version.split(".").map((n) => Number(n) || 0);
}

export function newerThan(a: string, b: string): boolean {
  const [x, y] = [versionKey(a), versionKey(b)];
  for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return (x[i] ?? 0) > (y[i] ?? 0);
  return false;
}

/** What changes for the step, in a few lines. */
export function DiffSummary({ diff }: { diff: FormDiff }) {
  const lines: string[] = [];
  for (const f of diff.added) lines.push(`New setting “${f.label}” (starts as ${JSON.stringify(f.default)})`);
  for (const f of diff.removed) lines.push(`“${f.label}” is gone (its value is dropped)`);
  for (const f of diff.changed) lines.push(`“${f.label}”: ${f.changes.join(", ")}`);
  if (diff.reads.before.join() !== diff.reads.after.join()) lines.push(`Reads ${diff.reads.after.join(", ") || "nothing"} (was ${diff.reads.before.join(", ") || "nothing"})`);
  if (diff.writes.before.join() !== diff.writes.after.join()) lines.push(`Sets ${diff.writes.after.join(", ") || "nothing"} (was ${diff.writes.before.join(", ") || "nothing"})`);
  if (diff.network.before !== diff.network.after) lines.push(diff.network.after ? "Now uses the network" : "No longer uses the network");
  if (diff.code_changed) lines.push("Its Python code changed");
  if (diff.code_js_changed) lines.push("Its JavaScript changed");
  if (!lines.length) lines.push("Nothing on the form changes.");
  return (
    <ul className="list-disc space-y-0.5 pl-4" data-testid="custom-step-diff">
      {lines.map((line) => (
        <li key={line}>{line}</li>
      ))}
    </ul>
  );
}

export function CustomStepVersion({ stepId }: { stepId: string }) {
  const step = useFlow((s) => s.spec?.steps.find((x) => x.id === stepId));
  const apply = useFlow((s) => s.apply);
  const canEdit = useCan("editor");
  const packageId = String(step?.settings.package ?? "");
  const version = String(step?.settings.version ?? "");
  const installed = useInstalledVersions(packageId);
  const [diff, setDiff] = useState<FormDiff | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!step) return null;
  const newest = installed.at(-1);
  const here = installed.some((i) => i.version === version);
  const update = newest && newest.version && newerThan(newest.version, version) ? newest : null;

  const review = async () => {
    if (!update?.version) return;
    setBusy(true);
    setError(null);
    try {
      setDiff(await api.customStepDiff(packageId, version, update.version));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  const confirm = () => {
    if (!update?.version) return;
    const defaults = ((update.defaults as { values?: Record<string, unknown> }).values ?? {}) as Record<string, unknown>;
    const values = carryValues((step.settings.values ?? {}) as Record<string, unknown>, defaults);
    apply((s) => updateSettings(s, stepId, { version: update.version, values }));
    setDiff(null);
  };

  return (
    <div className="space-y-2 rounded-lg border border-border bg-surface-2 px-2.5 py-2 text-xs" data-testid="custom-step-version">
      <p className="flex flex-wrap items-center gap-1.5">
        <Puzzle size={13} className="text-muted" />
        <span className="font-mono">{packageId}</span>
        <Badge>{version}</Badge>
        {!here && <Badge tone="danger">Not installed here</Badge>}
        <a href={`#/steps/${packageId}`} className="ml-auto inline-flex items-center gap-1 text-muted hover:text-text">
          Custom steps <ExternalLink size={11} />
        </a>
      </p>
      {update && (
        <div className="space-y-1.5">
          <p className="text-muted">
            Version {update.version} is installed. This step keeps using {version} until you update it.
          </p>
          {!diff && canEdit && (
            <Button size="sm" variant="outline" onClick={() => void review()} disabled={busy} data-testid="custom-step-review-update">
              {busy ? <Loader2 size={12} className="animate-spin" /> : <ArrowUpCircle size={12} />} Update to {update.version}…
            </Button>
          )}
          {diff && (
            <div className="space-y-1.5 rounded-md border border-border bg-surface p-2">
              <p className="font-medium">What changes for this step</p>
              <DiffSummary diff={diff} />
              <div className="flex gap-1.5">
                <Button size="sm" variant="primary" onClick={confirm} data-testid="custom-step-update">
                  Update to {update.version}
                </Button>
                <Button size="sm" variant="ghost" onClick={() => setDiff(null)}>
                  Not now
                </Button>
              </div>
            </div>
          )}
          {error && <p className="text-danger">{error}</p>}
        </div>
      )}
    </div>
  );
}
