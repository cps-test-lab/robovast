# Copyright (C) 2026 Frederik Pasch
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions
# and limitations under the License.
#
# SPDX-License-Identifier: Apache-2.0

"""A campaign's tables built in parts: which runs a part holds, what it stages, how parts merge.

Building a large campaign's tables is decoding, and decoding is per run, so the work splits
into parts that build independently -- each in its own pod on a cluster -- and one merge
that needs no decoding at all. This module is the part of that which needs no cluster:

* **Planning** (:func:`plan_parts`): the unit is a scenario job with its runs, as the decoder
  sees them (:func:`robovast_decode.build.find_runs`), because a job's records are read as its
  one run's; units are packed in run order into parts of at most *runs_per_part* runs
  (:func:`pack_units`), so a part holds whole configurations where it can and its compacted
  file compresses as one.
* **Membership** (:func:`write_part`, :func:`read_part`): what the service planned, under
  :data:`TABLE_PARTS_DIR`, which only the service writes; a pod names its part and the
  service stages exactly those runs (:func:`part_skip`).
* **Building** (:func:`build_part`): a staged part is a campaign directory with only its runs;
  its tables are built and compacted there, and what it delivers is its cache under
  :func:`part_cache_rel`.
* **Merging** (:func:`merge_parts`): each table's part files become one compacted file, the run
  entries enter the manifest, and the parts are removed (:func:`robovast_decode.compact.merge`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from robovast_decode.build import find_runs
from robovast_decode.tables import CACHE_DIR, CATALOG_DIRS, SEGMENTS_DIR, TABLES_DIR

#: Where the service keeps the parts it planned, relative to the campaign directory.
TABLE_PARTS_DIR = "_execution/table_parts"

#: Where a part delivers its tables, relative to the campaign's cache.
PARTS_CACHE_DIR = "parts"

#: A part's name: what a pod asks for, so nothing it could not be.
_PART_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


@dataclass
class Part:
    """One part: the runs it builds (``config/run``) and the job directories they ran in
    (campaign-relative, ``_jobs/...``)."""
    name: str
    runs: List[str] = field(default_factory=list)
    jobs: List[str] = field(default_factory=list)


def plan_units(campaign_dir: str, keys: Optional[Iterable[str]] = None) -> List[Part]:
    """The campaign's units, in run order: a job with its runs, or a run without a job.
    *keys* (``config/run``) plans those runs, with the runs that share a job with them."""
    units: Dict[str, Part] = {}
    for run in sorted(find_runs(campaign_dir, keys=keys),
                      key=lambda r: (r.config_name, r.run_id)):
        job = (os.path.relpath(run.job_dir, campaign_dir).replace(os.sep, "/")
               if run.job_dir else "")
        unit = units.setdefault(job or f"run:{run.key}", Part(name=""))
        unit.runs.append(run.key)
        if job and job not in unit.jobs:
            unit.jobs.append(job)
    return list(units.values())


def pack_units(units: List[Part], runs_per_part: int) -> List[Tuple[Part, List[Part]]]:
    """*units* packed in order into parts of at most *runs_per_part* runs; ``[(part, its
    units)]``, the parts unnamed. A unit larger than the budget is a part of its own: a job's
    runs are never divided."""
    if runs_per_part < 1:
        raise ValueError(f"a part holds at least one run, not {runs_per_part}")
    parts: List[Tuple[Part, List[Part]]] = []
    current, members = Part(name=""), []
    for unit in units:
        if current.runs and len(current.runs) + len(unit.runs) > runs_per_part:
            parts.append((current, members))
            current, members = Part(name=""), []
        current.runs += unit.runs
        current.jobs += unit.jobs
        members.append(unit)
    if current.runs:
        parts.append((current, members))
    return parts


def plan_parts(campaign_dir: str, runs_per_part: int, prefix: str = "part") -> List[Part]:
    """The campaign's runs as parts of at most *runs_per_part* runs, in run order, named
    ``<prefix>-<n>`` (:func:`pack_units`)."""
    parts = [part for part, _units in pack_units(plan_units(campaign_dir), runs_per_part)]
    for i, part in enumerate(parts, 1):
        part.name = f"{prefix}-{i}"
    return parts


def _part_path(campaign_dir: str, name: str) -> str:
    if not _PART_NAME.match(name):
        raise KeyError(f"{name!r} is not a table part's name")
    return os.path.join(campaign_dir, TABLE_PARTS_DIR, f"{name}.json")


def write_part(campaign_dir: str, part: Part) -> None:
    """Record *part*'s membership, for the pod that asks for it by name."""
    path = _part_path(campaign_dir, part.name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.incoming"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"runs": part.runs, "jobs": part.jobs}, fh, indent=1)
    os.replace(tmp, path)


def read_part(campaign_dir: str, name: str) -> Part:
    """The part the service planned under *name*; ``KeyError`` for one it did not."""
    try:
        with open(_part_path(campaign_dir, name), encoding="utf-8") as fh:
            members = json.load(fh)
    except FileNotFoundError as exc:
        raise KeyError(f"no table part {name!r} was planned") from exc
    return Part(name=name, runs=list(members.get("runs") or []),
                jobs=list(members.get("jobs") or []))


def clear_parts(campaign_dir: str, build: str) -> None:
    """Remove the planned membership of build *build*'s parts and what they delivered.

    A part's name starts with its build's (:func:`part_name`), so two builds of one campaign
    -- a batch's and a postprocessing started meanwhile -- never remove each other's parts.
    """
    prefix = f"{build}-"
    planned = os.path.join(campaign_dir, TABLE_PARTS_DIR)
    for name in (os.listdir(planned) if os.path.isdir(planned) else []):
        if name.startswith(prefix):
            os.unlink(os.path.join(planned, name))
    delivered = os.path.join(campaign_dir, CACHE_DIR, PARTS_CACHE_DIR)
    for generation in (os.listdir(delivered) if os.path.isdir(delivered) else []):
        for name in os.listdir(os.path.join(delivered, generation)):
            if name.startswith(prefix):
                shutil.rmtree(os.path.join(delivered, generation, name), ignore_errors=True)
    for directory in (planned, *(os.path.join(delivered, g) for g in (
            os.listdir(delivered) if os.path.isdir(delivered) else [])), delivered):
        try:
            os.rmdir(directory)
        except OSError:
            pass                                  # another build's parts are in it


def part_name(build: str, level: int, index: int) -> str:
    """Part *index* of *level* of build *build*: what a pod asks for."""
    return f"{build}-g{level}-p{index}"


def part_skip(campaign_dir: str, name: str) -> Callable[[str], bool]:
    """What staging part *name* leaves out, by campaign-relative path.

    Kept: the part's runs and the job directories they ran in, and what the decoder reads
    beside them -- the campaign's record, its ``_config``, ``_transient`` and ``_execution``
    (the decoder's configuration, the job links). Left out: every other run and job, the
    calibration probes, the planned parts, and every cache.
    """
    part = read_part(campaign_dir, name)
    runs = set(part.runs)
    jobs = [j.strip("/") + "/" for j in part.jobs]

    def skip(rel: str) -> bool:
        parts = rel.split("/")
        if any(p.startswith(".") for p in parts):
            return True
        if parts[0] == "_jobs":
            here = rel + "/"
            return not any(j.startswith(here) or here.startswith(j) for j in jobs)
        if parts[0] in ("_config", "_transient", "_execution"):
            return rel == TABLE_PARTS_DIR or rel.startswith(TABLE_PARTS_DIR + "/")
        if parts[0].startswith("_"):
            return True                                  # _calibration, _control, ...
        if len(parts) < 2 or not parts[1].isdigit():
            return False                                 # the record, a config's own files
        return f"{parts[0]}/{parts[1]}" not in runs

    return skip


def part_cache_rel(generation: int, name: str) -> str:
    """Where part *name* of build *generation* delivers its cache, relative to the campaign."""
    return f"{CACHE_DIR}/{PARTS_CACHE_DIR}/{generation}/{name}"


def build_part(campaign_dir: str, tables: Optional[Iterable[str]], workers: int,
               generation: int, name: str, out: str, progress=None,
               compact: bool = True) -> str:
    """Build the tables of a staged part in *campaign_dir* -- and compact them, unless
    *compact* is false -- laid out under *out*.

    *campaign_dir* holds only the part's runs (:func:`part_skip`), so building every run
    there builds the part. *out* then holds the part's cache at :func:`part_cache_rel`, to be
    delivered into the campaign as it is; it is returned. A part built without compacting is
    entered as it is (:func:`adopt_parts`); a compacted one is merged (:func:`merge_parts`).
    """
    from robovast_data import Engine, Scope  # pylint: disable=import-outside-toplevel
    engine = Engine([Scope(campaign_dir)], workers=workers)
    built = engine.build(tables, compact=compact, progress=progress)
    for problem in built.problems:
        print(f"  {problem}", flush=True)
    target = os.path.join(out, part_cache_rel(generation, name))
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(target)
    cache = os.path.join(campaign_dir, CACHE_DIR)
    for entry in CATALOG_DIRS + (TABLES_DIR,):
        if os.path.exists(os.path.join(cache, entry)):
            os.replace(os.path.join(cache, entry), os.path.join(target, entry))
    return out


def _delivered(campaign_dir: str, parts: Iterable[Tuple[int, str]]) -> List[str]:
    """The cache roots *parts* delivered, relative to the campaign's cache; every part must
    have delivered: a missing one raises ``FileNotFoundError`` naming it, rather than an
    entry that leaves its runs out."""
    roots = []
    for generation, name in parts:
        rel = part_cache_rel(generation, name)
        if not os.path.isdir(os.path.join(campaign_dir, rel, SEGMENTS_DIR)):
            raise FileNotFoundError(f"table part {name} delivered nothing to {rel}")
        roots.append(rel[len(CACHE_DIR) + 1:])
    return roots


def merge_parts(campaign_dir: str, parts: Iterable[Tuple[int, str]], *,
                workers: int = 1, progress=None):
    """Merge the delivered compacted *parts* -- ``(generation, name)`` each -- into the
    campaign's tables; what compacting did. The parts' deliveries are removed."""
    from robovast_decode.compact import merge  # pylint: disable=import-outside-toplevel
    roots = _delivered(campaign_dir, parts)
    report = merge(campaign_dir, roots, workers=workers, progress=progress)
    _remove_delivered(campaign_dir, roots)
    return report


def adopt_parts(campaign_dir: str, parts: Iterable[Tuple[int, str]]) -> List[str]:
    """Enter the delivered *parts*, built without compacting, as segments of the campaign's
    catalog; the run keys entered. Nothing of the campaign is written again, so this costs
    the parts' runs, whatever the campaign holds (:func:`robovast_decode.compact.adopt`).
    The parts' deliveries are removed."""
    from robovast_decode.compact import adopt  # pylint: disable=import-outside-toplevel
    roots = _delivered(campaign_dir, parts)
    adopted = adopt(campaign_dir, roots)
    _remove_delivered(campaign_dir, roots)
    return adopted


def _remove_delivered(campaign_dir: str, roots: List[str]) -> None:
    """Remove delivered caches (relative to the campaign's cache) and the directories they
    leave empty."""
    cache = os.path.join(campaign_dir, CACHE_DIR)
    for rel in roots:
        shutil.rmtree(os.path.join(cache, rel), ignore_errors=True)
        parent = os.path.dirname(os.path.join(cache, rel))
        while parent != cache:
            try:
                os.rmdir(parent)
            except OSError:
                break
            parent = os.path.dirname(parent)


def main(argv: Optional[List[str]] = None) -> int:
    """``python3 -m robovast.results_processing.table_parts``: what a table-building pod runs
    over the part it staged."""
    import argparse  # pylint: disable=import-outside-toplevel
    import sys  # pylint: disable=import-outside-toplevel
    parser = argparse.ArgumentParser(prog="robovast.results_processing.table_parts",
                                     description="Build and compact a staged part's tables.")
    parser.add_argument("campaign_dir")
    parser.add_argument("--part", required=True)
    parser.add_argument("--generation", type=int, required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--out", required=True, help="where the delivery is laid out")
    parser.add_argument("--table", action="append", dest="tables")
    parser.add_argument("--no-compact", action="store_false", dest="compact",
                        help="leave the tables one file per run, to be entered as they are")
    args = parser.parse_args(argv)
    build_part(args.campaign_dir, args.tables, args.workers, args.generation, args.part,
               args.out, compact=args.compact)
    print(f"part {args.part}: built, delivering from {args.out}", file=sys.stderr)
    return 0


__all__ = ["PARTS_CACHE_DIR", "Part", "TABLE_PARTS_DIR", "build_part", "clear_parts",
           "merge_parts", "pack_units", "part_cache_rel", "part_skip", "plan_parts",
           "plan_units", "read_part", "write_part"]


if __name__ == "__main__":
    raise SystemExit(main())
