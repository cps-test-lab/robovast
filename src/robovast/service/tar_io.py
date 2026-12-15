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

"""Extract a tar stream into a tree, refusing what must not land there.

The data plane's writing half. A pod delivers what it produced as one tar stream, and this
is what puts it on disk: member by member, as the bytes arrive, so a gigabyte of rosbags
never sits in memory and a stream that stops halfway leaves no half-written file behind.

Three refusals, each because the alternative writes somewhere or something the caller did
not ask for:

* **A member that leaves the tree.** ``..``, an absolute name, or a symlink whose target
  resolves outside *dest_root*. The same confinement every caller-supplied path gets
  (:mod:`robovast.client.safe_path`); a tar is a caller-supplied path per member.
* **A hard link or a device.** A hard link into the tree is a second name for a file the
  tree already has, which is what a symlink is for; one to a file outside it is an escape.
  Neither has a use in campaign output.
* **A name the caller may not write.** Given per call as *deny*: the campaign's own
  store, which the driver holds open, and the directories the service writes the
  campaign's records into. Judged by where the member lands with the tree's symlinks
  followed, so a link into a directory is not a way around it.

Refused members are named in the result rather than raised on: a pod's output is many
files, and one it may not write is not a reason to lose the rest.

A regular-file member carries its file whole, unless it carries the pax header
:data:`OFFSET_HEADER`: then it holds the bytes ``[offset, offset + size)`` of that file and
extends it (:func:`_append_range`). That is how a pod ships the growth of a log or a line
file while it runs, without sending what the tree already has.

A whole member is compared with the file the tree already has as it streams in, before
anything is written (:func:`_place_whole`): a file held byte for byte is left untouched --
no write, no change event, no reader disturbed -- a growing file (:func:`grows`) the tree
holds a prefix of is extended by the rest, and any other difference is written through
:data:`INCOMING_SUFFIX` and renamed. The same rule serves every sender, one that asked
first and one that did not.

:func:`held` answers the question a sender asks before it delivers: for each of its files,
how much of it the tree already holds, as the SHA-256 of the copy here. It reads the copy
itself and nothing a sender remembers, so what a delivery leaves out is decided by what the
tree has.
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import queue
import stat
import tarfile
from pathlib import Path

from robovast.client.safe_path import UnsafePathError, check_relative, is_inside

logger = logging.getLogger(__name__)

#: Suffix a regular file is written under until it is complete, then renamed into place.
#: A reader of the tree sees either nothing or the whole file, never a prefix -- and a
#: stream that dies mid-member leaves a file with this suffix, which a sweep can name.
INCOMING_SUFFIX = ".robovast-incoming"

#: What every extraction refuses: the campaign's own SQLite store and its journal. The
#: driver holds it open for the campaign's whole life, and a pod has nothing to say in it.
DENY_ALWAYS = ("campaign.db", "campaign.db-journal", "campaign.db-wal", "campaign.db-shm")

#: Pax header naming the byte offset a regular-file member's data starts at in its file.
#: Its value is a non-negative decimal integer; anything else refuses the member.
OFFSET_HEADER = "ROBOVAST.offset"

#: Read size for the loop-to-thread bridge, and the bound on how much of an upload waits
#: in memory between the two.
_CHUNK = 64 * 1024
_QUEUE_CHUNKS = 64


class Extracted:
    """What one extraction wrote and refused."""

    def __init__(self):
        self.files = 0
        self.bytes = 0
        self.refused: list[str] = []
        #: Campaign-relative paths of offset members whose range did not start where the
        #: file here ends; nothing of them was written, the sender sends each whole.
        self.resync: list[str] = []
        #: Whole members the tree already held byte for byte, and their bytes: received,
        #: compared, and not written.
        self.held_files = 0
        self.held_bytes = 0


def extract_stream(stream, dest_root, *, deny=()) -> Extracted:
    """Extract the tar read from *stream* under *dest_root*; return what happened.

    *stream* is any binary file-like with ``read``; gzip or plain is detected from the
    bytes (``r|*``). *deny* is a set of campaign-relative names, names of files under
    any directory (a bare file name), or directories ending in ``/`` (the directory and
    everything under it), that are refused on top of :data:`DENY_ALWAYS`.

    Members are written in stream order and the last one wins, which is how several
    containers of one pod, each contributing its own files to a shared tree, resolve.
    A member carrying :data:`OFFSET_HEADER` extends its file instead of replacing it:
    appended when the file ends at the offset, skipped when it already holds the whole
    range, and otherwise left untouched and named in :attr:`Extracted.resync`. A whole
    member the tree already holds is compared and not written (:func:`_place_whole`).
    """
    root = Path(dest_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    denied, denied_dirs = _deny_sets(deny)
    out = Extracted()
    with tarfile.open(fileobj=stream, mode="r|*") as tar:
        for member in tar:
            rel = _member_rel(member.name)
            if rel is None:
                continue
            if rel == "":
                continue  # the tree itself (``./``)
            target = _landing(root, rel, denied, denied_dirs)
            if target is None:
                out.refused.append(member.name)
                continue
            try:
                _place(tar, member, rel, root, target, out)
            except (FileExistsError, NotADirectoryError):
                # A file or a dangling symlink where a directory is needed refuses this
                # member only; an error of the disk itself still ends the extraction.
                out.refused.append(member.name)
    return out


def _deny_sets(deny) -> "tuple[frozenset, tuple]":
    denied = frozenset(DENY_ALWAYS) | frozenset(d for d in deny or () if not d.endswith("/"))
    return denied, tuple(d for d in deny or () if d.endswith("/"))


def _landing(root: Path, rel: str, denied, denied_dirs) -> "Path | None":
    """Where *rel* lands under *root*, or ``None`` when it may not: a path leaving the
    tree, through a symlink or by its spelling, or a denied name."""
    try:
        check_relative(rel)
    except UnsafePathError:
        return None
    target = root / rel
    parent = target.parent.resolve()
    if _escapes(root, parent):
        return None
    # A symlink already in the tree is a second name for a directory.
    landing = (parent / target.name).relative_to(root).as_posix()
    if (landing in denied or target.name in denied
            or (landing + "/").startswith(denied_dirs)):
        return None
    return target


def grows(rel: str) -> bool:
    """Whether *rel* names a file that grows while a run lasts -- a log, a line file, a
    bag -- and so is extended in place by the bytes it lacks.

    The file agent's own rule (:func:`robovast.execution.data.file_agent.shipped_as`): those
    files are read while they grow, as a prefix of what they will be. Every other file is
    only ever replaced: what it lacks is added to a copy under :data:`INCOMING_SUFFIX`
    that is renamed into place, so a reader never finds one cut short under its name.
    """
    from robovast.execution.data.file_agent import (  # pylint: disable=import-outside-toplevel
        BYTES, LINES, shipped_as)
    return shipped_as(rel) in (LINES, BYTES)


def held(dest_root, files, *, deny=()) -> "list[dict]":
    """What the tree under *dest_root* holds of each ``{"path", "size"}`` in *files*.

    One ``{"path", "size", "sha256"}`` per file whose copy here is a regular file no
    longer than the sender's (*size*): ``size`` is the copy's, and ``sha256`` the digest of
    its bytes, read from the copy now. The sender compares it with as many of its own
    bytes, and sends nothing of a file held whole and only the rest of one held in part.
    Every other path is left out of the answer, and a sender sends a file left out whole:
    no copy, a longer one, another kind of file, a path a delivery may not write (the same
    refusals as :func:`extract_stream`), and a copy that could not be read. A failed read
    is never an answer.
    """
    root = Path(dest_root).resolve()
    denied, denied_dirs = _deny_sets(deny)
    answer = []
    for entry in files:
        rel = _member_rel(entry["path"])
        size = entry["size"]
        if not rel:
            continue
        target = _landing(root, rel, denied, denied_dirs)
        if target is None:
            continue
        try:
            digest = _digest(target, size)
        except OSError as exc:
            logger.warning("cannot read %s to compare it: %s", target, exc)
            continue
        if digest is not None:
            answer.append({"path": entry["path"], "size": digest[0], "sha256": digest[1]})
    return answer


def _digest(target: Path, size: int) -> "tuple[int, str] | None":
    """``(length, sha256)`` of the copy at *target*, or ``None`` when a sender of *size*
    bytes cannot build on it."""
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if not os.path.lexists(target) or os.path.islink(target):
            return None  # a symlink is another kind of file: the sender sends it whole
        raise exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        length = st.st_size
        if length > size:
            return None
        hasher = hashlib.sha256()
        left = length
        while left:
            chunk = os.read(fd, min(_CHUNK * 16, left))
            if not chunk:
                return None  # cut short while it was read: no answer, not a wrong one
            hasher.update(chunk)
            left -= len(chunk)
    finally:
        os.close(fd)
    return length, hasher.hexdigest()


def _place(tar: tarfile.TarFile, member: tarfile.TarInfo, rel: str, root: Path,
           target: Path, out: Extracted) -> None:
    """Write one member, already confined and allowed, at *target*; count it in *out*."""
    if member.isdir():
        target.mkdir(parents=True, exist_ok=True)
        _chmod(target, member.mode | 0o700)
    elif member.issym():
        if _escapes(root, (target.parent / member.linkname)):
            out.refused.append(member.name)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        _replace_with_symlink(target, member.linkname)
    elif member.isfile() and OFFSET_HEADER in member.pax_headers:
        offset = _offset_of(member)
        if offset is None:
            out.refused.append(member.name)
            return
        source = tar.extractfile(member)
        if source is None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        outcome = _append_range(target, source, offset, member.size, member.mode,
                                in_place=grows(rel))
        if outcome == _APPENDED:
            out.files += 1
            out.bytes += member.size
        elif outcome == _RESYNC:
            out.resync.append(rel)
    elif member.isfile():
        source = tar.extractfile(member)
        if source is None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        written = _place_whole(target, source, member.size, member.mode, rel)
        if written:
            out.files += 1
            out.bytes += written
        else:
            out.held_files += 1
        out.held_bytes += member.size - written
    else:
        # Hard links, devices, FIFOs: nothing campaign output has a use for.
        out.refused.append(member.name)


def _member_rel(name: str) -> "str | None":
    """A member's name as a relative path, ``""`` for the root, ``None`` for nothing."""
    name = name.strip("/")
    if name in ("", "."):
        return ""
    if name.startswith("./"):
        name = name[2:]
    return name or ""


def _escapes(root: Path, path: Path) -> bool:
    """Whether *path*, with the symlinks that already exist under *root* followed, leaves it."""
    return not is_inside(root, path)


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode & 0o7777)
    except OSError:
        pass


def _replace_with_symlink(target: Path, linkname: str) -> None:
    if target.is_symlink() and os.readlink(target) == linkname:
        return  # held: made again, it would be a change to everyone watching the tree
    if target.is_symlink() or target.exists():
        if target.is_dir() and not target.is_symlink():
            # A directory where a link should be is a shape conflict, not a file to
            # overwrite; leave it, the link's purpose (a `job` pointer) is served by the
            # directory holding the same names.
            return
        target.unlink()
    os.symlink(linkname, target)


_APPENDED = "appended"
_PRESENT = "present"
_RESYNC = "resync"


def _offset_of(member: tarfile.TarInfo) -> "int | None":
    """The member's :data:`OFFSET_HEADER` as an offset, ``None`` when it is not one."""
    value = member.pax_headers[OFFSET_HEADER]
    if not value.isascii() or not value.isdigit():
        return None
    return int(value)


def _append_range(target: Path, source, offset: int, size: int, mode: int,
                  *, in_place: bool = True) -> str:
    """Extend *target* by the range ``[offset, offset + size)`` read from *source*.

    Returns :data:`_APPENDED` when the file ended at *offset* (a missing file ends at 0)
    and the bytes were appended, :data:`_PRESENT` when it already holds the whole range,
    :data:`_RESYNC` when it does neither -- a gap, a file shorter or longer than a partial
    overlap, or something other than a regular file at the path -- and nothing was
    written. A directory at the path wins, as it does for a whole file.

    *in_place* -- a file that :func:`grows` -- is one open in append mode, with the size
    checked on the open descriptor under an exclusive lock held until the range is
    written: a concurrent reader sees the file grow, never a replaced or truncated one, no
    range copies the whole file, and two senders of one range append it once. Any other
    file is extended as a copy under :data:`INCOMING_SUFFIX`, renamed into place once the
    range is in it, so it is never found under its name holding part of the range.
    """
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISDIR(st.st_mode):
            return _PRESENT
        if not stat.S_ISREG(st.st_mode):
            return _RESYNC  # a symlink or a special file: the whole file replaces it
        if st.st_size >= offset + size:
            return _PRESENT
        if st.st_size != offset and not in_place:
            return _RESYNC  # in place, the end is judged under the lock: it may be moving
    elif offset != 0:
        return _RESYNC
    if not in_place:
        return _extend_copy(target, source, offset, size, mode)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(target, flags, (mode or 0o644) | 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        length = os.fstat(fd).st_size
        if length >= offset + size:
            return _PRESENT  # another sender appended the range while this one waited
        if length != offset:
            return _RESYNC  # another writer moved the end between the check and the open
        _copy_to_fd(source, fd, size)
    finally:
        os.close(fd)
    return _APPENDED


def _extend_copy(target: Path, source, offset: int, size: int, mode: int) -> str:
    """:func:`_append_range` for a file replaced, not grown: the copy's *offset* bytes and
    the range, under :data:`INCOMING_SUFFIX`, renamed into place."""
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        fd = None
    try:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)  # one sender of the range at a time
        if fd is not None and os.fstat(fd).st_size != offset:
            return _RESYNC
        if fd is None and offset != 0:
            return _RESYNC
        head = (fd, offset) if fd is not None else None
        _write_atomic(target, _Limited(source, size), mode, head=head)
    finally:
        if fd is not None:
            os.close(fd)
    return _APPENDED


class _Limited:
    """At most *size* bytes of *source*."""

    def __init__(self, source, size: int):
        self._source = source
        self._left = size

    def read(self, size: int = -1) -> bytes:
        if self._left <= 0:
            return b""
        data = self._source.read(self._left if size < 0 else min(size, self._left))
        self._left -= len(data)
        return data


def _place_whole(target: Path, source, size: int, mode: int, rel: str) -> int:
    """Put the whole member *source* of *size* bytes at *target*; return the bytes written.

    Compared with the regular file already there as the member streams in, chunk by
    chunk, and nothing is written while the two agree:

    * the same bytes: nothing is written (``0``), so the file raises no change event;
    * a copy that is a prefix of the member, for a file that :func:`grows`: the rest is
      appended in place, as a range would be, and a reader sees the file grow;
    * anything else -- a difference, a copy longer than the member, a prefix of a file
      that does not grow, no regular file at all: the member is written through
      :data:`INCOMING_SUFFIX` and renamed, its agreeing prefix taken from the copy.
    """
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        fd = None  # nothing to compare with -- or nothing readable: written whole
    if fd is None:
        _write_atomic(target, source, mode)
        return size
    try:
        st = os.fstat(fd)
        length = st.st_size
        if not stat.S_ISREG(st.st_mode) or length > size:
            _write_atomic(target, source, mode)
            return size
        agreed = 0
        pending = b""
        while agreed < length:
            chunk = source.read(min(_CHUNK, length - agreed))
            if not chunk:
                break  # the stream ended early; tarfile raises on the short member
            if os.pread(fd, len(chunk), agreed) != chunk:
                pending = chunk
                break
            agreed += len(chunk)
        if not pending and agreed == size:
            return 0
        if (not pending and agreed == length and grows(rel)
                and _append_rest(target, source, st, size - length)):
            return size - length
        _write_atomic(target, source, mode, head=(fd, agreed), pending=pending)
        return size
    finally:
        os.close(fd)


def _append_rest(target: Path, source, compared: os.stat_result, size: int) -> bool:
    """Append *size* bytes of *source* to *target* if it is still the file that was
    compared (*compared*: same device and inode) and still ends where it did, checked and
    written under the exclusive lock :func:`_append_range` takes."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        fd = os.open(target, flags)
    except OSError:
        return False  # gone, or no longer a file to append to: written whole instead
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (compared.st_dev, compared.st_ino):
            return False  # replaced since the comparison: what was compared is not this
        if st.st_size != compared.st_size:
            return False  # another writer moved the end since the comparison
        _copy_to_fd(source, fd, size)
    finally:
        os.close(fd)
    return True


def _copy_to_fd(source, fd: int, size: int) -> None:
    remaining = size
    while remaining > 0:
        chunk = source.read(min(_CHUNK, remaining))
        if not chunk:
            break
        view = memoryview(chunk)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        remaining -= len(chunk)


def _write_atomic(target: Path, source, mode: int, *, head=None, pending: bytes = b"") -> None:
    """Write *source* to ``target`` through :data:`INCOMING_SUFFIX` and rename into place.

    *head* is ``(fd, n)``: the member's first *n* bytes, already read from *source* and
    found equal, are copied from that descriptor; *pending* is what was read after them.
    """
    incoming = target.with_name(target.name + INCOMING_SUFFIX)
    try:
        with open(incoming, "wb") as fh:
            if head is not None:
                fd, n = head
                copied = 0
                while copied < n:
                    chunk = os.pread(fd, min(_CHUNK, n - copied), copied)
                    if not chunk:
                        raise OSError(f"{target} shrank while it was compared")
                    fh.write(chunk)
                    copied += len(chunk)
            fh.write(pending)
            while True:
                chunk = source.read(_CHUNK)
                if not chunk:
                    break
                fh.write(chunk)
        # The member's mode, always: the executable bit is what the tar carries it for,
        # and a run's own permissions are part of what it produced.
        _chmod(incoming, (mode or 0o644) | 0o600)
        if target.is_dir() and not target.is_symlink():
            # A file arriving where a directory stands: the directory wins, as it would
            # under a mirror that never deletes.
            incoming.unlink()
            return
        os.replace(incoming, target)
    except BaseException:
        try:
            incoming.unlink()
        except OSError:
            pass
        raise


def sweep_incoming(tree) -> int:
    """Remove every :data:`INCOMING_SUFFIX` leftover under *tree*; return how many.

    A stream that stopped mid-member leaves exactly one; a resume, a finish or a delete
    is where it is worth clearing.
    """
    removed = 0
    for path in Path(tree).rglob(f"*{INCOMING_SUFFIX}"):
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


class StreamReader:
    """A blocking, file-like reader over chunks another thread (the event loop) pushes.

    The upload route reads the request body on the event loop and hands each chunk to
    :meth:`push`; :func:`extract_stream` runs on a worker thread and pulls them through
    :meth:`read`. The queue is bounded, so a slow disk holds the socket back rather than
    the whole body piling up in memory.
    """

    def __init__(self, max_chunks: int = _QUEUE_CHUNKS):
        self._queue: "queue.Queue[bytes | None]" = queue.Queue(maxsize=max_chunks)
        self._buffer = b""
        self._eof = False

    def push(self, chunk: bytes) -> None:
        if chunk:
            self._queue.put(chunk)

    def finish(self) -> None:
        """No more chunks: the body ended, or the connection did."""
        self._queue.put(None)

    def read(self, size: int = -1) -> bytes:
        while not self._eof and (size < 0 or len(self._buffer) < size):
            chunk = self._queue.get()
            if chunk is None:
                self._eof = True
                break
            self._buffer += chunk
        if size < 0:
            out, self._buffer = self._buffer, b""
            return out
        out, self._buffer = self._buffer[:size], self._buffer[size:]
        return out
