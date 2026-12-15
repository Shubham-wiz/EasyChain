// Import a flow from elsewhere: LangGraph Python (an Easy Chain export comes back exactly),
// or a Langflow or Flowise export. Read it first to see what it becomes and what didn't map,
// then import it as a new flow and open it.

import { FileUp, Loader2, StickyNote, TriangleAlert } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "../../lib/api";
import type { ImportPreview } from "../../lib/types";
import { useCatalog } from "../../state/catalog";
import { Badge, Button, Dialog, Field, Input, Textarea } from "../ui";

const ACCEPT = ".py,.json,.yaml,.yml,text/x-python,application/json";

function message(err: unknown): string {
  return err instanceof ApiError ? [err.message, ...err.problems].join(" ") : String(err instanceof Error ? err.message : err);
}

export function ImportFlowDialog({
  open,
  onOpenChange,
  onImported,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onImported: (flowId: string) => void;
}) {
  const [text, setText] = useState("");
  const [filename, setFilename] = useState<string | null>(null);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<"read" | "import" | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const catalog = useCatalog((s) => s.catalog);

  useEffect(() => {
    if (!open) {
      setText("");
      setFilename(null);
      setPreview(null);
      setName("");
      setError(null);
      setBusy(null);
    }
  }, [open]);

  const read = async (body: { text: string; filename?: string }) => {
    setBusy("read");
    setError(null);
    try {
      const found = await api.previewImport(body);
      setPreview(found);
      setName(found.name);
    } catch (err) {
      setPreview(null);
      setError(message(err));
    } finally {
      setBusy(null);
    }
  };

  const save = async () => {
    setBusy("import");
    setError(null);
    try {
      const made = await api.importFlow({ text, filename: filename ?? undefined, name: name.trim() || undefined });
      onOpenChange(false);
      onImported(made.id);
    } catch (err) {
      setError(message(err));
      setBusy(null);
    }
  };

  const label = (type: string) => catalog?.steps.find((s) => s.type === type)?.label ?? type.replace(/_/g, " ");
  const types = preview ? Object.entries(preview.step_types).filter(([type]) => type !== "input" && type !== "output") : [];

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Import a flow"
      description="From LangGraph Python code, or a Langflow or Flowise export. Nothing in the file runs: it is only read."
    >
      <div className="space-y-4" data-testid="import-flow">
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="outline" size="sm" onClick={() => fileRef.current?.click()} disabled={busy !== null}>
              <FileUp size={14} /> Choose a file
            </Button>
            <span className="text-xs text-muted" data-testid="import-file-name">
              {filename ?? ".py, .json or .flow.yaml"}
            </span>
            <input
              ref={fileRef}
              type="file"
              accept={ACCEPT}
              className="hidden"
              aria-label="File to import"
              onChange={async (e) => {
                const file = e.target.files?.[0];
                e.target.value = "";
                if (!file) return;
                const content = await file.text();
                setText(content);
                setFilename(file.name);
                await read({ text: content, filename: file.name });
              }}
            />
          </div>
          <Textarea
            aria-label="Flow to import"
            rows={preview ? 3 : 8}
            className="font-mono text-[12px]"
            placeholder={"…or paste the code or the export here.\n\nfrom langgraph.graph import StateGraph\n…"}
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              setFilename(null);
              setPreview(null);
            }}
          />
          <Button
            variant={preview ? "outline" : "primary"}
            size="sm"
            disabled={!text.trim() || busy !== null}
            onClick={() => read({ text, filename: filename ?? undefined })}
            data-testid="import-flow-read"
          >
            {busy === "read" ? <Loader2 size={13} className="animate-spin" /> : null} Read it
          </Button>
        </div>

        {error && (
          <p role="alert" className="rounded-lg border border-danger/30 bg-danger-soft px-3 py-2 text-sm text-danger">
            {error}
          </p>
        )}

        {preview && (
          <section aria-label="What will be imported" className="space-y-3" data-testid="import-preview">
            <p className="flex flex-wrap items-center gap-2 text-sm">
              <Badge tone="accent">{preview.format_label}</Badge>
              <span>
                {preview.steps} steps{types.length ? ": " : ""}
                {types.map(([type, n]) => `${n} ${label(type)}`).join(", ")}
              </span>
            </p>
            <Field label="Name" htmlFor="import-flow-name">
              <Input id="import-flow-name" value={name} onChange={(e) => setName(e.target.value)} />
            </Field>
            {preview.notes.length ? (
              <div className="space-y-1.5">
                <h3 className="flex items-center gap-1.5 text-sm font-medium">
                  <StickyNote size={14} className="text-warn" /> What didn't map ({preview.notes.length})
                </h3>
                <p className="text-xs text-muted">These are notes on the canvas too, next to where each part was.</p>
                <ul className="max-h-48 space-y-1 overflow-y-auto rounded-lg border border-border p-2 text-xs leading-relaxed" aria-label="Import notes">
                  {preview.notes.map((note, i) => (
                    <li key={i} className="whitespace-pre-wrap">
                      {note}
                    </li>
                  ))}
                </ul>
              </div>
            ) : (
              <p className="text-sm text-ok" data-testid="import-all-mapped">
                Everything in the file maps onto steps.
              </p>
            )}
            {preview.problems.length > 0 && (
              <p className="flex items-start gap-1.5 text-xs text-warn" data-testid="import-problems">
                <TriangleAlert size={13} className="mt-0.5 shrink-0" />
                <span>
                  {preview.problems.length === 1 ? "1 thing" : `${preview.problems.length} things`} to fix in the editor before it runs:{" "}
                  {preview.problems
                    .slice(0, 3)
                    .map((p) => p.message)
                    .join(" ")}
                </span>
              </p>
            )}
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={() => onOpenChange(false)}>
                Cancel
              </Button>
              <Button variant="primary" disabled={busy !== null || !name.trim()} onClick={save} data-testid="import-flow-confirm">
                {busy === "import" ? <Loader2 size={13} className="animate-spin" /> : null} Import and open
              </Button>
            </div>
          </section>
        )}
      </div>
    </Dialog>
  );
}
