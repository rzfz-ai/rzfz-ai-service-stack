import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ApiError, endpoints, waitCommand, type DeploymentRow, type HfQuant } from "../api/client";
import { deployWithFitConfirm } from "../lib/deployWithFitConfirm";
import { defaultQuantIndex, mainWeightQuants } from "../lib/quantDefault";
import { PARAM_SCHEMA, engineForWorker, resolveParams, paramsToSave, deployParams, deployRecommendation, cardEvidenceTitle, effectiveSlots, type FieldSource, type ParamField } from "../lib/paramSchema";
import { Badge, ModelCard, toast } from "./ui";
import { DeployLicense } from "./License";
import { ApplyRefusal, ParamsStateBadge } from "./ParamsApply";
import { applyNow, liveEngineCount, patchParams, saveAndApply } from "../lib/paramsApply";
import { canResubmit, EGRESS_ACK_PROMPT, egressNotice, unverifiedNotice } from "../pages/deployGate";
import { noWorkerHasRoomNow, workerCapacities, workerFit, type WorkerCapacity } from "../lib/workerFit";
import { CHOICE_ADVANCED, CHOICE_DEFAULT, CHOICE_EXPERIMENTAL, CHOICE_STABLE, experimentalTags, initialChoice,
         runnerOptions, runnerPayload, type RunnerInventoryLike } from "../pages/runnerPicker";

// #296 — unified full-screen model editor. Deploy mode fetches the repo itself
// so the quant table, memory impact, params AND the README all live on ONE page:
// picking a quant updates the impact live (no back-and-forth). Shared by Edit.

type Arch = {
  layers: number; kv_heads: number; head_dim: number;
  // #3930: 1 = an MLA latent (one cached tensor), else K and V (2)
  kv_factor?: number;
  // #3930: full | hybrid | sliding | mla | unknown (assumes full attention)
  layout?: string;
  source?: string;
  swa?: { layers: number; kv_heads: number; head_dim: number; window: number };
  // #3930 review: V width when it differs from K (non-MLA kv_lora_rank, a
  // GGUF's value_length), and the sparse-attention indexer's K-only cache
  v_head_dim?: number;
  indexer?: { layers: number; head_dim: number };
} | null;
type DeployProps = {
  mode: "deploy";
  repoId: string;
  task: string;
  recommended?: Record<string, unknown>;   // catalog curated params (else repo.recommended_params)
  recommendedLabel?: FieldSource;          // "house" for catalog, "card" default (HF card)
  preferFile?: string;                     // catalog filename → preselect that quant
  runner?: string | null;                  // #3403: the catalogue's runner channel
  onCancel: () => void; onDone: () => void;
};
type EditProps = { mode: "edit"; deployment: DeploymentRow; onCancel: () => void; onDone: () => void };
type Props = DeployProps | EditProps;

const SRC_BADGE: Record<FieldSource, { txt: string; cls: string } | null> = {
  card: { txt: "card", cls: "src-card" },
  house: { txt: "house", cls: "src-house" },
  set: { txt: "set", cls: "src-set" },
  default: null,
};

function kvBytesPerElem(kvType: string): number {
  const t = (kvType || "").toLowerCase();
  if (t.includes("q8") || t.includes("fp8")) return 1.06;
  if (t.includes("q4")) return 0.56;
  return 2; // f16 / auto
}
const gb = (n: number) => (Math.round(n * 10) / 10).toFixed(1);

// Resident-footprint estimate (weights + KV-cache + compute, GB). Single source
// for the Memory-impact panel AND the est_gb sent for #227 admission control.
// #3930: cached elements per layer, KV head and token — K + V (V may be
// narrower or wider: v_head_dim), or K alone for an MLA latent (kv_factor 1).
export function kvWidth(arch: NonNullable<Arch>): number {
  if (arch.kv_factor === 1) return arch.head_dim;
  return arch.head_dim + (arch.v_head_dim ?? arch.head_dim);
}

export function footprint(engine: string, sizeGb: number, arch: Arch, values: Record<string, unknown>) {
  const isLlama = engine === "llamacpp";
  const ctx = Number(isLlama ? values.ctx_size : values.max_model_len) || 8192;
  const parallel = isLlama ? (Number(values.n_parallel) || 1) : 1;
  const kvType = String((isLlama ? values.cache_type_k : values.kv_cache_dtype) ?? "f16");
  const weights = sizeGb || 0;
  // #1572: `ctx` is the TOTAL KV pool, not a per-slot value — llama.cpp DIVIDES
  // it across `--parallel` slots (core/llm/standard-models.yaml:49 says so in
  // as many words, and #1538 measured n_ctx_slot=262144 at --ctx-size=1048576
  // --parallel=4). Multiplying by `parallel` therefore counted each slot's
  // share as if it were the whole pool: 4x too much at the fleet default, on a
  // number that goes to the #227 admission gate as est_gb. A deploy that fits
  // was refused, and the hint below explained the refusal with the same error.
  // #3498: `arch.layers` counts the context-sized layers only (hybrid /
  // sliding-window models); window layers keep `window + 512` cells per slot.
  // #3930 review: the window cache holds one ubatch beyond the window — the
  // deploy's own ubatch-size when it sets one, else llama.cpp's 512.
  const ubRaw = Number(values.ubatch_size ?? values["ubatch-size"]);
  const ubatch = Number.isFinite(ubRaw) && ubRaw >= 1 ? Math.trunc(ubRaw) : 512;
  const swa = isLlama && arch && arch.swa ? arch.swa : null;
  const swaKv = swa ? (2 * swa.layers * swa.kv_heads * swa.head_dim
    * Math.min(ctx, (swa.window + ubatch) * parallel) * kvBytesPerElem(kvType)) / 1e9 : 0;
  const idx = isLlama && arch && arch.indexer ? arch.indexer : null;
  const idxKv = idx ? (idx.layers * idx.head_dim * ctx * kvBytesPerElem(kvType)) / 1e9 : 0;
  const kv = (isLlama && arch ? (arch.layers * arch.kv_heads * kvWidth(arch) * ctx * kvBytesPerElem(kvType)) / 1e9 : 0) + swaKv + idxKv;
  const compute = weights ? Math.max(1.2, weights * 0.06) : 1.2;
  return { isLlama, ctx, parallel, kvType, weights, kv, compute, total: weights + kv + compute };
}

// #3930: what the KV estimate rests on, in words. A layout the manager could
// not read is charged as full attention on every layer — safe, but possibly
// far too high — and the operator must see that instead of a silent number.
export function layoutNote(arch: Arch): string | null {
  if (!arch) return null;
  const from = arch.source ? ` (from the ${arch.source})` : "";
  switch (arch.layout) {
    case "full": return `Estimate: full attention on all ${arch.layers} layers${from}.`;
    case "hybrid": return `Estimate: ${arch.layers} layers keep a context-sized KV cache; the others are linear/recurrent and keep none${from}.`;
    case "sliding": return `Estimate: ${arch.layers} full-attention layers; ${arch.swa ? arch.swa.layers : 0} sliding-window layers keep a ${arch.swa ? arch.swa.window : 0}-token window${from}.`;
    case "mla": return `Estimate: MLA, one ${arch.head_dim}-wide latent per layer and token${from}.`;
    default: return `Estimate: layout unknown, assumes full attention on every layer — the real footprint may be much lower${from}.`;
  }
}

// #3930 review: the indexer's own key cache, named when the model has one.
export function indexerNote(arch: Arch): string | null {
  if (!arch || !arch.indexer) return null;
  return `Plus the sparse-attention indexer: one ${arch.indexer.head_dim}-wide key per layer and token on ${arch.indexer.layers} layers.`;
}

// #3930: the KV line under the bar; an MLA latent is ONE tensor (leading 1·).
export function kvFormula(arch: NonNullable<Arch>, ctx: number, kvType: string): string {
  const tensors = arch.kv_factor === 1 ? 1 : 2;
  if (tensors === 2 && arch.v_head_dim != null && arch.v_head_dim !== arch.head_dim) {
    return `${arch.layers}L·${arch.kv_heads}kv·(${arch.head_dim}+${arch.v_head_dim})d·${ctx}ctx·${kvBytesPerElem(kvType)}B`;
  }
  return `${tensors}·${arch.layers}L·${arch.kv_heads}kv·${arch.head_dim}d·${ctx}ctx·${kvBytesPerElem(kvType)}B`;
}

// #3930: a deployment's admission footprint and what it rests on — llama.cpp's
// own projection (model / context / compute, measured on a worker in the
// runner image) or the formula estimate.
export function footprintNote(dep: { est_gb?: number | null; est_source?: string | null;
  est_projection?: { model_mib: number; context_mib: number; compute_mib: number; mmproj_mib: number;
                     worker: string; host_mib?: number; lazy_mib?: number; lazy_resident?: boolean } | null }): string {
  if (dep.est_gb == null) return "unknown";
  const p = dep.est_projection;
  if (dep.est_source === "engine projection" && p) {
    const mm = p.mmproj_mib ? ` + projector ${p.mmproj_mib}` : "";
    let host = "";
    if (p.host_mib != null) {
      host = ` · host RAM ${p.host_mib} MiB`;
      if (p.lazy_mib && p.lazy_resident !== false) {
        host += ` incl. a ${p.lazy_mib} MiB per-layer token table kept resident (--load-mode mmap --lazy-mode on reads it on demand)`;
      } else if (p.lazy_mib) {
        host += `; the ${p.lazy_mib} MiB per-layer token table is read on demand`;
      }
    }
    return `${dep.est_gb.toFixed(1)} GB — engine projection on ${p.worker} (model ${p.model_mib} + context ${p.context_mib} + compute ${p.compute_mib}${mm} MiB)${host}`;
  }
  // an estimate that stays, and why (speculative decoding: the projection
  // does not include the draft model or MTP layers)
  if (dep.est_source && dep.est_source.startsWith("estimate:")) return `${dep.est_gb.toFixed(1)} GB — ${dep.est_source}`;
  return `${dep.est_gb.toFixed(1)} GB — estimate (replaced by the engine's projection at the next launch)`;
}

function ImpactPanel({ engine, sizeGb, arch, values, workers, selected, onSelect }: {
  engine: string; sizeGb: number; arch: Arch;
  values: Record<string, unknown>; workers: WorkerCapacity[];
  selected: string; onSelect: (id: string) => void;
}) {
  const { isLlama, ctx, parallel, kvType, weights, kv, compute, total } = footprint(engine, sizeGb, arch, values);
  const scale = Math.max(total, ...workers.map((w) => w.budget_gb ?? w.total_gb), 1);
  const seg = (v: number, cls: string) => v > 0 ? <span className={cls} style={{ width: `${(v / scale) * 100}%` }} /> : null;

  return (
    <div className="impact-block">
      <h4 className="box-sub">Memory impact</h4>
      {!weights ? (
        <p className="sub">Pick a quant to see its footprint.</p>
      ) : (
        <>
          <div className="ibar">{seg(weights, "seg-w")}{seg(kv, "seg-k")}{seg(compute, "seg-o")}</div>
          <div className="legend">
            <span><i className="seg-w" />Weights <b className="mono">{gb(weights)}</b></span>
            {isLlama && <span><i className="seg-k" />KV-cache <b className="mono">{arch ? gb(kv) : "?"}</b>{arch && <span className="muted"> estimate</span>}</span>}
            <span><i className="seg-o" />Compute <b className="mono">{gb(compute)}</b></span>
            <span>Total <b className="mono">≈ {gb(total)} GB</b></span>
          </div>
          {isLlama && !arch && <div className="hint" style={{ marginTop: 6 }}>Model config unavailable — KV-cache not estimated (weights + compute only).</div>}
          {!isLlama && <div className="hint" style={{ marginTop: 6 }}>{engine} manages KV as a paged pool bounded by gpu_memory_utilization — not added here.</div>}
          {isLlama && arch && <p className="hint" style={{ marginTop: 8, marginBottom: 2 }}>KV = {kvFormula(arch, ctx, kvType)} — the pool is shared by {parallel} slot(s) ({Math.floor(ctx / parallel)} ctx each); changes live with Context.</p>}
          {isLlama && arch && <p className={arch.layout && arch.layout !== "unknown" ? "hint" : "hint warn"} data-testid="kv-layout" style={{ marginTop: 2, marginBottom: 2 }}>{layoutNote(arch)}</p>}
          {isLlama && arch && arch.indexer && <p className="hint" data-testid="kv-indexer" style={{ marginTop: 2, marginBottom: 2 }}>{indexerNote(arch)}</p>}
        </>
      )}
      {/* worker chooser — click a row to place there (replaces the combobox) */}
      <h4 className="box-sub" style={{ marginTop: 14 }}>Place on worker</h4>
      <button type="button" className={`wfit clickable${selected === "__cache__" ? " on" : ""}`} onClick={() => onSelect("__cache__")}>
        <span><span className={`rz-radio${selected === "__cache__" ? " on" : ""}`} aria-hidden />📦 Model cache <span className="muted">— store only, no worker</span></span>
        <span className="muted mono">{weights ? `${gb(weights)} GB` : ""}</span>
      </button>
      <button type="button" className={`wfit clickable${selected === "" ? " on" : ""}`} onClick={() => onSelect("")}>
        <span><span className={`rz-radio${selected === "" ? " on" : ""}`} aria-hidden />Auto <span className="muted">— first ready worker</span></span>
        <span className="muted">picks the engine</span>
      </button>
      {/* #2843: Auto must not look safe when the server will refuse it. */}
      {noWorkerHasRoomNow(weights ? total : 0, workers) && (
        <div className="hint" style={{ marginTop: 6 }}>No worker has room now: the server will refuse this deploy until memory is freed.</div>
      )}
      {workers.length === 0 ? <div className="hint" style={{ marginTop: 6 }}>No worker reports a memory budget yet.</div> :
        workers.map((w) => {
          // #2843: the admission numbers (budget, committed, measured free),
          // not the card's total memory — the same legs the 409 decides with.
          const fit = workerFit(weights ? total : 0, w);
          return (
            <button type="button" className={`wfit clickable${selected === w.id ? " on" : ""}`} key={w.id} onClick={() => onSelect(w.id)} title={fit.detail || undefined}>
              <span><span className={`rz-radio${selected === w.id ? " on" : ""}`} aria-hidden /><span className={`dot ${fit.level}`} /><b>{w.name}</b>
                {fit.detail && <span className="muted"> — {fit.detail}</span>}</span>
              <span className={fit.level === "muted" ? "muted mono" : "mono"}>{fit.label}</span>
            </button>
          );
        })}
    </div>
  );
}

// serve-mode guessed from the repo name (embedding / reranker families) — the
// operator can still override. GGUF cards rarely carry a pipeline tag.
function inferTask(repoId: string): "chat" | "embed" | "rerank" | null {
  const s = repoId.toLowerCase();
  if (/(rerank|reranker|cross-encoder)/.test(s)) return "rerank";
  if (/(embed|embedding|\bbge\b|\bgte\b|\be5\b|nomic|minilm|mxbai)/.test(s)) return "embed";
  return null;
}

function slug(s: string): string {
  return s.toLowerCase().replace(/[^a-z0-9._-]/g, "-").replace(/-+/g, "-").replace(/^-|-$/g, "");
}

// #296 tags: pick from the central catalog (chips) or type a new one; new tags
// are stored centrally when the deployment is saved (derived from all deployments).
function TagField({ value, onChange }: { value: string[]; onChange: (t: string[]) => void }) {
  const all = useQuery({ queryKey: ["tags"], queryFn: endpoints.tags });
  const [draft, setDraft] = useState("");
  const has = (t: string) => value.some((v) => v.toLowerCase() === t.toLowerCase());
  const add = (t: string) => { const s = t.trim(); if (s && !has(s)) onChange([...value, s]); setDraft(""); };
  const suggestions = (all.data ?? []).filter((t) => !has(t));
  return (
    <div className="tagfield">
      <div className="tagchips">
        {value.length === 0 && <span className="hint" style={{ margin: 0 }}>no tags yet</span>}
        {value.map((t) => (
          <span key={t} className="tagchip on">{t}
            <button type="button" aria-label={`remove ${t}`} onClick={() => onChange(value.filter((x) => x !== t))}>×</button>
          </span>
        ))}
      </div>
      <div className="tagadd">
        <input value={draft} placeholder="add a tag…" onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); add(draft); } }} />
        <button type="button" className="btn sm ghost" disabled={!draft.trim()} onClick={() => add(draft)}>+ add</button>
      </div>
      {suggestions.length > 0 && (
        <div className="tagsuggest">
          {suggestions.map((t) => <button type="button" key={t} className="tagchip" onClick={() => add(t)}>+ {t}</button>)}
        </div>
      )}
    </div>
  );
}

export function ModelEditor(props: Props) {
  const isDeploy = props.mode === "deploy";
  // #304: edit mode's "move to worker" control needs the same worker/budget
  // list ImpactPanel uses for deploy — fetch it in BOTH modes now.
  const workers = useQuery({ queryKey: ["workers"], queryFn: endpoints.workers });
  // deploy mode fetches the repo → quants + README + arch on ONE page
  const repoQ = useQuery({
    queryKey: ["hf-repo", isDeploy ? props.repoId : ""],
    queryFn: () => endpoints.hfRepo((props as DeployProps).repoId),
    enabled: isDeploy,
  });
  // #3402: an importance matrix / MTP head / projector is never offered as the weights.
  const quants: HfQuant[] = useMemo(
    () => mainWeightQuants((isDeploy && repoQ.data?.quants) || []), [isDeploy, repoQ.data]);
  const arch: Arch = (isDeploy && repoQ.data?.arch) || null;
  // #307: which quants are already in the master cache (match by filename) → can
  // deploy with no external download (matters offline). Refreshes as models are pulled.
  const cacheQ = useQuery({ queryKey: ["registry-models"], queryFn: endpoints.registryModels, enabled: isDeploy });
  const cachedNames = useMemo(
    () => new Set((cacheQ.data?.models ?? []).flatMap((m) => m.files.map((f) => f.name))),
    [cacheQ.data]);
  const qCached = (q: HfQuant) => q.files.length > 0 && q.files.every((f) => cachedNames.has(f.split("/").pop() || f));

  // selected quant (default: preferFile match → smallest sized → first; #3402 never an auxiliary file)
  const [selIdx, setSelIdx] = useState(0);
  const [selInit, setSelInit] = useState(false);
  useEffect(() => {
    if (selInit || quants.length === 0) return;
    const idx = defaultQuantIndex(quants, (props as DeployProps).preferFile);
    setSelIdx(Math.max(0, idx)); setSelInit(true);
  }, [quants, selInit, props]);
  const selQuant = quants[selIdx];

  const repoBase = isDeploy ? ((props.repoId.split("/").pop() || props.repoId).replace(/-?gguf$/i, "")) : "";
  const [name, setName] = useState("");
  const [nameEdited, setNameEdited] = useState(false);
  useEffect(() => {  // auto-name from repo + quant until the operator edits it
    if (props.mode === "edit") { setName(props.deployment.model_name); return; }
    if (!nameEdited) setName(slug(selQuant ? `${repoBase}-${selQuant.label}` : repoBase));
  }, [selQuant, repoBase, nameEdited, props]);

  // serve mode: catalog entries carry a curated task; HF-browser deploys guess
  // from the repo name (embedding / reranker families). Operator can override.
  const inferredTask = isDeploy ? inferTask((props as DeployProps).repoId) : null;
  const catalogTask = isDeploy && (props as DeployProps).recommendedLabel === "house";
  const [task, setTask] = useState(
    isDeploy ? (catalogTask ? (props as DeployProps).task : (inferredTask ?? (props as DeployProps).task)) : props.deployment.task,
  );
  const [taskEdited, setTaskEdited] = useState(false);
  const taskGuessed = isDeploy && !catalogTask && !taskEdited && !!inferredTask && task === inferredTask;
  const [workerId, setWorkerId] = useState("");
  // #549 R1 / #3403 — the runner: the node's default, the experimental
  // channel, or one image the chosen worker REPORTS (list_runner_images);
  // typing a reference is the advanced fallback. A catalogue model that needs
  // the experimental runner starts on that channel.
  const [runnerChoice, setRunnerChoice] = useState(
    initialChoice(isDeploy ? (props as DeployProps).runner : null));
  const [runnerImage, setRunnerImage] = useState("");
  // #284: deploy-time replica count — instances to place across workers in
  // one action. Edit mode already shows/changes replicas via PATCH's own
  // stepper (Models.tsx); this is deploy-mode only.
  const [replicas, setReplicas] = useState(1);
  const [tags, setTags] = useState<string[]>(props.mode === "edit" ? (props.deployment.tags ?? []) : []);

  // #3403: the chosen worker's runner inventory, and which tags are experimental.
  const runnerInv = useQuery({
    queryKey: ["runner-inventory", workerId],
    enabled: isDeploy && !!workerId && workerId !== "__cache__",
    staleTime: 60_000,
    queryFn: async () => {
      const c = await waitCommand(await endpoints.listRunnerImages(workerId, { revalidate: true }), { pollMs: 750 });
      return c.status === "done" ? (c.result as unknown as RunnerInventoryLike) : null;
    },
  });
  const regCat = useQuery({ queryKey: ["registry-catalog"], queryFn: endpoints.registryCatalog, enabled: isDeploy });
  const runnerOpts = useMemo(
    () => runnerOptions(runnerInv.data ? [runnerInv.data] : [], experimentalTags(regCat.data?.runner_targets)),
    [runnerInv.data, regCat.data]);

  const engine = useMemo(() => {
    if (props.mode === "edit") return props.deployment.engine || "llamacpp";
    const w = (workers.data ?? []).find((x) => x.id === workerId);
    return engineForWorker(w?.hardware, w?.engine);
  }, [props, workers.data, workerId]);

  // #1604: the params the deployment ALREADY has, needed twice — to resolve
  // what the fields show, and to carry through what the schema cannot show
  // when the editor saves. One definition, so the two can never disagree.
  const existing = useMemo(
    () => (props.mode === "edit" ? (props.deployment.params ?? {}) : {}) as Record<string, unknown>,
    [props]);

  // #2536: the recommendation + label, computed once: the fields are resolved
  // from it and a deploy sends from it.
  const deployRec = useMemo(
    () => deployRecommendation(
      props.mode, (props as DeployProps).recommended,
      repoQ.data?.recommended_params as Record<string, unknown> | undefined,
      (props as DeployProps).recommendedLabel),
    [props, repoQ.data]);
  const initial = useMemo(
    () => resolveParams(engine, existing, deployRec.rec, deployRec.label),
    [engine, existing, deployRec]);

  const [values, setValues] = useState<Record<string, unknown>>(initial.values);
  const [seen, setSeen] = useState(engine + "|" + Object.keys(initial.values).length + "|" + JSON.stringify((props as DeployProps).recommended ?? repoQ.data?.recommended_params ?? {}));
  const sig = engine + "|" + Object.keys(initial.values).length + "|" + JSON.stringify((props as DeployProps).recommended ?? repoQ.data?.recommended_params ?? {});
  if (sig !== seen) { setSeen(sig); setValues(initial.values); }  // re-resolve on engine switch / recommended arrival
  const [raw, setRaw] = useState(false);
  const [rawText, setRawText] = useState("");
  const [showReadme, setShowReadme] = useState(true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  // #2394: the manager's notice for a model that is not a verified catalogue
  // entry; the deploy is resubmitted only once the operator ticks the box.
  const [notice, setNotice] = useState<string | null>(null);
  const [acknowledged, setAcknowledged] = useState(false);
  // #3394: the manager's notice for a model that carries a risk flag (e.g. the
  // Qwen3.8 family). Not a refusal — the deploy goes through once ticked. It
  // comes before the unverified notice, so a deploy can need both boxes.
  const [egressNote, setEgressNote] = useState<string | null>(null);
  const [egressAck, setEgressAck] = useState(false);
  // An acknowledgement is for the selection it was given for.
  useEffect(() => {
    setNotice(null); setAcknowledged(false); setEgressNote(null); setEgressAck(false);
  }, [selIdx, workerId]);

  // height-link the side panels to the middle column (3-col layout only):
  // README caps to the Parameters height; the Weights rail caps to Parameters +
  // Placement box height — both scroll internally. Measured live (group toggles,
  // worker rows). Disabled (natural height) below the stacked breakpoint.
  const paramsRef = useRef<HTMLDivElement>(null);
  const placeRef = useRef<HTMLDivElement>(null);
  const [caps, setCaps] = useState<{ p: number; pl: number }>({ p: 0, pl: 0 });
  useLayoutEffect(() => {
    if (!isDeploy) return;
    const wide = window.matchMedia("(min-width: 1081px)");
    const measure = () => {
      if (!wide.matches) { setCaps({ p: 0, pl: 0 }); return; }
      setCaps({ p: paramsRef.current?.offsetHeight ?? 0, pl: placeRef.current?.offsetHeight ?? 0 });
    };
    measure();
    const ro = new ResizeObserver(measure);
    if (paramsRef.current) ro.observe(paramsRef.current);
    if (placeRef.current) ro.observe(placeRef.current);
    wide.addEventListener("change", measure);
    return () => { ro.disconnect(); wide.removeEventListener("change", measure); };
  }, [isDeploy]);

  const groups = PARAM_SCHEMA[engine] || PARAM_SCHEMA.llamacpp;
  function set(k: string, v: unknown) { setValues((cur) => ({ ...cur, [k]: v })); }
  function coerce(f: ParamField, raw0: string): unknown {
    if (f.type === "number") { const n = Number(raw0); return Number.isNaN(n) ? raw0 : n; }
    return raw0;
  }
  function openRaw() { setRawText(JSON.stringify(values, null, 2)); setRaw(true); }
  function applyRaw() {
    try { setValues(JSON.parse(rawText)); setRaw(false); setErr(null); }
    catch { setErr("Advanced JSON is not valid."); }
  }

  // #2843: the gate's numbers per worker — budget, committed, measured free.
  const budgets: WorkerCapacity[] = workerCapacities(workers.data ?? []);

  // #3644: engines a save could apply to (none → a single Save), and the last
  // apply-params refusal, kept ON SCREEN — the params are saved, not applied.
  const canApply = props.mode === "edit" && liveEngineCount(props.deployment) > 0;
  const [applyFail, setApplyFail] = useState<{ reason: string; hint: string } | null>(null);

  // #304: reassign — move the running instance to a different worker. Only
  // meaningful in edit mode, and only when there is exactly ONE live (non-
  // failed) instance: 0 means nothing to move, >1 is ambiguous for this
  // single-target picker (the server itself 422s an ambiguous reassign
  // without an instance_id, which this control never sends).
  const liveInstances = props.mode === "edit"
    ? props.deployment.instances.filter((i) => i.status !== "failed") : [];
  const currentWorkerId = liveInstances.length === 1 ? liveInstances[0].worker_id : null;
  const [reassignTarget, setReassignTarget] = useState("");
  const [reassignBusy, setReassignBusy] = useState(false);
  const [reassignErr, setReassignErr] = useState<string | null>(null);
  async function reassign() {
    if (props.mode !== "edit" || !reassignTarget) return;
    setReassignBusy(true); setReassignErr(null);
    try {
      await endpoints.reassignDeployment(props.deployment.id, reassignTarget);
      toast("Reassign scheduled — moving to the new worker", "ok");
      props.onDone();
    } catch (e) {
      setReassignErr(e instanceof ApiError ? e.message : String(e));
    } finally {
      setReassignBusy(false);
    }
  }

  async function submit(apply = false) {
    if (props.mode === "deploy" && !selQuant) { setErr("Pick a quant to deploy."); return; }
    setBusy(true); setErr(null); setApplyFail(null);
    try {
      if (props.mode === "deploy" && workerId === "__cache__") {
        // #307: cache-only target — mirror HF → Zot, no worker deploy.
        const r = await endpoints.mirrorModel({
          hf_repo: props.repoId, files: selQuant.files, name: name.trim(), tag: selQuant.label,
        });
        toast(`Caching ${r.repo}:${r.tag} on ${r.worker} — runs in the background`, "ok");
      } else if (props.mode === "deploy") {
        // #227 send the footprint estimate so the manager can gate over-subscription.
        const est_gb = Math.round(footprint(engine, selQuant?.size_gb ?? 0, arch, values).total * 10) / 10;
        // #301: this is the path that carries est_gb, so it is the one the
        // gate refuses most often — offer the force decision with the gate's
        // numbers instead of only reporting the 409.
        // #1256: `selQuant.files` is a QUANT grouping — a repo-level vision
        // projector is not in it and cannot be. The manager completes the list
        // with the manifest's projector on POST /api/deployments, so this
        // editor deliberately sends the quant's files unchanged.
        const r = await deployWithFitConfirm({
          model_name: name.trim(), served_model: name.trim(), files: selQuant.files,
          hf_repo: props.repoId, task, worker_id: workerId || undefined, params: deployParams(values, deployRec.rec, deployRec.label), tags, est_gb,
          ...runnerPayload(runnerChoice, runnerImage), replicas,
          acknowledge_unverified: canResubmit(notice, acknowledged),
          acknowledge_egress_risk: canResubmit(egressNote, egressAck),
        });
        if (!r) { setBusy(false); return; }   // declined — leave the editor open
        toast(`Deploy scheduled: ${r.instance_id} on ${r.worker}`, "ok");
      } else {
        // #1604: PATCH replaces `params` wholesale, so send what the schema does
        // NOT cover as well — otherwise an unchanged save deletes it.
        // #3498: only the fields changed since the form opened are written.
        const body = { params: paramsToSave(values, existing, initial.values), task, tags };
        if (apply) {
          // #566 (C3): the redeploy IS apply-params — per instance: unload the
          // old engine, enqueue a fresh load from the saved desired state.
          // #3644: a refusal (#2520, any 409) is NOT a failed save (the PATCH
          // landed) and NOT a success either: the editor stays open with the
          // reason and the next step. Closing it lost the toast unseen.
          const r = await saveAndApply(endpoints, props.deployment.id, body);
          if (!r) return;   // #3930: declined — nothing saved, the editor stays open
          r.warnings.forEach((w) => toast(w, "warn"));
          if (!r.applied) { setApplyFail({ reason: r.reason, hint: r.hint }); return; }
          toast(`Saved — relaunching ${r.relaunched} engine(s) with the new params`, "ok");
        } else {
          const p = await patchParams(endpoints, props.deployment.id, body);
          if (!p.saved) return;   // #3930: declined — nothing saved
          p.warnings.forEach((w) => toast(w, "warn"));
          toast(canApply ? "Saved only — NOT applied: the running engine keeps its current flags until you apply"
                         : "Saved — applies when the engine is next started or deployed", canApply ? "warn" : "ok");
        }
      }
      props.onDone();
    } catch (e) {
      const en = e instanceof ApiError ? egressNotice(e.detail) : null;
      if (en) { setEgressNote(en); setEgressAck(false); return; }
      const n = e instanceof ApiError ? unverifiedNotice(e.detail) : null;
      if (n) { setNotice(n); setAcknowledged(false); return; }
      setErr(e instanceof ApiError ? e.message : String(e));
    } finally { setBusy(false); }
  }

  async function retryApply() {
    if (props.mode !== "edit") return;
    setBusy(true); setApplyFail(null);
    try {
      const r = await applyNow(endpoints, props.deployment.id);
      if (!r.applied) { setApplyFail({ reason: r.reason, hint: r.hint }); return; }
      toast(`Relaunching ${r.relaunched} engine(s) with the saved params`, "ok");
      props.onDone();
    } finally { setBusy(false); }
  }

  const readme = isDeploy ? repoQ.data?.readme_md : "";
  const SERVE_MODES: [string, string][] = [["chat", "Chat"], ["embed", "Embeddings"], ["rerank", "Rerank"]];
  const serveModes = (
    <div className="segmented">
      {SERVE_MODES.map(([v, l]) => (
        <button key={v} type="button" className={`seg${task === v ? " on" : ""}`} onClick={() => { setTask(v); setTaskEdited(true); }}>{l}</button>
      ))}
    </div>
  );
  const paramsInner = (
    <>
      <div className="spread"><h3 style={{ margin: 0 }}>Parameters</h3>
        <button className="btn sm ghost" onClick={raw ? () => setRaw(false) : openRaw}>{raw ? "⌃ structured" : "⌄ Advanced (raw JSON)"}</button></div>
      <p className="sub">Pre-filled from the model card (<span className="src-badge src-card">card</span>), house defaults (<span className="src-badge src-house">house</span>), else the engine default. Edit only what you need.</p>
      {raw ? (
        <>
          <textarea className="mono raw-json" rows={16} value={rawText} onChange={(e) => setRawText(e.target.value)} />
          <button className="btn sm" style={{ marginTop: 8 }} onClick={applyRaw}>Apply JSON</button>
        </>
      ) : (
        groups.map((g) => (
          <details key={g.title} className="pgroup" open>
            <summary>{g.title}</summary>
            <div className="pgrid">
              {g.fields.map((f) => {
                const badge = SRC_BADGE[initial.source[f.key]];
                // #3630: a CARD badge shows where in the card the value stands
                const badgeTitle = initial.source[f.key] === "card"
                  ? cardEvidenceTitle(repoQ.data?.recommended_evidence, f.key) ?? "From the model card"
                  : initial.source[f.key] === "house" ? "House default or curated catalogue value" : undefined;
                return (
                  <div className="field" key={f.key}>
                    <label>{f.label}{badge && <span className={`src-badge ${badge.cls}`} title={badgeTitle}>{badge.txt}</span>}{f.hint && <span className="hint">{f.hint}</span>}</label>
                    {f.type === "bool" ? (
                      <select value={String(values[f.key])} onChange={(e) => set(f.key, e.target.value === "true")}>
                        <option value="true">on</option><option value="false">off</option>
                      </select>
                    ) : f.type === "select" ? (
                      <select value={String(values[f.key])} onChange={(e) => set(f.key, e.target.value)}>
                        {f.options!.map((o) => <option key={String(o)} value={String(o)}>{f.optionLabels?.[String(o)] ?? o}</option>)}
                      </select>
                    ) : (
                      <input className="mono" type="number" step={f.step} min={f.min} max={f.max}
                        value={String(values[f.key] ?? "")} onChange={(e) => set(f.key, coerce(f, e.target.value))} />
                    )}
                  </div>
                );
              })}
            </div>
          </details>
        ))
      )}
      {engine === "llamacpp" && (() => {
        // #3498: what the engine will launch with once saved — computed from
        // the params this Save would send, so an unset value says so instead
        // of showing the form's placeholder default.
        let eff;
        try {
          eff = effectiveSlots(isDeploy ? deployParams(values, deployRec.rec, deployRec.label)
                                        : paramsToSave(values, existing, initial.values));
        } catch { return null; }
        return (
          <p className="sub" data-testid="effective-slots">
            Launches with {eff.parallel ?? "the engine's default"} slot{eff.parallel === 1 ? "" : "s"}
            {eff.ctx !== null && <>, context {eff.ctx.toLocaleString()} tokens
              {eff.perSlot !== null ? <> ({eff.perSlot.toLocaleString()} per slot{eff.unified ? ", unified KV" : ""})</> : null}</>}.
          </p>
        );
      })()}
      {engine === "llamacpp" && values.spec_type === "draft-mtp" && (
        <div className="callout" role="note">
          MTP needs a GGUF with embedded nextn prediction layers. Layer metadata is unavailable;
          check the model documentation before enabling MTP. Params apply on the next (re)deploy.
        </div>
      )}
    </>
  );

  return (
    <section className="page editor-page">
      <button className="btn ghost sm back-top" onClick={props.onCancel}>← back</button>
      <h1 className="editor-h1">{props.mode === "deploy" ? "Deploy a model" : `Edit ${props.deployment.model_name}`}</h1>

      {isDeploy ? (
        <div className="editor-grid deploy3">
          {/* col 1, rows 1-2 — Weights (quant selector); caps to Params + Placement height */}
          <div className="card panel gc-weights" style={caps.p && caps.pl ? { maxHeight: caps.p + caps.pl + 16 } : undefined}>
            <h3>Weights</h3>
            <p className="sub"><span className="mono" style={{ fontSize: 12 }}>{props.repoId}</span> — pick a quant
              {quants.length > 0 && <span className="quant-count"> · {quants.length} quants, smallest first</span>}</p>
            {repoQ.isLoading ? <div className="loading">Loading quants…</div>
              : repoQ.data?.note ? <div className="callout warn">{repoQ.data.note}</div>
              : quants.length === 0 ? <div className="empty">No GGUF quants in this repo.</div>
              : (
                <div className="table-wrap grow-scroll">
                  <table className="rz">
                    <thead><tr><th>Quant</th><th>Size</th><th>Fits</th></tr></thead>
                    <tbody>
                      {/* CUI-16: a shared `name` makes these ONE radiogroup —
                          arrow keys move between quants and the table is a
                          single tab stop, instead of a dozen. `onChange` (not a
                          readOnly radio + row click alone) is what the native
                          keyboard behaviour drives; the row click stays for
                          pointer users. */}
                      {quants.map((q, i) => (
                        <tr key={q.label + q.files[0]} aria-selected={i === selIdx}
                          onClick={() => setSelIdx(i)} style={{ cursor: "pointer" }}>
                          <td><input type="radio" name="quant-select" value={q.label}
                            checked={i === selIdx} onChange={() => setSelIdx(i)}
                            aria-label={`Quant ${q.label}`} style={{ width: "auto", marginRight: 8 }} />
                            <b>{q.label}</b>{q.parts > 1 ? <span className="muted"> · {q.parts} parts</span> : null}
                              {qCached(q) && <span className="badge ok" style={{ marginLeft: 6 }} title="already in the model cache — deploys with no external download">✓ cached</span>}</td>
                          <td className="num mono">{q.size_gb ? `${q.size_gb} GB` : "—"}</td>
                          <td>{budgets.length === 0 || !q.size_gb ? <span className="muted">—</span> :
                            budgets.map((w) => {
                              // #2843: the same verdict as the worker rows, for this quant.
                              const ft = workerFit(footprint(engine, q.size_gb, arch, values).total, w);
                              return <span key={w.id} title={`${w.name}: ${ft.label}${ft.detail ? " — " + ft.detail : ""}`} style={{ marginRight: 4 }}>
                                <Badge kind={ft.level === "ok" ? "ok" : ft.level === "warn" ? "warn" : "err"}>{ft.level === "ok" ? "✓" : ft.level === "warn" ? "~" : "✗"} {w.name}</Badge></span>;
                            })}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  {/* #3628: files kept out of the list on purpose are named, greyed, with the reason */}
                  {(repoQ.data?.auxiliary?.length ?? 0) > 0 && (
                    <details className="aux-files">
                      <summary>{repoQ.data!.auxiliary!.length} more GGUF file(s) — not model weights</summary>
                      <ul>
                        {repoQ.data!.auxiliary!.map((a) => (
                          <li key={a.file}><span className="mono">{a.file}</span>
                            {a.size_gb ? <span className="muted"> · {a.size_gb} GB</span> : null}
                            <div className="hint">{a.kind}: {a.reason}</div></li>
                        ))}
                      </ul>
                    </details>
                  )}
                </div>
              )}
          </div>

          {/* col 2, row 1 — Parameters (drives the height of the row) */}
          <div className="card panel gc-params" ref={paramsRef}>{paramsInner}</div>

          {/* col 3, row 1 — Model card; caps to the Parameters height, scrolls */}
          <div className="card panel gc-readme" style={caps.p ? { maxHeight: caps.p } : undefined}>
            <div className="spread"><h3 style={{ margin: 0 }}>Model card</h3>
              {readme && <button className="btn sm ghost" onClick={() => setShowReadme((v) => !v)}>{showReadme ? "Hide" : "Show"}</button>}</div>
            {/* #3299: licence + model-card link before the deploy — also offline */}
            <DeployLicense repoId={props.repoId} license={repoQ.data?.license}
              error={repoQ.error} loading={repoQ.isLoading} />
            {repoQ.isLoading ? <div className="loading">Loading…</div>
              : !readme ? <p className="sub">No model card.</p>
              : showReadme ? <div className="readme editor-readme grow-scroll"><ModelCard md={readme} repoId={props.repoId} /></div> : null}
          </div>

          {/* row 2, cols 2-3 — Placement & deploy: fields left, memory + worker choice right */}
          <div className="card panel deploy-box gc-deploy" ref={placeRef}>
            <h3>Placement &amp; deploy</h3>
            <div className="deploy-cols">
              <div className="dc-left">
                <div className="field"><label>Model name <span className="hint">what /v1 exposes</span></label>
                  <input value={name} onChange={(e) => { setName(e.target.value); setNameEdited(true); }} /></div>
                <div className="field"><label>Serve mode {taskGuessed && <span className="src-badge src-card">from name</span>}</label>
                  {serveModes}</div>
                <div className="field"><label>Replicas <span className="hint">instances to deploy across workers</span></label>
                  <div className="stepper">
                    <button type="button" onClick={() => setReplicas((n) => Math.max(1, n - 1))} disabled={replicas <= 1} aria-label="decrease">−</button>
                    <input className="n" value={replicas} readOnly aria-label="replica count" />
                    <button type="button" onClick={() => setReplicas((n) => n + 1)} aria-label="increase">+</button>
                  </div></div>
                <div className="field"><label>Tags <span className="hint">group / find models</span></label>
                  <TagField value={tags} onChange={setTags} /></div>
                {workerId !== "__cache__" && (
                  /* #549 / #3403: what the workers report, not a typed guess */
                  <div className="field"><label>Runner <span className="hint">which llama.cpp build serves it</span></label>
                    <select value={runnerChoice} onChange={(e) => setRunnerChoice(e.target.value)} aria-label="runner">
                      <option value={CHOICE_DEFAULT}>Node default{isDeploy && (props as DeployProps).runner === "experimental" ? " (the catalogue picks experimental)" : " (stable)"}</option>
                      <option value={CHOICE_STABLE}>Stable channel</option>
                      <option value={CHOICE_EXPERIMENTAL}>Experimental channel (newer llama.cpp, no stability promise)</option>
                      {runnerOpts.length > 0 && (
                        <optgroup label={`Images on this worker`}>
                          {runnerOpts.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                        </optgroup>
                      )}
                      <option value={CHOICE_ADVANCED}>Advanced: type a reference…</option>
                    </select>
                    {!workerId && <div className="hint">Pick a worker to list the runner images it holds.</div>}
                    {runnerInv.isFetching && <div className="hint">asking the worker for its runner images…</div>}
                    {runnerChoice === CHOICE_ADVANCED && (
                      <input className="mono" value={runnerImage} onChange={(e) => setRunnerImage(e.target.value)}
                        placeholder="registry/runners/llama-runner:<tag>" style={{ marginTop: 6 }} />
                    )}
                    {runnerChoice === CHOICE_EXPERIMENTAL && (
                      <div className="hint">Each worker runs the experimental build of its own hardware line. Rollback: set the runner back to the node default.</div>
                    )}
                    <div className="hint">Node default follows the catalogue: a catalogue model that needs the experimental runner gets it. A copy of such a model from another repository is not recognised — pick the experimental channel for it.</div></div>
                )}
                <div className="hint">Engine: <b className="mono">{engine}</b> — set by the chosen worker.</div>
              </div>
              <div className="dc-right">
                <ImpactPanel engine={engine} sizeGb={selQuant?.size_gb ?? 0} arch={arch} values={values} workers={budgets} selected={workerId} onSelect={setWorkerId} />
              </div>
            </div>
            {err && <div className="callout err" style={{ marginTop: 10 }}>{err}</div>}
            {egressNote && (
              <div className="callout warn" style={{ marginTop: 10 }}>
                <p style={{ marginTop: 0 }}>{egressNote}</p>
                <label><input type="checkbox" checked={egressAck}
                  onChange={(e) => setEgressAck(e.target.checked)} />
                  {" "}{EGRESS_ACK_PROMPT}</label>
              </div>
            )}
            {notice && (
              <div className="callout warn" style={{ marginTop: 10 }}>
                <p style={{ marginTop: 0 }}>{notice}</p>
                <label><input type="checkbox" checked={acknowledged}
                  onChange={(e) => setAcknowledged(e.target.checked)} />
                  {" "}I understand and want to deploy this unverified model</label>
              </div>
            )}
            <div className="btn-row" style={{ marginTop: 14, justifyContent: "flex-end" }}>
              <button className="btn ghost" onClick={props.onCancel}>Cancel</button>
              <button className="btn primary big" disabled={busy || !name.trim() || !selQuant || (notice !== null && !acknowledged) || (egressNote !== null && !egressAck)} onClick={() => submit()}>{busy ? "…" : workerId === "__cache__" ? "Pull into cache →" : "Deploy →"}</button>
            </div>
          </div>
        </div>
      ) : (
        /* EDIT mode — compact: deployment info + save on the left, params on the right */
        <div className="editor-grid edit2">
          <div className="col">
            <div className="card panel">
              <h3>Deployment</h3>
              <dl className="kv-list">
                <dt>Model</dt><dd><b>{props.deployment.model_name}</b></dd>
                <dt>Engine</dt><dd>{props.deployment.engine}</dd>
                <dt>Ready</dt><dd><Badge kind={props.deployment.ready_instances > 0 ? "ok" : "warn"}>{props.deployment.ready_instances}/{props.deployment.replicas}</Badge></dd>
                {/* #3644 */}
                {props.deployment.params_state && <><dt>Params</dt><dd>{props.deployment.params_state === "applied"
                  ? <Badge kind="ok">applied</Badge> : <ParamsStateBadge dep={props.deployment} />}</dd></>}
                {/* #3930 */}
                {props.deployment.est_gb != null && <><dt>Footprint</dt><dd data-testid="est-source">{footprintNote(props.deployment)}</dd></>}
              </dl>
              {props.deployment.apply_refusal && !applyFail && (
                <ApplyRefusal reason={props.deployment.apply_refusal} />
              )}
            </div>
            {/* #304 — move the running instance to a different worker without
                an undeploy/redeploy round-trip. */}
            <div className="card panel">
              <h3>Move to worker</h3>
              {liveInstances.length === 0 ? (
                <p className="hint">No live instance to move — deploy or start the engine first.</p>
              ) : liveInstances.length > 1 ? (
                <p className="hint">{liveInstances.length} live instances — reassign a specific one from the Fleet view.</p>
              ) : (
                <>
                  <div className="field">
                    <label>Target worker</label>
                    <select value={reassignTarget} onChange={(e) => setReassignTarget(e.target.value)}>
                      <option value="">— choose a worker —</option>
                      {budgets.filter((w) => w.id !== currentWorkerId).map((w) => {
                        // #2843: what the target can take NOW, not its total memory.
                        const ft = workerFit(0, w);
                        return <option key={w.id} value={w.id} disabled={!w.placeable}>{w.name} — {ft.label}{w.placeable ? "" : " (not placeable)"}</option>;
                      })}
                    </select>
                  </div>
                  {reassignErr && <div className="callout err" style={{ marginTop: 8 }}>{reassignErr}</div>}
                  <div className="btn-row" style={{ marginTop: 12 }}>
                    <button className="btn" disabled={reassignBusy || !reassignTarget || reassignTarget === currentWorkerId} onClick={reassign}>
                      {reassignBusy ? "…" : "Move →"}
                    </button>
                  </div>
                </>
              )}
            </div>
            <div className="card panel deploy-box">
              <h3>Save changes</h3>
              <div className="field"><label>Serve mode</label>{serveModes}</div>
              <div className="field"><label>Tags <span className="hint">group / find models</span></label>
                <TagField value={tags} onChange={setTags} /></div>
              {/* #566 / #3644: applying is the primary action, not an opt-in box */}
              {canApply ? (
                <p className="hint" data-testid="apply-explainer">
                  Engine params take effect when the engine is relaunched. <b>Save &amp; apply now</b> relaunches
                  the {liveEngineCount(props.deployment)} running engine(s) with them (brief downtime per engine);
                  <b> Save only</b> keeps the current flags until the next (re)deploy.
                </p>
              ) : (
                <p className="hint">No engine is running — the saved params apply when it is started or deployed.</p>
              )}
              {applyFail && (
                <ApplyRefusal reason={applyFail.reason} hint={applyFail.hint}>
                  <button className="btn sm" disabled={busy} onClick={retryApply}>Apply again</button>
                  <button className="btn sm ghost" onClick={props.onDone}>Back to deployments</button>
                </ApplyRefusal>
              )}
              {err && <div className="callout err" style={{ marginTop: 8 }}>{err}</div>}
              <div className="btn-row" style={{ marginTop: 12 }}>
                {canApply ? (<>
                  <button className="btn primary big" disabled={busy || !name.trim()} onClick={() => submit(true)}>{busy ? "…" : "Save & apply now"}</button>
                  <button className="btn" disabled={busy || !name.trim()} onClick={() => submit(false)}>Save only (applies on next deploy)</button>
                </>) : (
                  <button className="btn primary big" disabled={busy || !name.trim()} onClick={() => submit(false)}>{busy ? "…" : "Save"}</button>
                )}
                <button className="btn ghost" onClick={props.onCancel}>Cancel</button>
              </div>
            </div>
          </div>
          <div className="card panel" ref={paramsRef}>{paramsInner}</div>
        </div>
      )}
    </section>
  );
}
