"""The config migration ladder: its invariants, its goldens, and its purity rule.

Deliberately does NOT reach into the parent superproject for the real version-1 campaigns
that motivated this ladder. ``robovast`` has to stand alone, so the shapes those files use
are reproduced in ``migrations/fixtures/v1.vast`` instead.
"""

import ast
import logging
import pathlib

import pytest
import yaml

from robovast.common.config import validate_config
from robovast.common.migrations import (BASELINE_CONFIG_VERSION, CONFIG_CURRENT, CONFIG_NEWER,
                                        CONFIG_TOO_OLD, CONFIG_UNVERSIONED, CONFIG_UPGRADABLE,
                                        SUPPORTED_CONFIG_VERSION, ConfigTooNew, ConfigTooOld,
                                        ConfigVersionError, classify_config, needs_upgrade,
                                        upgrade_config, upgrade_config_file)
from robovast.common.migrations import config as ladder
from robovast.common.migrations.config import v2_to_v3

_MIGRATIONS_DIR = pathlib.Path(ladder.__file__).parent
_FIXTURES = _MIGRATIONS_DIR.parent / "fixtures"


def _load(path):
    """Parse a fixture, telling the reader what to do when it is still a placeholder.

    ``new_config_migration.py`` seeds a comments-only golden on purpose, so a scaffolded
    step fails until its transform is implemented. Parsing that yields no documents at all,
    and the bare IndexError said nothing about how to proceed.
    """
    path = pathlib.Path(path)
    documents = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    if not documents or documents[0] is None:
        raise AssertionError(
            f"{path.name} has no content yet -- it is the placeholder golden a scaffolded "
            f"step starts with. Implement the step, then:\n"
            f"  python3 tools/new_config_migration.py --regenerate <from-version>")
    return documents[0]


def _step_versions():
    """``[(from, to)]`` for every step in the ladder."""
    return [(v, v + 1) for v in range(BASELINE_CONFIG_VERSION, SUPPORTED_CONFIG_VERSION)]


def test_one_step_per_version_increment():
    """The constant and the ladder cannot disagree.

    Already asserted at import time in the ladder module -- restated here so the failure
    reads as a test rather than a collection error, which is what a contributor who bumped
    the constant and forgot the step will actually see.
    """
    assert len(ladder._MIGRATIONS) == SUPPORTED_CONFIG_VERSION - BASELINE_CONFIG_VERSION


@pytest.mark.parametrize("step_file", sorted(_MIGRATIONS_DIR.glob("v*_to_v*.py")))
def test_migration_purity(step_file):
    """A step must never import the current config model.

    This is the rule that keeps *old* steps correct. A step that consults the current
    pydantic model changes meaning every time that model changes, so a migration written
    today would silently produce something different a year from now -- and the campaigns
    it was written for are exactly the ones nobody re-tests. A comment cannot enforce that,
    so the import graph is checked instead.
    """
    tree = ast.parse(step_file.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = sorted(name for name in imported
                       if name == "robovast.common.config"
                       or name.startswith("robovast.common.config."))
    assert not forbidden, (
        f"{step_file.name} imports {forbidden}. A migration step must be a pure "
        f"dict -> dict transform -- see migrations/README.md.")


@pytest.mark.parametrize("from_version,to_version", _step_versions())
def test_step_golden(from_version, to_version):
    """Each step, applied alone, still produces exactly what it produced when written.

    Goldens are per-step rather than per-fixture-to-current on purpose: a to-current golden
    would be invalidated by every future version bump and so would pin nothing. Per-step,
    adding a step touches no existing golden -- and editing an existing step breaks its own.
    """
    source = (_FIXTURES / f"v{from_version}.vast" if from_version == BASELINE_CONFIG_VERSION
              else _FIXTURES / f"v{from_version - 1}_to_v{from_version}.expected.vast")
    golden = _FIXTURES / f"v{from_version}_to_v{to_version}.expected.vast"
    assert source.exists(), f"missing ladder input {source.name}"
    assert golden.exists(), (
        f"missing {golden.name}. Every step needs a golden; 'make new-config-migration' "
        f"creates one.")
    step = ladder._MIGRATIONS[from_version - BASELINE_CONFIG_VERSION]
    assert step(_load(source)) == _load(golden)


@pytest.mark.parametrize("source", sorted(_FIXTURES.glob("v*_to_v*.*.input.vast")),
                         ids=lambda path: path.name)
def test_step_golden_case(source):
    """A step's branch the ladder's single chain does not reach, pinned by a golden of its own.

    ``v5_to_v6.packed_base.input.vast`` against ``v5_to_v6.packed_base.expected.vast``: the
    input is a file of the step's own version, so the chain's goldens stay untouched.
    """
    from_version = int(source.name.split("_to_v")[0][1:])
    golden = source.with_name(source.name.replace(".input.vast", ".expected.vast"))
    assert golden.exists(), f"missing {golden.name}, the golden of {source.name}"
    step = ladder._MIGRATIONS[from_version - BASELINE_CONFIG_VERSION]
    assert step(_load(source)) == _load(golden)


def test_baseline_reaches_supported_and_validates():
    """The whole chain, end to end: the oldest config becomes a valid current one."""
    upgraded, applied = upgrade_config(_load(_FIXTURES / f"v{BASELINE_CONFIG_VERSION}.vast"))
    assert upgraded["version"] == SUPPORTED_CONFIG_VERSION
    assert applied == [f"{a}_to_{b}" for a, b in _step_versions()]
    validate_config(upgraded)


def test_every_shipped_example_declares_the_supported_version():
    """The examples are what a reader copies, and strict authoring accepts one version only.

    Nothing else reaches them: the ladder's own assert sees the steps, the golden fixtures
    see each step's transform, and neither looks at a file shipped beside them. An example
    left on an older version hands the reader a starting point ``vast`` refuses.
    """
    examples = pathlib.Path(__file__).resolve().parents[2] / "configs" / "examples"
    shipped = sorted(examples.rglob("*.vast"))
    assert shipped, f"no examples under {examples}; the glob or the layout changed"
    stale = {}
    for path in shipped:
        declared = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("version")
        if declared != SUPPORTED_CONFIG_VERSION:
            stale[str(path.relative_to(examples))] = declared
    assert not stale, (
        f"examples declaring a version other than {SUPPORTED_CONFIG_VERSION}: {stale} — "
        f"upgrade each with 'vast configuration upgrade'")


def test_upgrade_does_not_mutate_its_input():
    """Callers hand us a config they still hold -- reading must not rewrite it."""
    raw = _load(_FIXTURES / f"v{BASELINE_CONFIG_VERSION}.vast")
    before = yaml.safe_dump(raw, sort_keys=True)
    upgrade_config(raw)
    assert yaml.safe_dump(raw, sort_keys=True) == before


def test_current_version_is_a_no_op():
    raw = {"version": SUPPORTED_CONFIG_VERSION, "execution": {}}
    upgraded, applied = upgrade_config(raw)
    assert applied == []
    assert upgraded is raw
    assert not needs_upgrade(raw)


def test_newer_version_is_refused_not_migrated():
    """A newer format cannot be migrated backwards, and pretending otherwise is worse."""
    with pytest.raises(ConfigTooNew) as excinfo:
        upgrade_config({"version": SUPPORTED_CONFIG_VERSION + 1})
    assert "upgrade robovast" in str(excinfo.value)


def test_version_below_baseline_is_refused():
    with pytest.raises(ConfigTooOld):
        upgrade_config({"version": BASELINE_CONFIG_VERSION - 1})


@pytest.mark.parametrize("raw", [{}, {"version": None}, {"version": "2"}])
def test_unusable_version_is_refused(raw):
    with pytest.raises(ConfigVersionError):
        upgrade_config(raw)


@pytest.mark.parametrize("raw,state", [
    ({"version": SUPPORTED_CONFIG_VERSION, "execution": {}}, CONFIG_CURRENT),
    ({"version": BASELINE_CONFIG_VERSION, "execution": {"image": "img:1"}}, CONFIG_UPGRADABLE),
    ({"version": SUPPORTED_CONFIG_VERSION + 1}, CONFIG_NEWER),
    ({"version": BASELINE_CONFIG_VERSION - 1}, CONFIG_TOO_OLD),
    ({}, CONFIG_UNVERSIONED),
    ({"version": None}, CONFIG_UNVERSIONED),
    ({"version": "2"}, CONFIG_UNVERSIONED),
])
def test_classification_follows_the_ladder_rather_than_the_version_field(raw, state):
    """Every reading path asks this one question, so it must answer from what the ladder does.

    A version that is absent or not an integer is *unversioned*: there is nothing to start the
    ladder from. Reading the field first and comparing it against the supported version puts
    those configs on whichever side of the comparison the field happens to fall, which is a
    verdict about an ordering that does not exist.
    """
    found = classify_config(raw)
    assert found.state == state
    assert bool(found.message) is (state not in (CONFIG_CURRENT, CONFIG_UPGRADABLE)), \
        "a refusal carries the ladder's own message; a usable config has none to carry"


def test_classification_names_the_steps_a_migration_would_apply():
    """The steps are what a caller records as *how* a campaign was brought forward, so they
    are part of the classification rather than something a caller re-derives."""
    found = classify_config(_load(_FIXTURES / f"v{BASELINE_CONFIG_VERSION}.vast"))
    assert found.state == CONFIG_UPGRADABLE
    assert found.version == BASELINE_CONFIG_VERSION
    assert found.steps == [f"{a}_to_{b}" for a, b in _step_versions()]


def test_secondary_containers_both_authored_shapes():
    """The name-maps-to-null shape must not lose a container's resources.

    Real v1 campaigns wrote ``- nav:`` with ``resources:`` as a *sibling*, which parses as
    ``{"nav": None, "resources": {...}}``. Reading only the documented nested shape would
    silently drop those resources, so both are covered here rather than only the one the
    documentation showed.
    """
    upgraded, _ = upgrade_config({
        "version": 1,
        "execution": {
            "image": "img:1",
            "secondary_containers": [
                {"nav": None, "resources": {"cpu": 2}},
                {"sim": {"resources": {"cpu": 3}}},
            ],
        },
    })
    containers = upgraded["execution"]["containers"]
    assert containers["nav"]["resources"] == {"cpu": 2}
    assert containers["sim"]["resources"] == {"cpu": 3}
    # v1 had one image per campaign and v2 has no inheritance: leaving these unset would
    # either fail validation (ad-hoc container) or silently adopt a different default.
    assert containers["nav"]["image"] == "img:1"
    assert containers["sim"]["image"] == "img:1"


def test_all_three_v1_secondary_container_shapes():
    """v1's own reader documented three, and only two were obvious from the campaigns here.

    Taken from ``normalize_secondary_containers`` at ``cdbf7da^`` -- the commit that folded
    these into ``execution.containers`` -- rather than from the ``.vast`` files lying around,
    some of which are interim snapshots from branches that were never a released format. A
    permanent, append-only migration fitted to one of those would encode a shape that never
    existed. The ``name:`` spelling is the one no campaign in this tree uses and that the
    pydantic model nonetheless accepted.
    """
    upgraded, _ = upgrade_config({
        "version": 1,
        "execution": {
            "image": "img:1",
            "secondary_containers": [
                {"name": "explicit", "resources": {"cpu": 1}},        # pydantic spelling
                {"sibling": None, "resources": {"cpu": 2}},           # what campaigns wrote
                {"nested": {"resources": {"cpu": 3}}},                # nested spelling
            ],
        },
    })
    containers = upgraded["execution"]["containers"]
    assert containers["explicit"]["resources"] == {"cpu": 1}
    assert containers["sibling"]["resources"] == {"cpu": 2}
    assert containers["nested"]["resources"] == {"cpu": 3}
    # v1 consumed `resources` (`sc.get('resources') or {}`), so carrying it preserves what
    # ran; dropping it would silently give the container a different limit.
    assert all(containers[name]["image"] == "img:1"
               for name in ("explicit", "sibling", "nested"))


def test_a_sibling_entry_with_more_than_one_config_key_still_finds_the_name():
    """v1 found the name as "the first key that is not a config key". Guessing by position or
    by null-ness diverges here, and the divergence is silent -- the container would be named
    `command` and the real one lost."""
    upgraded, _ = upgrade_config({
        "version": 1,
        "execution": {"image": "img:1",
                      "secondary_containers": [{"nav": None, "command": ["ros2", "launch"],
                                                "resources": {"cpu": 2}}]},
    })
    nav = upgraded["execution"]["containers"]["nav"]
    assert nav["command"] == ["ros2", "launch"]
    assert nav["resources"] == {"cpu": 2}


def _v2(**execution):
    """A minimal v2 config carrying *execution* keys, for the v2 -> v3 step."""
    return {"version": 2, "metadata": {"name": "x"},
            "execution": {"runs": 1, "scenario_file": "s.osc", **execution}}


def test_v3_drops_the_removed_execution_keys():
    """``bt_log`` and ``log_topics`` left the schema; a file carrying them must still load.

    Dropped rather than translated because neither has a v3 spelling: behaviour-tree
    logging is unconditional now, and what a run records beyond /rosout + /clock is the
    scenario's ``bag_record`` to say.
    """
    out = v2_to_v3.migrate(_v2(bt_log=False, log_topics=["/tf"]))

    assert "bt_log" not in out["execution"]
    assert "log_topics" not in out["execution"]
    assert out["version"] == 3


def test_v3_rescales_a_packed_timeout_into_a_job_budget():
    """v2's ``timeout`` was per run and the backend multiplied it up; v3's IS the job budget.

    So the campaign that asked for 100 runs at 600s a run was asking for a 60000s Job, and
    has to keep asking for it -- the number changes precisely so that what runs does not.
    """
    out = v2_to_v3.migrate(_v2(timeout=600, runs_per_job=100))

    assert out["execution"]["timeout"] == 60000


def test_v3_leaves_an_unpacked_timeout_exactly_as_written():
    """At ``runs_per_job`` 1 -- the default, and every timeout-declaring campaign there is
    -- per-run and per-job coincide, so the author's number is not touched."""
    assert v2_to_v3.migrate(_v2(timeout=300))["execution"]["timeout"] == 300
    assert v2_to_v3.migrate(_v2(timeout=300, runs_per_job=1))["execution"]["timeout"] == 300


@pytest.mark.parametrize("execution", [
    {"timeout": "600", "runs_per_job": 100},   # a string the schema will reject
    {"timeout": True, "runs_per_job": 100},    # bools are ints in Python; not a duration
    {"timeout": 600, "runs_per_job": "many"},
])
def test_v3_does_not_rewrite_a_malformed_timeout(execution):
    """A malformed value is the schema's to reject, where the message names the field.

    Coercing it here would launder a typo into a plausible number and lose the only
    evidence of where it came from.
    """
    out = v2_to_v3.migrate(_v2(**execution))
    assert out["execution"]["timeout"] == execution["timeout"]


def test_upgrade_config_file_preserves_comments(tmp_path):
    """A file a human will edit must keep its comments.

    The manual-migration workflow hands the upgraded file to a person precisely when
    decisions are needed; stripping their notes at that moment defeats the purpose.
    """
    target = tmp_path / "campaign.vast"
    target.write_text((_FIXTURES / f"v{BASELINE_CONFIG_VERSION}.vast").read_text(encoding="utf-8"),
                      encoding="utf-8")
    _, applied = upgrade_config_file(target, write=True)
    assert applied
    text = target.read_text(encoding="utf-8")
    assert f"version: {SUPPORTED_CONFIG_VERSION}" in text
    assert "# Baseline fixture for the config migration ladder" in text
    assert "name: ladder_fixture" in text


def test_upgrade_config_file_without_write_leaves_the_file_alone(tmp_path):
    target = tmp_path / "campaign.vast"
    original = (_FIXTURES / f"v{BASELINE_CONFIG_VERSION}.vast").read_text(encoding="utf-8")
    target.write_text(original, encoding="utf-8")
    upgraded, applied = upgrade_config_file(target)
    assert applied and upgraded["version"] == SUPPORTED_CONFIG_VERSION
    assert target.read_text(encoding="utf-8") == original


# -- v3 -> v4: fixed values move under `parameters:`, grouped by channel -------------

def test_v3_to_v4_folds_the_parameters_list_and_moves_the_sibling_channels():
    """The step the golden fixture cannot exercise: it predates any `configuration:` block."""
    from robovast.common.migrations.config.v3_to_v4 import migrate

    out = migrate({"version": 3, "configuration": [{
        "name": "a",
        "parameters": [{"map_file": "m.yaml"}, {"goal": 1}],
        "sim": {"overrides": {"x": 1}},
        "sut": {"nav2.a": 2},
        "variations": [{"V": {}}]}]})

    entry = out["configuration"][0]
    assert out["version"] == 4
    assert entry["parameters"] == {"scenario": {"map_file": "m.yaml", "goal": 1},
                                   "sim": {"overrides": {"x": 1}},
                                   "sut": {"nav2.a": 2}}
    assert "sim" not in entry and "sut" not in entry
    assert entry["variations"] == [{"V": {}}], "variations say how a value is produced, not where"


def test_v3_to_v4_folds_a_repeated_parameter_the_way_v3_already_read_it():
    """v3 collapsed the list with ``dict.update`` before anything read it, so the last
    entry already won. Writing it as a mapping states what the file always meant."""
    from robovast.common.migrations.config.v3_to_v4 import migrate

    out = migrate({"version": 3, "configuration": [
        {"name": "a", "parameters": [{"goal": 1}, {"goal": 2}]}]})
    assert out["configuration"][0]["parameters"]["scenario"] == {"goal": 2}


def test_v3_to_v4_leaves_a_configuration_with_nothing_fixed_alone():
    from robovast.common.migrations.config.v3_to_v4 import migrate

    entry = migrate({"version": 3, "configuration": [{"name": "a"}]})["configuration"][0]
    assert entry == {"name": "a"}


def test_v3_to_v4_migrates_the_search_template_the_same_way():
    """``search.parameters`` is a configuration block without its wrapper."""
    from robovast.common.migrations.config.v3_to_v4 import migrate

    out = migrate({"version": 3, "search": {"parameters": [{"k": "v"}]}})
    assert out["search"]["parameters"] == {"scenario": {"k": "v"}}


def test_v3_to_v4_is_idempotent_on_an_already_migrated_block():
    from robovast.common.migrations.config.v3_to_v4 import migrate

    v4 = {"version": 4, "configuration": [
        {"name": "a", "parameters": {"scenario": {"goal": 1}}}]}
    assert migrate(v4)["configuration"][0]["parameters"] == {"scenario": {"goal": 1}}


def test_a_migrated_search_template_validates_against_the_schema():
    """The step and the model have to agree about the shape, not just each be reasonable.

    Testing the transform alone let them disagree: the ladder rewrote ``search.parameters``
    into channels while the field was still annotated as a list, so every search campaign
    migrated cleanly and then failed to load.
    """


    v3 = {"version": 3,
          "execution": {"containers": {"scenario": {"image": "a"}}, "runs": 1},
          "search": {"strategy": "random",
                     "search_space": {"gap": {"type": "float", "low": 0.0, "high": 1.0}},
                     "extract": {"plugin": "p"},
                     "objectives": [{"name": "o"}],
                     "per_batch": 2,
                     "budget": [{"batches": 2}],
                     "parameters": [{"map_file": "m.yaml"}, {"goal": "$gap"}]}}
    upgraded, _applied = upgrade_config(v3)
    config = validate_config(upgraded)
    assert config.search.parameters == {"scenario": {"map_file": "m.yaml", "goal": "$gap"}}


def test_folding_the_parameters_list_keeps_the_notes_written_against_it(tmp_path):
    """A campaign documents its parameters one note per line, and those notes are often the
    only record of why a value is what it is. Restructuring must not spend them."""
    path = tmp_path / "campaign.vast"
    path.write_text("""\
version: 3
execution:
  containers: {scenario: {image: a}}
  runs: 1
configuration:
- name: documented
  parameters:
  # why the map is this one
  - map_file: m.yaml
  # why the goal is there
  # and a second line about it
  - goal: 3   # and a trailing note
""", encoding="utf-8")

    upgrade_config_file(str(path), write=True)
    text = path.read_text(encoding="utf-8")

    assert "# why the map is this one" in text
    assert "# why the goal is there" in text
    assert "# and a second line about it" in text
    assert "# and a trailing note" in text
    # and it is still the document the step meant to produce
    assert yaml.safe_load(text)["configuration"][0]["parameters"]["scenario"] == {
        "map_file": "m.yaml", "goal": 3}


def test_a_note_after_a_flow_list_survives_the_fold(tmp_path):
    """The attachment point that is easy to miss.

    ruamel files a note between two items against the PREVIOUS item's key -- unless that
    item's value was a flow collection, which ends the line the note would have attached to.
    Then it lands on the sequence, against the NEXT item's index. A fold that only reads the
    first place deletes every note written after a list, silently.
    """
    path = tmp_path / "campaign.vast"
    path.write_text("""\
version: 3
execution:
  containers: {scenario: {image: a}}
  runs: 1
configuration:
- name: documented
  parameters:
  - topics: ['/a',
             '/b']
  # SIXTY SECONDS -- the recorded value, and the reason it is not five
  # second line of that reason
  - wait: '60'
""", encoding="utf-8")

    upgrade_config_file(str(path), write=True)
    text = path.read_text(encoding="utf-8")

    assert "# SIXTY SECONDS -- the recorded value, and the reason it is not five" in text
    assert "# second line of that reason" in text
    assert yaml.safe_load(text)["configuration"][0]["parameters"]["scenario"]["wait"] == "60"


def test_the_note_before_the_first_item_is_not_printed_twice(tmp_path):
    """It sits against the ``parameters:`` key, which does not move. Carrying it onto the
    mapping as well emits it a second time -- and these blocks run to dozens of lines."""
    path = tmp_path / "campaign.vast"
    path.write_text("""\
version: 3
execution:
  containers: {scenario: {image: a}}
  runs: 1
configuration:
- name: documented
  parameters:
  # the reason for the map, at length
  - map_file: m.yaml
""", encoding="utf-8")

    upgrade_config_file(str(path), write=True)
    assert path.read_text(encoding="utf-8").count("# the reason for the map, at length") == 1


def test_a_rewrite_that_loses_a_comment_says_so(caplog):
    """The guard that would have caught both of the above without anyone reading a diff."""
    from robovast.common.migrations import _warn_about_lost_comments

    with caplog.at_level(logging.WARNING):
        _warn_about_lost_comments("c.vast", "a: 1  # kept\nb: 2  # why b is two\n",
                                  "a: 1  # kept\n")
    assert "why b is two" in caplog.text


def test_a_faithful_rewrite_says_nothing(caplog):
    from robovast.common.migrations import _warn_about_lost_comments

    with caplog.at_level(logging.WARNING):
        _warn_about_lost_comments("c.vast", "a: 1  # kept\n", "a: 1  # kept\n")
    assert caplog.text == ""
