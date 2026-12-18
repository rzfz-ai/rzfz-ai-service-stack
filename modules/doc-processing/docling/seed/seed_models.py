# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""#3742: put the models Docling converts with into the docling-models volume.

Runs inside the pinned docling-serve image, standard library only, as one of
two one-shots in ../compose.yml:

  seed   docling-models-seed (no network). The image ships every model the
         standard pipeline loads (layout, table structure, picture classifier,
         RapidOCR, EasyOCR) under /opt/app-root/src/.cache/docling/models. The
         volume is mounted at that path in docling and the workers, so it hides
         the image's copy; Docker copies it into the volume only when the volume
         is first created. A volume made by an older image, or one that is
         incomplete, therefore keeps what it had. This mode copies every file the
         image has and the volume lacks or holds at another size or mtime, then checks
         that each one is there, and fails when one is not: docling and the
         workers start only after it succeeded. It never writes through a
         symlink in the volume, and a write error names the path and how to
         rebuild the volume.

  fetch  docling-models-fetch (network). Downloads the models that are NOT in
         the image and are only used on request (granite-docling for
         `pipeline=vlm`, the code/formula model for code and formula
         enrichment). Nothing waits for it, it is bounded in time, it does
         nothing on an offline box, and a failure is reported but does not stop
         the stack: the standard pipeline does not need these models.

The services read the volume with HF_HUB_OFFLINE=1, so a model that is still
missing makes its request fail at once instead of fetching it then.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

#: where the image keeps its models (and where the services mount the volume)
IMAGE_MODELS = "/opt/app-root/src/.cache/docling/models"
#: where the seed containers mount the volume
VOLUME = "/seed"
#: the volume's Docker name (compose.yml `name: razzfazz-stack`), for the operator hint
VOLUME_NAME = "razzfazz-stack_docling-models"
#: the image's own user and group (docling-serve-cpu: USER 1001, group root)
OWNER_UID, OWNER_GID = 1001, 0

#: docling-tools model name -> the folder it downloads into (output dir/<repo_id with / as -->)
FETCHABLE = {
    "granitedocling": "ibm-granite--granite-docling-258M",
    "code_formula": "docling-project--CodeFormulaV2",
}
DEFAULT_FETCH = "granitedocling code_formula"
DEFAULT_FETCH_TIMEOUT = 1800
#: written into a model's folder once docling-tools finished downloading it
MARKER = ".rzfz-fetched"


def log(msg: str) -> None:
    print(f"docling-models: {msg}", flush=True)


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _files(root: Path) -> dict[str, tuple[int, int]]:
    """Relative path -> (size, mtime_ns), for every regular file under root (symlinks skipped)."""
    out: dict[str, tuple[int, int]] = {}
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            p = Path(dirpath) / name
            st = os.lstat(p)
            if stat.S_ISREG(st.st_mode):
                out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


def _own(path: Path, chown: bool) -> None:
    # lchown: never follow a link, whatever is at the path
    if chown:
        os.lchown(path, OWNER_UID, OWNER_GID)


class SeedRefused(Exception):
    """The volume holds something the seed will not write through (a symlink)."""


def _no_link(path: Path) -> None:
    if os.path.islink(path):
        raise SeedRefused(f"{path} is a symlink; the seed does not write through links")


def _ensure_dirs(dst: Path, rel_parent: Path, chown: bool) -> None:
    """Create each parent of a target below dst, refusing any symlink on the way."""
    d = dst
    for part in rel_parent.parts:
        d = d / part
        _no_link(d)
        if not d.exists():
            d.mkdir(mode=0o775)
            _own(d, chown)
        elif not d.is_dir():
            raise SeedRefused(f"{d} is not a directory")


def _copy_one(src_file: Path, target: Path, chown: bool) -> None:
    _no_link(target)
    tmp = target.with_name(target.name + ".seeding")
    # a leftover temp file from an interrupted run (never a link: checked first)
    _no_link(tmp)
    if tmp.exists():
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o664)
    try:
        with os.fdopen(fd, "wb") as out, open(src_file, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
        shutil.copystat(src_file, tmp, follow_symlinks=False)   # keeps mtime_ns: the next run compares it
        _own(tmp, chown)
        os.replace(tmp, target)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def seed(src: Path, dst: Path, chown: bool = True, volume_name: str = VOLUME_NAME) -> int:
    if not src.is_dir():
        log(f"FAIL: the image has no model directory at {src}")
        return 2
    want = _files(src)
    if not want:
        log(f"FAIL: {src} holds no model files")
        return 2
    try:
        _own(dst, chown)
        os.chmod(dst, 0o775)
        have = _files(dst)
        # size AND mtime: a same-size file with other bytes (a newer image) is replaced too
        todo = sorted(name for name, sig in want.items() if have.get(name) != sig)
        for rel in todo:
            target = dst / rel
            _ensure_dirs(dst, Path(rel).parent, chown)
            _copy_one(src / rel, target, chown)
        after = _files(dst)
    except (OSError, SeedRefused) as exc:
        where = getattr(exc, "filename", None)
        why = (getattr(exc, "strerror", None) or str(exc)) if where else str(exc)
        log(f"FAIL: could not complete the model volume: {why}" + (f" ({where})" if where else ""))
        log("  To rebuild it from the image: docker compose rm -sf docling docling-rq-worker "
            f"docling-models-seed docling-models-fetch; docker volume rm {volume_name}; "
            "then docker compose up -d docling docling-rq-worker (granite-docling and the "
            "code/formula model are fetched again in the background).")
        return 1
    missing = sorted(name for name, sig in want.items() if after.get(name) != sig)
    if missing:
        log(f"FAIL: {len(missing)} model file(s) still differ from the image in the volume, e.g. {missing[0]}")
        return 1
    total = sum(size for size, _ in want.values())
    log(f"standard models complete: {len(want)} files, {total // (1024 * 1024)} MiB "
        f"({len(todo)} copied from the image this run)")
    for rel in todo[:10]:
        log(f"  copied {rel}")
    if len(todo) > 10:
        log(f"  ... and {len(todo) - 10} more")
    return 0


def docling_version() -> str:
    """The docling version of this image: a fetched model is kept per version."""
    from importlib.metadata import PackageNotFoundError, version
    for dist in ("docling", "docling-slim"):   # v1.38.2 ships docling as docling-slim
        try:
            return f"{dist}=={version(dist)}"
        except PackageNotFoundError:
            continue
    return "unknown"


def fetched(dst: Path, name: str, version: str) -> bool:
    """Present once a fetch of it finished under this image's docling version.

    A folder alone may be partial; a marker from another docling version makes
    the next image fetch the model again (docling-tools then brings what that
    version expects)."""
    marker = dst / FETCHABLE[name] / MARKER
    try:
        return marker.is_file() and not marker.is_symlink() and \
            marker.read_text(encoding="utf-8").strip() == version
    except OSError:
        return False


def fetch(dst: Path, env: dict[str, str], runner=subprocess.run, version: str | None = None) -> int:
    version = version or docling_version()
    names = (env.get("DOCLING_MODELS_FETCH") or DEFAULT_FETCH).split()
    if [n.lower() for n in names] == ["none"]:
        log("optional models: none requested (DOCLING_MODELS_FETCH=none)")
        return 0
    unknown = [n for n in names if n not in FETCHABLE]
    if unknown:
        log(f"WARN: unknown optional model(s) ignored: {' '.join(unknown)} "
            f"(known: {' '.join(sorted(FETCHABLE))})")
    todo = [n for n in names if n in FETCHABLE and not fetched(dst, n, version)]
    if not todo:
        log("optional models already present: " + " ".join(n for n in names if n in FETCHABLE))
        return 0
    if _truthy(env.get("HF_HUB_OFFLINE")):
        log("offline box: optional models not fetched: " + " ".join(todo)
            + " (copy them into the docling-models volume to use them)")
        return 0
    try:
        limit = int(env.get("DOCLING_MODELS_FETCH_TIMEOUT") or DEFAULT_FETCH_TIMEOUT)
    except ValueError:
        limit = DEFAULT_FETCH_TIMEOUT
    # --quiet: no INFO logging, so httpx does not log the signed download URLs
    argv = ["docling-tools", "models", "download", "--quiet", "-o", str(dst), *todo]
    log(f"fetching optional models: {' '.join(todo)} (at most {limit} s)")
    try:
        rc = runner(argv, timeout=limit).returncode
    except subprocess.TimeoutExpired:
        log(f"WARN: optional model fetch did not finish within {limit} s; "
            "the standard pipeline is unaffected, the next start tries again")
        return 0
    except OSError as exc:
        log(f"WARN: could not run docling-tools: {exc}")
        return 0
    if rc != 0:
        log(f"WARN: optional model fetch failed (exit {rc}); "
            "the standard pipeline is unaffected, the next start tries again")
        return 0
    for n in todo:
        folder = dst / FETCHABLE[n]
        if not folder.is_dir():
            log(f"WARN: docling-tools reported success but {folder} is missing")
            continue
        marker = folder / MARKER
        if marker.is_symlink():
            marker.unlink()
        marker.write_text(version + "\n", encoding="utf-8")
    log("optional models fetched: " + " ".join(todo))
    return 0


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    if mode == "seed":
        return seed(Path(os.environ.get("DOCLING_MODELS_SRC", IMAGE_MODELS)), Path(VOLUME))
    if mode == "fetch":
        return fetch(Path(VOLUME), dict(os.environ))
    print("usage: seed_models.py seed|fetch", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
