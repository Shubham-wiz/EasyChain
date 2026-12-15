// The Custom steps page (docs/custom-steps.md): make a step (its form, its code, its tests), test
// it, publish a version, share it with every workspace on the server, and install steps from the
// registry or a .easystep file. Installed steps appear in the Step library like the built-in ones.

import { ArrowLeft, CheckCircle2, Download, FileUp, Loader2, Play, Plus, Puzzle, Share2, Trash2, Upload, XCircle } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api, ApiError, download } from "../lib/api";
import type {
  CaseRunResult,
  CustomStepDetail,
  CustomStepImportPreview,
  CustomStepReview,
  CustomStepsList,
  FormField,
  PackageVersion,
  RegistryPackage,
} from "../lib/types";
import { cn } from "../lib/utils";
import { useCan, useRoleNote } from "../state/auth";
import { useCatalog } from "../state/catalog";
import { colorsFor, iconFor } from "./canvas/stepMeta";
import { renderControl } from "./inspector/fields";
import { InboxLink } from "./TopBar";
import { Badge, Button, Field, Input, Locked, Textarea } from "./ui";

const ID_RE = /^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/;
const FILE_ORDER = ["step.yaml", "step.py", "step.js", "tests.yaml"];
const FILE_HELP: Record<string, string> = {
  "step.yaml": "What the step is: its id, name, version, icon, its form (the settings people fill in), and the Flow Data fields it reads and writes.",
  "step.py": "Its code: run(data, settings) gets the Flow Data and the form's values, and returns the fields to set. It runs like a Code step: in the sandbox, with the network rules.",
  "step.js": "Optional: the same step in JavaScript, for flows exported as LangGraph.js. Without it, those flows export as Python only.",
  "tests.yaml": "Its Test Set. Each case gives settings, inputs and what to expect. A version is published only when they all pass.",
};
const JS_STARTER = `function run(data, settings) {
  // Return the Flow Data fields to set.
  return {};
}
`;

function message(err: unknown): string {
  return err instanceof ApiError ? [err.message, ...err.problems].join(" ") : String(err);
}

function reloadCatalog() {
  void useCatalog.getState().load();
}

function Header() {
  return (
    <header className="sticky top-0 z-10 border-b border-border bg-surface/90 backdrop-blur">
      <div className="mx-auto flex h-14 max-w-5xl items-center gap-3 px-6">
        <Button variant="ghost" size="icon-sm" aria-label="Back" onClick={() => (window.location.hash = "#/")}>
          <ArrowLeft size={16} />
        </Button>
        <Puzzle size={18} className="text-sky-600 dark:text-sky-400" />
        <h1 className="truncate text-base font-semibold">Custom steps</h1>
        <div className="ml-auto flex items-center gap-1">
          <InboxLink />
        </div>
      </div>
    </header>
  );
}

function Status({ note }: { note: { ok: boolean; text: string } | null }) {
  return <span role="status">{note && <Badge tone={note.ok ? "ok" : "danger"}>{note.text}</Badge>}</span>;
}

function Results({ results }: { results: CaseRunResult[] }) {
  return (
    <ul className="space-y-1 text-sm" data-testid="custom-step-results">
      {results.map((r) => (
        <li key={r.name} className="flex items-start gap-1.5">
          {r.passed ? <CheckCircle2 size={14} className="mt-0.5 shrink-0 text-ok" /> : <XCircle size={14} className="mt-0.5 shrink-0 text-danger" />}
          <span>
            {r.name}
            {r.failures.map((f) => (
              <span key={f} className="block text-xs text-danger">
                {f}
              </span>
            ))}
          </span>
        </li>
      ))}
    </ul>
  );
}

/** The step's form, as people will see it in the step's settings (try it out). */
function FormPreview({ form, defaults }: { form: FormField[]; defaults: Record<string, unknown> }) {
  const [values, setValues] = useState<Record<string, unknown>>({ values: defaults });
  useEffect(() => setValues({ values: defaults }), [defaults]);
  if (!form.length) return <p className="text-xs text-muted">This step has no settings.</p>;
  return (
    <div className="space-y-3" data-testid="custom-step-form-preview">
      {form.map((f) => {
        const key = f.key.replace(/^values\./, "");
        const current = (values.values as Record<string, unknown>)[key];
        return (
          <Field key={f.key} label={f.label} help={f.help} example={f.example} htmlFor={`preview-${key}`}>
            {renderControl({
              field: f,
              value: current as never,
              settings: values as never,
              fields: [],
              id: `preview-${key}`,
              onChange: (value) => setValues({ values: { ...(values.values as Record<string, unknown>), [key]: value } }),
            })}
          </Field>
        );
      })}
    </div>
  );
}

function FileTabs({
  files,
  open,
  setOpen,
  onChange,
  readOnly,
}: {
  files: Record<string, string>;
  open: string;
  setOpen: (path: string) => void;
  onChange?: (path: string, text: string) => void;
  readOnly?: boolean;
}) {
  const paths = FILE_ORDER.filter((p) => files[p] != null);
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-1" role="tablist" aria-label="Files">
        {paths.map((path) => (
          <button
            key={path}
            type="button"
            role="tab"
            aria-selected={path === open}
            data-testid={`custom-step-file-${path}`}
            className={cn("rounded-md border px-2 py-0.5 font-mono text-xs", path === open ? "border-accent bg-accent-soft" : "border-border hover:bg-surface-2")}
            onClick={() => setOpen(path)}
          >
            {path}
          </button>
        ))}
      </div>
      {readOnly ? (
        <pre className="max-h-[22rem] overflow-auto rounded-lg border border-border bg-surface-2 p-3 font-mono text-[12px] leading-relaxed" aria-label={`Contents of ${open}`}>
          {files[open] ?? ""}
        </pre>
      ) : (
        <Textarea
          aria-label={`Contents of ${open}`}
          className="min-h-[18rem] font-mono text-[12.5px] leading-relaxed"
          spellCheck={false}
          value={files[open] ?? ""}
          onChange={(e) => onChange?.(open, e.target.value)}
        />
      )}
      <p className="text-xs text-muted">{FILE_HELP[open]}</p>
    </div>
  );
}

function VersionRow({ id, v, onChange, installed }: { id: string; v: PackageVersion; onChange: () => void; installed: boolean }) {
  const canEdit = useCan("editor");
  const canShare = useCan("owner");
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const act = async (what: () => Promise<unknown>, done: string) => {
    try {
      await what();
      setNote({ ok: true, text: done });
      reloadCatalog();
      onChange();
    } catch (err) {
      setNote({ ok: false, text: message(err) });
    }
  };
  return (
    <li className="flex flex-wrap items-center gap-2 py-1.5 text-sm" data-testid={`custom-step-version-${v.version}`}>
      <span className="font-mono font-medium">{v.version}</span>
      {v.source === "imported" ? <Badge>Imported</Badge> : v.tests && <Badge tone="ok">{`${v.tests.passed}/${v.tests.total} tests passed`}</Badge>}
      {v.shared && <Badge tone="accent">Shared with every workspace</Badge>}
      {installed && <Badge>Installed here</Badge>}
      <span className="ml-auto flex items-center gap-1">
        {canShare && (
          <Button size="sm" variant="outline" data-testid={`share-${v.version}`} onClick={() => void act(() => api.shareCustomStep(id, v.version, !v.shared), v.shared ? "No longer shared." : "Shared.")}>
            <Share2 size={12} /> {v.shared ? "Stop sharing" : "Share with every workspace"}
          </Button>
        )}
        {canEdit && !installed && (
          <Button size="sm" variant="outline" onClick={() => void act(() => api.installCustomStep(id, v.version), "Installed.")}>
            Install
          </Button>
        )}
        <Button
          size="icon-sm"
          variant="ghost"
          aria-label={`Download ${id} ${v.version}`}
          onClick={() => void api.customStepFile(id, v.version).then((blob) => download(blob, `${id}-${v.version}.easystep`))}
        >
          <Download size={13} />
        </Button>
      </span>
      <Status note={note} />
    </li>
  );
}

/** A package of this workspace: its files, its tests, publishing and its versions. */
function PackageEditor({ id, onChange }: { id: string; onChange: () => void }) {
  const [detail, setDetail] = useState<CustomStepDetail | null>(null);
  const [files, setFiles] = useState<Record<string, string>>({});
  const [open, setOpen] = useState("step.yaml");
  const [results, setResults] = useState<CaseRunResult[] | null>(null);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const [problems, setProblems] = useState<string[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const canEdit = useCan("editor");
  const cantEdit = useRoleNote("editor", "change custom steps");

  useEffect(() => {
    api
      .customStep(id)
      .then((d) => {
        setDetail(d);
        setFiles(d.files);
        setProblems(d.problems);
      })
      .catch((err) => setNote({ ok: false, text: message(err) }));
  }, [id, reload]);

  if (!detail) return note ? <p className="text-sm text-danger">{note.text}</p> : <Loader2 className="animate-spin text-muted" size={18} />;
  const version = detail.package.manifest.version;
  const run = async (what: string, action: () => Promise<void>) => {
    setBusy(what);
    setNote(null);
    try {
      await action();
    } catch (err) {
      setNote({ ok: false, text: err instanceof ApiError ? err.message : String(err) });
      if (err instanceof ApiError) {
        setProblems(err.problems);
        const failed = err.body.results as CaseRunResult[] | undefined;
        if (failed) setResults(failed);
      }
    } finally {
      setBusy(null);
    }
  };
  const save = () =>
    run("save", async () => {
      const saved = await api.saveCustomStep(id, files);
      setFiles(saved.files);
      setProblems(saved.problems);
      setDetail({ ...detail, package: saved.package, form: saved.form, defaults: saved.defaults, files: saved.files, problems: saved.problems });
      setNote({ ok: true, text: "Saved." });
      onChange();
    });
  const test = (target: "python" | "js") =>
    run(`test-${target}`, async () => {
      const done = await api.testCustomStep(id, files, target);
      setResults(done.results);
      setProblems([]);
      setNote({ ok: done.passed === done.total, text: `${done.passed}/${done.total} passed${target === "js" ? " (JavaScript)" : ""}.` });
    });
  const publish = () =>
    run("publish", async () => {
      const done = await api.publishCustomStep(id, files);
      setResults(null);
      setNote({ ok: true, text: `Published ${done.version} (${done.tests.passed}/${done.tests.total} tests passed). It is in this workspace's Step library.` });
      reloadCatalog();
      setReload((n) => n + 1);
      onChange();
    });
  const remove = () =>
    run("delete", async () => {
      await api.deleteCustomStep(id);
      window.location.hash = "#/steps";
      onChange();
    });

  return (
    <section className="space-y-4 rounded-xl border border-border bg-surface p-4" aria-label="Custom step" data-testid="custom-step-editor">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-lg font-semibold">{detail.name}</h2>
        <span className="font-mono text-sm text-muted">{id}</span>
        <Badge>{`draft ${version}`}</Badge>
      </div>
      {!canEdit && (
        <p className="text-xs text-muted" role="note">
          {cantEdit}
        </p>
      )}
      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_18rem]">
        <Locked locked={!canEdit} className="space-y-3">
          <FileTabs files={files} open={open} setOpen={setOpen} onChange={(path, text) => setFiles({ ...files, [path]: text })} />
          {files["step.js"] == null && (
            <Button size="sm" variant="ghost" onClick={() => (setFiles({ ...files, "step.js": JS_STARTER }), setOpen("step.js"))}>
              <Plus size={12} /> Add JavaScript (for LangGraph.js exports)
            </Button>
          )}
          {problems.length > 0 && (
            <ul className="space-y-0.5 rounded-lg border border-danger/30 bg-danger/5 p-2 text-xs text-danger" data-testid="custom-step-problems">
              {problems.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          )}
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="outline" onClick={() => void save()} disabled={!!busy} data-testid="save-custom-step">
              {busy === "save" && <Loader2 size={13} className="animate-spin" />} Save
            </Button>
            <Button variant="outline" onClick={() => void test("python")} disabled={!!busy} data-testid="test-custom-step">
              {busy === "test-python" ? <Loader2 size={13} className="animate-spin" /> : <Play size={13} />} Run the tests
            </Button>
            {files["step.js"] != null && (
              <Button variant="ghost" onClick={() => void test("js")} disabled={!!busy}>
                {busy === "test-js" ? <Loader2 size={13} className="animate-spin" /> : <Play size={13} />} Test the JavaScript
              </Button>
            )}
            <Button variant="primary" onClick={() => void publish()} disabled={!!busy} data-testid="publish-custom-step">
              {busy === "publish" && <Loader2 size={13} className="animate-spin" />} Publish {version}
            </Button>
            <Status note={note} />
          </div>
          {results && <Results results={results} />}
        </Locked>
        <aside className="space-y-3">
          <h3 className="text-sm font-semibold">Its form</h3>
          <p className="text-xs text-muted">What people fill in when they add the step (from step.yaml, as last saved).</p>
          <FormPreview form={detail.form} defaults={detail.defaults.values} />
        </aside>
      </div>
      <div>
        <h3 className="text-sm font-semibold">Versions</h3>
        {detail.versions.length ? (
          <ul className="divide-y divide-border">
            {detail.versions.map((v) => (
              <VersionRow key={v.version} id={id} v={v} installed={detail.installed.includes(v.version)} onChange={() => setReload((n) => n + 1)} />
            ))}
          </ul>
        ) : (
          <p className="text-xs text-muted">Nothing published yet. Publishing runs the tests, freezes the version and installs it in this workspace.</p>
        )}
        {detail.flows.length > 0 && (
          <p className="mt-2 text-xs text-muted">
            Used by {detail.flows.map((f) => `“${f.name}” (${f.versions.join(", ")})`).join(", ")}.
          </p>
        )}
      </div>
      {canEdit && (
        <Button variant="ghost" size="sm" onClick={() => void remove()} disabled={!!busy}>
          <Trash2 size={12} /> Delete this custom step
        </Button>
      )}
    </section>
  );
}

/** A version from the registry or a file, reviewed before it is installed: its code, what it
 * reads and writes, what it needs. Nothing runs until a flow uses it. */
function Review({ review }: { review: CustomStepReview | CustomStepImportPreview }) {
  const [open, setOpen] = useState("step.py");
  return (
    <div className="space-y-3">
      <dl className="grid grid-cols-[8rem_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
        <dt className="text-muted">Reads</dt>
        <dd className="font-mono">{review.reads.join(", ") || "nothing"}</dd>
        <dt className="text-muted">Sets</dt>
        <dd className="font-mono">{review.writes.join(", ") || "nothing"}</dd>
        <dt className="text-muted">Network</dt>
        <dd>{review.network ? "Uses the network (within this server's network rules)" : "No network"}</dd>
        {review.side_effect && (
          <>
            <dt className="text-muted">Changes things</dt>
            <dd>Yes: it runs at most once per run</dd>
          </>
        )}
        {review.requirements.length > 0 && (
          <>
            <dt className="text-muted">Packages</dt>
            <dd className="font-mono">{review.requirements.join(", ")}</dd>
          </>
        )}
        <dt className="text-muted">JavaScript</dt>
        <dd>{review.has_js ? "Yes" : "No (flows using it export as Python only)"}</dd>
      </dl>
      {review.problems.length > 0 && (
        <ul className="space-y-0.5 text-xs text-danger">
          {review.problems.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      )}
      <FileTabs files={review.files} open={open} setOpen={setOpen} readOnly />
    </div>
  );
}

function RegistryReview({ id, version, onChange }: { id: string; version: string; onChange: () => void }) {
  const [review, setReview] = useState<CustomStepReview | null>(null);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const canEdit = useCan("editor");
  useEffect(() => {
    setReview(null);
    api
      .customStepVersion(id, version)
      .then(setReview)
      .catch((err) => setNote({ ok: false, text: message(err) }));
  }, [id, version]);
  if (!review) return note ? <p className="text-sm text-danger">{note.text}</p> : <Loader2 className="animate-spin text-muted" size={18} />;
  const install = async () => {
    setBusy(true);
    try {
      await api.installCustomStep(id, version);
      setReview({ ...review, installed: true });
      setNote({ ok: true, text: "Installed. It is in the Step library now." });
      reloadCatalog();
      onChange();
    } catch (err) {
      setNote({ ok: false, text: message(err) });
    } finally {
      setBusy(false);
    }
  };
  return (
    <section className="space-y-3 rounded-xl border border-border bg-surface p-4" aria-label="Review a custom step" data-testid="custom-step-review">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-lg font-semibold">{review.name}</h2>
        <Badge>{review.version}</Badge>
        {review.registry && <span className="text-sm text-muted">from {review.registry.workspace_name}</span>}
        {review.registry?.tests && <Badge tone="ok">{`${review.registry.tests.passed}/${review.registry.tests.total} tests passed`}</Badge>}
        {review.installed && <Badge>Installed here</Badge>}
      </div>
      <p className="text-sm text-muted">{review.description}</p>
      <p className="text-xs text-muted">
        Read its code before you install it. Installing only copies it into this workspace; it runs when a flow uses it, in the sandbox like a Code step.
      </p>
      <Review review={review} />
      <div className="flex flex-wrap items-center gap-2">
        {canEdit && !review.installed && (
          <Button variant="primary" onClick={() => void install()} disabled={busy} data-testid="install-custom-step">
            {busy && <Loader2 size={13} className="animate-spin" />} Install {review.version}
          </Button>
        )}
        <Status note={note} />
      </div>
    </section>
  );
}

function ImportFile({ onChange }: { onChange: () => void }) {
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<CustomStepImportPreview | null>(null);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const choose = async (chosen: File | undefined) => {
    if (!chosen) return;
    setFile(chosen);
    setNote(null);
    try {
      setPreview(await api.previewCustomStepFile(chosen));
    } catch (err) {
      setPreview(null);
      setNote({ ok: false, text: message(err) });
    }
  };
  const confirm = async () => {
    if (!file) return;
    try {
      const done = await api.importCustomStepFile(file);
      setNote({ ok: true, text: `Imported ${done.id} ${done.version}; it is installed here.` });
      setPreview(null);
      reloadCatalog();
      onChange();
    } catch (err) {
      setNote({ ok: false, text: message(err) });
    }
  };
  return (
    <>
      <input ref={input} type="file" accept=".easystep,.zip" className="hidden" data-testid="custom-step-file" onChange={(e) => void choose(e.target.files?.[0])} />
      <Button variant="outline" onClick={() => input.current?.click()}>
        <Upload size={14} /> Import a .easystep file
      </Button>
      <Status note={note} />
      {preview && (
        <section className="basis-full space-y-3 rounded-xl border border-border bg-surface p-4" aria-label="Import a custom step">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-lg font-semibold">{preview.name}</h2>
            <Badge>{preview.version}</Badge>
            <span className="font-mono text-sm text-muted">{preview.id}</span>
          </div>
          <p className={cn("text-sm", preview.can_import ? "text-muted" : "text-danger")}>{preview.message}</p>
          <Review review={preview} />
          <div className="flex gap-2">
            {preview.can_import && (
              <Button variant="primary" onClick={() => void confirm()}>
                <FileUp size={13} /> Import and install
              </Button>
            )}
            <Button variant="ghost" onClick={() => setPreview(null)}>
              Cancel
            </Button>
          </div>
        </section>
      )}
    </>
  );
}

function NewStep({ onMade }: { onMade: () => void }) {
  const [id, setId] = useState("");
  const [name, setName] = useState("");
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const problem = id && !ID_RE.test(id) ? "Lowercase letters, digits and dashes, starting with a letter, like word-count." : null;
  const make = async () => {
    try {
      await api.createCustomStep(id, name);
      onMade();
      window.location.hash = `#/steps/${id}`;
    } catch (err) {
      setNote({ ok: false, text: message(err) });
    }
  };
  return (
    <form
      className="flex basis-full flex-wrap items-end gap-2 rounded-xl border border-border bg-surface p-4"
      onSubmit={(e) => {
        e.preventDefault();
        void make();
      }}
    >
      <Field label="Id" htmlFor="custom-step-id" help="Unique on this server; flows name it. It can't change later." issue={problem ? { level: "error", message: problem } : null}>
        <Input id="custom-step-id" className="w-56 font-mono" placeholder="word-count" value={id} onChange={(e) => setId(e.target.value.toLowerCase().replace(/[\s_]+/g, "-"))} />
      </Field>
      <Field label="Name" htmlFor="custom-step-name" help="What the Step library shows.">
        <Input id="custom-step-name" className="w-56" placeholder="Word count" value={name} onChange={(e) => setName(e.target.value)} />
      </Field>
      <Button variant="primary" type="submit" disabled={!id || !!problem} data-testid="create-custom-step">
        Make it
      </Button>
      <Status note={note} />
      <p className="basis-full text-xs text-muted">It starts as a working example (it counts words) with two test cases: change it from there.</p>
    </form>
  );
}

function StepChip({ icon, category }: { icon?: string; category?: string }) {
  const Icon = iconFor(icon);
  return (
    <span className={cn("flex h-7 w-7 shrink-0 items-center justify-center rounded-lg", colorsFor(category).chip)}>
      <Icon size={14} />
    </span>
  );
}

export function CustomSteps({ id }: { id: string | null }) {
  const [list, setList] = useState<CustomStepsList | null>(null);
  const [registry, setRegistry] = useState<RegistryPackage[]>([]);
  const [making, setMaking] = useState(false);
  const [version, setVersion] = useState(0);
  const [reviewing, setReviewing] = useState<{ id: string; version: string } | null>(null);
  const canEdit = useCan("editor");
  const refresh = () => setVersion((n) => n + 1);

  useEffect(() => {
    api.customSteps().then(setList).catch(() => setList({ workspace: "", packages: [], installed: [] }));
    api.customStepRegistry().then(setRegistry).catch(() => setRegistry([]));
  }, [version]);

  const own = list?.packages.some((p) => p.id === id);
  const shared = registry.find((p) => p.id === id);
  const review = reviewing ?? (id && !own && shared ? { id, version: shared.versions.at(-1)!.version } : null);

  return (
    <div className="h-full overflow-y-auto">
      <Header />
      <main className="mx-auto max-w-5xl space-y-6 px-6 py-8">
        <div className="max-w-2xl space-y-1">
          <h2 className="text-xl font-semibold">Custom steps</h2>
          <p className="text-sm text-muted">
            A step of your own: a form, Python code (and JavaScript, if you like) and tests, packaged and versioned. Publish it here, share it with every
            workspace on this server, or pass it on as a .easystep file. Installed steps are in the Step library with the built-in ones, and a flow keeps
            the version it was built with until you update it.
          </p>
        </div>
        {canEdit && (
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" onClick={() => setMaking(!making)} data-testid="new-custom-step">
              <Plus size={14} /> New custom step
            </Button>
            <ImportFile onChange={refresh} />
            {making && <NewStep onMade={refresh} />}
          </div>
        )}
        {id && own && <PackageEditor key={id} id={id} onChange={refresh} />}
        {review && <RegistryReview id={review.id} version={review.version} onChange={refresh} />}
        {id && list && !own && !shared && (
          <p className="text-sm text-muted">
            {list.installed.some((i) => i.id === id)
              ? `“${id}” is installed here (below), but it was made in another workspace and isn't shared on this server.`
              : `This workspace has no custom step called “${id}”, and it isn't shared on this server. Import its .easystep file to install it.`}
          </p>
        )}

        <section className="space-y-2">
          <h3 className="text-sm font-semibold">Made in this workspace</h3>
          {!list && <Loader2 className="animate-spin text-muted" size={18} />}
          {list && !list.packages.length && <p className="text-sm text-muted">None yet.</p>}
          <ul className="grid gap-3 sm:grid-cols-2" data-testid="custom-steps-own">
            {list?.packages.map((p) => (
              <li key={p.id}>
                <a href={`#/steps/${p.id}`} className={cn("flex gap-3 rounded-xl border bg-surface p-4 shadow-sm hover:border-accent", p.id === id ? "border-accent" : "border-border")}>
                  <StepChip icon={p.icon} />
                  <span className="min-w-0 space-y-1">
                    <span className="block font-medium">{p.name}</span>
                    <span className="block font-mono text-xs text-muted">{p.id}</span>
                    <span className="block text-xs text-faint">
                      {p.versions.length ? `Published: ${p.versions.map((v) => v.version + (v.shared ? " (shared)" : "")).join(", ")}` : "Not published yet"}
                    </span>
                  </span>
                </a>
              </li>
            ))}
          </ul>
        </section>

        <section className="space-y-2">
          <h3 className="text-sm font-semibold">Installed here</h3>
          {list && !list.installed.length && <p className="text-sm text-muted">Nothing installed yet. Install a step from the registry below, or import a file.</p>}
          <ul className="divide-y divide-border rounded-xl border border-border bg-surface" data-testid="custom-steps-installed">
            {list?.installed.map((step) => (
              <InstalledRow key={`${step.id}@${step.version}`} step={step} onChange={refresh} />
            ))}
          </ul>
        </section>

        <section className="space-y-2">
          <h3 className="text-sm font-semibold">Shared on this server</h3>
          {!registry.length && <p className="text-sm text-muted">No workspace has shared a custom step yet.</p>}
          <ul className="grid gap-3 sm:grid-cols-2" data-testid="custom-steps-registry">
            {registry.map((p) => (
              <li key={p.id} className="space-y-2 rounded-xl border border-border bg-surface p-4 shadow-sm">
                <div className="flex gap-3">
                  <StepChip icon={p.icon} category={p.category} />
                  <span className="min-w-0 space-y-1">
                    <span className="block font-medium">{p.name}</span>
                    <span className="block text-xs text-muted">
                      <span className="font-mono">{p.id}</span> · from {p.workspace_name}
                    </span>
                  </span>
                </div>
                <p className="line-clamp-2 text-sm text-muted">{p.description}</p>
                <div className="flex flex-wrap gap-1">
                  {p.versions.map((v) => (
                    <Button
                      key={v.version}
                      size="sm"
                      variant={v.installed ? "ghost" : "outline"}
                      data-testid={`review-${p.id}-${v.version}`}
                      onClick={() => setReviewing({ id: p.id, version: v.version })}
                    >
                      {v.version}
                      {v.installed ? " · installed" : " · review"}
                    </Button>
                  ))}
                </div>
              </li>
            ))}
          </ul>
        </section>
      </main>
    </div>
  );
}

function InstalledRow({ step, onChange }: { step: CustomStepsList["installed"][number]; onChange: () => void }) {
  const canEdit = useCan("editor");
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const remove = async () => {
    try {
      await api.uninstallCustomStep(step.id, step.version);
      reloadCatalog();
      onChange();
    } catch (err) {
      setNote({ ok: false, text: message(err) });
    }
  };
  return (
    <li className="flex flex-wrap items-center gap-3 px-4 py-2.5 text-sm">
      <StepChip icon={step.icon} category={step.category} />
      <span className="min-w-0">
        <span className="block font-medium">{step.name ?? step.id}</span>
        <span className="block font-mono text-xs text-muted">
          {step.id} {step.version}
        </span>
      </span>
      {step.problem && <span className="text-xs text-danger">{step.problem}</span>}
      {step.flows && step.flows.length > 0 && <span className="text-xs text-muted">Used by {step.flows.map((f) => `“${f.name}”`).join(", ")}</span>}
      <span className="ml-auto flex items-center gap-1">
        <Button
          size="icon-sm"
          variant="ghost"
          aria-label={`Download ${step.id} ${step.version}`}
          onClick={() => void api.customStepFile(step.id, step.version).then((blob) => download(blob, `${step.id}-${step.version}.easystep`))}
        >
          <Download size={13} />
        </Button>
        {canEdit && (
          <Button size="sm" variant="ghost" onClick={() => void remove()} disabled={!!step.flows?.length} title={step.flows?.length ? "A flow uses it" : undefined}>
            <Trash2 size={12} /> Remove
          </Button>
        )}
      </span>
      <Status note={note} />
    </li>
  );
}

export function CustomStepsLink() {
  return (
    <a href="#/steps" className="flex h-8 items-center gap-1 rounded-md px-2 text-sm text-muted hover:bg-surface-2 hover:text-text" data-testid="custom-steps-link">
      <Puzzle size={15} />
      <span className="hidden md:inline">Custom steps</span>
    </a>
  );
}
