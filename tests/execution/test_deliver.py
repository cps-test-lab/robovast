# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""The sender of a delivery (``robovast.execution.data.deliver``): what it believes of the
data plane's answer, and what it sends.

An answer is evidence of what the target holds only where it is well formed and names what
was asked; everything else is sent whole. The whole pipeline against a served data plane is
in ``test_deliver_once.py``.
"""

import argparse
import ast
import hashlib
import io
import os
import shlex
import subprocess
import sys
import tarfile
from importlib.resources import files
from pathlib import Path

import pytest

from robovast.common import execution
from robovast.execution.cluster_execution import pod_access, pod_upload
from robovast.execution.data import deliver
from robovast.service import tar_io


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_the_names_the_script_states_are_the_ones_the_service_defines():
    assert deliver.DATA_URL_ENV == pod_access.DATA_URL_ENV
    assert deliver.TOKEN_ENV == pod_access.TOKEN_ENV
    assert deliver.OFFSET_HEADER == tar_io.OFFSET_HEADER


def test_the_script_is_standard_library_only():
    """It runs on the sidecar image, rendered into the command on its own."""
    source = files("robovast.execution.data").joinpath("deliver.py").read_text()
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import cannot resolve in the pod"
            imported.add(node.module.split(".")[0])
    assert imported <= set(sys.stdlib_module_names), imported - set(sys.stdlib_module_names)


def test_the_command_runs_the_shipped_file():
    """The sender reaches a pod as a file, as the file agent does; the command only names it."""
    command = pod_access.deliver_command(["python3", "/config/deliver.py"], "/w/out",
                                         "/campaigns/c/outputs")
    opening, sender = command.split("; ", 2)[:2]
    assert opening == "( status=$(mktemp) || exit 1"
    sender, _curl, check = command.split("; ")[1].split(" | ")
    assert shlex.split(sender) == ["python3", "/config/deliver.py", "/w/out",
                                   "/campaigns/c/outputs", "--status", "$status"]
    assert shlex.split(check) == ["python3", "/config/deliver.py", "--check-reply",
                                  "--status", "$status"]
    assert command.endswith('rc=$?; rm -f "$status"; exit "$rc" )')
    assert "import " not in command


def test_the_script_is_shipped_with_the_campaign_and_reserved_at_the_config_mount(tmp_path):
    assert execution.DELIVER_SCRIPT in execution.RESERVED_CONFIG_MOUNT_NAMES
    (tmp_path / "s.vast").write_text("version: 7\n", encoding="utf-8")
    (tmp_path / "s.osc").write_text("scenario x:\n    do serial:\n        wait elapsed(1s)\n",
                                    encoding="utf-8")
    out = tmp_path / "campaign"
    execution.prepare_campaign_configs(str(out), {
        "vast": str(tmp_path / "s.vast"), "scenario_file": str(tmp_path / "s.osc"),
        "configs": [{"name": "c1", "config": {}, "_config_block": {"name": "c1"},
                     "_read_files": []}], "execution": {"runs": 1}}, cluster=True)
    staged = out / "_transient" / execution.DELIVER_SCRIPT
    assert staged.read_bytes() == Path(deliver.__file__).read_bytes()


def test_a_sender_that_did_not_send_all_it_planned_fails_the_delivery(capsys):
    """Its tar is one the data plane takes, so the answer looks fine; the status says not."""
    reply = '{"files": 1, "resync": [], "refused": []}'
    assert deliver.check_reply(reply, "cfg/0/a.txt shrank while it was sent") == 1
    assert deliver.check_reply(reply, "") == 1  # it stopped before it could say
    assert "did not send all of the tree" in capsys.readouterr().err


def test_a_file_that_shrinks_is_padded_so_the_tar_stays_whole(tmp_path):
    """A header announced 100 bytes and the file holds 10: the member is filled to 100, so
    the tar stays aligned, and the shortfall is a failure."""
    path = tmp_path / "a.bin"
    path.write_bytes(b"x" * 10)
    failures = []
    with open(path, "rb") as fh:
        window = deliver._Window(fh, 100, str(path), failures)  # pylint: disable=protected-access
        data = b""
        while chunk := window.read(30):
            data += chunk
    assert data == b"x" * 10 + bytes(90)
    assert failures == [f"{path} shrank while it was sent"]


def test_a_file_that_cannot_be_read_once_sent_is_padded_and_the_tar_lands(tmp_path,
                                                                       monkeypatch):
    """A read that fails after the member's header is written: the member is filled to its
    size, so the data plane still reads the tar -- a retried attempt, never a refused one --
    and the failure is recorded."""

    class _Failing(io.BytesIO):
        def read(self, size=-1):
            if self.tell() >= 10:
                raise OSError(5, "Input/output error")
            return super().read(min(size, 10) if size and size > 0 else 10)

    failures = []
    window = deliver._Window(_Failing(b"x" * 100), 100, "a.bin", failures)  # pylint: disable=protected-access
    data = b""
    while chunk := window.read(30):
        data += chunk
    assert data == b"x" * 10 + bytes(90)
    assert failures == ["cannot read a.bin while it was sent: Input/output error"]

    (tmp_path / "a.bin").write_bytes(b"x" * 100)
    (tmp_path / "b.txt").write_text("b")
    entries = _walk(str(tmp_path), ".", [])
    real_window = deliver._Window  # pylint: disable=protected-access

    def failing_window(fh, size, name, fails):
        if name.endswith("a.bin"):
            fh = _Failing(fh.read())
        return real_window(fh, size, name, fails)

    monkeypatch.setattr(deliver, "_Window", failing_window)
    failures = []
    buf = io.BytesIO()
    deliver.write_tar([(e, deliver.WHOLE if e.regular else None, 0) for e in entries], buf,
                      failures)
    buf.seek(0)
    result = tar_io.extract_stream(buf, tmp_path / "dest")
    assert (tmp_path / "dest" / "b.txt").read_text() == "b"
    assert result.refused == []
    assert len(failures) == 1 and "a.bin" in failures[0]


def test_a_held_file_that_shrank_after_the_check_fails_the_delivery(tmp_path):
    """Held at the check, shorter when it is sent: the campaign's copy is no longer the
    pod's, so the delivery fails and the next attempt asks again."""
    (tmp_path / "a.bin").write_bytes(b"x" * 1000)
    entries = _walk(str(tmp_path), ".", [])
    (tmp_path / "a.bin").write_bytes(b"x" * 10)
    failures = []
    buf = io.BytesIO()
    deliver.write_tar([(e, deliver.HELD if e.regular else None, 0) for e in entries], buf,
                      failures)
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:") as tar:
        assert tar.getnames() == ["."]
    assert len(failures) == 1 and "a.bin" in failures[0]


def test_a_second_name_of_a_hard_linked_file_lands_as_a_regular_file(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("same")
    os.link(src / "a.txt", src / "b.txt")
    entries = _walk(str(src), ".", [])
    failures = []
    buf = io.BytesIO()
    deliver.write_tar([(e, deliver.WHOLE if e.regular else None, 0) for e in entries], buf,
                      failures)
    buf.seek(0)
    result = tar_io.extract_stream(buf, tmp_path / "dest")
    assert failures == [] and result.refused == []
    assert (tmp_path / "dest" / "b.txt").read_text() == "same"
    assert (tmp_path / "dest" / "a.txt").read_text() == "same"


def test_a_file_replaced_or_rewritten_after_the_check_fails_the_delivery(tmp_path):
    """Decided as held or as a tail on the bytes the target holds: a file replaced since,
    or rewritten at its own size or larger, is not sent as if it were that file -- the
    delivery fails and the next attempt asks again. One that only grew sends what it
    gained."""
    names = ("held.txt", "tail.log", "same.txt", "larger.json", "grown.txt")
    for name in names:
        (tmp_path / name).write_bytes(b"a" * 120)
    entries = {e.name: e for e in _walk(str(tmp_path), ".", [])}
    offsets = {"tail.log": 60}
    planned = []
    for name in names:
        entry = entries[f"./{name}"]
        offset = offsets.get(name, 0)
        entry.compared = hashlib.sha256(b"a" * (offset or 120)).hexdigest()
        planned.append((entry, deliver.TAIL if offset else deliver.HELD, offset))
    later = entries["./held.txt"].st.st_mtime_ns + 10**9
    for name in ("held.txt", "tail.log"):
        (tmp_path / "new").write_bytes(b"b" * 120)
        os.replace(tmp_path / "new", tmp_path / name)
    with open(tmp_path / "same.txt", "r+b") as fh:
        fh.write(b"c" * 120)
    with open(tmp_path / "larger.json", "wb") as fh:
        fh.write(b"e" * 150)
    with open(tmp_path / "grown.txt", "ab") as fh:
        fh.write(b"d" * 30)
    for name in ("same.txt", "larger.json", "grown.txt"):
        os.utime(tmp_path / name, ns=(later, later))
    failures = []
    buf = io.BytesIO()
    deliver.write_tar(planned, buf, failures)
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:") as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert list(members) == ["./grown.txt"]
        assert tar.extractfile(members["./grown.txt"]).read() == b"d" * 30
    assert sorted(f.split("/")[-1].split(" ")[0] for f in failures) == [
        "held.txt", "larger.json", "same.txt", "tail.log"]


def test_a_path_that_vanished_is_left_out_and_the_tar_is_finished(tmp_path):
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    entries = _walk(str(tmp_path), ".", [])
    (tmp_path / "a.txt").unlink()
    failures = []
    buf = io.BytesIO()
    deliver.write_tar([(e, "whole" if e.regular else None, 0) for e in entries], buf, failures)
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:") as tar:  # not stream mode: needs the end
        assert tar.getnames() == [".", "./b.txt"]
    assert len(failures) == 1 and "a.txt" in failures[0]


@pytest.mark.parametrize("reply, rc", [
    ('{"files": 1, "resync": [], "refused": []}', 0),
    ('{"files": 0, "resync": ["cfg/0/x.mcap"], "refused": []}', 1),
    ("", 1),
    ("<html>bad gateway</html>", 1),
    ('{"resync": "cfg/0/x.mcap"}', 1),
])
def test_a_delivery_is_done_only_when_its_answer_names_no_resync(reply, rc, capsys):
    assert deliver.check_reply(reply) == rc
    if rc:
        assert "ERROR" in capsys.readouterr().err


def test_the_uploader_runs_the_sender_its_inputs_brought():
    script = pod_upload.uploader_script("c-1", [])
    assert (f'python3 "${{CONFIG_DIR}}/{execution.DELIVER_SCRIPT}" . /campaigns/c-1/outputs '
            f'--status "$status" |') in script
    assert 'CONFIG_DIR="${ROBOVAST_CONFIG_DIR:-/config}"' in script


_SIZES = {"a.log": 10, "b.mcap": 100}


@pytest.mark.parametrize("item", [
    {"path": "other", "size": 1, "sha256": "0" * 64},           # not asked about
    {"path": "a.log", "size": 11, "sha256": "0" * 64},          # longer than the sender's
    {"path": "a.log", "size": -1, "sha256": "0" * 64},
    {"path": "a.log", "size": True, "sha256": "0" * 64},
    {"path": "a.log", "size": "10", "sha256": "0" * 64},
    {"path": "a.log", "size": 10, "sha256": "0" * 63},
    {"path": "a.log", "size": 10, "sha256": "G" * 64},
    {"path": "a.log", "size": 10},
    "a.log",
])
def test_an_entry_that_is_not_an_answer_is_dropped(item):
    assert deliver.answers({"files": [item]}, _SIZES) == {}


def test_a_path_answered_twice_is_believed_neither_time():
    entry = {"path": "a.log", "size": 10, "sha256": "a" * 64}
    assert deliver.answers({"files": [entry, entry]}, _SIZES) == {}


@pytest.mark.parametrize("reply", [None, [], "x", {"files": "x"}, {}])
def test_a_reply_that_is_not_an_answer_raises(reply):
    with pytest.raises(ValueError):
        deliver.answers(reply, _SIZES)


def _walk(src, prefix, failures):
    return list(deliver.iter_walk(src, prefix, failures))


def _entries(tmp_path, files_):
    for rel, data in files_.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(data)
    return _walk(str(tmp_path), ".", [])


def _kinds(planned):
    return {e.name: (k, o) for e, k, o in planned if k is not None}


def test_held_extended_and_whole_are_decided_from_the_answer(tmp_path):
    entries = _entries(tmp_path, {"held.mcap": b"abc", "grown.mcap": b"abcdef",
                                  "changed.mcap": b"xyz", "new.xml": b"<x/>"})
    reply = {"files": [
        {"path": "held.mcap", "size": 3, "sha256": _sha(b"abc")},
        {"path": "grown.mcap", "size": 3, "sha256": _sha(b"abc")},
        {"path": "changed.mcap", "size": 3, "sha256": _sha(b"abc")},
    ]}
    planned, counts = deliver.plan(entries, reply)
    assert _kinds(planned) == {"./held.mcap": ("held", 0), "./grown.mcap": ("tail", 3),
                               "./changed.mcap": ("whole", 0), "./new.xml": ("whole", 0)}
    assert counts == {"held": [1, 3], "tail": [1, 3], "whole": [2, 7]}


def test_a_check_that_could_not_be_made_sends_every_file_whole(tmp_path, capsys):
    entries = _entries(tmp_path, {"a.mcap": b"abc"})
    planned, _ = deliver.plan(entries, ConnectionRefusedError("refused"))
    assert _kinds(planned) == {"./a.mcap": ("whole", 0)}
    assert "WARNING: the check could not be made" in capsys.readouterr().err


def test_a_tree_larger_than_the_check_limit_is_sent_whole_unchecked(tmp_path, monkeypatch,
                                                                     capsys):
    _entries(tmp_path, {"a.mcap": b"abc", "d/b.mcap": b"de", "d/c.xml": b"f"})
    monkeypatch.setattr(deliver, "CHECK_LIMIT", 4)  # 5 paths: ., a, d, d/b, d/c

    def no_check(*_args, **_kwargs):
        raise AssertionError("a tree over the limit is not checked")

    monkeypatch.setattr(deliver, "ask", no_check)
    args = argparse.Namespace(src=str(tmp_path), keep_name=False, route="/x")
    planned, counts = deliver._plan_tree(args, [])  # pylint: disable=protected-access
    assert counts == {"held": [0, 0], "tail": [0, 0], "whole": [0, 0]}  # filled as sent
    assert _kinds(planned) == {"./a.mcap": ("whole", 0), "./d/b.mcap": ("whole", 0),
                               "./d/c.xml": ("whole", 0)}
    assert counts == {"held": [0, 0], "tail": [0, 0], "whole": [3, 6]}
    assert "more than 4 paths" in capsys.readouterr().err


def test_a_walk_that_breaks_past_the_check_limit_ends_the_tar_and_fails(tmp_path,
                                                                        monkeypatch):
    _entries(tmp_path, {"a.mcap": b"abc", "b.mcap": b"de"})
    monkeypatch.setattr(deliver, "CHECK_LIMIT", 1)
    walked = deliver.iter_walk

    def breaking(*args):
        yield from walked(*args)
        raise RuntimeError("walk broke")

    monkeypatch.setattr(deliver, "iter_walk", breaking)
    failures = []
    args = argparse.Namespace(src=str(tmp_path), keep_name=False, route="/x")
    planned, _ = deliver._plan_tree(args, failures)  # pylint: disable=protected-access
    buf = io.BytesIO()
    deliver.write_tar(planned, buf, failures)
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:") as tar:
        assert sorted(tar.getnames()) == [".", "./a.mcap", "./b.mcap"]
    assert failures == ["cannot walk the rest of the tree: walk broke"]


def test_the_tar_keeps_no_member_it_has_written(tmp_path, monkeypatch):
    entries = _entries(tmp_path, {"a.mcap": b"abc", "d/b.mcap": b"de"})
    held = []
    addfile = tarfile.TarFile.addfile

    def counting(self, *args, **kwargs):
        held.append(len(self.members))
        return addfile(self, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "addfile", counting)
    deliver.write_tar([(e, deliver.WHOLE if e.regular else None, 0) for e in entries],
                      io.BytesIO(), [])
    assert len(held) == len(entries) and set(held) == {0}


def test_the_tar_carries_directories_links_tails_and_wholes(tmp_path):
    entries = _entries(tmp_path, {"d/grown.mcap": b"abcdef", "d/held.mcap": b"abc"})
    os.symlink("d", tmp_path / "latest")
    entries = _walk(str(tmp_path), ".", [])
    reply = {"files": [{"path": "d/grown.mcap", "size": 3, "sha256": _sha(b"abc")},
                       {"path": "d/held.mcap", "size": 3, "sha256": _sha(b"abc")}]}
    planned, _ = deliver.plan(entries, reply)
    buf = io.BytesIO()
    deliver.write_tar(planned, buf, [])
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r|") as tar:
        members = {m.name: (m.type, m.pax_headers.get(deliver.OFFSET_HEADER),
                            tar.extractfile(m).read() if m.isfile() else m.linkname)
                   for m in tar}
    assert members == {
        ".": (tarfile.DIRTYPE, None, ""),
        "./d": (tarfile.DIRTYPE, None, ""),
        "./latest": (tarfile.SYMTYPE, None, "d"),
        "./d/grown.mcap": (tarfile.REGTYPE, "3", b"def"),
    }


def test_keep_name_names_the_members_after_the_tree(tmp_path):
    tree = tmp_path / "robovast_aux_x"
    (tree / "out").mkdir(parents=True)
    (tree / "out" / "world.yaml").write_text("w")
    names = [e.name for e in _walk(str(tree), "robovast_aux_x", [])]
    assert names == ["robovast_aux_x", "robovast_aux_x/out", "robovast_aux_x/out/world.yaml"]
    assert deliver.check_name("robovast_aux_x/out/world.yaml") == "robovast_aux_x/out/world.yaml"
    assert deliver.check_name("./out/world.yaml") == "out/world.yaml"


def test_the_script_runs_as_the_pod_runs_it_and_says_what_it_did(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "test.xml").write_text("<x/>")
    script = str(files("robovast.execution.data").joinpath("deliver.py"))
    status = tmp_path / "status"
    proc = subprocess.run(["python3", script, str(tmp_path / "out"), "/campaigns/c/outputs",
                           "--status", str(status)], capture_output=True, check=True,
                          env={**os.environ, "ROBOVAST_DATA_URL": "http://127.0.0.1:9/data",
                               "ROBOVAST_TOKEN": "t"})
    assert status.read_text() == deliver.SENT
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r|") as tar:
        assert [m.name for m in tar] == [".", "./test.xml"]
    err = proc.stderr.decode()
    assert "WARNING: the check could not be made" in err
    assert "1 file(s): 0 held (0 bytes not sent), 0 extended (0 bytes sent), 1 whole (4 bytes sent)" in err
