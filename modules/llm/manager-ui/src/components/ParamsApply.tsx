import type { ReactNode } from "react";
import { applyRefusalHint, NOT_APPLIED_PREFIX, paramsBadge } from "../lib/paramsApply";
import type { DeploymentRow } from "../api/client";

// #3644 — the deployment's "params changed — not applied" badge, read from the
// manager's comparison of saved params with the engines' launch params.
export function ParamsStateBadge({ dep, style }: { dep: DeploymentRow; style?: React.CSSProperties }) {
  const b = paramsBadge(dep);
  if (!b) return null;
  return <span className={`badge ${b.tone}`} data-testid="params-state" title={b.title} style={style}>{b.label}</span>;
}

// #3644 — an apply-params refusal stays on screen: what happened (saved, NOT
// applied), the manager's exact reason, the next step, and the actions.
export function ApplyRefusal({ reason, hint, children }: { reason: string; hint?: string; children?: ReactNode }) {
  return (
    <div className="callout err" role="alert" data-testid="apply-refusal" style={{ marginTop: 8 }}>
      <b>{NOT_APPLIED_PREFIX}</b>
      <div className="mono" style={{ marginTop: 4, fontSize: "0.75rem", overflowWrap: "anywhere" }}>{reason}</div>
      <div style={{ marginTop: 4 }}>{hint ?? applyRefusalHint(reason)}</div>
      {children && <div className="btn-row" style={{ marginTop: 8 }}>{children}</div>}
    </div>
  );
}
