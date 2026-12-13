#!/usr/bin/env python3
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

"""The sending half of a delivery to the data plane: a tar of what the target does not hold.

Every pod that delivers a tree -- a scenario pod's uploader, a table-build Job, an aux pod's
transfer container -- runs this file, as the command
``robovast.execution.cluster_execution.pod_access.deliver_command`` renders, and pipes its
stdout into ``curl -X PUT``. A scenario pod receives it as a file, as it does the file
agent: shipped in the campaign's ``_transient/`` and fetched with the pod's inputs into
``/config``. An aux pod has it staged in its slot; a table-build Job runs it as a module of
the controller image it builds on. It asks before it sends:

1. ``POST <route>`` with the path and size of every regular file of the tree. The data plane
   answers, for the files whose copy a sender can build on, the copy's size and the SHA-256
   of its bytes, read from the copy (``robovast.service.tar_io.held``).
2. Per file, against the same number of its own bytes: the same digest and size is
   **held** and not sent; the same digest over a shorter copy is a **prefix**, and only the
   rest goes, as a member with the pax header ``ROBOVAST.offset``; anything else is sent
   **whole**.
3. The tar on stdout: every directory and symlink (a header each), the rest of each prefix,
   and each whole file.
4. With ``--check-reply``, the data plane's answer to the ``PUT``, read from stdin: a
   delivery is done only when the answer is one and names no ``resync`` -- a range the
   data plane did not take, because its copy moved between the check and the ``PUT``.
   Anything else fails, so the delivery is made again, checked again, and sends the right
   tail or the file whole.

A file the answer does not name is sent whole, and so is every file when the check cannot
be made -- the request failed, or the answer is not one -- which is said on stderr. What
the target holds is never assumed: the cost of a failed check is bytes, never a file.

Standard library only, as it runs on the sidecar image; importable without side effects.
"""

import argparse
import hashlib
import json
import os
import stat
import sys
import tarfile
from urllib.parse import urlsplit

# -- names shared with the service ---------------------------------------------------------
# This script is shipped into a pod on its own and imports nothing of robovast;
# tests/execution/test_deliver.py asserts each name equals its definition.

#: ``robovast.execution.cluster_execution.pod_access.DATA_URL_ENV`` / ``TOKEN_ENV``
DATA_URL_ENV = "ROBOVAST_DATA_URL"
TOKEN_ENV = "ROBOVAST_TOKEN"
#: ``robovast.service.tar_io.OFFSET_HEADER``
OFFSET_HEADER = "ROBOVAST.offset"

#: Seconds the check may take: the data plane reads each copy it answers for.
CHECK_TIMEOUT_S = 3600.0

_CHUNK = 1024 * 1024
_SHA256_HEX = 64

HELD = "held"
TAIL = "tail"
WHOLE = "whole"


def log(message: str) -> None:
    print(f"[deliver] {message}", file=sys.stderr, flush=True)


class Entry:
    """One path of the tree: its name in the tar, where it is, and what ``lstat`` said."""

    __slots__ = ("name", "path", "st")

    def __init__(self, name: str, path: str, st: os.stat_result):
        self.name = name
        self.path = path
        self.st = st

    @property
    def regular(self) -> bool:
        return stat.S_ISREG(self.st.st_mode)


def walk(src: str, prefix: str) -> "list[Entry]":
    """Every path under *src*, named ``<prefix>/<rel>``, parents before children; *src*
    itself first, as ``./`` for the prefix ``.``."""
    entries = [Entry("./" if prefix == "." else prefix, src, os.lstat(src))]
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames.sort()
        rel_dir = os.path.relpath(dirpath, src)
        for name in sorted(dirnames) + sorted(filenames):
            path = os.path.join(dirpath, name)
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            entries.append(Entry(f"{prefix}/{rel}", path, st))
    return entries


def check_name(name: str) -> str:
    """The path the data plane knows a tar member *name* by."""
    return name[2:] if name.startswith("./") else name


def answers(reply, sizes: "dict[str, int]") -> "dict[str, tuple[int, str]]":
    """The usable entries of the data plane's *reply*: ``{path: (size, sha256)}``.

    An entry is usable when it names a file that was asked about, once, with a size no
    larger than the sender's and a SHA-256 in hex. Anything else is dropped, so its file is
    sent whole; a *reply* that is not an answer at all raises ``ValueError``.
    """
    if not isinstance(reply, dict) or not isinstance(reply.get("files"), list):
        raise ValueError("the answer is not {'files': [...]}")
    usable: "dict[str, tuple[int, str]]" = {}
    seen = set()
    for item in reply["files"]:
        if not isinstance(item, dict):
            continue
        path, size, digest = item.get("path"), item.get("size"), item.get("sha256")
        if (not isinstance(path, str) or path not in sizes
                or not isinstance(size, int) or isinstance(size, bool)
                or not 0 <= size <= sizes[path]
                or not isinstance(digest, str) or len(digest) != _SHA256_HEX
                or any(c not in "0123456789abcdef" for c in digest)):
            continue
        if path in seen:
            usable.pop(path, None)  # said twice: neither is believed
            continue
        seen.add(path)
        usable[path] = (size, digest)
    return usable


def ask(data_url: str, route: str, token: str, sizes: "dict[str, int]",
        timeout: float = CHECK_TIMEOUT_S) -> dict:
    """``POST`` the files and their sizes to ``<data_url><route>``; the reply, parsed."""
    import http.client  # pylint: disable=import-outside-toplevel

    url = urlsplit(data_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError(f"not a data plane address: {data_url!r}")
    body = json.dumps({"files": [{"path": p, "size": s} for p, s in sizes.items()]}).encode()
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = cls(url.hostname, url.port, timeout=timeout)
    try:
        conn.request("POST", f"{url.path.rstrip('/')}{route}", body=body, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        resp = conn.getresponse()
        payload = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}: {payload[:200].decode(errors='replace')}")
        return json.loads(payload)
    finally:
        conn.close()


def _digest(path: str, length: int) -> "str | None":
    """SHA-256 of the first *length* bytes of *path*; ``None`` when it has fewer."""
    hasher = hashlib.sha256()
    left = length
    with open(path, "rb", buffering=0) as fh:
        while left:
            chunk = fh.read(min(_CHUNK, left))
            if not chunk:
                return None
            hasher.update(chunk)
            left -= len(chunk)
    return hasher.hexdigest()


def decide(entry: Entry, answer: "tuple[int, str] | None") -> "tuple[str, int]":
    """``(HELD | TAIL | WHOLE, offset)`` for one regular file, from its *answer*."""
    if answer is None:
        return WHOLE, 0
    length, digest = answer
    try:
        mine = _digest(entry.path, length)
    except OSError:
        return WHOLE, 0
    if mine != digest:
        return WHOLE, 0
    if length == entry.st.st_size:
        return HELD, 0
    return TAIL, length


class _Window:
    """*size* bytes of an open file from where it stands, as a file-like for ``addfile``."""

    def __init__(self, fh, size: int):
        self._fh = fh
        self._left = size

    def read(self, size: int = -1) -> bytes:
        if self._left <= 0:
            return b""
        n = self._left if size is None or size < 0 else min(size, self._left)
        data = self._fh.read(n)
        if not data:
            raise OSError(f"{self._fh.name} shrank while it was sent")
        self._left -= len(data)
        return data


def write_tar(plan, out) -> None:
    """Write *plan* -- ``(entry, kind, offset)`` -- as a PAX tar to the binary file *out*."""
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for entry, kind, offset in plan:
            st = entry.st
            info = tarfile.TarInfo(entry.name)
            info.mode = stat.S_IMODE(st.st_mode)
            info.mtime = int(st.st_mtime)
            if stat.S_ISDIR(st.st_mode):
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif stat.S_ISLNK(st.st_mode):
                info.type = tarfile.SYMTYPE
                info.linkname = os.readlink(entry.path)
                tar.addfile(info)
            elif stat.S_ISREG(st.st_mode):
                if kind == HELD:
                    continue
                with open(entry.path, "rb") as fh:
                    size = os.fstat(fh.fileno()).st_size
                    if kind == TAIL:
                        info.pax_headers = {OFFSET_HEADER: str(offset)}
                        fh.seek(offset)
                        size -= offset
                    info.size = size
                    tar.addfile(info, _Window(fh, size))
            elif stat.S_ISFIFO(st.st_mode):
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)
            # A socket or a device is nothing a delivery carries.


def plan(entries, reply_or_error) -> "tuple[list, dict]":
    """What to send of *entries*, given the check's reply (or the exception it raised);
    with the counts the summary line reports."""
    files = [e for e in entries if e.regular]
    sizes = {check_name(e.name): e.st.st_size for e in files}
    counts = {HELD: [0, 0], TAIL: [0, 0], WHOLE: [0, 0]}
    usable: "dict[str, tuple[int, str]]" = {}
    if isinstance(reply_or_error, BaseException):
        log(f"WARNING: the check could not be made ({reply_or_error}); sending every file whole")
    else:
        try:
            usable = answers(reply_or_error, sizes)
        except ValueError as exc:
            log(f"WARNING: the check's answer is malformed ({exc}); sending every file whole")
    out = []
    for entry in entries:
        if not entry.regular:
            out.append((entry, None, 0))
            continue
        kind, offset = decide(entry, usable.get(check_name(entry.name)))
        counts[kind][0] += 1
        counts[kind][1] += entry.st.st_size - offset if kind != HELD else entry.st.st_size
        out.append((entry, kind, offset))
    return out, counts


def summary(counts: dict) -> str:
    held, tail, whole = counts[HELD], counts[TAIL], counts[WHOLE]
    return (f"{held[0] + tail[0] + whole[0]} file(s): {held[0]} held ({held[1]} bytes not sent), "
            f"{tail[0]} extended ({tail[1]} bytes sent), {whole[0]} whole ({whole[1]} bytes sent)")


def check_reply(text: str) -> int:
    """``0`` when *text* is the data plane's answer to a ``PUT`` naming no resync, else ``1``.

    A resync is a range the data plane did not append, because its copy no longer ends
    where the check found it: the file is short there, and only another delivery repairs
    it. An answer that is not one -- empty, because the ``PUT`` failed, or not JSON -- is a
    delivery not known to have landed. Both fail, saying why.
    """
    try:
        reply = json.loads(text)
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or not isinstance(reply.get("resync", []), list):
        log("ERROR: no answer from the data plane to the delivery")
        return 1
    refused = reply.get("refused") or []
    if refused:
        log(f"the data plane refused: {', '.join(map(str, refused[:5]))}")
    resync = reply.get("resync") or []
    if resync:
        log(f"ERROR: the data plane's copy moved during the delivery of "
            f"{', '.join(map(str, resync[:5]))}; delivering again")
        return 1
    log(f"delivered: {reply.get('files', 0)} file(s) written, "
        f"{reply.get('held_files', 0)} already held")
    return 0


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv == ["--check-reply"]:
        return check_reply(sys.stdin.read())
    parser = argparse.ArgumentParser(
        description="Write a tar of what the data plane does not hold of a tree to stdout.")
    parser.add_argument("src", help="the tree to deliver")
    parser.add_argument("route", help="the data-plane route after the data prefix")
    parser.add_argument("--keep-name", action="store_true",
                        help="name the members <basename of src>/..., not ./...")
    args = parser.parse_args(argv)

    src = os.path.abspath(args.src)
    prefix = os.path.basename(os.path.normpath(src)) if args.keep_name else "."
    entries = walk(src, prefix)
    sizes = {check_name(e.name): e.st.st_size for e in entries if e.regular}
    try:
        if not sizes:
            reply = {"files": []}
        else:
            data_url = os.environ.get(DATA_URL_ENV, "")
            token = os.environ.get(TOKEN_ENV, "")
            reply = ask(data_url, args.route, token, sizes)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        reply = exc
    members, counts = plan(entries, reply)
    write_tar(members, sys.stdout.buffer)
    sys.stdout.buffer.flush()
    log(summary(counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
