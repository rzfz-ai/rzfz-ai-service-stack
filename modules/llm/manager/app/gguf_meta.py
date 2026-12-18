# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""#3930 — the attention layout of a GGUF-only repo, from its own header.

A GGUF repo often carries no config.json, its card may name no base model,
and the base may be gated. The weight's GGUF header still states what
llama.cpp will allocate: `<arch>.block_count`, `<arch>.attention.head_count_kv`
(a scalar, or a per-layer array with 0 on recurrent layers),
`<arch>.full_attention_interval`, `<arch>.attention.sliding_window` (+
`sliding_window_pattern`), and the MLA `<arch>.attention.kv_lora_rank`. The
converter writes those before the tokenizer, so the first MiB of the file
(one range request) holds them.

`read_gguf_metadata` parses a prefix of a GGUF file: the bytes are
third-party content, so every length is checked against what is left in
the buffer BEFORE anything is read, big arrays are skipped (never
allocated), and a cut or malformed header ends the parse with the keys read
so far. It never raises.
"""
from __future__ import annotations

import struct
import time
from typing import Optional

#: GGUF value types -> struct format of the scalar.
_SCALAR = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?",
           10: "<Q", 11: "<q", 12: "<d"}
_STRING, _ARRAY = 8, 9
MAX_KV = 100_000
#: strings longer than this are skipped (a licence text, a chat template)
MAX_KEPT_STR = 4096
#: arrays longer than this are skipped (the tokenizer); per-layer arrays are
#: one entry per layer
MAX_KEPT_ARRAY = 4096


class _Cut(Exception):
    """The buffer ends (or lies) here: stop with what was read."""


class _Buf:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise _Cut
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def skip(self, n: int) -> None:
        if n < 0 or self.pos + n > len(self.data):
            raise _Cut
        self.pos += n

    def scalar(self, t: int):
        fmt = _SCALAR[t]
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def u64(self) -> int:
        return struct.unpack("<Q", self.take(8))[0]

    def string(self, keep: bool):
        n = self.u64()
        if not keep or n > MAX_KEPT_STR:
            self.skip(n)
            return None
        return self.take(n).decode("utf-8", "replace")


class _Spent(_Cut):
    """The parse's CPU budget is spent: stop, no result."""


class _BudgetBuf(_Buf):
    """A `_Buf` that stops once the thread's CPU time passes ``cpu_until``
    (checked every 4096 reads: a header built of millions of empty strings
    costs parse time, not bytes)."""

    def __init__(self, data: bytes, cpu_until: float):
        super().__init__(data)
        self.cpu_until, self.ops = cpu_until, 0

    def _tick(self) -> None:
        self.ops += 1
        if not self.ops & 0xFFF and time.thread_time() > self.cpu_until:
            raise _Spent

    def take(self, n: int) -> bytes:
        self._tick()
        return super().take(n)

    def skip(self, n: int) -> None:
        self._tick()
        super().skip(n)


def _value(b: _Buf, t: int, depth: int = 0):
    """The value (None when skipped); raises _Cut when it cannot be read."""
    if t in _SCALAR:
        return b.scalar(t)
    if t == _STRING:
        return b.string(keep=True)
    if t != _ARRAY or depth > 2:
        raise _Cut
    et, n = b.u32(), b.u64()
    if et in _SCALAR:
        width = struct.calcsize(_SCALAR[et])
        if n > MAX_KEPT_ARRAY:
            b.skip(n * width)          # checked against the buffer, never allocated
            return None
        return [b.scalar(et) for _ in range(n)]
    if et == _STRING:
        if n > MAX_KEPT_ARRAY:
            for _ in range(n):
                b.string(keep=False)
            return None
        return [b.string(keep=True) for _ in range(n)]
    if et == _ARRAY and n <= MAX_KEPT_ARRAY:
        return [_value(b, _ARRAY, depth + 1) for _ in range(n)]
    raise _Cut


def read_gguf_metadata(data: bytes) -> dict:
    """The metadata key/values in a GGUF prefix (v2/v3), as far as they go."""
    return read_gguf_header(data)[0]


def read_gguf_header(data: bytes) -> tuple[dict, bool]:
    """``(metadata, complete)``. `complete` = every key/value was read, or the
    parse reached the tokenizer keys, which the converter writes AFTER the
    architecture block — so every architecture key the file has was read. A
    prefix cut before that may lack a key whose absence would shrink the
    estimate (`key_length`: the hidden/heads fallback halves Qwen3-30B-A3B's
    head width)."""
    out: dict = {}
    complete = False
    b = _Buf(data or b"")
    try:
        if b.take(4) != b"GGUF":
            return {}, False
        version = b.u32()
        if version < 2:
            return {}, False
        b.u64()                        # tensor count
        n_kv = b.u64()
        if n_kv > MAX_KV:
            return {}, False
        for _ in range(n_kv):
            key = b.string(keep=True)
            if isinstance(key, str) and key.startswith("tokenizer."):
                complete = True
            t = b.u32()
            val = _value(b, t)
            if key is not None and val is not None:
                out[key] = val
        complete = True
    except (_Cut, struct.error, KeyError):
        pass
    return out, complete


#: #3930 review: the GGUF architectures llama.cpp builds a sliding-window
#: (iSWA) cache for. A header of any other architecture that carries window
#: keys is charged full attention on every layer.
SWA_ARCHS = frozenset({
    "gemma2", "gemma3", "gemma3n", "gemma4", "gemma-embedding", "gemma-embedding2",
    "cohere2", "cohere2moe", "exaone4", "exaone-moe", "gpt-oss", "llama4", "olmo2",
    "mimo2", "afmoe", "smallthinker", "plamo3", "step35", "inkling2", "inkling2_loop",
    "laguna", "granite_swa"})


def _int(v) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def arch_from_gguf(meta: dict, *, complete: bool = True) -> Optional[dict]:
    """The KV-estimate dims (`hf.arch_from_config` shape) from GGUF metadata,
    or None when the essentials are missing. The keys are translated to
    their config.json names and read by the same layout code, so a header
    gets exactly the config rules: garbage falls back to full attention.

    #3930 review: the header states what llama.cpp caches, so it is read as
    llama.cpp reads it — K = `key_length`, V = `value_length`, K only when
    the header carries BOTH MLA lengths (`llama_hparams::is_mla`; a
    `kv_lora_rank` alone, as in a pre-MLA DeepSeek-V2 file, is not MLA),
    window caches only for the architectures in `SWA_ARCHS`, the indexer's
    K-only cache from `attention.indexer.key_length`. A header that was not
    read past its architecture keys (`complete` False) is charged full
    attention on every layer, layout "unknown"."""
    from app.api.hf import arch_from_config

    a = meta.get("general.architecture") if isinstance(meta, dict) else None
    if not isinstance(a, str) or not a:
        return None

    def g(key):
        return meta.get(f"{a}.{key}")

    layers = _int(g("block_count"))
    heads = g("attention.head_count")
    if isinstance(heads, list):          # per-layer head counts
        heads = max((h for h in heads if _int(h)), default=None)
    cfg: dict = {"model_type": f"gguf:{a}", "num_hidden_layers": layers,
                 "num_attention_heads": _int(heads), "hidden_size": _int(g("embedding_length"))}
    k_len, v_len = _int(g("attention.key_length")), _int(g("attention.value_length"))
    if not v_len and cfg["hidden_size"] and cfg["num_attention_heads"]:
        # llama.cpp's default for a header without value_length
        v_len = cfg["hidden_size"] // cfg["num_attention_heads"] or None
    if k_len:
        cfg["head_dim"] = k_len
    elif not complete:
        # cut before key_length: the hidden/heads fallback may be half the
        # real width (Qwen3-30B-A3B) — no estimate rather than a low one
        return None
    mla = (g("attention.key_length_mla") is not None
           and g("attention.value_length_mla") is not None)
    indexer = _int(g("attention.indexer.key_length"))
    if indexer:
        indexer *= _indexer_row(a, g, complete)
    engine = {"gguf": True, "mla": complete and mla, "swa": complete and a in SWA_ARCHS,
              "v_head_dim": v_len, "indexer": indexer, "force_unknown": not complete,
              # #3936: the per-layer token table — `<arch>.ple.layers`, or
              # the architecture that always carries one
              "table": g("ple.layers") is not None or a in TABLE_ARCHS}
    kv = g("attention.head_count_kv")
    pattern = g("attention.sliding_window_pattern")
    types = None
    if isinstance(kv, list):
        # per layer; 0 = a recurrent layer with no KV cache
        nonzero = [x for x in kv if _int(x)]
        cfg["num_key_value_heads"] = max(nonzero) if nonzero else None
        types = ["full_attention" if _int(x) else "linear_attention" for x in kv]
    else:
        cfg["num_key_value_heads"] = _int(kv)
    if isinstance(pattern, list):
        # per layer; true = a sliding-window layer
        base = types if types is not None and len(types) == len(pattern) else ["full_attention"] * len(pattern)
        types = ["sliding_attention" if p is True and t == "full_attention" else t
                 for t, p in zip(base, pattern)]
    elif pattern is not None:
        cfg["sliding_window_pattern"] = pattern
    if types is not None:
        cfg["layer_types"] = types
    for key, name in (("full_attention_interval", "full_attention_interval"),
                      ("attention.sliding_window", "sliding_window")):
        if g(key) is not None:
            cfg[name] = g(key)
    if not complete:
        # nothing that could shrink the charge is taken from a cut header
        for name in ("layer_types", "sliding_window_pattern", "full_attention_interval",
                     "sliding_window"):
            cfg.pop(name, None)
    return arch_from_config(cfg, source="gguf header", engine=engine)


#: #3936: the per-layer token table's tensors (llama.cpp LLM_TENSOR_PER_LAYER_TOKEN_EMBD)
TABLE_TENSOR_PREFIX = "per_layer_token_embd."
#: ggml type -> (elements per block, bytes per block): ggml.c type_traits,
#: the node agent's header check uses the same table
_GGML_BLOCKS = {
    0: (1, 4), 1: (1, 2), 2: (32, 18), 3: (32, 20), 6: (32, 22), 7: (32, 24),
    8: (32, 34), 9: (32, 36), 10: (256, 84), 11: (256, 110), 12: (256, 144),
    13: (256, 176), 14: (256, 210), 15: (256, 292), 16: (256, 66), 17: (256, 74),
    18: (256, 98), 19: (256, 50), 20: (32, 18), 21: (256, 110), 22: (256, 82),
    23: (256, 136), 24: (1, 1), 25: (1, 2), 26: (1, 4), 27: (1, 8), 28: (1, 8),
    29: (256, 56), 30: (1, 2), 34: (256, 54), 35: (256, 66), 39: (32, 17),
}
MAX_TENSORS = 1_000_000
MAX_DIMS = 8


def table_bytes_from_header(data: bytes, *, cpu_until: Optional[float] = None) -> Optional[int]:
    """#3936: bytes of the per-layer token table's tensors this GGUF file
    holds, from its header's tensor infos (type and shape) — 0 when it holds
    none. None when the header is not wholly in ``data`` (the tensor infos
    follow every key/value, the tokenizer's included: ~11 MB for Qwen4), is
    malformed, or a table tensor has a type this table does not know: no
    size is ever guessed. ``cpu_until``: a `time.thread_time()` past which
    the parse stops (None as well)."""
    b = _Buf(data or b"") if cpu_until is None else _BudgetBuf(data or b"", cpu_until)
    try:
        if b.take(4) != b"GGUF" or b.u32() < 2:
            return None
        n_tensors, n_kv = b.u64(), b.u64()
        if n_kv > MAX_KV or n_tensors > MAX_TENSORS:
            return None
        for _ in range(n_kv):
            b.string(keep=False)
            _value(b, b.u32())
        total = 0
        for _ in range(n_tensors):
            name = b.string(keep=True)
            n_dims = b.u32()
            if n_dims > MAX_DIMS:
                return None
            dims = [b.u64() for _ in range(n_dims)]
            ggml_type = b.u32()
            b.u64()                        # offset
            if isinstance(name, str) and name.startswith(TABLE_TENSOR_PREFIX):
                nb = _tensor_bytes(ggml_type, dims)
                if nb is None:
                    return None
                total += nb
        return total
    except (_Cut, struct.error, KeyError):
        return None


def _tensor_bytes(ggml_type: int, dims: list) -> Optional[int]:
    blocks = _GGML_BLOCKS.get(ggml_type)
    if blocks is None or not dims or dims[0] % blocks[0]:
        return None
    n = dims[0] // blocks[0] * blocks[1]
    for d in dims[1:]:
        n *= d
    return n


#: #3936: architectures whose weights carry a per-layer token table
#: (src/models/qwen4exp.cpp); the others say so with `<arch>.ple.layers`
TABLE_ARCHS = frozenset({"qwen4exp"})

#: the widest indexer row llama.cpp caches (glm5-next: key | gate | pooled)
_MAX_INDEXER_ROW = 3


def _indexer_row(a: str, g, complete: bool) -> int:
    """How many key-wide rows the indexer caches per token
    (llama_memory_hybrid_idx: `indexer_head_size * (indexer_kpool > 0 ?
    indexer_kpool_row : 1)`). qwen4exp pools when any layer's
    `attention.compress_ratios` is set and caches raw | pooled (2); the
    others pool on `attention.indexer.kpool` with the default row of 3. A
    cut header may have lost the key that says so: the widest row."""
    if a == "qwen4exp":
        ratios = g("attention.compress_ratios")
        ratios = ratios if isinstance(ratios, list) else [ratios]
        row = 2 if any((_int(r) or 0) > 0 for r in ratios) else 1
    else:
        row = _MAX_INDEXER_ROW if (_int(g("attention.indexer.kpool")) or 0) > 0 else 1
    return row if complete else _MAX_INDEXER_ROW
