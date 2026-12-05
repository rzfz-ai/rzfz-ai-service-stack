# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""Mask credentials in engine log text before it leaves the manager (#3733).

Engine logs reach the console through the ``tail_logs`` command, and since
#3733 the LLM-admin tier reads them, not only the box super-admins. What an
engine can print that is a credential:

* a URL with userinfo — the corporate proxy (``HTTPS_PROXY`` is injected into
  every engine when the box runs behind one), a registry or download URL;
* an ``Authorization`` header or a bare ``Bearer …`` echoed by verbose request
  logging;
* its own argv or config dump — ``--api-key``, ``--hf-token``/``-hft``, and
  vLLM-style ``non-default args: {'api_key': [...]}`` / ``Namespace(api_key=…)``;
* environment lines — ``HF_TOKEN=…``, ``*_API_KEY=…``, ``*_PASSWORD=…``;
* a key or token by its shape — ``hf_…``, the manager's own ``rzfz-sk-…``,
  OpenAI-style ``sk-…``, a JWT.

The URL rule is the one ``core/common/razzfazz_common/log_redaction.py``
applies to exported service logs (#2977); the manager image does not ship
``razzfazz_common``, so the rule is restated here.

Diagnostics must survive: ``BOS token = 151643``, ``n_tokens = 4096`` or an
``unknown pre-tokenizer`` line are what an operator reads the log for, so a
bare ``token`` is never treated as a secret name and ``*_token`` values are
masked only when they are long enough to be a credential.

Every pattern is linear (no nested unbounded quantifiers) and the node caps a
``tail_logs`` answer at 20 000 characters.
"""
from __future__ import annotations

import re

MASK = "***"

# scheme://userinfo@ — the razzfazz_common.log_redaction rule (#2977), with
# the scheme length bounded so a long run of letters cannot go quadratic.
_URL_CREDENTIALS = re.compile(r"""([A-Za-z][A-Za-z0-9+.\-]{0,31}://)[^/\s'"<>]+@""")

# `Authorization: Bearer x`, `"authorization": "Basic x"`, `Proxy-Authorization=x`.
_AUTH_HEADER = re.compile(
    r"""(?i)(\b(?:proxy-)?authorization["']?[ \t]*[:=][ \t]*["']?)"""
    r"""(?:(bearer|basic|token|digest)[ \t]+)?[^\s"',;}\]]+""")

# A bare `Bearer <credential>` with no header name in front of it.
_BEARER = re.compile(r"(?i)\b(bearer)[ \t]+[A-Za-z0-9._~+/=\-]{8,}")

# A value: a closed quoted string (spaces and escapes inside), an unclosed
# quote (masked to the end of its run), or a bare run. Every alternative is
# unambiguous, so matching stays linear.
_QUOTED = r""""(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'"""
_VALUE = _QUOTED + r"""|["'][^\s"']*|[^\s"',\]}\)]+"""

# argv: `--api-key X`, `--api-key=X`, `--api-key 'a b'`, `--hf-token X`, `-hft X`.
_SECRET_FLAG = re.compile(
    r"""((?<![\w-])(?:--(?:api-key|hf-token|token|auth-token|access-token|password|secret)|-hft)"""
    r"""(?:=|[ \t]+))(""" + _VALUE + r""")""")

# key=value / key: value / 'key': 'value a b' / 'key': ['v1', 'v2'] whose NAME
# says credential. The name is a whole run of [A-Za-z0-9_.-] (any number of
# `_` segments: `A_B_…_API_KEY`): the look-behind admits one start per run, so
# a long run cannot go quadratic. Groups: 1 name, 2 separator, 3 value.
_SECRET_FIELD = re.compile(
    r"""(?i)(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]+)(["']?[ \t]*[:=][ \t]*)"""
    r"""(\[[^\]\n]*\]?|""" + _VALUE + r""")""")
_ALWAYS_SECRET_NAME = re.compile(r"(?i)(?:^|[_.-])(?:api[_-]?key|apikey|password|passwd|secret|client[_-]secret|credentials?)$")
_TOKEN_NAME = re.compile(r"(?i)[_.-]token$")
_MIN_TOKEN_VALUE = 16
_NOT_A_VALUE = frozenset({"none", "null", "nil", "true", "false", "", "***", "<redacted>"})

# Credentials recognisable by their shape alone. Bare 40-hex (an AWS secret
# key, some legacy tokens) is deliberately NOT here: it is also the shape of a
# git commit SHA and the body of an image digest, both of which an operator
# reads engine logs for. Such a secret is caught only by its field name.
_TOKEN_SHAPES = re.compile(
    r"""\b(?:"""
    r"""hf_[A-Za-z0-9]{30,}"""                       # Hugging Face access token
    r"""|rzfz-sk-[A-Za-z0-9_\-]{8,}"""               # the manager's own API keys
    r"""|sk-[A-Za-z0-9_\-]{20,}"""                   # OpenAI-style keys
    r"""|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"""  # JWT
    r"""|gh[pousr]_[A-Za-z0-9]{30,}"""                # GitHub tokens (ghp_/gho_/…)
    r"""|github_pat_[A-Za-z0-9_]{20,}"""              # GitHub fine-grained PAT
    r"""|(?:AKIA|ASIA)[0-9A-Z]{16}"""                  # AWS access key id
    r"""|xox[abpr]-[A-Za-z0-9\-]{10,}"""              # Slack tokens
    r"""|AIza[0-9A-Za-z_\-]{35}"""                    # Google API key
    r""")""")

# A PEM private key: the body is masked line by line (line count kept). A
# block the node's 20 000-character cut left unterminated is masked to the end.
_PRIVATE_KEY = re.compile(
    r"""(-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----)(.*?)(-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|\Z)""",
    re.DOTALL)


def _masked_value(value: str) -> str:
    """``value`` with its content masked and its brackets/quotes kept."""
    if value.startswith("["):
        return "[" + MASK + ("]" if value.endswith("]") else "")
    if value[:1] in "\"'":
        q = value[0]
        return q + MASK + (q if len(value) > 1 and value.endswith(q) else "")
    return MASK


def _inner(value: str) -> str:
    return value.strip("[]").strip().strip("\"'").strip()


def _field(m: re.Match) -> str:
    name, sep, value = m.group(1), m.group(2), m.group(3)
    inner = _inner(value)
    if inner.lower() in _NOT_A_VALUE or inner.strip("'\" ,").lower() in _NOT_A_VALUE:
        return m.group(0)
    if _ALWAYS_SECRET_NAME.search(name) or (
            _TOKEN_NAME.search(name) and len(inner) >= _MIN_TOKEN_VALUE):
        return name + sep + _masked_value(value)
    return m.group(0)


def _flag(m: re.Match) -> str:
    return m.group(1) + _masked_value(m.group(2))


def _pem(m: re.Match) -> str:
    body = m.group(2)
    lines = body.split("\n")
    masked = "\n".join(MASK if ln.strip() else ln for ln in lines)
    return m.group(1) + masked + m.group(3)


def _auth(m: re.Match) -> str:
    scheme = m.group(2)
    return m.group(1) + (f"{scheme} " if scheme else "") + MASK


def redact_engine_log(text):
    """Return ``text`` with every credential this module knows masked as ``***``.

    Line structure is preserved (no line is dropped or joined). ``None`` and
    non-strings pass through unchanged.
    """
    if not text or not isinstance(text, str):
        return text
    text = _URL_CREDENTIALS.sub(r"\1***@", text)
    text = _AUTH_HEADER.sub(_auth, text)
    text = _BEARER.sub(r"\1 ***", text)
    text = _PRIVATE_KEY.sub(_pem, text)
    text = _SECRET_FLAG.sub(_flag, text)
    text = _SECRET_FIELD.sub(_field, text)
    text = _TOKEN_SHAPES.sub(MASK, text)
    return text


def redact_command_result(kind: str, result):
    """The ``result`` of a node command as it may be stored or shown.

    Only ``tail_logs`` carries free text a process printed; every other kind's
    result is structured data (file names, image refs) and is returned as-is.
    """
    if kind != "tail_logs" or not isinstance(result, dict):
        return result
    logs = result.get("logs")
    if not isinstance(logs, str):
        return result
    return {**result, "logs": redact_engine_log(logs)}
