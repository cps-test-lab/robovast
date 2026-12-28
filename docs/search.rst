.. _search:

Iterative Search
================

By default a RoboVAST campaign runs as a **batch**. Adding a ``search:`` block
turns it into an **iterative, closed-loop search**: a strategy proposes parameter
sets, an *extract* step scores them, and the strategy is told the results so it
can propose the next batch. The goal is surfacing failures and
near-failures across the parameter space.

The loop is **algorithm-agnostic** and the config is **uniform across
strategies** — `random`, quality-diversity (`qd`), `optuna`, and future
algorithms share one schema; only the per-strategy ``strategy_parameters`` differ.

.. note::

   Search is **experimental**. ``random`` ships in the base install; ``qd``
   (pyribs) and ``optuna`` need their extras: ``pip install 'robovast[qd]'`` /
   ``pip install 'robovast[optuna]'``.

The generic ``search`` block
----------------------------

A ``search:`` section is self-contained: its configurations are synthesized from
``search_space``, so it is **mutually exclusive** with a ``configuration:`` block
(supplying both is a config-validation error). Every searched parameter must be a
``search_space`` dimension; non-varied parameters fall back to scenario
(``.osc``) defaults.

.. code-block:: yaml

   execution:
     scenario_file: scenario.osc
     runs: 3

   search:
     # ---- universal core (every strategy) ----
     strategy: qd               # plugin: entry-point name OR ./search/s.py:Cls
     search_space:              # typed dims: float / int / choice / bool
       thrust_gain:   {type: float, low: 0.3, high: 3.0}
       mass:          {type: int,   low: 1,   high: 3}
       mode:          {type: choice, values: [a, b, c]}
     postprocessing:            # hand over per-run metrics from raw results (same
     - ./search/metrics.py:QuadMetrics   #   format/loader as results_processing
     extract:                   # read those metrics -> {objectives, measures}
       plugin: ./search/extract.py:QuadExtract   # entry-point name OR file ref
       params: {metrics: metrics}                # parameterize from the .vast
     objectives:                # what to optimize (>=1 entries)
     - {name: failure_rate, direction: maximize}
     per_batch: 16              # parameter sets proposed per batch
     repetitions:               # OPTIONAL: how many runs each cell gets
       policy: adaptive         #   (see "Repetitions and noisy systems")
       min: 1
       max: 8
     budget:                    # resource caps (see "When does a search stop?")
     - batches: 20
     - runs: 800                #   what actually bounds wall-clock
     seed: 0
     # ---- strategy-specific (one block; the strategy validates it) ----
     strategy_parameters:
       archive: {type: cvt, cells: 512,
                 measures: {max_tilt: {low: 0.0, high: 0.75},
                            drift_dist: {low: 0.0, high: 3.5}}}
       sigma: 0.15

Concepts
--------

**search_space** — a *typed* mapping of variable name to domain. Four dimension
types: ``float {low, high, log}``, ``int {low, high, log, step}``,
``choice {values}`` (categorical) and ``bool`` (sugar for a two-value
categorical). Malformed domains are rejected at config-validation time. A
variable either maps directly to a scenario parameter (the simple-sweep case) or
feeds a ``variations:`` template — see `Searching complex variations`_.

**postprocessing** — a list of postprocessing steps run over each batch's runs
*before* scoring, each handing its rows over (e.g. a ``metrics`` row per run, from raw
artifacts). What a batch's steps handed over is kept as the search's **trace**, under
``_search/<batch>/<table>.parquet`` beside the campaign's record and read as
``search.<table>`` (``SELECT * FROM search.metrics``): which values the extractor scored, batch
by batch, and from what. It is never written into the runs' own directories, and a download,
an export and a share carry it with the record. Same format and loader as ``results_processing.postprocessing``: each
entry is an entry-point name, a ``./path.py:Class`` local file ref, or a
``{name: {params}}`` dict — so the **same SUT plugin feeds both** the search and
the batch analysis notebooks (one place computes metrics).

**extract** — the scoring step that turns a parameter set's postprocessed results
into named **objectives** (optimized) and **measures** (quality-diversity behavior
axes). ``plugin`` is an entry-point name (built-in ``failure_rate``) or a **local
file relative to the .vast** (``./search/x.py:Cls``); ``params`` is passed to it.
It reads the rows the batch's postprocessing handed over (e.g. ``metrics``) plus ``test.xml`` and
aggregates over a config's runs; the framework records how many samples backed
each result. Metric *computation* lives in a postprocessing plugin; the extractor
just reads, aggregates and names.

*How* it aggregates is a real choice, and the obvious answer is usually the wrong
one. Averaging hides the run you care about — four comfortable landings and one that
nearly tipped over average to "comfortable" — and on a quality-diversity archive it
collapses the very spread the archive exists to map: behaviour measures averaged over
several runs fill only a small fraction of the archive's cells, because averaging pulls
every cell toward the middle of the behaviour space before the archive sees it. :func:`robovast.search.aggregate.aggregate` provides ``worst``
(the default), ``quantile`` (a pessimistic tail that one freak run cannot define) and
``mean`` (which must be asked for by name)::

   from robovast.search.aggregate import aggregate

   clearance = aggregate(per_run_clearances, how='worst')            # least room seen
   duration  = aggregate(per_run_times, how='quantile', quantile=0.1,
                         higher_is_safer=False)                      # slow tail

``higher_is_safer`` says which end is the bad end, and is deliberately *not* the
objective's ``maximize``/``minimize``: an adversarial search minimizes a safety margin
on purpose, and that margin is still a quantity where higher means safer. Conflating
the two aggregates from the wrong tail.

**objectives** — named optimized values with a ``direction`` (``maximize`` /
``minimize``). One entry gives a scalar search with a ``best``; **two or more give a
Pareto search**, whose deliverable is ``SearchReport.front`` — the set of evaluations no
other beats on every objective at once.

There is no ``best`` in that case, deliberately: nothing ranks "close but fast" against
"slow but safe" without a weighting the campaign never supplied, so nominating a winner
would invent one. ``target_objective`` and ``no_improvement`` are refused with more than
one objective for the same reason (they compare a scalar); bound such a search with
``batches`` / ``time`` / ``runs`` / ``evaluations``, or with a ``metric`` the strategy
reports.

The front is computed by the framework from whatever a strategy reports, so a strategy
does not have to know the concept — one whose optimiser tracks a front natively fills
``front`` itself and is left alone. For Optuna, multi-objective means
``strategy_parameters: {sampler: nsga2}``; the scalar samplers are refused by name with
several objectives rather than quietly optimising the first.

**strategy_parameters** — algorithm-specific tuning, owned and validated by the
chosen strategy plugin (so a new algorithm adds nothing to the core schema). See
each strategy below for its parameters.

Searching complex variations
-----------------------------

Mapping a ``search_space`` dimension straight onto a scenario parameter only
covers simple sweeps (the quadrotor example: ``thrust_gain`` → scenario param).
The **complex** variation plugins (``PathVariationRandom``, ``ObstacleVariation``,
``FloorplanVariation``, …) instead *calculate* scenario content from many
parameters — most of which should stay **fixed** while only a few are
**searched**. For that, a ``search:`` block may carry a ``variations:`` template
(and an optional fixed ``parameters:`` block), **identical in shape** to a batch
``configuration`` block. Fixed parameters are written inline; searched ones are
referenced with a ``$name`` (or ``${name}``) marker naming a ``search_space``
dimension:

.. code-block:: yaml

   search:
     strategy: random
     search_space:
       path_length:  {type: float, low: 5.0, high: 15.0}
       obstacle_amt: {type: int,   low: 0,   high: 5}
       path_seed:    {type: int,   low: 0,   high: 100000}
     variations:
     - PathVariationRandom:
         start_pose: "@start_pose"     # @name = scenario-param reference (in-plugin)
         goal_poses: "@goal_poses"
         num_goal_poses: 3
         path_length: $path_length     # $name = searched variable (substituted)
         num_paths: 1                  # FIXED scalar -> exactly one config
         seed: $path_seed
     - ObstacleVariation:
         name: static_objects
         count: 1
         obstacle_configs:
         - amount: $obstacle_amt        # searched
           max_distance: 0.1
         seed: $path_seed
     extract: {plugin: ...}
     objectives: [{name: ..., direction: maximize}]
     per_batch: 8
     budget:
     - batches: 5

For each proposed parameter set the framework deep-copies the template and
substitutes every marker with the sampled value, then runs the **same**
generation chain as batch mode — no change to the variation plugins. A
``search_space`` dimension *not* referenced anywhere in the template falls back
to a direct scenario parameter (so the quadrotor example, which has no
``variations:`` block, behaves exactly as before).

Marker rules:

* A marker matches only when the **entire** value is ``$name`` or ``${name}``;
  the sampled value is substituted **verbatim**, preserving its type (an ``int``
  dim stays an ``int``). There is no mid-string interpolation.
* ``$$`` is an escaped literal ``$`` (a leading ``$$`` collapses to one ``$``).
* This is **disjoint** from the ``@name`` convention, which references a
  *scenario-file parameter* and is resolved **inside** the variation plugin —
  ``$name`` is substituted by the search framework *before* the plugin runs.
* Every ``$name`` must name a declared ``search_space`` dimension (checked at
  config-validation time).

.. important::

   **One parameter set must produce exactly one config.** A search proposes a
   point, evaluates it, and tells the strategy the result, so the mapping is
   1:1. A variation that expands combinatorially breaks this. Make every
   expanding parameter **scalar**: ``PathVariationRandom`` ``num_paths: 1`` with a
   scalar ``path_length``/``num_goal_poses_per_m``; ``ObstacleVariation``
   ``count: 1`` with a single ``amount``/``max_distance`` per ``obstacle_configs``
   entry; ``FloorplanVariation`` ``num_variations: 1``. The framework raises a
   clear error naming the offending parameter set if a variation expands.

   **Zero configs is the other direction, and it is tolerated.** A draw can be
   unrealizable rather than misconfigured — a path length longer than any route the map
   holds, or a path too short to hold the obstacles the same draw asks for — or refused
   outright by a plugin whose declared parameter domain the search space overruns; either
   way the variation pipeline composes nothing for it.
   That set is recorded as ``composition_failed`` (visible in the store's ``unit``
   table), nothing runs for it, and the batch carries on with the rest. So ``tell()``
   may be handed **fewer evaluations than ``ask()`` proposed**, and a strategy has to
   cope: take what arrived, or — if its optimiser cannot take a short generation —
   skip that generation. Never fill the hole with a stand-in objective: the measures
   would have to be invented too, and an invented measure vector lands the fabrication
   in a real archive cell where the search then chases it.

   **A repeated draw is the third case, and it is absorbed.** ``ParamSet.id`` is derived
   from the values, and the config's name, its result directory and its ``unit`` row are
   all addressed by it — so two draws with the same values are one cell with one place to
   put its results, not two. On a discrete space a strategy proposes exactly that
   routinely: TPE re-proposes a category it likes, and a random or low-discrepancy draw
   collides as soon as the space has few enough levels. The repeat is collapsed before
   composition, the cell is evaluated once, and ``tell()`` is handed one evaluation for it
   — a short generation again. What was proposed is kept in the batch row's ``asked``
   count, which is what a resume replays.

   **Across batches the same rule holds, and there it also saves the compute.** A cell an
   earlier batch measured is not measured again: there is one place to put its results and
   it already holds the answer, so re-running would spend a batch's simulation to re-answer
   a question the campaign has answered. The strategy is told what that cell scored, so the
   generation is *not* short in this case — a recalled evaluation is a real answer to a real
   proposal. A recalled cell costs no runs and is not counted as a new evaluation, so
   neither a ``runs`` nor an ``evaluations`` budget is spent on it; ``batches`` still
   advances, which is what ends a search that has stopped finding anything new. The
   batch records it as a ``unit`` row with status ``recalled`` whose ``recalled_from``
   names the unit that measured it; the row carries no objectives or runs of its own.

Strategies
----------

All strategies share the universal core and differ only in how they propose the
next batch and what ``report()`` returns. The built-ins are complementary —
coverage (``random``, ``halton``), exhaustion (``grid``), diversity (``qd``), exploitation
(``optuna``) and boundary tracing (``boundary``).

random
^^^^^^

Uniformly samples each ``search_space`` dimension every batch — memoryless, no
``strategy_parameters``. It is the **coverage** baseline: it makes no assumptions
and explores the whole space evenly, so it is the reference a smarter strategy
should beat, and a robust choice when you simply want broad sampling.
``report()`` ranks every evaluation by the objective (``best`` = the top one).
Ships in the base install.

.. code-block:: yaml

   search:
     strategy: random
     # no strategy_parameters

halton — low-discrepancy coverage
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The same job as ``random``, done better. Uniform draws clump and leave holes, so a
failure region can sit between samples and an estimate carries more variance than its
sample size suggests. A Halton sequence fills the space evenly *by construction*: the
same budget answers the same question with a tighter interval. When two campaigns exist
only to be compared — "does this strategy beat blind sampling?" — the blind one should at
least be good at being blind.

Scrambled by default and seeded from ``search.seed``: the textbook sequence is
deterministic, so two campaigns with different seeds would otherwise draw identical
points and their comparison would measure nothing. The sequence **continues across
batches**; restarting it per batch would re-draw the same points and cover less than
random. Ships in the base install.

.. code-block:: yaml

   search:
     strategy: halton
     strategy_parameters:
       scramble: true        # default; false gives the textbook (identical) sequence

Halton rather than Sobol for one reason: Sobol needs direction-number tables and in
practice a scipy dependency, and a *baseline* that only runs when an extra is installed
is not a baseline. Halton's known weakness is high dimensions, where the larger prime
bases correlate — it is refused above 20 dimensions rather than quietly degrading, and a
search space of the size these campaigns declare is nowhere near that.

grid — every cell, once
^^^^^^^^^^^^^^^^^^^^^^^

Runs every cell of a finite search space, once: the Cartesian product of the dimensions in the
order ``search_space`` declares them, each dimension's values in its own order — a ``choice`` as
listed, a ``bool`` as ``false, true``, an ``int`` from ``low`` to ``high`` on its ``step``. It is
the strategy for "run these configurations", and the exhaustive reference a sampling strategy is
compared against. Ships in the base install.

.. code-block:: yaml

   search:
     strategy: grid             # no strategy_parameters
     search_space:
       config: {type: choice, values: [default, careful]}
       count:  {type: int, low: 1, high: 3}
     per_batch: 6               # cells proposed per batch

A grid needs no ``budget``: once every cell has been proposed it ends with stop kind
``exhausted``. A budget it is given cuts it short, which is how a pilot runs a few of its cells.
A ``float`` has no finite set of values and is refused by name; write it as an ``int`` with a
``step``, or as a ``choice`` of the values to run.

boundary — trace a level set
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

"Maximize failures" has a trivial answer — crank the worst factor to its limit — and a
search that finds it reports something you could have guessed. The engineering question
is narrower: *where does it start failing?* No budget spent deep inside the failure
region answers that, and a maximizing search spends all of it there.

``boundary`` samples the contour where the objective crosses a stated ``level`` instead:
zero for a signed margin (the failure boundary), 0.5 for a rate (the coin-flip contour,
where the outcome is genuinely uncertain). ``level`` is required — which contour matters
is a property of the experiment, and a default would silently trace the wrong one.

.. code-block:: yaml

   search:
     strategy: boundary
     objectives:
     - {name: clearance_margin, direction: minimize}
     strategy_parameters:
       level: 0.0            # required: the contour to trace
       neighbours: 5         # k for the surrogate
       candidates: 512       # scored per proposal -- arithmetic, not runs
       exploration: 0.35     # keeps a batch spread along the contour

**The level is a strategy parameter, not an objective direction.** ``direction`` means
"which way is better", and a target answers a different question: there is no better, only
nearer. Putting it on the objective would also collide by name with
``stopping: target_objective``, which is a stopping criterion rather than an optimisation
target — two different ``target``\ s in one file format is a confusion nobody needs.

The surrogate is inverse-distance-weighted k-nearest-neighbour, needing nothing beyond
numpy. A Gaussian process would model the landscape better and would also make the
strategy unavailable without an optional extra, on campaigns whose budgets are tens of
evaluations rather than thousands — the regime where a GP's advantage is smallest. With
fewer than two evaluations there is no level to seek, so a cold start draws from the same
low-discrepancy sequence ``halton`` uses; nothing is wasted, since those points are what
the model is built from. Its distances are taken in the unit cube, with a ``choice`` or
``bool`` dimension measured by mismatch: 0 for the same value, 1 for any other. The order in
which a choice lists its values is not a nearness, so no value's outcome stands in for its
neighbour in the list. ``report()`` gives ``level`` and ``closest_to_level``: a boundary
search that never approached its contour found no boundary, and that must be visible
rather than inferred from a best-objective number that means nothing here.

qd — quality-diversity (pyribs MAP-Elites)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Fills an **archive** of behaviorally *distinct* high-objective parameter sets,
binned by **measures** (behavior axes). With ``failure_rate`` as the objective and
behavior measures (e.g. ``max_tilt``, ``drift_dist``), the archive becomes a map of
the *different kinds* of failures — it answers "how many qualitatively distinct
ways can this fail?", not just "what is the single worst case". Use it for
**diversity / behavior coverage**. ``report()`` returns the archive in
``SearchReport.extra`` (coverage, QD-score, elite count) plus the elite list.

``strategy_parameters``:

* ``archive.type`` — ``grid`` (per-measure ``bins``) or ``cvt`` (``cells``
  centroids, placed from ``search.seed``; preferred for more than ~2 measures).
* ``archive.measures`` — the behavior axes, ``{name: {low, high, bins}}``; each
  name must be a measure the extractor returns (``bins`` applies to ``grid``).
  Enforced, and fatally: a cell is placed by all of its axes at once, so one the
  extractor did not report leaves it nowhere to go. The search stops naming the axis,
  the cell and what the extractor did return — the same refusal a missing objective
  gets, and for the same reason. Reporting *more* than the declared axes is fine; the
  archive reads the ones it declares.
* ``sigma`` — emitter step size as a fraction of each dimension's range
  (default ``0.1``).
* ``emitters`` — number of CMA-ME emitters (default ``1``). They split each batch
  between them, so there are at most ``per_batch``; more is refused.

Needs the extra: ``pip install 'robovast[qd]'``.

.. code-block:: yaml

   search:
     strategy: qd
     strategy_parameters:
       archive:
         type: cvt
         cells: 512
         measures:
           max_tilt:   {low: 0.0, high: 0.75}
           drift_dist: {low: 0.0, high: 3.5}
       sigma: 0.15
       emitters: 1


**A measure may be categorical.** The most useful behaviour axis is often not a number --
"it collided" / "it timed out" / "it never reached the goal" is the answer an engineer
wants -- so an axis states either ``low``/``high`` or ``values``, never both::

   archive:
     type: grid
     measures:
       failure_mode:  {values: [collision, timeout, goal_miss, stuck]}
       min_clearance: {low: 0.0, high: 1.5}

The categories fix the axis: *k* of them give *k* bins, one per category, so the bounds
and bin count are derived rather than restated (two sources of truth for one fact could
disagree). An extractor returns the category **by name**; a name the archive does not
declare is refused, because clamping or dropping it would put a behaviour the archive
cannot represent into a cell that means something else, and a diversity map whose cells
mean the wrong thing is worse than one missing a cell.

optuna — TPE / Bayesian optimization
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Sample-efficiently drives toward the **single best** (e.g. most failure-prone)
parameter set: it models the objective and concentrates samples where it expects
improvement. Use it for **exploitation** — finding one worst case in few
evaluations — the complement to ``random`` (coverage) and ``qd`` (diversity).
``report()`` ranks the trial history (``best`` = the top trial).

``strategy_parameters``:

* ``sampler`` — ``tpe`` (default, Tree-structured Parzen Estimator), ``cmaes``
  (CMA-ES; strong on smooth continuous spaces), ``random``, or ``nsga2`` (NSGA-II, the
  Pareto sampler: required with more than one objective, refused with one).
* ``constant_liar`` — for ``tpe``, improves batched (per-batch) asks by
  penalizing in-flight points (default ``true``).
* ``n_startup_trials`` — random trials before the model takes over (optional).

Needs the extra: ``pip install 'robovast[optuna]'``.

.. code-block:: yaml

   search:
     strategy: optuna
     strategy_parameters:
       sampler: tpe

Custom strategies/extractors are file-loadable too — the same
``./path.py:Class`` reference works for ``strategy``, ``extract`` and search
``postprocessing``. To write and register one, see
:ref:`extending-search-strategy` and :ref:`extending-extractor` in the developer
guide.

A search in stages
------------------

A compound question — *where does the obstacle start to matter, then how fast may a person
walk past it, then which configuration copes with the worst of that?* — is a **search in
stages**: one campaign, one file, whose stages run in the order the file gives them, each
standing on what the stages before it found. A search without ``stages:`` is the case of one
stage, over the whole space.

.. code-block:: yaml

   search:
     search_space:                 # every dimension of the whole search, once
       form:   {type: choice, values: [rod, box]}
       width:  {type: float, low: 0, high: 10}
       speed:  {type: float, low: 0.0, high: 2.0, initial: 0.0}
       config: {type: choice, values: [default, careful], initial: default}
     variations:
     - ParameterVariationList:
         sim: [obstacle.form, obstacle.width, human.speed, nav.config]
         values: [[$form, $width, $speed, $config]]
     extract: {plugin: ...}
     objectives: [{name: margin, direction: minimize}]
     per_batch: 16
     seed: 0
     stages:
     - name: obstacle
       over: [form, width]
       strategy: boundary
       strategy_parameters: {level: 0.0}
       budget: [{runs: 512}]
       answer: {select: nearest-level, feasible: success}
     - name: human
       over: [speed]
       strategy: boundary
       strategy_parameters: {level: 0.0}
       budget: [{runs: 512}]
       region: {band: 5, min_cells: 3}
     - name: hardest
       over: [speed]
       within: human
       strategy: optuna
       objectives: [{name: hardest, direction: minimize}]
       budget: [{runs: 256}]
       answer: {select: feasible-min, feasible: success}
     - name: decision
       over: [config]
       strategy: grid

``obstacle`` searches ``form`` and ``width`` with ``speed`` at its initial value; ``human``
searches ``speed`` on the obstacle ``obstacle`` selected and leaves a region, the cells within
the band of the level; ``hardest`` searches ``speed`` again inside that region; ``decision`` runs
every value of ``config`` on the point the stages before it built.

Three rules make the line, in this order of weight:

* **The space is stated once.** ``search_space`` holds every dimension with its full domain. A
  stage declares no dimension; ``over`` names the ones it searches.
* **A stage has one answer: one cell.** ``answer`` selects it from the stage's own cells, so the
  rule belongs to the stage that produced them, not to the stage that uses it.
* **The search carries one point.** A dimension a stage does not search stands at the answer of
  the last stage that searched it, and before any did, at its ``initial`` — a value of its type,
  which may lie outside its domain (a count searched in 1 to 3 stands at 0 before its stage).
  A ``$name`` marker is the dimension's value in this run, searched or carried.

**A stage** names its ``strategy`` (and ``strategy_parameters``) and how it ends (``budget``,
``stopping``; a ``grid`` stage needs neither). ``objectives``, ``per_batch`` and
``repetitions`` are the search's unless the stage gives its own. ``strategy``,
``strategy_parameters``, ``budget`` and ``stopping`` at the search's level are refused with
stages: each stage states its own, so one there would govern none of them.

**Between two stages** the stage that just ended is read from the campaign's own record and two
rules are applied to its cells, the same every time, so the same record always gives the same
cell:

``answer: {select, feasible, level}``
   the one cell — ``worst`` (default), ``nearest-level`` or ``feasible-min`` — among the cells
   whose ``feasible`` measure is true. ``level`` defaults to the stage's
   ``strategy_parameters.level``; only ``nearest-level`` reads it.
``region: {band, pad, min_cells, level}``
   the cells whose objective lies within ``band`` of ``level`` form a box over the stage's
   dimensions: a float or int their span widened by ``pad`` (default 0.1) of the declared range
   and clipped to it, a choice or bool the values those cells hold. ``within: <stage>`` makes a
   later stage search that box over the same dimensions.

A stage that carries an answer or a region has one objective, which the rules read.

**What validation refuses before the run**, each by name: a stage that stands on a dimension
with no value yet (searched by no earlier stage and without an ``initial``); a stage read for an
answer it does not select; ``within`` a stage that is not earlier, leaves no region or searches
other dimensions; an answer or region over several objectives; a rule option that would change
nothing; an ``initial`` nothing reads; a strategy that cannot search a dimension's type (``grid``
over a float); a stage with no way to end; a stage named ``search``, the name of the one stage
of a search without stages.

**No pause between stages.** What a person would check by looking is a condition of the stage:
an ``answer`` with no cell that satisfies it, or a ``region`` with fewer cells than
``min_cells``, ends the campaign at that stage. It ends ``finished`` — it ran as written, and
its answer is that no cell satisfies the condition — with stop kind ``stage_condition``, a
reason naming the stage and the rule, and the stages after it recorded as not run; every stage's
runs stay in the record and are postprocessed. Every surface shows such a campaign as one that
ended at that stage. An external stop or an unproductive stage ends the campaign in the stage it
hits, in the same way. **A pilot is the same file with small stage budgets.**

**The budget is per stage.** A stage's ``budget`` and ``stopping`` count its own batches,
evaluations, runs and time since it began. A cell is measured once per campaign: a stage that
proposes a full point an earlier stage measured is told what that cell scored, and it costs no
runs — ``decision`` above re-proposes the cell ``hardest`` selected, and runs only the other
configuration.

**The record says what happened between the stages.** ``campaign.stage`` has one row per stage:
the dimensions it searched and their domains as searched, the point it stood on, the region it
read, what ended it, what it spent, the cell its ``answer`` selected and the rule that selected
it, the region it left. ``run_view.stage`` names the stage that proposed each run::

   SELECT name, outcome, answer_json, region_json FROM campaign.stage ORDER BY idx;
   SELECT stage, COUNT(*), MIN(objective) FROM run_view GROUP BY stage;

``configs/examples/quadrotor_landing/quadrotor_landing_stages.vast`` is a search in three
stages over the toy quadrotor: the wind's coin-flip contour, the hardest thrust gain on the
wind it selected, then every descent rate on that point.

**What one file cannot hold is not supported.** A stage has one answer, so selecting several
cells from one stage -- one per value of a choice, or per bin of a float, as a validation set over
finished stages would need -- is not supported; nor is a stage conditioned on a cell that
*another* campaign selected. The stages of one file run in its order, a line with no branch and
no join, and every input a stage reads is a stage of the same file.

**A restart** re-enters the stage the campaign had reached: the stages before it are taken from
the record, and the stage itself resumes as a search does (`Surviving a service restart`_), its
``time`` budget measured from when it began.

When does a search stop?
------------------------

Two parallel lists of typed criteria decide when a search ends — **``budget``**
(resource caps) and **``stopping``** (convergence / quality). All entries are
**OR-combined**: the search stops as soon as *any* one fires. At least one
criterion (across the two) is **required** — a search needs a way to end — unless its
strategy runs out of proposals by itself, as ``grid`` does: such a search ends with stop kind
``exhausted`` once it has proposed every cell, and a budget it is given caps it earlier.
Everything is evaluated centrally by the controller after each batch against a
uniform progress snapshot, so the **same criteria work for every strategy**
(``random``, ``qd``, ``optuna``) with no per-strategy code.

.. code-block:: yaml

   search:
     budget:                 # resource caps — "how much will I spend?"
     - batches: 50
     - time: 3600
     - evaluations: 200      # parameter sets scored
     - runs: 800             # individual executions
     stopping:               # convergence / quality — "stop early on results"
     - target_objective: 0.9
     - no_improvement: {patience: 5, min_delta: 0.01}
     - metric: {name: coverage, op: '>=', value: 0.8}

Each entry is a single-key mapping (like ``variations``): the key is the criterion
name; a scalar is shorthand for its main field (``- batches: 50``), and
multi-field criteria use a nested mapping (``- metric: {name: ..., value: ...}``).

**budget** — progress-independent resource caps:

* ``batches`` — stop after this many ask/tell batches (with fixed ``per_batch``
  and ``execution.runs`` this already bounds total evaluations and executions).
* ``time`` — stop after this many seconds of wall-clock time since the search started.
* ``evaluations`` — stop after this many parameter sets have been **scored**. A draw
  that composed to nothing, or whose every run was lost, never reaches ``tell()`` and
  is not counted.
* ``runs`` — stop after this many individual **executions**. Counted from what each
  batch asks for, so it bounds wall-clock rather than results.

In a search in stages these count within the stage. Two kinds end a search without being
declared: ``exhausted``, when a strategy that ends by itself (``grid``) has proposed every cell,
and ``stage_condition``, when a stage's ``answer`` or ``region`` found nothing to stand on (see
`A search in stages`_).

.. note::

   **A search that measures nothing is stopped, whatever its budget says.** Two batches in
   a row in which no parameter set produced an evaluation end the campaign, with a reason
   naming which half of it came back empty: nothing **composed** (the search space against
   what the variation plugins accept) or nothing **measured** (the scenario, the stack, the
   extractor). It is recorded as a stop of kind ``unproductive``.

   Two rather than one, because a mostly-unrealizable space produces a batch where every
   draw fails by chance and ending such a campaign on the first would stop a search that
   was working. Two running is not luck, and every batch after it costs a composition — and
   where the cells do run, a batch of trials — to learn the same thing again. A search that
   is *meant* to run in a space this hostile has to widen its bounds; there is no budget
   large enough to make an unproductive campaign productive.

``evaluations`` and ``runs`` are two counts and not one because neither predicts the
other: one evaluation costs as many runs as it was given repetitions. While every cell
gets the same ``execution.runs`` the product ``batches × per_batch × runs`` predicts
the total, and ``batches`` alone is enough; a strategy that varies repetitions per
parameter set (``ParamSet.n_reps``) breaks that product, which is when a run cap starts
earning its place. It is also what makes two strategies comparable — a fair contest
gives both the same number of executions, not the same number of batches.

**stopping** — result-dependent early-exits:

* ``target_objective`` — stop when the best objective reaches ``value``
  (direction-aware: ``>=`` for ``maximize``, ``<=`` for ``minimize``).
* ``no_improvement`` — stop when the best objective has not improved by more than
  ``min_delta`` (default ``0``) over the last ``patience`` batches. The comparison is
  against the best ``patience`` batches ago, not batch against batch: with a non-zero
  ``min_delta``, gains each smaller than it can still add up to a real improvement across
  the window, and a search that is still climbing has not converged.
* ``metric`` — stop when a strategy-reported metric (anything in
  ``SearchReport.extra``, e.g. QD ``coverage`` / ``qd_score``) satisfies
  ``op value`` (``op`` ∈ ``>= <= > <``, default ``>=``); a metric the strategy does
  not report never fires.

A budget cap is recommended so runtime is bounded; with only ``stopping`` the run
is bounded solely by convergence (the controller logs a warning).
``target_objective`` / ``no_improvement`` require a single objective (validated).

**Progress + outcome.** On ``vast workspace run`` the controller logs a
progress line after each batch showing every criterion's current value vs its
limit, e.g.
``📊 batches 3/50 | coverage 0.21/0.30 | failure_rate 0.97/0.9``.
When the search ends, the fired criterion is **persisted** on the ``campaign`` row
of ``campaign.db`` (``stop_kind``, ``stop_reason``, ``batches``,
``elapsed_s`` — directly SQL-queryable) and mirrored in
``SearchReport.extra['stop']``; the campaign analysis notebook prints it.

Stopping a search part-way
--------------------------

Ending a search by hand is a normal way to end one — the budget is a ceiling, not a
target — and **what it measured stays queryable**. Stopping the runs stops only the runs:
the batches that completed are postprocessed like any other campaign's, so the
campaign ends with its derived data present.

Which phase it ends in says where the stop landed. A stop seen at a batch boundary is an
ordinary stopping criterion to the loop — recorded as ``stop_kind = 'external'`` — and the
campaign ends ``finished``; one that cut a batch short ends ``stopped``. Either way the
cells it did score are in its record, and queryable.

Its cells are read the way a finished search's are:

.. code-block:: sql

   SELECT batch, paramset_id, objective, params_json
   FROM run_view WHERE campaign_id = '<id>' ORDER BY batch, objective DESC;

The per-batch objective trajectory is served from ``campaign.db`` directly
(``GET /campaigns/{id}/search/history``, and ``objective_history`` on the campaign status),
so it needs no postprocessing at all and is available while the search is still running.
Each batch carries ``complete``: false while it runs, or after an interruption until the
resume finishes it, so its counts are what it has recorded so far. ``batches_since_improvement``
counts complete batches only.

The trajectory is per stage. The route's ``stages`` lists every stage of the file — its
dimensions, objective and direction, its ``outcome`` (``not_run`` for one the campaign has not
reached or ended before), the cell its answer selected and the region it left — and each batch
names its ``stage``, whose ``best_so_far`` starts again with it in that stage's direction; a
search without stages has one, ``search``. The campaign status names the stage a search is in
(``search_stage``: ``{idx, name, of}``), and its budget and best objective are that stage's.

A **second** stop, once the campaign has reached ``postprocessing``, cancels that instead:
the runs and their results are kept and only the derived data is missing, which
``postprocessing_error`` records and ``vast campaign postprocess`` supplies. A stop during
``sharing`` cancels the upload and removes the partial archive. What each stop leaves is
in the reply it returns.

Surviving a service restart
---------------------------

A search whose service process goes away — a pod replacement, an eviction, an OOM — is
picked back up by the next one, and carries on as if it had not been interrupted, including
in the middle of a batch. **Nothing about the strategy is serialized.** The campaign's
``batch`` and ``unit`` rows already record what it proposed and what each proposal scored,
so a fresh strategy is re-driven through the exact ``ask``/``tell`` sequence the first one
saw (``SearchStrategy.resume``), and from there it carries on identically.
``campaign.db`` is published at each batch boundary for this reason: those rows are the
checkpoint.

The replay asks before it tells, batch by batch, and both halves matter. ``ask`` is what
advances a strategy's sequence, so one told the evaluations without being asked for the
proposals would resume with its stream rewound and re-draw points it had already spent. And
a strategy may consult what it has been told *while* proposing — ``boundary`` does — so
only the original interleaving reproduces the original draws. The count replayed is what
was **proposed** — the batch row's ``asked`` — not what came back, and not the number of
``unit`` rows either: a draw the variation pipeline could not realize, or one whose runs
were all lost, costs a proposal and produces no evaluation, and a repeated draw costs a
proposal and produces no row of its own.

What is told back is what the live batch told: its ``evaluated`` cells, then its
``recalled`` ones, each read from the unit its ``recalled_from`` names. A recalled cell is
an answer the strategy was given, so a replay that left it out would hand the strategy a
shorter generation than it saw — ``optuna`` would close that trial as failed — and the
resumed search would propose differently from there.

A batch recorded before store schema 14 has no row for a recalled cell. Its replay reads
them off the proposals it re-asks: every distinct one an earlier batch measured is a cell
the live loop recalled, so such a campaign resumes exactly too.

Only a **complete** batch is replayed: one whose row is marked ``complete``, which the loop
sets once the batch's last unit, recalled cells included, is recorded and before the
strategy is told. A batch interrupted before that holds only some of its units, and
replaying it as it stands would tell the strategy a short batch it was never told —
``optuna`` would close the missing trials as failed and ``qd`` would close the generation
incomplete. It is the campaign's last batch, and the resumed loop finishes it instead: it
asks the strategy again, which after the replay proposes the same cells, keeps the units
already recorded, runs the cells that are missing and tells the strategy the whole batch.
Neither a recorded cell nor a run that already has a verdict is run again.
If the re-ask proposes anything the batch did not record, the resume stops with an error
rather than finish the batch with another batch's cells.

A batch recorded before store schema 15 is complete when a later batch follows it, since
the loop opens the next batch only after telling the strategy this one, or when the
campaign's recorded ``batches`` count covers it. A last batch that neither rule covers is
finished on resume as above, which runs nothing when it already had every cell.

Two conditions, both checked before the campaign is re-launched:

* **``search.seed`` must be set.** An unseeded strategy re-seeds from entropy, so the
  replay would rebuild a *different* search rather than continue this one. This is the same
  seed that makes a search reproducible at all — a search without one is not resumable, and
  the service says so instead of resuming it into something else.
* **No strategy may declare** ``RESUMABLE = False``, in a search in stages the strategy
  of any stage. Every strategy here is a
  function of its seed and the evaluations it was told, so the default replay is exact for
  all of them. A custom strategy that depends on something a seed cannot fix — the wall
  clock, state outside the process — sets that class attribute and opts out.

A search that fails either condition keeps its ``crashed`` phase and its batches stay
recoverable with ``vast campaign import``. An **elapsed** budget is measured from the
campaign's recorded start, not from when the new process picked it up, so a restart cannot
hand a time-capped search a fresh clock.

Repetitions and noisy systems
-----------------------------

Robotic systems are non-deterministic, so an objective is never a measurement —
it is a **point estimate** over ``execution.runs`` repetitions, which the extractor
aggregates. Every ``Evaluation`` carries ``n_samples`` so a strategy can weigh how
much to trust it.

Why a fixed repetition count wastes most of its runs
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``execution.runs`` spends the same number of runs on every cell, which is
simultaneously too many and too few. A cell whose runs all agree was decided by its
first one; a cell on a failure boundary is exactly where more samples buy something.

Typically **only the few configurations on a failure boundary produce a mixed outcome
across their repetitions**; every other cell spends its whole count establishing a single
bit. When a run takes milliseconds that is invisible; when it takes minutes it is most of
the campaign's budget.

The ``repetitions`` block
^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: yaml

   execution:
     runs: 3                  # still the default for every cell
   search:
     repetitions:
       policy: adaptive       # fixed | adaptive        (default: fixed)
       min: 1                 # floor: the cheapest a cell can be evaluated
       max: 8                 # ceiling: the cost guard
       neighbours: 5          # how many evaluated neighbours judge "contested"
       paired: false          # true is refused (see below)

Omitting the block entirely is not a policy of uniformity — it is the *absence* of a
policy, and every cell runs ``execution.runs`` times.

* ``fixed`` — every cell gets ``execution.runs``, the same as omitting the block.
* ``adaptive`` — a cell whose nearest already-evaluated neighbours **agree** gets
  ``min``; one sitting where they **disagree** gets up to ``max``.

Why disagreement, and not a confidence interval
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A confidence rule has to know what the objective *means*: a proportion is uncertain
near 0.5, a safety margin is uncertain near zero, a duration is never "uncertain" in
that sense at all. Such a rule must be told the objective's type and threshold, and is
wrong whenever it is told wrong.

Spread among nearby evaluations needs none of that. It reads how much the
*measurements* disagree, which is the thing extra samples actually resolve, and it
works unchanged for a rate, a margin or a time. Distances are measured in the
normalized unit cube, so a dimension in metres and one in percent contribute
comparably to "nearby" rather than whichever happens to have the larger raw range; a
``choice`` or ``bool`` dimension counts by mismatch (0 for the same value, 1 for any other),
as in the boundary search, so a cell's neighbours are not those of the next value in the list.

Two consequences worth knowing:

* With **no history** (the first batch) nothing is known about the landscape, so every
  cell gets ``min``. Guessing high would rebuild the uniform waste with a different
  constant.
* When **every observation so far agrees**, no neighbourhood can be contested and
  everything gets ``min``. That is the common case above, and spending the floor on it is
  the correct answer, not a degenerate one.

A strategy still outranks the policy
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``ParamSet.n_reps`` is the strategy's own channel and is **never overridden**: the
policy only supplies a default for sets that did not ask for anything. A strategy that
reasons about noise itself therefore keeps full control, and the policy exists so that
strategies which do *not* — ``random``, ``qd``, ``optuna``, anything you write — still
benefit. This is why it is a policy layer rather than a noise-aware strategy: it
composes with every strategy instead of being one of them.

The loop groups each batch by effective repetition count and launches each group
accordingly, so a batch may become several execution groups.

Budgeting a search whose repetitions vary
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

With adaptive repetitions, ``batches × per_batch × execution.runs`` does not predict
the spend. Bound the campaign with ``budget: [{runs: N}]``, which counts
executions directly. This is also what makes two strategies comparable: a fair contest
gives both the same number of runs, not the same number of batches.

Each cell's allocation is recorded as ``unit.n_reps`` — what it was **given**, as opposed
to ``n_samples``, what came back. That is what a resumed search recounts its spend from: a
service restart that re-derived it would recount an unevenly spent campaign as an evenly
spent one, and stop a ``runs`` budget in the wrong place.

Pairing, and what it does not buy
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``paired: true`` and ``seed_parameter`` are **refused**. Pairing would reuse one seed
list across every cell, so two cells are compared run-for-run instead of only in
distribution, and ``seed_parameter`` would name the variation channel the per-repetition
seed is delivered on (e.g. ``{sim: seed}``). Both need repetition *i* of every cell to draw
the same noise, which takes a per-run seed no execution backend delivers: a simulator
override document is written per configuration, so every repetition of a cell would
receive the same seed and stop varying. Repetitions are therefore unseeded: they still
vary, and they cannot be paired or replayed.

A seed would cover only the **simulator's** noise. A system under test running
asynchronously in its own container — message timing, callback order, CPU contention — is
not replayable, so a single run is never reproducible, and every claim a search makes is
distributional: *"this configuration fails about 40% of the time"*, never *"this run
fails"*.

Postprocessing: one mechanism, two lists
-----------------------------------------

Postprocessing plugins (``BasePostprocessingPlugin``) are loaded identically
wherever they appear — by entry-point name **or** a local ``./path.py:Class`` file
reference — through one shared loader. They are configured in two places:

* ``results_processing.postprocessing`` — runs when the campaign ends, and again on a
  re-run (``vast campaign postprocess``, or the web UI's retrigger).
* ``search.postprocessing`` — runs over each batch's results during a search,
  before ``extract``. The tables its steps say they read are built for the batch's runs
  first, where the runs ran -- in Jobs on a cluster, by worker processes of the service where
  there are no Jobs, never in the search's own thread -- and only for runs that lack them, so
  a batch resumed mid-way builds what is missing (:ref:`extending-postprocessing`). A stop
  during that build stops the batch. A cluster build that fails is asked again for the runs
  still missing, three times in all, after a pause of 30 s and then 60 s, and then the batch
  fails, naming why.

So a SUT writes **one** metrics step (e.g. ``./search/metrics.py:QuadMetrics``
turning ``trajectory.csv`` into a ``metrics`` row per run) and lists it in both places:
under ``search.postprocessing`` the search extractor scores its rows batch by batch, and
under ``results_processing.postprocessing`` it leaves each run its ``metrics.csv`` at the
campaign's end -- the ``metrics`` table the analysis notebooks read -- one source of truth,
no duplicated metric logic.

Running a search
----------------

.. code-block:: bash

   vast workspace run my-experiment my.vast

``vast workspace run`` is the single entry point: when the workspace's ``.vast``
has a ``search:`` block it drives the search loop, otherwise it runs a batch.
Results, per-batch outputs and a live-queryable ``campaign.db`` are written
under a timestamped campaign directory in the service's results root. See ``configs/examples/quadrotor_landing/`` for
runnable random, QD, Optuna and staged variants over one shared scenario, sim and
extract.
