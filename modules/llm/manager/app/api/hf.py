# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""#295 HuggingFace model browser for the Deploy flow.

Search HuggingFace for GGUF model repos, inspect a repo's quant files (sizes +
multi-part shard grouping), read its README, and check whether each quant fits a
worker's memory budget — so an operator can pick + deploy a model without
leaving the console (GPUStack-style).

  GET /api/hf/search?q=<query>   GGUF repos matching the query (by downloads)
  GET /api/hf/repo/{repo_id}     files→quants (+ sizes/parts), README, fits-check,
                                 licence + model-card link (#3299)

Admin-gated (require_admin, like the rest of /api/*). NETWORK-MODE GUARDED: HF is
only reached in online/proxied — in offline mode it returns 503 (the offline path
is the in-stack Zot mirror). In proxied mode httpx inherits HTTPS_PROXY via
trust_env, so the calls ride the corporate proxy (mirrors worker-agent hf_pull).

All HTTP is bounded + best-effort: a HF outage returns a clean 502/503, never a
hang or a 500 stack trace. The deploy itself is unchanged — the browser just
pre-fills POST /api/deployments (model_name + files + hf_repo), which already
fetches the weights on the worker (#287).
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.authz import Role, require_role
from app.db import session_scope
from app.model_license import license_facts

logger = logging.getLogger("orchestrator.hf")

_HF_API = "https://huggingface.co/api"
_HF_HOST = "https://huggingface.co"
_HTTP_TIMEOUT = 15.0
# #352 One budget for the WHOLE repo lookup, not five independent ones.
#
# `hf_repo` issues up to five sequential upstream calls, each bounded at
# _HTTP_TIMEOUT, with nothing bounding the sequence — so a slow-but-not-dead
# HuggingFace (or a corporate proxy adding latency in `proxied` mode) gives a
# worst case near 75 s for one console click. `hf_repo` is a plain `def`, so
# FastAPI runs it in the anyio worker threadpool: each in-flight lookup holds a
# pooled thread that the rest of the management API shares, and the console has no
# client-side timeout, so the operator just watches a spinner.
#
# Calls 2-5 are already best-effort — each degrades gracefully on failure — which
# is what makes this cheap: they can be time-bounded as a group without changing
# what a successful lookup returns. Returning the repo with `arch: null` after 25 s
# beats returning the complete answer after 75.
_LOOKUP_BUDGET = 25.0      # whole-handler ceiling
_ENRICH_TIMEOUT = 5.0      # per optional call, further capped by what is left
_MIN_CALL_SECONDS = 0.5    # below this, skip rather than start a doomed request
_README_MAX = 250000
# leave headroom over the raw weight size for the KV cache + engine runtime.
_FIT_SAFETY = 0.90

# quant label from a GGUF filename: ...-Q4_K_M.gguf / .IQ3_XXS. / -Q8_0- / f16
_QUANT_RE = re.compile(
    r"(?i)(?:^|[.\-_])((?:I?Q\d(?:_[0-9A-Za-z]+)*)|F16|FP16|BF16|F32)(?:[.\-_]|$)"
)
# #3628: the label an operator reads, from the file STEM (basename, `.gguf` and
# the shard suffix stripped). Sharded quants sit in a folder named after the
# quant (`UD-Q3_K_M/…-UD-Q3_K_M-00001-of-00003.gguf`); matched on the whole
# path, `_QUANT_RE` hit the folder first, found `/` behind it and backed off to
# `Q3_K`, so UD-Q3_K_M and UD-Q3_K_XL both read "Q3_K". The token must end at a
# `.`/`-` or the end of the stem (never `_`), which keeps the variant suffix, and
# a variant prefix (`UD-`, Unsloth Dynamic) stays part of the name.
_QUANT_LABEL_RE = re.compile(
    r"(?i)(?:^|[.\-_])((?:UD[-_])?(?:I?Q\d(?:_[0-9A-Za-z]+)*|TQ\d_\d|MXFP4(?:_MOE)?"
    r"|NVFP4|BF16|FP16|F16|F32|FP8))(?=[.\-]|$)"
)
# multi-part shard suffix: model-00001-of-00003.gguf
_PART_RE = re.compile(r"(?i)-\d{5}-of-\d{5}\.gguf$")
# #3402: an MTP head ships as `MTP/mtp-Qwen3.8-27B-Q4_0.gguf` — the PREFIX is
# the marker. A token anywhere would also hide a full weight that merely keeps
# its MTP layers (`…-MTP-Q4_K_M.gguf`), so only the prefix counts.
_MTP_HEAD_RE = re.compile(r"(?i)^mtp[.\-_]")

# UI sort label → HF Hub server-side sort key.
_HF_SORT = {"trending": "trendingScore", "downloads": "downloads",
            "likes": "likes", "updated": "lastModified"}
# UI format → the HF query marker for a servable WORKER TYPE (repeated params).
_HF_FORMAT = {
    "gguf": [("filter", "gguf")],                      # llama.cpp (AMD / CPU)
    "safetensors": [("filter", "safetensors")],        # vLLM (NVIDIA)
    "vllm": [("filter", "safetensors")],
    "mlx": [("filter", "mlx")],                        # Mac gateway (verified:
    #   filter=mlx returns mlx-community repos; library=mlx does NOT filter)
}
# UI task → HF pipeline_tag (rerank has no reliable tag → left unfiltered).
_HF_TASK = {"chat": "text-generation", "embed": "sentence-similarity",
            "vision": "image-text-to-text"}

# Recommended sampling params to scrape from a model card ("recommended
# settings: temperature=0.7, top_p=0.8, …"). alias → canonical param name; the
# value is the first plausible number that follows the term within ~24 chars.
_REC_PARAMS = {
    "temperature": "temperature", "temp": "temperature",
    "top_p": "top_p", "top-p": "top_p",
    "top_k": "top_k", "top-k": "top_k",
    "min_p": "min_p", "min-p": "min_p",
    "presence_penalty": "presence_penalty", "presence penalty": "presence_penalty",
    "frequency_penalty": "frequency_penalty", "frequency penalty": "frequency_penalty",
    "repetition_penalty": "repeat_penalty", "repeat_penalty": "repeat_penalty",
    "repeat penalty": "repeat_penalty", "repetition penalty": "repeat_penalty",
}


class _Deadline:
    """#352 Remaining-time budget for a multi-call handler.

    ``timeout(cap)`` returns the timeout for the next OPTIONAL call, or None when
    too little budget is left to be worth starting one. Starting a request with
    0.1 s left just guarantees a timeout exception and burns the connection setup,
    so it is skipped instead.

    Injectable clock so the behaviour is testable without sleeping.
    """

    def __init__(self, budget: float, clock=None):
        self._clock = clock or time.monotonic
        self._end = self._clock() + budget

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    def timeout(self, cap: float):
        left = self.remaining()
        if left < _MIN_CALL_SECONDS:
            return None
        return min(cap, left)

    def expired(self) -> bool:
        return self.remaining() < _MIN_CALL_SECONDS


def arch_from_config(cfg: dict, *, source: str = "config.json",
                     engine: Optional[dict] = None) -> Optional[dict]:
    """Extract the dims the KV-cache estimate needs from a HF config.json:
    layers, kv-heads (GQA-aware), head-dim — and, #3930, the attention layout
    of EVERY model (`attention_layout`). None if the essentials are absent.
    Handles the nested ``text_config`` some multimodal configs use.

    `source` names where the config came from; the console shows it next to
    the estimate. `engine` is what llama.cpp implements for it when a GGUF
    header states that itself (gguf_meta.arch_from_gguf); never taken from
    the config — a config.json is input from anyone."""
    if not isinstance(cfg, dict):
        return None
    c = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
    layers = c.get("num_hidden_layers") or c.get("n_layer")
    n_heads = c.get("num_attention_heads") or c.get("n_head")
    kv_heads = c.get("num_key_value_heads") or n_heads
    hidden = c.get("hidden_size") or c.get("n_embd")
    head_dim = c.get("head_dim")
    if head_dim is None and hidden and n_heads:
        try:
            head_dim = int(hidden) // int(n_heads)
        except (TypeError, ValueError, ZeroDivisionError):
            head_dim = None
    dims = [_dim(v) for v in (layers, kv_heads, head_dim)]
    if None in dims:
        # a missing, negative, zero or non-integer dimension: no estimate
        # rather than a negative or vanishing KV term
        return None
    out = {"layers": dims[0], "kv_heads": dims[1], "head_dim": dims[2]}
    out = attention_layout(c, out, engine=_engine_caps(cfg, c, engine))
    out["source"] = source
    if (isinstance(engine, dict) and engine.get("table") is True) or _ple_layers(c):
        # #3936: a per-layer token table, which llama.cpp keeps in host RAM
        # unless the engine reads it on demand
        out["on_demand_table"] = True
    return out


def _ple_layers(c: dict) -> bool:
    """#3936: does the config name layers that read a per-layer token table
    (`ple_layer_ids`, 1-based; empty means none — the converter writes no
    table then)?"""
    ids = c.get("ple_layer_ids")
    return isinstance(ids, list) and any(
        isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids)


def _dim(v) -> Optional[int]:
    """A positive integer dimension, or None. A bool, a string, a fraction, a
    zero or a negative value is not a dimension."""
    if isinstance(v, bool):
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if not isinstance(v, int) or v < 1 or v > _MAX_LAYERS_OR_DIM:
        return None
    return v


#: #3930 review — ENGINE capability, not per-model measurement. The estimate
#: may only discount what llama.cpp itself does not allocate, and llama.cpp
#: implements these mechanisms per architecture:
#:
#: MLA (one K-only latent per layer, no V): only where the converter writes
#: `key_length_mla` (`llama_hparams::is_mla`) — the deepseek2 family and the
#: architectures built on it. A model with `kv_lora_rank` outside this set
#: (MiniCPM3) is cached as plain K+V with its decompressed head dims.
_MLA_MODEL_TYPES = frozenset({
    "deepseek_v2", "deepseek_v3", "deepseek_v32", "kimi_k2", "kimi_linear",
    "glm4_moe_lite", "glm_moe_dsa", "mistral4", "youtu"})
_MLA_ARCHITECTURES = frozenset({
    "DeepseekV2ForCausalLM", "DeepseekV3ForCausalLM", "DeepseekV32ForCausalLM",
    "Glm4MoeLiteForCausalLM", "GlmMoeDsaForCausalLM", "KimiK25ForConditionalGeneration",
    "KimiVLForConditionalGeneration", "KimiLinearForCausalLM", "KimiLinearModel",
    "MistralLarge4ForConditionalGeneration", "YoutuForCausalLM"})
#: `kv_lora_rank` models llama.cpp is known NOT to run as MLA: plain K+V, and
#: the layout is then known rather than "unknown".
_NOT_MLA_MODEL_TYPES = frozenset({"minicpm3"})
#: Sliding-window layers get a window-sized cache only in the architectures
#: llama.cpp builds an iSWA cache for. `llama` (Mistral-7B, Ministral-8B) and
#: qwen2/qwen3 (`use_sliding_window`) do not: every layer keeps the context.
_SWA_MODEL_TYPES = frozenset({
    "gemma2", "gemma3", "gemma3_text", "gemma3n", "gemma3n_text", "gemma4", "gemma4_text",
    "cohere2", "exaone4", "gpt_oss", "llama4", "llama4_text", "olmo3", "smallthinker",
    "afmoe", "inkling2", "inkling2_loop", "inkling2_loop_text"})


def _engine_caps(cfg: dict, c: dict, given: Optional[dict] = None) -> dict:
    """What llama.cpp implements for this config's architecture: ``given``
    when the caller read it from a GGUF header (gguf_meta.arch_from_gguf),
    else from the config's model type. Never read from the config dict
    itself — a key in a config.json must not switch a discount on."""
    if isinstance(given, dict):
        return given
    types = {t for t in (cfg.get("model_type"), c.get("model_type")) if isinstance(t, str)}
    archs = cfg.get("architectures")
    archs = {a for a in archs if isinstance(a, str)} if isinstance(archs, list) else set()
    return {"mla": bool(types & _MLA_MODEL_TYPES or archs & _MLA_ARCHITECTURES),
            "not_mla": bool(types & _NOT_MLA_MODEL_TYPES),
            "swa": bool(types & _SWA_MODEL_TYPES)}


#: #3930: per-layer kinds. A FULL layer keeps a context-sized KV cache, a
#: SLIDING one a window-sized cache, a LINEAR (recurrent / state-space /
#: convolution) one a small fixed state per sequence and no KV, a NONE layer
#: (MLP only) nothing. A kind nobody recognises is charged as FULL and makes
#: the layout "unknown".
_FULL, _LIN, _SWA, _NONE, _UNK = "full", "linear", "sliding", "none", "unknown"
_KIND_BY_NAME = {
    **{n: _FULL for n in ("full_attention", "attention", "global_attention", "global", "full")},
    **{n: _LIN for n in ("linear_attention", "mamba", "mamba2", "ssm", "conv", "recurrent",
                         "linear", "deltanet", "gated_deltanet", "rwkv")},
    **{n: _SWA for n in ("sliding_attention", "sliding_window_attention", "local_attention",
                         "local", "sliding", "swa")},
    **{n: _NONE for n in ("mlp", "moe", "ffn", "dense")},
}
#: Nemotron-H's `hybrid_override_pattern`: one character per layer.
_KIND_BY_CHAR = {"*": _FULL, "M": _LIN, "-": _NONE, "E": _NONE}
_MAX_LOOP_PASSES = 16
_MAX_DIM = 1 << 16
_MAX_LAYERS_OR_DIM = 1 << 20


class _Layout(ValueError):
    """A layout field that does not hold up; the caller falls back."""


def _pos_int(v, *, lo: int = 1, hi: Optional[int] = None) -> int:
    # bool is an int subclass; a float, a string or None is not a count
    if isinstance(v, bool) or not isinstance(v, int) or v < lo or (hi is not None and v > hi):
        raise _Layout(f"{v!r} is not an integer in [{lo}, {hi}]")
    return v


def attention_layout(c: dict, arch: dict, engine: Optional[dict] = None) -> dict:
    """#3930 (replaces the #3498 allowlist): read the attention layout of ANY
    model from the standard config fields, so `layers` becomes the number of
    layer APPLICATIONS whose KV grows with the context — what llama.cpp
    allocates the context-sized cache for — window layers are returned as
    `swa` (charged for their bounded cache in footprint.py), and an MLA model
    is charged for its latent (`kv_factor` 1: one tensor per layer, #3634).

    Fields read, whatever the model_type: `layer_types` (full / linear /
    sliding), `layers_block_type`, `hybrid_override_pattern`,
    `full_attention_interval`, `attn_layer_period`/`attn_layer_offset`,
    `sliding_window_pattern`, `local_layer_ids` + `loop_config`,
    `sliding_window`/`sliding_window_size` (+ `swa_*` dims), `kv_lora_rank` +
    `qk_rope_head_dim`.

    `layout` says what the answer rests on: full / hybrid / sliding / mla, or
    "unknown" — charged as full attention on every layer the config does not
    prove to hold no context. A config.json is input from anywhere, so a
    field that is missing, malformed, or contradicted by another field never
    shrinks the estimate: the result is then the full-attention charge with
    the basic dimensions. The KV term never disappears. It never raises.

    #3930 review: a discount is applied only where llama.cpp applies it
    (`engine`, from `_engine_caps`): MLA's K-only latent for the
    architectures that implement MLA, window-sized caches for the ones that
    implement sliding-window attention. Elsewhere the same fields are charged
    as full K+V on every layer and the layout says "unknown"."""
    base = dict(arch)
    try:
        out = _layout(c, dict(arch), engine or {})
        _pos_int(out["layers"], hi=base["layers"] * _MAX_LOOP_PASSES)
        return out
    except (_Layout, TypeError, ValueError, KeyError, AttributeError) as e:
        logger.info("attention layout of %s not used (%s): full-attention KV estimate",
                    c.get("model_type") or "a model", e)
        base["layout"] = _UNK
        return base


def _named_kinds(v, total, table, what):
    if isinstance(v, str) and table is _KIND_BY_CHAR:
        seq = list(v)
    elif isinstance(v, list):
        seq = v
    else:
        raise _Layout(f"{what} is not a per-layer list")
    if len(seq) != total:
        raise _Layout(f"{what} does not name every layer")
    return [table.get(x.strip().lower() if table is _KIND_BY_NAME else x, _UNK)
            if isinstance(x, str) else _UNK for x in seq]


def _layer_kinds(c: dict, total: int) -> tuple[list, bool]:
    """(kind per layer, whether any field described the layers)."""
    sources = []
    if c.get("layer_types") is not None:
        sources.append(_named_kinds(c["layer_types"], total, _KIND_BY_NAME, "layer_types"))
    if c.get("layers_block_type") is not None:
        sources.append(_named_kinds(c["layers_block_type"], total, _KIND_BY_NAME,
                                    "layers_block_type"))
    if c.get("hybrid_override_pattern") is not None:
        sources.append(_named_kinds(c["hybrid_override_pattern"], total, _KIND_BY_CHAR,
                                    "hybrid_override_pattern"))
    if c.get("full_attention_interval") is not None:
        n = _pos_int(c["full_attention_interval"], hi=total)
        sources.append([_FULL if (i + 1) % n == 0 else _LIN for i in range(total)])
    if c.get("attn_layer_period") is not None or c.get("attn_layer_offset") is not None:
        p = _pos_int(c.get("attn_layer_period"), hi=total)
        o = _pos_int(c.get("attn_layer_offset"), lo=0, hi=p - 1)
        sources.append([_FULL if i % p == o else _LIN for i in range(total)])
    if c.get("sliding_window_pattern") is not None:
        n = _pos_int(c["sliding_window_pattern"], hi=total)
        sources.append([_FULL if (i + 1) % n == 0 else _SWA for i in range(total)])
    if c.get("local_layer_ids") is not None:
        local = c["local_layer_ids"]
        if not isinstance(local, list) or not local:
            raise _Layout("local_layer_ids is not a list")
        local_set = {_pos_int(i, lo=0, hi=total - 1) for i in local}
        if len(local_set) != len(local):
            raise _Layout("local_layer_ids repeats a layer")
        sources.append([_SWA if i in local_set else _FULL for i in range(total)])
    if not sources:
        return [_FULL] * total, False
    if any(s != sources[0] for s in sources[1:]):
        raise _Layout("the layout fields contradict each other")
    return sources[0], True


def _layout(c: dict, arch: dict, engine: dict) -> dict:
    total = arch["layers"]
    kinds, described = _layer_kinds(c, total)
    unknown = bool(engine.get("force_unknown"))
    if _SWA in kinds and not engine.get("swa"):
        # the config marks window layers, but llama.cpp gives this
        # architecture no window cache: every one keeps the context
        kinds = [_FULL if k == _SWA else k for k in kinds]
        unknown = True
    start = end = 0
    passes = 1
    loop = c.get("loop_config")
    if loop is not None:
        if not isinstance(loop, dict):
            raise _Layout("loop_config is not a mapping")
        start = _pos_int(loop.get("core_start"), lo=0, hi=total - 1)
        end = _pos_int(loop.get("core_end"), lo=start + 1, hi=total)
        passes = _pos_int(loop.get("num_passes"), hi=_MAX_LOOP_PASSES)

    def apps(i):
        return passes if start <= i < end else 1

    n_ctx = sum(apps(i) for i, k in enumerate(kinds) if k in (_FULL, _UNK))
    n_swa = sum(apps(i) for i, k in enumerate(kinds) if k == _SWA)
    if n_ctx < 1:
        # a model with no context-sized layer at all is not a claim a
        # config.json gets to make on its own
        raise _Layout("no layer keeps a context-sized cache")
    unknown = unknown or _UNK in kinds
    window = c.get("sliding_window_size")
    if window is None:
        window = c.get("sliding_window")
    if n_swa:
        # a window layer without a usable window is charged as full attention
        arch["swa"] = {"layers": n_swa,
                       "kv_heads": _pos_int(c.get("swa_num_key_value_heads", arch["kv_heads"])),
                       "head_dim": _pos_int(c.get("swa_head_dim", arch["head_dim"])),
                       "window": _pos_int(window)}
    elif not described and window is not None and c.get("use_sliding_window") is not False:
        # a window with no layer pattern (Mistral-7B-v0.1 style): which layers
        # it applies to, and whether the engine honours it, is not stated.
        unknown = True
    arch["layers"] = n_ctx
    mla = False
    if engine.get("gguf"):
        # a GGUF header states the cached widths itself: K = key_length,
        # V = value_length, K only when the header carries the MLA lengths
        if engine.get("mla"):
            arch["kv_factor"] = 1
            mla = True
        elif engine.get("v_head_dim") is not None:
            arch["v_head_dim"] = _pos_int(engine["v_head_dim"], hi=_MAX_DIM)
    elif c.get("kv_lora_rank") is not None:
        rank = _pos_int(c["kv_lora_rank"], hi=_MAX_DIM)
        rope = _pos_int(c.get("qk_rope_head_dim"), hi=_MAX_DIM)
        if engine.get("mla"):
            # #3634: MLA caches the compressed latent plus the rope key, one
            # tensor per layer and token (no separate V)
            arch.update(kv_heads=1, head_dim=rank + rope, kv_factor=1)
            mla = True
        else:
            # #3930 review: not run as MLA (MiniCPM3): the decompressed K
            # (nope + rope) and V per KV head, both cached
            # (V defaults to hidden / heads, as llama.cpp's value_length does)
            plain = arch["head_dim"]
            nope = c.get("qk_nope_head_dim")
            v = c.get("v_head_dim")
            arch["head_dim"] = _pos_int(nope, hi=_MAX_DIM) + rope if nope is not None else plain
            arch["v_head_dim"] = _pos_int(v, hi=_MAX_DIM) if v is not None else plain
            if not engine.get("not_mla"):
                unknown = True
    # #3930 review: the sparse-attention indexer keeps its own K-only cache
    # (one head) next to the attention cache, on every context-sized layer
    idx = engine.get("indexer") if engine.get("gguf") else (
        c.get("index_head_dim") if c.get("index_head_dim") is not None
        else c.get("indexer_head_dim"))
    if idx is not None:
        width = _pos_int(idx, hi=_MAX_DIM)
        if not engine.get("gguf"):
            # a pooled-key indexer caches its rows side by side
            # (llama_memory_hybrid_idx: key_length x kpool_row): glm5-next's
            # `index_kpool` key | gate | pooled, Qwen4's
            # `indexer_compress_ratio` raw | pooled
            kpool, ratio = c.get("index_kpool"), c.get("indexer_compress_ratio")
            if kpool is not None and _pos_int(kpool, lo=0, hi=_MAX_DIM) > 0:
                width *= 3
            elif ratio is not None and _pos_int(ratio, lo=0, hi=_MAX_DIM) > 0:
                width *= 2
        arch["indexer"] = {"layers": n_ctx, "head_dim": width}
    if unknown:
        arch["layout"] = _UNK
    elif mla:
        arch["layout"] = "mla"
    elif n_swa:
        arch["layout"] = "sliding"
    elif any(k in (_LIN, _NONE) for k in kinds):
        arch["layout"] = "hybrid"
    else:
        arch["layout"] = "full"
    return arch


# GGUF/MLX repos rarely carry config.json — but their card frontmatter names a
# `base_model` (org/name) whose config we can read for the arch dims.
_BASE_MODEL_RE = re.compile(
    r"(?im)^\s*base_model:\s*(?:\n\s*-\s*)?([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)")

# #351: a repo id is exactly ``owner/name``. Both this and the card-supplied
# base_model are interpolated into upstream URLs, so validate the shape before use.
# The charset alone is not enough — ``.`` and ``..`` both match ``[A-Za-z0-9._-]+``,
# so a value like ``../..`` would pass the regex and then normalise away a URL
# segment. Reject dot segments explicitly.
_REPO_ID_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def valid_repo_id(repo_id: Optional[str]) -> bool:
    """True iff ``repo_id`` is a well-formed ``owner/name`` with no dot segments."""
    if not repo_id or not _REPO_ID_RE.match(repo_id):
        return False
    return all(seg not in (".", "..") for seg in repo_id.split("/"))


def base_models(readme: str, info: Optional[dict]) -> list[str]:
    """#3930: the base model(s) whose config.json may describe a GGUF repo —
    the card frontmatter first, then `cardData.base_model` from the HF API
    (a string or a list). Validated like any repo id (#351); at most three."""
    out: list[str] = []
    first = base_model_from_readme(readme)
    if first:
        out.append(first)
    card = info.get("cardData") if isinstance(info, dict) else None
    listed = card.get("base_model") if isinstance(card, dict) else None
    for b in ([listed] if isinstance(listed, str) else listed if isinstance(listed, list) else []):
        if isinstance(b, str) and valid_repo_id(b) and b not in out:
            out.append(b)
    return out[:3]


#: #3930: the GGUF prefix one range request reads — the converter writes the
#: architecture keys before the tokenizer, well inside the first MiB.
_GGUF_HEAD_BYTES = 1 << 20
_FIRST_SHARD_RE = re.compile(r"(?i)-0*1-of-\d{5}\.gguf$")


def gguf_header_file(files: list) -> Optional[str]:
    """The weight whose header describes the repo: a main-weight GGUF (no
    projector / imatrix / MTP head), the first shard of a split one, the
    smallest of those. None when the repo has none."""
    best = None
    for f in files or []:
        if not isinstance(f, dict):
            continue
        path = f.get("path")
        if (not isinstance(path, str) or not path.lower().endswith(".gguf")
                or is_auxiliary_gguf(path)
                or any(seg in ("", ".", "..") for seg in path.split("/"))):
            continue
        if _PART_RE.search(path) and not _FIRST_SHARD_RE.search(path):
            continue
        size = f.get("size")
        size = size if isinstance(size, int) and not isinstance(size, bool) else 1 << 62
        if best is None or size < best[0]:
            best = (size, path)
    return best[1] if best else None


def _arch_from_gguf_header(client, repo_id: str, files: list, deadline) -> tuple:
    """One bounded range read of a weight's GGUF header -> ``(arch,
    complete)``; ``(None, False)`` when there is none. `complete` = the
    header was read past its architecture keys (an incomplete one gives an
    "unknown" full-attention arch, gguf_meta.arch_from_gguf). Best-effort
    like every other enrichment: any failure, or the lookup's deadline
    passing mid-read, is no arch."""
    from urllib.parse import quote

    from app.gguf_meta import arch_from_gguf, read_gguf_header

    path = gguf_header_file(files if isinstance(files, list) else [])
    t = deadline.timeout(_ENRICH_TIMEOUT)
    if path is None or t is None:
        return None, False
    url = f"{_HF_HOST}/{repo_id}/resolve/main/{quote(path, safe='/')}"
    try:
        buf = bytearray()
        with client.stream("GET", url, timeout=t,
                           headers={"Range": f"bytes=0-{_GGUF_HEAD_BYTES - 1}"}) as r:
            if r.status_code not in (200, 206):
                return None, False
            # a server that ignores the range sends the whole weight: stop
            # reading at the prefix either way — and at the lookup's deadline
            # (a slow trickle must not hold the request past its budget)
            for chunk in r.iter_bytes():
                if deadline.expired():
                    logger.info("GGUF header of %s: lookup budget spent mid-read", repo_id)
                    return None, False
                buf += chunk
                if len(buf) >= _GGUF_HEAD_BYTES:
                    break
        meta, complete = read_gguf_header(bytes(buf[:_GGUF_HEAD_BYTES]))
        return arch_from_gguf(meta, complete=complete), complete
    except Exception as e:  # noqa: BLE001 — optional enrichment, never fatal
        logger.info("GGUF header of %s not read (%s)", repo_id, e)
        return None, False


#: #3936: how much of a weight's head is read for its tensor infos (they
#: follow the tokenizer: ~11 MB for Qwen4), and how long that may take
_TABLE_HEAD_MAX = 48 << 20
_TABLE_BUDGET_S = 15.0
#: CPU seconds the header parse of ONE weight file may take, over all its
#: attempts. Measured: a Qwen4-shaped header (11 MiB, 262k-token tokenizer)
#: parses in 0.24 s; a crafted 46 MiB one of six million empty strings in
#: 2.4 s. A file past the bound is no size (never a guess).
_TABLE_PARSE_CPU_S = 1.0
_SHARD_RE = re.compile(r"-0*1-of-(\d{5})\.gguf$", re.I)


def resident_table_bytes(repo_id: str, files: list, *,
                         budget_s: float = _TABLE_BUDGET_S) -> Optional[int]:
    """#3936: bytes of the per-layer token table across every GGUF weight of
    ``files`` (a split weight named by its first shard: every shard), read
    from each file's own header before anything is downloaded. One bounded
    range read per file, up to its tensor infos. None when any file cannot be
    read in full (offline, budget spent, cut, malformed, an unknown type):
    no size is ever guessed."""
    from urllib.parse import quote

    from app.gguf_meta import table_bytes_from_header

    if not valid_repo_id(repo_id) or not hf_allowed():
        return None
    weights: list = []
    for f in files or []:
        f = str(f)
        if not f.lower().endswith(".gguf") or "mmproj" in f.rsplit("/", 1)[-1].lower():
            continue
        m = _SHARD_RE.search(f)
        shards = ([f[:m.start()] + f"-{i:05d}-of-{m.group(1)}.gguf"
                   for i in range(1, int(m.group(1)) + 1)] if m else [f])
        weights += [s for s in shards if s not in weights]
    if not weights:
        return None
    deadline = _Deadline(budget_s)
    total = 0
    try:
        with _client() as c:
            for path in weights:
                t = deadline.timeout(budget_s)
                if t is None:
                    return None
                url = f"{_HF_HOST}/{repo_id}/resolve/main/{quote(path, safe='/')}"
                got = None
                buf = bytearray()
                cpu_until = time.thread_time() + _TABLE_PARSE_CPU_S
                with c.stream("GET", url, timeout=t,
                              headers={"Range": f"bytes=0-{_TABLE_HEAD_MAX - 1}"}) as r:
                    if r.status_code not in (200, 206):
                        return None
                    step = 1 << 20
                    for chunk in r.iter_bytes():
                        if deadline.expired():
                            return None
                        buf += chunk
                        if len(buf) >= step or len(buf) >= _TABLE_HEAD_MAX:
                            got = table_bytes_from_header(bytes(buf[:_TABLE_HEAD_MAX]),
                                                          cpu_until=cpu_until)
                            if time.thread_time() > cpu_until:
                                logger.info("per-layer table of %s/%s: parse bound spent",
                                            repo_id, path)
                                return None
                            if got is not None or len(buf) >= _TABLE_HEAD_MAX:
                                break
                            step *= 2
                if got is None:
                    got = table_bytes_from_header(bytes(buf[:_TABLE_HEAD_MAX]),
                                                  cpu_until=cpu_until)
                if got is None:
                    logger.info("per-layer table of %s/%s not sized from its header", repo_id, path)
                    return None
                total += got
    except Exception as e:  # noqa: BLE001 - optional, never fatal
        logger.info("per-layer table of %s not sized (%s)", repo_id, e)
        return None
    return total


def base_model_from_readme(readme: str) -> Optional[str]:
    m = _BASE_MODEL_RE.search(readme or "")
    if not m:
        return None
    # the card is third-party content — never let it steer a URL (#351)
    return m.group(1) if valid_repo_id(m.group(1)) else None


_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _prose_only(readme: str) -> str:
    """#3630: the card with every fenced code block blanked out, line for line
    (so line numbers still point into the README as served). Prose is read
    first; a value that only the card's example code states (`TEMP = 0.1` in
    its client snippet) still counts — it is the card's own usage — but is
    marked as coming from code."""
    out, fence = [], None
    for line in (readme or "").split("\n"):
        m = _FENCE_RE.match(line)
        if fence is None and m:
            fence = m.group(1)
            out.append("")
        elif fence is not None:
            if m and m.group(1) == fence:
                fence = None
            out.append("")
        else:
            out.append(line)
    return "\n".join(out)


def recommended_params_with_evidence(readme: str) -> tuple[dict, dict]:
    """Best-effort scrape of a model card's recommended sampling settings, so the
    editor can pre-fill fields tagged 'from the model card'. Only clear
    ``<term> = <number>`` / ``<term>: <number>`` / ``<term> of <number>`` forms
    within a short window are taken — conservative, never guesses.

    #3630: a term matches as a whole word only (`temp` in `template` is not
    one), the card's prose wins over its example code, and every value comes
    with where it was found — ``{"file": "README.md", "line": n, "text": <that
    line>, "in_code": bool}`` — so the console can show the CARD badge's source
    instead of asking to be believed."""
    out: dict = {}
    evidence: dict = {}
    if not readme:
        return out, evidence
    lines = readme.split("\n")
    passes = ((_prose_only(readme).lower(), False), (readme.lower(), True))
    for alias, canon in _REC_PARAMS.items():
        for low, in_code in passes:
            if canon in out:
                break
            for m in re.finditer(r"(?<![a-z0-9_-])" + re.escape(alias)
                                 + r"(?![a-z0-9_])[^\n]{0,24}?(?:[=:]|\bof\b)\s*([0-9]+(?:\.[0-9]+)?)", low):
                try:
                    val = float(m.group(1))
                except ValueError:
                    continue
                # sanity clamp: reject obviously-not-a-param captures
                if canon in ("top_k",) and not (0 <= val <= 500):
                    continue
                if canon not in ("top_k",) and not (0 <= val <= 10):
                    continue
                out[canon] = int(val) if canon == "top_k" else val
                n = low.count("\n", 0, m.start())
                evidence[canon] = {"file": "README.md", "line": n + 1,
                                   "text": lines[n].strip()[:200], "in_code": in_code}
                break
    return out, evidence


def parse_recommended_params(readme: str) -> dict:
    """The recommended sampling settings alone (see `recommended_params_with_evidence`)."""
    return recommended_params_with_evidence(readme)[0]


def network_mode() -> str:
    return (os.environ.get("RAZZFAZZ_NETWORK_MODE") or "online").strip().lower()


def hf_allowed() -> bool:
    """HF is reachable in online/proxied, refused in offline (mirrors hf_pull)."""
    return network_mode() != "offline"


def _stem(fname: str) -> str:
    """Basename without `.gguf` and without a `-NNNNN-of-MMMMM` shard suffix."""
    base = (fname or "").rsplit("/", 1)[-1]
    return re.sub(r"(?i)\.gguf$", "", _PART_RE.sub(".gguf", base))


def quant_of(fname: str) -> str:
    """The quantisation named by a GGUF file, variant included (#3628):
    `UD-Q3_K_XL`, `MXFP4_MOE`, `Q8_0`. "other" when the name carries none."""
    found = _QUANT_LABEL_RE.findall(_stem(fname))
    if found:
        return found[-1].upper().replace("UD_", "UD-")
    m = _QUANT_RE.search((fname or "").rsplit("/", 1)[-1])
    return m.group(1).upper() if m else "other"


def is_auxiliary_gguf(fname: str) -> bool:
    """True for a GGUF that is NOT a model weight (#3402), matched on the
    basename. Never a quantisation to offer or pick:

    * a vision projector — `mmproj` anywhere (#3268);
    * an MTP head — the `mtp-` prefix (`_MTP_HEAD_RE`);
    * an importance matrix — `imatrix` in a name that carries NO quant label
      (`imatrix_unsloth.gguf`). A weight that only mentions how it was made
      (`…-imatrix-Q4_K_M.gguf`) still has its label and stays a weight.
    """
    base = (fname or "").rsplit("/", 1)[-1]
    low = base.lower()
    if "mmproj" in low or _MTP_HEAD_RE.search(base):
        return True
    return "imatrix" in low and quant_of(base) == "other"


#: #3628: why a GGUF is not offered as the weights — shown greyed in the console
#: instead of disappearing without a word.
_AUX_KINDS = (
    ("vision projector", "loaded next to the weights automatically when the model takes images"),
    ("MTP head", "a speculative-decoding head for the weights, not a model of its own"),
    ("importance matrix", "input for making quants, not a model"),
)


def auxiliary_kind(fname: str) -> Optional[tuple[str, str]]:
    """(kind, reason) for an auxiliary GGUF (see `is_auxiliary_gguf`), else None."""
    if not is_auxiliary_gguf(fname):
        return None
    base = (fname or "").rsplit("/", 1)[-1]
    if "mmproj" in base.lower():
        return _AUX_KINDS[0]
    if _MTP_HEAD_RE.search(base):
        return _AUX_KINDS[1]
    return _AUX_KINDS[2]


def auxiliary_ggufs(files: list) -> list[dict]:
    """The repo's GGUF files that `build_quants` leaves out on purpose (#3268,
    #3402), each with what it is and why it is not a weight to pick (#3628)."""
    out = []
    for f in files or []:
        name = (f.get("path") or f.get("rfilename") or "") if isinstance(f, dict) else ""
        if not name.lower().endswith(".gguf"):
            continue
        kind = auxiliary_kind(name)
        if kind is None:
            continue
        size = int(f.get("size") or (f.get("lfs") or {}).get("size") or 0)
        out.append({"file": name, "kind": kind[0], "reason": kind[1],
                    "size_gb": round(size / 1e9, 2) if size else 0.0})
    out.sort(key=lambda a: (a["kind"], a["file"]))
    return out


def part_group(fname: str) -> Optional[str]:
    """The group key shared by a multi-part quant's shards (filename with the
    ``-NNNNN-of-MMMMM`` suffix stripped), or None for a single-file quant."""
    return _PART_RE.sub(".gguf", fname) if _PART_RE.search(fname or "") else None


def build_quants(files: list, workers: list[dict]) -> list[dict]:
    """Group a repo's GGUF weight files into quants (single-file or multi-part
    shard sets; auxiliary GGUFs excluded — vision projectors #3268, importance
    matrices and MTP heads #3402), sum shard sizes, and compute a per-worker fits flag (total weight <
    budget × safety). Sorted smallest-first; unknown-size last."""
    groups: dict[str, dict] = {}
    for f in files or []:
        name = (f.get("path") or f.get("rfilename") or "") if isinstance(f, dict) else ""
        if not name.lower().endswith(".gguf"):
            continue
        # #3268: the vision projector (`mmproj-…-F16.gguf`, ~0.9 GB) is a sidecar
        # resolved by model_manifest.mmproj_for, never a quant of the weights.
        # Listed as one, it showed up as the smallest "F16"/"BF16" and fit everywhere.
        # #3402: the same for `imatrix_unsloth.gguf` (listed as "other", 0.01 GB,
        # the console's default) and an MTP head (listed as a second "Q4_0").
        # Both this list and `_resolve_quantisation` draw from here.
        if is_auxiliary_gguf(name):
            continue
        size = 0
        if isinstance(f, dict):
            size = int(f.get("size") or (f.get("lfs") or {}).get("size") or 0)
        key = part_group(name) or name
        g = groups.setdefault(key, {"label": quant_of(name), "files": [], "bytes": 0, "parts": 0})
        g["files"].append(name)
        g["bytes"] += size
        g["parts"] += 1
    # #3628: one label, one row. Two groups that name the same quant (two models
    # in one repo, or one quant in two folders) are told apart by their file stem,
    # and by the full group path when even the stems agree.
    seen: dict[str, int] = {}
    for g in groups.values():
        seen[g["label"]] = seen.get(g["label"], 0) + 1
    for key, g in groups.items():
        if seen[g["label"]] > 1:
            g["label"] = _stem(key)
    stems: dict[str, int] = {}
    for g in groups.values():
        stems[g["label"]] = stems.get(g["label"], 0) + 1
    for key, g in groups.items():
        if stems[g["label"]] > 1:
            g["label"] = re.sub(r"(?i)\.gguf$", "", key)
    quants = []
    for g in groups.values():
        size_gb = round(g["bytes"] / 1e9, 2) if g["bytes"] else 0.0
        fits = [{"worker": w["name"], "mem_gb": w["mem_gb"], "source": w.get("source"),
                 "ok": bool(size_gb) and bool(w["mem_gb"]) and size_gb <= w["mem_gb"] * _FIT_SAFETY}
                for w in workers]
        quants.append({"label": g["label"], "files": sorted(g["files"]),
                       "size_gb": size_gb, "parts": g["parts"], "fits": fits})
    quants.sort(key=lambda q: (q["size_gb"] == 0, q["size_gb"]))
    return quants


def worker_budgets(session) -> list[dict]:
    """[{name, mem_gb, source}] for ready workers — the memory a model may use:
    VRAM (rocm/nvidia-smi, reported by the node) when known, else host RAM. On
    unified-memory boxes (Strix Halo) host /proc/meminfo under-reports because
    the BIOS pins VRAM out of system RAM, so VRAM is the honest ceiling."""
    from app.models import Worker

    out = []
    for w in (session.query(Worker).filter(Worker.status == "ready")
              .order_by(Worker.name).all()):
        labels = w.labels or {}
        vram = labels.get("vram_total_gb")
        ram = labels.get("mem_total_gb")
        # #2141: a CPU worker's budget is host RAM; a VRAM label it still reports
        # (older agent, host iGPU) is not its budget. Same rule as
        # inventory._capacity_source, so the fits-check and the gate agree.
        from app.api.inventory import _hardware_family
        if _hardware_family(labels.get("hardware")) == "cpu":
            vram = None
        budget, source = None, None
        for val, src in ((vram, "vram"), (ram, "ram")):
            if val:
                try:
                    budget, source = round(float(val), 1), src
                    break
                except (TypeError, ValueError):
                    continue
        if budget:
            out.append({"name": w.name, "mem_gb": budget, "source": source})
    return out


def _client():
    """The HuggingFace HTTP client. Module level since #1573 — `fetch_repo_facts`
    is callable outside a request, so its client has to be too.

    trust_env=True → inherits HTTPS_PROXY in proxied mode (mirrors hf_pull).
    """
    import httpx

    return httpx.Client(timeout=_HTTP_TIMEOUT, trust_env=True, follow_redirects=True,
                        headers={"user-agent": "razzfazz-llm-manager/hf-browser"})


def fetch_repo_facts(repo_id: str, *, budget_s: float = _LOOKUP_BUDGET) -> dict:
    """The HuggingFace half of a repo lookup, callable without a request (#1573).

    Returns ``{files, arch, readme, info, partial}`` — the repo's file tree WITH
    SIZES, the architecture from `config.json`, the model card, the repo info,
    and whether the enrichment budget ran out.

    Why it is a function and not the body of a route: `est_gb` is what makes the
    #227 admission gate work at all (`if not est_gb … return True`), and it is
    computed from a quant's SIZE. Those sizes already come down this wire — the
    console asks for them, uses them, and the deploy path never sees them. A
    deploy that names only a repo therefore had nothing to base a footprint on,
    which is why the door refuses it (#1529 review). One function, two callers,
    no second copy of the query: a console and a deploy path that disagree about
    what a repo contains is worse than either being wrong alone.

    `budget_s` is the whole-lookup ceiling. The console route keeps the full
    one; a caller for whom the answer is OPTIONAL should pass a small one, so
    that a courtesy lookup can never hold a request open for half a minute
    (#1648 — the deploy path derives an estimate this way, and an estimate is
    not worth blocking a deploy for).

    Raises HTTPException the same way the route did — 422 for a malformed id,
    503 offline, 404 unknown repo, 502 for an upstream failure. Offline is a
    REFUSAL, not an empty result: an estimate of nothing is exactly how the gate
    went inert in the first place.
    """
    import httpx

    if not valid_repo_id(repo_id):
        raise HTTPException(422, "repo_id must be 'owner/name'")
    if not hf_allowed():
        raise HTTPException(503, "HuggingFace lookup needs network access — this box "
                                 "is in offline mode")

    info: dict = {}
    readme = ""
    arch = None
    deadline = _Deadline(budget_s)
    try:
        with _client() as c:
            tree = c.get(f"{_HF_API}/models/{repo_id}/tree/main",
                         params={"recursive": "true"})
            if tree.status_code == 404:
                raise HTTPException(404, f"HuggingFace repo not found: {repo_id}")
            tree.raise_for_status()
            files = tree.json()

            def _enrich(url):
                """One optional call, or None when the budget is spent."""
                t = deadline.timeout(_ENRICH_TIMEOUT)
                if t is None:
                    return None
                return c.get(url, timeout=t)

            try:
                ir = _enrich(f"{_HF_API}/models/{repo_id}")
                if ir is not None and ir.status_code == 200:
                    info = ir.json() or {}
            except httpx.HTTPError:
                pass
            try:
                rr = _enrich(f"{_HF_HOST}/{repo_id}/raw/main/README.md")
                if rr is not None and rr.status_code == 200:
                    readme = (rr.text or "")[:_README_MAX]
            except httpx.HTTPError:
                pass
            try:
                cr = _enrich(f"{_HF_HOST}/{repo_id}/raw/main/config.json")
                if cr is not None and cr.status_code == 200:
                    arch = arch_from_config(cr.json())
            except (httpx.HTTPError, ValueError):
                pass
            # #3930 review: a GGUF repo without its own config.json is
            # described best by its weight's header — it states what
            # llama.cpp allocates for THIS file (a pre-MLA DeepSeek GGUF is
            # not cached like the base model's current conversion).
            header, header_complete = (None, False)
            if arch is None:
                header, header_complete = _arch_from_gguf_header(c, repo_id, files, deadline)
                if header_complete:
                    arch = header
            # GGUF/MLX repos usually lack config.json — fall back to the
            # base_model's config (named in the card frontmatter, or #3930 in
            # the card data the HF API returns).
            if arch is None:
                for base in base_models(readme, info):
                    if base.lower() == repo_id.lower():
                        continue
                    try:
                        br = _enrich(f"{_HF_HOST}/{base}/raw/main/config.json")
                        if br is not None and br.status_code == 200:
                            arch = arch_from_config(
                                br.json(), source=f"base model config.json ({base})")
                    except (httpx.HTTPError, ValueError):
                        pass
                    if arch is not None:
                        break
            # #3930: no readable config at all (none in the repo, no base
            # named, or a gated base) — a header cut inside its architecture
            # keys: full attention, layout "unknown".
            if arch is None:
                arch = header
            if deadline.expired():
                logger.info("hf repo lookup for %s hit the %.0fs budget — "
                            "returning a partial result (#352)", repo_id, budget_s)
    except HTTPException:
        raise
    except httpx.HTTPError as e:
        raise HTTPException(502, f"HuggingFace lookup failed: {e}")

    return {"files": files if isinstance(files, list) else [],
            "arch": arch, "readme": readme, "info": info,
            "partial": deadline.expired()}


def register_hf_api(app) -> None:
    # #314: the HuggingFace model browser feeds the Deploy form → ADMIN tier.
    router = APIRouter(dependencies=[Depends(require_role(Role.ADMIN))])

    @router.get("/api/hf/search")
    def hf_search(
        q: str = Query("", max_length=200),   # empty = browse all (by sort/filters)
        limit: int = Query(30, ge=1, le=60),
        sort: str = Query("downloads"),   # trending | downloads | likes | updated
        format: str = Query("gguf"),      # gguf | safetensors | mlx  (→ worker type)
        task: Optional[str] = Query(None),  # chat | embed | rerank | vision
    ):
        if not hf_allowed():
            raise HTTPException(503, "HuggingFace search needs network access — this "
                                     "box is in offline mode (use the central registry "
                                     "mirror for offline model distribution)")
        import httpx

        # HF Hub params (a list → repeated keys where needed). sort is one of
        # HF's server-side sorts so "trending" / "most downloads" etc. are real.
        # An empty query omits `search` → HF returns the top models for the
        # chosen sort + filters, so an empty box browses instead of showing empty.
        params: list = [("limit", str(limit)), ("direction", "-1"),
                        ("sort", _HF_SORT.get(sort, "downloads"))]
        if q.strip():
            params.append(("search", q.strip()))
        # format → the marker that a WORKER TYPE can serve: GGUF (llama.cpp),
        # safetensors (vLLM), mlx (Mac gateway). So you can't pick a format
        # nothing in the fleet can run.
        params += _HF_FORMAT.get((format or "gguf").lower(), [("filter", "gguf")])
        if task and task in _HF_TASK:
            params.append(("pipeline_tag", _HF_TASK[task]))
        try:
            with _client() as c:
                r = c.get(f"{_HF_API}/models", params=params)
                r.raise_for_status()
                rows = r.json()
        except httpx.HTTPError as e:
            raise HTTPException(502, f"HuggingFace search failed: {e}")
        results = []
        for m in rows or []:
            rid = m.get("id") or m.get("modelId")
            if rid:
                results.append({"id": rid, "downloads": m.get("downloads"),
                                "likes": m.get("likes"), "last_modified": m.get("lastModified"),
                                "gated": bool(m.get("gated")), "pipeline_tag": m.get("pipeline_tag"),
                                "library": m.get("library_name"),
                                "trending_score": m.get("trendingScore")})
        return {"query": q, "sort": sort, "format": (format or "gguf").lower(),
                "task": task, "results": results}

    @router.get("/api/hf/repo/{repo_id:path}")
    def hf_repo(repo_id: str):
        # #1573: the lookup itself lives in `fetch_repo_facts` so the deploy path
        # can ask the same question. This route only shapes the answer for the
        # console — validation, offline refusal and the enrichment budget all
        # happen in there, once.
        facts = fetch_repo_facts(repo_id)
        files = facts["files"]
        info = facts["info"]
        readme = facts["readme"]
        arch = facts["arch"]

        with session_scope() as s:
            workers = worker_budgets(s)
        quants = build_quants(files if isinstance(files, list) else [], workers)
        rec_params, rec_evidence = recommended_params_with_evidence(readme)
        out = {"repo_id": repo_id, "downloads": info.get("downloads"),
               "likes": info.get("likes"), "gguf": bool(quants), "quants": quants,
               # #3628: what is left out of `quants` on purpose, and why
               "auxiliary": auxiliary_ggufs(files if isinstance(files, list) else []),
               "workers": workers, "readme_md": readme, "arch": arch,
               "recommended_params": rec_params,
               # #3630: where each recommended value was found in the card
               "recommended_evidence": rec_evidence,
               # #352 say so when the enrichment budget ran out. A missing `arch`
               # otherwise looks like "this repo has no config.json" — which is a
               # normal, permanent state for GGUF repos — rather than "we ran out
               # of time and did not look". The console can offer a retry for one
               # and should not for the other.
               "partial": facts["partial"],
               # #3299: the licence as the repo states it (or "not stated" /
               # "unknown"), and the model-card link, shown before a deploy.
               "license": license_facts(info, files, repo_id)}
        if not quants:
            out["note"] = ("No GGUF files in this repo — the manager serves GGUF weights "
                           "(llama.cpp). Pick a *-GGUF repo.")
        return out

    app.include_router(router)
