.. _configuration:

Configuration
=============

This page documents all available parameters in the ``.vast`` configuration file format. The configuration file is written in YAML and defines all aspects of the RoboVAST workflow.

File Structure
--------------

A ``.vast`` configuration file has the following top-level structure:

.. code-block:: yaml

   version: 7
   extends: common/base.vast     # optional; see Extends
   metadata:
     title: "Project Title"
     description: "Project description"
     ...
   plugins:
     - my_plugin==1.2.3
   configuration_presets:
     ...
   configuration:
     - name: scenario1
       ...
   execution:
     ...
   search:                       # optional; see Search Section
     ...
   results_processing:
     ...
   visualization:
     ...

Version
-------

**Type:** Integer

**Required:** Yes

Specifies the version of the configuration file format. A file you are authoring may
declare only the current one:

.. code-block:: yaml

   version: 7

An **older** version is migrated forward rather than refused:

* a campaign's archived ``_config/*.vast`` is upgraded in memory whenever it is read, so an
  old campaign can still be displayed, imported and re-run. That file is never rewritten --
  it is the record of what its author wrote.
* a file you are authoring is upgraded in place by ``vast configuration upgrade``, which
  preserves comments.

A **newer** version is refused: a format from a later robovast cannot be migrated backwards,
so the answer is to upgrade robovast. See ``src/robovast/common/migrations/README.md`` for
the ladder itself and for when the version is bumped at all.

**Version 4 → 5.** A campaign's tables are built from its records by the decoder, so three
things a version-4 file could say about how postprocessing produced them have nothing left to
act on. The step, applied the same way to ``search.postprocessing``:

* ``results_processing.resources`` is removed. It sized the pod that converted a campaign's bags;
  no run and no table depends on it.
* a bare ``run_log`` or ``resource_usage`` entry in ``postprocessing`` is removed: both tables are
  built for every run.
* ``run_log`` or ``resource_usage`` **with parameters** — ``run_log: {min_severity: warn}`` — is
  refused, and the upgrade leaves a marker in its place. The ``run_log`` table holds every line;
  filter by severity where it is read (every log surface takes a minimum severity), then delete
  the marker.
* ``execution.local`` is removed. It held the overrides of a run on a developer's Docker, and a
  campaign runs on a cluster, where the block applied to nothing.

**Version 5 → 6.** ``execution.timeout`` is the budget of one run, not of a job. A file that
packed ``k`` runs behind ``timeout: T`` gets ``ceil(T / k)`` per run, the share it allotted
each; at ``runs_per_job: 1`` the timeout is left as written. ``runs_per_job`` is kept under
``mode: base``, which still packs runs (:ref:`runs_per_job <config-runs-per-job>`), and dropped
under every other mode, where the current schema refuses packing: there each run is a job.

**Version 6 → 7.** The top-level ``general:`` section is removed: nothing in robovast read it,
and a variation plugin is constructed without it. The step drops the section, and a current
file that still declares ``general:`` is refused naming the key. A value a variation plugin
needs is one of that plugin's own parameters, under its entry in ``variations``.


.. note::

   **A key stated twice in one mapping is refused**, naming both lines. YAML keeps the last of
   the two, so the losing block stays in the file, still reads as the configuration, and is
   applied to nothing -- a campaign that runs, reports every cell normally, and was configured
   by something nobody wrote.

   It is reachable by ordinary means rather than by typing a key twice on purpose: a block
   indented at a list's level belongs to the entry *above* it, so a ``sut:`` or ``parameters:``
   block written after one configuration's body and before the next one's ``- name:`` silently
   replaces the block of the entry before it.

   Anchors and ``<<:`` merge keys are unaffected -- an explicit key overriding a merged one is
   what a merge is for. Reading an *archived* campaign is not refused either: it already ran,
   with the value a repeat keeps, and that is the value read back, with a warning saying so.


.. _config-extends:

Extends
-------

**Type:** String (a path)

**Required:** No

Another ``.vast`` this campaign is built on. Campaigns that differ in a few lines are
otherwise written by copying a neighbour, and what drifts afterwards is never the part anyone
meant to change -- a container's resources, a postprocessing step, a dashboard.

.. code-block:: yaml

   # common/nav2-base.vast -- no version, no execution: it is a fragment, not a campaign
   execution:
     containers:
       simulation: {backend: roqsim, resources: {cpu: 1.0, memory: 6Gi}}
       sut:        {image: "family:robovast", resources: {cpu: 4, memory: 6Gi}}
     runs: 5

.. code-block:: yaml

   version: 7
   extends: common/nav2-base.vast
   execution:
     containers:
       sut: {resources: {cpu: 8}}      # memory: 6Gi is inherited

**Mappings merge at every depth; lists and scalars are replaced.** That is the rule to hold on
to, and the one you meet first: you cannot add one panel, one postprocessing step, one
``run_files`` pattern or one ``configuration:`` entry -- a list is inherited whole or restated
whole. Appending cannot be the default and still be undone, because a campaign that meant to
replace a list would silently run both.

A base may ``extends:`` a base in turn. Each link overrides the one beneath it, and a cycle is
refused naming the chain.

**A base is a fragment, and is never validated on its own.** It usually has no ``execution:``,
which the schema requires, so only the merged document is a campaign. For the same reason
**every relative path resolves against the campaign's directory, not the base's**: a base is
part of its child rather than a document in its own right.

**A base must live under the campaign's project directory** -- beside it, in a subdirectory,
anywhere below it. There is no rule about which, and no marker key or second file extension: a
``.vast`` another one extends is a base because something extends it. The containment rule is
the one that matters, because only the project directory is copied into a service workspace,
so a base outside it is simply absent wherever the campaign is not run from this tree; it is
refused rather than warned about, since a base *is* the campaign.

Resolution is total and happens when the file is loaded, so nothing downstream knows the key
existed. Two consequences worth knowing:

* **A configuration's identity does not change.** It is hashed from the resolved block, so
  moving an existing campaign onto a base leaves every ``config_identifier`` as it was and its
  results stay comparable with what it produced before.
* **The archive keeps both.** ``_config/`` mirrors the project tree, so the campaign and every
  base it was built on are stored at the paths the author gave them, and a campaign
  reconstructed from its results still says what it said. Which of those files is the campaign
  is recorded in ``_config/.campaign`` rather than guessed at.

A base does not make a workspace ambiguous: with several ``.vast`` files, the ones others
extend are not candidates to launch. A file **nothing** extends still is -- an orphan cannot be
told from a second campaign -- so extending a sibling campaign works but is worth avoiding:
editing a campaign that others inherit from silently changes them, where a base extracted for
the purpose says what it is.


Metadata Section
----------------

**Type:** Dictionary

**Required:** No

The ``metadata`` section allows you to provide structured information about the run configuration. This section can contain arbitrary key-value pairs and nested structures. If present, the metadata will be included in the generated ``configurations.yaml`` file.

.. code-block:: yaml

   metadata:
     title: "Robot Navigation Results"
     description: "Autonomous navigation performance evaluation"
     creator: "Your Name"
     keywords: ["robotics", "navigation", "ROS2"]
     license: "CC-BY-4.0"
     custom_fields:
       nested_data: "value"

All fields within ``metadata`` are optional and can be customized according to your needs.

.. note::

   **Campaign directory naming:** if ``metadata.name`` is set, it is used as
   the prefix for the campaign output directory:
   ``<name>-YYYY-MM-DD-HHMMSS`` (e.g. ``navigation-evaluation-2026-03-10-142530``).
   When ``metadata.name`` is omitted the prefix defaults to ``campaign``
   (e.g. ``campaign-2026-03-10-142530``).


Plugins Section
---------------

**Type:** List of strings

**Required:** No

The ``plugins`` section declares the **Python plugin packages** this campaign needs.
Two kinds of plugin resolve from it: **variation types** not built into ``robovast`` /
``robovast-nav`` (for example the ``scenario_mt`` metamorphic types), and
**postprocessing** plugins — an entry-point postprocessing command, or the
third-party dependencies a local ``./file.py:Class`` postprocessing plugin imports.
Each entry is a `pip requirement specifier
<https://pip.pypa.io/en/stable/reference/requirement-specifiers/>`_, in one of three
forms:

.. code-block:: yaml

   plugins:
     # 1. published on a package index — pin the version
     - my_plugin==1.2.3
     # 2. a git repository — pin a ref (branch, tag, or commit)
     - scenario_mt @ git+https://github.com/org/scenario_mt@main
     # 3. a wheel you uploaded into this project — a workspace-relative path
     - ./plugins/my_plugin-1.0.0-py3-none-any.whl

The packages are installed into a virtual environment under ``.robovast_plugins/``
(next to your ``.vast`` for a workspace, or inside the campaign for a re-run), together
with their dependencies, and put on ``sys.path`` before the variations are composed — so
the variation type names resolve — and again before postprocessing runs, so postprocessing
plugins and their dependencies resolve (including on a re-run in a fresh process after a
service restart).

The install is **resolved against robovast's own environment**, so anything the host
already provides is satisfied rather than reinstalled, and only what is genuinely missing
lands in the workspace. One consequence is worth stating: **your plugin should not declare
a dependency on robovast**. A plugin is loaded *into* robovast's process, not installed
beside it, so the host always provides it — and an installer that ignored what was already
present would give the workspace a second copy of robovast, whose entry points would then
be the only ones the process could see. ``validate_project`` reports the declaration if it
finds it.

The directory does not travel: it is excluded from workspace pushes and from image build
contexts, and it is rebuilt wherever a campaign is composed.

.. note::

   **Private git repositories.** A ``git+https`` URL to a private repository needs
   credentials. Provide a GitHub token at deployment time — set ``ROBOVAST_GIT_TOKEN``
   (or ``GITHUB_TOKEN`` / ``GH_TOKEN``) in your project's ``.env`` file (or the
   environment) when you run ``vast cluster setup`` **or**
   ``vast service upgrade``; it is stored as a Kubernetes Secret, and removing
   the variable and upgrading again deletes it.

   That one token serves **both** places a private repository is reached, so there is
   nothing per-project to configure: the service uses it to clone a top-level
   ``plugins:`` entry, and a container's ``python_packages`` git spec installs with it
   inside the image build (as a BuildKit secret — mounted for the install step only,
   so it is in no image layer and no build history, and no ``.vast`` ever carries a
   credential).

   One token covers every repository its account can read; nothing has to be declared
   per repository. It is reachable by any build this deployment runs, so prefer a
   read-only, org-scoped fine-grained PAT over a personal classic one:

   #. go to GitHub → Settings → Developer settings → **Fine-grained tokens**;
   #. **Generate new token**;
   #. set **Resource owner** to your organization — not your personal account, or the
      token cannot see the organization's repositories;
   #. choose **All repositories**, or select the ones the campaigns install from;
   #. set **Contents** to **Read-only** — nothing here writes;
   #. generate it and store it securely; put it in ``.env`` as above.

   Check it before deploying, because the failure mode is misleading — a fine-grained
   token returns **404 Not Found** for a private repository it was not granted, and
   ``git`` reports ``Write access to repository not granted`` for what is only a *read*
   it may not do::

      GH_TOKEN=<token> gh api repos/<org>/<repo> -q .full_name

   A missing token fails **before** the build, when the ref is resolved to a commit:
   ``cannot resolve … the repository needs credentials this deployment does not have``.
   Alternatively, upload a pre-built wheel into the project and reference it by its
   workspace-relative path (form 3 above) — this needs no credentials at all.

.. tip::

   For a single, dependency-free custom variation you do not need to package it: put
   the ``.py`` file in your project and reference the class directly from a
   ``variations`` entry as ``relative/path.py:ClassName`` (see :ref:`variation-points`).
   The module is archived with the campaign and hashed into its config identity, so such a
   variation stays re-runnable — but it has to be **one self-contained module**, with no
   sibling imports and no data file of its own. Anything larger belongs in ``plugins:``.


.. _config-presets:

Configuration presets
---------------------

**Type:** Mapping of preset name → configuration body

**Required:** No

Reusable configuration bodies, composed by a configuration entry's ``use:``. A factorial
design is then written as its axes rather than as its cross product -- a robot, a stack and a
trial are three presets, and each cell names the three it is:

.. code-block:: yaml

   configuration_presets:
     robot-tb4:
       parameters:
         scenario: {description_package: nav2_minimal_tb4_description}
         sim:      {config: world/nav2.yaml}
     stack-bringup:
       parameters:
         scenario: {params_file: files/nav2/nav2_params.yaml}
         sut:      {bringup.bt_navigator.ros__parameters.default_nav_to_pose_bt_xml: /config/files/bt.xml}

   configuration:
   - name: bringup-mppi-tb4
     use: [robot-tb4, stack-bringup]
     parameters:
       sut: {bringup.velocity_smoother.ros__parameters.max_velocity: [0.306, 0.0, 1.9]}

A preset carries exactly what a configuration carries, minus what belongs to one
configuration: it may not set ``name:``, and it may not ``use:`` another preset. **Presets do
not nest** -- one flat level is what keeps "read the entry and the presets it names" a complete
account of what a configuration runs, and sharing presets between *files* is what
:ref:`extends <config-extends>` is for.

**Do not reach for YAML merge keys instead.** ``<<:`` is shallow, so where several presets
contribute to one subtree -- three of them writing ``parameters.scenario``, say -- all but the
first are dropped **with no error**, and the campaign runs its full sweep against values nobody
wrote.

Precedence
^^^^^^^^^^

Four layers, lowest to highest::

   preset parameters  <  parameters  <  preset variations  <  variations

Two axes rather than four rules: **preset before entry, and fixed before variation.** Within a
layer, presets apply in ``use:`` order. The second axis is not new -- a variation has always
won over the fixed value it varies -- so presets split each existing layer in two and change no
existing precedence.

Overriding a preset is the ordinary case and is silent: the entry is more specific than the
axes it composes, and the override is visible where the reader is already looking.
``{$absent: true}`` works there too, so an entry can delete a key a preset set.

The consequence worth knowing, because it will surprise someone: **an entry's ``parameters:``
does not beat a preset's ``variations:``.** To override a preset's sweep, declare your own
variation on that destination, which replaces the preset's rather than crossing with it.

What is refused
^^^^^^^^^^^^^^^

* a ``use:`` naming a preset the file does not define, listing the ones it does;
* **two presets writing one destination** -- which of them won would be decided by the order of
  a list two lines away, and the losing write is recorded nowhere. Set it in the configuration
  itself, which wins over every preset, or split the presets so one owns the destination.
  ``sim:`` is compared on the flattened path, so the nested and dotted spellings of one
  destination collide as they should;
* two presets sweeping one destination, which is a factor crossed with itself;
* ``name:`` or ``use:`` inside a preset, and a preset named twice in one ``use:``.

A preset that is **never used** is reported and not refused: ``vast configuration
export-configs`` copies the whole document and replaces only ``configuration:``, so refusing
would turn a working command into one that emits files nothing can load.

Presets are resolved when the file is loaded, so nothing downstream sees them, and a
configuration's identity is hashed from the resolved block -- rewriting a campaign onto presets
leaves every ``config_identifier`` unchanged and its results comparable with what it produced
before.


Configuration Section
---------------------

The ``configuration`` section defines which runs are to be executed. It is a list where each
entry represents a scenario. An entry states which presets it is built from (``use:``), the
fixed values it writes (``parameters:``, grouped by channel), and how those values are swept
(``variations:``).

Scenario Definition
^^^^^^^^^^^^^^^^^^^

Each scenario in the configuration list has the following structure:

name
""""

**Type:** String

**Required:** Yes

A unique identifier for the scenario. This name will be used as the directory name for results.
It must be lowercase and must not contain underscores, spaces, or periods (use hyphens instead).

.. code-block:: yaml

   configuration:
   - name: test-scenario-1

parameters
""""""""""

**Type:** Dictionary of channel → values

**Required:** No

The fixed values this configuration writes, applying to all of its runs, **grouped by the
:ref:`channel <config-variation-destination>` they land in**. One grammar for all three, so
which channel a value goes to is said by the key it is under and never by the shape that key
happens to have:

.. code-block:: yaml

   configuration:
   - name: test-fixed
     parameters:
       scenario:                     # what the trial does: parameters the .osc declares
         growth_rate: 0.07
         initial_population: 123
         goal_pose: {position: {x: 10.0, y: 5.0}}
       sim:                          # what it runs in: nested, against the backend's schema
         overrides: {components: {ceiling: {enabled: false}}}
       sut:                          # how the stack is configured: FLAT <source>.<path> keys
         nav2.local_costmap.local_costmap.ros__parameters.inflation_layer.inflation_radius: 0.55

``scenario:`` names are checked against the ones the scenario file declares, so a parameter no
scenario has is refused rather than passed to nobody.

``parameters`` and :ref:`variations <config-variations>` **compose**: these are the fixed base
of every cell, and a variation writing the same destination wins over the value here.

.. _config-variations:

variations
""""""""""

**Type:** List of variation definitions

**Required:** No

Defines parameter variations to create multiple run configurations. Each variation uses a plugin-provided variation type. See :ref:`variation-points` for available variation types.

Multiple variations are combined using Cartesian product to generate all possible parameter combinations.

.. _config-variation-destination:

**Every factor names where it lands**, with exactly one of three keys — ``scenario:`` for a
parameter the scenario file declares, ``sim:`` for the simulator's own configuration,
``sut:`` for a configuration file the system under test reads:

.. code-block:: yaml

   configuration:
   - name: test-variations
     variations:
     - ParameterVariationList:
         scenario: speed
         values:
         - 1.0
         - 2.0
         - 3.0
     - ParameterVariationList:
         sim: components.floorplan.floor.friction
         values:
         - 0.6
         - 1.4
     - ParameterVariationList:
         sut: nav2.local_costmap.local_costmap.ros__parameters.inflation_layer.inflation_radius
         values:
         - 0.30
         - 0.55

This example creates 3 × 2 × 2 = 12 run configurations.

The three keys sit at the same level and none is a default, so a factor's destination is
readable from the line it is written on — and each is checked against the right schema: a
``scenario:`` name against the scenario file's declared parameters, a ``sim:`` key against
the simulator backend's, a ``sut:`` destination against the config file the campaign
declared. See :ref:`the simulation channel <sim-channel>` and :ref:`the sut channel
<sut-channel>` for what can go on the second and third.

**Which channel a value belongs to is one question:** *who owns the schema it is checked
against?* A key in a file the stack reads is ``sut:``. A value the ``.osc`` declares and
acts on is ``scenario:`` — **including a launch argument**, because the scenario owns the
launch invocation and there is no file to address. A value the simulator's own
configuration declares is ``sim:``.

.. warning::

   **``scenario:`` and ``sut:`` overlap, and nothing validates the boundary.** A stack
   parameter can be declared in the ``.osc`` and written into the stack's file at run time,
   and RoboVAST cannot tell such a parameter from trial protocol — the scenario file
   accepts any parameter it declares, whether or not the stack has a matching key. So this
   is a rule you follow rather than one you are stopped from breaking, and the cost of
   breaking it is a value checked by nobody.

.. note::

   ``name:`` is not a destination and is refused, naming the three keys that are: one
   spelling per destination is what keeps the commonest line in a ``.vast`` from having two.

.. _config-variation-slots:

Variations that produce several values
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A generator does not produce *a* value — ``PathVariationRandom`` produces a start pose and
goal poses, ``FloorplanGeneration`` a map and a 3D mesh. Those plugins declare **output
slots**, and the same two keys take a *slot to destination* mapping:

.. code-block:: yaml

   - PathVariationRandom:
       scenario: {start: start_pose, goal: goal_poses}
       path_length: 15.0
       num_paths: 1

   - FloorplanGeneration:
       floorplans: [environments/secorolab/secorolab.fpm]
       scenario: {map: map_file}
       sim:      {mesh: components.floorplan.mesh}

The floorplan case is why a plugin may use **both** keys at once: nav2 reads the occupancy
map at run time, while the simulator has to compile the mesh into its model — the two
artifacts sit on opposite sides of :ref:`the compile boundary <sim-channel>`, and no single
key could say so.

Every declared slot must be bound; an unknown slot is refused naming the ones that exist. A
plugin may also declare *optional* outputs — obstacle geometry for a simulator to compile is
one — which are simply not produced when left unbound.

A slot may name a destination on **more than one** channel, for the case where one value is
wanted on both sides of the compile boundary. A drawn start pose is the example: the simulator
compiles the robot where the path begins, and the stack under test is told where that is —
one pose, so the trial no longer has to move the robot itself once the run is going.

.. code-block:: yaml

   - PathVariationRandom:
       scenario: {start: start_pose, goal: goal_pose}
       sim:      {start: components.robot.pose}

Both destinations are written from the one call, so they cannot disagree. Binding the second
is optional and changes nothing for a campaign that leaves it out. Note what this is *not*:
two outputs whose contents differ — an obstacle's spawner arguments and its compiled geometry
— remain two slots, because they are two values rather than one value in two places.


.. _config-variation-reads:

Variations that read what an earlier one produced
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Some plugins consume a value rather than only producing one. ``ObstacleVariation`` places
obstacles along the route the robot drives, so it needs the start and the goals — which
``PathVariationRandom`` produced a moment earlier, under whatever parameter names this campaign
chose. It declares those as **input slots**, and normally binds nothing:

.. code-block:: yaml

   - PathVariationRandom:
       scenario: {start: start_pose, goal: goal_poses}
   - ObstacleVariation:
       scenario: {objects: static_objects}

The name travels with the configuration: the variation that wrote ``start`` recorded the
parameter it bound, and the one reading ``start`` takes it from there. Rename the parameter and
you rename it once, on the line that writes it.

A configuration that sets the value **itself** has no earlier variation to inherit from — the
poses are in its own ``parameters:`` block — so it says where to read them with ``reads:``:

.. code-block:: yaml

   - name: one-fixed-route
     parameters:
       scenario:
         start_pose: {position: {x: -2.0, y: -0.5}}
         goal_poses: [{position: {x: 2.0, y: 0.5}}]
     variations:
     - ObstacleVariation:
         scenario: {objects: static_objects}
         reads: {start: start_pose, goal: goal_poses}

There is no conventional name to fall back on: an input that nothing wrote and no ``reads:``
names is refused before the campaign runs, saying which slot and both ways to satisfy it.
``reads:`` also wins where it is given, so a configuration can read a parameter other than the
one a preceding variation wrote. Each plugin's inputs are listed with it under
:doc:`variation`.


.. _sut-channel:

Varying the system under test
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

**How the stack is configured belongs to a configuration.** Not per campaign, and not per
run: repetitions of a configuration share one configuration of the stack, which is what
makes them repetitions.

A container declares the files that configure it, and a ``sut:`` destination names one of
them plus a path inside it:

.. code-block:: yaml

   execution:
     containers:
       sut:
         config_files:
           nav2: files/nav2_params.yaml                       # inferred: yaml
           bt:   files/nav2_bt.xml                            # inferred: xml
           rmw:  {file: files/dds_profile.custom, format: xml}  # inference cannot help

   configuration:
   - name: inflation-vs-recovery
     variations:
     - ParameterVariationList:
         sut: nav2.local_costmap.local_costmap.ros__parameters.inflation_layer.inflation_radius
         values: [0.30, 0.55]
     - ParameterVariationList:
         sut: bt.//RecoveryNode[@name='NavigateRecovery']/@number_of_retries
         values: [2, 6]

**A source name is unique across the campaign**, even though it is declared on a container.
A destination names a source and nothing else, so the container it sits under says *who
owns and reads that file* rather than scoping its name — the ``sut`` role, or an ad-hoc
container beside it for a stack that runs in more than one. Two containers declaring the
same name is refused for that reason, naming both.

**The pairing is one to one in both directions**: two sources may not name the same file
either. Each source is loaded, edited and written back as a whole document, so two names for
one file produce two documents and one staged path — the second write replaces the first, and
every destination on the losing source silently does nothing. A file has one spelling that
works, so the second name is refused rather than picked.

**A format owns its own path syntax.** RoboVAST splits a destination once, on the first
``.``, to find the source; everything after that goes to the file's format untouched. So
the mapping formats take dotted keys — with ``[0]`` for a list index and ``['a.b']`` for a
key a dot would otherwise split, which a ROS parameter file needs for
``qos_overrides./tf`` — and the XML format takes XPath. The predicate in the example above
is doing real work: that behaviour tree names three different nodes ``RecoveryNode``, so
nothing without predicates could pick one.

**Formats are plugins**, under the ``robovast.sut_formats`` entry point, with ``yaml``,
``json`` and ``xml`` built in and registered through that same entry point. A stack
configured by something else needs a package, not a change here — see
:ref:`extending-sut-formats`.

**The extension names the format**; ``format:`` is for a file whose name does not. An
extension no registered format claims, with no ``format:`` beside it, is refused naming the
ones that are — never guessed at, because the bad case is not the file that fails to parse
but the one that parses into a document whose addresses are all wrong.

**Varying structure, not only values.** A value need not be a scalar, so replacing a whole
list, mapping or subtree is the ordinary case and each level is written out:

.. code-block:: yaml

   - ParameterVariationList:
       sut: nav2.local_costmap.local_costmap.ros__parameters.plugins
       values:
       - ["obstacle_layer", "inflation_layer"]
       - ["obstacle_layer", "voxel_layer", "inflation_layer"]

Enumerating the levels rather than saying "append" is deliberate: it is what keeps the
``.vast`` the single source of truth for the variation space. For XML the same move covers
adding and removing children, because a subtree carries its own.

**Absence** is the one level an assignment cannot express — a configuration block that is
present and empty is not one that is absent, and stacks tell them apart. It is a value,
usable both as a fixed setting and as a factor level:

.. code-block:: yaml

   configuration:
   - name: no-voxel
     parameters:
       sut:
         nav2.local_costmap.local_costmap.ros__parameters.voxel_layer: {$absent: true}

**A per-configuration ``sut:`` block is flat**, unlike ``sim:``, and this is the one place
the two channels differ. Everything after the source name belongs to the file's format and
may be an XPath, which no nested mapping can express — so a block is one string key per
destination, split exactly once.

What each configuration gets
""""""""""""""""""""""""""""

A **rewritten copy** of every source it touched, staged under its own configuration
directory and mounted at ``/config/<path>`` — the declared path, exactly where the
campaign's own copy would otherwise be. The campaign's file is never modified, and it is not
staged beside the copy, so that path holds one file: the one belonging to the cell that is
running.

Beside them, ``<campaign>/<config>/_config/sut.config`` records the whole resolved block —
a **record**, not an input, mirroring what ``sim:`` writes to ``sim.config`` and ``scenario:``
to ``scenario.config``. The rewritten copies are what the cell runs; this is what a reader
consults to see which factor produced which value, without diffing two copies of a stack's
configuration.

Two things are refused rather than left to go wrong quietly:

* a source declared on the ``simulation`` or ``scenario`` container — their configuration is
  addressed by ``sim:`` and ``scenario:``, and two channels addressing one surface is how
  they come to disagree;
* a destination on ``env``, a source name reserved for the environment: no execution backend
  delivers an environment per configuration, so a factor written there would not vary. It is
  refused before any variation runs; a campaign-wide value goes in ``execution.env``.

A source whose path would land on a file the run itself owns at ``/config`` — the
entrypoint, the scenario, a parameter document — is refused at composition, naming the set.
Only the mount root is contested; the run writes nothing into a subdirectory of it, so
``nav2/scenario.config`` is a campaign's own business.

A declared source is **excluded from** ``run_files`` staging, so exactly one copy of it
reaches the container. Campaigns stage their inputs with patterns (``files/*.yaml`` to pick
up a map), and a source caught by one is not an author error to correct — but staging the
original beside the rewritten copy would leave *which file the stack opens* deciding whether
the campaign varied anything, and a run against unvaried configuration succeeds and reports
normally. With one copy, a scenario still naming the old path fails on a missing file
instead. The content still reaches the configuration's identity, hashed separately, and the
original is archived in ``<campaign>/_config/`` without being mounted — composition reads it
to write each copy, so a restart, a retrigger or a workspace rebuilt from the campaign needs
it there.

What is checked before anything runs
""""""""""""""""""""""""""""""""""""

Every destination is resolved against the declared source and checked against the file
itself, at composition — the component that owns the schema is the one that says what is
addressable. A configuration's fixed ``sut:`` block is checked exactly as a factor is, with
the factors and before any variation runs, whether or not the campaign declares a source: a
mapping format's assignment *creates* the path it is given, so an unchecked misspelling
would write a key the stack never reads, in a cell that runs and reports normally.

What must exist is the **parent**: a factor may legitimately set a key the file leaves at
its default, so refusing an absent leaf would reject a correct campaign.

A format that cannot decide (a malformed XPath, say) leaves that destination unchecked and
**says so at warning level**. A skipped check is never silent, because silence is
indistinguishable from a check that passed.

Each plugin's slots, and whether they are required, are listed with it under
:ref:`variation-points`.

.. note::

   The retired positional form (``name: [map_file, mesh_file]``) is refused. Which output a
   list entry meant depended on remembering its position, and the plugins whose destination
   names are chosen per campaign could not be described by it at all.

.. note::

   ``parameters`` and ``variations`` may be given together for the same scenario, on every
   channel: the fixed block is what the configuration starts from and a factor writing the
   same destination wins over it. That is how a cell holds one thing fixed while sweeping
   another.


sim
"""

**Type:** Dictionary

**Required:** No

Fixed values for the **simulator this configuration runs in**, written under
``parameters:`` beside the other two channels. ``scenario:`` is what the trial does; ``sim:``
is what it runs in:

.. code-block:: yaml

   configuration:
   - name: roofless
     parameters:
       scenario: {goal_pose: {position: {x: 10.0, y: 5.0}}}
       sim:
         overrides:
           components: {ceiling: {enabled: false}}

A nested mapping against the backend's own schema, merged over
:ref:`execution.containers.simulation <config-containers>` — which stays the campaign-wide
*default*. A world belongs to a configuration, never to a campaign and never to a single
run.


sut
"""

**Type:** Dictionary

**Required:** No

Fixed values for **how the system under test is configured** in this configuration — the
third channel beside ``scenario`` and ``sim``, likewise under ``parameters:``:

.. code-block:: yaml

   configuration:
   - name: no-voxel
     parameters:
       sut:
         nav2.local_costmap.local_costmap.ros__parameters.voxel_layer: {$absent: true}

A **flat** mapping of ``<source>.<path>`` to value, unlike ``sim``: everything after the
source name belongs to that file's format and may be an XPath, which no nested mapping can
express. Merged under any variation writing the same destination, and checked against the
declaring file exactly as a factor's destination is. See :ref:`the sut channel <sut-channel>`
for what a source is.


Execution Section
-----------------

The ``execution`` section specifies how and where tests are executed. A key it does not
declare is refused by name, so a misspelling fails validation instead of running the campaign
without it.

.. _config-containers:

containers
^^^^^^^^^^

**Type:** Mapping of container name → container block

**Required:** Yes

Every container this campaign runs. One namespace, shared by the schema, by
``exec_in_container(container=...)`` and by a scenario's ``remote("ipc:///ipc/<name>")``,
so a name means the same thing everywhere.

**Three names have a defined meaning**, and how many *actual* containers back them
depends on the campaign — a caller never has to know which:

``scenario``
   Runs scenario-execution. Every campaign has one.
``simulation``
   The simulator. May be its own container, the *same* container as ``scenario`` (a
   simulator stepped in-process by scenario-execution), or the same one as ``sut`` (a
   stack that bundles its own simulator).
``sut``
   The system under test.

Any other key is an ad-hoc container and must state its own ``image`` (and normally
``command``) — only the known roles have a default.

.. code-block:: yaml

   execution:
     containers:
       scenario:
         resources: {cpu: 8}
       sut:
         image: family:robovast
         system_packages: [ros-jazzy-navigation2]

Note what is *not* there: the scenario container names no image. Which RoboVAST image a
container needs follows from its role, and which registry it comes from belongs to the
deployment — see :doc:`images`.

Every block takes the same keys:

``image``
   **What the container starts from.** With no package keys that is also what it runs;
   with them, a derived image is built on top. There is no separate ``base_image`` and no
   author-chosen tag — the tag is the container's name — so a campaign states what a
   container *adds*, never what it adds to.

   **This field is for images of your own**, and is used exactly as written — never
   reprojected or re-tagged. Omit it on ``scenario`` to get the RoboVAST framework image,
   which is the normal case; write ``family:<member>`` to base a container of yours on a
   RoboVAST image while still following the deployment's project. :doc:`images` has the
   whole story.
``provenance``
   **Required when ``image`` is one RoboVAST neither built nor publishes.** Two fields,
   ``source`` (the repository or path holding the image's build definition) and ``revision``
   (the commit that built it), plus an optional ``build_recipe`` for a build that is not the
   obvious one.

   .. code-block:: yaml

      containers:
        sut:
          image: my-registry/experiment-sut:humble
          provenance:
            source: https://github.com/org/experiment-images
            revision: 4f2a1c9e8b7d6a5f4e3c2b1a0f9e8d7c6b5a4938
            build_recipe: cd compose && docker compose build

   Without it, **validation and launch both refuse the campaign.** That one field otherwise
   makes the whole campaign untraceable: nothing in its results could say what the image was,
   so it could never be re-run or audited — and the gap only surfaces once it is too late to
   ask. RoboVAST cannot derive this, which is why the author has to state it.

   Not needed for anything RoboVAST can identify itself: an image it builds (you declared
   ``system_packages``, ``python_packages`` or ``ros_packages``), a ``family:`` reference, a ``build:`` reference,
   a container with no ``image`` at all, or a concrete reference to a published family member
   such as ``ghcr.io/<project>/robovast-roqsim:latest``.

   If you would rather not track this, declaring ``system_packages``/``python_packages`` and
   dropping ``image`` lets RoboVAST build the container and record everything automatically.
   ``--allow-opaque-image`` launches anyway and records the exemption on the campaign.
``system_packages``
   apt packages (``apt-get install -y``).

   Rendered as a single ``RUN`` **above every** ``python_packages`` group, because a pip
   install may need what apt provides. So adding one entry here invalidates every python
   layer below it — including the large, stable group an author put first precisely to
   protect it. Worth knowing before the change rather than after: on one campaign here,
   adding a single ROS package cost ~350 s of rebuilding and re-exporting a torch layer
   that was otherwise cached. Settle this list early; it is not a place to iterate.
``python_packages``
   Python packages, as **install groups**. Same vocabulary as the top-level ``plugins:``
   field — an index pin (``shapely>=2.0``), a git URL
   (``pkg @ git+https://host/repo@ref``), an uploaded workspace wheel
   (``./plugins/foo.whl``) — plus a source directory relative to this ``.vast``
   (``packages/my_pkg``), which works here because the build copies the project dir into
   the image build context.

   Each element is either a spec (a group of one) or a **list** of specs installed
   together in one pip pass, which is one image layer. If no element is a list the whole
   list is a single group — the common case, and the one where order does not matter at
   all, because pip sees every local wheel at once and resolves an inter-package
   dependency against its sibling instead of against PyPI. Nest as soon as you want to
   choose the layer boundaries: order *of* groups is install order, and is what the layer
   cache keys on. Put the large and stable first, the small and frequently-bumped last —
   a group that changes invalidates every group after it, so the ordering is the whole
   difference between a five-second rebuild and a five-minute one.

   The grouping only pays off if the cached layers are still there when the next build
   asks for them, which is what the cache *scope* protects — see
   :ref:`Caching in-cluster <build-cache-scope>`.
``ros_packages``
   ROS packages built from **source** — for the ones apt and pip cannot supply at all: a
   package with a ``source:`` entry and no ``release:`` block in ``ros/rosdistro`` has no
   Debian on any distro and no PyPI distribution (``px4_msgs`` is one).

   Each entry is a repository (``git:``) at a required, pinned ``ref:`` (a commit sha or a
   release tag — a branch is refused), with an optional ``packages:`` list to take part of a
   monorepo. Omit ``packages:`` and every package the repo contains is built.

   .. code-block:: yaml

      containers:
        scenario:
          ros_packages:
            - git: https://github.com/PX4/px4_msgs.git
              ref: 598c7aad7b2386f9406ebd2a2f841619fddc3c78

   Every entry is cloned into one workspace and built in **one** ``colcon build``, so an
   inter-repo dependency resolves against the sibling being built rather than against a Debian
   that does not exist — and colcon decides what a repo contains, plain CMake projects
   included. Declaring this key alone is enough to make RoboVAST build the image. Full story:
   :ref:`ROS packages built from source <ros-packages>`.
``command``
   What the container runs. Omitted for a sidecar RoboVAST drives itself, which then runs a
   scenario-execution server (what makes it drivable from a scenario with ``remote()``).
   Required for an ad-hoc container. **Refused on** ``scenario``, which always runs
   scenario-execution on ``scenario_file``, and on a ``simulation`` stepped inside it
   (a backend with ``mode: base``): a program a run needs is started from the scenario
   (``run_process``) or given a container of its own.
``resources``
   ``cpu`` / ``memory``, per container. See :ref:`resources <config-resources>`.
``backend``
   **``simulation`` only** — a simulator backend, which supplies the image, packages,
   environment and start command so the campaign does not restate them. See
   :doc:`simulators`.

A version-1 file spreads the same settings across four keys — ``execution.image``,
``execution.resources``, ``execution.secondary_containers`` and a top-level ``build:``
section — and the ladder's first step folds all four into ``containers``. Authoring requires
the current version, so such a file is refused there, with ``vast configuration upgrade`` and
a line naming what each of the four becomes; an archived campaign that carries them is
migrated in memory when it is read, and its file is left as its author wrote it.

The ``containers`` package keys are distinct from the top-level ``plugins:`` field:
``plugins:`` installs *variation-type* packages into the **composer** (before config
generation), while these bake code and apt into a **container** (before execution). They
share the ``python_packages`` vocabulary but scope different environments.

runs
^^^^

**Type:** Integer

**Required:** Yes (unless specified in CLI)

Number of times to execute each run configuration. Multiple runs allow for statistical analysis of results.

.. code-block:: yaml

   execution:
     runs: 20

Behaviours and logs
^^^^^^^^^^^^^^^^^^^

Neither of these is configurable.

**The behaviour tree is always logged**, as ``behaviors.jsonl`` in each run directory. A run
whose tree state was not recorded cannot be explained after the fact; the file is small —
tens to a few hundred KB, beside a rosbag measured in MB — and not recording it also costs
the *live* answer, since ``get_job_state`` reads it to say which action a wedged run is stuck
in. There is no campaign worth paying that for.

The file is the run's ``behaviors`` table, like every data file of a run — one row per behaviour
status change, plus a full snapshot of the tree at ``timestamp`` 0 so branches that never
executed are still present. Each row carries ``parent_id`` and ``child_index`` (structure),
``tip_id`` (which leaf determined an ancestor's status) and ``osc_file``/``osc_line``
(where in the scenario source the behaviour came from). The Run view's scenario-tree panel
reads this table. See the scenario-execution documentation for the file format.

**The entrypoint's infrastructure recorder is fixed at** ``/rosout`` and ``/clock``, which is
exactly what the merged :ref:`run_log <merged-run-log>` needs: ``/rosout`` for the lines,
``/clock`` for the sim↔wall mapping (each message's receive time is wall and its content is sim
— see :ref:`clock-map`). What a run records *beyond* that is
:ref:`execution.recording <recording-config>`'s to say.

This is the *infrastructure* recording, deliberately separate from the run's own bag: it starts
with the container, so it sees the stack coming up before any scenario does, and it runs on
the wall clock for the whole job. The run's bag is stamped with the simulator's clock when the
campaign says so (``execution.recording.ros2.use_sim_time``), so both of its axes are sim and it
cannot carry that relation at any price. ROS images only; ignored where ``ros2`` is not on PATH.

.. note::

   The output directory is ``logs/rosout_bag`` although it holds ``/clock`` too: it is the
   address the decoder reads the infrastructure recording from, in every campaign.

   An execution image whose ``scenario_execution`` has no ``--bt-log`` option ignores the flag
   rather than failing, so the run still succeeds — it simply produces no ``behaviors.jsonl``
   and no ``behaviors`` table.

shm_size
^^^^^^^^

**Type:** String (e.g. ``1Gi``, ``512Mi``)

**Required:** No (default: ``512Mi``)

Size of the pod's shared ``/dev/shm``. One tmpfs is mounted into **every** container of
the run, which is what lets ROS 2's default Fast DDS use its shared-memory transport across
the ``scenario`` / ``sut`` / ``simulation`` boundary. (Unix sockets do not use it — those
are a separate, disk-backed volume — so this sizes DDS traffic and any other POSIX shared
memory the run maps.)

**Most campaigns should not declare it.** RoboVAST gives every run ``512Mi`` unless the
``.vast`` says otherwise, which is what makes one file mean the same thing on every
cluster. Left to Kubernetes the default is a trap: ``/dev/shm`` is a memory-backed
``emptyDir`` with no size limit, so it is sized from the pod's memory limits — or, when no
container declares ``resources.memory``, from the whole node. A container that overruns
shared memory dies of **SIGBUS** (``exit 135``), not a clean ``OOMKilled``, so the death
arrives with no reason attached to it.

There is deliberately no way to ask for the platform's own default — it is the thing this
default exists to avoid. Declare a size only to raise or lower the reservation:

.. code-block:: yaml

   execution:
     shm_size: 2Gi        # only because this campaign measured a peak above the default

**Picking the number.** Do not guess it twice: every run records what the pool actually held,
in the ``resource_usage`` table, so a campaign that has run once says what its successor should
declare.

.. code-block:: sql

   SELECT MAX(peak) AS shm_peak, MAX(pool) AS shm_limit
   FROM (SELECT config_name, run_id,
                MAX(shm_used_bytes) AS peak, MAX(shm_total_bytes) AS pool
         FROM resource_usage GROUP BY config_name, run_id);

``/dev/shm`` is one pool per run, so its figures repeat across a tick's process rows and across
containers: a run's high-water mark is a ``MAX`` over its rows, never a sum. It is taken over
every tick of the run, bring-up included — a participant allocates its segments as it starts,
and a SIGBUS there loses the run just as completely as one mid-trial. ``shm_total_bytes`` is the
size that was in force, which is how a declaration is *checked* rather than assumed: it shows
whether the size in force reached the mount. ``NULL`` in either means unmeasured — a run whose
monitor did not sample the pool, or a runtime without ``/dev/shm`` — and is not the same answer
as "used none of it".

``get_campaign_summary`` turns the same two numbers into advice (``shm_under_reserved`` when
the peak outgrew the size in force, ``shm_over_reserved`` when the reservation is paying for
room nothing used), sized on the peak plus 25% headroom. A campaign that ran before
``shm_size`` had a default reports ``shm_not_declared`` instead, because it really was handed
whichever default its runtime applied.

.. note::

   **Shared memory is not always used, and then there is nothing to tune.** A
   single-container run, a middleware that is not DDS, and nodes co-located in one process all
   touch almost none of it — and Fast DDS falls back to UDP where shared memory is unavailable.
   A peak that fits inside Docker's own 64 MiB default is left alone, so no
   advice is offered for it. The measurement is still recorded: a peak of nearly nothing
   is a real answer about the experiment.

timeout
^^^^^^^

**Type:** Integer (seconds)

**Required:** No

Maximum wall-clock time (in seconds) allowed for a single **run**. A job is one run unless
``runs_per_job`` packs several, and a Job's deadline is this number times the runs it holds.

The declaration sets ``activeDeadlineSeconds`` on the Job spec, so Kubernetes
force-terminates the Job (marking it ``DeadlineExceeded``) when the deadline expires.

If omitted (or ``null``), a run falls back to a **backstop of 1 hour**
(``activeDeadlineSeconds = 3600`` per run) so a hung Job is always eventually killed rather than
hanging the campaign indefinitely. The backstop only enforces: ``stalled`` is judged against
a declared ``timeout`` alone, and with none it is ``null``.

A Job hard-killed on its deadline is logged with ``HARD-KILLED by activeDeadlineSeconds`` in the service log for later analysis.

.. code-block:: yaml

   execution:
     timeout: 3600   # 1 hour for the run

.. _config-runs-per-job:

runs_per_job
^^^^^^^^^^^^

**Type:** Integer

**Required:** No (default: ``1``)

How many runs one job holds. A **run** is one configuration executed at one run number (one
scenario execution); a **job** is one unit of dispatch -- one Kubernetes Job, with its own pod,
its own simulator process and its own ``/config``.

**Leave it at 1.** That is the right value for nearly every campaign: each run is a job of
its own, and a job's bring-up is a small part of a run that drives a robot stack for minutes.
The exception is narrow: a stepped in-process simulator (``mode: base``) whose runs are
cheap beside the job's bring-up -- physics trials of a few seconds, hundreds of them -- where
a job per run would spend most of the campaign scheduling pods. There, ``runs_per_job: N``
runs up to ``N`` runs one after another in one simulator process, reset between them, so the
simulator is built once per job rather than once per run.

- A job holds runs of configurations **whose pod would be the same**: the same resolved
  simulator command and environment, the same image, the same recorder settings, and no file
  staged by the configuration itself. Configurations that differ in their scenario parameters
  therefore share, and under roqsim's own adapter so do those that differ in their world or
  their world overrides: the simulator is told each run's world
  by the run's own parameter document (its ``_reset`` mapping, which scenario-execution passes
  to the simulation's ``reset()``), and rebuilds where the world changes. A group's runs are
  laid out configuration after configuration and cut into jobs of ``N``, so a job changes
  configuration -- and the simulator rebuilds -- as rarely as the cut allows: two such
  configurations at ``runs: 50`` and ``runs_per_job: 20`` dispatch five jobs, the third
  holding the last ten runs of the first configuration and the first ten of the second.
- A job whose runs differ in their world needs an image whose scenario-execution knows the
  ``_reset`` key and whose simulator takes its world from it. An older scenario-execution
  refuses such a parameter file at the document, before any run, rather than running every
  run against the first configuration's world; a job whose runs share one world carries no
  ``_reset`` and runs on either, with any adapter.
- A configuration that **stages a file of its own** -- a variation writing a per-cell file to
  ``/config/<deploy path>`` -- keeps jobs of its own, since no run may see another cell's file.
  So does one whose world differs where the simulator is not told the world per run: in the
  ROS shape, or under a campaign's own adapter.
- **Refused with any mode but** ``base`` when the configuration is validated: under ``ros2``
  the simulator is another container, started once with one world and told nothing per run, so
  it cannot be reset per run or told where each run writes; ``auto``, the default, is resolved
  inside the container, to ``ros2`` wherever ROS 2 is installed.
- **No scenario bag.** The ROS bag the entrypoint records of a run (``<run>/rosbag2``,
  :ref:`recording-config`) is recorded only by a job of one run; a job of several records none,
  and says so in its log. A world whose runs publish ROS topics worth keeping -- a simulator
  with its ROS bridge on -- leaves ``runs_per_job`` at 1.
- ``timeout`` stays the budget of one run; the Job's deadline is the budget times the runs it
  holds.
- **It needs an image that gives each run its own directory:** a scenario-execution that
  hands the simulation's ``reset()`` each scenario's ``output_dir``, and a simulation whose
  ``reset()`` takes it. A job of several runs on any other image fails at its start, saying
  so, rather than putting every run's recording into the job's directory. The check resolves
  ``simulation`` with the image's scenario-execution, as its runner does, without instantiating
  it, which takes scenario-execution 1.10.0 or later; a reference that does not resolve fails
  the job naming the reference.

Every other per-run artifact is written per run by the process that owns it -- ``test.xml``,
the behaviour log, the simulator's recording -- so results are keyed by configuration name and
run number whatever the packing, and a run's recording is its own. What a job writes once for
the pod -- its container log, its resource samples, its host record -- is shared by its runs:
the derived tables give each run its own share, from the start of its trial window up to the
start of the run after it (:ref:`results-derived-tables`), and the ``job`` table has one row
the runs point at.

**Packing changes what the runs are.** The runs of one job run one after another in one
simulator process, not as independent starts:

- A simulator that draws its seed per process draws it once per job. The job's runs report the
  same seed, a run's noise depends on its position in the job, and the same campaign with
  another ``runs_per_job`` draws other samples.
- A simulator given a fixed seed gives identical runs at ``runs_per_job: 1``, and runs that
  differ by their position in the job when packed.
- A run cannot be replayed from its seed alone; the simulator's own recording says where in its
  job it ran.

A run that crashes the job's simulator process ends the job: the runs after it in that job do
not run. A packed job that is interrupted after some of its runs landed is created again whole
when the campaign is re-entered; the runs it had produced are produced again.

**A scenario must not reset the simulation once it records.** A scenario that needs several
trials gets several runs (``runs``, and ``runs_per_job`` for a stepped one). A run whose simulator
recording was reset has no simulator tables, and the build says why
(:ref:`a reset fails the simulator tables <results-simulator-reset>`).

``validate_project``, ``preview_configurations``, ``vast config info``, ``vast config
validate``, ``vast workspace validate`` and ``vast workspace preview`` report the job count
beside the trial count (``jobs``) and, when runs are packed, one line per pod group
(``pods``): which configurations share a pod, and for one that keeps its own, why. What a
campaign dispatches as is known before it starts.

.. code-block:: yaml

   execution:
     mode: base
     runs_per_job: 50   # fifty short trials per job, one simulator build

scenario_file
^^^^^^^^^^^^^

**Type:** String (file path)

**Required:** Yes

Path to the OpenSCENARIO 2 scenario file (``.osc``), relative to the ``.vast`` configuration file. This defines the scenario to execute for all configurations.

.. code-block:: yaml

   execution:
     scenario_file: scenario.osc

simulation
^^^^^^^^^^

**Type:** String (``module:Class``, or ``path/to/file.py`` with or without ``:Class``)

**Required:** No

Simulation backend passed to scenario-execution as ``--simulation``, in either form it accepts: an
importable ``module:Class``, or a Python file in the container (``/config/<path>`` for a file
staged with ``run_files``), whose single class is taken when no ``:Class`` names one. Set it
when scenario-execution is to step the simulation itself; a simulator backend supplies its own
where it is stepped, and a scenario whose simulator runs on its own (a ROS stack with Gazebo)
omits it.

.. code-block:: yaml

   execution:
     simulation: scenario_execution_magbotsim.push_box_simulation:PushBoxSimulation

A ``simulation`` backend can also be combined with the **ROS** runner (see ``mode`` below): when
``mode: ros2`` is set, the ROS runner ticks the ``SimulationInterface`` inside its spin loop, so a
step-based simulation runs alongside the ROS behaviours that drive it (a simulation that publishes
``/clock`` becomes the time source under ``use_sim_time: true``, below).

mode
^^^^

**Type:** String (``auto`` | ``ros2`` | ``base``)

**Required:** No (default ``auto``)

Selects which scenario-execution runner runs inside the container. ``auto`` keeps the entrypoint's
detection: the ROS runner (``scenario_execution_ros``) when ``ros2`` is on ``PATH``, otherwise the
non-ROS ``scenario_execution`` CLI. ``ros2`` forces the ROS runner. Forcing ``ros2`` is needed when a
``simulation`` (SimulationInterface) must run **alongside** ROS behaviours: only the ROS runner provides
rclpy for the ROS behaviours, and it also ticks the ``SimulationInterface`` in its spin loop.
``base`` forces the non-ROS ``scenario_execution`` CLI **even when** ``ros2`` is on ``PATH`` -- use it
for pure non-ROS scenarios (e.g. :repo_link:`configs/examples/growth_sim`) so they skip the unneeded
ROS runner in an image that ships ROS.

.. code-block:: yaml

   execution:
     mode: ros2
     use_sim_time: true    # MySimulation publishes /clock on step()
     simulation: my_pkg.my_module:MySimulation

.. _scenario-clock:

use_sim_time
^^^^^^^^^^^^

**Type:** Boolean

**Required:** In the ROS shape (``mode: ros2``), unless the simulator backend answers it

Which clock a scenario's durations -- ``wait elapsed()``, ``timeout()``, a measurement window --
run on. scenario-execution keeps a second clock, host time, for its kill deadlines and for
waiting on a simulator, whatever this says.

**ROS shape** (``mode: ros2``)
   ``true`` starts the ROS runner with ``use_sim_time``, so the durations run on ``/clock``: a
   simulator paced slower or faster than real time takes the scenario with it. ``false`` runs
   them on wall time. Unset, the simulator backend answers whether its simulator publishes
   ``/clock`` (roqsim does, through its ROS 2 bridge), and a campaign with no backend, or with
   one that cannot say, is refused at validation until it states the value. Under ``true`` the
   runner waits for ``/clock`` before the scenario starts and fails the run when none comes --
   so a scenario that starts the simulator itself (a ``ros_launch`` of Gazebo, say) states
   ``false``.
**Stepped shape** (``mode: base``)
   The non-ROS runner measures the durations on the simulation's own step clock (step count
   times ``dt``) when a ``simulation`` is stepped, and on wall time otherwise. There is no ROS
   time to choose, so the key is refused here.
``mode: auto``
   Refused as well: which runner starts is only decided inside the container. The ROS runner
   runs the durations on wall time, the non-ROS one as in the stepped shape.

This is independent of :ref:`recording.ros2.use_sim_time <recording-config>`, which stamps the
run's bag.

.. code-block:: yaml

   execution:
     mode: ros2
     use_sim_time: false   # the scenario launches the simulator itself

.. _recording-config:

recording
^^^^^^^^^

**Required:** No

What every run records, per recorder. RoboVAST records the run's ROS bag itself: the entrypoint
starts ``ros2 bag record`` into ``<run>/rosbag2`` before the scenario and stops it after, so the
bag spans the whole trial and the scenario has nothing to start. An absent block records
everything; the block narrows it, and says which clock stamps the messages.

.. code-block:: yaml

   execution:
     recording:
       ros2:
         topics: all                          # or names and regexes: [/odom, /tf, '^/camera/']
         exclude: ['^/camera/.*/image_raw$']  # regexes over the topic name; an exclude wins
         exclude_types: [sensor_msgs/msg/Image]
         use_sim_time: true                   # stamp with the simulator's clock
       roqsim:                                # only with backend: roqsim
         rate_hz: 25                          # the simulator's capture rate
         tracks: all                          # or patterns over <entity>/<body-or-joint>
         exclude: []                          # patterns; an exclude wins

``ros2`` maps one-to-one onto ``ros2 bag record``: ``topics: all`` is ``-a``; a listed name goes
to ``--topics`` and an entry starting with ``^`` is a regex for ``-e``; ``exclude`` is
``--exclude-regex``, ``exclude_types`` is ``--exclude-topic-types`` and ``use_sim_time`` is
``--use-sim-time``. ``use_sim_time: true`` is what every campaign that reads its tables in sim
seconds wants (see :ref:`one clock per run <run-clock>`); the default is rosbag2's own,
``false``. It stamps the bag only; the clock a scenario's own durations run on is
:ref:`execution.use_sim_time <scenario-clock>`. Hidden topics are always admitted
(``--include-hidden-topics``): an action's ``/<name>/_action/feedback`` and ``status`` are
hidden, rosbag2 drops a hidden topic even when ``topics`` names it, and the
``action_<name>_feedback``/``_status`` tables are read from exactly those.

``topics: all`` -- the default -- leaves out what the simulator gives otherwise. Its
**on-demand streams**: what it renders only while something subscribes, such as a camera
image, a depth image and their compressed forms; a recorder of every topic is such a
subscriber, so recording them would make the simulator render each one every frame whether or
not the stack under test reads it. And, for a simulator that records what it published (roqsim),
every topic its **own recording gives**: kept as published (``stored``: ``/odom``, ``/scan``,
``/imu``) or drawn again from the recorded state (``rebuilt``). Their tables are read from that
recording under the names they have from a bag (``rosbag2_odom``), cut to the span the live bag
covers, once that bag is closed; their ``timestamp`` is the simulator's stamp on the live bag's
clock -- its wall time, mapped through the recording's clock, when the bag logs wall time --
where a bag logs the recorder's receipt. A run stopped while the simulator recorded leaves its
recording open: the tables of the topics its live bag left out to it fail, naming why.
The run's **whole bag** is written on request (:ref:`results-export`). Which streams those are
is the simulator's to say (:ref:`on_demand_streams <simulators>`), for each configuration's
world and overrides, and it is
asked when the campaign is composed, in the campaign's own image -- the one it builds, when its
simulator container adds packages; a campaign that cannot get the answer does not start. A
preview through the service builds that image first when it is not built yet, a validation
starts that build and reports the question unchecked until it is done, and composing without a
service refuses such a campaign rather than asking another image. Every
run of a configuration therefore records the same topic set, and
``<config>/_config/recording.config`` lists what was left out, how each is given
(``given_as``: ``stored``, ``rebuilt`` or ``on_demand``) and why. What the simulator publishes
and does not give otherwise stays in the bag, as does everything that exists only in ROS: the
stack's commands, plans and ``/clock``, and ``/tf`` and ``/tf_static``, which the stack's own
publishers share. A frame, a point cloud or a notebook's ``frames()`` of a topic left out answers
by saying so and naming the export that writes the run's whole bag.

A drawn stream the campaign names is recorded: listed or matched under ``topics``, or named by
a ``rosbags_*`` entry or a camera panel. A stored one a ``rosbags_*`` entry names is left out
all the same: its table is read from the recording. ``validate_project`` with its world check
names what a configuration leaves out, and each drawn stream the campaign records anyway. To
record everything, list a regex matching every topic (``topics: ['^/']``). ``exclude`` and
``exclude_types`` apply either way.

``roqsim`` is the simulator's own recording (``<run>/roqsim_bag``): the capture rate, and which
tracks it holds as patterns over ``<entity>/<body-or-joint>`` — ``robot/**`` is all of an entity,
``robot/*`` its direct children. Only the keys set are passed on, so the simulator's defaults
stay the simulator's. The world's entity roster is not checked here; roqsim refuses a pattern
naming nothing at run start.

Validation refuses what would otherwise fail after the compute is spent: ``roqsim`` knobs on a
campaign whose simulator is not roqsim, a topic a ``rosbags_*`` entry or a camera panel names that
``topics`` does not capture, and a scenario that calls ``bag_record(...)`` — RoboVAST records
``<run>/rosbag2`` and a second recorder would write the same directory.

run_as_user
^^^^^^^^^^^

**Type:** Integer

**Required:** No

The user ID (UID) to run the container as; ``1000`` if not specified. If your container requires running as root, set this to ``0``.

.. code-block:: yaml

   execution:
     run_as_user: 1000

pre_command
^^^^^^^^^^^

**Type:** String (path to executable script)

**Required:** No

Path to an executable script that will be sourced before each run. The file is executed using ``source <pre_command>``, allowing environment variables to be set and made available to the scenario execution.

**Important constraints:**

- Must be a path to an existing executable file
- No command line parameters are allowed
- The file is sourced (not executed in a sub-shell), so environment variable changes persist

.. code-block:: yaml

   execution:
     pre_command: /config/files/pre_command.sh
     run_files:
     - "**/files/*.sh"

**Command execution context:**

- Runs before the scenario execution via ``source <pre_command>``
- Can modify the container environment
- Environment variables set by the script are available to the scenario
- If the script fails (exits with non-zero), the run fails

.. note::

   Custom scripts can be included in the container using ``run_files`` (see below) to make them available at the specified path.

post_command
^^^^^^^^^^^^

**Type:** String (path to executable)

**Required:** No

Path to an executable file that should be executed after the scenario completes. This is passed to the scenario execution as the ``--post-run`` parameter.

**Important constraints:**

- Must be a path to an existing executable file
- No command line parameters are allowed
- No shell commands or piping allowed
- The file must have executable permissions

.. code-block:: yaml

   execution:
     post_command: /config/files/post_command.sh
     run_files:
     - "**/files/*.sh"

The post command script is executed by the scenario execution framework after the scenario finishes, allowing for cleanup or post-processing tasks.

.. note::

   Custom scripts can be included in the container using ``run_files`` (see below) to make them available at the specified path.

run_files
^^^^^^^^^

**Type:** List of strings (glob patterns)

**Required:** No

List of glob patterns specifying which files from the scenario directory should be copied into the run container. This is useful for including run-specific files like scripts, models, or configuration files.

.. code-block:: yaml

   execution:
     run_files:
     - "**/files/*.py"
     - "**/models/*.sdf"
     - "**/maps/*"

.. note::

   Patterns are matched against the path *relative to the ``.vast``*, and ``*`` crosses
   ``/`` — so ``"files/*"`` also picks up ``files/scene/scene.json`` and
   ``files/__pycache__/*.pyc``. Since run files are content-hashed into the configuration
   identity, a stray ``.pyc`` changes that identity; prefer per-extension patterns over a
   blanket directory glob.

.. _execution-generate:

generate
^^^^^^^^

**Type:** List of generator entries

**Required:** No

Campaign inputs that are **derived** rather than authored — a navigation map compiled from
a floorplan, a browser scene descriptor compiled from a simulation world, a mesh converted
from CAD. Building those with a side script the user must remember to re-run is the failure
this replaces: the campaign starts happily against a **stale or absent** artifact, passes,
and only the results look wrong.

Each entry is ``- <generator>: {out: <dir>, ...}`` — the same single-key shorthand
:ref:`postprocessing <configuration>` uses. ``out`` is a directory relative to the ``.vast``:

.. code-block:: yaml

   execution:
     generate:
     - shell:
         out: files/scene
         inputs: ["../worlds/depot.yaml"]
         command: >-
           roqsim export gltf --world {inputs[0]} --out {out}/scene.glb
           --manifest {out}/.generated.json

Generation runs **once per campaign preparation, before ``run_files`` are collected**, and
the produced files are appended to ``run_files``. So a generated file behaves exactly like a
hand-written one: it is frozen into ``<campaign>/_config/``, bind-mounted into the run at
``/config/<path>``, and **content-hashed into the configuration identity** — a campaign run
against a changed world therefore gets a different identifier instead of silently reusing
the old one. Nothing needs listing twice; do *not* also add a ``run_files`` pattern for the
generated directory.

**Staleness.** A generator is skipped when nothing it read has changed. What it read is
reported by the generator itself, in a ``.generated.json`` manifest
(``{"inputs": ["<path>", ...]}``) written into its output directory — which is why the
example passes ``--manifest``. This matters more than it looks: the true dependency set of a
compiled world includes the worlds it inherits from and their meshes, and a hand-written
list goes stale the first time someone replaces one. Where a tool cannot report its inputs,
``shell`` falls back to the declared ``inputs``, and a generator that reports nothing at all
simply re-runs every time — staleness always fails towards doing the work.

**Auxiliary containers.** A generator whose tool is not installed alongside RoboVAST can run
in a container instead, so the *service's* environment stops mattering. With ``shell``, add
``image``; inputs are copied into the container's workspace and results copied back, so
``{out}`` and ``{inputs[i]}`` are valid paths inside it:

.. code-block:: yaml

     - shell:
         out: files/maps
         image: ghcr.io/secorolab/scenery_builder
         inputs: ["floorplans/rooms.fpm"]
         command: floorplan --input {inputs[0]} --output {out}

In a campaign this is a container in the campaign's auxiliary pod; ``vast configuration
generate`` on a development machine runs it as an ephemeral ``docker run``. The image's digest is
part of the staleness check, so a generator re-runs when its image is pushed anew.

.. note::

   ``command`` is expanded with Python's ``str.format``, so ``{out}`` and ``{inputs[i]}``
   are substituted and a **literal** brace must be doubled (``{{`` / ``}}``) — relevant when
   the command passes JSON or a shell parameter expansion.

   A bare command name is looked up **beside the interpreter composing the campaign
   first**, then on ``PATH``. So a tool installed into the same environment as RoboVAST is
   found with no ``PATH`` setup, and one that is missing is reported with both locations
   named rather than as a bare "no such file". Give an absolute path to bypass the search.

**Failures are loud, always.** An unknown generator, a missing declared input, a command
that exits non-zero, or one that reports success but writes nothing — each stops the
campaign with an error naming the entry, before any compute is spent. On failure the
previous contents of ``out`` are left untouched rather than half-overwritten, and
``vast config validate`` reports all of it without starting a run.

.. warning::

   **Inputs outside the project directory work in place, but not from a workspace.** Only
   the project directory is copied into a service workspace, so a generator reading a
   sibling checkout (``../other_repo/world.yaml``) composes fine when the campaign is run
   from the tree and fails when the same ``.vast`` is started from a workspace — which is
   how the service runs it. Validation emits a warning naming the path. Keep generator
   inputs under the ``.vast``'s own directory unless the campaign is only ever run in place.

``shell`` is built in. Other generators come from installed packages (the
``robovast.input_generators`` entry-point group) or from a ``./path.py:Class`` file
reference next to the ``.vast`` — see :ref:`extending-input-generation` for writing one.

env
^^^

**Type:** List of dictionaries

**Required:** No

Additional environment variables to set in the run container. Each list item should be a single key-value pair.

.. code-block:: yaml

   execution:
     env:
     - RMW_IMPLEMENTATION: rmw_cyclonedds_cpp
     - CUSTOM_VAR: custom_value
     - ENABLE_X11: "false"

**Names RoboVAST sets itself are refused.** The run's own protocol travels in the
environment — what identifies the campaign (``CAMPAIGN_ID``), where results are written
(``OUTPUT_DIR``, ``SCENARIO_OUTPUT_DIR``, ``RUN_OUTPUT_DIR``), what the runner executes and
with which parameters (``SCENARIO_FILE``, ``SCENARIO_PARAMETER_FILE``,
``SCENARIO_EXECUTION_PARAMETERS``), how the pod reaches the service's data plane
(``ROBOVAST_DATA_URL``, ``ROBOVAST_TOKEN``, ``ROBOVAST_CAMPAIGN_ID``), and more —
``RESERVED_ENV_NAMES`` in :mod:`robovast.common.config` is the list. Setting one of these
is refused when the campaign is validated, naming it.

The refusal is at validation and not left to the backend on purpose. Whether a campaign's
value would actually displace RoboVAST's depends on emission order and on the backend's
duplicate-key semantics, so "it happens not to win today" is not something to build on —
and the failure it would cause is the quiet kind. Repointing ``SCENARIO_PARAMETER_FILE``
gives a run that succeeds, reads parameters belonging to nothing, and reports its results
under the configuration's name regardless.

Display and GPU hints — ``DISPLAY``, ``LIBGL_ALWAYS_SOFTWARE``, ``NVIDIA_*`` — are
deliberately *not* reserved. They steer how a container renders rather than whether its
results mean what they say, and a campaign running headless has a real reason to set them.

.. _config-resources:

resources
^^^^^^^^^

**Type:** Dictionary, inside a :ref:`container block <config-containers>`

**Required:** No

CPU and memory limits, declared **per container**, which Kubernetes enforces. The
scenario container's values are also exposed as ``AVAILABLE_CPUS`` and ``AVAILABLE_MEM``
inside it.

.. code-block:: yaml

   execution:
     containers:
       scenario:
         image: ghcr.io/cps-test-lab/robovast:latest
         resources: {cpu: 2}
       sut:
         image: ghcr.io/cps-test-lab/robovast:latest
         resources: {cpu: 3, memory: 4Gi}
       simulation:
         image: ghcr.io/cps-test-lab/roqsim-ros:jazzy
         command: [roqsim, sim, worlds/depot.yaml, --ros, --headless]
         resources: {cpu: 5, memory: 8Gi, gpu: 1}

**Available fields:**

- ``cpu`` (Optional): Number of CPU cores — whole (``4``), fractional (``0.5``) or in the
  millicore spelling Kubernetes uses (``"500m"``) — or a per-cluster list. This is the
  **reservation**: what the cluster packs by, and so what decides how many trials run at once.
  With no ``cpu_limit`` beside it, it is the ceiling as well
- ``memory`` (Optional): Memory reservation (e.g. ``8Gi``, ``4096Mi``), or a per-cluster list —
  and, with no ``memory_limit``, the ceiling too
- ``cpu_limit`` / ``memory_limit`` (Optional): the **ceiling**, when it should differ from the
  reservation. Omitted — the default — the limit equals the request. See *Splitting the
  reservation from the ceiling* below
- ``gpu`` (Optional): Number of GPUs. Omitted, the container gets none, whatever the
  cluster advertises; declare ``gpu: 1`` on the container that renders (a camera or image
  sensor in the world). Setting it enables the NVIDIA runtime; the GPU must also be
  schedulable, which ``vast cluster setup``
  arranges — see :ref:`cluster-gpu`, which also covers why the replica count caps
  concurrency without partitioning VRAM, and the comparability caveat for a campaign whose
  cells ran at different GPU concurrency.

Fractional cores are worth the trouble on the cluster, where a campaign's throughput is
``quota // pod_request``: rounding a sidecar that measures 0.3 cores up to a whole one is
paid on **every job of the sweep**. The Campaigns page's **Details** panel measures what each
container actually used and suggests the number to type here (see :doc:`web_ui`). A
millicore declaration goes into the Job as written.

.. _config-sizing:

**Not declaring it at all** — ``execution.sizing: calibrated`` measures each container on
each node instead, from one probe run there before the campaign places work on it.

**You usually do not write the key.** Left out, the mode is read from the file itself: a
campaign that declares ``resources`` has already answered the question and is ``fixed``; one
that declares none is asking to be measured and is ``calibrated``. So a new ``.vast`` gets
measured sizing by saying nothing, and one that already carries numbers keeps meaning what it
meant. Write the key to be explicit, or to have the mismatch refused rather than inferred.

.. code-block:: yaml

   execution:
     sizing: calibrated          # inferred from the file when absent
     containers:
       sut: {image: nav2:latest}          # no `resources:` -- measured per node
       simulation: {image: sim:latest}

**The reason is portability, not density.** A core count is a fact about the machine it was
measured on, so a ``.vast`` naming one asserts something it cannot know about the cluster it
lands on. Under ``calibrated`` the file says what to run and the cluster says how much of
itself that takes.

**Declaring** ``resources`` **under** ``calibrated`` **states where measuring starts.**
``resources`` has one meaning in either mode: the container's declared ceiling, the most it
may have. Under ``fixed`` that is also what it gets, because nothing measures it down; under
``calibrated`` it is what the probe and every not-yet-measured node run at, and the bound a
measured figure may not exceed. ``resources.gpu`` is never measured: a device count is a
count, not a rate.

**Before a node has been measured** — the probe itself, and every job on a node whose probe
has not reported — a container that declares nothing asks for the deployment's bootstrap for
its role (``ROBOVAST_BOOTSTRAP_CPU`` / ``_MEMORY``, see :doc:`cluster_execution`). Resolved
per *field*, so a ``.vast`` stating only ``cpu`` keeps the deployment's ``memory``.

**What it measures.** CPU and memory, both from the same probe. CPU is read at a percentile
that depends on the container's role; memory is read at the **maximum** for every role,
because exceeding a CPU reservation slows a container while exceeding a memory one kills it.
The probe is a run in the job shape, and is treated as one all the way: while somebody is
watching the campaign, the service asks the probe's simulator for its health exactly as it asks
a run's (:doc:`mcp`, "How it is asked"). That read is a process started inside the simulator's
container and charged to its memory, so it is part of what the simulator's limit must clear,
and a probe spared it would be sized without it.

**How the measurement becomes an allocation** is a per-container ``calibration`` block, every
field optional and defaulted from the role and the deployment:

.. code-block:: yaml

   execution:
     sizing: calibrated
     containers:
       sut:
         image: nav2:latest
         calibration:
           size_on: 100        # percentile; 100 is the sample's max. Default: 100 for sut,
                               # 95 for every other role.
           limit: request      # limit == request, so it never throttles. Default: `request`
                               # for sut, `declared` elsewhere -- keep the ceiling, allow a burst.
           headroom:
             cpu: 1.4          # margin above the measurement; per resource
             memory: 1.5
           min:
             cpu: 1            # the LEAST it may be sized to, whatever was measured
             memory: 2Gi       # never above `resources`, which stays the ceiling

``size_on`` is worth knowing about for one reason beyond tuning: *which* statistic the system
under test is sized on is a decision this substrate asserts rather than a measured fact, and
setting it is how a campaign tests that decision. Doing so costs comparability — a system
under test read below its maximum **will** be throttled mid-plan, which
``run_validity_view.quota_bound`` flags, and its runs cannot be compared with a campaign sized
any other way. That is the point when it is the experiment, and a mistake when it is not.

**Neither resource is ever sized below a floor.** CPU keeps a quarter core, memory keeps 512M.
They are what let a ``.vast`` say nothing about sizing and still get an allocation its containers
can live in: a probe reports a number, not whether its run got far enough for that number to mean
anything, and one that stopped during bring-up measures a fraction of what every later run needs.
Each floor is what a container that has actually started a stack uses, rather than a description
of any particular one — what a *given* container needs is what ``resources`` and ``min`` say.

``min`` raises a floor for a container you know needs more, and answers what ``headroom``
cannot: a multiplier scales a measurement that is wrong, a floor bounds it. ``cpu`` is in cores
and ``memory`` a Kubernetes quantity, as in ``resources``. Neither ever lifts a container above
``resources`` — a floor stated above that ceiling is refused, because no allocation satisfies
both.

The block is read only under ``calibrated``; declaring one under ``fixed`` is refused rather
than ignored, since nothing there would read it.

**Where calibration cannot run, the bootstrap stands — and is checked.** A campaign with no
more jobs than the cluster has nodes, or a cluster that can grow, never probes: no node would
run a second job at the better size, so the probe would cost more than it saves. Those runs
use the bootstrap, and if one is OOM-killed or throttled hard against it the **campaign
stops with an error naming the container**. That is deliberately unlike a declared or
measured allocation, where such a run is recorded and kept: nobody chose the bootstrap for
this workload, so a run that dies against it says the default does not fit rather than
anything about the stack — and every remaining run would carry the same fault.

**A node that cannot be measured stops the campaign.** Its jobs would run at the starting
allocation while every measured node's ran at a measured figure, so the campaign would
silently mix two sizings — the inconsistency calibration exists to remove, arriving through
the act of failing to measure. The error names the node, why its probe was refused, and which
of the ``.vast`` or the deployment default to change.

.. _config-request-limit-split:

**Splitting the reservation from the ceiling** — and this is a decision about a container's
**role**, not a tuning knob.

The reservation is what the scheduler packs by, so lowering it is what buys concurrency. The
limit only decides when the kernel starts throttling. Which means:

- The **system under test** should keep them equal, sized so it does not throttle. The
  property that protects the result is that its ceiling is never *binding*: an allocation the
  container never reaches cannot have shaped what the stack did, and equality is the
  conservative way to reach that while nothing measures what it actually got. It is worth
  over-reserving for. ``run_validity_view`` says per run whether it held — ``quota_bound``
  for this ceiling, ``contended`` for other work taking cores it had not reserved.
- The **simulator and scenario** are not under test and **may** split, once it has been
  validated at the concurrency the campaign will actually run at — see the two costs below, both
  of which scale with concurrency rather than showing up in a single run. A simulator can
  sustain a fraction of a core and peak at several where the world's geometry compiles — a ratio
  of an order of magnitude, so there is no honest single number. Reserving the peak costs more
  than leaving the simulator un-tuned; capping at the sustained figure clips a burst that changes
  nothing the robot experiences. What makes the soft limit safe is already recorded: realtime
  pacing normalises what the simulated world looks like, and ``runs.clock_map_*`` says per run
  whether the simulator kept pace.

.. code-block:: yaml

   execution:
     containers:
       simulation:                                   # not under test: split
         resources: {cpu: 0.5, cpu_limit: 6, memory: 2944Mi}
       sut:                                          # under test: do not split
         resources: {cpu: 3, memory: 640Mi}

The size of the win depends on the world: the same simulator peaks far higher in
``basic_nav``'s depot than in ``nav_search``'s empty room, so the two examples reserve
different figures and gain differently from the split.

**What a split costs, and why it is a mode rather than a default.** Two things follow from
splitting *any* container, and neither is visible in one run:

- **The pod stops being** ``Guaranteed``. Kubernetes assigns that class only when request
  equals limit for **every** container of the pod, so splitting the simulator downgrades the
  whole pod to ``Burstable`` even though the system under test kept its equality. On a node
  running the **static** CPU manager that is what makes the SUT ineligible for exclusive
  cores, and it weakens the Memory Manager's guarantees too. It costs nothing where
  ``cpuManagerPolicy`` is ``none`` — no container is eligible for exclusive cores there
  whatever its class — which is why the effect is latent rather than absent. The policy of
  each node is read when a campaign starts and recorded in its ``execution.yaml`` under
  ``cluster_info.cpu_manager_policies`` (``execution_json`` in the campaign data).
- **Bursts correlate.** Forty simulators reserving 0.5 and permitted 6 are placed against 20
  cores while able to demand 240, and they burst *together* — world compile happens at
  startup, and a batch starts at once. Whether a given run gets its burst then depends on its
  neighbours, which is the hidden variable comparability is trying to remove. Admission packs
  by the request, exactly as Kubernetes does, so it does not prevent this.

So: equality is the reproducible default, and a split is **controlled overcommit** — right for
an exploratory sweep, and something to validate before trusting a comparison drawn across a
campaign that used it. The counters say per run whether it bit (``quota_bound``, ``contended``,
``clock_map_*``); they cannot make two runs' conditions equal after the fact.

**The system under test's ceiling is set from a pilot**, which is the assumption to keep in
view. Clipping is not proportional — a fraction of a percent of ticks above the limit can cost a
large share of the runs, because clipped work queues rather than vanishing. A campaign that
searches toward harder configurations can therefore exceed the peak a pilot measured, and the
cells that do so are the interesting ones. ``quota_bound`` is what says it happened; do not read
the headroom as a guarantee.

**These figures are declarations, not a permanent shape.** Per-node sizing measures each
container on the machine it is about to run on and lowers the reservation to what it needs
there; it never raises a ceiling a campaign set. The direction of travel is for a campaign not
to state these numbers at all — so read a figure here as this deployment's current measurement
of one world on one cluster, not as a property of the workload worth copying into a new
campaign. Measure your own: ``get_campaign_summary`` reports what each container actually used
and suggests the number to type.

**Memory is deliberately not split** in the shipped examples. Exceeding a CPU limit costs
speed; exceeding a memory limit is an OOM kill, so a request below the limit trades a run for
density on a node where several containers peak together.

**Per-cluster resource values** are supported when multiple clusters need different
allocations. See :ref:`cluster-execution` for the full syntax.

.. code-block:: yaml

   execution:
     containers:
       scenario:
         resources:
           cpu:
             - cloud.example: 4   # 4 CPUs where the service's context is cloud.example
             - minikube: 8        # 8 CPUs on the one-node deployment

.. note::

   Every container other than ``scenario`` runs alongside it in the same pod, sharing its
   network and IPC namespaces — so they reach each
   other over localhost, and over ``/ipc``. One that declares no ``command`` runs
   ``secondary_entrypoint.sh``, i.e. a ``scenario_execution_server`` the scenario drives
   with ``remote("ipc:///ipc/<name>")``; one that declares a command runs that instead.

kubernetes
^^^^^^^^^^

**Type:** Dictionary

**Required:** No

Settings that name things about the cluster a campaign runs on.

kubernetes.jobs.node
""""""""""""""""""""

**Type:** String (a node alias)

**Required:** No

Confines every job of this campaign to the one node the operator registered under this alias:

.. code-block:: yaml

   execution:
     kubernetes:
       jobs:
         node: bench-a

The operator registers the alias on the cluster — in ``ROBOVAST_JOB_NODE_ALIASES`` in the
``.env`` that ``vast cluster setup`` and ``vast service upgrade`` read — and the campaign names
only the alias, so a ``.vast`` never carries a machine's name and runs on any cluster that
registers the same alias. See :ref:`cluster-node-alias`.

**It narrows, never widens.** The alias is ANDed onto the cluster's job pool
(``ROBOVAST_JOB_NODE_LABELS``, :ref:`cluster-node-labels`): registering an alias
for a node outside the pool is refused, and the pool is checked again when a campaign starts.
Admission counts capacity on that node only.

**An unresolvable alias refuses the campaign** when it starts, before any job exists — an alias
nobody registered, or one whose node has left the pool. A campaign never falls back to the
whole pool, because its results would then describe machines it did not ask for.

**It is per campaign**, like the rest of ``execution``. A sweep across CPU levels on one node is
one campaign per level, each extending a shared base (``extends:``) and naming the same alias.

**It does not isolate a job from its neighbours.** A pinned job shares the node with whatever
else runs there, and a CPU request is a share of the node rather than a reservation of cores.
``run_validity_view.contended`` says per run whether contention affected it.

The alias must be lowercase letters, digits, ``-`` and ``_``, start and end with a letter or
digit, and be at most 63 characters (it is matched as a Kubernetes label value). A label
selector (``KEY=VALUE``), a label key (``prefix/name``) or a node name (anything with a dot
or an uppercase letter) is refused with a message naming the fix.

Node pools are not campaign settings
""""""""""""""""""""""""""""""""""""

``execution.kubernetes.jobs.node_labels`` and ``execution.kubernetes.control`` are refused.
Which nodes jobs and RoboVAST's own pods may use is decided for the whole cluster:

- ``jobs.node_labels`` → ``ROBOVAST_JOB_NODE_LABELS`` in the operator's ``.env`` for the
  pool, and ``execution.kubernetes.jobs.node`` to confine one campaign to a node inside it.
- ``control.node_labels`` → ``vast cluster setup <config> --control-node-label KEY=VALUE``.

An archived campaign carrying either key still reads, retriggers and seeds a workspace: the
keys never affected its run, so they are dropped from the copy with a log line.


Search Section
--------------

**Type:** Mapping

**Required:** No

A ``search:`` block makes the campaign an iterative search instead of a batch, and is mutually
exclusive with ``configuration:``. Everything it holds is described in :doc:`search`; this is
the list of its keys.

``strategy``, ``strategy_parameters``
   How the next cells are chosen. Required without ``stages``.
``search_space``
   Every dimension of the search: ``{type: float|int|choice|bool, ...}``. With ``stages``, a
   dimension may carry ``initial``, the value it stands at before a stage searches it: a value
   of its type, which may lie outside its domain. ``initial`` is refused where nothing reads it.
``variations``, ``parameters``
   The variation template; a ``$name`` marker is the dimension's value in each run.
``postprocessing``, ``extract``, ``objectives``
   How a cell is measured and what is optimized.
``per_batch``, ``repetitions``, ``seed``
   Cells per batch, runs per cell, the seed every strategy is built with.
``budget``, ``stopping``
   When the search ends. Required unless the strategy ends by itself (``grid``).
``stages``
   The search as a line of stages, run in the file's order, each naming the dimensions it
   searches (``over``), its ``strategy`` and how it ends, and optionally its own
   ``objectives``, ``per_batch`` and ``repetitions``, the region it searches (``within``), the
   one cell it selects (``answer``) and the region it leaves (``region``). With ``stages``,
   ``strategy``, ``strategy_parameters``, ``budget`` and ``stopping`` belong to the stages and
   are refused here.

Results Processing Section
--------------------------

The ``results_processing`` section says how a campaign's records become tables, what runs when
its runs end, and how its results are published. How tables are built, cached and queried is
described in :ref:`results-processing`; this section is the reference for the keys.

postprocessing
^^^^^^^^^^^^^^

**Type:** List of strings or dictionaries

**Required:** No

Each entry is a name, or a one-key mapping from the name to its parameters. Two kinds of entry
share the list, and they do different things:

* **Decoder entries** — the ``rosbags_*`` names and ``rosbags_process``. They run nothing: they
  configure how the campaign's recordings become tables, refining the defaults for the topics
  they name. They are written to the campaign's ``_execution/tables.yaml`` when it launches and
  whenever its postprocessing runs, and every table is built from them the first time something
  names it (see :ref:`results-decoder-config`).
* **Steps** — every other entry. A step is a plugin, named by its entry point in
  ``robovast.postprocessing_commands`` or by ``./path.py:Class`` beside the ``.vast``, that runs
  in order when the campaign's runs end (and on every re-run of its postprocessing). A file a step
  writes into a run directory is a table like any other.

A campaign that declares nothing still gets every table its records can give: the derived tables
(``run_log``, ``scenario_timestamps``, ``resource_usage``, ``system_usage``, ``run_clock``) for
every run, and a table per recorded topic.

.. code-block:: yaml

   results_processing:
     postprocessing:
       - rosbags_tf_to_csv:                 # decoder: which frames `poses` must have
           frames: all
           require: [base_link, turtlebot4_base_link_gt]
       - rosbags_action_to_csv:             # decoder: an action's feedback and status
           action: navigate_to_pose
       - rosbags_to_webm:                   # decoder: a camera, encoded for the run view
           topic: /camera/image_raw/compressed
       - command:                           # step: a script of your own
           script: tools/custom_script.sh
           args: [--arg, value]

**Decoder entries.** Each also takes ``bag_dir``, the recording it applies to (below the run for
the run's own, ``logs/rosout_bag`` for the job's infrastructure recording):

- ``rosbags_tf_to_csv``: the ``poses`` table — TF resolved against ``map``, one row per frame
  per sample, at the sample's own stamp: one that cannot be placed when it arrives waits for the
  transforms that bracket it, so the rows do not depend on how publishers were interleaved. ``frames`` is a list of child frame names, or ``all`` for every child frame that
  resolves against ``map`` (default ``[base_link]``; with no entry at all, every frame is
  resolved). ``all`` is for the web :ref:`Run view <run-view>`'s 3D panel, which animates one
  scene body per frame: a world with people or movable props has a frame per skeleton bone and
  per prop, and listing them is per-world busywork that adding a prop silently invalidates.
  ``require`` (list) names the frames that **must** be present — a required frame yielding
  nothing fails the table for that run, naming the transforms the recording does hold, which is
  how a ground-truth frame missing from one simulator's bags gets caught instead of silently
  analyzed as absent. An explicit ``frames`` list requires itself, so ``frames: all`` is normally
  paired with ``require``. ``csv_filename`` renames the table. A frame latched once on
  ``/tf_static`` before the dynamic chain to ``map`` exists is resolved when it arrives and never
  again, exactly as a ``tf2`` lookup at that moment would be.
- ``rosbags_nav2bt_to_csv``: the ``nav2_behavior_tree`` table from nav2's ``/behavior_tree_log``
  (``nav2_msgs/msg/BehaviorTreeLog``) — one row per status transition (``timestamp, node_name,
  uid, previous_status, current_status, event_timestamp``). ``uid`` is nav2's per-node id, the
  only column separating two nodes that share a ``node_name`` (an unnamed ``RecoveryNode``
  appears once per instance in a default tree). ``timestamp`` is the bag receive time, the same
  clock as every other table (see :ref:`one clock per run <run-clock>`); nav2 stamps its own
  events from a wall clock even under ``use_sim_time``, so that stamp is kept as
  ``event_timestamp``. The log has no tree topology; the ``nav2_bt_tree`` step (below)
  reconstructs the tree. No parameters. Requires ``/behavior_tree_log`` in the run's bag, which
  it is unless :ref:`execution.recording <recording-config>` leaves it out; a recording that
  carries it gets this table without the entry.
- ``rosbags_to_csv``: a ``rosbag2_<topic>`` table for each of the listed ``topics`` (``/cmd_vel``
  → ``rosbag2_cmd_vel``), one row per message with one column per scalar field, flattened, and
  ``timestamp`` the receive time in nanoseconds. Every recorded topic that is not bulk data
  (an image, a point cloud) gets such a table by default; the entry names the ones a query
  depends on. A vendor's message (a robot stack's ``wheel_vels`` or ``hazard_detection``) needs
  no decoder of its own and no installed package: its definition travels in the recording and in
  the bag's ``message_definitions.json``. A topic whose type none of those define is reported in
  the run's ``_recording`` table with that reason rather than skipped silently. The columns
  follow the **message definition**, never what a run recorded (:ref:`data-contract`): a field
  **declared** as an array — a ``LaserScan``'s ``ranges``, a covariance — is one ``LIST`` column
  holding the whole array, a sequence of **sub-messages** (a ``Path``'s poses) is one ``LIST``
  column per leaf field with the lists of a row aligned by index
  (``poses.pose.position.x``, ``poses.pose.position.y``, …), and a byte array is a ``BLOB``. A
  list reads as one array per cell in pandas and as a list in SQL::

      SELECT timestamp, list_min(list_filter(ranges, r -> r > 0)) AS clearance FROM rosbag2_scan;
      SELECT timestamp, unnest("poses.pose.position.x") AS x, unnest("poses.pose.position.y") AS y
      FROM rosbag2_plan WHERE config_name = 'goal-1' AND run_id = 0;   -- one row per waypoint

  Ordinary query results carry the first elements of a long list and say how many there were;
  ``robovast-data`` and the ``query.csv`` export return it whole. A non-finite float, which is
  how a laser spells "no return", is stored as that number (:ref:`non-finite-values`), in a
  scalar column and inside a list alike. For occupancy grids use ``rosbags_costmap_to_csv``.
- ``rosbags_costmap_to_csv``: the ``costmaps`` table from ``nav_msgs/msg/OccupancyGrid`` topics
  (nav2 costmaps, the static map), stored compactly and losslessly for the web
  :ref:`Run view <run-view>`: one row per message with its ``topic``, the geometry (resolution,
  width, height, origin) and the int8 cells zlib-compressed and base64-encoded. The map's extent
  in meters is ``width×resolution`` by ``height×resolution``. ``topics`` lists the grids; every
  ``OccupancyGrid`` topic is tabulated this way by default.
- ``rosbags_to_webm``: the ``videos`` table — a ``sensor_msgs/msg/CompressedImage`` topic encoded
  to a WebM (VP9) file in the run directory, registered so the :ref:`camera panel <camera-panel>`
  and ``get_camera_frame`` can place it on the run's timeline (:ref:`videos-table`). Optional
  ``topic`` (default ``/camera/image_raw/compressed``) and ``fps`` (default ``30``, used only when
  the frames span no time). The rate is otherwise derived from the frames' own stamps as
  ``(n-1)/duration``, so the first and last frames land exactly on their recorded moments and only
  mid-run jitter drifts. One entry per camera. Encoding needs ``ffmpeg`` where the table is built.
- ``rosbags_action_to_csv``: ``action_<action>_feedback`` and ``action_<action>_status`` from
  ``/<action>/_action/feedback`` and ``/<action>/_action/status``, nested data flattened to
  columns. Required ``action`` (e.g. ``navigate_to_pose``); optional ``filename_prefix``
  (default ``action_<action>``) renames both tables. Every recorded action gets these tables by
  default.
- ``rosbags_rosout_to_csv``: the ``rosout`` table from the infrastructure recording's
  ``/rosout``. Optional ``min_level`` (``DEBUG``, ``INFO``, ``WARN``, ``ERROR``, ``FATAL``;
  default ``DEBUG``) keeps only lines at or above it. ``run_log`` holds every line whatever this
  says.
- ``rosbags_clock_to_csv``: the ``clock_map`` table from the infrastructure recording's
  ``/clock`` (:ref:`clock-map`). Optional ``tolerance_s`` (default ``0.005``): how far the
  decimated map may mispredict sim time.
- ``rosbags_process``: the same handlers written per recording, by handler ``type``
  (``tf_to_csv``, ``to_csv``, ``nav2_bt_to_csv``, ``action_to_csv``, ``costmap_to_csv``,
  ``to_webm``, ``rosout_to_csv``, ``clock_to_csv``) — ``groups: [{bag_dir, plugins}]``, or
  ``plugins`` with an optional ``bag_dir`` for one recording:

  .. code-block:: yaml

     postprocessing:
       - rosbags_process:
           plugins:
             - type: tf_to_csv
               frames: [base_link]
             - type: to_csv
               topics: [/cmd_vel, /odom]

  Every decoder entry of the list, and of ``search.postprocessing``, is combined into one
  configuration, recording by recording.

**Steps:**

- ``command``: run a script. Required ``script`` (a path relative to the ``.vast``, copied into
  the campaign's ``_config/`` so a re-run finds it); optional ``args`` (list).
- ``nav2_bt_tree`` (requires the ``robovast_nav`` package): reconstruct nav2's behavior tree by
  parsing the BT XML nav2 ran and joining it with the ``nav2_behavior_tree`` table, handing over
  the ``nav2_behaviors`` rows — each run's ``nav2_behaviors.csv`` when the campaign ends, the
  search's trace during a search — in the same schema as the ``behaviors`` table, so the Run
  view's tree panel renders it. Required ``bt_xml`` (path, relative to the config dir, to the BT
  XML — must match ``bt_navigator``'s ``default_nav_to_pose_bt_xml``).

A step listed in ``search.postprocessing`` must hand its rows over (it names the tables it
produces and returns their rows, :ref:`extending-postprocessing`); ``vast config validate``
refuses one that does not, naming it, and names a parameter a step that hands rows over does
not take -- ``nav2_bt_tree`` takes ``bt_xml`` and nothing else.

To list the installed steps and their parameters:

.. code-block:: bash

   vast results postprocess-commands

See :ref:`extending-postprocessing` for how to add custom postprocessing steps.

.. _videos-table:

Recording a camera, and watching it back
""""""""""""""""""""""""""""""""""""""""

Putting a camera in a run view takes three things, and they live in three different parts of a
campaign — so here they are together. A reader who finds only one of them gets an empty panel:

.. code-block:: yaml

   # 1. the run's bag holds the image topic: it does unless `execution.recording`
   #    narrows `topics` -- then the topic has to be in it (validation checks)

   # 2. the decoder encodes the recorded frames into a video, and registers it
   results_processing:
     postprocessing:
     - rosbags_to_webm:
         topic: /static_camera/image/compressed

   # 3. the run view plays it. A bare `- camera:` is enough when the run has one video.
   visualization:
     results:
       run_view:
         panels:
         - camera:
             title: Monitor camera
             position: {anchor: center, width: 560, height: 560}

Validation catches the common half-step: a ``camera`` panel with no ``rosbags_to_webm`` entry
(and no ``source.path`` of its own) is refused before the campaign runs, rather than showing an
empty panel after the compute is spent.

**The** ``videos`` **table** is what joins steps 2 and 3: one row per encoded camera, built with
the campaign's other tables and at campaign end when an entry declares it. The WebM files land
in the run directory, beside the recording:

.. list-table::
   :header-rows: 1
   :widths: 12 88

   * - Column
     - Meaning
   * - ``topic``
     - The recorded topic, and how a panel or tool picks between several cameras.
   * - ``file``
     - The video, relative to the run directory.
   * - ``t_start``, ``t_end``
     - First and last frame, in **seconds on the run's timeline** — the same clock every other
       table's timestamps use (see :ref:`one clock per run <run-clock>`).
   * - ``fps``, ``frames``
     - The rate written into the container, and how many frames it holds.

``t_start`` is the load-bearing one. The encode re-times frames onto a constant rate and drops
the bag stamps, so the file alone cannot say when its first frame was — and a camera that came
up ten seconds into a trial would otherwise replay as though it had run from the start.

This is a **contract, not** ``rosbags_to_webm``'s **private format**. The decoder is the first
producer, not the owner: anything that puts a video in a run directory may register it with a
``videos.csv`` of the same columns beside it — another postprocessing step, a simulator that
renders its own, a script of your own — which is the run's ``videos`` table like any data file,
and the camera panel and ``get_camera_frame`` then work for it unchanged. A run gets its
``videos`` table from one producer: where ``rosbags_to_webm`` builds it, a ``videos.csv`` is
refused rather than merged. Without that, the only way to
reach the panel would be "record a ``CompressedImage`` through a rosbag", which is a
ROS-shaped assumption in a feature that has no reason to carry one.

health_checks
^^^^^^^^^^^^^

**Type:** List of strings (a plugin name or a local ``./path.py:Class`` ref), or dictionaries
carrying one such entry with its parameters

**Required:** No

The checks that grade each run into the ``run_health`` table when the campaign's postprocessing
runs. Each is an installed ``robovast.health_checks`` plugin by name (``robovast_nav`` ships
``nav2_control_loop_rate``) or a local ``./path.py:Class``, which is how a system under test ships
a check without packaging one.

.. code-block:: yaml

   results_processing:
     health_checks:
       - nav2_control_loop_rate
       - ./checks/arm_health.py:ArmHealth

A check is called ``check(conn, campaign_id)``. ``conn`` is a read-only connection to this
campaign's tables: ``conn.execute(sql, params)`` builds the tables the statement names and runs
it with DuckDB (placeholders ``?``), returning a cursor whose rows read by position and by column
name. The campaign's record is the ``campaign`` schema (``campaign.job``), tables are unqualified
(``runs``, ``run_log``, …), and only this campaign's rows are there to read. It returns rows of
``config_name``, ``run_id``, ``check``, ``level`` (``ok`` / ``warn`` / ``error``), and
optionally ``detail``, ``value`` and ``unit``.

**Nothing runs undeclared.** A check that ran everywhere would grade campaigns it knows nothing
about — nav2's control-loop check would write ``ok`` for every run of a MoveIt 2 campaign — and
declaring is what makes the campaign record say which checks were *meant* to run. A declared check
that is not installed is logged and skipped; a check that raises or returns an unusable row is
logged, and its runs read as not checked. **Health never decides pass/fail**, and a run with no
row for a check was not checked rather than passed.

publication
^^^^^^^^^^^

**Type:** List of strings or dictionaries (plugin commands)

**Required:** No

Defines publication plugins that package or distribute the results directory after
postprocessing.  Each entry is either a plugin name (string) or a dictionary with
the plugin name as key and plugin-specific parameters as value.

Publication plugins are executed by ``vast results publish`` and operate on the
full results directory (parent of campaign directories). Every entry also takes
``ask: true``, which asks for confirmation before that plugin runs (``--force`` skips the
question).

.. code-block:: yaml

   results_processing:
     publication:
       - zip:
           include_filter:
           - "*.csv"
           - "/_config/*"
           exclude_filter:
           - "*.pyc"
           omit_hidden: true
           destination: archives/

**Built-in Publication Plugins:**

- ``zip``: Create a zip archive for every campaign directory under the
  results directory.  Optional parameters:

  - ``filename``: Template for the zip filename.  Supports ``{key}``
    placeholders resolved from the ``.vast`` file's ``metadata:`` section and
    the built-in ``{timestamp}`` placeholder (extracted from the campaign
    directory name, e.g. ``campaign-2026-03-05-121530`` → ``2026-03-05-121530``).
    Example: ``my_dataset_{robot_id}_{timestamp}.zip``.
    If omitted, the default name ``<campaign-dir-name>.zip`` is used.
    A descriptive error listing all available placeholders is raised when an
    unknown placeholder is referenced.
  - ``include_filter``: List of glob patterns.  Only matching files are included.
    Patterns starting with ``/`` are anchored to the campaign root; patterns without
    ``/`` match on the basename only; other patterns are matched against the full
    relative path.  If omitted, all files are candidates.
  - ``exclude_filter``: List of glob patterns.  Matching files are excluded regardless
    of ``include_filter``.
  - ``destination``: Directory where zip files are written.  Relative paths are
    resolved from the results directory.  Defaults to the results directory itself.
  - ``overwrite``: Controls behavior when the output zip file already exists.
    ``true`` always overwrites silently; ``false`` always skips silently.
    Omit (or leave unset) to be prompted interactively — the default answer is
    *yes* (overwrite).  Passing ``--force`` / ``-f`` on the CLI is equivalent
    to setting ``overwrite: true`` for every plugin.
  - ``omit_hidden``: When ``true``, directory components whose names start
    with ``_`` are stripped from the file paths *inside* the archive.
    The files are still selected by ``include_filter`` / ``exclude_filter``
    using their original on-disk paths; only the stored archive member path
    is affected.

    For example, a file stored on disk as
    ``campaign-2026-03-05-163338/_config/my_file.yaml`` is placed in the
    zip as ``campaign-2026-03-05-163338/my_file.yaml``.
    Defaults to ``false``.
  - ``metadata``: Optional dict of metadata fields to merge into the
    ``metadata:`` section of the campaign's ``metadata.yaml`` before
    including it in the archive.  Typical fields are ``title`` and
    ``description``.  The merged ``metadata.yaml`` is always written
    regardless of ``include_filter`` / ``exclude_filter``.

- ``zenodo``: Upload the files the preceding plugins produced (the zip archives) to a
  Zenodo deposition, together with the dataset metadata from the ``.vast``. The deposition
  is not submitted or published — the files are uploaded for review. Optional parameters:

  - ``record_id``: the draft deposition to add to. Omitted, the id cached in
    ``.robovast_zenodo_project`` beside the ``.vast`` is used, or a new deposition is created
    after a prompt and its id cached there.
  - ``sandbox``: ``true`` targets ``sandbox.zenodo.org`` instead of ``zenodo.org``.
  - ``overwrite``: a file of the same name already in the deposition, as for ``zip``.

  The access token, with the ``deposit:write`` scope, is the ``ZENODO_ACCESS_TOKEN``
  environment variable, which ``vast`` reads from the ``.env`` of the directory it runs in.

Multiple ``zip`` entries may be defined to produce different archives from the
same campaign:

.. code-block:: yaml

   results_processing:
     publication:
       - zip:
           filename: my_dataset_{robot_id}_{timestamp}.zip
           include_filter: ["*.csv"]
           destination: csv-archives/
           overwrite: false    # skip if archive already exists
       - zip:
           filename: my_dataset_{robot_id}_{timestamp}_videos.zip
           include_filter: ["*.webm"]
           destination: video-archives/

See :ref:`extending-publication` for how to add custom publication plugins.

metadata_processing
^^^^^^^^^^^^^^^^^^^^

**Type:** List of strings or dictionaries (plugin commands)

**Required:** No

Defines metadata processing plugins that run after generic metadata generation.

.. code-block:: yaml

   results_processing:
     metadata_processing:
       - my_plugin
       - my_plugin:
           param1: value1


.. _visualization-section:

Visualization Section
---------------------

The ``visualization`` section declares everything the web UI draws for this campaign, and it
is **shaped like the UI**: one key per place a declaration appears, so reading it says *where*
each block shows up.

.. code-block:: yaml

   visualization:
     config:                       # the Config tab
       panels: [...]               #   its third column, per generated configuration
                                   #   (see :ref:`config-view` for the panel reference)
     results:                      # the Results tab
       run_view:
         panels: [...]             #   the replay panels (the playback bar comes for free)
         timeline: {...}           #   which table defines the playback clock
       explorer:
         notebooks: [...]          #   analysis notebooks, one tab each
       data_browser:
         plots: [...]              #   campaign-scoped declared plots

.. note::

   This replaced a flat ``visualization.panels`` beside a separate top-level ``evaluation:``
   block (``evaluation.visualization`` for the notebooks, ``evaluation.plots`` for the plots).
   The ``evaluation:`` key is **gone** — it is not accepted, and a ``.vast`` still using it is
   refused by name. See :ref:`the key map <visualization-key-map>` in the web UI page.

results.explorer.notebooks
^^^^^^^^^^^^^^^^^^^^^^^^^^

**Type:** List of dictionaries

**Required:** No

Defines analysis notebooks for the Results Explorer. Each entry creates a tab, executed
server-side against the ``DATA_DIR`` contract for the selected tree node.

Each dictionary can have a custom name and four reserved keys for different analysis scopes:

- ``run``: Path to Jupyter notebook for analyzing a single run
- ``config``: Path to Jupyter notebook for analyzing all runs of a configuration
- ``batch``: Path to Jupyter notebook for analyzing one batch of a search (the
  configurations a strategy proposed in a single ask/tell round)
- ``campaign``: Path to Jupyter notebook for analyzing all runs in a campaign

.. code-block:: yaml

   visualization:
     results:
       explorer:
         notebooks:
         - Analysis:
             run: analysis/analysis_run.ipynb
             config: analysis/analysis_config.ipynb
             batch: analysis/analysis_batch.ipynb
             campaign: analysis/analysis_campaign.ipynb
         - Performance:
             run: analysis/performance_run.ipynb
             config: analysis/performance_config.ipynb

**Notebook requirements:**

Each notebook must include the following placeholder line:

.. code-block:: python

   DATA_DIR = ''

The RoboVAST GUI automatically replaces this with the path to the selected run
directory when executing the notebook.

``batch`` notebooks only appear for searches (a batch tree node exists only in
search mode, in both front-ends). Because the search results layout is flat — every
batch's configurations live directly under the campaign root — ``DATA_DIR`` alone cannot
identify the batch, so a batch notebook receives the campaign root as its ``DATA_DIR``
plus an injected ``BATCH`` variable (the batch index), and selects its configurations from
``campaign.db``:

.. code-block:: python

   DATA_DIR = ''
   BATCH = None    # injected: the index of the selected batch


Complete Example
----------------

Here's a complete example showing all major configuration options:

.. code-block:: yaml

   version: 7
   configuration:
   - name: parameter-sweep
     variations:
     - ParameterVariationList:
         scenario: velocity
         values: [1.0, 2.0, 3.0]
     - ParameterVariationDistributionUniform:
         scenario: obstacle_count
         num_variations: 5
         min: 1
         max: 10
         type: int
         seed: 42
   - name: baseline
     parameters:
       scenario:
         velocity: 2.0
         obstacle_count: 5
   execution:
     scenario_file: scenario.osc
     containers:
       scenario:
         image: ghcr.io/cps-test-lab/robovast:latest
         resources:
           cpu: 4
           memory: 8Gi
       sut:
         image: ghcr.io/cps-test-lab/robovast:latest
         resources:
           cpu: 3
           memory: 4Gi
     runs: 20
     pre_command: /config/files/prepare_test.sh
     post_command: /config/files/post_command.sh
     run_as_user: 1000
     run_files:
     - "**/files/*"
     - "**/models/*.sdf"
     env:
     - RMW_IMPLEMENTATION: rmw_cyclonedds_cpp
   results_processing:
     postprocessing:
     - rosbags_tf_to_csv:
        frames: [base_link]
     - rosbags_to_csv:
        topics: [/cmd_vel, /odom]
     - rosbags_to_webm
   visualization:
     results:
       explorer:
         notebooks:
         - Analysis:
             run: analysis/analysis_run.ipynb
             config: analysis/analysis_config.ipynb
             campaign: analysis/analysis_campaign.ipynb
