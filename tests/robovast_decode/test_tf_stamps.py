# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""The pose table resolves each transform at its own stamp, whatever order the publishers'
messages were interleaved in.

A localiser publishes ``map -> odom`` less often than odometry publishes ``odom -> base_link``,
and stamped a little ahead of when it is received. Whether an odometry transform reaches the
decoder before or after the ``map -> odom`` that brackets its stamp depends on the recorder,
on which bag the two came from and on how two bags were merged; the rows must not.
"""

import itertools
import math
from types import SimpleNamespace as NS

import pytest

from robovast_decode.handlers import HandlerError, TfPoses

S = 1_000_000_000


def _tf(parent, child, stamp_ns, x=0.0, y=0.0, yaw=0.0):
    return NS(header=NS(frame_id=parent, stamp=NS(sec=stamp_ns // S, nanosec=stamp_ns % S)),
              child_frame_id=child,
              transform=NS(translation=NS(x=x, y=y, z=0.0),
                           rotation=NS(x=0.0, y=0.0, z=math.sin(yaw / 2),
                                       w=math.cos(yaw / 2))))


def _msg(*transforms):
    return NS(transforms=list(transforms))


def _localiser(stamps_s):
    """``map -> odom`` drifting slowly, one message per stamp."""
    return [(int(t * S), "/tf", _msg(_tf("map", "odom", int(t * S), x=0.01 * t, yaw=0.001 * t)))
            for t in stamps_s]


def _odometry(stamps_s):
    return [(int(t * S), "/tf", _msg(_tf("odom", "base_link", int(t * S), x=0.5 * t,
                                         y=0.1 * t, yaw=0.05 * t)))
            for t in stamps_s]


def _rows(messages):
    handler = TfPoses(frames="all", require=["base_link"])
    for log_time, topic, msg in messages:
        handler.message(topic, msg, "tf2_msgs/msg/TFMessage", log_time)
    handler.end({"/tf": "tf2_msgs/msg/TFMessage"})
    table = handler.flush()["poses"].to_pylist()
    return sorted((r["frame"], r["stamp"], r["position.x"], r["position.y"],
                   r["orientation.z"], r["orientation.w"]) for r in table)


ODOM = [i * 0.02 for i in range(1, 251)]          # 50 Hz over 5 s
AMCL = [i * 0.5 for i in range(0, 12)]            # 2 Hz, from 0 s to 5.5 s


def test_odometry_received_before_its_localiser_transform_still_gets_a_row():
    # Every odometry transform of the first 5 s arrives before any map -> odom at all.
    late = _odometry(ODOM) + _localiser(AMCL)
    rows = _rows(late)
    assert sum(1 for r in rows if r[0] == "base_link") == len(ODOM)


def test_the_rows_do_not_depend_on_how_the_two_publishers_were_interleaved():
    by_stamp = sorted(_odometry(ODOM) + _localiser(AMCL), key=lambda m: m[0])
    localiser_first = _localiser(AMCL) + _odometry(ODOM)
    odometry_first = _odometry(ODOM) + _localiser(AMCL)
    # The localiser's message for each half second, received 0.3 s after its stamp.
    delayed = sorted(_odometry(ODOM) + [(t + int(0.3 * S), topic, m)
                                        for t, topic, m in _localiser(AMCL)],
                     key=lambda m: m[0])
    want = _rows(by_stamp)
    assert len(want) == len(ODOM) + len(AMCL)
    for order in (localiser_first, odometry_first, delayed):
        assert _rows(order) == want


def test_a_row_is_the_lookup_at_the_transforms_own_stamp():
    rows = {r[1]: r for r in _rows(_odometry([1.0]) + _localiser([0.5, 1.5])) if r[0] == "base_link"}
    # map -> odom interpolated to 1.0 s: x = 0.01, yaw = 0.001; odom -> base_link: x = 0.5.
    frame, stamp, x, y, qz, qw = rows[1.0]
    assert x == pytest.approx(0.01 + 0.5 * math.cos(0.001) - 0.1 * math.sin(0.001))
    assert 2 * math.atan2(qz, qw) == pytest.approx(0.001 + 0.05)


def test_a_transform_the_localiser_never_covers_gives_no_row():
    rows = _rows(_odometry([1.0, 2.0, 3.0]) + _localiser([0.5, 2.5]))
    assert [r[1] for r in rows if r[0] == "base_link"] == [1.0, 2.0]


def test_a_static_frame_resolves_once_its_chain_reaches_map():
    laser = (0, "/tf_static", _msg(_tf("base_link", "laser", 0, x=0.2)))
    localiser = _localiser([0.5, 1.5])
    for order in itertools.permutations([laser, *_odometry([1.0]), *localiser]):
        if order.index(localiser[0]) > order.index(localiser[1]):
            continue                # one publisher's own messages arrive in stamp order
        rows = [r for r in _rows(list(order)) if r[0] == "laser"]
        assert len(rows) == 1 and rows[0][1] is None


def test_a_required_frame_that_never_resolves_still_fails_the_table():
    handler = TfPoses(frames="all", require=["base_link"])
    for log_time, topic, msg in _odometry([1.0]):
        handler.message(topic, msg, "tf2_msgs/msg/TFMessage", log_time)
    with pytest.raises(HandlerError, match="base_link"):
        handler.end({"/tf": "tf2_msgs/msg/TFMessage"})


def test_a_tree_not_connected_to_map_is_not_looked_up_again_on_every_message():
    """A frame that cannot reach ``map`` waits for an edge the buffer did not have; the
    transforms of a localised robot beside it do not make it be tried again."""
    handler = TfPoses(frames="all", require=[])
    calls = []
    lookup = handler._tf.lookup  # pylint: disable=protected-access

    def counted(*args):
        calls.append(args)
        return lookup(*args)
    handler._tf.lookup = counted  # pylint: disable=protected-access
    n = 2000
    for i in range(1, n + 1):
        t = int(i * 0.002 * S)
        handler.message("/tf", _msg(_tf("arm_base", "arm_link", t)), "tf2_msgs/msg/TFMessage", t)
        handler.message("/tf", _msg(_tf("map", "odom", t)), "tf2_msgs/msg/TFMessage", t)
        handler.message("/tf", _msg(_tf("odom", "base_link", t, x=0.001 * i)),
                        "tf2_msgs/msg/TFMessage", t)
    rows = handler.flush()["poses"].to_pylist()
    assert sum(1 for r in rows if r["frame"] == "base_link") == n
    assert not any(r["frame"] == "arm_link" for r in rows)
    # One lookup a transform, give or take the few tried again when an edge appeared.
    assert len(calls) <= 3 * n + 10


def _counted(handler):
    calls = []
    lookup = handler._tf.lookup  # pylint: disable=protected-access

    def counted(*args):
        calls.append(args)
        return lookup(*args)
    handler._tf.lookup = counted  # pylint: disable=protected-access
    return calls


def test_a_localiser_that_stops_does_not_make_every_later_transform_be_tried_again():
    """``map -> odom`` once, then never again, while odometry and a child frame go on: each later
    transform waits on ``map -> odom`` and is not looked up again on every message."""
    handler = TfPoses(frames="all", require=[])
    calls = _counted(handler)
    handler.message("/tf", _msg(_tf("map", "odom", S)), "tf2_msgs/msg/TFMessage", S)
    n = 2000
    for i in range(1, n + 1):
        t = S + int(i * 0.01 * S)
        handler.message("/tf", _msg(_tf("odom", "base_link", t, x=0.001 * i),
                                    _tf("base_link", "wheel", t, y=0.1)),
                        "tf2_msgs/msg/TFMessage", t)
    rows = handler.flush()["poses"].to_pylist()
    assert not any(r["frame"] in ("base_link", "wheel") for r in rows)
    # One lookup a transform as it arrives; none again, since map -> odom never moves on.
    assert len(calls) <= 2 * n + 10


def test_a_static_transform_waiting_at_the_head_does_not_keep_the_rest_from_being_dropped():
    """A ``/tf_static`` frame stamped zero, not connected to ``map``, waits with the dynamic ones;
    those the buffer has moved past are dropped all the same."""
    handler = TfPoses(frames="all", require=[])
    handler.message("/tf_static", _msg(_tf("arm_base", "arm_mount", 0)),
                    "tf2_msgs/msg/TFMessage", 0)
    for i in range(1, 3001):
        t = int(i * 0.01 * S)
        handler.message("/tf", _msg(_tf("arm_mount", "arm_link", t)), "tf2_msgs/msg/TFMessage", t)
        handler.message("/tf", _msg(_tf("map", "odom", t)), "tf2_msgs/msg/TFMessage", t)
    unlinked = handler._unlinked  # pylint: disable=protected-access
    horizon = handler._newest - handler._tf.cache_time  # pylint: disable=protected-access
    assert unlinked and unlinked[0][0] == 0
    assert all(entry[0] == 0 or entry[0] >= horizon for entry in unlinked)
    assert len(unlinked) < 1500


def test_a_static_transform_stamped_ahead_does_not_drop_the_waiting_ones():
    """A ``/tf_static`` transform stamped well after the odometry seen so far arrives while the
    odometry still waits for ``map -> odom``: the waiting transforms keep their rows."""
    handler = TfPoses(frames="all", require=["base_link"])
    for log_time, topic, msg in _odometry([1.0, 1.5, 2.0]):
        handler.message(topic, msg, "tf2_msgs/msg/TFMessage", log_time)
    handler.message("/tf_static", _msg(_tf("base_link", "laser", 60 * S, x=0.2)),
                    "tf2_msgs/msg/TFMessage", int(2.0 * S))
    for log_time, topic, msg in _localiser([0.5, 2.5]):
        handler.message(topic, msg, "tf2_msgs/msg/TFMessage", log_time)
    handler.end({"/tf": "tf2_msgs/msg/TFMessage"})
    rows = handler.flush()["poses"].to_pylist()
    assert sorted(r["stamp"] for r in rows if r["frame"] == "base_link") == [1.0, 1.5, 2.0]
