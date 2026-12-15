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

"""One rosbag2 bag of a run from the bag recorded live and the simulator's part written later.

A roqsim run's live bag need not hold what the simulator published: ``roqsim rebuild --format
rosbag`` writes that part from the run's recording when it is asked for. This merges the two into
the bag a recorder of every topic would have left:

* **messages in log-time order**, the simulator's first at an equal log time -- the bridge
  published them in the step, before the stack received and answered them;
* **a topic in both is the rebuilt one's**, the live copy dropped; on the shared ``/tf`` a live
  message is dropped only when every transform in it is one of the bridge's (a parent and child
  the rebuilt ``/tf`` carries), so the stack's own transforms stay;
* **the live bag's split files in numeric order** (``_2`` before ``_10``);
* **the live bag's message definitions kept** (its ``message_definitions.json``), with those of the
  rebuilt types it lacks added, and ``metadata.yaml`` in rosbag2's shape, counts recomputed and
  *custom_data* added.

The output is one mcap file, zstd-compressed, in a new directory.
"""

from __future__ import annotations

import heapq
import json
import os
from typing import Dict, Iterator, Optional, Tuple

import yaml

from .decode import segments
from .definitions import SIDECAR_NAME, TypeCatalog
from .framing import McapTail, Message, Schema
from .recording_topics import WALL_EPOCH_FLOOR_S

BAG_METADATA = "metadata.yaml"
_TF = "tf2_msgs/msg/TFMessage"
#: The rosbag2 metadata version written, ROS 2 Jazzy's.
BAG_VERSION = 9


def _messages(bag_dir: str, order: int, to_bag=None) -> Iterator[tuple]:
    """``(log_time, order, topic, schema, channel, data, publish_time)`` of every message, file
    by file; with *to_bag*, each log and publish time mapped through it."""
    for path in segments(bag_dir):
        tail = McapTail(path)
        for record in tail.read():
            if not isinstance(record, Message):
                continue
            channel = tail.channels.get(record.channel_id)
            if channel is None:
                continue
            schema = tail.schemas.get(channel.schema_id)
            log_time, publish_time = record.log_time, record.publish_time
            if to_bag is not None:
                log_time, publish_time = to_bag(log_time), to_bag(publish_time)
            yield (log_time, order, channel.topic, schema, channel, bytes(record.data),
                   publish_time)


def _bag_info(bag_dir: str) -> dict:
    path = os.path.join(bag_dir, BAG_METADATA)
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return (yaml.safe_load(fh) or {}).get("rosbag2_bagfile_information") or {}


def _pairs(catalog: TypeCatalog, data: bytes) -> set:
    msg = catalog.deserialize(data, _TF)
    return {(t.header.frame_id, t.child_frame_id) for t in msg.transforms}


class WallClockBag(ValueError):
    """A live bag that logs wall time, merged without the run's clock."""


def merge_bags(live_dir: str, rebuilt_dir: str, out_dir: str,
               custom_data: Optional[Dict[str, str]] = None, clock=None) -> dict:
    """Write the merged bag into the new directory *out_dir*; ``{topic: messages}`` written.

    *clock* is the live bag's (:class:`~robovast_decode.recording_topics.BagClock`): the
    rebuilt bag logs the simulator's stamps, and a live bag recorded on wall time logs the
    recorder's wall clock, so the rebuilt messages are put on the live bag's clock before the
    two are merged. Without one, a live bag on sim time is merged as it is and one on wall time
    is refused (:class:`WallClockBag`): its messages and the rebuilt ones share no clock.
    """
    from mcap.writer import CompressionType, Writer  # pylint: disable=import-outside-toplevel

    if os.path.exists(out_dir) and os.listdir(out_dir):
        raise FileExistsError(f"{out_dir} exists and is not empty")
    if clock is None:
        first = next(_messages(live_dir, 1), None)
        if first is not None and first[0] / 1e9 >= WALL_EPOCH_FLOOR_S:
            raise WallClockBag(f"the live bag {live_dir} logs wall time and the simulator's part "
                               "sim time, and no clock was given to put one on the other")
    os.makedirs(out_dir, exist_ok=True)
    to_bag = None if clock is None or clock.sim else clock.to_bag
    catalog = TypeCatalog()
    rebuilt_topics: Dict[str, Tuple] = {}
    bridge_tf: set = set()
    for _, _, topic, schema, channel, data, _ in _messages(rebuilt_dir, 0):
        rebuilt_topics.setdefault(topic, (schema, channel))
        if schema is not None and schema.name == _TF:
            if not catalog.knows(_TF):
                catalog.ensure(_TF)
            bridge_tf |= _pairs(catalog, data)

    def keep(item) -> bool:
        _, _, topic, schema, _, data, _ = item
        if schema is not None and schema.name == _TF and topic in rebuilt_topics:
            return not _pairs(catalog, data) <= bridge_tf
        return topic not in rebuilt_topics

    name = os.path.basename(os.path.normpath(out_dir))
    path = os.path.join(out_dir, f"{name}_0.mcap")
    counts: Dict[str, int] = {}
    types: Dict[str, str] = {}
    qos: Dict[str, str] = {}
    bounds = []
    with open(path, "wb") as fh:
        writer = Writer(fh, compression=CompressionType.ZSTD)
        writer.start(profile="ros2", library="robovast_decode.merge")
        schema_ids: Dict[str, int] = {}
        channel_ids: Dict[str, int] = {}
        live = (i for i in _messages(live_dir, 1) if keep(i))
        for log_time, _, topic, schema, channel, data, publish_time in heapq.merge(
                _messages(rebuilt_dir, 0, to_bag), live, key=lambda i: (i[0], i[1])):
            if topic not in channel_ids:
                key = schema.name if schema is not None else ""
                if key not in schema_ids:
                    schema_ids[key] = (writer.register_schema(schema.name, schema.encoding,
                                                              bytes(schema.data))
                                       if schema is not None else 0)
                channel_ids[topic] = writer.register_channel(
                    topic, channel.message_encoding, schema_ids[key], dict(channel.metadata))
                types[topic] = schema.name if schema is not None else channel.message_encoding
                qos[topic] = channel.metadata.get("offered_qos_profiles", "")
            # Each message keeps its own publish time: the live recorder's, or the rebuilt one's
            # on the live bag's clock; it is not its log time.
            writer.add_message(channel_ids[topic], log_time, data, publish_time)
            counts[topic] = counts.get(topic, 0) + 1
            bounds = [min(bounds[0], log_time), max(bounds[1], log_time)] if bounds else [
                log_time, log_time]
        writer.finish()
    _write_sidecar(live_dir, rebuilt_dir, out_dir)
    _write_metadata(out_dir, os.path.basename(path), _bag_info(live_dir), counts, types, qos,
                    bounds, custom_data)
    return counts


def _write_sidecar(live_dir: str, rebuilt_dir: str, out_dir: str) -> None:
    """The live bag's definitions, and those of the rebuilt bag's types it lacks."""
    definitions: Dict[str, str] = {}
    sidecar = os.path.join(live_dir, SIDECAR_NAME)
    if os.path.isfile(sidecar):
        with open(sidecar, encoding="utf-8") as fh:
            definitions = json.load(fh)
    for path in segments(rebuilt_dir):
        tail = McapTail(path)
        for record in tail.read():
            if (isinstance(record, Schema) and record.encoding == "ros2msg" and record.data
                    and record.name not in definitions):
                definitions[record.name] = bytes(record.data).decode("utf-8")
    if definitions:
        with open(os.path.join(out_dir, SIDECAR_NAME), "w", encoding="utf-8") as fh:
            json.dump(definitions, fh, indent=1, sort_keys=True)


def _write_metadata(out_dir, file_name, live_info, counts, types, qos, bounds, custom_data):
    start, end = (bounds or [0, 0])
    live_topics = {t["topic_metadata"]["name"]: t["topic_metadata"]
                   for t in live_info.get("topics_with_message_count") or []
                   if "topic_metadata" in t}
    rows = []
    for topic in sorted(counts):
        meta = dict(live_topics.get(topic) or {})
        meta.update({"name": topic, "type": types[topic], "serialization_format": "cdr"})
        if "offered_qos_profiles" not in meta:
            meta["offered_qos_profiles"] = yaml.safe_load(qos[topic]) if qos[topic] else []
        meta.setdefault("type_description_hash", "")
        rows.append({"topic_metadata": meta, "message_count": counts[topic]})
    total = sum(counts.values())
    custom = dict(live_info.get("custom_data") or {})
    custom.update(custom_data or {})
    doc = {"rosbag2_bagfile_information": {
        "version": BAG_VERSION,
        "storage_identifier": "mcap",
        "duration": {"nanoseconds": end - start},
        "starting_time": {"nanoseconds_since_epoch": start},
        "message_count": total,
        "topics_with_message_count": rows,
        "compression_format": "",
        "compression_mode": "",
        "relative_file_paths": [file_name],
        "files": [{"path": file_name, "starting_time": {"nanoseconds_since_epoch": start},
                   "duration": {"nanoseconds": end - start}, "message_count": total}],
        "custom_data": custom,
        "ros_distro": live_info.get("ros_distro", "jazzy"),
    }}
    with open(os.path.join(out_dir, BAG_METADATA), "w", encoding="utf-8") as fh:
        yaml.safe_dump(doc, fh, sort_keys=False)


def simulator_part(record: dict, given_as: Dict[str, str]) -> Dict[str, str]:
    """``custom_data`` saying what the merged bag's simulator part is, from the JSON record
    ``roqsim rebuild --format rosbag`` printed and ``{topic: given_as}`` of the run's
    ``recording.config``.

    Per camera topic the rebuild drew, ``robovast.frames.<topic>`` is one of:

    * ``run`` -- drawn on the kind of device the run drew on, a stream the run drew at every tick;
    * ``as_run_would`` -- the same device, a stream the simulator drew only while something
      subscribed, so the run may not have drawn it;
    * ``rerendered`` -- another kind of device: the frames are not the run's pixels;
    * ``unknown`` -- the recording does not say what the run drew on.

    ``robovast.frames.renderer`` says what the rebuild drew on, whichever label: its contexts as
    the rebuild reported them (backend, device and, where the simulator reports one, a software
    renderer's thread count).
    """
    gl = record.get("gl") or {}
    same = gl.get("same_device")
    out = {"robovast.simulator_part": "roqsim rebuild --format rosbag"}
    for row in record.get("topics") or []:
        if row.get("source") != "rebuilt" or not row.get("messages"):
            continue
        if same is None:
            label = "unknown"
        elif not same:
            label = "rerendered"
        elif given_as.get(row["topic"]) == "on_demand":
            label = "as_run_would"
        else:
            label = "run"
        out[f"robovast.frames.{row['topic']}"] = label
    if len(out) > 1 and gl.get("rebuild"):
        out["robovast.frames.renderer"] = json.dumps(gl["rebuild"], sort_keys=True)
    if same is False:
        out["robovast.frames.devices"] = json.dumps(
            {"run": gl.get("run"), "rebuild": gl.get("rebuild")}, sort_keys=True)
    return out


__all__ = ["WallClockBag", "merge_bags", "simulator_part"]
