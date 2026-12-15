# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""An export of whole bags: a run whose live bag left out what the simulator's recording gives
ships its whole bag, written by the service's bag writer; one the writer cannot write ships as
recorded and is named; a service that has no writer refuses by name; and a run selection
narrows the recordings.
"""

import io
import shutil
import struct
import tarfile
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from robovast.service.app import build_app
from robovast.service.exports import AS_RECORDED
from robovast.service.interface import Routes
from robovast.service.workspaces import WorkspaceRegistry, WorkspaceStore
from tests.robovast_data.conftest import nav_campaign
from tests.robovast_decode.conftest import NAV_CONFIG
from tests.service.null_service import NullService

_CAMPAIGN = "nav-2026-01-01-000000"
_BAG = "cfg/0/rosbag2"
WHOLE = Path(__file__).parents[1] / "robovast_decode" / "fixtures" / "bridge_run" / "rosbag2_all"


class _Writing(NullService):
    """A service whose bag writer copies a fixed bag as every run's whole bag, or fails the
    runs it is told to."""

    fail: dict = {}
    asked: list = []

    def _bag_writer(self, campaign_id, campaign_dir):
        def write(plans, out_dir, report):
            results = {}
            for plan in plans:
                _Writing.asked.append((plan.run_key, list(plan.topics), plan.window))
                if plan.run_key in _Writing.fail:
                    result = {"failed": _Writing.fail[plan.run_key]}
                else:
                    bag = Path(out_dir) / plan.run_key / "rosbag2"
                    shutil.copytree(WHOLE, bag)
                    result = {"bag": str(bag), "incomplete": "/cam/image: no tick states"}
                report({plan.run_key: result})
                results[plan.run_key] = result
            return results
        return write


def _transport(tmp_path, cls=_Writing):
    store = WorkspaceStore(registry=WorkspaceRegistry(root=tmp_path / "workspaces"))
    transport = cls(store=store)
    transport._campaigns_root = lambda: tmp_path / "results"  # pylint: disable=protected-access
    return transport


@pytest.fixture(name="campaign")
def _campaign(tmp_path):
    """The decoder's fixture run, given a simulator recording and a recording.config saying its
    live bag left out /odom, which the recording gives."""
    root = nav_campaign(tmp_path / "results" / _CAMPAIGN)
    (root / "_execution").mkdir(exist_ok=True)
    (root / "_execution" / "tables.yaml").write_text(yaml.safe_dump(NAV_CONFIG))
    (root / "_config").mkdir()
    (root / "_config" / "campaign.vast").write_text("configuration:\n  name: x\n")
    recording = root / "cfg" / "0" / "roqsim_bag"
    recording.mkdir()
    shutil.copy(WHOLE.parent / "roqsim.mcap", recording / "roqsim.mcap")
    (root / "cfg" / "_config").mkdir(parents=True, exist_ok=True)
    (root / "cfg" / "_config" / "recording.config").write_text(yaml.safe_dump({"ros2": {
        "left_out": [{"topic": "/odom", "type": "nav_msgs/msg/Odometry", "given_as": "stored"}],
        "reasons": {"stored": "in the run's recording"}}}))
    _Writing.fail, _Writing.asked = {}, []
    return root


def _export(tmp_path, body, cls=_Writing):
    transport = _transport(tmp_path, cls)
    with TestClient(build_app(transport, mount_mcp=False)) as client:
        resp = client.post(Routes.campaign_exports(_CAMPAIGN), json=body)
        if resp.status_code != 200:
            return resp, None, None
        export_id = resp.json()["export_id"]
        transport._exports.wait(_CAMPAIGN, export_id, timeout=120)  # pylint: disable=protected-access
        status = client.get(Routes.campaign_export(_CAMPAIGN, export_id)).json()
        payload = client.get(Routes.campaign_export_download(_CAMPAIGN, export_id)).content
    return resp, status, payload


def _read(payload, name):
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        return tar.extractfile(name).read()


def _names(payload):
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        return {m.name for m in tar.getmembers()}


def test_a_run_whose_bag_left_out_the_simulators_part_ships_its_whole_bag(tmp_path, campaign):
    _resp, status, payload = _export(tmp_path, {"bags": "mcap", "records": False})
    assert status["error"] == "", status
    assert status["bags"]["runs"] == 1 and status["bags"]["written"] == 1
    assert status["bags"]["stage"] == "done"
    assert status["bags"]["incomplete"] == {"cfg/0": "/cam/image: no tick states"}
    whole = sorted(p.name for p in WHOLE.iterdir())
    for name in whole:
        assert _read(payload, f"{_CAMPAIGN}/{_BAG}/{name}") == (WHOLE / name).read_bytes()
    # The written part is the topics the live bag left out, over the live bag's span.
    (key, topics, window), = _Writing.asked
    assert key == "cfg/0" and topics == ["/odom"] and window is not None
    assert f"{_CAMPAIGN}/cfg/0/roqsim_bag/roqsim.mcap" in _names(payload)


def test_a_run_the_writer_cannot_write_ships_its_live_bag_and_is_named(tmp_path, campaign):
    _Writing.fail = {"cfg/0": "the simulator wrote no bag (exit 2)"}
    _resp, status, payload = _export(tmp_path, {"bags": "mcap", "records": False})
    assert status["error"] == ""
    assert status["bags"]["written"] == 0
    assert status["bags"]["failed"] == {"cfg/0": "the simulator wrote no bag (exit 2)"}
    assert _read(payload, f"{_CAMPAIGN}/{_BAG}/rosbag2_0.mcap") == \
        (campaign / _BAG / "rosbag2_0.mcap").read_bytes()


def test_live_bags_ship_as_recorded_and_write_nothing(tmp_path, campaign):
    _resp, status, payload = _export(tmp_path, {"bags": "live", "records": False})
    assert status["bags"] is None and _Writing.asked == []
    assert _read(payload, f"{_CAMPAIGN}/{_BAG}/rosbag2_0.mcap") == \
        (campaign / _BAG / "rosbag2_0.mcap").read_bytes()


def test_a_service_without_a_writer_refuses_whole_bags_by_name(tmp_path, campaign):
    resp, _status, _payload = _export(tmp_path, {"bags": "mcap"}, cls=NullService)
    assert resp.status_code == 501
    assert "whole bags" in resp.json()["detail"] and "null" in resp.json()["detail"]


def test_the_runs_narrow_the_recordings_and_an_unknown_one_is_refused(tmp_path, campaign):
    resp, _status, _payload = _export(tmp_path, {"bags": "live", "runs": ["cfg/7"]})
    assert resp.status_code == 400 and "cfg/7" in resp.json()["detail"]
    (campaign / "other" / "0").mkdir(parents=True)
    shutil.copytree(campaign / _BAG, campaign / "other" / "0" / "rosbag2")
    (campaign / "other" / "0" / "test.xml").write_text("<testsuite/>")
    _resp, _status, payload = _export(tmp_path, {"bags": "live", "runs": ["other/0"],
                                                 "records": False})
    names = _names(payload)
    assert f"{_CAMPAIGN}/other/0/rosbag2/rosbag2_0.mcap" in names
    assert not any(n.startswith(f"{_CAMPAIGN}/{_BAG}/") for n in names)


def test_a_run_whose_span_is_not_known_is_named_and_not_written(tmp_path, campaign):
    """A live bag never closed has no span to cut the simulator's part to: the run ships as
    recorded, named with why, and the writer is not asked to write it."""
    (campaign / _BAG / "metadata.yaml").unlink()
    _resp, status, _payload = _export(tmp_path, {"bags": "mcap", "records": False})
    assert status["bags"]["written"] == 0 and _Writing.asked == []
    assert "span to write is not known" in status["bags"]["failed"]["cfg/0"]
    assert "not closed" in status["bags"]["failed"]["cfg/0"]


def test_a_run_without_its_recording_is_named_and_ships_as_recorded(tmp_path, campaign):
    """A live bag that left topics out to a recording the run lacks is not whole: it ships as
    recorded and is named, not passed off as the run's whole bag."""
    shutil.rmtree(campaign / "cfg" / "0" / "roqsim_bag")
    _resp, status, payload = _export(tmp_path, {"bags": "mcap", "records": False})
    assert status["error"] == ""
    assert status["bags"]["written"] == 0 and _Writing.asked == []
    assert "no simulator recording" in status["bags"]["failed"]["cfg/0"]
    assert status["bags"]["failed"]["cfg/0"].endswith(AS_RECORDED)
    assert _read(payload, f"{_CAMPAIGN}/{_BAG}/rosbag2_0.mcap") == \
        (campaign / _BAG / "rosbag2_0.mcap").read_bytes()


def test_a_service_without_a_writer_ships_runs_that_need_none(tmp_path, campaign):
    """Where every run that left topics out has no recording, nothing is written: a service
    without a bag writer ships the live bags, each named, instead of refusing the export."""
    shutil.rmtree(campaign / "cfg" / "0" / "roqsim_bag")
    resp, status, _payload = _export(tmp_path, {"bags": "mcap", "records": False},
                                     cls=NullService)
    assert resp.status_code == 200
    assert "no simulator recording" in status["bags"]["failed"]["cfg/0"]


def test_a_damaged_recording_fails_its_run_not_the_export(tmp_path, campaign):
    """A wall-time live bag is mapped through the recording's clock; a recording that cannot be
    read fails that run by name, and the export goes on."""
    live = campaign / _BAG
    shutil.rmtree(live)
    shutil.copytree(WHOLE.parent / "rosbag2_live_wall", live)
    mcap = campaign / "cfg" / "0" / "roqsim_bag" / "roqsim.mcap"
    data = bytearray(mcap.read_bytes())
    header_end = 8 + 1 + 8 + struct.unpack_from("<Q", data, 9)[0]
    struct.pack_into("<Q", data, header_end + 1, 1 << 50)   # a record longer than the file
    mcap.write_bytes(bytes(data))
    _resp, status, _payload = _export(tmp_path, {"bags": "mcap", "records": False})
    assert status["error"] == "", status
    assert _Writing.asked == []
    assert "roqsim_bag/roqsim.mcap cannot be read" in status["bags"]["failed"]["cfg/0"]
    assert "roqsim.mcap" in status["bags"]["failed"]["cfg/0"]


@pytest.mark.parametrize("body, said", [
    ({"bags": "none", "runs": ["cfg/0"]}, "bags none ships none"),
    ({"runs": ["cfg/0"]}, "bags none ships none"),
    ({"bags": "live", "runs": []}, "names no run"),
])
def test_runs_that_would_be_ignored_are_refused_by_name(tmp_path, campaign, body, said):
    """``runs`` narrows the recordings: with none to ship, or naming no run, it would be ignored,
    so the request is refused before anything is built."""
    resp, _status, _payload = _export(tmp_path, body)
    assert resp.status_code == 400 and said in resp.json()["detail"]
