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
4. With ``--check-reply``, the data plane's answer to the ``PUT``, read from stdin, and the
   sender's own status, read from the file it wrote (``--status``): a delivery is done
   only when the sender sent all it planned and the answer is one and names no ``resync``
   -- a range the data plane did not take, because its copy moved between the check and
   the ``PUT``. Anything else fails, so the delivery is made again, checked again, and
   sends the right tail or the file whole.

The tar is always one the data plane reads, whatever happens to the tree while it is sent:
a file that shrinks or cannot be read once its header is written is padded to the size the
header announced; a path that vanished or cannot be read, and a file held or sent from an
offset that was replaced or rewritten since its bytes were compared (they are read again
when its modification time moved), is left out; and the archive is finished. Each of those is a failure in the
sender's status, so a body the data plane takes whole is not taken for a complete delivery,
and a cut-off one is never refused as a malformed upload.

A file the answer does not name is sent whole, and so is every file when the check cannot
be made -- the request failed, or the answer is not one -- which is said on stderr. What
the target holds is never assumed: the cost of a failed check is bytes, never a file.

A tree of more than :data:`CHECK_LIMIT` paths is not checked: it is sent whole as it is
walked, so the sender's memory is bounded by :data:`CHECK_LIMIT` and the tree's largest
directories, not by how many paths a pod wrote.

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
#: The most paths a tree may have to be checked. The check needs every path in memory at
#: once; a larger tree is streamed whole, as it is walked.
CHECK_LIMIT = 50_000

_CHUNK = 1024 * 1024
_SHA256_HEX = 64

HELD = "held"
TAIL = "tail"
WHOLE = "whole"


def log(message: str) -> None:
    print(f"[deliver] {message}", file=sys.stderr, flush=True)


class Entry:
    """One path of the tree: its name in the tar, where it is, and what ``lstat`` said."""

    __slots__ = ("name", "path", "st", "compared")

    def __init__(self, name: str, path: str, st: os.stat_result):
        self.name = name
        self.path = path
        self.st = st
        #: The SHA-256 of the bytes :func:`decide` found the target to hold, when it did.
        self.compared: "str | None" = None

    @property
    def regular(self) -> bool:
        return stat.S_ISREG(self.st.st_mode)


def iter_walk(src: str, prefix: str, failures: "list[str]"):
    """Every path under *src*, named ``<prefix>/<rel>``, parents before children; *src*
    itself first, as ``./`` for the prefix ``.``. A directory that cannot be listed, and a
    path that cannot be looked at, is added to *failures*: what is in it would be missing."""
    yield Entry("./" if prefix == "." else prefix, src, os.lstat(src))

    def unreadable(error: OSError) -> None:
        failures.append(f"cannot list {error.filename}: {error.strerror}")

    for dirpath, dirnames, filenames in os.walk(src, onerror=unreadable):
        dirnames.sort()
        rel_dir = os.path.relpath(dirpath, src)
        for name in sorted(dirnames) + sorted(filenames):
            path = os.path.join(dirpath, name)
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                failures.append(f"cannot look at {path}: {exc.strerror}")
                continue
            yield Entry(f"{prefix}/{rel}", path, st)


def check_name(name: str) -> str:
    """The path the data plane knows a tar member *name* by."""
    return name[2:] if name.startswith("./") else name


def _asked(path, sizes: "dict[str, int]") -> bool:
    """Whether *path* is a path the check asked about."""
    return isinstance(path, str) and path in sizes


def _held_size(size, asked: int) -> bool:
    """Whether *size* is a byte count no larger than the *asked* one."""
    return isinstance(size, int) and not isinstance(size, bool) and 0 <= size <= asked


def _is_sha256(digest) -> bool:
    """Whether *digest* is a SHA-256 in lowercase hex."""
    return (isinstance(digest, str) and len(digest) == _SHA256_HEX
            and all(c in "0123456789abcdef" for c in digest))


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
        if not (_asked(path, sizes) and _held_size(size, sizes[path]) and _is_sha256(digest)):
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
    entry.compared = digest
    if length == entry.st.st_size:
        return HELD, 0
    return TAIL, length


class _Window:
    """*size* bytes of an open file from where it stands, as a file-like for ``addfile``.

    A file that ends early -- shrunk or rewritten while it is sent -- or that cannot be read
    once its header is written is padded with zeros to the size its header announced, so the
    tar stays one the data plane reads, and the shortfall is added to *failures*: what landed
    is not the file, and the delivery fails.
    """

    def __init__(self, fh, size: int, name: str, failures: "list[str]"):
        self._fh = fh
        self._left = size
        self._name = name
        self._failures = failures
        self._short = False

    def read(self, size: int = -1) -> bytes:
        if self._left <= 0:
            return b""
        n = self._left if size is None or size < 0 else min(size, self._left)
        # Every read is filled to *n*: ``tarfile`` takes a short read for a broken member.
        data = b""
        while not self._short and len(data) < n:
            try:
                chunk = self._fh.read(n - len(data))
            except OSError as exc:
                self._short = True
                self._failures.append(
                    f"cannot read {self._name} while it was sent: {exc.strerror or exc}")
                break
            if not chunk:
                self._short = True
                self._failures.append(f"{self._name} shrank while it was sent")
                break
            data += chunk
        data += bytes(n - len(data))
        self._left -= len(data)
        return data


def write_tar(plan, out, failures: "list[str]") -> None:
    """Write *plan* -- ``(entry, kind, offset)`` -- as a PAX tar to the binary file *out*.

    The archive is always finished, so the data plane reads what it carries and never takes
    it for a malformed upload. A path that cannot be sent -- gone since the walk, unreadable,
    a link that cannot be read -- is left out and added to *failures*, and so is a file cut
    short while it was read (:class:`_Window`): the delivery is then not complete, and the
    reply check fails it (:func:`check_reply`), so it is made again.
    """
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for entry, kind, offset in plan:
            try:
                _add(tar, entry, kind, offset, failures)
            except OSError as exc:
                failures.append(f"cannot send {entry.path}: {exc.strerror or exc}")
            # ``tarfile`` keeps every member it wrote, stream mode included; nothing here
            # reads them back, and the tree may be any size.
            tar.members.clear()


def _same_file(entry: Entry, fd: int, now: os.stat_result, kind, offset: int) -> bool:
    """Whether the file opened on *fd* to be sent is the one the decision was made on.

    A file sent whole is sent as it is now, so any regular file will do. One held or sent
    from an offset was decided on the bytes the target holds of it: it must be the same
    file, and when its modification time moved, those bytes are read again from *fd* and
    must still be the ones compared -- a file replaced, or rewritten at any size, would
    otherwise land as bytes the pod never held.
    """
    if not stat.S_ISREG(now.st_mode):
        return False
    if kind == WHOLE:
        return True
    walked = entry.st
    if (now.st_dev, now.st_ino) != (walked.st_dev, walked.st_ino):
        return False
    if now.st_mtime_ns == walked.st_mtime_ns:
        return True
    length = walked.st_size if kind == HELD else offset
    if entry.compared is None or now.st_size < length:
        return False
    hasher = hashlib.sha256()
    done = 0
    while done < length:
        chunk = os.pread(fd, min(_CHUNK, length - done), done)
        if not chunk:
            return False
        hasher.update(chunk)
        done += len(chunk)
    return hasher.hexdigest() == entry.compared


def _add(tar, entry: Entry, kind, offset: int, failures: "list[str]") -> None:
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
        fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as fh:
            now = os.fstat(fd)
            if not _same_file(entry, fd, now, kind, offset):
                failures.append(f"{entry.path} was replaced or rewritten before it was sent")
                return
            size = now.st_size
            if kind == HELD:
                if size < entry.st.st_size:
                    failures.append(f"{entry.path} shrank before it was sent")
                    return
                if size == entry.st.st_size:
                    return
                # Held as it was at the check, and grown since: what it gained goes.
                kind, offset = TAIL, entry.st.st_size
            if kind == TAIL:
                if size < offset:
                    failures.append(f"{entry.path} shrank before it was sent")
                    return
                info.pax_headers = {OFFSET_HEADER: str(offset)}
                fh.seek(offset)
                size -= offset
            info.size = size
            tar.addfile(info, _Window(fh, size, entry.path, failures))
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


#: What the sender writes to its status file once it has sent everything it planned.
SENT = "sent"


def check_reply(text: str, status: str = SENT) -> int:
    """``0`` when the sender sent all it planned (*status*) and *text* is the data plane's
    answer to its ``PUT`` naming no resync; else ``1``.

    The sender's *status* comes first: a tar it finished without a file it meant to send --
    one that vanished, shrank or could not be read -- is a body the data plane takes
    whole, and only this check can fail the delivery for it, in a shell with ``pipefail``
    or without. A resync is a range the data plane did not append, because its copy no
    longer ends where the check found it: the file is short there, and only another
    delivery repairs it. An answer that is not one -- empty, because the ``PUT`` failed, or
    not JSON -- is a delivery not known to have landed. Each fails, saying why.
    """
    if status.strip() != SENT:
        log(f"ERROR: the sender did not send all of the tree: {status.strip() or 'it stopped'}; "
            f"delivering again")
        return 1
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
    if argv[:1] == ["--check-reply"]:
        # The answer first: it arrives only once the sender's body has ended, which is after
        # the sender wrote its status.
        reply = sys.stdin.read()
        status = ""
        if argv[1:2] == ["--status"] and len(argv) == 3:
            try:
                with open(argv[2], encoding="utf-8") as fh:
                    status = fh.read()
            except OSError:
                pass
        return check_reply(reply, status)
    parser = argparse.ArgumentParser(
        description="Write a tar of what the data plane does not hold of a tree to stdout.")
    parser.add_argument("src", help="the tree to deliver")
    parser.add_argument("route", help="the data-plane route after the data prefix")
    parser.add_argument("--keep-name", action="store_true",
                        help="name the members <basename of src>/..., not ./...")
    parser.add_argument("--status", default="",
                        help="where to write whether all of the tree was sent, for "
                             "--check-reply to read")
    args = parser.parse_args(argv)

    failures: "list[str]" = []
    try:
        members, counts = _plan_tree(args, failures)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        failures.append(f"cannot deliver {args.src}: {exc}")
        members, counts = [], None
    write_tar(members, _Unclosed(sys.stdout.buffer), failures)
    if counts is not None:
        log(summary(counts))
    for failure in failures:
        log(f"ERROR: {failure}")
    # Before the body ends: the answer to the PUT, which the reply check waits for before
    # it reads this, comes only once the data plane has read the whole body.
    if args.status:
        with open(args.status, "w", encoding="utf-8") as fh:
            fh.write(SENT if not failures else "; ".join(failures[:5]))
    sys.stdout.buffer.close()
    return 1 if failures else 0


class _Unclosed:
    """*out* for ``tarfile``'s stream mode, which closes what it writes to: flushed, kept
    open, so the body ends only once the sender has said whether it sent everything."""

    def __init__(self, out):
        self._out = out

    def write(self, data) -> int:
        return self._out.write(data)

    def flush(self) -> None:
        self._out.flush()

    def close(self) -> None:
        self._out.flush()


def _unchecked(walked: list, walking, counts: dict, failures: "list[str]"):
    """The paths *walked* so far and the rest of *walking*, planned whole as they come and
    counted into *counts* as they are. *walked* is emptied as it is sent, so no more than
    it is ever held; a walk that breaks ends the plan and is added to *failures*."""
    def entries():
        walked.reverse()
        while walked:
            yield walked.pop()
        yield from walking

    try:
        for entry in entries():
            if not entry.regular:
                yield entry, None, 0
                continue
            counts[WHOLE][0] += 1
            counts[WHOLE][1] += entry.st.st_size
            yield entry, WHOLE, 0
    except Exception as exc:  # pylint: disable=broad-exception-caught
        failures.append(f"cannot walk the rest of the tree: {exc}")


def _plan_tree(args, failures: "list[str]"):
    """Walk the tree, ask the data plane, and decide what to send: ``(members, counts)``.

    A tree of more than :data:`CHECK_LIMIT` paths is not asked about: its members
    are every path whole, yielded as the walk goes on, and *counts* fill as they are sent.
    """
    src = os.path.abspath(args.src)
    prefix = os.path.basename(os.path.normpath(src)) if args.keep_name else "."
    walking = iter_walk(src, prefix, failures)
    entries = []
    for entry in walking:
        entries.append(entry)
        if len(entries) > CHECK_LIMIT:
            log(f"WARNING: more than {CHECK_LIMIT} paths; sending every file whole, unchecked")
            counts = {HELD: [0, 0], TAIL: [0, 0], WHOLE: [0, 0]}
            return _unchecked(entries, walking, counts, failures), counts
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
    return plan(entries, reply)


if __name__ == "__main__":
    sys.exit(main())
