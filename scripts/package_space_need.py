#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""#3590: how much free space an offline package upgrade needs, BEFORE it extracts.

`rzfz upgrade --package` extracts the whole package into one directory and then
loads its images into Docker while the extraction is still on disk. The peak is
therefore

    extract  (everything tar writes: the image archives, the models, the tree)
  + load     (what `docker load` adds to Docker's data root, plus the models the
              upgrade copies into a volume)
  + margin   (per filesystem: 10 %, at least 10 GiB: logs, the stack's own writes,
              filesystem overhead)

Measured on the 2026.11-ga.4 base package (74,264,598,917 bytes): the extract was
165 GiB (all of it images/), the image load added 116 GiB while the extract was
still there, a peak of 281 GiB above the free space before the upgrade.

Where the numbers come from, best first:

  1. the package's own records (expected-images.json, written by an offline package (Enterprise)):
     `archive_bytes` is the exact size of every image archive, so the extract of
     images/ is their sum. The archives the box will load are the ones the
     pre-gate found missing or different by image id, without the archives the
     box leaves in the package (experimental runners). An image archive is a
     `docker save` tar of uncompressed layers; Docker's data root grows by at
     most about that much when it loads it (layers it already holds are not
     stored twice), so the sum of the loaded archives bounds the load.
     The rest of the tree (code, plugins, wheels) is not in the records: it is
     counted as a fixed allowance (REST_ALLOWANCE). Bundled models come from
     expected-models.json when the package carries it.
  2. a member listing of the archive (`tar -tvzf`), when the records carry no
     sizes (a package built before #3201). Exact, but it is a full read of the
     archive, so the caller asks for it only when the estimate below says no.
  3. an estimate from the package size: EXTRACT_RATIO x the package size for the
     extract and the same again for the load of a package that carries images.
     The ratio of the 2026.11-ga.4 package was 2.4 (165 GiB from 69.2 GiB).

Separate filesystems are judged separately: the extract lands on the extract
directory's filesystem, the load on Docker's data root. On one filesystem the two
add up.

Output (stdout, tab-separated, one record per line):
    NEED    <field>  <bytes>          extract_images extract_other extract load
                                      extract_with_margin (what an --extract-dir must hold)
    SOURCE  records|listing|estimate
    FS      <role>   <path>  <need bytes, margin included> <margin bytes> <avail bytes>
            role = extract|docker|shared
    VERDICT ok|short|unknown
Exit 0 always for a computed answer; 2 on bad input.
"""
from __future__ import annotations

import argparse
import json
import re
import sys

GIB = 1024 ** 3
REST_ALLOWANCE = 4 * GIB         # the tree outside images/ and models/: ~1 GiB measured (2026.11-ga.4)
EXTRACT_RATIO = 3.0              # estimate only; measured 2.1 (2026.11-rc10) and 2.4 (2026.11-ga.4)
MARGIN_PCT = 10
MARGIN_MIN = 10 * GIB


def archive_name(ref: str) -> str:
    """The packager's archive name for an image ref (the Enterprise package tooling)."""
    return ref.replace("/", "_").replace(":", "_") + ".tar"


def _lines(path: str | None) -> list[str]:
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            return [ln.rstrip("\n") for ln in f if ln.strip()]
    except OSError:
        return []


def _json(path: str | None) -> dict:
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def models_bytes(models: dict) -> int:
    total = 0
    for m in models.get("models") or []:
        if not isinstance(m, dict):
            continue
        total += int(m.get("size") or 0)
        mm = m.get("mmproj")
        if isinstance(mm, dict):
            total += int(mm.get("size") or 0)
    return total


# GNU tar -tv, LC_ALL=C: "-rw-r--r-- user/group 1234 2026-11-27 18:55 ./images/a.tar"
_TV = re.compile(r"^(\S)\S*\s+\S+\s+(\d+)\s+\S+\s+\S+\s+(.*)$")


def from_listing(listing: list[str], skip_images: bool, skip_archives: set[str],
                 load_archives: set[str] | None) -> tuple[int, int, int, int]:
    """(extract_images, extract_other, load, models) from a `tar -tvzf` listing."""
    images = other = load = models = 0
    for ln in listing:
        m = _TV.match(ln)
        if not m or m.group(1) not in "-0":
            continue
        size, name = int(m.group(2)), m.group(3)
        name = name[2:] if name.startswith("./") else name
        top, _, rest = name.partition("/")
        if top == "images" and rest and "/" not in rest:
            if skip_images:
                continue
            images += size
            if rest.endswith(".tar") and rest not in skip_archives \
               and (load_archives is None or rest in load_archives):
                load += size
        elif top == "models" and rest:
            models += size
            other += size
        else:
            other += size
    return images, other, load, models


def compute(a: argparse.Namespace) -> dict:
    manifest = _json(a.manifest)
    models = _json(a.models_manifest)
    skip_archives = set(_lines(a.skip_archives))
    load_refs = [ln.split("\t", 1)[0] for ln in _lines(a.load_refs)]
    sizes = manifest.get("archive_bytes") if isinstance(manifest.get("archive_bytes"), dict) else {}
    sizes = {k: int(v) for k, v in sizes.items() if isinstance(v, (int, float)) and v >= 0}

    # Which archives the load will take: the pre-gate's refs when it could decide
    # (rc 1), every archive when it could not (rc 2), none when nothing is missing
    # (rc 0, or the images are skipped altogether).
    load_archives: set[str] | None
    if a.skip_images or a.needs_rc == 0:
        load_archives = set()
    elif a.needs_rc == 1 and load_refs:
        load_archives = {archive_name(r) for r in load_refs}
        if sizes and not load_archives <= set(sizes):
            load_archives = None          # a ref the records do not size: count them all
    else:
        load_archives = None

    mb = models_bytes(models)
    if a.listing:
        source = "listing"
        ei, eo, load, lmodels = from_listing(_lines(a.listing), a.skip_images, skip_archives, load_archives)
        load += lmodels
    elif sizes:
        source = "records"
        ei = 0 if a.skip_images else sum(sizes.values())
        eo = REST_ALLOWANCE + mb
        pool = {k: v for k, v in sizes.items() if k not in skip_archives}
        load = sum(v for k, v in pool.items() if load_archives is None or k in load_archives) + mb
    else:
        source = "estimate"
        carries_images = bool(manifest.get("images")) and not a.skip_images
        est = int(a.package_bytes * EXTRACT_RATIO)
        ei, eo = (est, 0) if carries_images else (0, est)
        load = (0 if a.needs_rc == 0 else est) if carries_images else 0
    return {"extract_images": ei, "extract_other": eo, "extract": ei + eo, "load": load,
            "source": source}


def margin(need: int) -> int:
    return max(MARGIN_MIN, need * MARGIN_PCT // 100) if need > 0 else 0


def judge(need: dict, a: argparse.Namespace) -> tuple[str, list[tuple]]:
    """VERDICT and the FS rows. Unmeasured free space = unknown, never a pass."""
    rows = []
    known = a.extract_avail is not None and a.extract_avail >= 0
    if a.same_fs or a.docker_avail is None or a.docker_avail < 0 or not a.docker_root:
        # one filesystem, or Docker's root could not be placed: the sum on the
        # extract filesystem (the larger answer when they are in fact separate).
        n = need["extract"] + need["load"]
        rows.append(("shared", a.extract_path, n + margin(n), margin(n), a.extract_avail))
    else:
        e, ld = need["extract"], need["load"]
        rows.append(("extract", a.extract_path, e + margin(e), margin(e), a.extract_avail))
        rows.append(("docker", a.docker_root, ld + margin(ld), margin(ld), a.docker_avail))
        known = known and a.docker_avail >= 0
    if not known:
        return "unknown", rows
    short = any(avail is not None and avail < n for _, _, n, _, avail in rows)
    return ("short" if short else "ok"), rows


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--manifest", help="the package's expected-images.json (unfiltered)")
    p.add_argument("--models-manifest", help="the package's expected-models.json")
    p.add_argument("--listing", help="`LC_ALL=C tar -tvzf` of the package")
    p.add_argument("--package-bytes", type=int, required=True)
    p.add_argument("--skip-images", action="store_true", help="images/ is neither extracted nor loaded")
    p.add_argument("--skip-archives", help="archive basenames left in the package, one per line")
    p.add_argument("--load-refs", help="the pre-gate's rows: refs that need loading (TSV, ref first)")
    p.add_argument("--needs-rc", type=int, default=2, help="the pre-gate's rc: 0 none, 1 some, 2 undecided")
    p.add_argument("--extract-path", required=True)
    p.add_argument("--extract-avail", type=int)
    p.add_argument("--docker-root", default="")
    p.add_argument("--docker-avail", type=int)
    p.add_argument("--same-fs", action="store_true")
    a = p.parse_args(argv)
    if a.package_bytes < 0:
        return 2
    need = compute(a)
    verdict, rows = judge(need, a)
    out = sys.stdout
    need["extract_with_margin"] = need["extract"] + margin(need["extract"])
    for k in ("extract_images", "extract_other", "extract", "load", "extract_with_margin"):
        out.write(f"NEED\t{k}\t{need[k]}\n")
    out.write(f"SOURCE\t{need['source']}\n")
    for role, path, n, m, avail in rows:
        out.write(f"FS\t{role}\t{path}\t{n}\t{m}\t{'' if avail is None else avail}\n")
    out.write(f"VERDICT\t{verdict}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
