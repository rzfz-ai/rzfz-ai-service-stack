# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""#3930 — a node's engine projection becomes the deployment's footprint.

Right before an engine starts, the node runs llama.cpp's own projection
(`llama-fit-params --fit-print on`, node-agent fit_projection.py) in the
runner image the engine uses and reports it with the instance. That figure
is what the engine will allocate for these params — for every architecture
llama.cpp loads — so it replaces the formula estimate as `est_gb`, the
number every later admission of this deployment is charged.

A node report is input. It is taken only when it is well-formed, was taken
for the deployment's CURRENT context / slots / cache types, and is not far
below the weights the same node reports (a projection cannot need less than
the weights it loads).
"""
from __future__ import annotations

import datetime as _dt
import logging
import re
from typing import Optional

try:
    from app.param_keys import canonical_params
except ImportError:  # pragma: no cover - loaded by path outside the manager
    canonical_params = None

logger = logging.getLogger("orchestrator.engine_projection")

SOURCE = "engine projection"
_MIB = 1 << 20
#: no worker has this much memory; a larger figure is not a projection
_MAX_MIB = 4 << 20            # 4 TiB
#: the params a projection must have been taken for (the node reports them)
_KEYS = ("ctx-size", "parallel", "cache-type-k", "cache-type-v")
#: a projection's model part may sit below the file size (metadata, a
#: tensor kept on the host), but not far below it
_WEIGHTS_FLOOR = 0.9

#: the footprint source of a deployment with speculative decoding: llama.cpp's
#: projection covers the target model only — not a draft model, not the MTP
#: layers `draft-mtp` loads on the server's request, nor their cache — so the
#: estimate stays (the node does not run the tool for such an engine either)
SPECULATIVE = ("estimate: speculative decoding (the engine projection does not "
               "include the draft model, MTP layers or an n-gram lookup cache file)")
#: the footprint source of a figure kept across a params change because the
#: weights could not be sized for the new params (offline, no worker reports
#: them): flagged, never dropped — the admission gate keeps checking it
NOT_REESTIMATED = ("estimate: not re-estimated for the new params: weights not "
                   "sizeable (the figure is for the previous params)")
#: params (canonical keys) naming a draft model, in every spelling llama.cpp
#: takes, and the n-gram lookup cache files (host memory, file-sized)
_DRAFT_KEYS = ("spec-draft-model", "md", "model-draft", "spec-draft-hf", "hfd", "hfrd",
               "hf-repo-draft", "lcs", "lookup-cache-static", "lcd", "lookup-cache-dynamic")
#: the server presets that load a draft model along (fim-qwen-7b-spec, ...)
_DRAFT_PRESET_RE = re.compile(r"^fim-.+-spec$")


def _draft_spec_type(value) -> bool:
    """A ``spec-type`` that drafts with weights. The n-gram types draft from
    the prompt; ``none``/``off`` is none; anything else, an unknown name
    included, counts as drafting (the estimate is the safe side)."""
    if value is None or isinstance(value, bool):
        return value is not False
    for t in str(value).split(","):
        t = t.strip().lower()
        if t in ("", "none", "off") or t.startswith("ngram"):
            continue
        return True
    return False


def speculative_reason(params) -> Optional[str]:
    """`SPECULATIVE` when ``params`` ask for speculative decoding with draft
    weights, else None."""
    p = canonical_params(params) if canonical_params else dict(params or {})
    for key, value in p.items():
        if value is None or value is False:
            continue                     # emits no flag on the node
        if key in _DRAFT_KEYS or _DRAFT_PRESET_RE.match(str(key)):
            return SPECULATIVE
    if "spec-type" in p and _draft_spec_type(p["spec-type"]):
        return SPECULATIVE
    return None


def _mib(v) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > _MAX_MIB:
        return None
    return v


def _host_split(proj, total) -> Optional[tuple]:
    """``(on_demand_mib, host_mib)`` of a projection: the part of the host
    column the engine reads on demand (the per-layer token embedding under
    `--load-mode mmap --lazy-mode on`) and the host memory it keeps. A node
    without the split reports neither: ``(0, None)``. None = malformed."""
    if "host_mib" not in proj:
        return 0, None
    host = proj.get("host")
    host_mib, lazy = _mib(proj.get("host_mib")), _mib(proj.get("lazy_mib", 0))
    if not isinstance(host, dict) or host_mib is None or lazy is None:
        return None
    parts = [_mib(host.get(k)) for k in ("model_mib", "context_mib", "compute_mib")]
    if None in parts:
        return None
    on_demand = sum(parts) - host_mib
    # only the on-demand table may leave, and only out of the host weights
    if on_demand < 0 or on_demand > min(lazy, parts[0]) or on_demand > total:
        return None
    if on_demand and proj.get("lazy_resident") is not False:
        return None
    return on_demand, host_mib


def projection_gb(proj, *, params: Optional[dict] = None,
                  weights_gb: Optional[float] = None) -> Optional[float]:
    """The footprint (decimal GB, like every `est_gb`) of a node-reported
    projection, or None when it does not hold up for ``params``.

    Everything the tool projects counts, devices and host alike — except
    the on-demand table, when the engine reads it on demand (page cache, not
    resident). The host part is ALSO checked against the worker's free host
    memory at admission (`host_gb`)."""
    if not isinstance(proj, dict) or speculative_reason(params):
        return None
    total, model, mmproj = (_mib(proj.get("total_mib")), _mib(proj.get("model_mib")),
                            _mib(proj.get("mmproj_mib", 0)))
    if not total or model is None or mmproj is None or model > total:
        return None
    split = _host_split(proj, total)
    if split is None:
        return None
    reported = proj.get("params")
    if not isinstance(reported, dict):
        return None
    want = canonical_params(params) if canonical_params else dict(params or {})
    for key in _KEYS:
        mine = want.get(key)
        theirs = reported.get(key)
        if (None if mine is None else str(mine)) != (None if theirs is None else str(theirs)):
            return None
    if weights_gb and weights_gb > 0 and (model + mmproj) * _MIB / 1e9 < _WEIGHTS_FLOOR * weights_gb:
        return None
    return round((total - split[0] + mmproj) * _MIB / 1e9, 1)


def host_gb(dep) -> Optional[float]:
    """#3930: the host memory (decimal GB) an engine of ``dep`` keeps, from
    its stored engine projection; None without one (or from an older node)."""
    proj = getattr(dep, "est_projection", None)
    if getattr(dep, "est_source", None) != SOURCE or not isinstance(proj, dict):
        return None
    host = _mib(proj.get("host_mib"))
    return round(host * _MIB / 1e9, 1) if host is not None else None


def apply_projection(dep, proj, *, worker_name: str, weights_gb: Optional[float] = None,
                     now: Optional[_dt.datetime] = None, reestimate=None) -> bool:
    """Store ``proj`` on ``dep`` when it holds up; True when it did.

    ``reestimate(dep)``: the caller's estimate for the deployment's current
    params, run when a stored projection is dropped here — the est_gb it set
    goes with it."""
    if speculative_reason(getattr(dep, "params", None)):
        # never this engine's figure; a projection stored before the params
        # asked for a draft goes too, and so does the est_gb it set
        logger.info("%s: engine projection from %s not used (speculative decoding)",
                    getattr(dep, "model_name", "?"), worker_name)
        if getattr(dep, "est_source", None) == SOURCE and reestimate is not None:
            reestimate(dep)
        if dep.est_source != NOT_REESTIMATED:   # a kept figure stays flagged
            dep.est_source = SPECULATIVE
        dep.est_projection = None
        return False
    gb = projection_gb(proj, params=getattr(dep, "params", None), weights_gb=weights_gb)
    if gb is None:
        if proj is not None:
            logger.info("%s: engine projection from %s not used (stale or malformed)",
                        getattr(dep, "model_name", "?"), worker_name)
        return False
    keep = {k: proj.get(k) for k in ("model_mib", "context_mib", "compute_mib", "total_mib",
                                     "mmproj_mib", "host_mib", "lazy_mib", "lazy_resident")
            if k in proj}
    if isinstance(proj.get("host"), dict):
        keep["host"] = {k: proj["host"].get(k) for k in ("model_mib", "context_mib", "compute_mib")}
    keep["devices"] = [
        {k: d.get(k) for k in ("name", "model_mib", "context_mib", "compute_mib")}
        for d in (proj.get("devices") or [])[:16] if isinstance(d, dict)]
    keep["image"] = str(proj.get("image") or "")[:200] or None
    keep["params"] = {k: str(v)[:40] for k, v in proj["params"].items() if k in _KEYS}
    keep["worker"] = worker_name
    keep["at"] = (now or _dt.datetime.now(_dt.timezone.utc)).isoformat()
    keep["est_gb"] = gb
    if dep.est_gb != gb or dep.est_source != SOURCE:
        logger.info("%s: est_gb %s -> %s GB (engine projection on %s)",
                    getattr(dep, "model_name", "?"), dep.est_gb, gb, worker_name)
    if dep.est_source != SOURCE:
        # the estimate this projection replaces: the floor an offline params
        # change keeps (inventory._plan_estimate)
        dep.replaced_est_gb = dep.est_gb
    dep.est_gb = gb
    dep.est_source = SOURCE
    dep.est_projection = keep
    return True


def clear_projection(dep) -> None:
    """New params: the stored projection was taken for other ones. The
    caller sets est_gb anew (the replaced estimate goes with the projection)."""
    dep.est_source = None
    dep.est_projection = None
    dep.replaced_est_gb = None
