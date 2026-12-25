# Quadrotor landing — search example (random / QD / Optuna / stages)

A toy 2D quadrotor must hover and land on a pad at `x = 0` in wind. It is
deliberately simple ([files/quadrotor_sim.py](files/quadrotor_sim.py),
single file, numpy only) but **stochastic** — wind gusts and sensor noise mean a
given parameter set can land on one run and fail on the next.

All five share one scenario and sim. The four search variants also share the
wind variation, `QuadMetrics` and the `extract` module; they differ in `strategy`
(and its `strategy_parameters`) and in their budget — the staged one runs a strategy per stage:

| File | Mode | Run with |
|---|---|---|
| [quadrotor_landing.vast](quadrotor_landing.vast) | **batch** grid (`ParameterVariationList`) | `vast workspace run` |
| [quadrotor_landing_search.vast](quadrotor_landing_search.vast) | **random** search — coverage baseline | `vast workspace run` |
| [quadrotor_landing_qd.vast](quadrotor_landing_qd.vast) | **quality-diversity** (pyribs) — archive of *distinct* failures | `vast workspace run` (`pip install 'robovast[qd]'`) |
| [quadrotor_landing_optuna.vast](quadrotor_landing_optuna.vast) | **Optuna TPE** — efficient single worst-case | `vast workspace run` (`pip install 'robovast[optuna]'`) |
| [quadrotor_landing_stages.vast](quadrotor_landing_stages.vast) | **a search in three stages** — the wind's coin-flip contour, the hardest thrust gain on it, every descent rate there | `vast workspace run` (`pip install 'robovast[optuna]'`) |

## Variation points (search space)

| Parameter | Meaning |
|---|---|
| `thrust_gain` | horizontal control aggressiveness |
| `mass` | vehicle mass [kg] |
| `wind_strength` | mean horizontal wind acceleration [m/s²] |
| `descent_rate` | commanded descent speed [m/s] |

The batch grid sets all four directly. The search variants search `wind_speed`
[m/s] and `turbulence` instead of `wind_strength`: the local variation
[variations/wind.py](variations/wind.py) (`WindFieldVariation`) turns them into
`wind_strength` with a quadratic-drag law.

## Failure modes (each coupled to two parameters)

The failures are **regions in the joint space**, so a search has to explore
combinations — no single parameter explains a failure:

| Outcome | Cause | Coupling |
|---|---|---|
| `hard_crash` | touchdown speed too high (max thrust is an absolute force, so achievable deceleration `T_MAX/mass − g` shrinks with mass) | `mass × descent_rate` |
| `tip_over` | tilt exceeds the limit (aggressive lean overshoots in gusts) | `wind_strength × thrust_gain` |
| `drift_miss` | ends off the pad (too little lean authority to counter drift) | `wind_strength × (low) thrust_gain` |
| `landed` | clean landing on the pad | — |

## Scoring: the `extract` module

The sim writes only the **raw** `trajectory.csv` (`t, x, z, vx, vz, tilt`) per
run. [search/metrics.py](search/metrics.py) (`QuadMetrics`) derives a `metrics`
row per run from it, and
[search/extract.py](search/extract.py) (`QuadExtract`) is the one SUT-specific
scoring step — referenced from the `.vast` as `search/extract.py:QuadExtract` and
parameterizable via `extract.params`. It reads the batch's `metrics` rows and
derives, aggregated over a config's runs:

- **objective** `failure_rate` (from `test.xml`),
- **measures** `max_tilt`, `drift_dist`, `landing_speed`, `control_effort`
  (from the `metrics` rows).

Aggregated **worst-case** across a config's runs, not averaged (`extract.params`
takes `aggregate: worst | quantile | mean`). Every measure is a cost, so the
pessimistic end is the maximum — averaging pulls every cell toward the middle of
the behaviour space before the archive ever sees it, and collapses a large archive
onto a few cells.

A cell that produced no result, or none this could read, raises `NoSampleError`
rather than scoring: for a *maximized* failure rate a fabricated 0.0 is the least
interesting score there is, and fabricated measures are archive coordinates, so
they place an unmeasurable configuration in a real cell as an elite.

The QD archive's `strategy_parameters.archive.measures` select/bound which
measures form the behavior space. The batch `.vast` lists
`search/metrics.py:QuadMetrics` under `results_processing.postprocessing`, the
search files under `search.postprocessing`, so the notebooks and the extractor
read the same metrics — each run's `metrics.csv` at the campaign's end, each batch's
rows (kept as `search.metrics`) during the search — one source of truth, no
duplicated metric logic.

## Visualization

`analysis/` notebooks (wired via `visualization.results.explorer.notebooks`, matplotlib only):

- `analysis_run.ipynb` — x–z descent path + tilt (reads `trajectory.csv`),
  **plus an animated GIF**: the `descent.gif` that
  [analysis/render.py](analysis/render.py) (`DescentVideo`, listed under
  `results_processing.postprocessing` in every `.vast`) renders per run.
- `analysis_batch.ipynb` — one search batch: its configs' objectives, measures and
  where it sampled the search space (search variants).
- `analysis_qd.ipynb` — reads `campaign.db`: objective distribution and 2-D
  projections of the behavior space coloured by objective (the discovered failure
  landscape; works for random/QD/Optuna runs). The campaign notebook of the
  random and QD variants; its QD views need the `qd` extra.
- `analysis_config.ipynb` / `analysis_campaign.ipynb` — per-config metrics (each
  run's `metrics.csv`) plus failure rate; the campaign notebook of the batch and
  Optuna variants.

See `docs/search.rst` for the generic `search` schema and how strategies /
extractors plug in (including local-file and multi-objective extensions).
