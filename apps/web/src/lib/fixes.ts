// One-click fixes offered next to problems and run errors.

import { stepInfo } from "../state/catalog";
import { useCheck } from "../state/check";
import { useFlow } from "../state/flow";
import { attachRun } from "../state/run";
import { useUi, type SettingsTab } from "../state/ui";
import { addStep, createStep, getStep, insertBefore, nextFreePosition, renameStepId, renameVariable, updateSettings } from "./spec";
import type { Fix } from "./types";

// Fixes that open a page, retry or switch the stand-in on, without changing the flow: offered
// to a role that can't change flows too.
const LEAVES_THE_FLOW = new Set(["add_key", "add_secret", "open_settings", "use_stand_in", "retry", "reconnect", "focus_setting", "open_custom_steps"]);

export function changesFlow(fix: Fix): boolean {
  return !LEAVES_THE_FLOW.has(fix.kind);
}

export function applyFix(fix: Fix, stepId?: string, rerun?: () => void) {
  const { apply } = useFlow.getState();
  const ui = useUi.getState();
  const p = fix.params as Record<string, unknown>;
  switch (fix.kind) {
    case "add_key":
      ui.openSettings({ provider: String(p.provider ?? "") });
      return;
    case "add_secret":
      ui.openSettings({ secret: String(p.name ?? "") });
      return;
    case "open_settings":
      ui.openSettings({ tab: (p.tab as SettingsTab | undefined) ?? "keys" });
      return;
    case "use_stand_in":
      ui.setStandIn(true);
      rerun?.();
      return;
    case "retry":
      rerun?.();
      return;
    case "reconnect":
      // The run's event stream dropped: show the run again from the server and follow it.
      void attachRun(String(p.run_id)).catch(() => undefined);
      return;
    case "open_custom_steps":
      // A custom step that isn't installed here: the Custom steps page, at its package.
      window.location.hash = p.package ? `#/steps/${String(p.package)}` : "#/steps";
      return;
    case "focus_setting":
      if (stepId) ui.focus(stepId, String(p.key));
      return;
    case "set_setting": {
      if (!stepId) return;
      // "addons.emulate_tools" sets one key inside an object setting.
      const [key, inner] = String(p.key).split(".", 2);
      apply((s) => {
        if (!inner) return updateSettings(s, stepId, { [key]: p.value });
        const current = (getStep(s, stepId)?.settings[key] ?? {}) as Record<string, unknown>;
        return updateSettings(s, stepId, { [key]: { ...current, [inner]: p.value } });
      });
      return;
    }
    case "remove_from_list":
      if (stepId)
        apply((s) => {
          const list = (getStep(s, stepId)?.settings[String(p.setting)] ?? []) as unknown[];
          return updateSettings(s, stepId, { [String(p.setting)]: list.filter((v) => v !== p.value) });
        });
      return;
    case "rename_variable":
      if (stepId) apply((s) => renameVariable(s, stepId, String(p.setting), String(p.from), String(p.to)));
      return;
    case "rename_step":
      if (stepId) {
        apply((s) => renameStepId(s, stepId, String(p.to)));
        ui.select([String(p.to)]);
      }
      return;
    case "add_step": {
      const info = stepInfo(String(p.type));
      const spec = useFlow.getState().spec;
      if (!info || !spec) return;
      const fields = useCheck.getState().analysis?.fields.map((f) => f.name) ?? [];
      const step = createStep(info, spec, fields);
      const before = p.before ? String(p.before) : null;
      if (before && getStep(spec, before)) apply((s) => insertBefore(s, before, step));
      else {
        const pos = info.type === "input" ? { x: -300, y: 120 } : nextFreePosition(spec);
        apply((s) => addStep(s, step, pos));
      }
      ui.select([step.id]);
      return;
    }
  }
}
