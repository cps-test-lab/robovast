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

"""The ROS 2 topics a roqsim run's recording gives, read as if they were a bag.

A roqsim recording (format 5) keeps every output the simulator gave, as the endpoint gave it
(``outputs/<path>``), and what the run's ROS 2 bridge made of each endpoint: its topic, type,
rate and frame hints (the ``roqsim.transports`` metadata). The bridge's messages are therefore
in the recording, and a run's live bag need not hold them.

This reads them back as the bridge published them -- through ``roqsim_ros_messages``, the
converter the bridge itself publishes with, so a message here is the bridge's message byte for
byte -- and hands each to the same handlers a bag's messages go to. A table of such a topic has
the name it has from a live bag (``rosbag2_odom``) and the same rows, with two differences, both
by construction:

* **its window is the live bag's**: the recording covers the whole run and the recorder
  subscribes later and stops earlier, so rows outside the live bag's span are left out and the
  tables of the stack and of the simulator cover the same time;
* **``timestamp`` is the bridge's stamp**, the sim time of the step that published the message,
  where a live bag logs when the recorder received it -- the same step or a tick later.

Which topics: the outputs the bridge bound that the recording stores (``record: stored``), less
those the live bag keeps whatever the campaign asks (:data:`LEFT_TO_LIVE`). Listing them reads the
recording's metadata only; reading their messages needs ``roqsim_ros_messages``, and a build
without it fails each such table by name rather than leaving it empty.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Dict, Iterable, List, Optional, Tuple

from .decode import BagReport, TopicStats, segments
from .definitions import TypeCatalog
from .handlers import Handler, HandlerError
from .registry import ROQSIM_TOPICS

#: Topics the bridge publishes that the live bag keeps: ``/tf`` and ``/tf_static`` are shared with
#: the stack's own publishers and a recorder cannot keep one publisher's frames of a topic, and
#: ``/clock`` is no measurement.
LEFT_TO_LIVE = frozenset({"/tf", "/tf_static", "/clock"})

#: Where a configuration records which topics its live bag left out, and why
#: (``<campaign>/<config>/_config/recording.config``); RoboVAST writes it when it composes.
RECORDING_CONFIG = "recording.config"

_TRANSPORTS = "roqsim.transports"
_ENDPOINTS = "roqsim.endpoints"
_OUTPUTS = "outputs/"


def left_out(campaign_dir: str, config_name: str) -> Dict[str, str]:
    """``{topic: given_as}`` of what *config_name*'s live bag left out, from its
    ``recording.config``: ``stored`` or ``rebuilt`` where the simulator's recording gives the
    topic, ``on_demand`` for a stream the simulator computed only while subscribed (a row
    without ``given_as``). Empty without the file."""
    import yaml  # pylint: disable=import-outside-toplevel
    path = os.path.join(campaign_dir, config_name, "_config", RECORDING_CONFIG)
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    return {row["topic"]: row.get("given_as", "on_demand")
            for row in (doc.get("ros2") or {}).get("left_out") or [] if row.get("topic")}


def left_out_note(campaign_dir: str, config_name: str, run_key: str, topic: str,
                  recorded: Dict[str, str]) -> Optional[str]:
    """Why *topic* is not in run *run_key*'s bag, when its live bag left it out, and where it
    is to be had; ``None`` when the bag holds it or nothing says it was left out."""
    given = left_out(campaign_dir, config_name).get(topic)
    if given is None or topic in recorded:
        return None
    campaign = os.path.basename(os.path.normpath(campaign_dir))
    how = ("the simulator's recording keeps it" if given in ("stored", "rebuilt")
           else "the simulator computed it only while subscribed, and its recording keeps "
                "what it needs to draw it again")
    return (f"{topic} is not in run {run_key}'s bag: the run left it out of what it recorded "
            f"live ({how}). The run's whole bag, with it, is written on request: "
            f"vast campaign export {campaign} --bags mcap --run {run_key}")


def _canonical(type_name: str) -> str:
    """``nav_msgs.msg.Odometry`` or ``nav_msgs/Odometry`` as ``nav_msgs/msg/Odometry``."""
    parts = type_name.replace(".", "/").split("/")
    return f"{parts[0]}/msg/{parts[1]}" if len(parts) == 2 else "/".join(parts)


def _recording_file(bag_dir: str) -> Optional[str]:
    files = segments(bag_dir)
    return files[0] if len(files) == 1 else None


@lru_cache(maxsize=4096)
def _read_metadata(path: str, mtime_ns: int, size: int) -> Tuple[dict, frozenset]:
    """The last ``roqsim.transports`` and ``roqsim.endpoints`` documents and the output channels
    of the finished recording at *path*; empty while it has no summary."""
    del mtime_ns, size                    # the cache key: a changed file is a new entry
    from mcap.reader import make_reader  # pylint: disable=import-outside-toplevel
    docs: dict = {}
    outputs: set = set()
    try:
        with open(path, "rb") as fh:
            reader = make_reader(fh)
            summary = reader.get_summary()
            if summary is None:
                return {}, frozenset()
            outputs = {c.topic[len(_OUTPUTS):] for c in summary.channels.values()
                       if c.topic.startswith(_OUTPUTS)}
            for record in reader.iter_metadata():
                if record.name in (_TRANSPORTS, _ENDPOINTS):
                    docs[record.name] = json.loads(record.metadata.get("json") or "{}")
    except Exception:  # noqa: BLE001 - an unfinished or unreadable file lists nothing
        return {}, frozenset()
    return docs, frozenset(outputs)


def bridge_topics(bag_dir: str) -> Dict[str, str]:
    """``{topic: type}`` the run's ROS 2 bridge published from outputs the recording stores.

    Read from the recording's metadata alone, so listing needs no simulator. A recording with
    no ROS 2 bridge, or one still being written, gives none.
    """
    path = _recording_file(bag_dir)
    if path is None:
        return {}
    try:
        stat = os.stat(path)
    except OSError:
        return {}
    docs, outputs = _read_metadata(path, stat.st_mtime_ns, stat.st_size)
    records = {row.get("path"): row.get("record")
               for row in (docs.get(_ENDPOINTS) or {}).get("endpoints") or []}
    topics: Dict[str, str] = {}
    for bridge in (docs.get(_TRANSPORTS) or {}).get("transports") or []:
        if bridge.get("backend") != "ros2":
            continue
        for path_, binding in (bridge.get("bindings") or {}).items():
            topic = binding.get("topic")
            if (binding.get("direction") != "out" or not topic or binding.get("static")
                    or topic in LEFT_TO_LIVE or records.get(path_) != "stored"
                    or path_ not in outputs):
                continue
            topics.setdefault(topic, _canonical(binding.get("type", "")))
    return topics


def decode_recording(bag_dir: str, handlers: Iterable[Handler],
                     window: Optional[Tuple[float, float]] = None) -> BagReport:
    """Feed *handlers* the bridge's messages of their topics, from the recording in *bag_dir*.

    *window* is ``(start, stop)`` in sim seconds: the live bag's span, outside which no message
    is given. A topic the converter refuses (the recording kept too few of its values, a type
    it cannot write) fails the handlers that read it, naming why; a missing
    ``roqsim_ros_messages`` fails every handler.
    """
    handlers = list(handlers)
    report = BagReport(bag_dir)
    report.segments = segments(bag_dir)
    path = _recording_file(bag_dir)
    active = list(handlers)

    def fail(handler, reason):
        if handler in active:
            active.remove(handler)
            report.failed[handler] = reason

    if path is None:
        for handler in handlers:
            fail(handler, f"HandlerError: {bag_dir} holds no single recording file")
        return report
    try:
        # pylint: disable=import-outside-toplevel
        from roqsim_ros_messages import msg as ros_msg
        from roqsim_ros_messages.export import Export
    except ImportError as exc:
        for handler in handlers:
            fail(handler, "HandlerError: the tables of a roqsim run's simulator topics are read "
                          f"through roqsim_ros_messages, which is not installed here ({exc})")
        return report
    if not hasattr(Export, "messages"):
        for handler in handlers:
            fail(handler, "HandlerError: the installed roqsim_ros_messages has no "
                          "Export.messages; it needs a roqsim that gives a run's bag messages")
        return report

    wanted: Dict[str, List[Handler]] = {}
    for handler in handlers:
        for topic in handler.topics():
            wanted.setdefault(topic, []).append(handler)
    catalog = TypeCatalog()
    for handler in handlers:
        handler.fields_of = catalog.fields
    recorded: Dict[str, str] = {}
    try:
        with Export(path) as export:
            plans = [p for p in export.plan(rebuild=False)
                     if p.topic in wanted and not p.left_out]
            for plan in plans:
                if plan.refused:
                    for handler in wanted[plan.topic]:
                        fail(handler, f"HandlerError: {plan.topic} cannot be given from the "
                                      f"recording: {plan.refused}")
                    continue
                recorded[plan.topic] = plan.type
                report.topics[plan.topic] = TopicStats(type=plan.type)
                if not catalog.knows(plan.type):
                    catalog.add_definition(plan.type, "ros2msg", ros_msg.schema(plan.type))
            for missing in sorted(set(wanted) - {p.topic for p in plans}):
                for handler in wanted[missing]:
                    fail(handler, f"HandlerError: the run's ROS 2 bridge published no {missing} "
                                  "the recording keeps")
            start, stop = window if window is not None else (None, None)
            live_plans = [p for p in plans if not p.refused]
            for m in export.messages(live_plans, start=start, stop=stop):
                stats = report.topics[m.topic]
                stats.messages += 1
                stats.bytes += len(m.data)
                readers = [h for h in wanted.get(m.topic, ()) if h in active]
                if not readers:
                    continue
                msg = catalog.deserialize(m.data, m.type)
                for handler in readers:
                    try:
                        handler.message(m.topic, msg, m.type, m.log_time)
                    except Exception as exc:  # noqa: BLE001
                        fail(handler, f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 - the recording or its bridge record is unreadable
        for handler in list(active):
            fail(handler, f"HandlerError: {os.path.basename(path)}: {exc}")
        return report
    for handler in list(active):
        try:
            handler.end(dict(recorded))
        except Exception as exc:  # noqa: BLE001 - HandlerError, or a handler's own bug
            fail(handler, f"{type(exc).__name__}: {exc}")
    return report


def live_window(bag_info: Optional[dict], clock=None) -> Optional[Tuple[float, float]]:
    """The live bag's span in sim seconds, from its ``rosbag2_bagfile_information``.

    A bag recorded on the simulator's clock logs sim time, and its span is read as it is. One
    recorded on wall time is mapped through *clock*, a callable giving the recording's
    ``(wall, sim)`` pairs in order, asked only then; without them it has no window, and that is
    an error rather than the whole run.
    """
    if not bag_info:
        return None
    try:
        start_ns = int(bag_info["starting_time"]["nanoseconds_since_epoch"])
        duration_ns = int(bag_info["duration"]["nanoseconds"])
    except (KeyError, TypeError, ValueError):
        return None
    start, stop = start_ns / 1e9, (start_ns + duration_ns) / 1e9
    if start < WALL_EPOCH_FLOOR_S:
        return start, stop
    pairs = clock() if clock is not None else []
    if not pairs:
        raise HandlerError("the run's bag was recorded on wall time and its recording has no "
                           "clock to map that onto sim time")
    return _sim_at(pairs, start), _sim_at(pairs, stop)


#: A log time below this many seconds since the epoch (2001) is sim time, not wall time.
WALL_EPOCH_FLOOR_S = 1e9


def _sim_at(clock: list, wall: float) -> float:
    import bisect  # pylint: disable=import-outside-toplevel
    walls = [w for w, _ in clock]
    i = bisect.bisect_left(walls, wall)
    if i <= 0:
        return clock[0][1]
    if i >= len(clock):
        return clock[-1][1]
    (w0, s0), (w1, s1) = clock[i - 1], clock[i]
    return s0 if w1 == w0 else s0 + (s1 - s0) * (wall - w0) / (w1 - w0)


__all__ = ["LEFT_TO_LIVE", "RECORDING_CONFIG", "ROQSIM_TOPICS", "bridge_topics",
           "decode_recording", "left_out", "left_out_note", "live_window"]
