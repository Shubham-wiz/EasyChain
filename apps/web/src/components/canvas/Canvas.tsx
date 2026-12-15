import {
  Background,
  BackgroundVariant,
  Controls,
  MarkerType,
  MiniMap,
  ReactFlow,
  applyEdgeChanges,
  applyNodeChanges,
  useReactFlow,
  type Connection as RFConnection,
  type Edge,
  type EdgeChange,
  type FinalConnectionState,
  type Node,
  type NodeChange,
  type OnSelectionChangeParams,
} from "@xyflow/react";
import { MousePointerClick, Sparkles } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  addHelper,
  addStep,
  addTool,
  canAddHelper,
  canAddTool,
  canConnect,
  clone,
  connect,
  createStep,
  EACH_ITEM,
  getStep,
  HAS_TOOLS,
  hasExits,
  moveSteps,
  removeConnection,
  removeHelper,
  removeSteps,
  removeTool,
  NODE_WIDTH,
} from "../../lib/spec";
import type { Connection, FlowSpec, Position } from "../../lib/types";
import { entryKey, findStepInfo, inPalette, useCatalog } from "../../state/catalog";
import { useCheck } from "../../state/check";
import { useCopilot } from "../../state/copilot";
import { useFlow } from "../../state/flow";
import { movePointer } from "../../state/live";
import { useRun } from "../../state/run";
import { useUi } from "../../state/ui";
import { RemotePointers } from "../collab/Presence";
import { FlowEdge } from "./FlowEdge";
import { NoteNode } from "./NoteNode";
import { DecisionNode, StepNode } from "./StepNode";
import { colorsFor, iconFor } from "./stepMeta";

const nodeTypes = { step: StepNode, decision: DecisionNode, note: NoteNode };
const edgeTypes = { flow: FlowEdge };

export const STEP_MIME = "application/easychain-step";

export function edgeId(c: Connection): string {
  return `${c.from}->${c.to}${c.exit != null ? `:${c.exit}` : ""}`;
}

function syncNodes(prev: Node[], spec: FlowSpec, selected: Set<string>): Node[] {
  const byId = new Map(prev.map((n) => [n.id, n]));
  const out: Node[] = [];
  spec.steps.forEach((step, i) => {
    const position = spec.canvas.steps[step.id] ?? { x: (i % 5) * (NODE_WIDTH + 60), y: Math.floor(i / 5) * 160 };
    const type = hasExits(step) ? "decision" : "step";
    const old = byId.get(step.id);
    const isSelected = selected.has(step.id);
    if (old && old.type === type && old.position.x === position.x && old.position.y === position.y && !!old.selected === isSelected && !old.dragging) {
      out.push(old);
    } else {
      out.push({ ...(old ?? {}), id: step.id, type, position, data: {}, selected: isSelected, dragging: false });
    }
  });
  for (const note of spec.canvas.notes ?? []) {
    const id = `note:${note.id}`;
    const old = byId.get(id);
    out.push({
      ...(old ?? {}),
      id,
      type: "note",
      position: { x: note.x, y: note.y },
      data: {},
      style: { width: note.width, height: note.height },
      zIndex: -1,
      selected: old?.selected ?? false,
    });
  }
  return out;
}

function syncEdges(prev: Edge[], spec: FlowSpec): Edge[] {
  const selected = new Set(prev.filter((e) => e.selected).map((e) => e.id));
  const edges: Edge[] = spec.connections
    .filter((c) => getStep(spec, c.from) && getStep(spec, c.to))
    .map((c) => {
      const source = getStep(spec, c.from)!;
      const id = edgeId(c);
      const exits = hasExits(source);
      return {
        id,
        source: c.from,
        target: c.to,
        sourceHandle: exits && c.exit != null ? `exit:${c.exit}` : null,
        type: "flow",
        data: { exit: exits ? c.exit : null },
        markerEnd: { type: MarkerType.ArrowClosed, width: 16, height: 16 },
        selected: selected.has(id),
      };
    });
  // Agent tools: dashed lines from each tool step up into the agent's Tools handle (an
  // Agent's, a Deep Agent's or a Helper's).
  for (const step of spec.steps) {
    if (!HAS_TOOLS.has(step.type)) continue;
    for (const toolId of (step.settings.tools ?? []) as string[]) {
      if (!getStep(spec, toolId)) continue;
      const id = `tool:${toolId}->${step.id}`;
      edges.push({
        id,
        source: toolId,
        target: step.id,
        sourceHandle: "as-tool",
        targetHandle: "tools",
        type: "flow",
        data: { tool: true, label: "tool" },
        style: { strokeDasharray: "5 4" },
        selected: selected.has(id),
      });
    }
  }
  // Helpers: dotted lines from each Helper up into its Deep Agent's Helpers handle.
  for (const step of spec.steps) {
    if (step.type !== "deep_agent") continue;
    for (const helperId of (step.settings.helpers ?? []) as string[]) {
      if (getStep(spec, helperId)?.type !== "helper") continue;
      const id = `helper:${helperId}->${step.id}`;
      edges.push({
        id,
        source: helperId,
        target: step.id,
        sourceHandle: "as-helper",
        targetHandle: "helpers",
        type: "flow",
        data: { tool: true, label: "helper" },
        style: { strokeDasharray: "2 4" },
        selected: selected.has(id),
      });
    }
  }
  // For Each: each item's result goes back to the For Each (drawn, not editable).
  for (const c of spec.connections) {
    if (c.exit !== EACH_ITEM || !getStep(spec, c.to)) continue;
    edges.push({
      id: `results:${c.to}->${c.from}`,
      source: c.to,
      target: c.from,
      targetHandle: "results",
      type: "flow",
      data: { virtual: true, label: "results" },
      selectable: false,
      deletable: false,
      focusable: false,
      style: { strokeDasharray: "4 4" },
    });
  }
  return edges;
}

interface QuickAdd {
  screen: { x: number; y: number };
  flow: Position;
  from?: { step: string; exit: string | null };
}

export function Canvas() {
  const flowSpec = useFlow((s) => s.spec)!;
  // While the copilot's proposal is open, the canvas shows it, and nothing can be edited.
  const preview = useCopilot((s) => s.preview);
  const previewing = preview != null;
  // A role that can't change flows can look and select (to inspect), not move or connect.
  const readOnly = useFlow((s) => s.readOnly);
  const locked = previewing || readOnly;
  const spec = preview ?? flowSpec;
  const apply = useFlow((s) => s.apply);
  const selected = useUi((s) => s.selected);
  const select = useUi((s) => s.select);
  const theme = useUi((s) => s.theme);
  const mode = useUi((s) => s.mode);
  const catalog = useCatalog((s) => s.catalog);
  const fields = useCheck((s) => s.analysis?.fields);
  const { screenToFlowPosition, fitView } = useReactFlow();
  const [nodes, setNodes] = useState<Node[]>([]);
  const [edges, setEdges] = useState<Edge[]>([]);
  const [quickAdd, setQuickAdd] = useState<QuickAdd | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const wrapper = useRef<HTMLDivElement>(null);

  const selectedSet = useMemo(() => new Set(selected), [selected]);
  useEffect(() => setNodes((prev) => syncNodes(prev, spec, selectedSet)), [spec, selectedSet]);
  useEffect(() => setEdges((prev) => syncEdges(prev, spec)), [spec]);

  // Show the whole proposal when one opens.
  useEffect(() => {
    if (!previewing) return;
    const t = setTimeout(() => void fitView({ padding: 0.12, maxZoom: 1.1, duration: 250 }), 50);
    return () => clearTimeout(t);
  }, [previewing, fitView]);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3500);
    return () => clearTimeout(t);
  }, [toast]);

  const onNodesChange = useCallback((changes: NodeChange[]) => setNodes((nds) => applyNodeChanges(changes, nds)), []);
  const onEdgesChange = useCallback((changes: EdgeChange[]) => setEdges((eds) => applyEdgeChanges(changes, eds)), []);

  const onNodeDragStop = useCallback(
    (_: unknown, __: Node, dragged: Node[]) => {
      const steps: Record<string, Position> = {};
      const notes: Record<string, Position> = {};
      for (const n of dragged) {
        if (n.id.startsWith("note:")) notes[n.id.slice(5)] = n.position;
        else steps[n.id] = n.position;
      }
      apply((s) => {
        let next = moveSteps(s, steps);
        if (Object.keys(notes).length) {
          next = clone(next);
          for (const note of next.canvas.notes) {
            const p = notes[note.id];
            if (p) Object.assign(note, { x: Math.round(p.x), y: Math.round(p.y) });
          }
        }
        return next;
      });
    },
    [apply],
  );

  const onSelectionChange = useCallback(
    ({ nodes: sel }: OnSelectionChangeParams) => select(sel.filter((n) => !n.id.startsWith("note:")).map((n) => n.id)),
    [select],
  );

  // One handler for steps, notes and connections deleted together (a connected step and its
  // connections), so that the deletion is one undo step.
  const onDelete = useCallback(
    ({ nodes: deletedNodes, edges: deletedEdges }: { nodes: Node[]; edges: Edge[] }) => {
      const steps = deletedNodes.filter((n) => !n.id.startsWith("note:")).map((n) => n.id);
      const notes = new Set(deletedNodes.filter((n) => n.id.startsWith("note:")).map((n) => n.id.slice(5)));
      apply((s) => {
        let next = s;
        for (const e of deletedEdges.filter((x) => !x.id.startsWith("results:"))) {
          if (e.id.startsWith("tool:")) {
            next = removeTool(next, e.target, e.source);
            continue;
          }
          if (e.id.startsWith("helper:")) {
            next = removeHelper(next, e.target, e.source);
            continue;
          }
          const exit = e.sourceHandle?.startsWith("exit:") ? e.sourceHandle.slice(5) : null;
          next = removeConnection(next, { from: e.source, to: e.target, exit });
        }
        if (steps.length) next = removeSteps(next, steps);
        if (notes.size) {
          next = clone(next);
          next.canvas.notes = next.canvas.notes.filter((n) => !notes.has(n.id));
        }
        return next;
      });
      if (deletedNodes.length) select([]);
    },
    [apply, select],
  );

  const exitOf = (handle: string | null | undefined) => (handle?.startsWith("exit:") ? handle.slice(5) : null);

  const onConnect = useCallback(
    (c: RFConnection) =>
      apply((s) =>
        c.targetHandle === "tools"
          ? addTool(s, c.target, c.source)
          : c.targetHandle === "helpers"
            ? addHelper(s, c.target, c.source)
            : connect(s, c.source, c.target, exitOf(c.sourceHandle)),
      ),
    [apply],
  );

  const reasonFor = useCallback(
    (source: string, target: string, sourceHandle: string | null | undefined, targetHandle: string | null | undefined) =>
      targetHandle === "helpers" || sourceHandle === "as-helper"
        ? targetHandle === "helpers" && sourceHandle === "as-helper"
          ? canAddHelper(spec, source, target)
          : "Connect a Helper's top handle to a Deep Agent's Helpers handle (at the bottom of the Deep Agent)."
        : targetHandle === "tools" || sourceHandle === "as-tool"
          ? targetHandle === "tools"
            ? canAddTool(spec, source, target)
            : "Connect a tool to an Agent's Tools handle (at the bottom of the agent)."
          : canConnect(spec, source, target, exitOf(sourceHandle)),
    [spec],
  );

  const isValidConnection = useCallback(
    (c: RFConnection | Edge) => reasonFor(c.source, c.target, c.sourceHandle, c.targetHandle) === null,
    [reasonFor],
  );

  const onConnectEnd = useCallback(
    (event: MouseEvent | TouchEvent, state: FinalConnectionState) => {
      if (state.isValid || !state.fromNode) return;
      if (state.toNode) {
        const reason = reasonFor(state.fromNode.id, state.toNode.id, state.fromHandle?.id, state.toHandle?.id);
        if (reason) setToast(reason);
        return;
      }
      if (["as-tool", "tools", "as-helper", "helpers"].includes(state.fromHandle?.id ?? "")) return;
      // Dropped on empty canvas: offer to add a step there, already connected.
      const point = "changedTouches" in event ? event.changedTouches[0] : event;
      const rect = wrapper.current?.getBoundingClientRect();
      setQuickAdd({
        screen: { x: point.clientX - (rect?.left ?? 0), y: point.clientY - (rect?.top ?? 0) },
        flow: screenToFlowPosition({ x: point.clientX, y: point.clientY - 40 }),
        from: { step: state.fromNode.id, exit: exitOf(state.fromHandle?.id) },
      });
    },
    [reasonFor, screenToFlowPosition],
  );

  const addAt = useCallback(
    (type: string, position: Position, from?: { step: string; exit: string | null }) => {
      const info = findStepInfo(catalog?.steps, type);
      if (!info) return;
      const step = createStep(info, useFlow.getState().spec!, fields?.map((f) => f.name));
      apply((s) => addStep(s, step, position, from));
      select([step.id]);
    },
    [catalog, apply, select, fields],
  );

  const onDrop = useCallback(
    (event: React.DragEvent) => {
      event.preventDefault();
      const type = event.dataTransfer.getData(STEP_MIME);
      if (!type || useCopilot.getState().preview || useFlow.getState().readOnly) return;
      const pos = screenToFlowPosition({ x: event.clientX, y: event.clientY });
      addAt(type, { x: Math.round(pos.x - NODE_WIDTH / 2), y: Math.round(pos.y - 40) });
    },
    [addAt, screenToFlowPosition],
  );

  const onlyEnds = spec.steps.every((s) => s.type === "input" || s.type === "output");
  const quickTypes = (catalog?.steps ?? []).filter((s) => s.type !== "input" && inPalette(s) && (mode === "pro" || s.beginner));

  return (
    <div
      ref={wrapper}
      className="relative h-full w-full"
      data-testid="canvas"
      // Where this person's pointer is, for the others in the flow (state/live.ts).
      onPointerMove={(e) => movePointer(screenToFlowPosition({ x: e.clientX, y: e.clientY }))}
      onPointerLeave={() => movePointer(null)}
    >
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        onNodesChange={onNodesChange}
        nodesDraggable={!locked}
        nodesConnectable={!locked}
        elementsSelectable={!previewing}
        onEdgesChange={onEdgesChange}
        onNodeDragStop={onNodeDragStop}
        onSelectionChange={onSelectionChange}
        onDelete={onDelete}
        onConnect={onConnect}
        onConnectEnd={onConnectEnd}
        isValidConnection={isValidConnection}
        onDrop={onDrop}
        onDragOver={(e) => {
          e.preventDefault();
          e.dataTransfer.dropEffect = "move";
        }}
        onPaneClick={() => setQuickAdd(null)}
        onNodeClick={() => {
          if (useRun.getState().status !== "running") useUi.getState().setRightTab("inspect");
        }}
        colorMode={theme}
        fitView
        fitViewOptions={{ padding: 0.08, minZoom: 0.55, maxZoom: 1.1 }}
        minZoom={0.1}
        maxZoom={2}
        snapToGrid
        snapGrid={[10, 10]}
        deleteKeyCode={locked ? null : ["Backspace", "Delete"]}
        multiSelectionKeyCode={["Meta", "Control", "Shift"]}
        onlyRenderVisibleElements={spec.steps.length > 150}
        proOptions={{ hideAttribution: true }}
      >
        <Background variant={BackgroundVariant.Dots} gap={18} size={1.4} color="var(--dot)" />
        <Controls showInteractive={false} position="bottom-left" />
        <MiniMap pannable zoomable position="bottom-right" className="!rounded-lg !border !border-border" nodeBorderRadius={8} />
        <RemotePointers />
      </ReactFlow>

      {previewing && (
        <div className="pointer-events-none absolute inset-x-0 top-4 z-10 flex justify-center" data-testid="copilot-preview-banner">
          <div className="flex items-center gap-2 rounded-full border border-violet-500/40 bg-surface/95 px-4 py-2 text-sm shadow-sm">
            <Sparkles size={15} className="text-violet-500" />
            A preview of the copilot's proposal. Apply or discard it in the Copilot panel.
          </div>
        </div>
      )}

      {onlyEnds && !locked && (
        <div className="pointer-events-none absolute inset-x-0 top-6 flex justify-center">
          <div className="flex items-center gap-2 rounded-full border border-border bg-surface/95 px-4 py-2 text-sm text-muted shadow-sm">
            <MousePointerClick size={15} className="text-accent" />
            Drag steps from the left onto the canvas, then connect the dots from Input to Output.
          </div>
        </div>
      )}

      {toast && (
        <div role="status" className="absolute top-4 left-1/2 z-10 -translate-x-1/2 rounded-lg bg-text px-3 py-2 text-sm text-bg shadow-lg">
          {toast}
        </div>
      )}

      {quickAdd && (
        <div
          role="menu"
          aria-label="Add a step here"
          className="absolute z-20 w-56 rounded-lg border border-border bg-surface p-1 shadow-xl"
          style={{ left: quickAdd.screen.x, top: quickAdd.screen.y }}
        >
          <p className="px-2 py-1 text-[11px] font-medium text-faint">Add a step here</p>
          {quickTypes.map((info) => {
            const Icon = iconFor(info.icon);
            return (
              <button
                key={entryKey(info)}
                role="menuitem"
                type="button"
                className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-sm hover:bg-surface-2"
                onClick={() => {
                  addAt(entryKey(info), quickAdd.flow, quickAdd.from);
                  setQuickAdd(null);
                }}
              >
                <span className={`flex h-6 w-6 items-center justify-center rounded ${colorsFor(info.category).chip}`}>
                  <Icon size={13} />
                </span>
                {info.label}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
