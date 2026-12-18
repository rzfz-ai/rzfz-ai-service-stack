# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""One process-wide lock for the stack's `.env` and `.env.dify`.

The portal runs one gunicorn process with several threads (gthread), so two
requests, or a request and the apply thread, can touch the env files at once.
Both files are single-file bind mounts and are rewritten IN PLACE (truncate,
then write; a tmp+rename would break the bind, #1189), so:

* a read-modify-write that does not hold the lock can lose another one's key;
* a read that does not hold the lock can meet the truncate and see an empty or
  half-written file.

Every read-modify-write holds `env_lock()` around the read and the write,
`env_write_guard` holds it for every write, and every read holds it
(`read_env_text` here, the locked readers in `env_utils`). It is re-entrant,
so a locked function may call another. One lock for both files: the writes are
short, and a single lock cannot be taken in two orders.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

ENV_LOCK = threading.RLock()


@contextmanager
def env_lock():
    with ENV_LOCK:
        yield


def read_env_text(path, encoding: str | None = None) -> str:
    """The whole file, read under the lock (FileNotFoundError passes through)."""
    with ENV_LOCK:
        with open(path, encoding=encoding) as fh:
            return fh.read()
