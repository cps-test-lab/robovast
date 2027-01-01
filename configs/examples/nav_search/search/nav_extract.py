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

"""Score a crossing: how close it came, how long it took, and how it went wrong.

**A margin, not a verdict.** ``failure_rate`` is a proportion over N runs, so with 3 runs
it has 4 reachable values -- and against a sharp physical threshold nearly every cell lands
on 0 or 1. A score that is exactly 0.0 or 1.0 for almost every configuration is a cliff,
and no search climbs a cliff.

A run can fail three ways here and no single quantity covers them: ``min_clearance`` is
*large* for a run that timed out on the far side of the room without ever approaching the
barrier. So the objective is the STL-style minimum over one margin per failure mode ::

    robustness = min( (min_clearance - contact)  / clearance_scale,
                      (timeout - t_trial)        / timeout,
                      (arrival_radius - d_goal)  / path_scale )

Continuous, signed, negative means failed or closer than ``contact``, and it degrades
gracefully: a run that merely *nearly* came too close scores just above zero rather than
jumping to "passed".

**There is no floor, and that is what keeps the values distinct.** A margin below -1 means
what it says -- missed by more than the whole scale -- and stays ordered against its
neighbours, which is what lets an adversarial search keep descending after its first failure
instead of going blind. Clamping is what destroys that: every cell past the clamp becomes the
same number.

That is worth stating precisely, because an earlier version of this docstring credited the
wrong change. It reported a plateau under threshold denominators and a cure under scale
denominators -- but that comparison moved two things at once, the denominator AND a floor at
-1, and it was the floor doing the work. Measured on 16 cells x 15 repeats, holding everything
else fixed:

===================================================  ==========  =======
scheme                                               distinct    <= -1
===================================================  ==========  =======
thresholds as denominators, floor at -1                   2/16     15/16
thresholds as denominators, no floor                     16/16     15/16
scales as denominators, no floor                         16/16      0/16
===================================================  ==========  =======

Removing the clamp alone restores every distinct value with the denominators unchanged. So a
future change here should not expect the denominator to protect it from a plateau -- only the
absence of a clamp does that.

**Each margin is still divided by a SCALE rather than its own threshold**, for a different
and equally load-bearing reason: a threshold answers *did it fail*, a scale answers *by how
much*, and the three margins have to be able to reach comparable depths or the deepest one
decides every score on its own. That is what the next paragraph is about, and it is why the
third row above sits in a usable range where the second does not.

**Both margins must be able to reach the same depth**, or the deeper one decides every
score. A refusal leaves the robot the whole traverse short, so its goal margin reaches
(0.6 - 5.0)/5.0 = -0.88. A collision only ever penetrates a few centimetres, because contact
is contact -- so dividing that by the doorway's geometry caps the clearance margin near
-0.16 and `min()` stops being "whichever failure is nearest" and becomes "the goal margin,
whenever the robot did not arrive". Scaled by the range it can actually occupy (~0.1 m), a
full-penetration contact reaches about -1.0 and the two failure modes are comparable, which
is what lets an adversarial search prefer the dangerous one.

**A failed run is negative, a passed one only where it came too close.** A recorded contact
bounds the clearance at zero, and the trial's verdict bounds the arrival distance at the
arrival radius -- a passed run's at most, a failed run's beyond. So a failed run always has a
negative margin, and a passed run has one exactly where its clearance fell below
``contact_threshold``: a crossing that arrived and counts as unsafe.
Both correct the input and leave the arithmetic continuous; neither puts a verdict into the
score.

**Aggregated worst-case across repetitions**, never averaged -- four clean crossings and
one that clipped the doorway average to "clean", and on a QD archive averaging collapses
the very spread the archive exists to map.
"""

import logging
import math
from pathlib import Path

from robovast.common.campaign_data import read_test_result
from robovast.search.aggregate import aggregate
from robovast.search.extractor import (Extractor, ExtractResult, NoSampleError,
                                       completed_run_dirs)

logger = logging.getLogger(__name__)

#: Failure modes, in the order a categorical QD measure declares them. `none` is included
#: so a passing run occupies a cell of its own rather than being absent from the archive:
#: "where does it succeed" is as much of the map as "how does it fail".
FAILURE_MODES = ['none', 'collision', 'timeout', 'goal_miss']

#: The resolution NavMetrics writes the ground-truth distance at (four decimals, in metres):
#: the smallest step by which a distance the verdict puts beyond the arrival radius can
#: differ from it.
_ARRIVAL_RESOLUTION = 1e-4


def _row(rows, run_dir: Path) -> dict:
    """The run's metrics row, without the values it has none of; ``{}`` when it has no row."""
    if rows is None:
        return {}
    mine = rows[rows['run_id'] == int(run_dir.name)]
    if mine.empty:
        return {}
    return {k: v for k, v in mine.iloc[0].to_dict().items()
            if v is not None and not (isinstance(v, float) and math.isnan(v))}


def _f(row: dict, key: str, default=None):
    try:
        return float(row[key])
    except (KeyError, TypeError, ValueError):
        return default


class NavExtract(Extractor):
    """Turn a cell's runs into one robustness score plus the QD measures.

    ``params``:
        ``metrics``            the table the batch's postprocessing step hands over
        ``contact_threshold``  clearance [m] at which a crossing counts as unsafe
        ``arrival_radius``     [m]; ground-truth distance within which a track counts as
                               arrived. NOT nav2's ``xy_goal_tolerance`` -- see below
        ``timeout``            [s]; the trial's own timeout, counted on the recording's clock
                               from the scenario's start; the time margin is what was left
                               of it when the navigation ended (NavMetrics' ``nav_end_s``)
        ``clearance_scale``    [m]; the clearance available in the most permissive
                               configuration -- the SCALE the clearance margin is a
                               fraction of, not a threshold
        ``path_scale``         [m]; the nominal traverse, likewise a scale
        ``aggregate``          ``worst`` (default) / ``quantile`` / ``mean``
    """

    def extract(self, config_dir: Path, rows) -> ExtractResult:
        runs = completed_run_dirs(config_dir)
        if not runs:
            # Not a score of zero. This cell produced no result at all, and any number
            # here would be indistinguishable from a real measurement -- for a minimized
            # margin, 0.0 would look like a cell sitting exactly on the boundary, which is
            # the most interesting thing a boundary search can find. The framework records
            # the cell and carries on.
            raise NoSampleError(
                f"{config_dir}: no run produced a result (no test.xml), so there is no "
                f"crossing to score")

        metrics_table = self.params.get('metrics', 'nav_metrics')
        metrics = rows.get(metrics_table)
        contact = float(self.params.get('contact_threshold', 0.05))
        # DELIBERATELY not nav2's xy_goal_tolerance, and larger than it. nav2 declares
        # success against its AMCL-ESTIMATED pose at the instant it stops; this is measured
        # in the GROUND-TRUTH frame at the last recorded sample, so it carries the
        # localization error and whatever settling happened after the bag closed. They are
        # different quantities and comparing one against the other's threshold is a category
        # error: measured on a 16-cell grid, runs that PASSED ended 0.23-0.51 m out, so a
        # 0.25 threshold scored six of seven of them at -1, maximum severity. 0.6 separates
        # the observed populations cleanly (passing <= 0.51, failing >= 0.99); re-measure it
        # if the room, the robot or the goal changes.
        goal_tol = float(self.params.get('arrival_radius',
                                         self.params.get('goal_tolerance', 0.6)))
        timeout = float(self.params.get('timeout', 120.0))
        how = self.params.get('aggregate', 'worst')

        # -- the SCALES each margin is divided by, which is not the same thing as its
        # threshold, and confusing the two is what made two earlier versions of this
        # objective plateau.
        #
        # A threshold answers *did it fail*; a scale answers *by how much*, and a margin
        # divided by its threshold cannot reach the depth one divided by a scale can. With
        # contact = 0.05 m as the denominator the clearance margin carries 20 per metre
        # against the goal margin's 1.67, so `min()` returns whichever margin has the
        # tightest denominator rather than whichever failure is closest.
        #
        # It is NOT what caused the plateau this objective was once blamed for -- see the
        # module docstring, where the two are separated by measurement. A clamp did that.
        #
        # Both scales below are derived from values this example already declares, so they
        # move when the world does rather than being tuned until the numbers look good:
        #   clearance_scale  the range the CLEARANCE MARGIN can occupy, which is set by how
        #                    far the robot gets INTO an obstacle before contact ends the
        #                    trial -- ~0.1 m measured -- and not by how much room the widest
        #                    doorway offers. A scale has to be the reach of its own term:
        #                    normalising by the geometric maximum (1.6/2 - 0.18 = 0.62 m)
        #                    gives the clearance term a sixth of the goal term's reach, and
        #                    `min()` then returns the goal margin whenever the robot fails to
        #                    arrive -- which ranks a robot that safely stopped short BELOW one
        #                    that hit the pedestrian. See the module docstring.
        #   path_scale       the nominal traverse, |goal - start| from the scenario's two
        #                    poses: (-2.5, 0) -> (2.5, 0) = 5.0 m
        clearance_scale = float(self.params.get('clearance_scale', 0.10))
        path_scale = float(self.params.get('path_scale', 5.0))

        robustness, clearances, durations, modes, recoveries = [], [], [], [], []
        unmeasured = []
        for run_dir in runs:
            row = _row(metrics, run_dir)
            passed = read_test_result(run_dir)['success']

            if not row:
                # This run wrote a verdict but no metrics row, so there is nothing here to
                # take a margin FROM. Skipped rather than defaulted: every default below is
                # a plausible number, and together they score the run at exactly 0.0 -- the
                # failure boundary -- while also reporting `time_to_goal` at the timeout and
                # a `failure_mode` of 'timeout'. That is the fabrication this whole objective
                # exists to avoid, and it is the worst-placed one available: 0.0 is what an
                # adversarial search minimizes toward and precisely what `boundary` traces,
                # so a missing row reads as the most interesting cell in the space. The
                # invented failure_mode is worse still -- it is a QD archive axis, so the
                # fabrication lands in a real archive cell that the search then chases.
                #
                # NavMetrics leaves a run like this when it found no ground-truth pose track
                # (it counts them and says so in its own note), so this is reachable without
                # anything else being wrong.
                unmeasured.append(run_dir.name)
                continue

            clearance = _f(row, 'min_clearance')
            # None, not the timeout: a run whose navigation was not recorded has no duration
            # and no end, and defaulting either to the timeout would score the time margin at
            # exactly 0.0, the level a boundary search traces.
            duration = _f(row, 'duration_s')
            # The time margin reads when the navigation ENDED on the trial's clock, the one
            # its timeout runs on from the scenario's start: a span measured against the
            # timeout would credit the bring-up to the robot, and a run the timeout ended
            # would read as having had time to spare.
            nav_end = _f(row, 'nav_end_s')
            to_goal = _f(row, 'final_distance_to_goal')
            collided = bool(_f(row, 'collided', 0.0))

            # A recorded collision is a fact about the MEASUREMENT, not an override of
            # the score: contact latched, so the true minimum clearance was <= 0 even
            # where the sampled series missed the instant it happened. Correcting the
            # input keeps the margin arithmetic continuous. Forcing the score to -1
            # instead would put a verdict inside a margin -- the very thing this objective
            # exists to avoid -- and flatten every colliding cell onto one value whatever
            # its underlying clearance.
            if collided and clearance is not None:
                clearance = min(clearance, 0.0)

            # The verdict bounds the arrival distance the same way. nav2 declares arrival
            # against its own pose estimate and tolerance; the ground-truth distance at the
            # last sample carries the localisation error and the settling after the recording
            # closed, so a run nav2 declared arrived can end a little beyond the arrival
            # radius and one it aborted a little inside it. The verdict is the arrival oracle
            # as the contact monitor is the collision oracle: a passed run's distance is at
            # most the radius, and a failed run's that did not collide -- it did not arrive,
            # whether it gave up or ran out the clock -- is beyond it. Beyond by the pose
            # track's own resolution, so a failed run's margin is strictly negative and a
            # passed run's arrival margin never is.
            if to_goal is not None:
                if passed:
                    to_goal = min(to_goal, goal_tol)
                elif not collided:
                    to_goal = max(to_goal, goal_tol + _ARRIVAL_RESOLUTION)
            if passed and nav_end is not None:
                # A passed run did not time out, whatever the clocks say about its end.
                nav_end = min(nav_end, timeout)

            # One margin per way this can go wrong, each a fraction of a comparable
            # physical scale, so the worst of them is genuinely the closest to failing.
            # Sign still means pass/fail: the thresholds stay in the numerator.
            margins = []
            if clearance is not None:
                margins.append((clearance - contact) / clearance_scale)
            if nav_end is not None:
                margins.append((timeout - nav_end) / timeout)
            if to_goal is not None:
                margins.append((goal_tol - to_goal) / path_scale)
            # No floor, and this is the line that keeps the objective usable: a clamp
            # collapses every cell past it onto one value, which is exactly the plateau an
            # adversarial search cannot climb. Measured, clamping at -1 takes 16 distinct
            # cells down to 2. A margin below -1 means what it says -- the run missed by
            # more than the whole scale -- and stays ordered against its neighbours.
            robustness.append(min(margins) if margins else 0.0)

            if clearance is not None:
                clearances.append(clearance)
            if duration is not None:
                durations.append(duration)
            recoveries.append(_f(row, 'recovery_count', 0.0))
            modes.append(self._mode(passed, collided, nav_end, timeout, to_goal, goal_tol))

        if not robustness:
            # Every run of this cell produced a verdict and no measurements. The cell RAN
            # but nothing about the crossing was recorded, which is what NoSampleError is
            # for -- the framework records the cell and carries on, and no score is
            # invented for it. Not the ValueError below: that one reports a misconfigured
            # world, and this cell may sit in a perfectly good one.
            raise NoSampleError(
                f"{config_dir}: {len(runs)} run(s) produced a verdict but no "
                f"'{metrics_table}' row (runs {', '.join(unmeasured)}), so there is no "
                f"crossing to score. NavMetrics skips a run whose ground-truth pose track "
                f"is missing -- check that the run has a ground_truth_poses table "
                f"(describe_campaign_data names why a run has none).")
        if unmeasured:
            # Some runs measured, some not. The measured ones still score the cell; saying
            # so keeps the sample count honest, because `n_samples` counts completed runs
            # and is therefore larger than what this aggregated over.
            logger.warning(
                "%s: %d of %d run(s) produced no '%s' row (runs %s) and were left out of "
                "the aggregation; the cell is scored over the remaining %d.",
                config_dir, len(unmeasured), len(runs), metrics_table,
                ", ".join(unmeasured), len(robustness))

        if not clearances:
            # Every run of this cell recorded a pose track but no clearance, which is a
            # misconfigured world rather than an unlucky draw: without that term the
            # robustness margin quietly reduces to time-and-goal, so a near-miss scores
            # exactly like a roomy crossing and the search optimises a flat landscape while
            # every run looks healthy. Not NoSampleError -- that would record the cell and
            # carry on, and this defect affects every cell equally.
            raise ValueError(
                f"{config_dir}: no run recorded a clearance value, so the robustness margin "
                f"cannot include it. Three things have to line up, and the likeliest is the "
                f"last: clearance_monitor declared as a component of the robot in the world; "
                f"/clearance recorded (execution.recording.ros2.topics in the .vast); and the "
                f"rosbag->CSV plugins listed "
                f"in *search.postprocessing*, not only in results_processing -- the search "
                f"loop scores each batch before the campaign-level block ever runs.")

        if not durations and not any(read_test_result(r)['success'] for r in runs):
            # No run of this cell began to navigate, and none passed: the stack did not come
            # up. Nothing was measured of the crossing, so the search records the cell and
            # carries on; the arrival margin alone would score a robot that never set off as
            # one of the deepest failures there are.
            raise NoSampleError(
                f"{config_dir}: none of {len(runs)} run(s) began to navigate and none passed, "
                f"so there is no crossing to score. The runs' logs say what kept the stack from "
                f"coming up.")
        if not durations:
            # A run passed, so it navigated, and the behaviour-tree log does not show it: that
            # is the campaign's recording and not an unlucky draw. Without the log the time
            # margin is silently missing from every cell and a crossing that ran out the
            # clock scores like a prompt one. The same refusal as a missing clearance, for the
            # same reason.
            raise ValueError(
                f"{config_dir}: a run passed and none recorded a navigation duration, so the "
                f"robustness margin cannot include the time term. NavMetrics takes the navigation's "
                f"start from the behaviour-tree log: /behavior_tree_log recorded, and "
                f"rosbags_nav2bt_to_csv and nav2_bt_tree listed in *search.postprocessing* before "
                f"NavMetrics.")

        failures = sum(1 for r in runs if not read_test_result(r)['success'])
        return ExtractResult(
            objectives={
                # The optimized quantity, and the only one: `objectives` means the objectives
                # the .vast declared. Reporting the unoptimized values here too would make a
                # single-objective search look multi-objective to everything downstream, and
                # leave NULL the scalar `unit.objective` that run_view, runs and the campaign
                # card's trajectory all read. They are measurements; they belong below. An
                # adversarial search minimizes this; a boundary search traces its zero.
                'robustness': aggregate(robustness, how=how, higher_is_safer=True),
            },
            measures={
                'min_clearance': aggregate(clearances, how=how) if clearances else 0.0,
                'time_to_goal': aggregate(durations, how=how, higher_is_safer=False),
                # Over every completed run, not only the measured ones: this reads
                # test.xml, which a run without a metrics row still wrote. So its
                # denominator is legitimately larger than the aggregations above.
                'failure_rate': failures / len(runs),
                'recovery_count': aggregate(recoveries, how=how, higher_is_safer=False),
                # Categorical: the archive declares the names, so the worst mode seen
                # across this cell's repetitions is handed back by name.
                'failure_mode': self._worst_mode(modes),
            },
        )

    @staticmethod
    def _mode(passed, collided, nav_end, timeout, to_goal, goal_tol) -> str:
        """Which of the three ways this run went wrong, or ``none``.

        Ordered, because a run can satisfy more than one: a collision is what happened
        even if the trial also ran long afterwards. A timeout is a navigation still going
        when the trial's clock ran out.
        """
        if collided:
            return 'collision'
        if not passed and nav_end is not None and nav_end >= timeout * 0.95:
            return 'timeout'
        if not passed or (to_goal is not None and to_goal > goal_tol):
            return 'goal_miss'
        return 'none'

    @staticmethod
    def _worst_mode(modes) -> str:
        """The most severe mode across a cell's repetitions.

        A cell that collided once and passed twice is a colliding cell: the archive should
        hold the behaviour that matters, and "it usually works" is not a defence for a
        robot that sometimes hits a person.
        """
        for mode in ('collision', 'timeout', 'goal_miss'):
            if mode in modes:
                return mode
        return 'none'
