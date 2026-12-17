# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Config 5 -> 6: ``timeout`` becomes one run's budget, and ``runs_per_job`` is kept."""

import pytest
from pydantic import ValidationError

from robovast.common.config import ExecutionConfig
from robovast.common.migrations.config import upgrade_config
from robovast.common.migrations.config.v5_to_v6 import migrate


def _v5(**execution):
    """A minimal v5 config carrying *execution* keys, for the v5 -> v6 step."""
    return {"version": 5, "metadata": {"name": "x"},
            "execution": {"runs": 1, "scenario_file": "s.osc", **execution}}


@pytest.mark.parametrize("runs_per_job", [1, 20])
def test_v6_keeps_runs_per_job(runs_per_job):
    """The current schema still packs runs; dropping the key would quietly run a packed
    campaign as one job per run."""
    out = migrate(_v5(runs_per_job=runs_per_job))

    assert out["execution"]["runs_per_job"] == runs_per_job
    assert out["version"] == 6


def test_a_packed_v5_file_reaches_the_current_version_still_packed():
    out, _ = upgrade_config(_v5(timeout=600, runs_per_job=20, mode="base"))

    assert out["execution"]["runs_per_job"] == 20
    assert out["execution"]["timeout"] == 30


@pytest.mark.parametrize("mode", [None, "auto", "ros2"])
def test_a_packed_v5_file_outside_the_stepped_shape_is_refused_naming_the_key(mode):
    """The step keeps the packing, so the schema's refusal of it outside ``mode: base`` is what
    the author meets, rather than a campaign quietly run as one job per run."""
    execution = {"timeout": 600, "runs_per_job": 20, **({"mode": mode} if mode else {})}
    out, _ = upgrade_config(_v5(**execution))

    with pytest.raises(ValidationError, match="execution.runs_per_job is 20.*mode: base"):
        ExecutionConfig(containers={"scenario": {"image": "x:1"}}, **out["execution"])


def test_v6_gives_each_run_its_share_of_a_packed_job_budget():
    """v5's ``timeout`` bounded the whole packed job; v6's bounds one run.

    So 100 runs behind 600s had 6s each, and 7 runs behind 600s had 86 -- rounded up, since
    rounding down would kill a run the file gave its share.
    """
    assert migrate(_v5(timeout=600, runs_per_job=100))["execution"]["timeout"] == 6
    assert migrate(_v5(timeout=600, runs_per_job=7))["execution"]["timeout"] == 86


def test_v6_leaves_an_unpacked_timeout_exactly_as_written():
    assert migrate(_v5(timeout=300))["execution"]["timeout"] == 300
    assert migrate(_v5(timeout=300, runs_per_job=1))["execution"]["timeout"] == 300
    assert "timeout" not in migrate(_v5(runs_per_job=100))["execution"]


@pytest.mark.parametrize("execution", [
    {"timeout": "600", "runs_per_job": 100},
    {"timeout": True, "runs_per_job": 100},
    {"timeout": 600, "runs_per_job": "many"},
])
def test_v6_does_not_rewrite_a_malformed_timeout(execution):
    """A malformed value is the schema's to reject, where the message names the field."""
    out = migrate(_v5(**execution))

    assert out["execution"]["timeout"] == execution["timeout"]
    assert out["execution"]["runs_per_job"] == execution["runs_per_job"]
