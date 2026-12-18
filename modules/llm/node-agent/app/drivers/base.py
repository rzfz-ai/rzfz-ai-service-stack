# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""Engine-driver layer (#254 Phase-2 P2-A1).

A *driver* turns a model-load request into a hardware-correct docker
**LaunchSpec** (`build_spec`). A tiny *runtime* layer (`start_engine` /
`stop_engine` / `engine_logs` / `probe_health`) runs that spec against an
INJECTED docker client, so the whole thing unit-tests off-box with a fake —
no real docker daemon, no GPU, no network.

Import-safety: this module imports ONLY the stdlib. The real docker SDK is
never imported here — the caller injects a client (created lazily at wiring
time). That keeps `import app` clean off-box (import-side-effect guard).
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field

logger = logging.getLogger("node_agent.drivers")


@dataclass(frozen=True)
class LoadSpecInput:
    """Normalised input to a driver's ``build_spec``."""
    instance_id: str
    model: str
    files: list[str]
    models_volume: str = "llm-models"          # docker volume (or host dir)
    models_mount: str = "/models"              # in-container mount point
    network: str = "razzfazz-stack_default"    # engine joins the stack bridge
    params: dict = field(default_factory=dict)
    task: str = "chat"                         # chat | embed | rerank (serve mode)
    # #549 R1: deployment-pinned runner image. None = the driver's default
    # (constructor arg → env override → built-in, see drivers/images.py). Lets
    # two deployments on one node run DIFFERENT engine builds side by side.
    runner_image: str | None = None
    # #2431: the HF repository the files come from — a projector is stored
    # (and so launched) under its repository's store name (hf_pull.store_name).
    hf_repo: str | None = None
    # #2393: the admission charge (decimal GB) the manager computed for this
    # model; the engine's container memory limit derives from it. None = unknown.
    mem_budget_gb: float | None = None


@dataclass(frozen=True)
class LaunchSpec:
    """A docker container launch, hardware+engine specific. Field names map
    onto docker-py ``containers.run`` kwargs in ``start_engine``."""
    engine: str
    image: str
    name: str
    command: list[str]
    environment: dict = field(default_factory=dict)
    devices: list[str] = field(default_factory=list)
    group_add: list[str] = field(default_factory=list)
    volumes: dict = field(default_factory=dict)
    network: str | None = None
    runtime: str | None = None   # e.g. "nvidia" for CUDA GPU passthrough
    security_opt: list[str] = field(default_factory=list)
    shm_size: str | None = None
    mem_limit: str | None = None
    # #2393: least privilege for the process that parses untrusted GGUF files.
    user: str | None = None
    cap_drop: list[str] = field(default_factory=list)
    read_only: bool = False
    tmpfs: dict = field(default_factory=dict)
    pids_limit: int | None = None
    labels: dict = field(default_factory=dict)
    serve_url: str = ""    # OpenAI-compatible endpoint the manager routes to
    health_url: str = ""   # readiness probe URL (200 == ready)


class EngineDriver:
    """Builds a LaunchSpec for one engine on one hardware class. Subclasses
    implement ``build_spec``; the runtime funcs below are engine-agnostic."""

    engine: str = "base"

    def build_spec(self, req: LoadSpecInput) -> LaunchSpec:  # pragma: no cover
        raise NotImplementedError


def pick_gguf_weight(files: list[str]) -> str | None:
    """First .gguf that is NOT an mmproj projector, as its LOCAL leaf name.

    #303: ``files`` carries HuggingFace repo paths, which may include a
    subfolder (``UD-Q1_0/model-00001-of-00010.gguf``). The puller writes every
    weight FLAT into the models mount, so the engine command must reference
    the basename — handing the driver the unflattened path produced
    ``--model /models/UD-Q1_0/...gguf``, a file that does not exist.
    """
    import os as _os
    return next(
        (_os.path.basename(f) for f in files
         if f.lower().endswith(".gguf") and "mmproj" not in f.lower()),
        None,
    )


def pick_mmproj(files: list[str], repo_id: str | None = None) -> str | None:
    """The multimodal projector file, as its STORE name (#2431): the flat
    basename is shared by dozens of repositories, so a projector is stored
    under its repository (``hf_pull.store_name``)."""
    from app.hf_pull import store_name
    import os as _os
    # the BASENAME decides, as in store_name (D16 review minor)
    return next((store_name(f, repo_id) for f in files
                 if "mmproj" in _os.path.basename(f).lower()), None)


#: Container label carrying the flattened weight leaf names an engine reads.
#: NODE-9: ``delete_disk_model``'s in-use guard matches a deletion candidate
#: against ``loaded[iid]["files"]`` — but ``_readopt_engines`` rebuilds those
#: records from container LABELS, and no label carried the weight list. So after
#: any node or daemon restart (the exact scenario #293 exists for) the guard read
#: an empty list for every running engine and happily deleted a GGUF a live
#: engine had mmap'd. Persisting the list on the container closes it: the label
#: survives the restart because the container does.
ENGINE_FILES_LABEL = "rzfz.files"


def files_label(files, repo_id: str | None = None) -> str:
    """The ``rzfz.files`` label value for a launch: the flattened leaf names
    this engine actually reads, comma-joined (NODE-9).

    Leaf names, because weights are written FLAT into the models mount (#303)
    and the in-use guard compares leaves. Empty string for a repo-dir (vLLM)
    deploy, which reads a DIRECTORY and has no flat file list — that case is
    covered by the model-name guard in ``delete_cached_weight`` instead.
    """
    from app.hf_pull import store_name
    # #2431: the names on the volume — a projector's is its store name
    return ",".join(store_name(f, repo_id) for f in (files or []) if f)


def files_from_label(value) -> list[str]:
    """Inverse of ``files_label`` — tolerant of an absent/empty label (an engine
    launched by a pre-NODE-9 agent carries none, and must simply read as
    'unknown file set' rather than breaking re-adoption)."""
    return [p for p in str(value or "").split(",") if p]


def normalize_flag(key: str) -> str:
    """Canonical CLI-flag form: strip leading dashes, underscores → dashes,
    lowercase. ``max_model_len`` / ``--max-model-len`` → ``max-model-len``."""
    return str(key).lstrip("-").replace("_", "-").lower()


# #345: driver-owned contract, NOT operator-tunable — and ENGINE-INDEPENDENT, so
# it lives in its own set that every driver bans. Every driver hardcodes
# `--host 0.0.0.0 --port 8080` and pins serve_url/health_url to :8080, and
# params_to_cli_flags appends AFTER those (last-wins in llama.cpp AND in vLLM's
# argparse), so a params-supplied `port` makes the engine serve on an address the
# health probe never checks — it comes up healthy, fails readiness, and gets
# circuit-broken 120 s later while its logs look perfect. `host` (e.g. 127.0.0.1)
# makes it unreachable from the bridge; `model` would point the engine at a
# different weight than was deployed.
ENGINE_CONTRACT_FLAGS = frozenset({"host", "port", "model"})

# Flags that must never reach a llama.cpp engine, whatever was requested.
# Normalised form (see ``normalize_flag``). The contract set above, plus
#   swa-full — the ~256× SWA-KV host-OOM trap.
LLAMACPP_BANNED_FLAGS = ENGINE_CONTRACT_FLAGS | {"swa-full"}


def normalize_task(task: str | None) -> str:
    """Canonical serve-task: ``chat`` (default) | ``embed`` | ``rerank``.
    Accepts the common aliases (``embedding(s)``, ``reranker``/``reranking``/
    ``score``) so a catalog/preset/UI value maps cleanly."""
    t = (task or "chat").strip().lower()
    if t in ("embed", "embedding", "embeddings"):
        return "embed"
    if t in ("rerank", "reranker", "reranking", "score"):
        return "rerank"
    return "chat"


def task_from_engine_args(args) -> str | None:
    """#2868: the serve mode an llama.cpp engine was LAUNCHED with, read from its
    argv: ``--embeddings`` -> embed, ``--reranking``/``--rerank`` (or
    ``--pooling rank``) -> rerank, any other readable argv -> chat. ``None`` when
    there is no argv to read: no claim, never a guess. Whole tokens only, so a
    look-alike such as ``--embd-normalize`` is not the mode."""
    toks = [str(a) for a in (args or [])]
    if not toks:
        return None
    rank = any(a == "--pooling" and i + 1 < len(toks) and toks[i + 1] == "rank" for i, a in enumerate(toks)) \
        or "--pooling=rank" in toks
    if rank or "--reranking" in toks or "--rerank" in toks:
        return "rerank"
    if "--embeddings" in toks or "--embedding" in toks:
        return "embed"
    return "chat"


def weights_from_engine_args(args) -> list[str]:
    """#3106: the weight file an llama.cpp engine was LAUNCHED with, read from
    its argv (``--model``/``-m <path>`` or ``--model=<path>``), as the leaf name
    on the models volume — the same flat name ``files_label`` records. ``[]``
    when there is none or it is not a .gguf: no claim, never a guess.

    For an engine this agent did not label (started by hand or by an older
    agent), so the master can still learn what it would need to start it again.
    """
    toks = [str(a) for a in (args or [])]
    path = None
    for i, a in enumerate(toks):
        if a in ("--model", "-m") and i + 1 < len(toks):
            path = toks[i + 1]
            break
        if a.startswith("--model="):
            path = a.split("=", 1)[1]
            break
    leaf = (path or "").rstrip("/").rsplit("/", 1)[-1]
    return [leaf] if leaf.lower().endswith(".gguf") else []


# #1518 (E5) / #1546: the fleet-token → driver-class mapping and the CUDA class
# set live in `images.py` and are imported here, NOT defined twice. They have to
# sit in a module that loads STANDALONE (by path, without the `app` package):
# the config portal's `expected_images.engine_runner_images()` — the source of
# the offline package's image list and of `rzfz verify-images` — loads
# `images.py` that way, and `base.py` cannot be loaded like that at all
# (measured: `spec.loader.exec_module` raises AttributeError). Before the move
# the verifier had no way to learn that `nvidia` means `cuda`, failed open, and
# an NVIDIA box's package carried no runner image.
from .images import (CUDA_CLASSES, UMA_CUDA_DIALECTS,  # noqa: F401  (re-exports)
                     _HARDWARE_ALIASES, is_unified_memory, normalize_hardware)

#: #2393: nobody:nogroup — llama.cpp needs no identity, only read access to the
#: weights (the node agent makes them world-readable, ``hf_pull.grant_engine_read``)
#: and, on AMD, the GPU groups.
ENGINE_USER = "65534:65534"


def gpu_group_gids() -> list[str]:
    """The host's video/render GIDs from RAZZFAZZ_GPU_GROUP_GIDS (comma-separated,
    numeric). Written by `rzfz node-init` / post-install on an AMD box (#2393).
    ``none`` is the operator's explicit opt-out — no group ids, so an AMD engine
    stays root (capless) — and, unlike an empty value, is never re-detected."""
    raw = os.environ.get("RAZZFAZZ_GPU_GROUP_GIDS", "")
    if raw.strip().lower() == "none":
        return []
    return [g.strip() for g in raw.split(",") if g.strip()]


def engine_hardening_enabled() -> bool:
    """#2393 escape hatch: ``LLM_ENGINE_HARDENING=off`` launches every engine
    with its exact pre-#2393 LaunchSpec (root, all default capabilities, a
    writable root, no pids limit). Anything else — unset, empty, ``on``, a typo —
    is ON: the hatch opens only when an operator names it. For a worker whose
    GPU stack does not start hardened (CUDA/GB10 have no other fallback);
    `rzfz status` WARNs while it is off."""
    return os.environ.get("LLM_ENGINE_HARDENING", "").strip().lower() != "off"


#: What ``engine_hardening`` returns with the hatch open: the LaunchSpec
#: defaults, i.e. exactly what every driver launched before #2393.
_NO_HARDENING = {"user": None, "cap_drop": [], "read_only": False, "tmpfs": {},
                 "pids_limit": None, "environment": {}}


def engine_hardening(hardware: str | None) -> dict:
    """#2393: the container settings every engine gets. AMD needs the host's
    video/render GIDs to open /dev/kfd and /dev/dri as non-root; without them
    the engine stays root (still capless and read-only) and the node says so.

    What llama.cpp writes, and where it lands on a read-only root: nothing by
    default (KV cache and slots live in memory, logs go to stdout). The Vulkan
    shader cache (Mesa), the CUDA JIT cache (``$HOME/.nv``) and an operator's
    ``slot-save-path``/``log-file`` under /tmp go to the /tmp tmpfs; HOME points
    there so every "~/.cache" lands in it too."""
    if not engine_hardening_enabled():
        logger.warning("engine hardening is OFF (LLM_ENGINE_HARDENING=off): this engine runs "
                       "as root with default capabilities and a writable root (#2393)")
        return {k: (v.copy() if isinstance(v, (dict, list)) else v) for k, v in _NO_HARDENING.items()}
    hw = normalize_hardware(hardware or "")
    user = ENGINE_USER if (hw != "amd" or gpu_group_gids()) else None
    if user is None:
        logger.warning("AMD engine runs as root: RAZZFAZZ_GPU_GROUP_GIDS is empty or none (#2393)")
    return {"user": user, "cap_drop": ["ALL"], "read_only": True,
            "tmpfs": {"/tmp": "rw,size=1g"}, "pids_limit": 512,
            "environment": {"HOME": "/tmp", "MESA_SHADER_CACHE_DIR": "/tmp/mesa"}}


#: #2393: headroom over the admission charge. The charge covers weights, KV cache
#: and compute; the process also holds its runtime, mmap page cache and (with
#: ctx-checkpoints) host RSS the charge only partly counts. Generous on purpose:
#: the limit exists so a runaway engine dies instead of the host, not to police
#: the estimate.
ENGINE_MEM_FACTOR = 1.5
ENGINE_MEM_EXTRA_BYTES = 2 * 1024 ** 3
ENGINE_MEM_FLOOR_MIB = 4096


def engine_mem_limit(budget_gb: float | None) -> str | None:
    """#2393: docker ``mem_limit`` (whole MiB, e.g. ``"17301m"``) for an engine
    whose model was admitted at ``budget_gb`` — or None when the budget is unknown
    (admission never enforces on a guess, #227) or ``LLM_ENGINE_MEM_LIMIT=off``."""
    if os.environ.get("LLM_ENGINE_MEM_LIMIT", "").strip().lower() == "off":
        return None
    try:
        gb = float(budget_gb) if budget_gb is not None else 0.0
    except (TypeError, ValueError):
        return None
    if gb <= 0:
        return None
    mib = int((gb * 1e9 * ENGINE_MEM_FACTOR + ENGINE_MEM_EXTRA_BYTES) // (1024 ** 2))
    return f"{max(mib, ENGINE_MEM_FLOOR_MIB)}m"


def weights_budget_gb(weights_gb: float | None) -> float | None:
    """#2393: the admission-style budget (GB) for an engine whose manager-side
    estimate is unknown, derived from the weights' size on the node's own volume:
    weights + 10 % (KV lower bound) + the compute floor. None for unknown/zero.
    Used ONLY to size the memory limit — the limit then adds its own 1.5x + 2 GiB
    slack on top, so this is deliberately not a precise estimate."""
    try:
        gb = float(weights_gb) if weights_gb is not None else 0.0
    except (TypeError, ValueError):
        return None
    if gb <= 0:
        return None
    return gb * 1.1 + 1.2


def is_cuda_class(hardware: str | None) -> bool:
    """True for every NVIDIA/CUDA hardware class, normalizing first.

    Use this instead of ``== "cuda"`` anywhere a branch means "this box has an
    NVIDIA GPU". An exact compare was the #969 defect (a box registered as
    ``nvidia`` never took the CUDA branch); adding a second CUDA class without
    this helper would reintroduce it for GB10."""
    return normalize_hardware(hardware) in CUDA_CLASSES


# Physical-batch ceiling for pooling (embed/rerank) serve modes. Covers every
# realistic RAG/rerank chunk (cognee/OWUI chunk in the low thousands of tokens)
# while bounding the non-causal compute buffer so a deployment that pins a large
# ctx (e.g. 32768) does not blow VRAM/GTT on a memory-constrained box. An
# operator who needs to embed longer single inputs raises `ubatch-size`/
# `batch-size` explicitly — which is honoured (see `llamacpp_task_flags`).
POOLING_BATCH_CAP = 8192
#: llama.cpp's own default n_ctx, used when the deployment pins no ctx.
_LLAMACPP_DEFAULT_CTX = 4096


def _pooling_batch_target(params: dict | None) -> int:
    """Physical/logical batch size for a pooling engine: cover the deployment's
    context so any in-context input embeds in ONE forward pass, capped at
    ``POOLING_BATCH_CAP``. Falls back to llama.cpp's default n_ctx when the
    deployment pins no ``ctx-size``."""
    ctx = None
    for k, v in canonical_params(params).items():
        if k == "ctx-size":
            try:
                ctx = int(v)
            except (TypeError, ValueError):
                ctx = None
            break
    if not ctx or ctx <= 0:
        ctx = _LLAMACPP_DEFAULT_CTX
    return min(ctx, POOLING_BATCH_CAP)


def llamacpp_task_flags(task: str | None, params: dict | None = None) -> list[str]:
    """Engine flags that make a llama.cpp ``llama-server`` serve a NON-chat
    task. A plain chat deploy adds nothing (back-compat).

      embed  → ``--embeddings`` (pooling: the model's own, see below)
      rerank → ``--reranking``  (+ ``--pooling rank``)

    #2435: embed injects NO pooling. An embedding GGUF declares its pooling
    (``<arch>.pooling_type``: Qwen3-Embedding is LAST, nomic is mean) and
    llama.cpp applies it when the flag is absent. Forcing ``mean`` put every
    2026.09 embedding in a different space than the GPUStack-built indexes
    (cos 0.66-0.76 on 0.208) and flattened retrieval scores. A deployment that
    must keep another pooling (an index built under it) carries ``pooling`` in
    its params; the manager's migration 0024 pins ``mean`` on the deployments
    that existed before this change.

    Without ``--embeddings`` the server answers ``/v1/embeddings`` with
    "this server does not support embeddings" — the exact 0.91 playground gap.

    Pooling models are NON-CAUSAL: the whole input is embedded in a SINGLE
    forward pass, so any single input longer than the physical batch
    (``-ub``/``--ubatch-size``) is REJECTED — ``input (N tokens) is too large to
    process. increase the physical batch size``. llama.cpp defaults that batch
    to 512, which silently fails every realistic RAG/rerank chunk; downstream
    the LiteLLM router then cools the deployment down and the whole embed path
    returns 429. So for embed/rerank we default ``--batch-size`` and
    ``--ubatch-size`` to cover the deployment's context (see
    ``_pooling_batch_target``). Chat is left alone: it is causal/incremental and
    the 512 default is correct there.

    Explicit params win: a flag the operator already set in ``params`` is not
    re-added here (so an override pooling / manual ``--embeddings`` /
    hand-tuned batch sizes all stand)."""
    t = normalize_task(task)
    if t == "chat":
        return []
    have = {normalize_flag(k) for k in (params or {})}
    flags: list[str] = []
    if t == "embed":
        if "embeddings" not in have:
            flags.append("--embeddings")
    else:  # rerank
        if "reranking" not in have:
            flags.append("--reranking")
        if "pooling" not in have:
            flags += ["--pooling", "rank"]
    # Physical/logical batch must cover the input for these non-causal modes.
    # Only fill in a size the operator did not pin (long or short flag form).
    target = _pooling_batch_target(params)
    if not (have & {"batch-size", "b"}):
        flags += ["--batch-size", str(target)]
    if not (have & {"ubatch-size", "ub"}):
        flags += ["--ubatch-size", str(target)]
    return flags


#: #2520: llama.cpp's context checkpoints are a PER-MODEL parameter. The
#: driver used to force ``--ctx-checkpoints 0`` on every launch, so a hybrid /
#: recurrent model (qwen3.6) could never reuse a prompt prefix: measured on
#: prod's exact args and GGUF (2026-09-26), the 2nd request with
#: the same 11.6k-token prefix took 12.8 s at 0 and 0.68 s at 8. The default
#: stays 0 (the host-RAM containment below), injected ONLY when the model's
#: params do not set the value. ``swa-checkpoints`` is llama.cpp's older
#: spelling of the same option, so a model that sets either one owns it.
#: The manager's admission mirrors both names in ``app/footprint.py``
#: (compared by tests/unit/llm-manager/test_2520_ctx_checkpoints_admission.py).
LLAMACPP_CTX_CHECKPOINT_FLAGS = frozenset({"ctx-checkpoints", "swa-checkpoints"})
LLAMACPP_DEFAULT_CTX_CHECKPOINTS = 0


def _rewrite_removed_llamacpp_flags(params: dict) -> dict:
    """Stored parameters that name a flag upstream has REMOVED, rewritten to
    its replacement — llama-server refuses an unknown flag at start, so the
    engine would never come up.

    ``no-mmap``: removed in llama.cpp v0.4.1 (b10964) in favour of
    ``--load-mode``; "no mmap" is ``--load-mode none``. Deployments created
    from the catalog before the 2026.11 GA keep ``no-mmap: true`` in the
    manager's stored params, and this is what lets them start without anyone
    editing them. ``no-mmap: false`` is the default behaviour and is simply
    dropped. A ``load-mode`` the deployment already names wins."""
    out: dict = {}
    want_none = False
    for k, v in params.items():
        if normalize_flag(k) == "no-mmap":
            if v is True or str(v).strip().lower() in ("1", "true", "on", "yes"):
                want_none = True
            logger.info("engine flag --no-mmap was removed upstream; using --load-mode none")
            continue
        out[k] = v
    if want_none and not any(normalize_flag(k) == "load-mode" for k in out):
        out["load-mode"] = "none"
    return out


#: #3936: the flags that keep a per-layer token table (Qwen4's n-gram table,
#: 21.8 GB at Q8_0) out of resident host memory: mapped, and read on demand.
#: Without them llama.cpp keeps the table in a host buffer — the lazy AUTO
#: default turns itself off on devices that cannot map host memory — and a
#: 32 GB host dies in a global OOM.
ON_DEMAND_TABLE_FLAGS = ("--load-mode", "mmap", "--lazy-mode", "on")
#: architectures whose weights carry the table (src/models/qwen4exp.cpp) —
#: the header's own keys and tensor names catch the others
ON_DEMAND_TABLE_ARCHITECTURES = frozenset({"qwen4exp"})
_LOAD_MODE_FLAGS = frozenset({"load-mode", "lm", "lazy-mode", "lzm"})
#: the load mode that maps the file and leaves the table to the page cache
#: (llama.cpp common/arg.cpp `--load-mode`; `mmap+mlock` pins every mapped
#: page in RAM, so the table is resident there too)
_MMAP_LOAD_MODES = frozenset({"mmap"})


def flag_pairs(argv) -> list[tuple[str, str | None]]:
    """``(flag, value)`` for every flag of a llama.cpp argv, ``value`` None
    for a switch. Read as flag/value pairs, never token by token: the token
    after a flag is that flag's value unless it starts with ``--`` — so
    ``--chat-template -lm`` is a template named "-lm" and ``--seed -1`` a
    seed. Every flag the builder writes is a ``--`` flag (``-ngl`` is
    followed by its number); ``--flag=value`` is one pair."""
    argv = [str(t) for t in argv or []]
    out: list[tuple[str, str | None]] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if not (len(tok) > 1 and tok[0] == "-" and (tok[1].isalpha() or tok[1] == "-")):
            i += 1                   # the binary, or a stray value
            continue
        if "=" in tok:
            name, value = tok.split("=", 1)
            out.append((name, value))
            i += 1
            continue
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if nxt is not None and not nxt.startswith("--"):
            out.append((tok, nxt))
            i += 2
        else:
            out.append((tok, None))
            i += 1
    return out


def _load_modes(command) -> tuple[str | None, str | None]:
    """The last ``--load-mode`` and ``--lazy-mode`` values the argv names."""
    load = lazy = None
    for flag, value in flag_pairs(command):
        name = normalize_flag(flag)
        if name in ("load-mode", "lm"):
            load = (value or "").strip().lower()
        elif name in ("lazy-mode", "lzm"):
            lazy = (value or "").strip().lower()
    return load, lazy


def table_kept_resident(command) -> bool:
    """Does this argv hold a per-layer token table in host RAM? Only
    ``--load-mode mmap --lazy-mode on`` reads it on demand; the defaults
    (`auto`) resolve to resident on devices that cannot map host memory."""
    load, lazy = _load_modes(command)
    return not (load in _MMAP_LOAD_MODES and lazy == "on")


def table_read_on_demand_needed(facts) -> bool:
    """Does any of the weight files (``gguf_check.weight_facts``) carry a
    per-layer token table?"""
    for f in facts or []:
        if isinstance(f, dict) and (f.get("on_demand_table") is True
                                    or f.get("arch") in ON_DEMAND_TABLE_ARCHITECTURES):
            return True
    return False


def read_table_on_demand(command, *, needed: bool) -> tuple[list, bool]:
    """#3936: ``command`` with ``ON_DEMAND_TABLE_FLAGS`` appended when the
    weight ``needed`` them, and whether they were. A load or lazy mode the
    deployment names itself — in any spelling, `--no-mmap` included (it
    arrives as `--load-mode none`) — is the operator's choice: unchanged."""
    command = [str(t) for t in (command or [])]
    if not needed:
        return command, False
    if any(normalize_flag(flag) in _LOAD_MODE_FLAGS for flag, _ in flag_pairs(command)):
        return command, False
    return [*command, *ON_DEMAND_TABLE_FLAGS], True


def llamacpp_command(
    model_path: str,
    *,
    ngl: int,
    mmproj: str | None = None,
    params: dict | None = None,
    binary: str | None = None,
    task: str = "chat",
) -> list[str]:
    """Assemble the shared llama.cpp-server argv used by both the AMD (GPU,
    ``ngl=999``) and CPU (``ngl=0``) drivers. Carries the hard-won tuning:
    host prompt-cache OFF (``--cache-ram 0``, always) and the ``--swa-full``
    ban. ``--ctx-checkpoints`` defaults to 0 but belongs to the model (#2520):
    a model whose params set it gets its own value instead of the default. ``--mmproj`` is appended for vision models; ``task``
    (chat|embed|rerank) adds the serve-mode flags (see ``llamacpp_task_flags``).

    ``binary`` leads the argv when set — the razzfazz llama.cpp runner images
    use a ``tini --`` entrypoint, so the server binary (``llama-server``) must
    be the first arg or tini tries to exec ``--model`` (exit 127). Omit for
    images whose entrypoint is already the binary."""
    cmd = ([binary] if binary else []) + [
        "--model", model_path,
        "--host", "0.0.0.0",
        "--port", "8080",
        "-ngl", str(ngl),
        "--cache-ram", "0",       # host prompt-cache OFF (RAM-exhaustion trap)
    ]
    # #2520: the default only where the model is silent — its own value (e.g.
    # qwen3.6's 8) then arrives through params_to_cli_flags below. Same
    # position as before, so a model without the parameter gets the exact
    # argv it always did.
    # #2621: a False/None value is "not set" (False emits no flag, None would
    # emit the string "None"), so the default 0 applies — llama.cpp's own
    # default is not charged by admission.
    params = {k: v for k, v in canonical_params(_rewrite_removed_llamacpp_flags(params or {})).items()
              if not (normalize_flag(k) in LLAMACPP_CTX_CHECKPOINT_FLAGS
                      and (v is False or v is None))}
    have = {normalize_flag(k) for k in params}
    if not (have & LLAMACPP_CTX_CHECKPOINT_FLAGS):
        cmd += ["--ctx-checkpoints", str(LLAMACPP_DEFAULT_CTX_CHECKPOINTS)]
    cmd += ["--jinja"]            # use the model's chat template
    if mmproj:
        cmd += ["--mmproj", mmproj]
    cmd += llamacpp_task_flags(task, params)
    cmd += params_to_cli_flags(params or {}, banned=LLAMACPP_BANNED_FLAGS)
    return cmd


# llama.cpp flag quirks the structured editor's param keys must map onto:
#  - alias: our key → the real llama.cpp flag (n_parallel→parallel, temperature→temp).
#  - VALUED bool: --flash-attn takes on|off, NOT a bare presence flag (a bare
#    "--flash-attn" makes llama.cpp consume the NEXT arg as its value → crash).
_FLAG_ALIASES = {"n-parallel": "parallel", "temperature": "temp"}
_VALUED_BOOL_FLAGS = frozenset({"flash-attn"})


#: #3498: alias (dash-normalised) -> canonical flag name. IDENTICAL to the
#: manager's app/param_keys.py ALIASES (a test compares the two).
PARAM_ALIASES = {
    **_FLAG_ALIASES,
    "n-ctx": "ctx-size",
    # llama.cpp's short flags (`-c 8192`, `-np 4`, ...): the same option
    "c": "ctx-size",
    "np": "parallel",
    "ngl": "n-gpu-layers",
    "gpu-layers": "n-gpu-layers",
    "b": "batch-size",
    "ub": "ubatch-size",
    "fa": "flash-attn",
    "ctk": "cache-type-k",
    "ctv": "cache-type-v",
}


def canonical_params(params) -> dict:
    """#3498: one key per flag, every key canonical (the flag name). When two
    stored spellings name one flag the canonical spelling wins — what the
    catalogue, the CLI and API callers write — and an alias counts only when
    no canonical key exists; among aliases only, the last wins (llama.cpp's
    own behaviour, so such a row launches as before). Before this a
    flag stored twice was emitted twice and llama.cpp kept the LAST one by
    JSONB key order: `parallel: 2` + `n_parallel: 1` ran ONE slot. The
    manager applies the identical rule (app/param_keys.py)."""
    out: dict = {}
    exact: dict = {}
    # JSONB key order (byte length, then bytes), as the manager stores and
    # reads it — the same input order on both sides.
    for k, v in sorted((params or {}).items(),
                       key=lambda kv: (len(str(kv[0]).encode()), str(kv[0]).encode())):
        c = normalize_flag(k)
        c = PARAM_ALIASES.get(c, c)
        is_exact = str(k) == c
        if c not in out or is_exact or not exact[c]:
            out[c] = v
            exact[c] = is_exact
    return out


def params_to_cli_flags(params: dict, *, banned: frozenset = frozenset()) -> list[str]:
    """Translate a param dict into CLI flags shared by all engines. A VALUED
    bool (e.g. flash-attn) becomes ``--flag on|off``; a plain bool a bare flag
    (only when true); everything else ``--flag value``. Keys are normalised +
    aliased to the real engine flag; ``banned`` flags are dropped with a warning
    (e.g. the AMD/Strix ``--swa-full`` host-OOM trap)."""
    flags: list[str] = []
    for raw_key, value in canonical_params(params).items():
        key = _FLAG_ALIASES.get(normalize_flag(raw_key), normalize_flag(raw_key))
        if key in banned:
            logger.warning("dropping banned engine flag %r (unsafe on this hardware)", raw_key)
            continue
        if key in _VALUED_BOOL_FLAGS:
            flags += [f"--{key}", ("on" if value else "off") if isinstance(value, bool) else str(value)]
        elif isinstance(value, bool):
            if value:
                flags.append(f"--{key}")
        elif isinstance(value, (dict, list)):
            # A structured value (e.g. vLLM --override-generation-config /
            # --hf-overrides) MUST be serialised as JSON, not Python repr —
            # str({"a": 1}) yields `{'a': 1}` (single quotes), which the engine's
            # json.loads rejects ("cannot be converted"). json.dumps gives valid
            # JSON the flag parser accepts (also valid for the flags that use
            # ast.literal_eval, since double-quoted JSON is a valid Python literal).
            flags += [f"--{key}", json.dumps(value, separators=(",", ":"))]
        else:
            flags += [f"--{key}", str(value)]
    return flags


# --- runtime layer (operates on an injected docker client) ------------------
#: Restart policy for socket-launched engines (#342).
#:
#: Every long-lived service in the stack sets `restart: unless-stopped` in its
#: compose file. Engines are launched through the docker socket, not compose, so
#: they inherited NO policy — a daemon restart or host reboot left them stopped,
#: the node re-adopted nothing, and the fleet came back empty with no error
#: anywhere. `unless-stopped` (not `always`) so a deliberate `stop_engine` stays
#: stopped rather than being resurrected by the daemon.
ENGINE_RESTART_POLICY = {"Name": "unless-stopped"}


#: CA-trust env vars an engine needs to trust the corporate TLS-intercept CA.
#: Same six as scripts/gen-corporate-proxy-overlay.py::CA_ENV_VARS and
#: modules/agents/manager/app/services/docker_client.py's #281 fix — one
#: constant set, never a locally-invented subset.
CORPORATE_CA_ENV_KEYS = (
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "GIT_SSL_CAINFO", "PIP_CERT", "NODE_EXTRA_CA_CERTS",
)


def _inject_corporate_proxy(environment: dict, volumes: dict) -> tuple[dict, dict]:
    """#283 — mirror #281 (agent-manager's socket-spawned per-user agents):
    an engine launched here via the docker socket is not a compose SERVICE,
    so the compose corporate-proxy overlay (Level C) never reaches it. The
    SPAWNER (worker-agent) must instead forward the SAME proxy routing + CA
    trust it received itself (worker-agent is expected to sit in the overlay's
    egress allow-list, exactly as agent-manager does) onto every engine it
    launches. No-op when the box is not proxied.

    CA env and CA MOUNT travel together (the empty-dir x509 trap: Docker
    creates a directory at a missing bind target and the TLS stack fails on
    "not a file"), and the bind SOURCE is a HOST path — the daemon behind
    docker-socket-proxy resolves it on the host filesystem, not inside the
    worker-agent container. Driver-provided ``environment`` (the LaunchSpec an
    engine driver already built) wins over these box-wide defaults.
    """
    if os.environ.get("RAZZFAZZ_CORPORATE_PROXY") != "1":
        return environment, volumes

    inject = {
        "HTTP_PROXY": os.environ.get("HTTP_PROXY", ""),
        "HTTPS_PROXY": os.environ.get("HTTPS_PROXY", ""),
        "http_proxy": os.environ.get("http_proxy", os.environ.get("HTTP_PROXY", "")),
        "https_proxy": os.environ.get("https_proxy", os.environ.get("HTTPS_PROXY", "")),
        "NO_PROXY": os.environ.get("NO_PROXY", ""),
        "no_proxy": os.environ.get("no_proxy", os.environ.get("NO_PROXY", "")),
    }
    volumes = dict(volumes)
    stack_host = os.environ.get("STACK_HOST_PATH", "")
    if stack_host:
        ca_in = os.environ.get("SSL_CERT_FILE") or "/certs/caddy-ca.pem"
        volumes["%s/certs/caddy-ca.pem" % stack_host] = {
            "bind": ca_in, "mode": "ro",
        }
        for key in CORPORATE_CA_ENV_KEYS:
            inject[key] = ca_in
    else:
        logger.warning(
            "RAZZFAZZ_CORPORATE_PROXY=1 but STACK_HOST_PATH unset — "
            "skipping CA bind for engine (proxy env still injected)")

    # Driver-provided env wins; only fill in vars we actually have a value for.
    environment = {**{k: v for k, v in inject.items() if v}, **environment}
    return environment, volumes


def ensure_engine_image(image: str, docker) -> str:
    """#1472: make sure ``image`` (a bare class image, e.g.
    ``llama-runner:b12110-vulkan``) exists on this node BEFORE ``containers.run``
    — docker-py's ``run()`` pulls a missing image itself, from docker.io, which
    (a) 404s for our runners and (b) is the public-registry reach #307 forbids.
    Measured on 0.175 (2026-09-05): `images/create?fromImage=llama-vulkan-runner`
    → 404, engine launch failed, deployment stuck.

    Missing → pull ``<allowed registry>/runners/<image>`` with the node's
    registry credential (#571/#1408) and tag it back to the bare name the
    drivers use. A pull that fails is a hard, explained failure — never a
    fall-through to docker's own resolution. Returns "present" | "pulled".

    Fakes without an ``images`` attribute (older driver tests) are treated as
    present: the real docker-py client always has it."""
    images = getattr(docker, "images", None)
    if images is None:
        return "present"
    try:
        images.get(image)
        return "present"
    except Exception:
        pass
    from .images import (ref_from_allowed_registry, registry_ref_for,
                         runner_pull_auth_config)
    local_repo, _, local_tag = image.rpartition(":")
    if "/" in local_tag:                         # only colon is a registry port
        local_repo, local_tag = image, ""
    if ref_from_allowed_registry(image):
        # #3112: an explicit pin, already on the allowed registry — a runner
        # upgrade's rollback pins the hub twin of the LOCAL tag the engine ran
        # (`llama-runner:b11778-…` → `<hub>/runners/llama-runner:b11778-…`).
        # Prefixing it once more (`<hub>/runners/<hub>/runners/…`) made it
        # unpullable. The same build under its local name is used first — no
        # download, and it is the very image the engine ran — then the ref is
        # pulled as it stands.
        twin = local_image_twin(image, docker)
        if twin is not None:
            try:
                images.get(twin).tag(local_repo, local_tag or None)
                logger.info("engine image %s provided by the local twin %s", image, twin)
                return "present"
            except Exception:                                 # noqa: BLE001
                logger.warning("tagging the local twin %s as %s failed; pulling",
                               twin, image, exc_info=True)
        ref = image
    else:
        ref = registry_ref_for(image)
    repo, _, tag = ref.rpartition(":")
    if "/" in tag or not repo:
        repo, tag = ref, None
    try:
        pulled = images.pull(repo, tag=tag, auth_config=runner_pull_auth_config())
        pulled.tag(local_repo or image, local_tag or None)
    except Exception as exc:  # noqa: BLE001 — explained, then fatal
        raise RuntimeError(
            f"engine image {image!r} is not on this node and could not be pulled from "
            f"{ref!r}: {exc}. The master publishes its runner images into the hub at "
            f"post-install (runners/…, #1472); this node never pulls from a public "
            f"registry (#307).") from exc
    logger.info("engine image %s pulled from %s and tagged locally", image, ref)
    return "pulled"


_WEIGHT_FLAGS = ("--model", "-m", "--mmproj")


def assert_no_weight_glob(command) -> None:
    """#3757: refuse an engine whose weight or projector argument is still a
    pattern. Neither docker nor llama-server expands a glob, so such an engine
    can only die on "file not found" — after the whole sharded download. The
    resolution belongs to the load path (``hf_pull.resolve_on_mount``); this is
    the last gate, here because every launch (the supervisor's restarts too)
    goes through ``start_engine``. Only these arguments are checked: a param
    such as ``--override-tensor`` legitimately carries a regex."""
    toks = [str(a) for a in (command or [])]
    for i, a in enumerate(toks):
        flag, eq, val = a.partition("=")
        if flag not in _WEIGHT_FLAGS:
            continue
        if not eq:
            if i + 1 >= len(toks):
                continue
            val = toks[i + 1]
        if any(c in val for c in "*?["):
            raise ValueError(
                f"refusing to start an engine on the unresolved pattern {val!r} "
                f"({flag}): the weight glob was not resolved on the models mount (#3757)")


def start_engine(spec: LaunchSpec, docker):
    """Launch the engine container from ``spec``. ``docker`` is a docker-py
    (or fake) client; returns the container handle."""
    assert_no_weight_glob(spec.command)
    ensure_engine_image(spec.image, docker)
    environment, volumes = _inject_corporate_proxy(spec.environment, spec.volumes)
    return docker.containers.run(
        spec.image,
        restart_policy=ENGINE_RESTART_POLICY,
        command=spec.command,
        name=spec.name,
        detach=True,
        environment=environment,
        devices=spec.devices,
        group_add=spec.group_add,
        volumes=volumes,
        network=spec.network,
        runtime=spec.runtime,
        security_opt=spec.security_opt,
        shm_size=spec.shm_size,
        mem_limit=spec.mem_limit,
        # #674 review: engines carry razzfazz.managed=true like every other
        # socket-provisioned container — the rzfz lifecycle verbs stop/
        # revive them and the #670 orphan guard protects them. Central here
        # (not per driver) so no hardware class can forget it. Pre-existing
        # engines gain the label on their next (re)launch.
        labels={**(spec.labels or {}), "razzfazz.managed": "true"},
        # #2393: least privilege. Only the settings a spec actually carries are
        # passed, so an unhardened spec (LLM_ENGINE_HARDENING=off, or the AMD
        # root case's `user`) makes exactly the pre-#2393 call.
        **_hardening_kwargs(spec),
    )


def _hardening_kwargs(spec: LaunchSpec) -> dict:
    kw = {"user": spec.user, "cap_drop": spec.cap_drop or None,
          "read_only": spec.read_only or None, "tmpfs": spec.tmpfs or None,
          "pids_limit": spec.pids_limit}
    return {k: v for k, v in kw.items() if v is not None}


#: #2447: pauses between engine-launch attempts after a TRANSIENT docker failure.
#: Measured on 0.175 (2026-09-23): two launches seconds after staging had written
#: 116 GiB into the models volume timed out at the socket proxy's 60 s read
#: timeout; the same call took 0.01 s minutes later. Three attempts over ~40 s of
#: pauses (plus the timeouts themselves) cover that write-back stall.
ENGINE_LAUNCH_RETRY_DELAYS = (10, 30)

#: Status codes from the socket proxy that mean "the daemon did not answer in
#: time", not "the request was wrong". 4xx (missing image, name conflict,
#: bad device) are verdicts and are raised at once.
_TRANSIENT_DOCKER_STATUS = frozenset({502, 503, 504})
_TRANSIENT_EXC_NAMES = frozenset({"ReadTimeout", "ConnectTimeout", "Timeout", "ConnectionError",
                                  "ProtocolError", "ReadTimeoutError", "RemoteDisconnected"})


def is_transient_docker_error(exc: BaseException) -> bool:
    """A transport stall between the node and the daemon (timeout, dropped
    connection, proxy 502/503/504). Matched by class name across the MRO so the
    check needs neither `requests` nor `docker` imported (fakes in tests, and the
    SDK wraps urllib3/requests errors inconsistently between versions)."""
    names = {c.__name__ for c in type(exc).__mro__}
    if names & _TRANSIENT_EXC_NAMES:
        return True
    code = getattr(exc, "status_code", None)
    if code is None:
        code = getattr(getattr(exc, "response", None), "status_code", None)
    return code in _TRANSIENT_DOCKER_STATUS


def start_engine_retrying(spec: LaunchSpec, docker, *, sleep=None, start=None,
                          delays=ENGINE_LAUNCH_RETRY_DELAYS):
    """#2447: `start_engine`, retried on a transient docker failure.

    `containers.run` is create + start, so a timed-out call may have left a
    container behind. Before each retry the name is looked up: a RUNNING
    container is the launch that succeeded while the answer was lost, and is
    adopted; any other state is removed so the retry does not fail on the name.
    A non-transient error, or the last attempt's, is raised unchanged."""
    import time as _time

    sleep = sleep or _time.sleep
    start = start or start_engine
    attempt = 0
    while True:
        try:
            return start(spec, docker)
        except Exception as exc:
            if attempt >= len(delays) or not is_transient_docker_error(exc):
                raise
            logger.warning("engine launch of %s hit a transient docker failure (%s); "
                           "retrying in %ss (attempt %d of %d) (#2447)",
                           spec.name, type(exc).__name__, delays[attempt], attempt + 2, len(delays) + 1)
            sleep(delays[attempt])
            attempt += 1
            try:
                existing = docker.containers.get(spec.name)
            except Exception:
                existing = None
            if existing is not None:
                try:
                    existing.reload()
                except Exception:
                    pass
                if getattr(existing, "status", None) == "running":
                    logger.warning("engine %s is running after all — adopting it (#2447)", spec.name)
                    return existing
                try:
                    existing.remove(force=True)
                except Exception:
                    logger.warning("could not remove half-launched %s before the retry", spec.name,
                                   exc_info=True)


def stop_engine(name: str, docker, *, timeout: int = 20) -> bool:
    """Stop + remove the engine container. Idempotent: a missing container is
    a no-op returning False (never raises), so unload/drain is safe to retry."""
    try:
        container = docker.containers.get(name)
    except Exception:
        return False
    try:
        container.stop(timeout=timeout)
    except Exception:  # already stopped / gone — still try to remove
        logger.warning("stop_engine: stop(%s) failed; removing anyway", name)
    try:
        container.remove(force=True)
    except Exception:
        # #343: remove() was previously unguarded, so a container that vanished
        # between get() and remove() (operator unload racing the supervisor, or
        # docker reaping it) raised straight out of stop_engine — breaking the
        # documented "never raises" contract and aborting the supervisor tick for
        # every instance after this one.
        logger.warning("stop_engine: remove(%s) failed (already gone?)", name, exc_info=True)
        return False
    return True


def engine_logs(name: str, docker, *, tail: int = 200):
    return docker.containers.get(name).logs(tail=tail)


#: Why an engine version is missing. A CODE, not a sentence (#1932): the
#: console and any later check can branch on it, and a wording change cannot
#: silently break a reader. Same convention as `switch_interruption`'s `why`
#: (#1926), for the same reason — five different situations used to come out of
#: this probe as one empty cell, and each of them asks for a different action:
#:
#:   probed          a version was read
#:   not-applicable  this engine has no such string (vLLM); nothing to fetch
#:   no-image        the driver named no image; a config question, not a pull
#:   image-absent    the image is not on this node — PULL IT. The likely state
#:                   of a freshly enrolled worker, and the one an operator can
#:                   act on immediately.
#:   probe-failed    the one-shot run failed for another reason (docker socket
#:                   unreachable, binary missing in the image) — fix the node,
#:                   not the image.
#:   no-version-line the run SUCCEEDED and printed nothing recognisable —
#:                   upstream changed its output format. Distinct from every
#:                   failure above: nothing is broken on this box.
ENGINE_VERSION_WHY = (
    "probed", "not-applicable", "no-image", "image-absent", "probe-failed",
    "no-version-line",
)


def _image_leaf(ref: str) -> str:
    """``name:tag`` of an image reference with the registry host and the
    repository path removed (``a.b:5000/runners/llama-runner:x`` →
    ``llama-runner:x``); an untagged reference means ``:latest``."""
    ref = str(ref or "").split("@", 1)[0]
    leaf = ref.rsplit("/", 1)[-1]
    return leaf if ":" in leaf else f"{leaf}:latest"


def local_image_twin(image: str, docker):
    """Another reference on this node to the same ``name:tag`` as ``image`` —
    under a registry prefix, or without one — or None. Never raises (#3106)."""
    want = _image_leaf(image)
    try:
        images = docker.images.list()
    except Exception:                                         # noqa: BLE001
        return None
    for img in images or []:
        for ref in (getattr(img, "tags", None) or []):
            if ref != image and _image_leaf(ref) == want:
                return ref
    return None


def probe_engine_version_detail(image: str, docker, *, binary: str = "llama-server",
                                runtime: str | None = None, environment: dict | None = None):
    """→ ``{"version": str|None, "why": <one of ENGINE_VERSION_WHY>}``.

    Runs ``<binary> --version`` in a one-shot ``--remove`` container; the image
    entrypoint (``tini --``) execs the leading binary, so the command is
    ``[binary, '--version']``. NEVER raises — a probe failure yields a `None`
    version, and the node still registers.

    WHAT CHANGED AND WHY (#1932). This used to return the string or `None`, and
    `None` meant any of five things. Measured on 0.91 (2026-09-10): the thin
    node `gb10-191` reported `ready` with an EMPTY engine_version, and from the
    manager that is indistinguishable from a broken probe — so the question
    "must I raise this worker for fix X to apply?" was unanswerable for exactly
    the node shape the 2026.09 cutover targets (#266 E7).

    `image-absent` is split out from `probe-failed` deliberately, because it is
    the difference between "pull the image" and "fix the node". It is detected
    on the exception's CLASS NAME rather than by importing docker's error
    types: this module is imported off-box, where the docker SDK need not be
    installed, and the existing code in this tree lazy-imports it for that
    reason. A name check costs nothing and adds no import.
    """
    # The GPU runtime the engine itself is launched with. A CUDA build of
    # llama-server links libcuda, which only the nvidia container runtime maps
    # in: run bare, the binary cannot even print its version, and every NVIDIA
    # worker reported `probe-failed` (measured on a GB10 for both b11778 and
    # b12110). Passed only when the driver names one, so the call for every
    # other engine is unchanged.
    extra = {}
    if runtime:
        extra["runtime"] = runtime
    if environment:
        extra["environment"] = dict(environment)

    def _run(ref):
        return docker.containers.run(
            ref, [binary, "--version"], remove=True, stdout=True, stderr=True, **extra
        )

    try:
        out = _run(image)
    except Exception as exc:                                  # noqa: BLE001
        absent = type(exc).__name__ in ("ImageNotFound", "NotFound")
        # #3106: the runner is often on the node under ANOTHER name for the
        # same build — the registry-qualified one a runner upgrade pulls
        # (`<registry>/runners/llama-runner:b12110-cpu`) versus the plain local
        # tag the driver names (`llama-runner:b12110-cpu`), or the other way
        # round. Asking for one spelling and answering `image-absent` told the
        # operator to pull an image the node already had.
        twin = local_image_twin(image, docker) if absent else None
        if twin is None:
            return {"version": None,
                    "why": "image-absent" if absent else "probe-failed"}
        try:
            out = _run(twin)
        except Exception:                                     # noqa: BLE001
            return {"version": None, "why": "probe-failed"}
    try:
        text = out.decode("utf-8", "ignore") if isinstance(out, (bytes, bytearray)) else str(out)
        for line in text.splitlines():
            if "version" in line.lower():
                return {"version": line.strip()[:120], "why": "probed"}
        text = text.strip()
        if text:
            return {"version": text[:120], "why": "probed"}
        return {"version": None, "why": "no-version-line"}
    except Exception:                                         # noqa: BLE001
        # Decoding an unexpected payload must not cost the node its
        # registration — the whole point of a best-effort probe.
        return {"version": None, "why": "probe-failed"}


def probe_engine_version(image: str, docker, *, binary: str = "llama-server"):
    """The version alone, for callers that do not care why it is missing."""
    return probe_engine_version_detail(image, docker, binary=binary)["version"]


def probe_verdict(health_url: str, *, http_get) -> str:
    """What a health probe says about an engine that was serving.

    ``ok``: 200. ``down``: it refused, or it answered anything else (llama.cpp
    says 503 while it loads). ``busy``: no answer in time, which proves nothing,
    because an engine generating under load may be slow to answer /health.
    """
    try:
        return "ok" if int(http_get(health_url)) == 200 else "down"
    except Exception as exc:  # noqa: BLE001 - every failure is a verdict here
        timed_out = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
        return "busy" if timed_out else "down"


def probe_health(health_url: str, *, http_get) -> bool:
    """Real readiness probe: ready ONLY when the engine's health endpoint
    returns HTTP 200. llama.cpp's /health is 503 while the model is still
    loading and 200 once it can serve — so this is true readiness, not just
    'container is up'. Any transport error (not up yet) → not ready."""
    try:
        return int(http_get(health_url)) == 200
    except Exception:
        return False
