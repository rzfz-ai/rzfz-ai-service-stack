// #3644 — saving engine params vs APPLYING them.
//
// A PATCH of a deployment's params changes desired state only: the running
// engine keeps the flags it was launched with until apply-params relaunches it.
// The console used to make "save without applying" the easy path (an optional,
// unchecked "Apply now" box; a quick "Save params" that only PATCHed), and an
// apply-params refusal (#2520) was a toast under a dialog that closed at once.
// These helpers are the one place the console decides:
//   - whether a deployment has engines a save could apply to,
//   - what "Save & apply now" does, and what it reports when the apply fails,
//   - the "params changed — not applied" badge, from the MANAGER's comparison
//     of saved params with each engine's recorded launch params.

export type ParamsState = "applied" | "pending" | "unknown" | null | undefined;

type InstanceLike = { status: string; external?: boolean; container?: string | null };
type DeploymentLike = {
  instances: InstanceLike[];
  params_state?: ParamsState;
  apply_refusal?: string | null;
};

/** Engines apply-params can relaunch: placed, orchestrated, not failed. */
export function liveEngineCount(dep: DeploymentLike): number {
  return dep.instances.filter((i) => !i.external && i.status !== "failed").length;
}

/** The deployment badge. Only the manager's verdict is read — the console never
 *  compares params itself, and "unknown" is never shown as applied. */
export function paramsBadge(dep: DeploymentLike): { label: string; tone: string; title: string } | null {
  if (dep.params_state === "pending") {
    return {
      label: "params changed — not applied", tone: "warn",
      title: "The saved params differ from the flags the running engine was launched with. "
        + "Apply now (Edit parameters, or Restart with saved params) relaunches it with them.",
    };
  }
  if (dep.params_state === "unknown") {
    return {
      label: "params: applied?", tone: "muted",
      title: "The running engine was launched before the manager recorded launch params, "
        + "so it cannot tell whether the saved params are applied. Apply now to be sure.",
    };
  }
  return null;
}

/** The next step for an apply refusal: what the operator can change. */
export function applyRefusalHint(reason: string): string {
  // the manager's checkpoint-overcommit refusal: "refused: ctx-checkpoints=N needs …"
  if (/ctx-checkpoints=\d+ needs/.test(reason)) {
    const m = reason.match(/ and (\S+) has no room/);
    const where = m ? `on ${m[1]}` : "on the worker";
    return `Next step: lower ctx-checkpoints (0 turns them off) or free memory ${where}, then apply again.`;
  }
  if (reason.includes("no live instances")) {
    return "Nothing is running: the params apply when the deployment is started or deployed.";
  }
  return "Next step: fix the cause above, then apply again.";
}

export type SaveApplyResult =
  | { applied: true; relaunched: number }
  | { applied: false; reason: string; hint: string };

type Api = {
  patchDeployment: (id: string, body: Record<string, unknown>) => Promise<unknown>;
  applyParams: (id: string) => Promise<{ relaunched: number }>;
};

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** "Save & apply now": PATCH, then apply-params. A PATCH failure throws (nothing
 *  was saved). An apply failure does NOT throw: the params ARE saved, and the
 *  caller has to say so and keep the reason on screen. */
export async function saveAndApply(api: Api, id: string, body: Record<string, unknown>): Promise<SaveApplyResult> {
  await api.patchDeployment(id, body);
  return applyNow(api, id);
}

/** apply-params alone (after a "Save only", or "Restart with saved params"). */
export async function applyNow(api: Pick<Api, "applyParams">, id: string): Promise<SaveApplyResult> {
  try {
    const r = await api.applyParams(id);
    return { applied: true, relaunched: r.relaunched };
  } catch (e) {
    const reason = message(e);
    return { applied: false, reason, hint: applyRefusalHint(reason) };
  }
}

export const NOT_APPLIED_PREFIX = "Saved, but NOT applied — the running engine keeps its current flags.";

// What each instance restart does — the tooltip IS the contract (#3644: an
// operator restarted three times expecting the saved params).
export const RESTART_TITLE = "Restart (current flags): the same engine container restarts with the flags it was launched with. Saved params are NOT applied.";
export const RESTART_SAVED_TITLE = "Restart with saved params: relaunches this deployment's engine(s) with the saved params (apply-params).";
