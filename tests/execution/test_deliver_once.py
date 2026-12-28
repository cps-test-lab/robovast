# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A run's results are sent and written once: the file agent's ranges while it runs, and at
its end only what the campaign does not hold.

The pod's side runs as it does in a pod -- the file agent, then the uploader's rendered
script with the real ``curl`` and ``python3`` -- against the data plane's
:class:`~robovast.service.data_app.DataPlane` served over loopback HTTP by a small server
here, which counts the bytes each request carries. The bytes the data plane writes are the
``wchar`` of the thread that extracts each upload (``/proc/thread-self/io``): every write the
extraction makes, counted by the kernel rather than by the code under test.
"""

import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

import pytest

from robovast.common.execution import DELIVER_SCRIPT
from robovast.execution.cluster_execution import pod_access, pod_upload
from robovast.execution.cluster_execution.pod_upload import uploader_script
from robovast.execution.data import file_agent
from robovast.service.data_app import SERVICE_OWNED, DataPlane, _is_unreadable_upload

CAMPAIGN = "camp-2026-01-01-000000"
TOKEN = "t0ken"
MIB = 1 << 20

pytestmark = [
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/thread-self/io is Linux"),
    pytest.mark.skipif(shutil.which("curl") is None, reason="the uploader runs curl"),
    pytest.mark.skipif(
        subprocess.run(["sh", "-c", "set -o pipefail"], capture_output=True,
                       check=False).returncode != 0,
        reason="the uploader sets pipefail, which this host's sh lacks (the sidecar's has it)"),
]


class _Chunked:
    """The body of a chunked request as a binary reader, cut after *cut* bytes when set."""

    def __init__(self, rfile, cut=None, on_first_byte=None, after=1):
        self._rfile = rfile
        self._on_first_byte = on_first_byte
        self._after = after
        self._left = 0
        self._eof = False
        self._cut = cut
        self.count = 0

    def read(self, size=-1):
        out = b""
        while not self._eof and (size < 0 or len(out) < size):
            if self._cut is not None and self.count >= self._cut:
                return out
            if self._left == 0:
                line = self._rfile.readline().strip()
                self._left = int(line.split(b";")[0], 16)
                if self._left == 0:
                    self._rfile.readline()
                    self._eof = True
                    break
            want = self._left if size < 0 else min(self._left, size - len(out))
            if self._cut is not None:
                want = min(want, self._cut - self.count)
            data = self._rfile.read(want)
            out += data
            self.count += len(data)
            if self._on_first_byte is not None and self.count >= self._after:
                self._on_first_byte()
                self._on_first_byte = None
            self._left -= len(data)
            if self._left == 0:
                self._rfile.readline()
        return out


class Plane:
    """The data plane over loopback HTTP, and what each request carried."""

    def __init__(self, root: Path):
        self.root = root
        self.plane = DataPlane(root)
        self.sent = {"POST": 0, "PUT": 0}
        self.puts = 0
        #: Bytes the extraction threads wrote.
        self.written = 0
        #: A body to answer every ``POST`` with instead of the data plane's answer.
        self.answer_override = None
        #: Stop reading the first ``PUT`` after this many bytes and answer 503.
        self.cut_first_put_at = None
        #: Answer every ``PUT`` with this status without reading it.
        self.refuse_puts = None
        #: Called once, when the first ``PUT``'s body begins -- which the sender writes only
        #: after its check: what moves the campaign's copy between the check and the
        #: delivery, as the file agent's drain does.
        self.before_first_put = None
        #: How many bytes of that body are read before it is called.
        self.before_first_put_after = 1
        #: Called once, when the first check arrives: after the sender walked its tree and
        #: before it writes anything of it.
        self.on_check = None
        plane = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def _reply(self, status, payload):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _route(self):
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return None
                prefix = f"/data/campaigns/{CAMPAIGN}/outputs"
                return "campaign" if self.path == prefix else None

            def do_POST(self):  # noqa: N802  # pylint: disable=invalid-name
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                plane.sent["POST"] += length
                if self._route() is None:
                    return self._reply(403, {"detail": "no"})
                hook, plane.on_check = plane.on_check, None
                if hook is not None:
                    hook()
                if plane.answer_override is not None:
                    return self._reply(200, plane.answer_override)
                held = getattr(plane.plane, "campaign_outputs_held", None)
                if held is None:
                    return self._reply(405, {"detail": "Method Not Allowed"})
                from robovast.service.interface import \
                    HeldQuery  # pylint: disable=import-outside-toplevel
                answer = held(CAMPAIGN, HeldQuery.model_validate_json(body))
                return self._reply(200, answer.model_dump())

            def do_PUT(self):  # noqa: N802  # pylint: disable=invalid-name
                plane.puts += 1
                if self._route() is None:
                    return self._reply(403, {"detail": "no"})
                if plane.refuse_puts is not None:
                    return self._reply(plane.refuse_puts, {"detail": "refused"})
                cut = plane.cut_first_put_at if plane.puts == 1 else None
                hook = plane.before_first_put if plane.puts == 1 else None
                reader = _Chunked(self.rfile, cut, hook, plane.before_first_put_after)
                before = _wchar()
                try:
                    result = plane.plane.ingest_campaign_outputs(CAMPAIGN, reader)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    plane.sent["PUT"] += reader.count
                    plane.written += _wchar() - before
                    if cut is not None:
                        # The connection dropped mid-body: no answer at all.
                        self.close_connection = True
                        self.wfile.flush()
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return None
                    # What the data plane's route answers (``data_app._ingest``).
                    status = 400 if _is_unreadable_upload(exc) else 500
                    return self._reply(status, {"detail": str(exc)})
                plane.written += _wchar() - before
                plane.sent["PUT"] += reader.count
                return self._reply(200, result.model_dump())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/data"

    @property
    def campaign(self) -> Path:
        return self.root / CAMPAIGN

    def reset(self):
        self.sent = {"POST": 0, "PUT": 0}
        self.puts = 0
        self.written = 0

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(name="plane")
def _plane(tmp_path):
    root = tmp_path / "results"
    (root / CAMPAIGN).mkdir(parents=True)
    served = Plane(root)
    yield served
    served.close()


class Pod:
    """A pod's ``/out`` and ``/ipc``, its file agent, and its uploader."""

    def __init__(self, tmp_path, plane: Plane):
        self.out = tmp_path / "out"
        self.ipc = tmp_path / "ipc"
        self.config = tmp_path / "config"
        for d in (self.out, self.ipc, self.config):
            d.mkdir()
        # What the pod's fetch of its inputs lands from the campaign's _transient/.
        shutil.copy2(str(files("robovast.execution.data").joinpath(DELIVER_SCRIPT)),
                     self.config / DELIVER_SCRIPT)
        self.plane = plane
        self.agent = self.new_agent()

    def new_agent(self):
        return file_agent.Agent(str(self.out), str(self.ipc / file_agent.STATE_FILE),
                                file_agent.http_transport(self.plane.url, CAMPAIGN, TOKEN))

    def write(self, rel, data: bytes, mode="wb"):
        path = self.out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, mode) as fh:
            fh.write(data)
        return path

    def ship(self, agent=None, *, final=False):
        """What the agent would deliver now: a scan and one delivery, or its final drain."""
        agent = agent or self.agent
        agent.scan()
        if final:
            assert file_agent.drain(agent)
        else:
            assert agent.deliver()

    def env(self):
        return {**os.environ,
                "ROBOVAST_DATA_URL": self.plane.url, "ROBOVAST_TOKEN": TOKEN,
                pod_upload.IPC_DIR_ENV: str(self.ipc), pod_upload.OUT_DIR_ENV: str(self.out),
                pod_upload.CONFIG_DIR_ENV: str(self.config)}

    def start_uploader(self, *, attempts=1, wait_for=()):
        script = uploader_script(CAMPAIGN, list(wait_for), grace_s=1, attempts=attempts,
                                 backoff_s=0)
        return subprocess.Popen(["sh", "-c", script], env=self.env(), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)

    def run_end(self, *, attempts=1):
        """The run-end delivery: the markers, then the uploader. ``(rc, output, written)``
        with *written* the bytes the data plane wrote meanwhile."""
        (self.ipc / "done.main").touch()
        (self.ipc / "done.agent").touch()
        self.plane.reset()
        proc = self.start_uploader(attempts=attempts)
        out, _ = proc.communicate(timeout=60)
        return proc.returncode, out, self.plane.written


def _wchar() -> int:
    """The bytes the calling thread has passed to ``write`` so far."""
    with open("/proc/thread-self/io", encoding="ascii") as fh:
        for line in fh:
            key, value = line.split(":")
            if key == "wchar":
                return int(value)
    raise AssertionError("no wchar in /proc/self/io")


def _tree(root: Path) -> dict:
    """Every regular file and symlink under *root*: ``{rel: sha256 | '-> target'}``."""
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            out[rel] = "-> " + os.readlink(path)
        elif path.is_file():
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _complete(pod: Pod):
    """The campaign's copy of every file equals the pod's ``/out`` byte for byte."""
    mine = _tree(pod.out)
    theirs = {rel: digest for rel, digest in _tree(pod.plane.campaign).items() if rel in mine}
    assert theirs == mine
    assert not list(pod.plane.campaign.rglob("*.robovast-incoming"))


@pytest.fixture(name="pod")
def _pod(tmp_path, plane):
    return Pod(tmp_path, plane)


BAG = "cfg/0/rosbag2/rosbag2_0.mcap"
LOG = "cfg/0/logs/system.log"
XML = "cfg/0/test.xml"


def _a_run(pod: Pod, bag_mib: int = 4):
    """A run whose bag grows while it runs, a log, and a result file the agent never ships."""
    pod.write(BAG, os.urandom(bag_mib * MIB))
    pod.write(LOG, b"started\n")
    pod.ship()
    pod.write(BAG, os.urandom(bag_mib * MIB), "ab")
    pod.write(LOG, b"running\n" * 1000, "ab")
    pod.write(XML, b"<testsuite tests='1'/>\n" * 100)


# -- once ---------------------------------------------------------------------------------

def test_a_run_end_sends_and_writes_only_what_the_campaign_does_not_hold(pod):
    """The agent delivered the bag in full while the run lasted; at its end the uploader sends
    the result file it never shipped and nothing of the bag, and the data plane writes no
    more than that."""
    _a_run(pod)
    pod.ship(final=True)
    rc, out, written = pod.run_end()
    assert rc == 0, out
    _complete(pod)
    unheld = (pod.out / XML).stat().st_size
    assert pod.plane.sent["PUT"] < unheld + 64 * 1024, out
    assert written < unheld + 64 * 1024, out
    assert "1 whole" in out and "held" in out, out


def test_a_bag_the_agent_fell_behind_on_sends_and_writes_only_its_tail(pod):
    """What the bag gained after the agent's last delivery is the only part of it sent."""
    _a_run(pod)
    pod.ship(final=True)
    pod.write(BAG, os.urandom(2 * MIB), "ab")
    rc, out, written = pod.run_end()
    assert rc == 0, out
    _complete(pod)
    unheld = 2 * MIB + (pod.out / XML).stat().st_size
    assert pod.plane.sent["PUT"] < unheld + 64 * 1024, out
    assert written < unheld + 64 * 1024, out
    assert "1 extended" in out, out


# -- complete, still ----------------------------------------------------------------------

def test_a_line_files_last_line_without_a_newline_arrives(pod):
    pod.write(LOG, b"one\ntwo\npartial")
    pod.ship()
    assert (pod.plane.campaign / LOG).read_bytes() == b"one\ntwo\n"
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    _complete(pod)


def test_a_file_rewritten_in_place_after_its_last_range_arrives(pod):
    path = pod.write(LOG, b"a" * 4096 + b"\n")
    pod.ship(final=True)
    with open(path, "r+b") as fh:
        fh.seek(100)
        fh.write(b"b" * 100)
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    _complete(pod)


def test_a_truncated_file_arrives_and_a_reader_of_the_old_one_keeps_it(pod):
    path = pod.write(BAG, os.urandom(MIB))
    pod.ship(final=True)
    held_open = open(pod.plane.campaign / BAG, "rb")  # pylint: disable=consider-using-with
    try:
        with open(path, "r+b") as fh:
            fh.truncate(1000)
        rc, out, _ = pod.run_end()
        assert rc == 0, out
        _complete(pod)
        assert len(held_open.read()) == MIB  # never shorter for whoever had it
    finally:
        held_open.close()


def test_a_file_the_agent_never_ships_arrives(pod):
    pod.write(XML, b"<testsuite/>\n")
    pod.write("cfg/0/scenario.osc", b"scenario\n")
    os.symlink("0", pod.out / "cfg" / "latest")
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    _complete(pod)


def test_a_resync_arrives(pod):
    """The campaign's copy no longer continues where the agent's offset says."""
    pod.write(LOG, b"one\n")
    pod.ship()
    (pod.plane.campaign / LOG).write_bytes(b"something else entirely\n")
    pod.write(LOG, b"two\n", "ab")
    pod.ship()
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    _complete(pod)


def test_an_agent_restart_arrives(pod):
    """An agent that lost its state starts over; the run end does not read that state."""
    pod.write(BAG, os.urandom(MIB))
    pod.ship()
    (pod.ipc / file_agent.STATE_FILE).unlink()
    pod.write(BAG, os.urandom(MIB), "ab")
    pod.ship(pod.new_agent())
    pod.write(BAG, os.urandom(MIB), "ab")
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    _complete(pod)


def test_a_run_end_retried_after_a_cut_off_attempt_arrives(pod):
    """The first attempt stops halfway through its body; the second re-checks and completes."""
    pod.write(BAG, os.urandom(MIB))
    pod.ship()
    pod.write(BAG, os.urandom(2 * MIB), "ab")
    pod.write(XML, os.urandom(MIB))
    pod.plane.cut_first_put_at = MIB
    rc, out, _ = pod.run_end(attempts=2)
    assert rc == 0, out
    assert pod.plane.puts == 2, out
    _complete(pod)


def test_the_termination_path_sends_only_what_the_campaign_does_not_hold(pod):
    _a_run(pod)
    pod.ship(final=True)
    pod.plane.reset()
    proc = pod.start_uploader(wait_for=["simulation"])
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 0, out
    assert "delivered on termination" in out
    _complete(pod)
    assert pod.plane.sent["PUT"] < (pod.out / XML).stat().st_size + 64 * 1024, out


def _a_copy_that_moves_before_the_put(pod: Pod):
    """The agent delivered half the bag; between the uploader's check and its PUT the copy
    gains a quarter more, so the tail the check asked for no longer continues it."""
    bag = os.urandom(4 * MIB)
    pod.write(BAG, bag[:2 * MIB])
    pod.ship(final=True)
    pod.write(BAG, bag[2 * MIB:], "ab")
    copy = pod.plane.campaign / BAG

    def the_agent_drains():
        with open(copy, "ab") as fh:
            fh.write(bag[2 * MIB:3 * MIB])
    pod.plane.before_first_put = the_agent_drains


def test_a_copy_that_moved_before_the_put_is_delivered_again(pod):
    _a_copy_that_moves_before_the_put(pod)
    rc, out, _ = pod.run_end(attempts=2)
    assert rc == 0, out
    assert pod.plane.puts == 2, out
    _complete(pod)


def test_a_copy_that_moved_on_the_termination_path_is_delivered_again(pod):
    _a_copy_that_moves_before_the_put(pod)
    pod.plane.reset()
    proc = pod.start_uploader(wait_for=["simulation"])
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 0, out
    assert "delivered on termination" in out
    _complete(pod)


def test_a_file_that_shrinks_while_it_is_sent_is_delivered_again(pod):
    """The body stays a tar the data plane reads -- never a cut-off one it refuses with a 4xx
    -- and the attempt fails, so the next one checks again and the copy ends complete."""
    path = pod.write("cfg/0/scenario.bin", os.urandom(16 * MIB))
    pod.plane.before_first_put = lambda: os.truncate(path, MIB)
    pod.plane.before_first_put_after = 2 * MIB  # the sender is well inside the file
    rc, out, _ = pod.run_end(attempts=2)
    assert rc == 0, out
    assert pod.plane.puts == 2, out
    _complete(pod)


def test_a_file_that_shrinks_on_the_termination_path_is_delivered_again(pod):
    path = pod.write("cfg/0/scenario.bin", os.urandom(16 * MIB))
    pod.plane.before_first_put = lambda: os.truncate(path, MIB)
    pod.plane.before_first_put_after = 2 * MIB
    proc = pod.start_uploader(wait_for=["simulation"])
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 0, out
    _complete(pod)


def test_a_file_that_vanishes_before_it_is_sent_fails_a_pipe_without_pipefail(pod):
    """The aux transfer and a table part run the delivery in a shell without pipefail: the
    sender's failure must still be the pipe's."""
    gone = pod.write("cfg/0/a.txt", b"a")
    pod.write("cfg/0/b.txt", b"b")
    pod.plane.on_check = gone.unlink
    command = pod_access.deliver_command(["python3", str(pod.config / DELIVER_SCRIPT)],
                                         str(pod.out), f"/campaigns/{CAMPAIGN}/outputs")
    proc = subprocess.run(["sh", "-c", command], env=pod.env(), capture_output=True,
                          text=True, timeout=60, check=False)
    assert proc.returncode != 0, proc.stderr
    assert pod.plane.puts == 1 and "a.txt" in proc.stderr, proc.stderr


def test_a_held_file_that_grew_after_the_check_sends_what_it_gained(pod):
    """On the termination path a file may still grow: what it gained after the check is sent
    rather than left out with the part that was held."""
    path = pod.write(BAG, os.urandom(MIB))
    pod.ship(final=True)
    pod.plane.on_check = lambda: path.open("ab").write(os.urandom(1000))
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    _complete(pod)


# -- fail loudly --------------------------------------------------------------------------

def test_a_copy_the_data_plane_cannot_read_is_sent_whole(pod):
    path = pod.write(XML, b"<testsuite/>\n")
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    copy = pod.plane.campaign / XML
    copy.chmod(0)
    try:
        path.write_bytes(b"<testsuite tests='2'/>\n")
        rc, out, _ = pod.run_end()
        assert rc == 0, out
        copy.chmod(0o644)
        _complete(pod)
    finally:
        copy.chmod(0o644)


@pytest.mark.parametrize("answer", [b"not json", b'{"files": 3}', b"[]",
                                    b'{"files": [{"path": "cfg/0/rosbag2/rosbag2_0.mcap"}]}'])
def test_a_malformed_answer_sends_every_file_whole(pod, answer):
    _a_run(pod, bag_mib=1)
    pod.ship(final=True)
    pod.plane.answer_override = answer
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    _complete(pod)
    assert pod.plane.sent["PUT"] >= (pod.out / BAG).stat().st_size, out
    if answer != b'{"files": [{"path": "cfg/0/rosbag2/rosbag2_0.mcap"}]}':
        assert "WARNING" in out and "sending every file whole" in out, out


def test_a_delivery_that_cannot_be_made_is_a_failed_container(pod):
    pod.write(XML, b"<testsuite/>\n")
    pod.plane.refuse_puts = 400
    rc, out, _ = pod.run_end()
    assert rc != 0, out


# -- a sender that did not ask ------------------------------------------------------------

def test_a_plain_tar_lands_and_rewrites_nothing_held(pod, tmp_path):
    _a_run(pod)
    pod.ship(final=True)
    bag = pod.plane.campaign / BAG
    before = bag.stat()
    body = tmp_path / "old.tar"
    subprocess.run(["tar", "-C", str(pod.out), "-cf", str(body), "."], check=True)
    pod.plane.reset()
    with open(body, "rb") as fh:
        result = pod.plane.plane.ingest_campaign_outputs(CAMPAIGN, fh)
    _complete(pod)
    after = bag.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert result.held_files >= 1 and result.held_bytes >= before.st_size


# -- inotify and readers ------------------------------------------------------------------

def test_a_file_left_untouched_raises_no_event_and_one_written_does(pod):
    _a_run(pod)
    pod.ship(final=True)
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    with file_agent.Inotify() as ino:
        ino.add_tree(str(pod.plane.campaign))
        rc, out, _ = pod.run_end()
        assert rc == 0, out
        assert ino.wait(0.5) == set(), out
        pod.write(BAG, os.urandom(1024), "ab")
        rc, out, _ = pod.run_end()
        assert rc == 0, out
        changed = ino.wait(2.0)
    assert str(pod.plane.campaign / BAG) in changed


def test_a_growing_file_grows_in_place_for_its_reader(pod):
    pod.write(BAG, os.urandom(MIB))
    pod.ship(final=True)
    before = (pod.plane.campaign / BAG).stat()
    pod.write(BAG, os.urandom(MIB), "ab")
    rc, out, _ = pod.run_end()
    assert rc == 0, out
    after = (pod.plane.campaign / BAG).stat()
    assert after.st_ino == before.st_ino and after.st_size == 2 * MIB
    _complete(pod)


def test_the_campaigns_own_records_are_not_answered_for(pod):
    """A pod asks about what it may not write and is told nothing of it."""
    (pod.plane.campaign / "_execution").mkdir()
    (pod.plane.campaign / "_execution" / "controller.log").write_text("the driver's\n")
    (pod.plane.campaign / "_search").mkdir()
    (pod.plane.campaign / "_search" / "speeds.parquet").write_text("scored")
    from robovast.service import tar_io  # pylint: disable=import-outside-toplevel
    answer = tar_io.held(pod.plane.campaign,
                         [{"path": "_execution/controller.log", "size": 100},
                          {"path": "_search/speeds.parquet", "size": 6},
                          {"path": "../x", "size": 1}], deny=SERVICE_OWNED)
    assert answer == []
