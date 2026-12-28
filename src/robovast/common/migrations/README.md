# Migrations

Everything about versioning and migration in robovast starts here. If you were asked to
"add a migration step", this file tells you which surface you mean and exactly what to do.

## The four version surfaces

| surface | constant | where the steps live | migrates |
|---|---|---|---|
| campaign archive layout | `ARCHIVE_LAYOUT` (`archive/__init__.py`) | `archive/vN_to_vM.py` | forward, on import |
| `.vast` config | `SUPPORTED_CONFIG_VERSION` (`config/__init__.py`) | `config/vN_to_vM.py` | forward, on read |
| campaign store (`campaign.db`) | `SCHEMA_VERSION` (`../store.py`) | `../store.py`, beside `_SCHEMA` | forward, on open |
| host ↔ container protocol | `COMPAT_VERSION` (`../execution.py`) | not a ladder — a supported window | n/a |

`registry.py` enumerates the three ladders programmatically, so nothing about them has to be
kept in sync by hand; the protocol window is not a ladder and is not listed there.

**A campaign's built tables have no ladder, on purpose.** They are *derived* from the
campaign's records into its `.cache/`, and building them again is the definition of correct:
each table's manifest entry records the decoder version and the data contract it was written
under, what another version or contract wrote is built again the next time the table is named, and a manifest of another
format is refused with the instruction to clear the campaign's tables. `campaign.db` is the
opposite case and keeps its ladder: it is authored as the campaign runs and cannot be
regenerated from anything.

**Why the sqlite ladders are not in this package.** `store.py`'s `_MIGRATIONS` has to sit
beside `_SCHEMA`: a new column must be mirrored into both *in the same order*, and
`test_fresh_and_migrated_schemas_match` exists to catch a drift between them. Moving the
ladder away from the schema would break the coupling that test protects. Finding everything
in one place does not require moving everything into one place — so this file is the map.

## Adding a campaign archive layout step

The layout versions everything in a campaign tree that has no number of its own: where its
records sit, and the formats of `_execution/outcome.json`, `launch.yaml`, `execution.yaml` and
the rest. It is the one source of truth for those formats -- no record carries a schema field
of its own. Move it when a record moves or its format changes in a way an older reader would
misread.

Write `migrate(campaign_dir)` in a new `archive/vN_to_vM.py`, append it to `_MIGRATIONS` in
`archive/__init__.py`, raise `ARCHIVE_LAYOUT` by one (an assert ties the two), and test the
step in `tests/common/test_archive_migrations.py`.

- **A step rewrites the extracted tree in place** and touches only paths inside the campaign
  directory it is given.
- **It never imports the model its record is read with now** (`robovast.client.status`,
  `robovast.common.config`, `robovast.common.store`). Enforced by `test_no_step_reads_a_current_model`.
- **Append only.** An edit changes what an archive already written becomes.

Every archive carries `_execution/archive.json`, written by both streams in
`robovast.execution.campaign_archive`. An archive with none is layout 1, the first layout, so
absent is a version, not an error. An import (`ingest_campaign`'s `archive` stage) walks the
ladder first; a newer layout imports with the verdict `newer`, named.

## Adding a `.vast` config migration step

```sh
make new-config-migration        # scaffolds the step file, the list entry, and a golden
```

Then implement the transform in the generated `config/vN_to_vM.py`.

### The three rules

1. **A step is a pure `dict -> dict` and must never import `robovast.common.config`.**
   This is the rule that keeps old steps correct. A step that reads the *current* model
   silently changes meaning the next time the model changes, so a migration written today
   would quietly produce something different a year from now. Enforced by
   `test_migration_purity`, which AST-parses every step file.
2. **Append only. Never edit an existing step.** An edit changes what an
   already-migrated campaign becomes. Each step has a golden fixture in `fixtures/`
   precisely so an edit fails loudly. The one exception, with its reason in its docstring:
   `config/v5_to_v6.py` keeps `execution.runs_per_job` under `mode: base`. A branch of a step
   that the ladder's chain does not reach has a case of its own beside the golden:
   `vN_to_vM.<case>.input.vast` and `vN_to_vM.<case>.expected.vast`.
3. **`copy.deepcopy(raw)` and mutate the copy. Never `dict(raw)`.** When the caller is
   `upgrade_config_file` the mapping is a ruamel `CommentedMap` holding the author's
   comments, and `dict(mapping)` returns a plain dict — silently dropping every comment in
   a file a human is about to edit. `deepcopy` keeps them. (Comments attached to a key the
   step *removes* go with it; that is unavoidable and fine.) Covered by
   `test_upgrade_config_file_preserves_comments`.

### When to bump the version at all

Bump **only** when an existing valid `.vast` would stop meaning what it meant:

| change | bump? |
|---|---|
| added an **optional** field | **no** — old configs stay valid and unchanged |
| renamed a field | prefer `AliasChoices` (accept both names) over a step |
| removed a field, added a **required** field, changed semantics | yes |

An unnecessary bump is a CI failure, not a style nit: `tools/check_config_version.py`
classifies the diff of the committed field snapshot and refuses a bump that the schema
change does not justify.

That tool also holds every shipped `version:` to `SUPPORTED_CONFIG_VERSION` — the
examples under `configs/examples/` and the YAML samples in `docs/` — because strict
authoring accepts no other, so a sample on any other version is a starting point that
would be refused.

### Three kinds of breaking change

- **Mechanical restructuring** — keys move, fold, or are renamed. A step handles it.
- **A capability was removed** — nothing to map onto. The step must **refuse**, and how it
  refuses is a contract:

  ```python
  sut["resources"] = migration_marker(
      "'GaussianVariation' was removed in version 4; choose a replacement",
      was=sut.get("resources"))          # what was there, for whoever has to decide
  ...
  raise UnmigratableConfig("...", partial=out, reached=3, capability="GaussianVariation")
  ```

  Two obligations. Leave a `migration_marker()` **wherever** the thing was — it is invalid by
  construction, so the file cannot validate and therefore cannot be launched from, which is the
  point: a config that loads cleanly but runs a *different experiment* is the worst outcome
  available. And raise with `partial=` holding the config migrated as far as you got, because the
  caller's useful move is to hand that to a person, not to report a dead end.

  **Never silently drop a key.** From there, `vast campaign rerun <campaign> --to-workspace <name>`
  materialises the partial config in a workspace with every outstanding decision marked, to finish
  with the ordinary authoring tools. The other fallback is to check out the `robovast_revision` the
  campaign's results recorded and run it there — the ladder and that recorded revision are
  complements, not alternatives.
- **Behaviour changed with no config change** — a default, a timestep, a metric definition.
  Versioning cannot see this and no step helps. The defence is that a campaign's image is
  pinned by digest and reused rather than rebuilt.

## Reading an old config

Three policies, all in `load_config` (`../common.py`). Pick by what the caller is doing, not by
convenience:

| policy | used by | old version |
|---|---|---|
| strict | authoring, launching a **new** campaign | rejected |
| subsection | reading one section (e.g. `results_processing`) | logged, not refused |
| upgrade-in-memory | displaying/importing/retriggering an **archived** campaign | laddered in memory |

`upgrade_config()` takes a dict and is what every in-memory upgrade uses.
`upgrade_config_file()` preserves comments (`ruamel.yaml`) and is only for rewriting a file
a human will then edit.

**An archived `_config/*.vast` is never rewritten.** It is the record of what the author
wrote; a retrigger migrates its *staging copy* instead.
