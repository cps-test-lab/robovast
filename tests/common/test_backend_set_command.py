# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A ``command:`` on a container whose command the simulator backend sets is refused.

The backend's command is the one the run starts -- per job, since it names the job's world --
so a campaign's own would be dropped there without a word. Validation refuses it instead,
before composing, which is where a service would start the image build.
"""

import pytest
import yaml

import robovast.common.simulators as sim_mod
from robovast.common.config_validation import validate_project_file

backend = pytest.importorskip("robovast_sim_roqsim.backend",
                              reason="the roqsim backend extra is not installed")


class _Composing(Exception):
    """Raised where validation would start composing: nothing has been started before it."""


def _compose_marker():
    raise _Composing()


@pytest.fixture(autouse=True)
def _roqsim(monkeypatch):
    monkeypatch.setattr(sim_mod, "resolve_backend",
                        lambda name, base_dir="": backend.RoqsimBackend())


def _project(tmp_path, **simulation):
    (tmp_path / "scenario.osc").write_text("scenario test:\n    timeout(10s)\n")
    (tmp_path / "world.yaml").write_text("sim: {pacing: realtime}\n")
    vast = tmp_path / "campaign.vast"
    vast.write_text(yaml.safe_dump({
        "version": 7,
        "execution": {
            "mode": "ros2",
            "containers": {
                "scenario": {"image": "family:robovast"},
                "simulation": {"backend": "roqsim", "config": "world.yaml", **simulation}},
            "runs": 1,
            "timeout": 300,
            "scenario_file": "scenario.osc"}}))
    return str(vast)


def test_a_command_the_backend_sets_is_refused_before_composing(tmp_path):
    vast = _project(tmp_path, image="family:robovast-roqsim", command=["bash", "-c", "echo mine"])
    report = validate_project_file(vast, before_composing=_compose_marker)
    assert report["valid"] is False
    assert [p["field"] for p in report["problems"]] == ["execution.containers.simulation.command"]
    message = report["problems"][0]["message"]
    assert "'simulation'" in message and "command" in message and "'roqsim'" in message


@pytest.mark.parametrize("simulation", [{}, {"image": "family:robovast-roqsim"}],
                         ids=["nothing", "an-image"])
def test_a_campaign_that_sets_no_such_key_composes_as_before(tmp_path, simulation):
    """An authored ``image:`` is the campaign's to choose, as documented: no refusal."""
    with pytest.raises(_Composing):
        validate_project_file(_project(tmp_path, **simulation), before_composing=_compose_marker)


def test_composing_it_is_refused_before_a_container_is_asked_for(tmp_path, monkeypatch):
    """Composition reached without validation refuses it too, before any generator, variation
    or backend query starts a container for the campaign."""
    import robovast.common.config_generation as gen  # pylint: disable=import-outside-toplevel

    def _no_runner(*_args, **_kwargs):
        raise AssertionError("a container was asked for before the refusal")

    monkeypatch.setattr(gen, "_make_container_runner", _no_runner)
    vast = _project(tmp_path, image="family:robovast-roqsim", command=["bash", "-c", "echo mine"])
    with pytest.raises(ValueError, match=r"execution\.containers\.simulation\.command .*'roqsim'"):
        gen.generate_scenario_variations(vast)
