// Loaded lazily: Monaco is large, and most of the app doesn't need it.
import { Editor, loader, type OnMount } from "@monaco-editor/react";
import * as monaco from "monaco-editor/esm/vs/editor/editor.api";
import "monaco-editor/esm/vs/editor/editor.all.js";
import "monaco-editor/esm/vs/basic-languages/python/python.contribution";
import "monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution";
import EditorWorker from "monaco-editor/esm/vs/editor/editor.worker?worker";
import { useEffect, useLayoutEffect, useRef } from "react";
import { textChange } from "../lib/collab/model";
import { flowDataCompletions } from "../lib/completions";
import { useCheck } from "../state/check";
import { useFlow } from "../state/flow";
import { useUi } from "../state/ui";

self.MonacoEnvironment = { getWorker: () => new EditorWorker() };
loader.config({ monaco });

let completionsRegistered = false;

/** Suggest data["field"] for every Flow Data field while writing Code steps. */
function registerFlowDataCompletions() {
  if (completionsRegistered) return;
  completionsRegistered = true;
  monaco.languages.registerCompletionItemProvider("python", {
    triggerCharacters: ['"', "'", "[", "("],
    provideCompletionItems(model, position) {
      const line = model.getLineContent(position.lineNumber);
      const fields = useCheck.getState().analysis?.fields ?? [];
      const found = flowDataCompletions(line.slice(0, position.column - 1), line.slice(position.column - 1), fields);
      return {
        suggestions: found.map(({ field: f, label, before, after }) => ({
          label,
          kind: monaco.languages.CompletionItemKind.Field,
          detail: `Flow Data · ${f.type}`,
          documentation: f.description || `Set by ${f.written_by.join(", ") || "Input"}`,
          insertText: label,
          range: {
            startLineNumber: position.lineNumber,
            endLineNumber: position.lineNumber,
            startColumn: position.column - before,
            endColumn: position.column + after,
          },
        })),
      };
    },
  });
}

export default function MonacoEditor({
  value,
  onChange,
  language = "python",
  readOnly = false,
  height = "100%",
  label,
}: {
  value: string;
  onChange?: (value: string) => void;
  language?: string;
  readOnly?: boolean;
  height?: string | number;
  label?: string;
}) {
  const theme = useUi((s) => s.theme);
  // A role that can't change flows sees code it can't edit.
  const locked = useFlow((s) => s.readOnly) || readOnly;
  useEffect(registerFlowDataCompletions, []);
  const editorRef = useRef<monaco.editor.IStandaloneCodeEditor | null>(null);
  const changingHere = useRef(false);
  const onMount: OnMount = (editor) => {
    editorRef.current = editor;
    editor.getDomNode()?.setAttribute("aria-label", label ?? "Code editor");
  };
  // Someone else changed the code (or Undo did): change only what differs, so the cursor and
  // the selection stay where they are (instead of the whole text being replaced).
  useLayoutEffect(() => {
    const editor = editorRef.current;
    const model = editor?.getModel();
    if (!editor || !model) return;
    const current = model.getValue();
    if (current === value) return;
    const [start, end, inserted] = textChange(current, value);
    const from = model.getPositionAt(start);
    const to = model.getPositionAt(end);
    changingHere.current = true;
    try {
      editor.executeEdits("easychain", [
        { range: new monaco.Range(from.lineNumber, from.column, to.lineNumber, to.column), text: inserted },
      ]);
    } finally {
      changingHere.current = false;
    }
  }, [value]);
  return (
    <Editor
      height={height}
      language={language}
      value={value}
      theme={theme === "dark" ? "vs-dark" : "vs"}
      onChange={(v) => {
        if (!changingHere.current) onChange?.(v ?? "");
      }}
      onMount={onMount}
      options={{
        readOnly: locked,
        minimap: { enabled: false },
        fontSize: 12.5,
        lineNumbers: readOnly ? "on" : "on",
        scrollBeyondLastLine: false,
        wordWrap: "on",
        tabSize: 4,
        automaticLayout: true,
        renderLineHighlight: readOnly ? "none" : "line",
        padding: { top: 8, bottom: 8 },
      }}
    />
  );
}
