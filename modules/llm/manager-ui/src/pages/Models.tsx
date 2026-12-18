import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, endpoints, runCommand, type DeploymentRow, type PlacementMode } from "../api/client";
import { Badge, Drawer, Params, QueryState, rowProps, StatusBadge, StatusDot, TableSkeleton, relTime, toast } from "../components/ui";
import { OriginBlock, OriginLine } from "../components/Origin";
import { LogsPane } from "../components/LogsPane";
import { groupsFor, type GroupBy } from "./groupsFor";
import { egressBadge, verificationBadge } from "./deployGate";
import { backToStablePatch, runnerBadge } from "./runnerPicker";
import { ApplyRefusal, ParamsStateBadge } from "../components/ParamsApply";
import { applyNow, liveEngineCount, patchParams, RESTART_SAVED_TITLE, RESTART_TITLE, saveAndApply } from "../lib/paramsApply";

// #284 — edit desired state via PATCH /api/deployments/{id}: replicas, backend
// params, tags, display_name. model_name itself stays immutable (the
// client-facing LiteLLM routing id) — display_name is the console-only alias
// node registration never clobbers.
function ModelEditAffordances({ dep, onChanged }: { dep: DeploymentRow; onChanged: () => void }) {
  const [replicas, setReplicas] = useState(dep.replicas);
  const [nameDraft, setNameDraft] = useState(dep.display_name ?? "");
  const [paramsText, setParamsText] = useState(
    JSON.stringify(Object.fromEntries(Object.entries(dep.params ?? {}).filter(([k]) => k !== "tags")), null, 2));
  const tags0 = (dep.params as any)?.tags;
  const [tagsText, setTagsText] = useState(Array.isArray(tags0) ? tags0.join(", ") : "");
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  // #1542: WHERE the next replica goes. "" = the auto-placement this endpoint
  // has always done; a worker id names the target.
  //
  // The API half landed in #1543 and nothing sent it — so on a heterogeneous
  // fleet the operator still could not put the second replica where the load
  // belongs, which is the whole point of the issue. `_pick_worker` sorts by
  // NAME, so auto-placement hands out `box-175r` before `gb10-191`: for RAG
  // load that is measurably the slower box (1.7-1.9x on prefill, 1.8x on batch
  // embedding — .gsd/reports/2026.09-3box-perf-comparison…).
  const [target, setTarget] = useState<string>("");
  const workers = useQuery({ queryKey: ["workers"], queryFn: endpoints.workers, retry: false });

  // #1038/CUI-4: the drawer re-polls `deployments` every 5s but `replicas` is a
  // local mirror seeded once — so a REJECTED change (403 from require_role, 409
  // from the admission gate, 422, transport failure) used to leave the stepper
  // showing a number the server never accepted, for the whole life of the open
  // drawer. `onFail` restores the last server-accepted value.
  async function save(kind: string, body: Record<string, unknown>, onFail?: () => void) {
    setErr(null); setBusy(kind);
    try { await endpoints.patchDeployment(dep.id, body); toast("Saved", "ok"); onChanged(); }
    catch (e) { onFail?.(); setErr(e instanceof ApiError ? e.message : String(e)); }
    finally { setBusy(null); }
  }
  async function saveName() { await save("name", { display_name: nameDraft.trim() }); }
  async function saveReplicas(n: number) {
    if (n < 1) return;
    const prev = replicas;
    setReplicas(n);
    // Only a scale-UP carries the target: the endpoint 422s a `worker_id` that
    // places nothing, rather than accepting it as a quiet no-op (#1542).
    const body: Record<string, unknown> = { replicas: n };
    if (target && n > prev) body.worker_id = target;
    await save("replicas", body, () => setReplicas(prev));
  }
  // #3644: with engines running, the quick save offers the same two choices
  // as the editor; an apply refusal stays here, inline, with the next step.
  const canApply = liveEngineCount(dep) > 0;
  const [applyFail, setApplyFail] = useState<{ reason: string; hint: string } | null>(null);
  async function saveParams(apply: boolean) {
    let params: Record<string, unknown>;
    try { params = paramsText.trim() ? JSON.parse(paramsText) : {}; } catch { setErr("params must be valid JSON"); return; }
    setErr(null); setApplyFail(null); setBusy(apply ? "params-apply" : "params");
    if (!apply) {
      // #3930: an offline change that may need more memory is a decision
      try {
        const p = await patchParams(endpoints, dep.id, { params });
        if (p.saved) { p.warnings.forEach((w) => toast(w, "warn")); toast("Saved", "ok"); onChanged(); }
      } catch (e) { setErr(e instanceof ApiError ? e.message : String(e)); }
      finally { setBusy(null); }
      return;
    }
    try {
      const r = await saveAndApply(endpoints, dep.id, { params });
      if (!r) return;   // #3930: declined — nothing saved, nothing applied
      r.warnings.forEach((w) => toast(w, "warn"));
      if (r.applied) toast(`Saved — relaunching ${r.relaunched} engine(s) with the new params`, "ok");
      else setApplyFail({ reason: r.reason, hint: r.hint });
      onChanged();
    } catch (e) { setErr(e instanceof ApiError ? e.message : String(e)); }
    finally { setBusy(null); }
  }
  async function applySaved() {
    setErr(null); setApplyFail(null); setBusy("apply");
    try {
      const r = await applyNow(endpoints, dep.id);
      if (r.applied) toast(`Relaunching ${r.relaunched} engine(s) with the saved params`, "ok");
      else setApplyFail({ reason: r.reason, hint: r.hint });
      onChanged();
    } finally { setBusy(null); }
  }
  async function saveTags() { await save("tags", { tags: tagsText.split(",").map((s) => s.trim()).filter(Boolean) }); }

  return (
    <div className="affordance">
      <div className="hint" style={{ margin: "4px 0 10px" }}>
        Edit desired state — replicas, backend params, tags, display name. Params &amp; task reach a running engine only when it is relaunched (Save &amp; apply now).
      </div>

      <div className="field" style={{ marginBottom: 10 }}>
        <label>Display name <span className="hint">console label; clients still call <span className="mono">{dep.model_name}</span></span></label>
        <div className="inline-edit">
          <input value={nameDraft} onChange={(e) => setNameDraft(e.target.value)}
            placeholder={dep.model_name} maxLength={128} style={{ width: 240 }} disabled={busy !== null} />
          <button className="btn sm primary" onClick={saveName}
            disabled={busy !== null || nameDraft === (dep.display_name ?? "")}>
            {busy === "name" ? "Saving…" : "Rename"}</button>
        </div>
      </div>

      <div className="field" style={{ marginBottom: 10 }}>
        <label>Replicas <span className="hint">desired instance count</span></label>
        <div className="stepper">
          <button onClick={() => saveReplicas(replicas - 1)} disabled={busy !== null || replicas <= 1} aria-label="decrease">−</button>
          <input className="n" value={replicas} readOnly aria-label="replica count" />
          <button onClick={() => saveReplicas(replicas + 1)} disabled={busy !== null} aria-label="increase">+</button>
          <select value={target} aria-label="target worker for new replicas"
            onChange={(e) => setTarget(e.target.value)} disabled={busy !== null}
            style={{ marginLeft: 8, maxWidth: 220 }}>
            <option value="">auto-place</option>
            {(workers.data ?? []).map((w) => (
              <option key={w.id} value={w.id}>
                {w.display_name || w.name}{w.vram_total_gb ? ` — ${w.vram_total_gb} GB` : ""}
              </option>
            ))}
          </select>
        </div>
        <div className="hint" style={{ marginTop: 4 }}>
          {target
            ? "The next replica goes on that worker — or the call fails saying why. It is never placed somewhere else instead."
            : dep.placement?.pin
              ? `Without a target the deployment's pin applies (${dep.placement.pin.mode === "pin" ? "pinned to" : "prefers"} ${dep.placement.pin.worker ?? dep.placement.pin.worker_id}).`
              : `Auto-placement: ${dep.placement?.rule ?? "GPU before CPU, then a worker that does not already host this deployment, then the most free memory, then the name"}.`}
        </div>
      </div>

      <div className="field" style={{ marginBottom: 10 }}>
        <label>Backend params <span className="hint">JSON — sent to the engine</span></label>
        <textarea rows={4} value={paramsText} onChange={(e) => setParamsText(e.target.value)} className="mono" style={{ fontSize: "0.72rem" }} />
        <div className="btn-row" style={{ marginTop: 6 }}>
          {canApply ? (<>
            <button className="btn sm primary" onClick={() => saveParams(true)} disabled={busy !== null}>
              {busy === "params-apply" ? "Applying…" : "Save & apply now"}</button>
            <button className="btn sm" onClick={() => saveParams(false)} disabled={busy !== null}>
              {busy === "params" ? "Saving…" : "Save only (applies on next deploy)"}</button>
          </>) : (
            <button className="btn sm" onClick={() => saveParams(false)} disabled={busy !== null}>{busy === "params" ? "Saving…" : "Save params"}</button>
          )}
        </div>
        {dep.params_state === "pending" && !applyFail && (
          <div className="callout warn" style={{ marginTop: 8 }} data-testid="params-pending">
            Saved, not applied — the running engine still has its launch flags.{" "}
            <button className="btn sm primary" onClick={applySaved} disabled={busy !== null}>
              {busy === "apply" ? "Applying…" : "Apply now"}</button>
          </div>
        )}
        {applyFail && (
          <ApplyRefusal reason={applyFail.reason} hint={applyFail.hint}>
            <button className="btn sm" onClick={applySaved} disabled={busy !== null}>Apply again</button>
          </ApplyRefusal>
        )}
      </div>

      <div className="field" style={{ marginBottom: 4 }}>
        <label>Tags <span className="hint">comma-separated</span></label>
        <div className="inline-edit">
          <input value={tagsText} onChange={(e) => setTagsText(e.target.value)} placeholder="e.g. chat, default, rag" style={{ width: 280 }} />
          <button className="btn sm" onClick={saveTags} disabled={busy !== null}>{busy === "tags" ? "Saving…" : "Save"}</button>
        </div>
      </div>
      {err && <div className="callout err" style={{ marginTop: 8 }}>{err}</div>}
    </div>
  );
}

// #2980: why the deployment runs where it runs, and the admin's say in it.
// The pin is stored on the deployment and steers start, resume, scale-up and
// the reconciler's reschedule; it never moves a running replica (Reassign
// does that). `pin` = that worker or nowhere, with the reason; `prefer` = that
// worker when it can take the replica, otherwise the ranking rule, and the
// record says why it fell back.
function PlacementPanel({ dep, onChanged }: { dep: DeploymentRow; onChanged: () => void }) {
  const p = dep.placement;
  const workers = useQuery({ queryKey: ["workers"], queryFn: endpoints.workers, retry: false });
  const [worker, setWorker] = useState<string>(p?.pin?.worker_id ?? "");
  const [mode, setMode] = useState<PlacementMode>(p?.pin?.mode ?? "prefer");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const pinnable = (workers.data ?? []).filter((w) => !w.external);
  const dirty = (worker || null) !== (p?.pin?.worker_id ?? null)
    || (worker !== "" && mode !== (p?.pin?.mode ?? "prefer"));

  async function save() {
    setErr(null); setBusy(true);
    try {
      await endpoints.setPlacementPin(dep.id, worker ? { worker_id: worker, mode } : null);
      toast(worker ? "Placement saved — applies to the next start, scale-up or reschedule" : "Pin cleared", "ok");
      onChanged();
    } catch (e) { setErr(e instanceof ApiError ? e.message : String(e)); }
    finally { setBusy(false); }
  }

  const last = p?.last;
  const d = last?.decisions?.[last.decisions.length - 1];
  return (
    <div className="affordance">
      <h2 className="section" style={{ marginTop: 4 }}>Placement</h2>
      {last ? (
        <div style={{ marginBottom: 10 }}>
          <div className="hint">Last placement ({last.trigger}, {relTime(last.at)}):</div>
          <div className={d?.outcome === "refused" ? "callout err" : "callout"} style={{ marginTop: 4 }}>
            {last.summary}
          </div>
          {d && d.candidates.length > 0 && (
            <button className="btn ghost sm" style={{ marginTop: 4 }} onClick={() => setOpen(!open)}>
              {open ? "Hide candidates" : `Show candidates (${d.candidates.length})`}</button>
          )}
          {open && d && (
            <div className="table-wrap" style={{ marginTop: 6 }}>
              <table className="rz">
                <thead><tr><th>Worker</th><th className="num">Free</th><th>Why</th></tr></thead>
                <tbody>
                  {d.candidates.map((c) => (
                    <tr key={c.worker_id}>
                      <td>{c.worker}</td>
                      <td className="num">{c.free_gb != null ? `${c.free_gb.toFixed(1)} GB` : "—"}</td>
                      <td className="hint">{c.verdict}</td>
                    </tr>
                  ))}
                  {d.excluded.map((x) => (
                    <tr key={`x:${x.worker}`}>
                      <td className="muted">{x.worker}</td><td className="num">—</td>
                      <td className="hint">not a candidate: {x.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <div className="hint" style={{ marginTop: 4 }}>Rule: {d.rule}.</div>
            </div>
          )}
        </div>
      ) : (
        <div className="hint" style={{ marginBottom: 10 }}>
          No placement recorded yet. The next start, scale-up or reschedule records why it chose its worker.
        </div>
      )}

      <div className="field" style={{ marginBottom: 4 }}>
        <label>Pin <span className="hint">where this deployment's replicas go</span></label>
        <div className="inline-edit">
          <select value={worker} aria-label="pinned worker" disabled={busy}
            onChange={(e) => setWorker(e.target.value)} style={{ maxWidth: 220 }}>
            <option value="">no pin (rule decides)</option>
            {pinnable.map((w) => (
              <option key={w.id} value={w.id}>{w.display_name || w.name}</option>
            ))}
            {p?.pin && !p.pin.worker_exists && (
              <option value={p.pin.worker_id}>{p.pin.worker_id} (no longer registered)</option>
            )}
          </select>
          <select value={mode} aria-label="pin mode" disabled={busy || !worker}
            onChange={(e) => setMode(e.target.value as PlacementMode)}>
            <option value="prefer">prefer</option>
            <option value="pin">pin</option>
          </select>
          <button className="btn sm primary" onClick={save} disabled={busy || !dirty}>
            {busy ? "Saving…" : worker ? "Save" : "Clear pin"}</button>
        </div>
        <div className="hint" style={{ marginTop: 4 }}>
          {!worker
            ? "The rule picks the worker. Running replicas are not moved; use Reassign for that."
            : mode === "pin"
              ? "Every replica goes on this worker or is not placed, with the reason shown here. Running replicas are not moved."
              : "Replicas go on this worker when it can take them; otherwise the rule decides and the reason is shown here."}
        </div>
      </div>
      {err && <div className="callout err" style={{ marginTop: 8 }}>{err}</div>}
    </div>
  );
}

function ModelDrawer({ dep, onClose, onChanged, autoLogs }: { dep: DeploymentRow; onClose: () => void; onChanged: () => void; autoLogs?: boolean }) {
  const nav = useNavigate();
  const [busy, setBusy] = useState<string | null>(null);
  // #1603: the log pane is `components/LogsPane`, the same one Fleet uses. It
  // used to be a SECOND implementation right here, and the two had drifted:
  // this one painted the string "loading…" and asked for a plain command,
  // while LogsPane asks with `revalidate` and paints the node's last chunk at
  // once (#1183, stale-while-revalidate). Opening the same log twice showed
  // "loading…" both times although the answer was already in the manager.
  // LogsPane's own header claimed it was "used by both the Models drawer and
  // the Fleet worker detail so they never drift apart" — this makes that true.
  const [logs, setLogs] = useState<{ container: string; worker_id: string | null } | null>(null);

  // #313: opened via a row's "logs" button → auto-open the first instance's logs.
  useEffect(() => {
    if (!autoLogs) return;
    const i = dep.instances.find((x) => x.container && x.worker_id);
    if (i && i.container) act("tail_logs", i.container, i.worker_id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function act(kind: string, container: string, worker_id: string | null) {
    if (!worker_id) { toast("no worker for this instance", "err"); return; }
    if ((kind === "restart_engine" || kind === "unload_engine") && !confirm(`${kind.replace("_engine", "")} ${container}?`)) return;
    setBusy(`${kind}:${container}`);
    try {
      if (kind === "tail_logs") {
        // No fetch here: LogsPane owns the round trip, including the immediate
        // paint of the last known chunk. Setting state and ALSO fetching was
        // how the two implementations came to exist.
        setLogs({ container, worker_id });
      } else {
        const c = await runCommand(worker_id, kind, { container, instance_id: container, tail: 300 });
        // #348: timed_out = unconfirmed (node still working), not failed.
        toast(c.timed_out ? `${kind} not confirmed yet — node still working` : `${kind} ${c.status}`,
          c.status === "done" ? "ok" : c.timed_out ? "warn" : "err"); onChanged();
      }
    } catch (e) { toast(String(e), "err"); } finally { setBusy(null); }
  }
  // #3644: "Restart" restarts the SAME container with its launch-time flags.
  // Applying the saved params is a relaunch — apply-params, for the deployment.
  async function restartWithSaved() {
    const n = liveEngineCount(dep);
    if (!confirm(`Relaunch ${dep.model_name} with its saved params? ${n} engine${n === 1 ? "" : "s"} of this deployment restart${n === 1 ? "s" : ""} with the new flags.`)) return;
    setBusy("apply");
    try {
      const r = await applyNow(endpoints, dep.id);
      if (r.applied) toast(`Relaunching ${r.relaunched} engine(s) with the saved params`, "ok");
      else toast(`Saved params NOT applied: ${r.reason}`, "err");
      onChanged();
    } finally { setBusy(null); }
  }
  // #3403: the documented rollback — re-pin THIS deployment to the stable
  // runner and relaunch it; nothing else on the worker moves.
  async function backToStable() {
    if (!confirm(`Move ${dep.model_name} back to the stable runner? Its engines are relaunched now. A model whose architecture only the experimental runner knows will not load there.`)) return;
    setBusy("runner");
    try {
      await endpoints.patchDeployment(dep.id, backToStablePatch());
      const r = await endpoints.applyParams(dep.id);
      toast(`${dep.model_name}: back on the stable runner, relaunching ${r.relaunched} engine(s)`, "ok");
      onChanged();
    } catch (e) { toast(String(e), "err"); } finally { setBusy(null); }
  }
  async function undeploy() {
    if (!confirm(`Undeploy ${dep.model_name}? This stops all its engines.`)) return;
    setBusy("undeploy");
    try { await endpoints.undeploy(dep.id); toast(`Undeploying ${dep.model_name}`, "ok"); onChanged(); onClose(); }
    catch (e) { toast(String(e), "err"); } finally { setBusy(null); }
  }
  // #312 pause/resume — stop the engines (free VRAM) but keep the deployment.
  async function pauseResume() {
    const stopping = dep.status !== "stopped";
    if (stopping && !confirm(`Stop ${dep.model_name}? The engines unload (frees VRAM); the deployment — params, tags, replicas — is kept so you can resume it later.`)) return;
    setBusy("pause");
    try {
      if (stopping) { await endpoints.stopDeployment(dep.id); toast(`Stopping ${dep.model_name}`, "ok"); }
      else { await endpoints.startDeployment(dep.id); toast(`Resuming ${dep.model_name}`, "ok"); }
      onChanged();
    } catch (e) { toast(String(e), "err"); } finally { setBusy(null); }
  }

  return (
    <Drawer title={<><StatusDot status={dep.ready_instances > 0 ? "ready" : "pending"} />{dep.display_name || dep.model_name}</>} onClose={onClose}
      storageKey="rzfz.drawer.model" defaultWidth={640}>
      <dl className="kv-list">
        {/* #3267: exactly which weights run, as the manager states it */}
        <dt>Origin</dt><dd><OriginBlock origin={dep.origin} /></dd>
        <dt>Engine</dt><dd>{dep.engine}</dd>
        <dt>Runner</dt><dd className="mono" style={{ fontSize: "0.72rem" }}
          title="Pinned at deploy time. A worker's stable runner moves with its 'Upgrade & relaunch' (Fleet drawer); an experimental-runner deployment is moved back on its own (below).">
          {dep.runner_image ?? (dep.runner_channel === "experimental"
            ? <span>experimental channel</span> : <span className="muted">node default</span>)}
          {runnerBadge(dep) && (
            <> <span className="badge warn" title={runnerBadge(dep)!.title}>{runnerBadge(dep)!.label}</span>
              {dep.runner_required !== "experimental" && <button className="btn sm" style={{ marginLeft: 6 }} disabled={busy !== null}
                title="Rollback: this deployment only, back to the node's default (stable) runner, relaunched now."
                onClick={backToStable}>Back to stable runner</button>}</>
          )}</dd>
        <dt>Engine build</dt><dd className="mono" style={{ fontSize: "0.72rem" }}
          title="The build each running instance reports from its engine (llama.cpp /props).">
          {dep.engine_versions && dep.engine_versions.length > 0
            ? dep.engine_versions.join(", ")
            : <span className="muted">not reported yet</span>}</dd>
        <dt>Status</dt><dd><StatusBadge status={dep.health} /></dd>
        <dt>Ready</dt><dd><Badge kind={dep.ready_instances > 0 ? "ok" : "warn"}>{dep.ready_instances}/{dep.replicas}</Badge></dd>
        {/* #3644 */}
        {dep.params_state && <><dt>Params</dt><dd>{dep.params_state === "applied"
          ? <Badge kind="ok">applied</Badge> : <ParamsStateBadge dep={dep} />}</dd></>}
      </dl>
      {dep.apply_refusal && <ApplyRefusal reason={dep.apply_refusal} />}

      <div className="btn-row" style={{ margin: "0 0 12px" }}>
        <button className="btn sm primary" onClick={() => nav(`/models/${dep.id}/edit`)}>Edit parameters →</button>
        <button className="btn sm" disabled={dep.ready_instances < 1}
          onClick={() => nav(`/playground?model=${encodeURIComponent(dep.model_name)}&tab=${dep.task === "embed" ? "embeddings" : dep.task === "rerank" ? "rerank" : "chat"}`)}
          title={dep.ready_instances < 1 ? "no ready instance yet" : `open the ${dep.task} playground`}>▷ Playground</button>
      </div>

      <ModelEditAffordances dep={dep} onChanged={onChanged} />

      <PlacementPanel dep={dep} onChanged={onChanged} />

      {Object.keys(dep.params ?? {}).length > 0 && (
        <><div className="muted" style={{ fontSize: "0.75rem", marginBottom: 4 }}>deployment params</div><div style={{ marginBottom: 14 }}><Params params={dep.params} /></div></>
      )}

      <h2 className="section" style={{ marginTop: 4 }}>Instances ({dep.instances.length})</h2>
      {dep.instances.length === 0 ? <p className="muted">No running instances.</p> : (
        <div className="table-wrap">
          <table className="rz">
            <thead><tr><th>Worker</th><th>Status</th><th>Started</th><th></th></tr></thead>
            <tbody>
              {dep.instances.map((i) => (
                <tr key={i.id}>
                  <td><StatusDot status={i.status} />{i.worker ?? "—"}</td>
                  <td><StatusBadge status={i.status} />{i.detail ? <div className="hint mono" style={{ marginTop: 2 }}><DetailText text={i.detail} /></div> : null}</td>
                  <td className="muted">{relTime(i.started_at)}</td>
                  <td>{i.external ? (
                    <span className="hint">external endpoint — lifecycle &amp; logs live on <span className="mono">{i.worker}</span>, not orchestrated here</span>
                  ) : (
                    <div className="btn-row">
                      <button className="btn sm" disabled={!i.container || !!busy} onClick={() => i.container && act("tail_logs", i.container, i.worker_id)}>Logs</button>
                      <button className="btn sm" disabled={!i.container || !!busy} onClick={() => i.container && act("restart_engine", i.container, i.worker_id)}
                        title={RESTART_TITLE}>Restart (current flags)</button>
                      {i.params_pending && (
                        <button className="btn sm primary" disabled={!!busy} onClick={restartWithSaved}
                          title={RESTART_SAVED_TITLE}>Restart with saved params</button>
                      )}
                      <button className="btn sm danger" disabled={!i.container || !!busy} onClick={() => i.container && act("unload_engine", i.container, i.worker_id)}>Unload</button>
                    </div>
                  )}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {logs && (
        <LogsPane container={logs.container} workerId={logs.worker_id}
                  onClose={() => setLogs(null)} />
      )}
      <div className="btn-row" style={{ marginTop: 18 }}>
        <button className="btn" disabled={!!busy} onClick={pauseResume}>
          {dep.status === "stopped" ? "▶ Resume" : "⏸ Stop"}</button>
        <button className="btn danger" disabled={!!busy} onClick={undeploy}>Undeploy model</button>
      </div>
    </Drawer>
  );
}

// #313: the common controls inline in each row (stopPropagation so they don't
// open the drawer). Undeploy / edit / per-instance stay in the drawer.
function RowActions({ dep, onChanged, onLogs }: { dep: DeploymentRow; onChanged: () => void; onLogs: () => void }) {
  const nav = useNavigate();
  const [busy, setBusy] = useState(false);
  const stopped = dep.status === "stopped";
  // #318 external backends have no container/worker-agent — restart & logs can't work.
  const external = dep.instances.length > 0 && dep.instances.every((i) => i.external);
  const containers = dep.instances.filter((i) => i.container && i.worker_id);
  const pgTab = dep.task === "embed" ? "embeddings" : dep.task === "rerank" ? "rerank" : "chat";
  async function toggle(e: React.MouseEvent) {
    e.stopPropagation(); setBusy(true);
    try {
      if (stopped) { await endpoints.startDeployment(dep.id); toast(`Resuming ${dep.model_name}`, "ok"); }
      else { await endpoints.stopDeployment(dep.id); toast(`Stopping ${dep.model_name}`, "ok"); }
      onChanged();
    } catch (err) { toast(String(err), "err"); } finally { setBusy(false); }
  }
  async function restart(e: React.MouseEvent) {
    e.stopPropagation();
    if (!confirm(`Restart ${dep.model_name}? (${containers.length} engine${containers.length === 1 ? "" : "s"})`)) return;
    setBusy(true);
    try {
      for (const i of containers) await runCommand(i.worker_id!, "restart_engine", { container: i.container, instance_id: i.container, tail: 300 });
      toast(`Restarted ${dep.model_name}`, "ok"); onChanged();
    } catch (err) { toast(String(err), "err"); } finally { setBusy(false); }
  }
  // #319: undeploy straight from the overview row (no need to open the drawer) —
  // stops every engine + removes the desired-state deployment.
  async function undeploy(e: React.MouseEvent) {
    e.stopPropagation();
    if (!confirm(`Undeploy ${dep.model_name}? This stops all its engines and removes the deployment.`)) return;
    setBusy(true);
    try { await endpoints.undeploy(dep.id); toast(`Undeploying ${dep.model_name}`, "ok"); onChanged(); }
    catch (err) { toast(String(err), "err"); } finally { setBusy(false); }
  }
  return (
    <div className="row-actions" onClick={(e) => e.stopPropagation()}>
      <button className="btn xs" disabled={busy} title={stopped ? "Resume" : "Stop"} onClick={toggle}>{stopped ? "▶" : "⏸"}</button>
      <button className="btn xs" disabled={busy || stopped || external || containers.length === 0} title={external ? "external backend — no container" : "Restart engines (current flags) — saved params are NOT applied"} onClick={restart}>↻</button>
      <button className="btn xs" disabled={external || containers.length === 0} title={external ? "external backend — logs live on the remote host" : "Show logs"} onClick={(e) => { e.stopPropagation(); onLogs(); }}>▤</button>
      <button className="btn xs" disabled={dep.ready_instances < 1} title={dep.ready_instances < 1 ? "no ready instance" : `open the ${dep.task} playground`}
        onClick={(e) => { e.stopPropagation(); nav(`/playground?model=${encodeURIComponent(dep.model_name)}&tab=${pgTab}`); }}>▷</button>
      <button className="btn xs danger" style={{ color: "var(--razz-red)" }} disabled={busy} title={`Undeploy ${dep.model_name}`} onClick={undeploy} aria-label={`Undeploy ${dep.model_name}`}>
        {/* inline SVG (not the 🗑 emoji — emoji ignore `color`, so it rendered grey); stroke=currentColor → brand red */}
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
          <path d="M3 6h18" /><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" /><path d="M10 11v6M14 11v6" />
        </svg>
      </button>
    </div>
  );
}

// #315: with several workers the flat list gets long. Group it by worker /
// runtime (Vulkan·CUDA·Ollama) / task / tag so it stays scannable. A deployment
// can carry multiple tags → it appears under each of its tag groups.
// `groupsFor` itself lives in ./groupsFor.ts (#2513 — extracted so a plain
// node harness can drive it without React/Vite).
const GROUP_OPTS: { key: GroupBy; label: string }[] = [
  { key: "none", label: "None" },
  { key: "worker", label: "Worker" },
  { key: "runtime", label: "Runtime" },
  { key: "task", label: "Task" },
  { key: "tag", label: "Tag" },
];

// device + runtime family, e.g. "GPU · Vulkan" / "GPU · Ollama" / "CPU · CPU".
// #2513: a `sha256:<64 hex>` (or bare 64-hex) digest inline in an instance's
// `detail` — a runner image reference, a pull result — is unreadable at full
// length and pushes everything else off a narrow status/hint line. Truncated
// to 12 hex characters (the same convention as `docker ps`'s short id), full
// value in `title`, click copies it whole.
const SHA_RE = /\b(sha256:)?([0-9a-f]{64})\b/g;

function DetailText({ text }: { text: string }) {
  const parts: (string | JSX.Element)[] = [];
  let last = 0;
  let key = 0;
  SHA_RE.lastIndex = 0;
  let m: RegExpExecArray | null;
  while ((m = SHA_RE.exec(text))) {
    if (m.index > last) parts.push(text.slice(last, m.index));
    const full = m[0];
    const short = (m[1] ?? "") + m[2].slice(0, 12) + "…";
    parts.push(
      <span key={key++} className="mono digest" title={`${full} — click to copy`}
        onClick={(e) => {
          e.stopPropagation();
          navigator.clipboard?.writeText(full).then(() => toast("Copied", "ok"), () => toast("Copy failed", "err"));
        }}>{short}</span>
    );
    last = m.index + full.length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return <>{parts}</>;
}

function RuntimeCell({ dep }: { dep: DeploymentRow }) {
  const dev = dep.device || "—";
  const arch = dep.arch || dep.engine || "—";
  return (
    <span className="runtime">
      <span className={"rt-dev " + (dev === "GPU" ? "gpu" : dev === "CPU" ? "cpu" : "na")}>{dev}</span>
      <span className="rt-arch">{arch}</span>
    </span>
  );
}

export function Models() {
  const qc = useQueryClient();
  const nav = useNavigate();
  // #286/#288: poll so loading→ready/failed transitions show without a manual refresh.
  const q = useQuery({ queryKey: ["deployments"], queryFn: endpoints.deployments, refetchInterval: 5000 });
  const [openId, setOpenId] = useState<string | null>(null);
  const [autoLogs, setAutoLogs] = useState(false);
  const [groupBy, setGroupBy] = useState<GroupBy>(() => (localStorage.getItem("rzfz.deployments.groupby") as GroupBy) || "none");
  const open = q.data?.find((d) => d.id === openId) || null;
  // #319 deep-link: /models?model=<name> (e.g. from a worker's model-instance
  // row) opens that deployment's detail once its row loads.
  const [params, setParams] = useSearchParams();
  useEffect(() => {
    const want = params.get("model");
    if (!want || !q.data) return;
    const hit = q.data.find((d) => d.model_name === want);
    if (hit) {
      setOpenId(hit.id);
      params.delete("model");
      setParams(params, { replace: true });
    }
  }, [q.data, params, setParams]);
  const refresh = () => qc.invalidateQueries({ queryKey: ["deployments"] });
  const closeDrawer = () => { setOpenId(null); setAutoLogs(false); };
  const setGroup = (g: GroupBy) => { setGroupBy(g); localStorage.setItem("rzfz.deployments.groupby", g); };

  // #2513: grouped by worker, a deployment now shows under EVERY worker that
  // holds one of its instances (groupsFor.ts) — so within THIS row, the
  // Ready/Instances cells must say what's on THIS worker ("n/m here"), not
  // repeat the same fleet-wide number under each worker it appears in. The
  // fleet-wide total is still one hover away via `title`.
  const renderRow = (d: DeploymentRow, groupLabel: string) => {
    const hereInstances = groupBy === "worker" && groupLabel !== "unplaced"
      ? d.instances.filter((i) => i.worker === groupLabel) : null;
    const readyHere = hereInstances?.filter((i) => i.status === "ready").length ?? 0;
    // #2513: `standard-set` is post-install's own internal marker, not an
    // operator tag (see groupsFor.ts) — shown as a "managed" badge instead of
    // a plain tag chip, and left out of the chip list.
    const managed = d.tags?.includes("standard-set");
    const visibleTags = d.tags?.filter((t) => t !== "standard-set") ?? [];
    return (
    <tr key={`${groupLabel}:${d.id}`} {...rowProps(() => setOpenId(d.id), d.id === openId)}>
      <td><StatusDot status={d.health} /><strong>{d.display_name || d.model_name}</strong>
        {/* #2394: verified = catalogue pins every file; else who acknowledged the notice */}
        <span className={`badge ${verificationBadge(d.verification).tone}`} style={{ marginLeft: 6 }}
          title={d.unverified_ack ? `Acknowledged by ${d.unverified_ack.user} at ${d.unverified_ack.at}` : undefined}>
          {verificationBadge(d.verification).label}</span>
        {egressBadge(d.egress) && (
          <span className="badge warn" style={{ marginLeft: 6 }} title={egressBadge(d.egress)!.title}>
            {egressBadge(d.egress)!.label}</span>
        )}
        {/* #3403 */}
        {runnerBadge(d) && (
          <span className="badge warn" style={{ marginLeft: 6 }} title={runnerBadge(d)!.title}>
            {runnerBadge(d)!.label}</span>
        )}
        {/* #3644 */}
        <ParamsStateBadge dep={d} style={{ marginLeft: 6 }} />
        {managed && (
          <span className="badge muted" style={{ marginLeft: 6 }}
            title="Managed by post-install: refresh resets params and task">managed</span>
        )}
        {/* #3267: the exact origin next to the name */}
        {/* #3518: plain text — a click anywhere on the row opens the pane */}
        <OriginLine origin={d.origin} linked={false} />
        {visibleTags.length > 0 && (
          <div className="row-tags" style={{ marginTop: 4 }}>
            {visibleTags.map((t) => <span key={t} className="tagchip ro">{t}</span>)}
          </div>)}</td>
      <td data-label="Workers"><div className="deployment-workers">
        {d.instances.length === 0 ? <span className="muted">Unplaced</span> : d.instances.map((i) => (
          <span key={i.id} className="deployment-worker">
            <span>{i.worker_display_name || i.worker || "Unplaced"}</span>
            <StatusBadge status={i.status} />
          </span>
        ))}
      </div></td>
      <td data-label="Runtime"><RuntimeCell dep={d} /></td>
      <td data-label="Engine">{d.engine}</td>
      <td data-label="Status">{(() => {
        if (d.status === "stopped") return <span className="badge muted">stopped</span>;
        const dt = d.instances.find((i) => i.detail)?.detail || "";
        const pct = dt.match(/(\d+)%/);
        // #296: while pulling, the % lives IN the chip ("pulling 23%").
        if (pct && (d.health === "pulling" || d.health === "loading")) return <span className="badge warn">pulling {pct[1]}%</span>;
        // #2514 (console half): once nothing is actively loading, the
        // persisted reason (admission refusal, node rejection, …) is the
        // useful line — it outlives the instance-level `detail` that
        // triggered it, so show it whenever health says something's wrong.
        const reason = d.health !== "ready" ? d.last_error : null;
        return <>
          <StatusBadge status={d.health} />
          {dt && !pct ? <div className="hint mono"><DetailText text={dt} /></div> : null}
          {reason ? <div className="hint err-reason" title={reason}><DetailText text={reason} /></div> : null}
          {/* #3644: the stored apply refusal outlives a ready health */}
          {d.apply_refusal && d.apply_refusal !== reason
            ? <div className="hint err-reason" title={d.apply_refusal} data-testid="row-apply-refusal">not applied: <DetailText text={d.apply_refusal} /></div> : null}
        </>;
      })()}</td>
      <td data-label="Ready" title={hereInstances ? `${d.ready_instances}/${d.replicas} ready fleet-wide` : undefined}>
        <Badge kind={d.health === "failed" ? "err" : d.ready_instances >= d.replicas ? "ok" : "warn"}>
          {hereInstances ? `${readyHere}/${hereInstances.length} here` : `${d.ready_instances}/${d.replicas}`}
        </Badge>
      </td>
      <td data-label="Instances" className="num" title={hereInstances ? `${d.instances.length} total across all its workers` : undefined}>
        {hereInstances ? `${hereInstances.length}/${d.instances.length} here` : d.instances.length}
      </td>
      <td data-label="Actions"><RowActions dep={d} onChanged={refresh} onLogs={() => { setOpenId(d.id); setAutoLogs(true); }} /></td>
    </tr>
    );
  };

  const head = (
    <thead><tr><th>Model</th><th>Workers</th><th>Runtime</th><th>Engine</th><th>Status</th><th>Ready</th><th>Instances</th><th>Actions</th></tr></thead>
  );

  return (
    <section className="page deployments-page">
      <h1>Deployments</h1>
      <p className="lede">Client-facing model names and their engine instances across workers. Click a row for detail + actions.</p>
      <div className="spread">
        <div className="groupby">
          <span className="gb-label">Group by</span>
          {GROUP_OPTS.map((o) => (
            <button key={o.key} className={"gb-btn" + (groupBy === o.key ? " on" : "")} onClick={() => setGroup(o.key)}>{o.label}</button>
          ))}
        </div>
        <div className="btn-row">
          <span className="muted">{q.data ? `${q.data.length} deployment${q.data.length === 1 ? "" : "s"}` : ""}</span>
          <button className="btn ghost sm" onClick={refresh}>Refresh</button>
          <button className="btn primary" onClick={() => nav("/deploy")}>+ Deploy model</button>
        </div>
      </div>
      <QueryState q={q} isEmpty={(d) => d.length === 0}
        loading={<TableSkeleton rows={4} cols={8} />}
        empty={<div className="empty">No deployments yet. Use “+ Deploy model” to schedule one onto a worker.</div>}>
        {(deps) => (
          <div className="stack-groups">
            {groupsFor(deps, groupBy).map((g) => (
              <div key={g.label || "all"} className="dgroup">
                {groupBy !== "none" && (
                  <div className="group-head"><span>{g.label}</span><span className="group-count">{g.items.length}</span></div>
                )}
                <div className="table-wrap">
                  <table className="rz deployment-table">{head}<tbody>{g.items.map((d) => renderRow(d, g.label))}</tbody></table>
                </div>
              </div>
            ))}
          </div>
        )}
      </QueryState>
      {open && <ModelDrawer dep={open} onClose={closeDrawer} onChanged={refresh} autoLogs={autoLogs} />}
    </section>
  );
}
