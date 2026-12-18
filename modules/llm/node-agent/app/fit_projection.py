# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""#3930 — the engine's own memory projection for a deployment.

The manager's pre-download estimate reads a config.json and a formula; it is
right for the layouts it knows and conservative for the rest. llama.cpp knows
better: `llama-fit-params --fit-print on` (tools/fit-params, the
`llama_params_fit` machinery) projects model / context / compute MiB per
device for the real GGUF with the real context, slots and cache type, for
every architecture it can load — without loading the weights.

The node runs it right before an engine starts, while that memory is still
free, in the SAME runner image the engine will use, with the engine's
devices, models volume and hardening, and with the memory-relevant flags of
the engine's own argv. The result goes to the manager with the instance and
is stored on the deployment ("engine projection").

Best-effort by design: a runner without the tool, a model the tool cannot
open, a timeout or any output that is not exactly the documented shape is
"no projection" (None) — never a failed launch.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

logger = logging.getLogger("node_agent.fit_projection")

#: the tool's name on PATH in every runner image (see modules/llm/runners)
FIT_BINARY = "llama-fit-params"
#: seconds the projection may take (it reads the GGUF metadata and initialises
#: the backend; measured in seconds, the bound is for a stuck device)
FIT_TIMEOUT_S = 120

#: engine flags that change what llama.cpp allocates, and that the tool takes.
#: Everything else in the engine argv (server, sampling, chat template,
#: projector) is dropped: the tool refuses server-only options.
_VALUED = frozenset({
    "--model", "-m", "-ngl", "--n-gpu-layers", "--gpu-layers",
    "--ctx-size", "-c", "--parallel", "-np",
    "--cache-type-k", "-ctk", "--cache-type-v", "-ctv",
    "--flash-attn", "-fa", "--batch-size", "-b", "--ubatch-size", "-ub",
    "--n-cpu-moe", "-ncmoe", "--override-tensor", "-ot", "--tensor-split", "-ts",
    "--split-mode", "-sm", "--main-gpu", "-mg", "--override-kv",
    "--rope-scaling", "--rope-scale", "--rope-freq-base", "--rope-freq-scale",
    "--yarn-orig-ctx",
    # how the weights are held: with mmap + lazy, tensors such as Qwen4's
    # per-layer n-gram table are read on demand instead of kept resident
    # (common args, so the tool takes them; a projection without them would
    # charge that table as host memory the engine never allocates)
    "--load-mode", "-lm", "--lazy-mode", "-lzm",
})
_SWITCHES = frozenset({"--cpu-moe", "-cmoe", "--no-mmap", "--no-kv-offload", "-nkvo"})
#: the flags whose values the manager checks against the deployment it stores
#: the projection on (a projection for another context is not this one's)
_REPORTED = {"--ctx-size": "ctx-size", "-c": "ctx-size", "--parallel": "parallel",
             "-np": "parallel", "--cache-type-k": "cache-type-k", "-ctk": "cache-type-k",
             "--cache-type-v": "cache-type-v", "-ctv": "cache-type-v"}
_LINE_RE = re.compile(r"^(\S+) (\d+) (\d+) (\d+)\s*$")
_MIB = 1 << 20
#: the one-shot's memory bound. The tool reads the GGUF metadata and
#: initialises the backend without allocating the weights (no_alloc), so it
#: needs a small fraction of this; the bound only stops a runaway. A tool
#: killed by it exits non-zero: no projection, the estimate stays.
FIT_MEM_LIMIT = "4g"
#: the one-shot's role label; only a container carrying it is ever removed
FIT_ROLE = "llm-fit-projection"

#: speculative decoding the tool cannot see. It projects the TARGET model
#: only: these are not its flags, and the MTP layers of `draft-mtp` load only
#: when the server asks for them (common.cpp, the speculative path). Its
#: figure would leave out the draft weights and their cache — and still
#: replace the estimate. Every spelling llama.cpp takes (common/arg.cpp).
_DRAFT_MODEL_FLAGS = frozenset({
    "--spec-draft-model", "-md", "--model-draft",
    "--spec-draft-hf", "-hfd", "-hfrd", "--hf-repo-draft",
})
#: the server presets that load a draft model along (`--fim-qwen-7b-spec`,
#: `--fim-qwen-14b-spec`; a later `-spec` preset the same)
_DRAFT_PRESET_RE = re.compile(r"^--fim-.+-spec$")
#: n-gram lookup caches read from a file into host memory (lookup decoding)
_LOOKUP_CACHE_FLAGS = frozenset({"-lcs", "--lookup-cache-static",
                                 "-lcd", "--lookup-cache-dynamic"})
_SPEC_TYPE_FLAG = "--spec-type"
_DRAFT_MODEL_ENV = ("LLAMA_ARG_SPEC_DRAFT_MODEL", "LLAMA_ARG_SPEC_DRAFT_HF_REPO")
_SPEC_TYPE_ENV = "LLAMA_ARG_SPEC_TYPE"


def draft_spec_type(value) -> bool:
    """True when a ``--spec-type`` value names a type that drafts with
    weights. The n-gram types draft from the prompt (no weights, no cache);
    ``none`` is none. Anything else — the draft-* types and a name this
    code has not seen — counts as drafting: no projection is the safe side."""
    if value is None:
        return True
    for t in str(value).split(","):
        t = t.strip().lower()
        if t in ("", "none", "off") or t.startswith("ngram"):
            continue
        return True
    return False


def speculative_draft(engine_argv, environment=None) -> Optional[str]:
    """Why the tool cannot project this engine (speculative decoding with
    weights it does not load), or None. Reads the argv as the launch guard
    does (drivers.base.flag_pairs) and the ``LLAMA_ARG_*`` environment."""
    from app.drivers.base import flag_pairs

    for flag, value in flag_pairs(engine_argv):
        if flag in _DRAFT_MODEL_FLAGS or _DRAFT_PRESET_RE.match(flag):
            return f"speculative decoding with a draft model ({flag})"
        if flag in _LOOKUP_CACHE_FLAGS:
            return f"speculative decoding with an n-gram lookup cache file ({flag})"
        if flag == _SPEC_TYPE_FLAG and draft_spec_type(value):
            return f"speculative decoding ({flag} {value})"
    env = environment if isinstance(environment, dict) else {}
    for key in _DRAFT_MODEL_ENV:
        if str(env.get(key) or "").strip():
            return f"speculative decoding with a draft model ({key})"
    if _SPEC_TYPE_ENV in env and draft_spec_type(env.get(_SPEC_TYPE_ENV)):
        return f"speculative decoding ({_SPEC_TYPE_ENV})"
    return None


def reads_lazily(engine_argv) -> bool:
    """True when the engine runs ``--load-mode mmap --lazy-mode on``: the
    tensors llama.cpp may read on demand (the per-layer token embedding) are
    then page cache, not resident memory. Anything else counts as resident:
    the defaults (`auto`) resolve to resident on boxes whose GPU cannot map
    host memory, and `mmap+mlock` pins every mapped page. The node's #3936
    guard reads the argv the same way (drivers.base.table_kept_resident)."""
    from app.drivers.base import table_kept_resident

    return not table_kept_resident(engine_argv)


class FitParseError(ValueError):
    """The tool's stdout is not the shape common_fit_print writes."""


def fit_argv(engine_argv) -> Optional[list]:
    """The projection argv for an engine argv, or None without a model."""
    pairs, switches = _walk(engine_argv)
    if not any(flag in ("--model", "-m") for flag, _ in pairs):
        return None
    out = [FIT_BINARY]
    for flag, value in pairs:
        out += [flag, value]
    return out + switches + ["--fit-print", "on"]


def _walk(argv) -> tuple[list, list]:
    """(kept ``(flag, value)`` pairs, kept switches) of an engine argv, read
    as the node's guard reads it (drivers.base.flag_pairs: the token after a
    flag is its value unless it starts with ``--``; ``--flag=value`` is one
    pair). Every other flag is dropped together with its value."""
    from app.drivers.base import flag_pairs

    pairs, switches = [], []
    for flag, value in flag_pairs(argv):
        if flag in _VALUED and value is not None:
            pairs.append((flag, value))
        elif flag in _SWITCHES:
            switches.append(flag)
    return pairs, switches


def parse_fit_print(text: str) -> dict:
    """``<device> <model> <context> <compute>`` per device, then ``Host …``
    last (MiB). Anything else on stdout is not a projection."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        raise FitParseError("no output")
    rows = []
    for ln in lines:
        m = _LINE_RE.match(ln)
        if not m:
            raise FitParseError(f"unexpected line {ln[:80]!r}")
        rows.append({"name": m.group(1), "model_mib": int(m.group(2)),
                     "context_mib": int(m.group(3)), "compute_mib": int(m.group(4))})
    hosts = [i for i, r in enumerate(rows) if r["name"] == "Host"]
    if hosts != [len(rows) - 1]:
        raise FitParseError("exactly one Host line, and last, is the documented shape")
    out = {"devices": rows[:-1], "host": rows[-1]}
    for col in ("model_mib", "context_mib", "compute_mib"):
        out[col] = sum(r[col] for r in rows)
    out["total_mib"] = out["model_mib"] + out["context_mib"] + out["compute_mib"]
    if out["total_mib"] <= 0:
        raise FitParseError("a projection of nothing")
    return out


def _remove_leftover(docker, name) -> None:
    """A one-shot of this engine left behind (a node stopped mid-projection)
    holds the name and would make every later run fail with a conflict.
    Removed — but only when it IS the node's one-shot (its role label); any
    other container of that name stays, and the run then fails as before."""
    try:
        old = docker.containers.get(name)
    except Exception:  # noqa: BLE001 - not there (or not readable): nothing to do
        return
    labels = getattr(old, "labels", None)
    if labels is None:
        labels = ((getattr(old, "attrs", None) or {}).get("Config") or {}).get("Labels") or {}
    if (labels or {}).get("rzfz.role") != FIT_ROLE:
        logger.info("container %s is not a fit projection; left alone", name)
        return
    try:
        old.remove(force=True)
        logger.info("removed the leftover fit projection %s", name)
    except Exception as exc:  # noqa: BLE001
        logger.info("leftover fit projection %s not removed (%s)", name, exc)


def ensure_image(image, docker) -> None:
    """The engine's image, pulled the way the launch pulls it."""
    from app.drivers.base import ensure_engine_image
    ensure_engine_image(image, docker)


def _enabled() -> bool:
    return os.environ.get("LLM_FIT_PROJECTION", "").strip().lower() not in ("off", "0", "false", "no")


def run_projection(spec, docker, *, mmproj_bytes: Optional[int] = None,
                   lazy_bytes: Optional[int] = None,
                   cache: Optional[dict] = None, timeout: int = FIT_TIMEOUT_S) -> Optional[dict]:
    """Project ``spec``'s engine; the parsed result, or None. Never raises.

    ``lazy_bytes``: the size of the weight's on-demand tensors (gguf_check.
    lazy_tensor_bytes; None = not read). The tool's memory-fit pass counts
    every weight context, the lazy one included, in its `Host` model column
    whatever the load mode (llama_model::memory_breakdown under no_alloc), so
    the result names that part: `lazy_mib`, whether it stays resident
    (`lazy_resident`), and `host_mib` — the host memory the engine keeps,
    without the table when the engine reads it on demand."""
    if not _enabled():
        return None
    why = speculative_draft(getattr(spec, "command", None), getattr(spec, "environment", None))
    if why:
        logger.info("no fit projection for %s: %s is not part of it (the estimate stays)",
                    getattr(spec, "name", "?"), why)
        return None
    argv = fit_argv(getattr(spec, "command", None))
    if argv is None:
        return None
    key = (spec.image, tuple(argv), mmproj_bytes, lazy_bytes)
    if cache is not None and key in cache:
        return cache[key]
    container = None
    try:
        from app.drivers.base import _hardening_kwargs
        ensure_image(spec.image, docker)
        _remove_leftover(docker, f"{spec.name}-fit")
        container = docker.containers.run(
            spec.image,
            command=argv,
            name=f"{spec.name}-fit",
            mem_limit=FIT_MEM_LIMIT,
            memswap_limit=FIT_MEM_LIMIT,
            detach=True,
            environment=dict(spec.environment or {}),
            devices=spec.devices,
            group_add=spec.group_add,
            volumes=spec.volumes,
            network_mode="none",
            runtime=spec.runtime,
            security_opt=spec.security_opt,
            labels={**(spec.labels or {}), "razzfazz.managed": "true",
                    "rzfz.role": FIT_ROLE},
            **_hardening_kwargs(spec),
        )
        status = container.wait(timeout=timeout)
        code = status.get("StatusCode") if isinstance(status, dict) else status
        raw = container.logs(stdout=True, stderr=False)
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        if code != 0:
            logger.info("fit projection for %s exited %s: %s", spec.name, code, text[-200:])
            return None
        out = parse_fit_print(text)
    except Exception as exc:  # noqa: BLE001 - best-effort: no projection
        logger.info("no fit projection for %s (%s)", getattr(spec, "name", "?"), exc)
        return None
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:  # noqa: BLE001
                pass
    pairs = dict(_walk(argv[1:])[0])
    host = out["host"]
    host_total = host["model_mib"] + host["context_mib"] + host["compute_mib"]
    lazy_mib = int(lazy_bytes // _MIB) if isinstance(lazy_bytes, int) and lazy_bytes > 0 else 0
    resident = not reads_lazily(argv[1:])
    # on demand, the table leaves the host column — never more than the
    # column's weights, so a tool that did not count it cannot go negative
    on_demand = 0 if resident else min(lazy_mib, host["model_mib"])
    out.update({
        "source": "engine projection",
        "image": spec.image,
        "mmproj_mib": int(mmproj_bytes // _MIB) if mmproj_bytes else 0,
        "params": {name: pairs[flag] for flag, name in _REPORTED.items() if flag in pairs},
        "lazy_mib": lazy_mib,
        "lazy_resident": resident,
        "host_mib": host_total - on_demand,
    })
    if cache is not None:
        cache[key] = out
    return out
