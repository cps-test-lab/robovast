# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Every channel of roqsim's recording that is no table says why, in the run's recording report."""

from robovast_decode.registry import ROQSIM_BAG, plan_for

FORMAT_5 = {
    "state": "roqsim.state", "state_ticks": "roqsim.state64", "events": "roqsim.event",
    "poses": "roqsim.poses", "joints": "roqsim.joints", "clock": "roqsim.clock",
    "outputs/robot/diff_drive/odom": "roqsim.types.Odometry",
    "outputs/robot/rplidar/lidar/scan": "roqsim.types.LaserScan",
    "inputs/robot/diff_drive/cmd_vel": "roqsim.types.Twist",
}


def test_each_channel_of_a_format_5_recording_that_is_no_table_says_why():
    plan = plan_for(ROQSIM_BAG, FORMAT_5)
    reasons = plan.untabulated
    assert "rebuild" in reasons["state_ticks"]
    assert "reset" in reasons["events"]
    for channel in ("outputs/robot/diff_drive/odom", "outputs/robot/rplidar/lidar/scan"):
        assert "endpoint" in reasons[channel] and "ROS bag" in reasons[channel]
    assert "applied" in reasons["inputs/robot/diff_drive/cmd_vel"]
    assert not any("no table is defined" in r for r in reasons.values())


def test_a_channel_nothing_names_still_says_so():
    plan = plan_for(ROQSIM_BAG, {"something_new": "x"})
    assert plan.untabulated["something_new"] == (
        "no table is defined for this channel of roqsim's recording")
