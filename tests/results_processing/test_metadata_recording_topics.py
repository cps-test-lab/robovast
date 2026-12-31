# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A run's metadata names the topics its bag left out because the simulator's recording gives
them, beside the bag's own files and types."""

import yaml

from robovast.results_processing.metadata import MetadataGenerator

from .test_metadata_run_without_verdict import _campaign


def test_the_topics_the_recording_gives_are_named_with_the_bag(tmp_path):
    root = _campaign(tmp_path, [(1, True)])
    bag = root / "cfg" / "1" / "rosbag2"
    bag.mkdir()
    (bag / "metadata.yaml").write_text(yaml.safe_dump({"rosbag2_bagfile_information": {
        "ros_distro": "jazzy", "relative_file_paths": ["rosbag2_0.mcap"],
        "topics_with_message_count": [{"topic_metadata": {"name": "/cmd_vel",
                                                          "type": "geometry_msgs/msg/Twist"}}]}}))
    (root / "cfg" / "_config").mkdir()
    (root / "cfg" / "_config" / "recording.config").write_text(yaml.safe_dump({"ros2": {
        "left_out": [{"topic": "/scan", "given_as": "stored"},
                     {"topic": "/oakd/image", "given_as": "rebuilt"},
                     {"topic": "/oakd/depth", "given_as": "on_demand"}]}}))
    entry = MetadataGenerator(root).generate_metadata()["configurations"][0]["test_results"][0]
    assert entry["rosbag2"]["given_by_recording"] == ["/oakd/image", "/scan"]
    assert entry["rosbag2"]["message_types"] == ["geometry_msgs/msg/Twist"]
