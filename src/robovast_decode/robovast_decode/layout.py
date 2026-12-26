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

"""Where a campaign directory keeps what the tables are built from."""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from types import MappingProxyType
from typing import Callable, Dict, List, Mapping, Optional, Tuple, TypeVar

import yaml

#: PyYAML's C parser where it is built: the job-link manifest is read on every query and every
#: recording's ``metadata.yaml`` on every listing, and the pure-Python parser spends most of their
#: time on a campaign of hundreds of runs.
YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)  # pylint: disable=invalid-name

#: What the main container is called. The runtime container is ``robovast`` (the pod's
#: container) -- NOT ``scenario``, which is the container plan's
#: *role* name. Every reader that names a container agrees on it: the live job log tags its
#: lines with it, and ``run_log``, ``resource_usage`` and ``system_usage`` file their rows under
#: it, so one campaign reads as one set of containers on every surface.
MAIN_CONTAINER = "robovast"

#: The campaign's store, written by the controller.
STORE = "campaign.db"

#: The campaign's ``{"<config>/<run>/job": "<job dir relative to the run>"}`` manifest, written
#: before a job starts (the ``job`` symlink beside a run appears only once it ends).
JOB_LINKS = os.path.join("_transient", "job_links.yaml")

#: The campaign's intervention ledger.
INTERVENTIONS = os.path.join("_execution", "interventions.json")

#: How the campaign's recordings become tables where it refines the defaults, in the decoder's
#: configuration shape (``{"groups": [{"bag_dir": ..., "plugins": [...]}]}``): written by the
#: controller from the campaign's ``.vast``, so a copy of the campaign carries it.
DECODER_CONFIG = os.path.join("_execution", "tables.yaml")

#: What a search derived for each of its batches -- the rows its steps handed over and its
#: extractor scored -- kept with the campaign's record, one parquet file per batch and table
#: (``<batch>/<table>.parquet``), and read as the ``search`` schema of a query.
SEARCH_TRACE = "_search"


_JOB_LINKS: Dict[str, Tuple[tuple, dict, Mapping[str, Tuple[Tuple[str, int], ...]]]] = {}
_JOB_LINKS_LOCK = threading.Lock()


def _read_links(campaign_dir: str) -> Tuple[dict, Mapping[str, Tuple[Tuple[str, int], ...]]]:
    """The job-link manifest and, by job directory, the runs that link it.

    It holds one line per run, and a query over one run reads it several times, so it is parsed
    once per version of the file: its identity, size and modification time, taken before it is
    read, name the version, and a write after that changes them.
    """
    path = os.path.join(campaign_dir, JOB_LINKS)
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}, MappingProxyType({})
    key = (st.st_ino, st.st_size, st.st_mtime_ns)
    with _JOB_LINKS_LOCK:
        held = _JOB_LINKS.get(path)
        if held is not None and held[0] == key:
            return held[1], held[2]
    with open(path, encoding="utf-8") as fh:
        links = yaml.load(fh, Loader=YAML_LOADER) or {}
    by_job: Dict[str, List[Tuple[str, int]]] = {}
    for link, target in links.items():
        config, run, rest = (str(link).split("/", 2) + ["", ""])[:3]
        if rest != "job" or not run.isdigit() or not target:
            continue
        job = os.path.normpath(os.path.join(campaign_dir, config, run, target))
        by_job.setdefault(job, []).append((config, int(run)))
    index = MappingProxyType({job: tuple(runs) for job, runs in by_job.items()})
    with _JOB_LINKS_LOCK:
        _JOB_LINKS[path] = (key, links, index)
    return links, index


def job_links(campaign_dir: str) -> dict:
    """The job-link manifest; ``{}`` for a campaign that has none. The caller's own copy."""
    return dict(_read_links(campaign_dir)[0])


def runs_of_jobs(campaign_dir: str) -> Mapping[str, Tuple[Tuple[str, int], ...]]:
    """``{job directory: ((config_name, run_id), ...)}``: the runs the job-link manifest links
    to each job, the directory normalised as joined from ``<campaign_dir>/<config>/<run>``."""
    return _read_links(campaign_dir)[1]


#: How many reads of campaign stores are held at once: a postprocessing pass reads one
#: campaign, a service reads many, and each held read is a campaign's whole record.
_STORE_READS_HELD = 8
_STORE_READS: "OrderedDict[Tuple[str, str], Tuple[tuple, object]]" = OrderedDict()
_STORE_READS_LOCK = threading.Lock()
_T = TypeVar("_T")


def store_version(campaign_dir: str) -> Optional[tuple]:
    """What changes with every commit to the campaign's store; ``None`` when it has none.

    The file, its rollback journal and its write-ahead log, each by identity, size and
    modification time, and the change counter SQLite keeps in the file's header, which every
    commit outside WAL mode increments: a commit within the file system's time resolution that
    leaves the size alone still changes the version.
    """
    path = os.path.join(campaign_dir, STORE)
    parts = []
    for suffix in ("", "-journal", "-wal"):
        try:
            st = os.stat(path + suffix)
        except FileNotFoundError:
            parts.append(None)
            continue
        parts.append((st.st_ino, st.st_size, st.st_mtime_ns))
    if parts[0] is None:
        return None
    with open(path, "rb") as fh:
        parts.append(fh.read(28)[24:28])
    return tuple(parts)


def read_store_once(campaign_dir: str, what: str, read: Callable[[], _T]) -> _T:
    """``read()``, done once per version of the campaign's store (:func:`store_version`).

    Reading one run's tables reads the store's whole record, so a pass over a campaign's runs
    would read it once per run. The value is shared between callers: one that changes it takes
    a copy first. A campaign without a store is read every time, and fails as *read* fails.
    """
    version = store_version(campaign_dir)
    if version is None:
        return read()
    key = (os.path.abspath(campaign_dir), what)
    with _STORE_READS_LOCK:
        held = _STORE_READS.get(key)
        if held is not None and held[0] == version:
            _STORE_READS.move_to_end(key)
            return held[1]
    value = read()
    with _STORE_READS_LOCK:
        _STORE_READS[key] = (version, value)
        _STORE_READS.move_to_end(key)
        while len(_STORE_READS) > _STORE_READS_HELD:
            _STORE_READS.popitem(last=False)
    return value


def decoder_config(campaign_dir: str) -> dict:
    """The campaign's decoder configuration; ``{}`` when it refines no default."""
    path = os.path.join(campaign_dir, DECODER_CONFIG)
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        config = yaml.load(fh, Loader=YAML_LOADER) or {}
    if not isinstance(config, dict):
        raise ValueError(f"{path}: expected a mapping with 'groups', got {type(config).__name__}")
    return config


def run_dirs(campaign_dir: str, config_name: Optional[str] = None):
    """``[(config_name, run_id)]`` of every ``<config>/<numeric run>`` directory, in order;
    of configuration *config_name* only, when it is given."""
    out = []
    configs = sorted(os.listdir(campaign_dir)) if config_name is None else [config_name]
    for config in configs:
        path = os.path.join(campaign_dir, config)
        if config.startswith(("_", ".")) or not os.path.isdir(path):
            continue
        out.extend((config, int(run)) for run in sorted((r for r in os.listdir(path)
                                                          if r.isdigit()), key=int)
                   if os.path.isdir(os.path.join(path, run)))
    return out


__all__ = ["DECODER_CONFIG", "INTERVENTIONS", "JOB_LINKS", "MAIN_CONTAINER", "SEARCH_TRACE",
           "STORE", "decoder_config", "job_links", "read_store_once", "run_dirs", "runs_of_jobs",
           "store_version"]
