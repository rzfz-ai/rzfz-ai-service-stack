# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""#3644: have the deployment's SAVED params reached its running engines?

A PATCH edits desired state only; a running engine keeps the flags it was
launched with until apply-params (or any other relaunch) starts a new one. The
console has to say which of the two it is looking at, so every engine the
manager launches records the params it was launched with
(``DeploymentInstance.launch_params``, written in ``_enqueue_engine``), and the
deployment compares that record with what is saved now.

An instance with no record — launched before the column existed, adopted from a
node report, an external backend — is ``None`` ("unknown"), never "applied":
the console must not claim a state nobody measured.
"""
from __future__ import annotations

from typing import Iterable, Optional

from app.param_keys import canonical_params

# Instance phases whose engine is not (or no longer) running the launch record.
_NOT_RUNNING = frozenset({"failed", "lost"})


def instance_params_pending(saved, launch) -> Optional[bool]:
    """True = the saved params differ from what this engine was launched with;
    False = they match; None = no launch record, so nobody can tell.

    Both sides go through ``canonical_params``: a deploy records the request's
    spelling (``n_parallel``) while the row stores the canonical one
    (``parallel``) — the same flags, not a change."""
    if launch is None:
        return None
    return canonical_params(saved or {}) != canonical_params(launch or {})


def params_apply_state(saved, instances: Iterable[dict]) -> Optional[str]:
    """The deployment's verdict over its live, orchestrated engines:

    ``"pending"`` — at least one runs other params than the saved ones;
    ``"unknown"`` — none is known to differ, but one has no launch record;
    ``"applied"`` — every one was launched with the saved params;
    ``None`` — no engine to compare (nothing placed, all failed, or external).

    ``instances`` are dicts with ``status``, ``external``, ``retiring`` and
    ``launch_params``. A retiring engine (the old half of a blue-green
    relaunch) is on its way out and does not count."""
    verdicts = []
    for i in instances:
        if i.get("external") or i.get("retiring") or i.get("status") in _NOT_RUNNING:
            continue
        verdicts.append(instance_params_pending(saved, i.get("launch_params")))
    if not verdicts:
        return None
    if any(v is True for v in verdicts):
        return "pending"
    if any(v is None for v in verdicts):
        return "unknown"
    return "applied"


def apply_refusal(last_error: Optional[str], state: Optional[str]) -> Optional[str]:
    """The stored #2520 apply-params refusal, while it still describes the
    deployment: shown until a relaunch succeeds (apply-params clears it) or the
    saved params match the running ones again."""
    if not last_error or "(#2520)" not in last_error or state == "applied":
        return None
    return last_error
