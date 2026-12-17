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
* **``timestamp`` is the bridge's stamp** on the live bag's clock -- the sim time of the step
  that published the message, or for a bag recorded on wall time the simulator's wall time of
  that step (:class:`BagClock`) -- where a live bag logs when the recorder received it: the same
  step or a tick later.

Which topics: the outputs the bridge bound that the recording keeps -- stored as given
(``record: stored``) or drawn again from the recorded state (``record: rebuilt``) -- less those
the live bag keeps whatever the campaign asks (:data:`LEFT_TO_LIVE`). Listing them reads the
recording's metadata only; reading their messages needs ``roqsim_ros_messages``, and a rebuilt
one also the run's world, which roqsim rebuilds from where the recording names it. A build
without either fails each such table by name rather than leaving it empty.
"""

from __future__ import annotations

import json
import os
import struct
from functools import lru_cache
from typing import Dict, Iterable, List, Optional, Tuple

from mcap.exceptions import McapError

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
#: What reading a recording that is cut short or damaged raises: the file (OSError), its mcap
#: framing (McapError, struct.error), its records (ValueError, KeyError), and roqsim reading it
#: (its RecordingError, a RuntimeError).
UNREADABLE = (OSError, ValueError, KeyError, RuntimeError, McapError, struct.error)

#: How a recording keeps an output whose topic is read from it: as given, or drawn again.
_KEPT = ("stored", "rebuilt")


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


def promised_topics(campaign_dir: str, config_name: str) -> Dict[str, str]:
    """``{topic: type}`` *config_name*'s live bag left out because the simulator's recording
    keeps it (``stored`` or ``rebuilt`` in its ``recording.config``): the topics whose tables
    that recording owes, readable or not. Empty without the file."""
    import yaml  # pylint: disable=import-outside-toplevel
    path = os.path.join(campaign_dir, config_name, "_config", RECORDING_CONFIG)
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    return {row["topic"]: _canonical(row.get("type") or "")
            for row in (doc.get("ros2") or {}).get("left_out") or []
            if row.get("topic") and row.get("given_as") in _KEPT}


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
    except UNREADABLE:
        # Unfinished or unreadable, it lists nothing here: the topics the live bag left out to
        # it are still planned from recording.config, and their tables fail by name where the
        # recording is read (decode_recording).
        return {}, frozenset()
    return docs, frozenset(outputs)


def bridge_topics(bag_dir: str) -> Dict[str, str]:
    """``{topic: type}`` the run's ROS 2 bridge published from outputs the recording keeps,
    stored or rebuilt.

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
            if _recorded(binding, records.get(path_), path_ in outputs):
                topics.setdefault(binding["topic"], _canonical(binding.get("type", "")))
    return topics


def _recorded(binding: dict, record, is_output: bool) -> bool:
    """Whether the recording holds what *binding* published: an outgoing, non-static topic
    not left to the live bag, kept as *record*, and if ``stored``, one the run outputs."""
    topic = binding.get("topic")
    if binding.get("direction") != "out" or not topic or binding.get("static"):
        return False
    if topic in LEFT_TO_LIVE or record not in _KEPT:
        return False
    return record != "stored" or is_output


def decode_recording(bag_dir: str, handlers: Iterable[Handler],
                     clock: Optional["BagClock"] = None) -> BagReport:
    """Feed *handlers* the bridge's messages of their topics, from the recording in *bag_dir*.

    *clock* is the live bag's (:class:`BagClock`): no message outside its span is given, and
    each is given at the bag's log time of its stamp, so its rows share the time base of the
    stack's rows of the run. Without one every message is given, at its stamp. A topic the
    converter refuses (the recording kept too few of its values, a type it cannot write) fails
    the handlers that read it, naming why; a missing ``roqsim_ros_messages`` fails every
    handler.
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
            # Rebuilt streams too: only the wanted ones are drawn, and bulk ones (a camera) are
            # never wanted here, since they are no table.
            plans = [p for p in export.plan(rebuild=True)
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
            start, stop = clock.window if clock is not None else (None, None)
            to_bag = clock.to_bag if clock is not None else (lambda t: t)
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
                        handler.message(m.topic, msg, m.type, to_bag(m.log_time))
                    except Exception as exc:  # noqa: BLE001
                        fail(handler, f"{type(exc).__name__}: {exc}")
    except UNREADABLE as exc:      # the recording, or its bridge record, cannot be read
        for handler in list(active):
            fail(handler, f"HandlerError: {os.path.basename(path)}: {exc}")
        return report
    for handler in list(active):
        try:
            handler.end(dict(recorded))
        except Exception as exc:  # noqa: BLE001 - HandlerError, or a handler's own bug
            fail(handler, f"{type(exc).__name__}: {exc}")
    return report


class BagClock:
    """How a run's live bag logs time, against the simulator's clock its recording keeps.

    A bag recorded on the simulator's clock (``use_sim_time``) logs sim time, and a message's
    stamp is its log time as it is. One recorded on wall time logs the recorder's wall clock, and
    a stamp is mapped onto it through the recording's ``clock`` channel -- ``(wall, sim)`` pairs
    the simulator wrote as it ran -- so a simulator topic's rows and the stack's rows of one run
    share one time base. The mapping is the simulator host's wall clock, which the recorder's is
    taken to be.

    *bag_info* is the live bag's ``rosbag2_bagfile_information``; *pairs* a callable giving the
    recording's ``(wall, sim)`` pairs in seconds, asked only for a wall-time bag.
    """

    def __init__(self, bag_info: dict, pairs=None):
        try:
            start_ns = int(bag_info["starting_time"]["nanoseconds_since_epoch"])
            duration_ns = int(bag_info["duration"]["nanoseconds"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HandlerError(f"the run's bag says no span ({exc})") from exc
        start, stop = start_ns / 1e9, (start_ns + duration_ns) / 1e9
        #: Whether the bag logs sim time, so a stamp is a log time as it is.
        self.sim = start < WALL_EPOCH_FLOOR_S
        self._by_sim = None
        if self.sim:
            self.window = (start, stop)
            return
        clock = sorted(pairs() if pairs is not None else [])
        if not clock:
            raise HandlerError("the run's bag was recorded on wall time and its recording has "
                               "no clock to map that onto sim time")
        self.window = (_interpolate(clock, start), _interpolate(clock, stop))
        self._by_sim = sorted((sim, wall) for wall, sim in clock)

    def to_bag(self, sim_ns: int) -> int:
        """The bag's log time, in nanoseconds, of the sim time *sim_ns*."""
        if self.sim:
            return sim_ns
        return int(round(_interpolate(self._by_sim, sim_ns / 1e9) * 1e9))


#: A log time below this many seconds since the epoch (2001) is sim time, not wall time.
WALL_EPOCH_FLOOR_S = 1e9


def _interpolate(pairs: list, x: float) -> float:
    """*x* mapped through ``[(x, y), ...]`` sorted by x: linear between two pairs, and beyond the
    ends along the nearest two -- the recording samples its clock at its capture rate, so the
    run's first and last steps lie outside it."""
    import bisect  # pylint: disable=import-outside-toplevel
    if len(pairs) == 1:
        return pairs[0][1] + (x - pairs[0][0])
    xs = [a for a, _ in pairs]
    i = min(max(bisect.bisect_left(xs, x), 1), len(pairs) - 1)
    (x0, y0), (x1, y1) = pairs[i - 1], pairs[i]
    return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)


__all__ = ["BagClock", "LEFT_TO_LIVE", "RECORDING_CONFIG", "ROQSIM_TOPICS", "UNREADABLE",
           "bridge_topics", "promised_topics",
           "decode_recording", "left_out", "left_out_note"]
