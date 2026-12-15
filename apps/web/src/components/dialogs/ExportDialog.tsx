import { Check, Copy, Download, FileCode2, FileText, Package } from "lucide-react";
import { useEffect, useState } from "react";
import { api, download, type ExportTarget } from "../../lib/api";
import type { CompileResult } from "../../lib/types";
import { useFlow } from "../../state/flow";
import { useUi } from "../../state/ui";
import { CodeView } from "../CodeView";
import { IssueList } from "../inspector/Inspector";
import { Button, Dialog, Tabs, TabsList, TabsTrigger } from "../ui";

const TARGETS: Record<ExportTarget, { tab: string; title: string; description: string; language: string; extension: string; label: string }> = {
  python: {
    tab: "Python (LangGraph)",
    title: "Export as Python",
    description: "Plain LangChain + LangGraph code. It runs without Easy Chain.",
    language: "python",
    extension: "py",
    label: "Exported Python",
  },
  js: {
    tab: "LangGraph.js (TypeScript)",
    title: "Export as LangGraph.js",
    description: "Plain LangChain.js + LangGraph.js code in TypeScript, for Node.js 22 or newer. It runs without Easy Chain.",
    language: "typescript",
    extension: "ts",
    label: "Exported TypeScript",
  },
};

export function ExportDialog() {
  const open = useUi((s) => s.exportOpen);
  const setOpen = useUi((s) => s.setExportOpen);
  const spec = useFlow((s) => s.spec);
  const flowId = useFlow((s) => s.flowId);
  const [target, setTarget] = useState<ExportTarget>("python");
  const [result, setResult] = useState<CompileResult | null>(null);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open || !spec) return;
    setResult(null);
    setError(null);
    let current = true;
    api
      .compile(spec, flowId, target)
      .then((found) => current && setResult(found))
      .catch((e) => current && setError(String(e.message ?? e)));
    return () => {
      current = false;
    };
  }, [open, spec, target]);

  if (!spec) return null;
  const about = TARGETS[target];
  const errors = result?.issues.filter((i) => i.level === "error") ?? [];
  // Only the LangGraph.js export's own notes: the usual warnings are on the canvas already.
  const notes = target === "js" ? (result?.issues.filter((i) => i.level === "warning" && i.code.startsWith("js_")) ?? []) : [];
  const module = result?.module_name ?? "flow";
  const ready = !!result?.source && !errors.length;

  return (
    <Dialog open={open} onOpenChange={setOpen} title={about.title} description={about.description} wide>
      <div className="space-y-4">
        <Tabs value={target} onValueChange={(value) => setTarget(value as ExportTarget)}>
          <TabsList>
            {(Object.keys(TARGETS) as ExportTarget[]).map((key) => (
              <TabsTrigger key={key} value={key}>
                {TARGETS[key].tab}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        {error && <p className="text-sm text-danger">{error}</p>}
        {errors.length > 0 && (
          <div className="space-y-2" data-testid="export-problems">
            <p className="text-sm font-medium text-danger">
              {target === "js" ? "Fix these problems to export as LangGraph.js:" : "Fix these problems to export:"}
            </p>
            <IssueList issues={errors} />
          </div>
        )}
        {notes.length > 0 && (
          <div className="space-y-2" data-testid="export-notes">
            <p className="text-sm font-medium">Good to know before you export:</p>
            <IssueList issues={notes} />
          </div>
        )}
        <div className="flex flex-wrap gap-2">
          <Button
            variant="primary"
            disabled={!ready || busy}
            data-testid="export-zip"
            onClick={async () => {
              setBusy(true);
              try {
                download(await api.exportZip(spec, useFlow.getState().flowId, target), `${module}.zip`);
              } catch (e) {
                setError(e instanceof Error ? e.message : String(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            <Package size={15} /> Download project (.zip)
          </Button>
          <Button
            variant="outline"
            disabled={!ready}
            onClick={() => download(new Blob([result!.source!], { type: target === "js" ? "text/typescript" : "text/x-python" }), `${module}.${about.extension}`)}
          >
            <FileCode2 size={15} /> {module}.{about.extension}
          </Button>
          <Button
            variant="outline"
            disabled={!flowId}
            onClick={async () => download(new Blob([await api.flowYaml(flowId!)], { type: "text/yaml" }), `${module}.flow.yaml`)}
          >
            <FileText size={15} /> Flow file (.yaml)
          </Button>
          <Button
            variant="ghost"
            disabled={!result?.source}
            onClick={async () => {
              await navigator.clipboard.writeText(result!.source!);
              setCopied(true);
              setTimeout(() => setCopied(false), 1500);
            }}
          >
            {copied ? <Check size={15} /> : <Copy size={15} />} {copied ? "Copied" : "Copy code"}
          </Button>
        </div>
        {result?.source ? (
          <CodeView value={result.source} readOnly height="52vh" label={about.label} language={about.language} />
        ) : (
          !errors.length && <p className="text-sm text-muted">Generating code…</p>
        )}
        {result?.requirements && result.source && (
          <p className="text-xs text-muted" data-testid="export-requirements">
            <Download size={12} className="mr-1 inline" />
            {target === "js" ? "package.json" : "requirements.txt"}: <span className="font-mono">{result.requirements.join("  ")}</span>
          </p>
        )}
      </div>
    </Dialog>
  );
}
