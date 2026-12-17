# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0

"""A stack-varying campaign, from ``.vast`` to the files each cell actually runs.

The unit tests pin the pieces; this pins the seam between them -- that a factor on the
``sut:`` channel survives composition, that each cell carries its own rewritten copy of the
stack's configuration, and that the campaign's own file is never the one that changed.
"""

import os
import textwrap

import pytest
import yaml

from robovast.common.config_generation import generate_scenario_variations

_SCENARIO = """\
import osc.robotics

scenario nav:
    params_file: string = ''
    do serial:
        wait elapsed(1s)
"""

_PARAMS = """\
local_costmap:
  local_costmap:
    ros__parameters:
      plugins: ["obstacle_layer", "inflation_layer"]
      inflation_layer:
        inflation_radius: 0.55
      voxel_layer:
        enabled: true
"""

_BT = """\
<root BTCPP_format="4">
  <RecoveryNode number_of_retries="6" name="NavigateRecovery"/>
  <RecoveryNode number_of_retries="1" name="ComputePathToPose"/>
</root>
"""

_BASE = "nav2.local_costmap.local_costmap.ros__parameters"


def _project(tmp_path, configuration, run_files=""):
    (tmp_path / "scenario.osc").write_text(_SCENARIO)
    files = tmp_path / "files"
    files.mkdir()
    (files / "nav2_params.yaml").write_text(_PARAMS)
    (files / "nav2_bt.xml").write_text(_BT)
    (files / "empty_room.yaml").write_text("image: empty_room.pgm\n")   # matched by the
    # glob below but not a declared source, so it must still be staged normally
    # The caller's block is dedented and re-indented here rather than interpolated raw:
    # a `.vast` is whitespace-significant and every caller would otherwise have to know
    # this template's indentation.
    block = textwrap.indent(textwrap.dedent(configuration).strip("\n"), "  ")
    vast = tmp_path / "campaign.vast"
    vast.write_text(
        "version: 7\n"
        "metadata: {name: sut-channel}\n"
        "configuration:\n"
        f"{block}\n"
        "execution:\n"
        "  containers:\n"
        "    scenario: {image: scen:latest}\n"
        "    sut:\n"
        "      image: sut:latest\n"
        "      config_files:\n"
        "        nav2: files/nav2_params.yaml\n"
        "        bt: files/nav2_bt.xml\n"
        "  runs: 1\n"
        "  scenario_file: scenario.osc\n"
        f"{run_files}\n")
    return str(vast)


def _compose(tmp_path, configuration, run_files=""):
    return generate_scenario_variations(
        variation_file=_project(tmp_path, configuration, run_files),
        output_dir=str(tmp_path / "out"), use_cache=False, isolate_plugins=False)


def _written(config, rel):
    """The absolute path of the copy staged for *config*."""
    for staged_rel, path in config["_config_files"]:
        if staged_rel == rel:
            return path
    raise AssertionError(f"{rel} was not staged for {config['name']}: {config['_config_files']}")


def test_a_factor_gives_each_cell_its_own_stack_configuration(tmp_path):
    data = _compose(tmp_path, f"""\
        - name: inflation
          variations:
          - ParameterVariationList:
              sut: {_BASE}.inflation_layer.inflation_radius
              values: [0.30, 0.55]
    """)
    configs = data["configs"]
    assert len(configs) == 2

    radii = []
    for config in configs:
        path = _written(config, "files/nav2_params.yaml")
        params = yaml.safe_load(open(os.path.join(data["_output_dir"], path)
                                     if not os.path.isabs(path) else path, encoding="utf-8"))
        radii.append(params["local_costmap"]["local_costmap"]["ros__parameters"]
                     ["inflation_layer"]["inflation_radius"])
    assert sorted(radii) == [0.30, 0.55]

    # the resolved block is recorded on the configuration, as the other channels record theirs
    assert {c["sut"][f"{_BASE}.inflation_layer.inflation_radius"] for c in configs} == {0.30, 0.55}


def test_the_campaigns_own_file_is_never_the_one_that_changed(tmp_path):
    """A cell runs a copy. If the source were edited in place, the second cell would compose
    against the first one's values and no one would see it."""
    _compose(tmp_path, f"""\
        - name: inflation
          variations:
          - ParameterVariationList:
              sut: {_BASE}.inflation_layer.inflation_radius
              values: [0.30, 0.55]
    """)
    original = yaml.safe_load((tmp_path / "files" / "nav2_params.yaml").read_text())
    assert original["local_costmap"]["local_costmap"]["ros__parameters"][
        "inflation_layer"]["inflation_radius"] == 0.55


def test_two_formats_vary_in_one_configuration(tmp_path):
    """The point of formats being plugins: a YAML params file and an XML behaviour tree are
    two factors of one campaign, and neither grammar is RoboVAST's."""
    data = _compose(tmp_path, f"""\
        - name: mixed
          variations:
          - ParameterVariationList:
              sut: {_BASE}.plugins
              values:
              - ["obstacle_layer", "inflation_layer"]
              - ["obstacle_layer", "voxel_layer", "inflation_layer"]
          - ParameterVariationList:
              sut: bt.//RecoveryNode[@name='NavigateRecovery']/@number_of_retries
              values: [2, 6]
    """)
    assert len(data["configs"]) == 4
    for config in data["configs"]:
        for rel in ("files/nav2_params.yaml", "files/nav2_bt.xml"):
            _written(config, rel)


def test_a_fixed_block_is_overridden_by_a_factor(tmp_path):
    """The precedence the other two channels have."""
    data = _compose(tmp_path, f"""\
        - name: fixed-and-varied
          parameters:
            sut:
              {_BASE}.inflation_layer.inflation_radius: 0.10
          variations:
          - ParameterVariationList:
              sut: {_BASE}.inflation_layer.inflation_radius
              values: [0.30]
    """)
    config = data["configs"][0]
    assert config["sut"][f"{_BASE}.inflation_layer.inflation_radius"] == 0.30


def test_absence_reaches_the_file_the_cell_runs(tmp_path):
    data = _compose(tmp_path, f"""\
        - name: no-voxel
          parameters:
            sut:
              {_BASE}.voxel_layer: {{$absent: true}}
    """)
    config = data["configs"][0]
    path = _written(config, "files/nav2_params.yaml")
    full = path if os.path.isabs(path) else os.path.join(data["_output_dir"], path)
    params = yaml.safe_load(open(full, encoding="utf-8"))
    assert "voxel_layer" not in params["local_costmap"]["local_costmap"]["ros__parameters"]


def test_a_misspelled_destination_is_refused_before_anything_runs(tmp_path):
    with pytest.raises(Exception, match="addresses nothing|does not declare"):
        _compose(tmp_path, """\
        - name: typo
          variations:
          - ParameterVariationList:
              sut: nav2.local_costmp.inflation_radius
              values: [0.30, 0.55]
    """)


def test_a_misspelled_destination_in_a_fixed_block_is_refused_too(tmp_path):
    """A fixed value is checked like a factor is.

    An assignment creates the path it is given, so an unchecked one writes a key the stack
    never reads -- and that cell runs, succeeds and reports as though it had been
    configured.
    """
    with pytest.raises(Exception, match="addresses nothing"):
        _compose(tmp_path, """\
        - name: typo-fixed
          parameters:
            sut:
              nav2.local_costmp.inflation_radius: 0.10
    """)


def test_a_source_caught_by_a_run_files_glob_is_staged_only_as_the_rewritten_copy(tmp_path):
    """Exactly one copy reaches the container.

    Campaigns stage their inputs with patterns (``files/*.yaml`` for a map), so a declared
    source is routinely caught by one. Staging the original beside the rewritten copy would
    leave which file the stack reads deciding whether the campaign varied anything -- and a
    run against unvaried configuration succeeds and reports normally. So the original is
    dropped, and an `.osc` still naming the old path fails on a missing file rather than
    quietly reading the wrong one.
    """
    data = _compose(tmp_path, f"""\
        - name: glob
          variations:
          - ParameterVariationList:
              sut: {_BASE}.inflation_layer.inflation_radius
              values: [0.30, 0.55]
    """, run_files='  run_files: ["files/*.yaml", "files/*.xml"]')

    staged = [str(f) for f in data["_run_files"]]
    # the declared sources are dropped ...
    assert "files/nav2_params.yaml" not in staged, staged
    assert "files/nav2_bt.xml" not in staged, staged
    # ... and everything else the glob matched is staged exactly as before, which is what
    # makes this an exclusion of what the channel owns rather than of the pattern.
    assert "files/empty_room.yaml" in staged, staged
    for config in data["configs"]:
        _written(config, "files/nav2_params.yaml")


def test_the_path_the_trial_launches_is_the_cells_own_copy(tmp_path):
    """The seam this channel exists to close, end to end.

    The scenario writes `get_scenario_file_directory() + '/files/nav2_params.yaml'`, which
    is `/config/files/nav2_params.yaml` -- the declared path, unchanged. What makes that the
    CELL's file rather than the campaign's is staging: each configuration's copy goes to
    that path, and the campaign's original is not staged at all. So nothing has to be
    rewritten, and no campaign has to remember to name the file.
    """
    from robovast.common.execution import build_job_parameter_documents
    from robovast.execution.jobs import Job

    data = _compose(tmp_path, f"""\
        - name: inflation
          parameters:
            scenario: {{params_file: files/nav2_params.yaml}}
          variations:
          - ParameterVariationList:
              sut: {_BASE}.inflation_layer.inflation_radius
              values: [0.30, 0.55]
    """)
    configs = data["configs"]

    # Each cell has its own copy, at the declared path ...
    staged = {c["name"]: _written(c, "files/nav2_params.yaml") for c in configs}
    assert len(set(staged.values())) == len(configs), staged
    # ... and what the trial is told is that path, carried rather than rewritten.
    for config in configs:
        job = Job.of_runs(config, [0], index=0)
        document = build_job_parameter_documents(job, "nav")[0]["nav"]
        assert document["params_file"] == "files/nav2_params.yaml"


def test_the_campaign_can_be_composed_again_from_its_own_snapshot(tmp_path):
    """`_config/` archives each declared source, though no run mounts it.

    A restart re-entering a campaign, a retrigger and a workspace rebuilt from a campaign all
    compose it from `_config/` alone, and composition reads the original to write each cell's
    copy -- so a snapshot without it is one the campaign cannot come back from.
    """
    from robovast.common.execution import prepare_campaign_configs

    data = _compose(tmp_path, f"""\
        - name: inflation
          variations:
          - ParameterVariationList:
              sut: {_BASE}.inflation_layer.inflation_radius
              values: [0.30, 0.55]
    """)
    campaign = tmp_path / "campaign"
    prepare_campaign_configs(str(campaign), data)

    for rel in ("files/nav2_params.yaml", "files/nav2_bt.xml"):
        assert (campaign / "_config" / rel).read_bytes() == (tmp_path / rel).read_bytes()
        # archived, not mounted: a run still sees only its configuration's copy
        assert rel not in data["_run_files"], data["_run_files"]

    again = generate_scenario_variations(
        variation_file=str(campaign / "_config" / "campaign.vast"),
        output_dir=str(tmp_path / "again"), use_cache=False, isolate_plugins=False)
    assert [c["name"] for c in again["configs"]] == [c["name"] for c in data["configs"]]


def test_the_environment_carrier_refuses_rather_than_doing_nothing(tmp_path):
    """No execution backend delivers an environment per configuration. Silently dropping the
    destination would be a campaign whose factor did not vary."""
    with pytest.raises(Exception, match="does not deliver per configuration"):
        _compose(tmp_path, """\
        - name: env
          variations:
          - ParameterVariationList:
              sut: env.NAV2_PROFILE
              values: [conservative, aggressive]
    """)


@pytest.mark.parametrize("declared", [True, False])
def test_a_fixed_block_on_the_environment_is_refused_before_any_variation_runs(
        tmp_path, monkeypatch, declared):
    """The fixed block is checked with the factors' destinations, so it is refused before a
    variation runs, and also in a campaign that declares no source to write into."""
    from robovast.common.variation import parameter_variation

    def _ran(*_args, **_kwargs):
        raise AssertionError("a variation ran before the fixed block was checked")
    monkeypatch.setattr(parameter_variation.ParameterVariationList, "variation", _ran)
    vast = _project(tmp_path, """\
        - name: fixed
          parameters:
            sut: {env.NAV2_PROFILE: aggressive}
          variations:
          - ParameterVariationList:
              sut: nav2.local_costmap.local_costmap.ros__parameters.inflation_layer.inflation_radius
              values: [0.30, 0.55]
    """)
    if not declared:
        text = open(vast, encoding="utf-8").read()
        text = text.replace("      config_files:\n        nav2: files/nav2_params.yaml\n"
                            "        bt: files/nav2_bt.xml\n", "")
        text = text.replace("              sut: nav2.local_costmap.local_costmap.ros__parameters"
                            ".inflation_layer.inflation_radius\n", "              name: params_file\n")
        open(vast, "w", encoding="utf-8").write(text)
    with pytest.raises(Exception, match="does not deliver per configuration"):
        generate_scenario_variations(variation_file=vast, output_dir=str(tmp_path / "out"),
                                     use_cache=False, isolate_plugins=False)
