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

"""What turns a recorded topic into a table's rows.

A handler reads a fixed set of topics and fills one or more tables. The decoder feeds it every
message of those topics, once, in the order they were recorded, already deserialized. Each
handler keeps the table names, columns and clocks that table has always had, because a
table's name and columns are what queries, panels and notebooks address:

=====================  ===============================  ==========================================
handler                table                             rows
=====================  ===============================  ==========================================
:class:`TfPoses`       ``poses``                         one per resolved ``map -> frame`` sample
:class:`TopicTable`    ``<bag>_<topic>``                 one per message, fields as columns
:class:`Nav2BtLog`     ``nav2_behavior_tree``            one per behaviour-tree status change
:class:`ActionTopics`  ``action_<name>_feedback/status`` one per message, flattened
:class:`Rosout`        ``rosout``                        one per log message at or above a level
:class:`Clock`         ``clock_map``                     the decimated wall -> sim samples
:class:`Costmaps`      ``costmaps``                      one per occupancy grid, cells compressed
:class:`Videos`        ``videos``                        one per encoded camera topic
:class:`SimPoses`      ``sim_poses``                     one per body per sample of roqsim's own
                                                         recording
:class:`SimJoints`     ``joint_states``                  one per joint per sample of it
:class:`SimClock`      ``clock_map``                     its wall -> sim samples, decimated
:class:`SimRecording`  ``sim_recording``                 one: the run's provenance
:class:`SimEntities`   ``sim_entities``                  one per entity of the final roster
=====================  ===============================  ==========================================

**One clock per run.** ``timestamp`` is the bag's receive time -- in seconds, except in a
topic's own table, which has always carried it in nanoseconds -- and every table is joinable
on it. A topic's own stamp, where it has one, is kept beside it under its own name.

The ``Sim*`` handlers read roqsim's own recording (``roqsim_bag/``), whose channels are JSON
documents and whose provenance and entity roster travel as mcap metadata records. There the
receive time *is* the simulated time, taken inside the simulator: ``timestamp`` is exact, and
``wall_time`` beside it is the epoch second of the same sample.
"""

from __future__ import annotations

import base64
import bisect
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import zlib
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pyarrow as pa

from .definitions import CBOR_ENCODING, JSON_ENCODING
from .tables import TableBuffer, fixed
from .tf import ExtrapolationError, TransformBuffer, TransformError
from .types import json_text
from .values import (DEFAULT_CLOCK_TOLERANCE_S, ClockDecimator, column_values, flatten,
                     message_to_dict, table_columns)


class HandlerError(RuntimeError):
    """A handler that read its input and could not produce a truthful table from it."""


class Handler:
    """Base: the topics read, the tables filled, and the per-message hook."""

    def __init__(self):
        self.buffers: Dict[str, TableBuffer] = {}
        self.orders: Dict[str, Callable] = {}
        self.types: Dict[str, Dict[str, pa.DataType]] = {}
        self.fields_of = None      # set by the decoder: type name -> rosbags field definitions

    def topics(self) -> List[str]:
        raise NotImplementedError

    def tables(self) -> List[str]:
        """The tables this handler fills, whether or not the recording yields rows for them."""
        raise NotImplementedError

    def tables_of(self, topic: str) -> List[str]:
        """The tables *topic*'s messages go into: every table, unless a handler says less."""
        return self.tables()

    def message(self, topic: str, msg, typename: str, log_time: int) -> None:
        raise NotImplementedError

    def channel(self, topic: str, encoding: str, metadata: Dict[str, str]) -> None:
        """A channel record of a topic this handler reads, as it is met, before its messages:
        the channel's message encoding and its metadata string map.

        Nothing by default; a handler whose messages are read by a layout the channel states
        overrides it. Called again for the topic's record in each segment of a recording.
        """

    def metadata(self, name: str, data: Dict[str, str]) -> None:
        """A metadata record of the recording, as it is met: its name and its string map.

        Nothing by default; a handler whose table comes from metadata rather than from
        messages overrides it.
        """

    def end(self, recorded: Dict[str, str]) -> None:
        """Called after the last message with ``{topic: type}`` of everything recorded.

        Raise :class:`HandlerError` for a table that would not be truthful.
        """

    def flush(self, context: Optional[dict] = None) -> Dict[str, pa.Table]:
        """The rows buffered since the last flush, per table, and the buffers emptied.

        Nothing is finalised: what a handler keeps *beside* its rows -- a transform buffer, a
        decimator's state -- carries on, so a session that follows a growing recording gets
        the same rows in batches that one pass over the whole recording gets at once. A table
        the handler has declared and has no new rows for is returned empty, so a writer learns
        the table exists. *context* is the run's context columns, as for
        :meth:`TableBuffer.to_arrow`.
        """
        out = {}
        for table, buf in self.buffers.items():
            out[table] = buf.to_arrow(self.orders.get(table), context=context)
            self.buffers[table] = TableBuffer(table, self.types.get(table))
        return out

    def _buffer(self, table: str, order: Optional[Callable] = None,
                types: Optional[Dict[str, pa.DataType]] = None) -> TableBuffer:
        buf = self.buffers.get(table)
        if buf is None:
            buf = self.buffers[table] = TableBuffer(table, types)
            if order is not None:
                self.orders[table] = order
            if types is not None:
                self.types[table] = types
        return buf


def _seconds(stamp) -> float:
    return stamp.sec + stamp.nanosec / 1_000_000_000.0


def _stamp_ns(stamp) -> int:
    return stamp.sec * 1_000_000_000 + stamp.nanosec


def quat_to_rpy(x: float, y: float, z: float, w: float):
    roll = math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y))
    pitch = math.asin(max(-1.0, min(1.0, 2 * (w * y - z * x))))
    yaw = math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))
    return roll, pitch, yaw


# -- poses ------------------------------------------------------------------------------------

#: RoboVAST's pose-table contract. ``timestamp`` is the receive time and the join key;
#: ``stamp`` is the publisher's own stamp, when the pose was true -- difference that, never
#: ``timestamp``. A quaternion, never Euler angles. Twist columns exist and stay empty,
#: because TF carries no velocity and a column only some producers have would make every
#: query producer-specific.
POSE_FIELDNAMES = [
    "frame", "timestamp", "stamp",
    "position.x", "position.y", "position.z",
    "orientation.x", "orientation.y", "orientation.z", "orientation.w",
    "twist.linear.x", "twist.linear.y", "twist.linear.z",
    "twist.angular.x", "twist.angular.y", "twist.angular.z",
]


class TfPoses(Handler):
    """``map``-relative poses of TF frames, resolved through a ``tf2``-exact buffer.

    ``frames`` names the child frames to resolve, or ``all`` for every child frame the
    recording carries. A frame in ``require`` that yields nothing fails the table: the frame
    was not published or is not connected to ``map``, and an empty trajectory must not read
    as a measured one. An explicit ``frames`` list requires itself.

    **A transform is resolved at its own stamp, once the buffer can answer for that stamp**,
    not only at the moment it arrives. One that cannot be placed in ``map`` yet -- its
    ``map -> odom`` partner at or after that stamp has not arrived -- waits on the edge that
    lacked the sample, and is tried again when that edge gets a sample stamped at or after it;
    one whose frame is not connected to ``map`` at all is tried again only when an edge the
    buffer did not have arrives. A transform is so looked up about once for each sample that
    could change the answer, not once for every message. The rows do not depend on how the
    transforms of different publishers were interleaved: as long as each edge's transforms
    arrive in stamp order, the bracketing samples a lookup interpolates between are the same
    whatever came in between. One that can no longer be answered -- its time is before an
    edge's oldest sample, or the buffer's cache has moved past it -- gives no row, as a ``tf2``
    lookup would.

    A ``/tf_static`` transform stamped zero has no time of its own: it is resolved at the first
    moment its chain connects to ``map``, at the latest time that chain then has in common, as
    a ``tf2`` lookup at time zero would be at that moment; until then it is tried again at
    every sample, since any edge's sample moves that time.
    """

    ALL = "all"
    TABLE = "poses"

    def __init__(self, frames=None, require: Optional[Iterable[str]] = None,
                 table: str = TABLE):
        super().__init__()
        self._all = isinstance(frames, str) and frames.lower() == self.ALL
        self._frames = [] if self._all else list(frames or ["base_link"])
        self._require = list(require) if require else list(self._frames)
        self._table = table
        self._tf = TransformBuffer()
        self._counts: Dict[str, int] = {f: 0 for f in self._frames}
        self._edges: set = set()
        #: Transforms waiting for a newer sample of an edge, by that edge's child frame, each
        #: list oldest stamp first: ``(stamp_ns, child, log_time, static, stamp_s)``. Under
        #: ``None``, those tried at every sample.
        self._waiting: Dict[Optional[str], list] = {}
        #: Transforms whose frame is not connected to ``map``, oldest stamp first: tried again
        #: only once an edge the buffer did not have arrives.
        self._unlinked: list = []
        self._newest = 0

    def topics(self) -> List[str]:
        return ["/tf", "/tf_static"]

    def tables(self):
        return [self._table]

    def message(self, topic, msg, typename, log_time):
        static = topic == "/tf_static"
        buf = self._buffer(self._table, fixed(POSE_FIELDNAMES))
        new_edge = False
        arrived = []
        #: ``{child frame: newest stamp}`` of the samples this message brought.
        sampled: Dict[str, int] = {}
        for transform in msg.transforms:
            child = transform.child_frame_id
            t = transform.transform.translation
            r = transform.transform.rotation
            stamp = _stamp_ns(transform.header.stamp)
            self._tf.set_transform(child, transform.header.frame_id, stamp,
                                   (t.x, t.y, t.z), (r.x, r.y, r.z, r.w), static=static)
            edge = f"{transform.header.frame_id} -> {child}"
            if edge not in self._edges:
                self._edges.add(edge)
                new_edge = True
            sampled[child] = max(sampled.get(child, stamp), stamp)
            if not static:
                # A static transform's stamp is no time the buffer's caches have reached: it
                # must not move the horizon the waiting transforms are dropped behind.
                self._newest = max(self._newest, stamp)
            if self._all:
                self._counts.setdefault(child, 0)
            elif child not in self._counts:
                continue
            arrived.append((stamp, child, log_time, static, _seconds(transform.header.stamp)))
        self._resolve(buf, sampled, new_edge, arrived)

    @staticmethod
    def _prune(entries: list, horizon: int) -> None:
        """Drop the transforms of sorted *entries* stamped before *horizon*: the buffer has moved
        past them and ``tf2`` has no answer. Those stamped zero, at the head, have no time to
        fall behind and stay."""
        lo = bisect.bisect_left(entries, (1,))
        hi = bisect.bisect_left(entries, (horizon,))
        if hi > lo:
            del entries[lo:hi]

    def _resolve(self, buf, sampled: Dict[str, int], new_edge: bool, arrived: list) -> None:
        """Try what may now be answered: the transforms that just *arrived*, those waiting on an
        edge that got a sample stamped at or after them (*sampled*: a sample can only help
        answer a time at or before its own stamp), and, when a *new_edge* arrived, those not
        connected to ``map``. Nothing else is tried."""
        horizon = self._newest - self._tf.cache_time
        self._prune(self._unlinked, horizon)
        for entries in self._waiting.values():
            self._prune(entries, horizon)
        if not self._tf.knows("map"):
            for entry in arrived:
                bisect.insort(self._unlinked, entry)
            return
        tries = []
        for frame in [None, *sampled]:
            entries = self._waiting.get(frame)
            if not entries:
                continue
            upto = (len(entries) if frame is None
                    else bisect.bisect_right(entries, (sampled[frame], "\uffff")))
            tries += entries[:upto]
            del entries[:upto]
        if new_edge:
            tries += self._unlinked
            self._unlinked = []
        tries += arrived
        for entry in tries:
            stamp, child, log_time, static, seconds = entry
            if stamp and stamp < horizon:
                continue                    # the buffer has moved past it: tf2 has no answer
            try:
                (px, py, pz), (qx, qy, qz, qw) = self._tf.lookup("map", child, stamp)
            except ExtrapolationError as exc:
                # At time zero the lookup is at the chain's latest common time, which any
                # edge's sample moves: such a transform waits on no one edge.
                if not exc.past or stamp == 0:
                    edge = None if stamp == 0 else exc.frame
                    bisect.insort(self._waiting.setdefault(edge, []), entry)
                continue
            except TransformError:
                bisect.insort(self._unlinked, entry)
                continue
            buf.add({
                "frame": child,
                "timestamp": log_time / 1_000_000_000.0,
                "stamp": None if static else seconds,
                "position.x": px, "position.y": py, "position.z": pz,
                "orientation.x": qx, "orientation.y": qy, "orientation.z": qz,
                "orientation.w": qw,
                "twist.linear.x": None, "twist.linear.y": None, "twist.linear.z": None,
                "twist.angular.x": None, "twist.angular.y": None, "twist.angular.z": None,
            })
            self._counts[child] += 1

    def end(self, recorded):
        missing = [f for f in self._require if not self._counts.get(f)]
        if missing:
            found = "\n".join(f"    - {e}" for e in sorted(self._edges)) or "    (none)"
            got = ", ".join(f"{f}: {c}" for f, c in self._counts.items() if c) or "nothing"
            raise HandlerError(
                f"no map-relative poses for required TF frame(s) {', '.join(missing)} "
                f"(extracted {got}). Either the frame is not published, or it does not "
                f"connect to 'map'. Transforms present in the recording:\n{found}")


# -- a topic's own table --------------------------------------------------------------------

class TopicTable(Handler):
    """One row per message of each topic, its fields as columns.

    Named ``<bag>_<topic>`` (``rosbag2_collision`` for ``/collision`` in ``rosbag2/``).
    ``timestamp`` is the receive time in nanoseconds and ``type`` the message's type name,
    then the columns :func:`~robovast_decode.values.table_columns` derives from the message
    definition: nested fields joined with ``.``, an array as one list column, a sequence of
    messages as one list column per leaf field. The columns and their types are fixed by the
    type before the first row, so every run's table has the same schema.
    """

    def __init__(self, topics: Iterable[str], bag_name: str = "rosbag2"):
        super().__init__()
        self._topics = list(dict.fromkeys(topics))
        self._bag = bag_name

    def topics(self):
        return self._topics

    def tables(self):
        return [self.table_for(t) for t in self._topics]

    def tables_of(self, topic):
        return [self.table_for(topic)]

    def table_for(self, topic: str) -> str:
        return f"{self._bag}_{topic.strip('/').replace('/', '_')}"

    def subset(self, topics: Iterable[str]) -> "TopicTable":
        """A handler for only *topics* of this one's, filling the same tables."""
        return TopicTable(topics, bag_name=self._bag)

    def message(self, topic, msg, typename, log_time):
        table = self.table_for(topic)
        buf = self.buffers.get(table)
        if buf is None:
            columns = table_columns(self.fields_of, typename)
            types = {"timestamp": pa.int64(), "type": pa.string(), **dict(columns)}
            buf = self._buffer(table, fixed(["timestamp", "type"] + sorted(c for c, _ in columns)),
                               types)
        row = {"timestamp": log_time, "type": typename.rsplit("/", 1)[-1]}
        row.update(column_values(self.fields_of, msg, typename))
        buf.add(row)


# -- nav2's behaviour tree --------------------------------------------------------------------

class Nav2BtLog(Handler):
    """nav2's ``/behavior_tree_log``, one row per status change.

    ``timestamp`` is the receive time, like every other table: nav2 stamps its events from a
    wall clock even under ``use_sim_time``, so its own stamp is kept as ``event_timestamp``.
    ``uid`` separates two nodes sharing a name (unnamed recovery and rate nodes do).
    """

    TOPIC = "/behavior_tree_log"
    TABLE = "nav2_behavior_tree"
    FIELDNAMES = ["timestamp", "node_name", "uid", "previous_status", "current_status",
                  "event_timestamp"]

    def topics(self):
        return [self.TOPIC]

    def tables(self):
        return [self.TABLE]

    def message(self, topic, msg, typename, log_time):
        buf = self._buffer(self.TABLE, fixed(self.FIELDNAMES))
        for event in msg.event_log:
            stamp = getattr(event, "timestamp", None)
            event_ts = None
            if stamp is not None and (stamp.sec or stamp.nanosec):
                event_ts = _seconds(stamp)
            buf.add({
                "timestamp": log_time / 1_000_000_000.0,
                "node_name": event.node_name,
                "uid": getattr(event, "uid", None),
                "previous_status": str(event.previous_status).upper(),
                "current_status": str(event.current_status).upper(),
                "event_timestamp": event_ts,
            })


# -- actions ----------------------------------------------------------------------------------

class ActionTopics(Handler):
    """An action's feedback and status, flattened: ``action_<name>_feedback``/``_status``."""

    def __init__(self, action: str, prefix: Optional[str] = None):
        super().__init__()
        self._name = action.lstrip("/")
        self._prefix = prefix or f"action_{self._name}"
        self._feedback = f"/{self._name}/_action/feedback"
        self._status = f"/{self._name}/_action/status"

    def topics(self):
        return [self._feedback, self._status]

    def tables(self):
        return [f"{self._prefix}_feedback", f"{self._prefix}_status"]

    def tables_of(self, topic):
        return [f"{self._prefix}_feedback" if topic == self._feedback else f"{self._prefix}_status"]

    def message(self, topic, msg, typename, log_time):
        entry = {"timestamp": log_time / 1_000_000_000.0}
        entry.update(message_to_dict(self.fields_of, msg, typename))
        table = f"{self._prefix}_feedback" if topic == self._feedback else f"{self._prefix}_status"
        self._buffer(table, sorted).add(flatten(entry))


# -- /rosout ------------------------------------------------------------------------------------

LEVEL_NAMES = {10: "DEBUG", 20: "INFO", 30: "WARN", 40: "ERROR", 50: "FATAL"}
LEVEL_BY_NAME = {name: level for level, name in LEVEL_NAMES.items()}


class Rosout(Handler):
    """``/rosout`` at or above a level, one row per message."""

    TOPIC = "/rosout"
    TABLE = "rosout"
    FIELDNAMES = ["timestamp", "stamp", "level", "level_name", "name", "msg", "file",
                  "function", "line"]

    def __init__(self, min_level: int = 10):
        super().__init__()
        self._min_level = min_level

    def topics(self):
        return [self.TOPIC]

    def tables(self):
        return [self.TABLE]

    def message(self, topic, msg, typename, log_time):
        if msg.level < self._min_level:
            return
        self._buffer(self.TABLE, fixed(self.FIELDNAMES)).add({
            "timestamp": log_time / 1_000_000_000.0,
            "stamp": _seconds(msg.stamp),
            "level": msg.level,
            "level_name": LEVEL_NAMES.get(msg.level, str(msg.level)),
            "name": msg.name, "msg": msg.msg, "file": msg.file,
            "function": msg.function, "line": msg.line,
        })

    def end(self, recorded):
        # A recording that carries /rosout has the table, even with nothing at this level.
        if self.TOPIC in recorded:
            self._buffer(self.TABLE, fixed(self.FIELDNAMES))


# -- /clock -------------------------------------------------------------------------------------

class Clock(Handler):
    """The wall -> sim mapping from ``/clock`` in a wall-time recording, decimated.

    Only meaningful for the infrastructure recording (wall receive time, sim content): each
    message is an exact sample of the mapping. See :class:`~robovast_decode.values.ClockDecimator`.
    """

    TOPIC = "/clock"
    TABLE = "clock_map"

    def __init__(self, tolerance_s: float = DEFAULT_CLOCK_TOLERANCE_S):
        super().__init__()
        self._decimator = ClockDecimator(tolerance_s)

    def topics(self):
        return [self.TOPIC]

    def tables(self):
        return [self.TABLE]

    def message(self, topic, msg, typename, log_time):
        clock = getattr(msg, "clock", None)
        if clock is None:
            return
        keep = self._decimator.offer(log_time / 1_000_000_000.0, _seconds(clock))
        if keep is not None:
            self._buffer(self.TABLE, fixed(["wall_ts", "sim_ts"])).add(
                {"wall_ts": keep[0], "sim_ts": keep[1]})

    def end(self, recorded):
        if self.TOPIC not in recorded:
            return
        buf = self._buffer(self.TABLE, fixed(["wall_ts", "sim_ts"]))
        final = self._decimator.close()
        if final is not None:
            buf.add({"wall_ts": final[0], "sim_ts": final[1]})


# -- occupancy grids ----------------------------------------------------------------------------

class Costmaps(Handler):
    """``nav_msgs/OccupancyGrid`` frames: pose metadata beside the cells, compressed.

    The int8 cells (-1..100, row-major) are stored losslessly as zlib-compressed raw bytes,
    base64-encoded; the run view's costmap panel inflates them straight into an ``Int8Array``.
    A ``topic`` column keeps several layers in one table.
    """

    TABLE = "costmaps"
    FIELDNAMES = ["topic", "timestamp", "frame_id", "resolution", "width", "height",
                  "origin_x", "origin_y", "origin_yaw", "data"]

    def __init__(self, topics: Iterable[str]):
        super().__init__()
        self._topics = list(dict.fromkeys(topics))

    def topics(self):
        return self._topics

    def tables(self):
        return [self.TABLE]

    def message(self, topic, msg, typename, log_time):
        info = msg.info
        o = info.origin
        _, _, yaw = quat_to_rpy(o.orientation.x, o.orientation.y, o.orientation.z,
                                o.orientation.w)
        cells = np.asarray(msg.data, dtype=np.int8).tobytes()
        self._buffer(self.TABLE, fixed(self.FIELDNAMES)).add({
            "topic": topic,
            "timestamp": log_time / 1_000_000_000.0,
            "frame_id": msg.header.frame_id,
            "resolution": info.resolution,
            "width": info.width,
            "height": info.height,
            "origin_x": o.position.x,
            "origin_y": o.position.y,
            "origin_yaw": yaw,
            "data": base64.b64encode(zlib.compress(cells, 9)).decode("ascii"),
        })


# -- camera video ------------------------------------------------------------------------------

class Videos(Handler):
    """Each configured ``CompressedImage`` topic encoded to a WebM file beside the recording.

    The file lands in the run directory, named after the recording and the topic, and a row
    in ``videos`` says which topic it holds and what span of the run: the camera panel plays
    it, and a frame is decoded from it on request.

    * **Frames are spooled to disk, not held in memory.** The rate cannot be chosen until the
      last stamp is known, so the frames outlive the read; a 25 fps camera over half an hour
      is gigabytes of JPEG. Only each frame's length and stamp stays resident.
    * **The rate is constant**: ``(n - 1) / duration`` puts the first and last frames at their
      recorded moments.
    * **The keyframe interval is pinned** (``-g``), so a seek decodes from at most two seconds
      back -- seeking is what the panel does.

    Encoding needs ``ffmpeg`` where the table is built; without it the table fails with that
    reason rather than coming out empty. So does a named topic that gave no frame.
    """

    TABLE = "videos"
    FIELDNAMES = ["topic", "file", "t_start", "t_end", "fps", "frames"]
    DEFAULT_FPS = 30.0
    KEYFRAME_SECONDS = 2.0

    def __init__(self, streams: Sequence[Tuple[str, float]]):
        super().__init__()
        self._fps = dict(streams)
        #: Set by the builder: the run directory the files go to, and the recording's name.
        self.output_dir: Optional[str] = None
        self.bag_name = "rosbag2"
        self._spools: Dict[str, tuple] = {}
        self._ended = False

    def topics(self):
        return list(self._fps)

    def tables(self):
        return [self.TABLE]

    def message(self, topic, msg, typename, log_time):
        spool = self._spools.get(topic)
        if spool is None:
            if self.output_dir is None:
                raise HandlerError("videos: no run directory to write the video into")
            handle = tempfile.NamedTemporaryFile(  # pylint: disable=consider-using-with
                prefix=".webm-frames-", dir=self.output_dir, delete=False)
            spool = self._spools[topic] = (handle, [], [])
        data = bytes(msg.data)
        spool[0].write(data)
        spool[1].append(len(data))
        spool[2].append(log_time)

    def flush(self, context=None):
        # A video is an end-only table: its rate is known once the last frame is, and a
        # WebM cannot be appended to, so nothing is flushed before ``end`` has encoded.
        if not self._ended:
            return {}
        return super().flush(context)

    def end(self, recorded):
        buf = self._buffer(self.TABLE, fixed(self.FIELDNAMES))
        self._ended = True
        try:
            # A named topic that gave no frame fails the table, as a required TF frame does:
            # a camera panel would otherwise say "no video" for a topic that was never there.
            missing = sorted(t for t in self._fps if t not in self._spools)
            if missing:
                raise HandlerError(f"videos: no frames on {', '.join(missing)} in this "
                                   "recording; check the topic is recorded")
            if self._spools and shutil.which("ffmpeg") is None:
                raise HandlerError("videos: ffmpeg is not installed where this campaign's "
                                   "tables are built")
            for topic, (handle, sizes, stamps) in sorted(self._spools.items()):
                buf.add(self._encode(topic, handle, sizes, stamps))
        finally:
            for handle, _sizes, _stamps in self._spools.values():
                handle.close()
                with contextlib.suppress(OSError):
                    os.unlink(handle.name)
            self._spools = {}

    def _encode(self, topic, handle, sizes, stamps) -> dict:
        n = len(sizes)
        duration_s = (stamps[-1] - stamps[0]) / 1e9 if n > 1 else 0.0
        fps = (n - 1) / duration_s if duration_s > 0 else self._fps[topic]
        name = f"{self.bag_name}_{re.sub(r'[^a-zA-Z0-9]+', '_', topic).strip('_')}.webm"
        output = os.path.join(self.output_dir, name)
        command = ["ffmpeg", "-y", "-loglevel", "error",
                   "-f", "image2pipe", "-vcodec", "mjpeg", "-r", f"{fps:.6f}", "-i", "pipe:0",
                   "-c:v", "libvpx-vp9", "-crf", "10", "-b:v", "0",
                   "-g", str(max(1, round(fps * self.KEYFRAME_SECONDS))),
                   "-deadline", "realtime", "-cpu-used", "8", "-threads", "1", output]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE) as proc:
            handle.flush()
            handle.seek(0)
            try:
                for size in sizes:
                    proc.stdin.write(handle.read(size))
            except BrokenPipeError:
                pass
            _, stderr = proc.communicate()
        if proc.returncode != 0:
            raise HandlerError(f"videos: ffmpeg failed on {topic}: "
                               f"{stderr.decode(errors='replace').strip()[:500]}")
        # Stamps in seconds, like every other table's, so a moment found in one is directly
        # comparable here and with the run view's playback clock.
        return {"topic": topic, "file": name, "t_start": stamps[0] / 1e9,
                "t_end": stamps[-1] / 1e9, "fps": round(fps, 6), "frames": n}


# -- roqsim's own recording ------------------------------------------------------------------

def _sample_times(msg: dict) -> Tuple[float, float]:
    """``(sim s, wall epoch s)`` of one sample document, both required."""
    return float(msg["t"]), float(msg["w"])


#: The rows of a ``cbor`` ``poses`` channel's array, in order, as its ``fields`` metadata states.
SIM_POSE_FIELDS = ("x", "y", "z", "qx", "qy", "qz", "qw", "vx", "vy", "vz", "wx", "wy", "wz")


class _TrackLayout:
    """How one track channel's messages are read, from its channel record.

    A ``json`` channel's message names every value (``{"bodies": {name: [13]}}``,
    ``{"q": {name: v}}``). A ``cbor`` channel's message holds integers only: the names are the
    channel's metadata (*names_key*, a JSON array), and an integer ``k`` is the value
    ``k / 10**decimals`` -- divided, which gives back exactly the double of the value rounded
    to that many decimals, where multiplying by ``10**-decimals`` would not.
    """

    def __init__(self, table: str, topic: str, encoding: str, metadata: Dict[str, str],
                 names_key: str, fields: Optional[Sequence[str]] = None):
        self.encoding = encoding
        self.names: List[str] = []
        self.scale = 1
        if encoding == JSON_ENCODING:
            return
        if encoding != CBOR_ENCODING:
            raise HandlerError(f"{table}: channel {topic!r} has message encoding {encoding!r}, "
                               "not json or cbor")
        for key in (names_key, "decimals") + (("fields",) if fields else ()):
            if key not in metadata:
                raise HandlerError(f"{table}: cbor channel {topic!r} has no {key!r} in its "
                                   "metadata")
        try:
            names = json.loads(metadata[names_key])
            decimals = int(metadata["decimals"])
            stated = json.loads(metadata["fields"]) if fields else None
        except (ValueError, TypeError) as exc:
            raise HandlerError(f"{table}: cbor channel {topic!r} has unreadable metadata: "
                               f"{exc}") from exc
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise HandlerError(f"{table}: cbor channel {topic!r} states {names_key!r} as "
                               f"{metadata[names_key]!r}, not a JSON array of names")
        self.names = names
        if fields and stated != list(fields):
            raise HandlerError(f"{table}: cbor channel {topic!r} states fields {stated}, "
                               f"not {list(fields)}")
        if decimals < 0:
            raise HandlerError(f"{table}: cbor channel {topic!r} states {decimals} decimals")
        self.scale = 10 ** decimals

    def values(self, table: str, array, shape: Tuple[int, ...], what: str) -> np.ndarray:
        """*array* as values, refused unless it is an integer array of *shape*."""
        if not isinstance(array, np.ndarray) or array.dtype.kind not in "iu":
            raise HandlerError(f"{table}: {what} is not an integer typed array")
        if array.shape != shape:
            raise HandlerError(f"{table}: {what} has shape {array.shape}, not {shape}")
        return array / self.scale


#: The pose contract as the simulator writes it: one exact clock, its wall-time bridge, and no
#: ``stamp``, since ``timestamp`` is already the measurement.
SIM_POSE_FIELDNAMES = [
    "timestamp", "wall_time", "frame",
    "position.x", "position.y", "position.z",
    "orientation.x", "orientation.y", "orientation.z", "orientation.w",
    "twist.linear.x", "twist.linear.y", "twist.linear.z",
    "twist.angular.x", "twist.angular.y", "twist.angular.z",
]


class SimPoses(Handler):
    """The ``poses`` channel of roqsim's recording: one row per named body per sample.

    The pose contract's columns (:data:`SIM_POSE_FIELDNAMES`): ``timestamp`` is the simulated
    second the pose was true, ``wall_time`` the epoch second of the same sample, ``frame`` the
    body's name, the quaternion in ``(x, y, z, w)`` order and a world-frame twist. A body
    whose vector is not the thirteen values the contract states fails the table.

    The channel is read by its message encoding (see :class:`_TrackLayout`): ``json``, a map of
    body name to its thirteen values; ``cbor``, a ``pose`` array of thirteen rows (the
    :data:`SIM_POSE_FIELDS`) by one column per body of the channel's ``bodies``.
    """

    TOPIC = "poses"
    TABLE = "sim_poses"

    def __init__(self):
        super().__init__()
        self._layout: Optional[_TrackLayout] = None  # no channel record met: JSON

    def topics(self):
        return [self.TOPIC]

    def tables(self):
        return [self.TABLE]

    def channel(self, topic, encoding, metadata):
        self._layout = _TrackLayout(self.TABLE, topic, encoding, metadata, "bodies",
                                    SIM_POSE_FIELDS)

    def _bodies(self, msg, sim):
        layout = self._layout
        if layout is None or layout.encoding == JSON_ENCODING:
            yield from msg["bodies"].items()
            return
        if "pose" not in msg:
            raise HandlerError(f"sim_poses: a cbor message at t={sim} has no 'pose'")
        values = layout.values(self.TABLE, msg["pose"],
                               (len(SIM_POSE_FIELDS), len(layout.names)), f"'pose' at t={sim}")
        yield from zip(layout.names, values.T.tolist())

    def message(self, topic, msg, typename, log_time):
        sim, wall = _sample_times(msg)
        buf = self._buffer(self.TABLE, fixed(SIM_POSE_FIELDNAMES))
        for frame, values in self._bodies(msg, sim):
            if len(values) != 13:
                raise HandlerError(f"sim_poses: body {frame!r} has {len(values)} values at "
                                   f"t={sim}, not the 13 of the pose contract")
            x, y, z, qx, qy, qz, qw, vx, vy, vz, wx, wy, wz = (float(v) for v in values)
            buf.add({
                "timestamp": sim, "wall_time": wall, "frame": frame,
                "position.x": x, "position.y": y, "position.z": z,
                "orientation.x": qx, "orientation.y": qy, "orientation.z": qz,
                "orientation.w": qw,
                "twist.linear.x": vx, "twist.linear.y": vy, "twist.linear.z": vz,
                "twist.angular.x": wx, "twist.angular.y": wy, "twist.angular.z": wz,
            })

    def end(self, recorded):
        if self.TOPIC in recorded:
            self._buffer(self.TABLE, fixed(SIM_POSE_FIELDNAMES))


class SimJoints(Handler):
    """The ``joints`` channel: one row per hinge or slide joint per sample, its position.

    Read by the channel's message encoding (see :class:`_TrackLayout`): ``json``, a map of
    joint name to position; ``cbor``, a ``q`` array of one value per joint of the channel's
    ``joints``.
    """

    TOPIC = "joints"
    TABLE = "joint_states"
    FIELDNAMES = ["timestamp", "wall_time", "joint", "position"]

    def __init__(self):
        super().__init__()
        self._layout: Optional[_TrackLayout] = None  # no channel record met: JSON

    def topics(self):
        return [self.TOPIC]

    def tables(self):
        return [self.TABLE]

    def channel(self, topic, encoding, metadata):
        self._layout = _TrackLayout(self.TABLE, topic, encoding, metadata, "joints")

    def _joints(self, msg, sim):
        layout = self._layout
        if layout is None or layout.encoding == JSON_ENCODING:
            return msg["q"].items()
        if "q" not in msg:
            raise HandlerError(f"joint_states: a cbor message at t={sim} has no 'q'")
        values = layout.values(self.TABLE, msg["q"], (len(layout.names),), f"'q' at t={sim}")
        return zip(layout.names, values.tolist())

    def message(self, topic, msg, typename, log_time):
        sim, wall = _sample_times(msg)
        buf = self._buffer(self.TABLE, fixed(self.FIELDNAMES))
        for joint, position in self._joints(msg, sim):
            buf.add({"timestamp": sim, "wall_time": wall, "joint": joint,
                     "position": float(position)})

    def end(self, recorded):
        if self.TOPIC in recorded:
            self._buffer(self.TABLE, fixed(self.FIELDNAMES))


class SimClock(Clock):
    """The ``clock`` channel: the simulator's own wall -> sim samples, decimated like
    :class:`Clock`'s, into the same ``clock_map`` table.

    Each message is ``{"wall_ts": epoch s, "sim_ts": sim s}``, taken inside the simulator at
    a capture step, so a stepped run with no ROS recording at all gets the clock map its
    derived tables need.
    """

    TOPIC = "clock"

    def message(self, topic, msg, typename, log_time):
        keep = self._decimator.offer(float(msg["wall_ts"]), float(msg["sim_ts"]))
        if keep is not None:
            self._buffer(self.TABLE, fixed(["wall_ts", "sim_ts"])).add(
                {"wall_ts": keep[0], "sim_ts": keep[1]})


class _LastMetadata(Handler):
    """A table from the last metadata record of one name: the row is known at the end.

    The recording writes the record at start and again whenever what it describes changes,
    and the reader takes the last; so nothing is flushed before ``end``, as with
    :class:`Videos`, and a session following the run gives the table when the run closes.
    """

    NAME = ""

    def __init__(self):
        super().__init__()
        self._last: Optional[dict] = None
        self._ended = False

    def topics(self):
        return []

    def metadata(self, name, data):
        if name != self.NAME:
            return
        try:
            self._last = json.loads(data["json"])
        except KeyError as exc:
            raise HandlerError(f"{self.NAME}: the metadata record carries no 'json' key "
                               f"(keys: {', '.join(sorted(data)) or 'none'})") from exc

    def flush(self, context=None):
        if not self._ended:
            return {}
        return super().flush(context)

    def end(self, recorded):
        self._ended = True
        if self._last is not None:
            self._rows(self._last)

    def _rows(self, record: dict) -> None:
        raise NotImplementedError


def _fraction_text(value) -> Optional[str]:
    """A rate as ``num/den`` text: the recording states it as a ``[num, den]`` pair."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return f"{int(value[0])}/{int(value[1])}"
    raise HandlerError(f"sim_recording: capture_fps is {value!r}, not a [num, den] pair")


class SimRecording(_LastMetadata):
    """``roqsim.recording`` metadata -> ``sim_recording``: one row, the run's provenance.

    ``world`` is the world as the record names it; ``overrides_json``, ``packages_json`` and
    ``model_json`` are JSON text of the record's ``overrides``, ``packages`` and ``model``;
    ``capture_fps`` is ``num/den`` text and ``timestep`` the physics step in seconds.
    """

    NAME = "roqsim.recording"
    TABLE = "sim_recording"
    FIELDNAMES = ["format_version", "world", "overrides_json", "seed", "packages_json",
                  "capture_fps", "timestep", "model_json"]

    def tables(self):
        return [self.TABLE]

    def _rows(self, record):
        world = record.get("world")
        seed = record.get("seed")
        self._buffer(self.TABLE, fixed(self.FIELDNAMES)).add({
            "format_version": record.get("format_version"),
            "world": world if world is None or isinstance(world, str) else json_text(world),
            "overrides_json": json_text(record.get("overrides")),
            "seed": None if seed is None else int(seed),
            "packages_json": json_text(record.get("packages")),
            "capture_fps": _fraction_text(record.get("capture_fps")),
            "timestep": None if record.get("timestep") is None else float(record["timestep"]),
            "model_json": json_text(record.get("model")),
        })


class SimEntities(_LastMetadata):
    """``roqsim.entities`` metadata -> ``sim_entities``: the final roster, one row each.

    The roster is written again whenever it changes, and the last one is the run's: an
    entity despawned mid-run is a row with ``present`` 0, not a missing row.
    """

    NAME = "roqsim.entities"
    TABLE = "sim_entities"
    FIELDNAMES = ["name", "kind", "body", "present"]

    def tables(self):
        return [self.TABLE]

    def _rows(self, record):
        buf = self._buffer(self.TABLE, fixed(self.FIELDNAMES))
        for entity in record["entities"]:
            present = entity.get("present")
            buf.add({"name": entity["name"], "kind": entity.get("kind"),
                     "body": entity.get("body"),
                     "present": None if present is None else int(bool(present))})


__all__ = ["ActionTopics", "Clock", "Costmaps", "Handler", "HandlerError", "LEVEL_BY_NAME",
           "Nav2BtLog", "POSE_FIELDNAMES", "Rosout", "SIM_POSE_FIELDNAMES", "SIM_POSE_FIELDS",
           "SimClock",
           "SimEntities", "SimJoints", "SimPoses", "SimRecording", "TfPoses", "TopicTable",
           "Videos"]
