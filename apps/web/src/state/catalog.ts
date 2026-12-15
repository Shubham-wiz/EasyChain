import { create } from "zustand";
import { api } from "../lib/api";
import type { Catalog, StepTypeInfo } from "../lib/types";

interface CatalogState {
  catalog: Catalog | null;
  error: string | null;
  load: () => Promise<void>;
  refreshProviders: () => Promise<void>;
}

export const useCatalog = create<CatalogState>()((set) => ({
  catalog: null,
  error: null,
  load: async () => {
    try {
      set({ catalog: await api.catalog(), error: null });
    } catch (err) {
      set({ error: err instanceof Error ? err.message : String(err) });
    }
  },
  refreshProviders: async () => {
    const catalog = await api.catalog();
    set({ catalog });
  },
}));

/** How the Step library and the canvas name a catalog entry: its type, or for an installed
 * custom step "custom:<package>@<version>". */
export function entryKey(info: StepTypeInfo): string {
  return info.key ?? info.type;
}

/** Shown in the Step library: every step type, and the newest version of each custom step. */
export function inPalette(info: StepTypeInfo): boolean {
  return info.in_palette !== false;
}

/** The entry for a key (``entryKey``) or a step type. */
export function findStepInfo(steps: StepTypeInfo[] | undefined, key: string | undefined): StepTypeInfo | undefined {
  if (!steps || !key) return undefined;
  return steps.find((s) => s.key === key) ?? steps.find((s) => s.type === key && !s.key);
}

/** A step's entry: a custom step's own (its package and version), else its type's. */
export function infoForStep(
  steps: StepTypeInfo[] | undefined,
  step: { type: string; settings?: Record<string, unknown> } | undefined,
): StepTypeInfo | undefined {
  if (!steps || !step) return undefined;
  if (step.type === "custom") {
    const s = step.settings ?? {};
    const own = steps.find((info) => info.key === `custom:${String(s.package)}@${String(s.version)}`);
    if (own) return own;
  }
  return findStepInfo(steps, step.type);
}

export function stepInfo(type: string): StepTypeInfo | undefined {
  return findStepInfo(useCatalog.getState().catalog?.steps, type);
}

export function useStepInfo(type: string | undefined): StepTypeInfo | undefined {
  return useCatalog((s) => findStepInfo(s.catalog?.steps, type));
}

export function useStepInfoFor(step: { type: string; settings?: Record<string, unknown> } | undefined): StepTypeInfo | undefined {
  return useCatalog((s) => infoForStep(s.catalog?.steps, step));
}

/** The installed versions of a custom step's package, oldest first. */
export function useInstalledVersions(packageId: string | undefined): StepTypeInfo[] {
  const steps = useCatalog((s) => s.catalog?.steps);
  if (!packageId || !steps) return [];
  return steps.filter((s) => s.package === packageId && s.key);
}
