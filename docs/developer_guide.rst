.. _devguide:

Developer Guide
===============

Test your Robotic Software with RoboVAST
----------------------------------------

RoboVAST is designed to facilitate testing and validation of robotic software systems by generating diverse scenarios and executing them in simulation environments. This guide provides an overview of how to utilize RoboVAST for testing your robotic applications.

1. Containerize your Software
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

As RoboVAST relies on containerization to ensure consistent and reproducible environments, the first step is to create a Docker container for your robotic software.

There are some requirements your container image must fulfill to be compatible with RoboVAST:
- the image must contain scenario-execution package installed in `/ws/install` (which currently is available for ROS2 jazzy)
- the image must be accessible by Kubernetes, e.g. by pushing it to a container registry.

2. Define a Test Scenario
^^^^^^^^^^^^^^^^^^^^^^^^^

Use the examples and the documentation of `scenario-execution <https://cps-test-lab.github.io/scenario-execution/>`_ to create a scenario that tests your robotic software.

Keep in mind, that variations are currently supported for all overwritable scenario parameters as described `here <https://cps-test-lab.github.io/scenario-execution/how_to_run.html#override-scenario-parameters>`_.

To test your scenario locally, you can run:

.. code-block:: bash

    ros2 run scenario_execution_ros scenario_execution_ros <scenario-file> -t -d

3. Create Initial RoboVAST Configuration
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Create a RoboVAST configuration file, based on the existing examples in the `configs/` directory.
Do not set any configuration, as this will be done in the next step.

Push the directory to a service — the one-node deployment on your own machine
(:ref:`quickstart-local`) is the development loop — and run one configuration through it.
This is the same path every campaign takes, differing only in which service answers.

.. code-block:: bash

    vast workspace init .                                   # upload the project
    vast workspace validate <workspace> my.vast             # check it
    vast workspace run <workspace> my.vast --filter config1 --runs 1

``vast workspace list`` names the workspace; ``vast workspace update <workspace> .`` pushes
an edit. Before a campaign, ``vast container exec`` (or the MCP ``exec_in_container``) runs
a command or one configuration's scenario in the image, which is where an import error or
a missing package shows up in seconds rather than after a pull.

Next, it is important to verify that the output (e.g. ROS bag) is stored correctly.

.. code-block:: bash

    vast workspace run <workspace> my.vast --filter config1
    vast campaign wait <campaign-id>
    vast campaign download <campaign-id>          # <campaign-id>/<config-name>/<run_number>/

Once you are satisfied that the scenario and configuration work as expected, you can proceed to the next step.

4. Define Configurations
^^^^^^^^^^^^^^^^^^^^^^^^

Define configurations in your ``.vast`` file.
A good procedure is to add configurations one-by-one and analyze the result.

.. code-block:: bash

    # 1. add configuration in config file

    # 2. list created configurations
    vast config list my.vast

    # 3. try local execution with one of the created configurations
    vast workspace run <pinned-workspace> my.vast --filter <config-name> --runs 1

5. Execute in Cluster
^^^^^^^^^^^^^^^^^^^^^

Once you have defined your configurations and verified local execution, you can run the tests in a Kubernetes cluster.

A good practice is, to first run a single configuration to verify that everything works as expected. 


.. code-block:: bash

    # 1. run single configuration in cluster, once
    vast workspace run <workspace> my.vast --filter config1 --runs 1

    # 2. fetch the campaign's archive (or publish it to the share for someone else)
    vast campaign download <campaign-id>       # -> ./<campaign-id>.tar.gz
    vast share export -i <campaign-id>        # -> the configured share
    # Inside the archive: <campaign-name>-<timestamp>/<config-name>/<run_number>/

``vast workspace run`` is fire-and-forget: it starts the campaign on the
``robovast-service``, which drives it in-process, and returns immediately. The
campaign runs in the background in the cluster:

.. code-block:: bash

    # Monitor job status (shows progress per run when multiple runs are active)
    vast cluster monitor

    # Clean up after jobs complete (all campaigns, or use --campaign for a specific campaign)
    vast cluster jobs-cleanup

Campaigns run in parallel and a new one never removes an older one's Jobs. Clear
them when you are done with ``vast cluster jobs-cleanup`` (add ``--campaign`` for
one campaign). It touches Jobs and pods only; the campaign's results live with the
service, and ``vast campaign delete`` is what removes a campaign.

Running local container images in minikube
"""""""""""""""""""""""""""""""""""""""""""

To test local container images in a minikube cluster, you can load the image into minikube's Docker environment.

.. code-block:: bash

    # first terminal
    docker run --rm -it --network=host alpine ash -c "apk add socat && socat TCP-LISTEN:5000,reuseaddr,fork TCP:$(minikube ip):5000"

    # second terminal -- publish the whole family into the local registry
    make release-images PROJECT=localhost:5000 PUSH=1

    # third: point runs at it (a .vast names no RoboVAST image; see docs/images.rst)
    export ROBOVAST_PROJECT=localhost:5000


6. Analysis
^^^^^^^^^^^

RoboVAST provides a GUI for analyzing run results, which is based on user-provided Jupyter notebooks.

To develop the notebooks, it is recommended to use e.g. VSCode. For the RoboVAST GUI to work, it is expected to contain a ``DATA_DIR`` definition. The RoboVAST GUI will replace this line with the actual path to the results directory. During development you can set this variable manually to point to your results directory.

.. code-block:: python

    # for single-run (specific run of a configuration)
    DATA_DIR = '<path-to-your-results-directory>/<campaign-name>-<timestamp>/<config-name>/<run_number>'
    # for configuration (all configurations)
    DATA_DIR = '<path-to-your-results-directory>/<campaign-name>-<timestamp>/<config-name>'
    # for complete run
    DATA_DIR = '<path-to-your-results-directory>/<campaign-name>-<timestamp>'

A notebook reads the campaign through ``robovast-data`` (``open_data(DATA_DIR)``, then
``.table(name)`` or ``.sql(...)``; see :ref:`evaluation-reading-results`). A recorded rosbag
needs no conversion step first: a table is built from the campaign's records the first time
something names it, into the campaign's ``.cache/``, and the second use reads it. The
``rosbags_*`` entries under ``results_processing.postprocessing`` only configure how those
tables are built (which frames, which topics, what is required).

Postprocessing runs the campaign's own steps and builds the tables it declares when it ends.
To run it again — after editing a step, say — and to clear the built tables first so what the
campaign declares is built again from its records, use ``--force`` (``-f``):

.. code-block:: bash

    vast campaign postprocess <campaign-id>
    # clear the campaign's built tables first, so what it declares is built again:
    vast campaign postprocess <campaign-id> --force

Afterwards, read the results in the browser (``vast ui``, against a running service).

.. note::

   The Results views discover campaigns **exclusively from a per-campaign
   ``campaign.db`` store** — they do not walk the results filesystem. Search campaigns
   write this store live; a batch campaign's is written by the controller that ran it.

   A results tree with **no** store is therefore invisible to the UI, and nothing
   rebuilds one. That only affects a tree produced outside a controller — a hand-copied
   or pre-store campaign.

   The store also carries the campaign **mode** (``batch``/``search``), so the Explorer
   renders the search ``batch`` level and resolves the
   ``visualization.results.explorer.notebooks`` notebooks from the recorded ``config_dir``. See
   :ref:`campaign-store` for the schema and internals.


.. _devguide-distributions:

Working across the distributions
--------------------------------

RoboVAST is several packages in one checkout (see :ref:`architecture-distributions`), which
changes two things about the development loop. Both have bitten; both are silent.

**Install the client last.** ``robovast-client`` is a *non-optional path dependency* of
``robovast``, so ``pip install -e .`` resolves it and installs a plain **copy** into
``site-packages`` — silently replacing an editable install done earlier. Editing
``src/robovast_client/`` then has no effect, and nothing says so. ``make venv`` installs it
after everything that depends on it for exactly this reason; if you install by hand, do
the same, and check with:

.. code-block:: bash

   python -c "import robovast.client.cli as m; print(m.__file__)"

A path under ``src/robovast_client/`` is editable; one under ``site-packages`` is not.

**Entry points live in installed metadata, not in ``pyproject.toml``.** Adding, moving or
removing one does nothing until the owning distribution is reinstalled, and an editable
checkout looks entirely normal in the meantime. The failure mode depends on which group:

* ``robovast.cli_plugins`` degrades **loudly** — ``load_plugins()`` prints
  ``Warning: Failed to load plugin '<name>'`` and carries on, so ``vast`` still starts.
  The MCP ``get_cli_help`` answers from the same tree, so it refuses instead, naming the
  plugin, rather than describing a ``vast`` without that group; the same holds for a
  ``vast cluster`` or ``vast service`` verb that is listed but fails to load.
* ``robovast.cli_startup`` **refuses** rather than running on, naming the reinstall.
  Degrading silently there costs real damage: with the core installed but its ``.env``
  hook unregistered, no ``./.env`` is read, and ``vast service upgrade`` — which
  reconciles Secrets from the environment — concludes the registry and git credentials
  are gone and deletes both.
* ``robovast.doctor_checks`` — the checks ``vast doctor`` runs beyond the client's own
  (Docker from the core; the Kubernetes tools, cluster and deployment from
  ``robovast-cluster``). Each entry takes the command's ``DoctorOptions`` and returns a list
  of ``Check`` (both in ``robovast.client.doctor``). A plugin that fails, and a provider that
  is installed but registered nothing, are each reported as a failed check naming it.

The rule that follows: after touching any ``[tool.poetry.plugins."..."]`` block, reinstall
before you conclude anything from a test run. ``make venv`` re-runs when a manifest *or
the Makefile* changes, so it is the safe way to do it.

**A distribution's own verbs are not entry points.** An entry point is for crossing a
distribution boundary; a verb defined in the same module as its group stays an ordinary
``@group.command()``. Declaring your own in installed metadata means a ``pyproject`` edit
without a reinstall makes the verb vanish, silently. Moving a verb between distributions
carries the mirror hazard — the old declaration is live until every distribution is
reinstalled, and two providers of one name resolve unpredictably;
``tests/test_editable_installs.py`` asserts exactly one provider per name. When ``vast``
reports ``has no attribute`` after a pull, this is it, and ``make venv`` is the fix.

**A client install must stay a working install.** ``robovast-client`` ships without the
core, and every leak found so far has been a *deferred* import of it — the module imports
perfectly and the command dies at call time, in exactly the install the distribution
advertises. An import check cannot see that;
``tests/service/test_client_needs_no_core.py`` drives the commands with the core made
not importable. Anything the client needs must live in the client: a wire constant like
``COMMAND_LIMIT_S`` belongs in ``interface.py``, not in the server module that enforces it.


.. _releasing:

Releasing to PyPI
-----------------

The seven distributions are released as **one set at one version**, because ``robovast``
requires ``robovast-client``, ``robovast-decode``, ``robovast-data`` and
``robovast-sim-roqsim`` at *exactly* the version being released, and ``robovast-nav`` and
``robovast-cluster`` require ``robovast``. A version that exists for some of them and not
the others is a set nobody can install, so ``.github/workflows/publish.yml`` stamps the
tag's version into every manifest before it builds a wheel. The tree carries the version
being released too, set in every ``pyproject.toml`` in the release commit, because the
images are built from the tree and report the version it names.

**The version's section of ``CHANGELOG.md`` comes first**, written with the ``changelog``
skill (``skills/changelog/SKILL.md``) from the merges since the previous tag and reviewed
before it is committed: a few short entries, never more than fifteen, on what a user of the
previous version would want to hear about, each citing its pull requests as links.
``skills/changelog/changelog.py check`` holds it to that shape. That section is the release's
notes; the rest is in the git history.

**Every release goes to TestPyPI first, and is tested by hand there.** An upload cannot be
taken back — a version can be yanked, never replaced, and ``pip`` still installs a yanked
wheel when pinned exactly — so the only cheap place to find a packaging mistake is an index
nothing depends on. The two triggers of the workflow are the two halves of that rule:

``workflow_dispatch`` → TestPyPI
   ``gh workflow run publish.yml -f version=2.1.0rc1`` publishes the whole set as that
   version to TestPyPI. Pre-release numbers (``rc1``, ``rc2``, …) are the convention, since
   ``pip`` does not pick them up unless pinned. Install it in a fresh venv and try it:

   .. code-block:: bash

      pip install --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ \
          "robovast[nav,roqsim]==2.1.0rc1" "robovast-cluster==2.1.0rc1"
      vast cluster setup minikube   # the web UI must come up, not "API only"

   Something wrong is a fix on ``main`` and ``rc2``; nothing has been consumed.

a ``v*`` tag → PyPI
   ``git tag v2.1.0 && git push origin v2.1.0``, on the commit the release candidate was
   built from. The same workflow, the same wheels, the real index. The tag also produces the
   versioned container images (``image.yml``), so the wheels and the images a deployment
   runs carry the same number.

**What the workflow does, and why in that order.** One ``build`` job makes and checks all
seven wheels before anything is uploaded: it verifies the lock against the manifest, builds
both frontend bundles (``make frontend``) and stages them (``make ui-stage``), stamps the
version, rewrites the root's path dependencies to ``==<version>``
(``tools/pin_released_siblings.py`` — a path dependency reaches the metadata as a direct
reference, which the index refuses) and ``robovast-sim-roqsim``'s constraint on
``robovast-decode`` likewise (``--constraints``: it needs what that release carries), and
then opens every wheel to confirm it carries no such reference and does carry its package
data (``robovast/_ui/index.html``, ``robovast_nav/web/dist/remoteEntry.js``). Everything that can fail for a reason inside
this repository fails there, at no cost. The publish jobs then upload the artifacts in
dependency order — client and decode, then sim-roqsim and data, then robovast, then nav
and cluster — with
``skip-existing`` so that a re-run of the same tag after a transient failure continues past
the wheels already on the index. A last job installs the set from the index it went to and
checks the same things in what was installed, so a break that reached the index is named
by the workflow rather than by a user.

**Authentication is trusted publishing.** Each index holds one publisher per distribution,
naming this repository, ``publish.yml`` and the ``pypi`` or ``testpypi`` environment; the
jobs mint a short-lived OIDC token and no API token exists anywhere. A distribution not yet
on an index is created by its first upload through a *pending* publisher, registered the
same way.

**Rehearsing without CI.** ``make publish-test`` uploads the set to TestPyPI from your
checkout, stamped with a post-release of the tree's version that is free on all seven
histories at once (``tools/next_testpypi_version.py``), and ``make publish-test-venv``
installs it into a fresh venv and checks the bundles, the entry points and the CLI. Every
manifest is restored afterwards, including on failure. ``DRY_RUN=1`` builds without
uploading.


Container Image Compatibility Version
-------------------------------------

RoboVAST enforces a compatibility version between the host Python code and the
Docker container image.  This prevents cryptic runtime failures when the two
sides are out of sync (e.g. after updating one without the other).

How it works
^^^^^^^^^^^^

The host declares a **window** of protocol versions it can drive:
``MIN_IMAGE_COMPAT .. COMPAT_VERSION``, both in
``src/robovast/common/execution.py``.  ``COMPAT_VERSION`` is baked into the
container images as the label ``org.robovast.compat-version`` — one marker, and
the only one.

A window rather than a single value, because an exact-match comparison orphans
every image already published on the first bump: a campaign whose results pin an
image by digest could never be re-run again — even with those exact bytes still in
the registry.  Bumping the maximum is harmless; **dropping** support is a separate,
deliberate act of raising the minimum.

A label, read from the registry's config blob without pulling a layer or starting a
container, so it answers for an image that exists only in the registry.

- **Cluster execution**: the **submitter** checks, host-side, immediately after the
  campaign's refs are pinned to digests and before any manifest is written — so the
  verdict is about the exact bytes the pods will run, and a refusal creates no pods.
  It is deliberately not asked of the image itself: a workload inspecting its own image
  is not how admission is decided anywhere else, and could only report a mismatch by
  failing one init container per job in the batch.
- **Retrigger pre-flight**: the service reads the label of each recorded image from
  its registry; an image the registry will not answer for is reported as unknown.

The cluster check **fails closed**: if the registry will not say what protocol the
image speaks, the campaign is refused rather than started.  Set
``ROBOVAST_SKIP_IMAGE_COMPAT_CHECK=1`` to run anyway; that is the right move only
when the registry is unreachable and you know the image.  It waives this label read
and nothing else: the digest pin right beside it refuses a launch whose digests cannot
be read whatever the switch says, because a campaign running a tag is one no replay
can repeat (:ref:`image-digest-pinning`).

Only the campaign's own image is checked.  The sidecar sets no label and a
system-under-test image is not a robovast image at all, so an absent label on those
means "not applicable" rather than "unreadable" — failing closed on them would
refuse every campaign that has a SUT.

An image without the label reports nothing and is refused.  Such an image
predates protocol 2, below ``MIN_IMAGE_COMPAT``, so a refusal is the
right answer for them regardless — but the message says what to do about it
(rebuild from the recorded revision, or re-tag with the label) rather than only
that it could not tell.

Outside the window, execution fails immediately, and the message differs by
direction because the fixes are not interchangeable: an image **older** than the
window means "check out the revision the campaign recorded
(``_execution/execution.yaml``) and run it there", while one **newer** means
"upgrade robovast".  Neither ever advises pulling a newer image — a re-run needs the
bytes the campaign recorded, not the current ones.

.. warning::

   The window is a *claim*.  Raise ``MIN_IMAGE_COMPAT`` when support is genuinely
   dropped, or it replaces a safe refusal with a broken run.
   ``configs/examples/camera_smoke`` is the cheap way to keep the claim true.

When to bump the version
^^^^^^^^^^^^^^^^^^^^^^^^

Bump ``COMPAT_VERSION`` when the contract between host scripts and the
container changes:

- A new Python or system package is required inside the container
- The ROS distribution changes
- The interface of mounted scripts changes (e.g. ``entrypoint.sh``,
  ``secondary_entrypoint.sh``)

How to bump the version
^^^^^^^^^^^^^^^^^^^^^^^

1. Increment ``COMPAT_VERSION`` in ``src/robovast/common/execution.py``
2. Rebuild and push the container images

That is the whole procedure, because there is only one copy. The images take the
value as a build arg derived from that constant -- by ``container/image_stamp.sh``
for a local build, by ``image.yml`` in CI -- the same way they take the git
revision and the build date, and for the same reason: a constant copied by hand
into each Dockerfile drifts. Both refuse to build if they cannot read the
constant, rather than producing an image that carries no protocol at all.

``image.yml`` guards the shape: each Dockerfile must declare
``ARG ROBOVAST_COMPAT_VERSION`` and label from it, not from a literal.

**Remembering to bump is the part nothing could check** — the version is a claim,
and it fails by being forgotten. ``make check-compat-version`` (run in CI on every
pull request, beside the config-version check) compares the change against the
files that define the contract — the two Dockerfiles, ``entrypoint.sh`` and
``secondary_entrypoint.sh`` — and fails if one of them moved and the version did not.

It is a *prompt*, not a proof: it cannot tell a contract change from a comment
edit in the same file, and it cannot see a change made somewhere it is not
looking. When nothing the host relies on actually moved, say so in the commit
message and it passes::

    Compat-Unchanged: moved a comment; nothing the container must provide changed

A trailer rather than a flag, so the answer lands in history next to the change it
is about. If it turns out to be used on most changes, the check is crying wolf and
the path list is too broad — that ratio is the signal for whether it earns itself.


Extending RoboVAST
------------------

.. _contribution-hooks:

Contribution hooks: the shared contract
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Several seams below follow one shape: a plugin *contributes* a typed fact about something the
caller already has, through an optional classmethod. ``config_view_data`` (geometry for the
config view), ``collect_prov_metadata`` (provenance nodes) and ``get_required_container`` (an
auxiliary container a variation needs) are the three that exist. A new hook should look like
them rather than invent its own habits:

#. **An optional classmethod on the plugin class.** It can be asked without instantiating the
   plugin or composing a campaign, so a caller holding only the class gets an answer.
#. **Answered from data the caller already holds** — a resolved configuration, a config record,
   the plugin's own parameters. No filesystem, no container, no network: that is what keeps a
   hook callable inside a request, and what makes its answer reproducible.
#. **Silence is valid, and it is the default.** The base implementation returns empty or
   ``None``, so a plugin says nothing until it has something to say.
#. **A typed contribution, not a bare dict** (:class:`ConfigViewContribution`,
   :class:`ProvContribution`, :class:`ContainerSpec`), so the collector, the wire and these docs
   can describe it.
#. **Attribution travels with the contribution.** A marker's ``group`` defaults to the
   contributing class's name; a PROV node is named per variation type. A reader can always ask
   which plugin said this.
#. **The failure policy follows the consequence.** This is the one axis the three genuinely
   differ on, and it is a decision to make rather than a default to inherit:

   * the missing answer changes **what runs** -> let it propagate. ``get_required_container``
     does: without an answer we cannot know whether the variation needs a helper image, so
     composition fails rather than running it without one it may have declared.
   * it changes **what a record claims** -> record the gap *in the record*.
     ``collect_prov_metadata`` does: the graph gains a ``ProvenanceGap`` entity naming the
     contribution that raised, because a published provenance record whose incompleteness is
     invisible is worse than a loud failure.
   * it changes **only a view** -> report it in the view. ``config_view_data`` does: the hook's
     error lands in the contribution's ``errors`` and is shown beside the markers that did
     arrive, since a view missing one variation's geometry is otherwise indistinguishable from a
     variation that placed nothing.

.. _extending-operation:

Add an interface operation
^^^^^^^^^^^^^^^^^^^^^^^^^^

Every remote operation is a method on
:class:`robovast.service.interface.RobovastInterface`, and each client is a thin caller of it
(:ref:`architecture-interface`). Adding one means threading it through the whole set:

#. **The interface** — the abstract method, its ``Routes`` entry and the request/response
   models. They live in ``robovast-client``, so a client install has them without the core.
#. **The service and the HTTP transport** — in
   ``robovast.service.service_base.ServiceBase`` when the body is correct for any
   implementation,
   otherwise an abstract hook there and a body in ``ClusterService`` and in the suite's
   ``NullService`` (:ref:`one-base-hooks`); and ``HTTPTransport`` over the route. An
   implementation may decline an operation, and then it raises ``UnsupportedOperation`` naming the operation
   and itself, in its own class; never a default on the base, and never a ``ValueError``
   that reads as bad input. The refusal crosses HTTP as a ``501`` and reaches every client
   as the one sentence (:doc:`http_api`, "Status codes").
#. **The HTTP route** in :mod:`robovast.service.app`.
#. **The surfaces** — the ``vast`` CLI, the MCP tools, and, where the web UI shows the
   operation, ``frontend/ui/src/lib/robovastClient.ts`` (:ref:`web-ui-internals`).

An operation implemented inside one client — an MCP tool calling a local function directly,
say — is reachable from that client alone, and the CLI, the web UI and the HTTP API have no
way to it. Putting it on the interface is what gives every client the same answer, over
either transport.

Anything the executing pod needs travels the same way: a value the controller reads must be
passed through ``ClusterService`` (``cluster_service.py`` into the pod's environment), or
the operation is accepted by the service and does nothing in the pod. The hooks are what
keep that failure loud rather than silent: a hook ``ClusterService`` has not answered
refuses to construct, and a body on the base is one that is correct for any
implementation, so the only way a cluster path can be missing is for ``ClusterService``
itself to leave it out.

Keep disk and database I/O off the event loop
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The service answers every request, ``/healthz`` included, from one event loop. A route or MCP
tool declared ``def`` runs on a worker thread and may block; one declared ``async def`` runs
on the loop, so anything it does that waits on a disk or on a query stalls every other
request for as long as that takes. A disk that is filling makes every write slow
at once, and a stalled loop fails the liveness probe, so the pod is restarted for being short
of disk.

- Declare a route or tool ``async`` only when it has something to ``await``; otherwise make it
  a plain ``def``.
- Inside ``async`` code, hand blocking calls to a worker with ``anyio.to_thread.run_sync``, and
  write files through ``anyio.open_file``.
- Work that must not compete with the routes' threads gets its own ``anyio.CapacityLimiter``,
  as the SSE pulls and the refusal records in :mod:`robovast.service.app` do.

.. _extending-variation:

Add Variation Plugin
^^^^^^^^^^^^^^^^^^^^

Provide your custom variation type by creating a class that inherits from `robovast.common.variation.Variation`.

To your `pyproject.toml`, add an entry under `[tool.poetry.plugins."robovast.variation_types"]` to register your variation type. The key is the name used in the RoboVAST configuration file, and the value is the import path to your variation class.

.. code-block:: toml

    [tool.poetry.plugins."robovast.variation_types"]
    "YourVariation" = "robovast_<yourplugin>.your_variation:YourVariation"

A variation does not define ``__init__``: the base class is constructed as
``Variation(base_path, parameters, progress_update_callback, scenario_file, output_dir,
container_runner=None)`` and keeps each argument as the attribute of the same name, with
``parameters`` validated against ``CONFIG_CLASS`` when the class sets one. ``parameters`` is
the mapping written under the variation's entry, and it is the only configuration a variation
receives, so every value it reads is declared there.

A variation can also be loaded from a **local file relative to the .vast**
without packaging it — reference it as ``<path>.py:<Class>`` wherever a variation
name is expected (in a ``configuration[].variations`` list or a ``search.variations``
template). This is the same ``./path.py:Class`` convention used by search
strategies, extractors and postprocessing plugins:

.. code-block:: yaml

    variations:
    - variations/wind.py:WindFieldVariation:
        wind_speed: 5.0

See ``configs/examples/quadrotor_landing/variations/wind.py`` for a runnable
example (a wind model that derives the simulator's ``wind_strength``), wired into
the quadrotor search vasts.

The referenced module travels with the campaign: it is archived into
``<campaign>/_config/`` alongside the ``.vast``, so a **retrigger** — which re-composes
from that snapshot rather than replaying recorded configurations — can resolve it, and it
is content-hashed into the campaign's ``config_identifier``, because the source
that decides which configurations exist is part of what the experiment is. Editing it
therefore gives the campaign a new identity. A packaged variation counts by its name, so a
new release of its package leaves the identity as it was.

.. important::

   **A file-referenced plugin must be one self-contained module.** It is imported by path,
   with nothing added to ``sys.path``, so it cannot import a sibling module in its own
   directory. Nor can anything discover a *data* file it opens itself — that dependency
   lives in the plugin's code rather than in the config, so nothing archives it and a
   retrigger finds it missing. If you need more than one file, package the plugin and
   declare it under ``plugins:``; if you need a data file, name it in
   ``execution.run_files``.

**How a failure in your plugin is reported.** A refusal your plugin *means* — a
:class:`~robovast.common.variation.base_variation.VariationConfigError` for parameters
outside what it accepts, a
:class:`~robovast.common.variation.base_variation.VariationInfeasibleError` for a draw no
arrangement realizes — is reported as its message alone, naming the plugin and the config
block. Any other exception escaping ``variation()`` is a bug, and is reported as
``Variation failed. <Class>: <exception>`` followed by the tail of the traceback: the file,
line and source of the frame it was raised in. Either report is prefixed with the ``.vast``
line the variation is written on and the config block that ran it
(``campaign.vast:10: config 'cell1': …``), so the entry to edit is named as well as the
code. That text is the same on the CLI, in the MCP tools (``validate_project``,
``preview_configurations``) and in the web UI's config editor, so the line to fix is in
front of whoever is authoring the plugin.

**What the composition cache sees.** A composition is cached under its ``.vast``, the files the
``.vast`` names and the source of its variations. A file your plugin reads because another file
names it — the image a map YAML points at — is not among them: return its absolute path from
``get_read_files()`` and a cached composition is not reused once it changes, and the
``config_identifier`` of each configuration it composed covers its content. The helper image a
plugin declares with ``get_required_container`` is covered without this: the entry records the
digest it ran, and a hit is served only while the image still resolves to it.

.. note::

   **Packaging a variation plugin as its own distribution.** If your variation
   types live in a separate installable package (as ``robovast-nav`` does for
   ``FloorplanVariation``, ``PathVariation*``, ``ObstacleVariation*``), it must
   be importable everywhere scenario variations get **composed** — not just where
   scenarios *run*. Composition happens in the process that expands the
   ``variations:`` cross-product: the ``vast`` CLI on your host for
   ``vast workspace run``; and the ``robovast-service`` for every service/cluster
   campaign — the service drives the campaign in-process, so composition (which for
   search runs once per generation) happens in the service, not in a separate pod.

   There is **one mechanism** for all of these — the ``.vast``'s ``plugins:`` list
   (next section) — and it is uniform across the CLI and the MCP/service paths:

   * **On your host (``vast`` CLI), a plugin you have already installed is
     detected and used as-is.** ``config_plugins.ensure_workspace_plugins`` checks
     whether each declared distribution is importable; if you ran
     ``pip install`` / ``make venv`` yourself, nothing is re-fetched. Only the
     declared specs that are *missing* are installed — into a virtual environment
     under the project's ``.robovast_plugins/`` directory (never your active venv).
   * **For a service/cluster campaign, the service installs each declared plugin
     into the workspace's ``.robovast_plugins/`` and imports it off ``sys.path``**
     when it composes (``config_plugins.ensure_workspace_plugins``). The install
     runs once, on the credentialed service, so a private-repo clone needs
     credentials only there; the driver then uses the installed plugin directly —
     there is no staging round-trip and no separate pod.

   Dependencies come from each package's own metadata into that same environment, so
   the one real constraint is that your plugin must **declare its dependencies
   correctly** (e.g. ``scenario_mt``'s ``shapely`` and its ``fpm @ git+…``). There
   is no separate host-venv "injection" step and no wheel-shipping; a plugin
   installed only in your host venv but **not** declared in ``plugins:`` will not
   reach the service.

   **Do not declare a dependency on robovast itself.** Your plugin is loaded into
   robovast's process, so the host always provides it; the declaration is redundant,
   and it makes your package unnecessarily expensive to resolve anywhere the host is
   not already present. ``validate_project`` reports it once the plugin is installed.

   **Declaring a plugin in the ``.vast`` (CLI, MCP, and ``robovast-service``).**
   Declare the plugin **inside the ``.vast``** with a top-level ``plugins:`` list of
   pip requirement specs. This is the single portable mechanism: it works for the
   CLI (where you may instead just install the plugin yourself — it is detected) and
   for an MCP/service campaign, where the LLM only authors inputs into a workspace
   and ``.vast`` / ``.osc`` are the only file types it can write inline::

       plugins:
         - scenario_mt @ git+https://github.com/secorolab/metamorphic_testing@main
         - some_published_plugin==1.2.3
         - ./plugins/my_plugin-1.0.0-py3-none-any.whl   # a wheel you uploaded

   These are **installed into the workspace**. Before variation types are resolved
   from entry points, ``config_plugins.ensure_workspace_plugins`` (called once at
   the top of ``generate_scenario_variations`` — the sole convergence for local and
   service composition) installs the declared specs (**with dependencies**) into a
   venv under ``<workspace>/.robovast_plugins/`` and puts that venv's
   ``site-packages`` on ``sys.path`` so the entry points resolve. A ``.installed``
   marker (a hash of the specs *and* of the environment they were resolved against)
   makes it idempotent.

   **Why a venv rather than** ``pip install --target``. A plugin is resolved against
   the host, not in isolation from it: inside a venv pip treats what the host already
   provides as satisfied, and declines to uninstall anything living outside the
   environment it targets. ``--target`` cannot do either — pip forces
   ``--ignore-installed`` whenever it is given, so every dependency is re-materialized,
   and a plugin depending on ``robovast`` got a second robovast installed beside it.
   Since ``importlib.metadata`` deduplicates distributions by name and keeps the first
   on ``sys.path``, that copy's entry points became the only ones the process could see.
   The same mechanism, for the same reason, backs the experiment image build
   (``image_build._VENV_SETUP``).

   The key property: ``.robovast_plugins/`` lives in the workspace the driver
   composes from, so the plugin is imported straight off ``sys.path`` with no
   staging step. The install runs where the workspace lives:

   * the ``robovast-service`` runs it in ``create_campaign`` (and for
     validate/preview) — its environment is what reaches the source and holds any
     git credentials;
   * on your host (``vast`` CLI), a declared plugin **already installed** in the
     active venv is *detected and used as-is* — install it yourself and it is not
     re-fetched. Only missing specs are installed, and always into the workspace venv
     (never your site-packages), so a run is **non-invasive**.

   **Sources.** An index pin needs no source access. A git URL works when the
   install environment can reach it — for a **private** repo in the service, provide
   a GitHub token at ``vast cluster setup`` (below). A **workspace-relative
   wheel** you ``create_upload``\ ed is the fully offline path (no git, no
   credentials) for a private or unpublished plugin. On a failed install the error
   is raised synchronously from the service call (create/validate/preview), so an
   MCP user sees an actionable message instead of an ``Unknown variation class``
   surfacing later on the campaign's status.

   Because the ``robovast-service`` is one long-lived process serving many
   workspaces and Python cannot unload a module, a plugin already loaded (from another
   workspace) cannot be swapped; ``ensure_workspace_plugins`` **logs a warning** in
   that case (the already-loaded version wins until the service restarts).

   **Private-repo credentials (``vast cluster setup``).** When a ``git+https``
   plugin points at a private repo, provide a token via ``ROBOVAST_GIT_TOKEN`` (or
   ``GITHUB_TOKEN`` / ``GH_TOKEN``) — either exported in the environment or, more
   conveniently, set in the project's ``.env`` file (every ``vast`` command loads
   ``./.env`` before it runs). ``deploy_service``
   stores it in a ``robovast-git-credentials`` Secret and **mounts it read-only as a
   file** into the service pod (``/var/run/secrets/robovast-git/token``). The token is
   handled so it is **not accessible to any workspace or command**:

   * it is **never** put in an environment variable (which every child process /
     command would inherit), **never** written to ``~/.gitconfig``, and **never**
     placed on a command line (``ps``-visible);
   * it is supplied to ``git`` only for the one ``pip install`` subprocess, via a
     throwaway ``GIT_ASKPASS`` helper in an owner-only temp dir that is removed
     immediately after;
   * it never enters a workspace or a campaign's inputs (the driver imports the
     already-installed ``.robovast_plugins/`` from the workspace and needs no
     credentials at composition time).

   **Composition moves to a subprocess when ``plugins:`` is declared.** The plugin and
   its pinned dependencies are then imported only there, never in the long-lived
   service process, so a plugin needing a different version of something RoboVAST also
   uses cannot disturb it. An operator who needs hard isolation from untrusted plugin
   code should still prefer the uploaded-wheel source, which needs no credential at all.

   That subprocess is also why a variation's **auxiliary container** needs a hand. The
   execution backend publishes its runner factory in a ``ContextVar``, which does not
   cross a process boundary — so a campaign declaring ``plugins:`` *and* a variation
   with ``get_required_container`` (floorplan generation, say) once could not compose at
   all on a cluster backend, having neither the backend's factory nor a local ``docker``
   to fall back on.

   :mod:`robovast.common.container_runner_proxy` closes that: the parent serves its own
   live factory on a Unix socket beside the job file, and the worker installs a factory
   whose runners forward ``run`` / ``image_digest`` / ``close`` / ``expose`` back across
   it. The runner — and with it the Kubernetes client, the storage client and the
   credentials both authenticate with — stays in the parent; only the calls of the
   :class:`~robovast.common.variation.container_runner.ContainerRunner` contract cross,
   plus ``workspace``, which is a path both sides can already see. Command output is
   streamed frame by frame, so a plugin's progress still reaches the campaign log while
   the command runs, and a failed command still raises
   :class:`subprocess.CalledProcessError` in the worker with its ``output`` intact.

   Nothing about a backend is serialized, so this works for every backend without any
   of them describing itself — including the local ``docker`` one and any added later.
   When no factory is active (a plain CLI run) no socket is served and the worker uses
   its own ``docker``, exactly as before.

   For a single dependency-free variation you can skip packaging entirely and use a
   ``<path>.py:<Class>`` file reference resolved relative to the ``.vast`` directory
   (see below).

   Two pitfalls when exposing the package as a poetry extra of *this* repo (e.g.
   ``nav = ["robovast-nav"]``) rather than as an independent third-party plugin:

   * The extra's package name must also be declared as an optional dependency
     in ``[tool.poetry.dependencies]`` (e.g.
     ``robovast-nav = {path = "src/robovast_nav", optional = true}`` for an
     in-repo sibling package) — ``poetry check`` catches the mismatch if not.
   * For a cluster run, the built-in ``robovast`` / ``robovast-nav`` code comes
     from the **service image** (``vast cluster setup`` deploys it), so dev
     changes to those sources reach a run by rebuilding/redeploying that image —
     publish your own set (``make release-images PROJECT=docker.io/<you> PUSH=1``)
     and point ``ROBOVAST_PROJECT`` at it to iterate. This applies
     only to the built-in sources; independent plugins are handled by
     ``config_plugins.ensure_workspace_plugins`` above (installed into the workspace, no
     image rebuild needed).

   If your plugin's package pulls in a dependency that itself needs system
   shared libraries to even *import*, the controller image needs those apt packages
   too — see the ``container/controller/Dockerfile`` apt-get block for what it
   carries. A missing system lib shows up the same way as a
   missing extra: the plugin's entry point fails to load and the variation
   type is reported as unknown.


Add Command-line Plugin
^^^^^^^^^^^^^^^^^^^^^^^

To create a plugin for the `vast` CLI:

1. Create a Click group or command in your package
2. Register it in your `pyproject.toml` under `[tool.poetry.plugins."robovast.cli_plugins"]`
3. The plugin will be automatically discovered and added to the `vast` command

Example plugin registration:

.. code-block:: toml

    [tool.poetry.plugins."robovast.cli_plugins"]
    variation = "variation_utils.cli:variation"


.. _extending-sut-formats:

Add a config format for the system under test
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The ``sut:`` channel addresses values inside the stack's own configuration files.
``yaml``, ``json`` and ``xml`` ship built in; a stack configured by something else — a
bespoke ``.ini``, a proprietary descriptor — needs a format, not a change to RoboVAST.

Subclass :class:`robovast.common.sut_formats.SutConfigFormat` and register it under
``[tool.poetry.plugins."robovast.sut_formats"]``. The built-ins register through that same
entry point, so the route your package takes is the one this repository exercises on every
run.

.. code-block:: python

    class IniFormat(SutConfigFormat):
        EXTENSIONS = (".ini", ".cfg")

        def load(self, path): ...
        def can_address(self, doc, path) -> bool: ...
        def set(self, doc, path, value): ...
        def remove(self, doc, path): ...
        def dump(self, doc, path): ...

Four things decide whether a format behaves like the built-ins:

* **You own the path syntax.** RoboVAST splits a destination once, on the first ``.``, to
  find the source; the rest arrives at your format verbatim. Use dotted keys, XPath, JSON
  Pointer — whatever addresses your documents honestly.
* **``can_address`` is the pre-check, and it is yours to answer.** It asks whether a path is
  *writable*, not whether a value is already there: a factor may set a key the file leaves
  at its default, and refusing that would reject a correct campaign. What must exist is the
  parent. Raise :class:`~robovast.common.sut_formats.CannotAnswer` when you genuinely cannot
  decide — that leaves the destination unchecked and reported, which is different from "no",
  and keeping them distinct is what stops an unimplemented check from looking like a
  rejection.
* **``set`` creates or replaces**, and *value* may be a scalar, a mapping, a list or a
  fragment. A factor swapping a whole subtree must be the same call as one changing a
  number.
* **``remove`` is separate from ``set``**, because a configuration block that is present and
  empty is not one that is absent, and stacks tell them apart. It is what
  ``{$absent: true}`` reaches.

``addresses`` is optional and may return ``None``: it feeds error messages and editor
completion, never the check. A format whose address space is not enumerable — any XPath
expression is a potential address — loses only the listing.


.. _extending-metadata-processing:

Add Metadata Processing Plugin
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Metadata processing plugins run after the generic and variation-plugin metadata
phases and can modify the ``metadata.yaml`` produced for each campaign.  They are
configured in the ``.vast`` file under ``results_processing.metadata_processing``:

.. code-block:: yaml

   results_processing:
     metadata_processing:
       - my_metadata_plugin
       - my_metadata_plugin:
           param1: value1
           param2: value2

Each plugin must subclass ``robovast.results_processing.metadata.MetadataProcessor`` and
implement the ``process_metadata`` method:

.. code-block:: python

   from pathlib import Path
   from robovast.results_processing.metadata import MetadataProcessor

   class MyMetadataPlugin(MetadataProcessor):

       def process_metadata(self, metadata: dict, campaign_dir: Path) -> dict:
           # Modify metadata as needed
           metadata["custom_field"] = "custom_value"
           return metadata

Register the plugin in your package's ``pyproject.toml``:

.. code-block:: toml

   [tool.poetry.plugins."robovast.metadata_processing"]
   my_metadata_plugin = "my_package.metadata:MyMetadataPlugin"


.. _extending-variation-metadata:

Add Variation Plugin Metadata Hook
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The ``Variation`` base class defines an overridable classmethod that returns an
empty dict by default.  Subclasses implement it to attach domain-specific metadata
to each configuration entry in ``metadata.yaml``:

.. code-block:: python

   from pathlib import Path
   import yaml
   from robovast.common.variation import Variation

   class MyVariation(Variation):

       @classmethod
       def collect_config_metadata(cls, config_entry, config_dir: Path,
                                    campaign_dir: Path) -> dict:
           """Load extra metadata from a YAML sidecar in _config/."""
           data_file = config_dir / "_config" / "my_data.yaml"
           if data_file.exists():
               with open(data_file) as f:
                   return {"my_data": yaml.safe_load(f)}
           return {}

``collect_config_metadata`` is called once per configuration that used the
variation and returns a dictionary that is merged into the configuration's
metadata entry.


.. _extending-prov-metadata:

Add PROV-O Provenance Hook to a Variation Plugin
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Variation plugins can contribute domain-specific nodes to the campaign's
PROV-O provenance graph by overriding ``collect_prov_metadata`` on the
``Variation`` base class.  The default implementation returns ``None``
(no contribution).  It follows the :ref:`contribution-hooks` contract, and its
failure policy is the "record the gap in the record" case: a hook that raises is
logged *and* named in the graph as a ``ProvenanceGap``, so an incomplete
provenance record says that it is incomplete.

This hook is the right place for provenance that is tightly coupled to a
specific variation — for example, a floorplan generation variation knows
which map and mesh files it produced and can declare their lineage in the
graph.

**Return type:** ``ProvContribution`` (or ``None`` to contribute nothing):

.. code-block:: python

   from robovast.common.variation import Variation, ProvContribution

   class MyVariation(Variation):

       @classmethod
       def collect_prov_metadata(
           cls,
           config_entry: dict,
           campaign_namespace,   # rdflib.Namespace for the campaign
           config_namespace,     # rdflib.Namespace for this config
           gen_activity_id: str, # IRI of the config-generation activity
           vast_id: str, # IRI of the vast file that contains it
       ):
           """Contribute domain-specific PROV-O nodes."""
           from rdflib import PROV, Namespace

           _ID, _TYPE = "@id", "@type"
           MY_NS = Namespace("https://example.org/metamodels/")

           config_cfg = config_entry.get("config", {})
           my_file = config_cfg.get("my_output_file", "")
           if not my_file:
               return None

           file_iri = config_namespace[my_file]

           return ProvContribution(
               # Extra graph nodes (entities, activities) appended to @graph
               graph_nodes=[{
                   _ID: file_iri,
                   _TYPE: PROV["Entity"],
                   "wasGeneratedBy": gen_activity_id,
                   MY_NS["someProperty"]: "value",
               }],
               # Properties merged onto the concrete scenario node
               scenario_properties={MY_NS["outputCount"]: 1},
               # IRIs that each run activity should declare as "used"
               run_used_iris=[file_iri],
           )

``ProvContribution`` fields:

``graph_nodes``
   List of JSON-LD node dictionaries appended to the PROV ``@graph``.  Use
   ``rdflib.PROV``, ``rdflib.DCTERMS``, or your own ``Namespace`` objects
   as keys/values.

``scenario_properties``
   Dict merged onto the *concrete scenario* entity node for this
   configuration.  Useful for adding counts or classification properties
   (e.g. number of goals, number of obstacles).

``run_used_iris``
   List of IRIs that every run activity in this configuration will
   declare as ``prov:used``.  Typically the IRIs of entities generated
   by this variation that are consumed at runtime (e.g. a map file, a
   mesh file).

.. note::

   ``collect_prov_metadata`` receives ``rdflib.Namespace`` objects
   (``campaign_namespace``, ``config_namespace``) so you can construct
   campaign-relative IRIs with ``campaign_namespace["some/path"]``.
   ``rdflib`` comes with the core package's ``fair`` extra.


.. _extending-simulators:

Add a Simulator Backend
^^^^^^^^^^^^^^^^^^^^^^^

A backend supplies what a campaign would otherwise restate for every simulator run: the
image, the packages, the environment, and how the simulator is started. Registered in the
``robovast.simulators`` entry-point group; implementation:
:mod:`robovast.common.simulators`. The user-facing side, the two shapes, and a worked
example are in :doc:`simulators`.

Two constraints that are not obvious from the base class:

**It must import without its simulator installed.** ``apply_backend`` runs in the
long-lived service process, which has no reason to carry a MuJoCo or an Isaac runtime.
A backend declares strings and container specs; anything genuinely needing the simulator
returns a ``ContainerSpec`` from ``input_files`` and runs *inside the simulator's image*.

**It can arrive through** ``plugins:``, but not via the driver's plugin-install phase.
That phase (``controller._install_plugins``) is deliberately ``add_to_path=False`` and in
any case runs long after the image and environment hooks. What makes a packaged backend
work is a separate, earlier install: ``ServiceBase._build_specs_for`` resolves the
campaign's ``plugins:`` *before* extracting the build specs, precisely because the
container plan depends on the backend. The ordinary answer is still an installed
distribution of the service environment, like ``robovast_nav``, or a ``.vast``-relative
file ref — a wheel per campaign is a real cost. See :doc:`simulators` for the three
options in preference order.

.. note::

   That two install sites decide this, and only one of them is documented where a backend
   author would look, is worth revisiting: whether a backend *should* be shippable per
   campaign is a design question, and the answer follows from call order rather than from a
   decision.

**Where it runs in composition.** ``apply_backend()`` is called once at the top of the
``execution`` extraction in ``generate_scenario_variations()``, so the container plan, the
image builds and the run environment all read one already-merged mapping instead of each
re-asking the backend and risking different answers. The campaign always wins: a backend
fills in keys the author left out and never overrides one they set.

.. _extending-input-generation:

Add Input Generator Plugin
^^^^^^^^^^^^^^^^^^^^^^^^^^

Input generators produce a campaign's **derived** inputs before it is composed — the mirror
image of postprocessing, at the other end of the campaign. They are declared as
:ref:`execution.generate <execution-generate>` and registered in the
``robovast.input_generators`` entry-point group. Implementation:
:mod:`robovast.common.input_generation`.

**Where it runs in composition.** ``run_input_generators()`` is called from
``generate_scenario_variations()`` *before* ``collect_filtered_files()``, and each entry's
outputs are appended to ``run_files``. That position is the whole design, and everything else
follows from it: the outputs reach ``hash_run_files()`` (so they enter the configuration
identity), ``prepare_campaign_configs()`` copies them into ``<campaign>/_config/``, and the
run container bind-mounts them at ``/config/<path>``. There is no second code path for
generated files anywhere downstream. A *per-configuration* artifact — one a variation
produces per cell — is staged at that same ``/config/<path>`` instead of the campaign's copy,
so a generator and a variation put a file in the same place and the campaign-wide one simply
loses the path when a cell owns it. It also means generation is **host-side, before
publication**, so the cluster gets the artifacts with no extra work.

**Generation vs. variation.** Both can produce artifacts, and the test for which you want is:
*does it produce configurations, or only files?* A generator produces files, once per
campaign. Something that multiplies the configuration set — one config per floorplan, with the
generated paths bound to scenario parameters — is a :ref:`variation <extending-variation>`
even when it also generates, because ``execution.generate`` has no way to emit configurations.

**Return value:** ``(success: bool, message: str)``, or ``None`` for success. Raising and
returning ``False`` are reported identically, so use whichever carries the better message.

**Reserved key.** ``out`` belongs to RoboVAST, not the plugin: it is validated, created as a
temporary directory, and swapped into place only on success. So outputs can be expanded into
``run_files`` without importing the plugin (which the isolated compose subprocess relies on),
and a half-written artifact can never be mistaken for a finished one.

**Staleness.** Declare what was read by calling ``write_manifest(out_dir, paths)``, which
writes ``.generated.json`` into the output directory; the next composition hashes those paths
and skips the generator when nothing moved, and when the image of the container it declares
still resolves to the same digest. Report the *real* set — for anything compiled from
a description that can reference others, that includes the transitive ones. A generator that
reports nothing is never cached, and a cached result is honored only while its outputs are
still on disk unchanged: staleness fails towards doing the work, never towards serving a stale
artifact.

**Creating an Input Generator:**

.. code-block:: python

    from robovast.common.input_generation import BaseInputGenerator, write_manifest


    class MyGenerator(BaseInputGenerator):
        """Compile <thing> into a campaign input."""

        #: Bump when the OUTPUT FORMAT changes, so an upgraded plugin regenerates
        #: even though none of its inputs moved.
        FORMAT_VERSION = 1

        @classmethod
        def check_parameters(cls, parameters):
            """Optional: refuse a parameter that cannot be right with ``CampaignConfigError``.

            Called before a container is asked for, and also where none is.
            """

        @classmethod
        def get_required_container(cls, parameters):
            """Optional: an aux image, when the tool is not installed alongside RoboVAST.

            Same contract as a variation's — a container in an aux pod (the campaign's
            during a run; one held by the container-exec manager when a preview
            composes), or an ephemeral ``docker run`` under ``vast configuration
            generate`` on a development machine. Reached via
            ``self.container_runner``,
            whose ``workspace`` is visible at the same path on both sides (use
            ``stage_for_container`` / ``collect_from_container``).
            """
            return None

        def __call__(self, vast_dir, out_dir, source=None, **params):
            sources = compile_thing(os.path.join(vast_dir, source), out_dir)
            write_manifest(out_dir, sources)
            return True, f"compiled {source}"

**Registration:**

.. code-block:: toml

    [tool.poetry.plugins."robovast.input_generators"]
    my_generator = "your_package.generators:MyGenerator"

A project can also skip packaging entirely and reference a local file:
``- ./tools/gen.py:MyGenerator: {out: files/thing}``.

**Usage in .vast config:**

.. code-block:: yaml

    execution:
      generate:
      - my_generator:
          out: files/thing
          source: things/input.yaml

.. note::

   The generator must be importable **by the process that composes the campaign**, which for
   a running service is ``vast serve`` — not the shell the user typed in. The unresolved-name
   error prints ``sys.prefix`` for exactly this reason. An aux container sidesteps the
   question entirely, which is the main argument for declaring one.

.. _extending-postprocessing:

Add Postprocessing Command Plugin
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A postprocessing step is something a campaign asks to *run* when it ends. It is not how a
recording becomes a table: the decoder builds tables from the campaign's records the first
time something names them (see :ref:`results-tables-build`), and a ``rosbags_*`` entry in the
postprocessing list only configures that. A step is for work the tables do not already do —
reading one table and writing another, calling an external tool, archiving. Steps run in the
service process, in the order listed, before the campaign-end pass builds the
tables the campaign declares.

**Contract.** A step is a class deriving from
:class:`~robovast.results_processing.postprocessing_plugins.BasePostprocessingPlugin`,
registered under the ``robovast.postprocessing_commands`` entry-point group, or named in the
``.vast`` as a local ``./path.py:Class`` file reference resolved against the ``.vast``'s
directory. An entry point that is not a class is skipped with a warning. ``__call__`` gets
``results_dir`` (the campaign directory), ``config_dir`` (the ``.vast``'s directory, for
relative paths) and the entry's own parameters as keyword arguments; ``force`` and ``debug``
are passed too when set, and ``should_stop`` (a predicate a long step polls to give up early)
only to a step whose signature accepts it — so take ``**kwargs``, or an unexpected argument
fails the step. Override
:meth:`~robovast.results_processing.postprocessing_plugins.BasePostprocessingPlugin.get_files_to_copy`
to have files the step needs copied into ``_config/``, where a re-run finds them.

**Return value:** ``(success: bool, message: str)``. A step may return a third value, a list
of **provenance entries**, one per file it produced: dicts with ``output``, ``sources`` (paths
relative to the directory holding the campaign), ``plugin`` and optional ``params``. They are
written to ``_transient/postprocessing.yaml``, the campaign's provenance record, and into the
campaign-level ``postprocessing_steps`` table beside one row per decoded table.

**What a step reads and hands over.** A step that measures names the tables it produces
(``outputs``) and returns their rows from
:meth:`~robovast.results_processing.postprocessing_plugins.BasePostprocessingPlugin.derive`,
a row per run naming it in ``config_name`` and ``run_id``. It is handed ``data`` -- the runs'
tables through ``robovast-data``, with what an earlier step of the same pass handed over
under its table's name, ``data.of_run(run)`` for one run, and ``data.report(line)`` to say
what it found into the batch's or the campaign's log -- the runs (each with ``config_name``,
``run_id`` and ``path``) and the ``.vast``'s directory, and reads nothing else and writes
nothing. A row names its run by text and an integer, and carries no ``batch``, ``batch_id`` or
``step``: a search's trace names its batch and step in them. The driver keeps the rows: a
search's batch as its trace, the campaign's end as each run's ``<table>.csv``, which *is* that
run's table (a run's ``*.csv`` or ``*.jsonl`` is a table named after the file's stem,
:mod:`robovast_decode.authored`), and is recorded as postprocessing's output. Only
postprocessing's own files are written over or removed: a run that recorded a file of that name
refuses the step, naming the file. A search's ``postprocessing:`` takes only such steps; ``vast
config validate`` refuses another. ``robovast_nav``'s ``nav2_bt_tree`` is the reference: it
reads ``nav2_behavior_tree`` and hands over ``nav2_behaviors``. A step that does other work --
calling an external tool, archiving -- implements ``__call__`` and runs at the campaign's end.

**Say which tables a step reads.** The class attribute ``tables`` names them -- or
:meth:`~robovast.results_processing.postprocessing_plugins.BasePostprocessingPlugin.tables_for`
when they depend on the entry's parameters. A search builds them for each batch's runs before
its ``search.postprocessing`` steps run, where the runs ran (Jobs on a cluster) or in worker
processes, so a step reads tables already built and what it costs per run does not grow with
the campaign. A step that leaves ``tables`` at ``None`` has every table the batch's runs'
records give built for it, and the batch's log names it.

**Creating a Postprocessing Plugin:**

.. code-block:: python

    from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin


    class GoalDistance(BasePostprocessingPlugin):
        """Hand over each run's final position as its ``goal_distance`` row."""

        tables = ("poses",)
        outputs = ("goal_distance",)

        def derive(self, data, runs, config_dir: str, frame: str = "base_link") -> dict:
            poses = data.table("poses", columns=["config_name", "run_id", "timestamp",
                                                 "frame", "position.x", "position.y"])
            poses = poses[poses["frame"] == frame].sort_values("timestamp")
            last = poses.groupby(["config_name", "run_id"], as_index=False).last()
            return {"goal_distance": last.rename(columns={"position.x": "x",
                                                          "position.y": "y"})[
                ["config_name", "run_id", "x", "y"]]}

**Register in pyproject.toml:**

.. code-block:: toml

    [tool.poetry.plugins."robovast.postprocessing_commands"]
    goal_distance = "your_package.postprocessing_plugins:GoalDistance"

**Usage in .vast config:**

.. code-block:: yaml

    results_processing:
      postprocessing:
        - goal_distance:
            frame: base_link
        # or, without packaging it:
        - ./analysis/goal_distance.py:GoalDistance

.. _extending-publication:

Add Publication Plugin
^^^^^^^^^^^^^^^^^^^^^^

Publication plugins package or distribute the results directory after
postprocessing.  They are plain callables (functions or class instances) that
operate on the full results directory.

**Return value:** A plugin must return ``(success: bool, message: str)``.

**Creating a Publication Plugin:**

.. code-block:: python

    from typing import Optional, Tuple

    def my_publication_plugin(
        results_dir: str,
        config_dir: str,
        destination: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Upload results to a remote storage location.

        Args:
            results_dir: Path to the results directory (parent of campaign directories).
            config_dir: Directory containing the .vast config file; relative
                paths should be resolved from here.
            destination: Remote destination URL or path.

        Returns:
            Tuple of (success, message).
        """
        import subprocess
        dest = destination or "s3://my-bucket/results/"

        result = subprocess.run(
            ["aws", "s3", "sync", results_dir, dest],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            return False, f"Upload failed: {result.stderr}"
        return True, f"Uploaded results to {dest}"

**Register in pyproject.toml:**

.. code-block:: toml

    [tool.poetry.plugins."robovast.publication_plugins"]
    my_publication_plugin = "your_package.publication_plugins:my_publication_plugin"

**Usage in .vast config:**

.. code-block:: yaml

    results_processing:
      publication:
        - my_publication_plugin:
            destination: s3://my-bucket/results/

Add Cluster Config Plugin
^^^^^^^^^^^^^^^^^^^^^^^^^

To add a new cluster configuration option for RoboVAST, create a class that inherits from `robovast.execution.cluster_config.base_config.BaseConfig`.
Register your cluster config in your `pyproject.toml` under `[tool.poetry.plugins."robovast.cluster_configs"]`. The key is the name used to select the configuration, and the value is the import path to your configuration class.

.. code-block:: toml

    [tool.poetry.plugins."robovast.cluster_configs"]
    "YourClusterConfig" = "robovast_<yourplugin>.your_cluster_config:YourClusterConfig"

To test your cluster configuration, call
:meth:`~robovast.execution.cluster_config.base_config.BaseConfig.prepare_setup_cluster`
with an output directory. It writes the files and the instructions for performing the setup
steps by hand, without applying anything. There is no CLI verb for it — ``vast cluster setup``
is the applying path.

**Staging for experiment-image builds.** A build's context (the project dir plus the
generated Dockerfile) is a scratch tree on the service's own disk, under the results root's
``_staged/image-builds/<build-id>/`` slot (``cluster_image_build.context_slot``, written by
``stage_context``). The build Job's init container fetches it from the service's data plane
with a token scoped to that slot (``pod_access``), so a cluster config contributes nothing
here: no storage backend and no credential reaches the Job, only a token that opens one
slot.

A staged context is deleted again when the build ends (``ClusterService`` calls its own
``discard_staged`` on the slot; ``cluster_image_build.staged_context_build_ids`` lists
what is still staged for the sweep of contexts whose Job is gone).

**Pod DNS for unresolvable hosts.** ``get_host_aliases()`` parses
``ROBOVAST_EXTRA_HOST_ALIASES`` (``<host>=<ip>``, comma-separated, grouped by IP into the
shape of the k8s field) and is spliced into the build Job
(``cluster_image_build.build_job_manifest``) and campaign Jobs
(``kubernetes_backend``). Override it if a deployment knows its aliases from somewhere
other than the environment. A malformed entry raises rather than being skipped: a dropped
alias reappears as an unexplained ``no such host`` inside a pod, far from its cause.

The boundary is worth keeping in mind when adding pod specs: ``hostAliases`` writes
``/etc/hosts`` **in the pod**, so it governs what the pod's own processes resolve — the
BuildKit push, or a node inside the scenario. The **image pull** is performed by the
node's container runtime *before* the pod exists, so no pod-level field can influence it;
that stays node configuration, exactly like registry TLS trust.

Add Share Provider Plugin
^^^^^^^^^^^^^^^^^^^^^^^^^

Share providers are discovered as **entry-point plugins** under the
``robovast.share_providers`` group.  They determine where a finished campaign is
uploaded (see :ref:`cluster-sharing`).  To add a new provider:

1. **Create a provider class** that inherits from
   :class:`~robovast.execution.share_providers.base.BaseShareProvider`
   and implements the three abstract methods:

   .. code-block:: python

      import os

      from robovast.execution.share_providers.base import (
          BaseShareProvider,
          StreamProgressReader,
          UploadProgressReader,
      )

      class MyShareProvider(BaseShareProvider):
          SHARE_TYPE = "myshare"

          def required_env_vars(self) -> dict[str, str]:
              return {
                  "ROBOVAST_SHARE_URL": "URL of the target folder",
                  "MY_SHARE_TOKEN":     "API token for the share service",
              }

          def build_pod_env(self) -> dict[str, str]:
              return {
                  "MY_SHARE_URL":   os.environ["ROBOVAST_SHARE_URL"],
                  "MY_SHARE_TOKEN": os.environ["MY_SHARE_TOKEN"],
              }

          def upload_archive(self, archive_path, object_name, progress_callback=None):
              total = os.path.getsize(archive_path)
              with open(archive_path, "rb") as fh:
                  body = UploadProgressReader(
                      fh, total, progress_callback=progress_callback)
                  ...  # PUT/stream `body` to the share, raising on failure

          def upload_archive_stream(self, fileobj, object_name, progress_callback=None):
              # The launch-time upload-to-share path: the campaign is tarred + gzipped
              # on the fly, so `fileobj` is a readable stream of UNKNOWN length. Use a
              # chunked/streaming transfer (no Content-Length) and wrap `fileobj` in
              # StreamProgressReader to report bytes-sent (total is 0/unknown).
              reader = StreamProgressReader(fileobj, progress_callback=progress_callback)
              ...  # stream `reader` to the share with chunked transfer, raising on failure

2. **Implement** both upload methods on
   :class:`~robovast.execution.share_providers.base.BaseShareProvider`.
   They run **in-process** in the driver (no sidecar, no subprocess) and read
   credentials from ``os.environ`` (populated by ``build_pod_env()``):

   * :meth:`~robovast.execution.share_providers.base.BaseShareProvider.upload_archive`
     uploads a local ``archive_path`` (the ``download_archive`` counterpart; known
     size, resumable). Wrap the body in
     :class:`~robovast.execution.share_providers.base.UploadProgressReader`.
   * :meth:`~robovast.execution.share_providers.base.BaseShareProvider.upload_archive_stream`
     uploads a **streamed** archive of unknown length (the launch-time
     upload-to-share, which never writes a ``tar.gz`` to disk — decisive for ~1TB
     campaigns). Use chunked transfer (no ``Content-Length``; resume is not
     available) and wrap the body in
     :class:`~robovast.execution.share_providers.base.StreamProgressReader`.

   Optionally override
   :meth:`~robovast.execution.share_providers.base.BaseShareProvider.verify_access`
   with a cheap authenticated check so a bad configuration fails the pre-flight
   credential check before any batches run.

   Raise :class:`~robovast.execution.share_providers.base.ShareError` for everything
   the remote or the configuration refuses, and put the setting to change in the
   message. The share step is best-effort — the campaign keeps its data and finishes
   either way — so that message is the whole report: it is what the campaign log
   shows, what ``share_error`` carries into the durable outcome, and what ``vast
   share`` prints. A ``ShareError`` is recorded without a stack trace for that
   reason, so a message that only quotes a status code leaves the reader with
   nothing to act on.

3. **Register the provider** in your package's ``pyproject.toml``:

   .. code-block:: toml

      [tool.poetry.plugins."robovast.share_providers"]
      myshare = "mypackage.myshare:MyShareProvider"

4. Re-install the package (``pip install -e .``) so the entry point is
   registered.

After that, ``ROBOVAST_SHARE_TYPE=myshare`` in ``.env`` will select your
provider automatically.

Share provider API reference
""""""""""""""""""""""""""""

.. autoclass:: robovast.execution.share_providers.base.BaseShareProvider
   :members:
   :undoc-members:

.. autoclass:: robovast.execution.share_providers.base.ShareError
   :members:

.. autoclass:: robovast.execution.share_providers.nextcloud.NextcloudShareProvider
   :members:

.. autoclass:: robovast.execution.share_providers.gcs.GcsShareProvider
   :members:

.. automodule:: robovast.execution.cluster_execution.in_pod_upload
   :members:


.. _add-mcp-plugin:

Add a MCP Plugin
^^^^^^^^^^^^^^^^

**Contribute data, not read tools.** A domain package (a robot type, a stack) makes its
results readable through core rather than through tools of its own. A per-domain read tool
is a second reader of facts the campaign's tables already hold: it drifts from the first, it exists
only where its package is installed, and every domain that adds one spends the tool budget
every client pays for. The seams that make a domain's facts readable everywhere:

* **A table that follows a contract.** A pose table that follows the
  :ref:`pose contract <pose-contract>` appears in ``pose_track_view`` with no registration.
  A measurement outside a contract is still a table, and its meaning goes into column notes.
* **Scene markers.** A variation's ``config_view_data`` places neutral markers (a planned
  path, goals, obstacles). The config view draws them, ``get_config_contribution`` serves them,
  ``get_track_deviation`` measures against a ``path`` marker, and ``draw_config`` draws them.
* **A config panel's** ``plot``. A package that renders a contributed file in the browser
  draws it for ``draw_config`` too (:ref:`web-ui-internals`).

An MCP plugin is for what these cannot carry, such as an *action* a domain offers.

Create a class with a ``name`` property and a ``register(mcp)`` method:

.. code-block:: python

   # my_package/mcp_plugin.py
   from fastmcp import FastMCP

   class MyMCPPlugin:
       @property
       def name(self) -> str:
           return "my_plugin"

       def register(self, mcp: FastMCP) -> None:
           @mcp.tool()
           def my_tool() -> str:
               """A custom tool."""
               return "hello"

Then register the class as an entry point in ``pyproject.toml``:

.. code-block:: toml

   [tool.poetry.plugins."robovast.mcp_plugins"]
   my_plugin = "my_package.mcp_plugin:MyMCPPlugin"

The plugin is picked up automatically the next time the server starts.

A tool need not catch what it cannot answer: whatever it raises reaches the caller as the
one error document (:ref:`mcp-errors`). Catch only an exception the tool turns into a
different answer.

A call the tool rejects — an unknown or missing argument — is answered with the arguments
the tool does take. Where a tool lacks an argument a caller will reach for on purpose,
declare why with :func:`robovast.mcp_server.lacks.lacks`, and the reason is added to that
answer instead of costing description tokens on every request:

.. code-block:: python

   from robovast.mcp_server.lacks import lacks

   @lacks(timeout="the bound follows from what is run")
   def my_tool(command: str = "") -> dict: ...

   @lacks("there is only one, and it belongs to the service")
   def stop_it() -> dict: ...

Where the plugin's tools answer a question an agent would otherwise put to a core tool,
give the class an
``instructions`` attribute: one short paragraph appended to the server's MCP
instructions, the only text a client shows before any tool is chosen. Core text names no
plugin tool, so the routing exists exactly where the plugin is installed. The server
refuses to start when the instructions with every plugin's paragraph exceed what a client
shows (:ref:`the instructions limit <mcp-instructions-limit>`); keep the paragraph to a sentence or two.


.. _extending-search-strategy:

Add Search Strategy Plugin
^^^^^^^^^^^^^^^^^^^^^^^^^^^

A search strategy drives the closed-loop search (see :doc:`search`): it proposes
parameter sets, is told their evaluations, and produces a final report. Strategies
are algorithm-agnostic and share one config schema; only the per-strategy
``strategy_parameters`` block differs.

Subclass ``robovast.search.strategy.SearchStrategy`` and implement the three
abstract methods. Optionally set ``PARAMS_MODEL`` to a Pydantic model — the
framework validates ``search.strategy_parameters`` against it and passes the
parsed object as ``params``:

.. code-block:: python

   from pydantic import BaseModel
   from robovast.search.strategy import SearchStrategy
   from robovast.search.types import ParamSet, SearchReport

   class MyParams(BaseModel):
       step: float = 0.1

   class MyStrategy(SearchStrategy):
       PARAMS_MODEL = MyParams  # optional; omit (None) for no parameters

       def ask(self, n: int) -> list[ParamSet]:
           """Propose n parameter sets (keys match search_space dims)."""
           ...

       def tell(self, evaluations) -> None:
           """Ingest the evaluations of the batch just run."""
           ...

       def report(self) -> SearchReport:
           """Return the deliverable (ranked best, archive, Pareto front)."""
           ...

``self.search_space``, ``self.objectives`` and the validated ``self.params`` are
available on the instance. For single-objective strategies, ``self.objective_value(ev)``
returns the sole objective sign-oriented so that **higher is always better**.

``DIMENSION_TYPES`` names the ``search_space`` types the strategy can search; it is every type
(``float``, ``int``, ``choice``, ``bool``) unless a strategy declares fewer. A dimension of any
other type is refused by name -- by ``vast configuration validate`` and again when the strategy is
built -- rather than met by the strategy mid-campaign.

A strategy that runs out of proposals by itself sets ``ENDS_ITSELF = True`` and answers its
``exhausted`` property True once it has proposed everything; the loop reads it after each batch is
told and ends the search with stop kind ``exhausted``. Such a search needs no ``budget`` or
``stopping``; any other is refused without one. When to stop otherwise is the controller's, not
the strategy's: ``budget`` and ``stopping`` are evaluated centrally for every strategy.

Register the class under ``robovast.search_strategies``; the key is the
``search.strategy`` name:

.. code-block:: toml

   [tool.poetry.plugins."robovast.search_strategies"]
   my_strategy = "your_package.strategies:MyStrategy"

A strategy can also be loaded from a **local file relative to the .vast** without
packaging, using ``strategy: ./search/my_strategy.py:MyStrategy`` (the same
``load_ref`` mechanism used for extractors and search postprocessing).


.. _extending-extractor:

Add Extractor Plugin
^^^^^^^^^^^^^^^^^^^^^

The *extractor* is the single, SUT-specific scoring step: it reads the rows the batch's
``search.postprocessing`` steps handed over for a parameter set's runs, beside its per-config
result directory, and returns named **objectives** (optimized)
and **measures** (quality-diversity behavior axes; ignored by non-QD strategies).
This is the one place system-under-test logic lives.

Subclass ``robovast.search.extractor.Extractor``. It is constructed with the
``extract.params`` from the ``.vast`` (so thresholds / column names can be swept
without editing code), and aggregation over the config's runs is its
responsibility:

.. code-block:: python

   from pathlib import Path
   from robovast.search.extractor import (Extractor, ExtractResult,
                                          completed_run_dirs)

   class MyExtract(Extractor):
       # __init__(self, **params) is inherited; params land on self.params
       requires_tables = ("metrics",)                   # no row for any run: NoSampleError

       def extract(self, config_dir: Path, rows) -> ExtractResult:
           runs = completed_run_dirs(config_dir)        # helper: finished runs
           metrics = rows["metrics"]                    # a row per run, named by run_id
           worst = metrics["max_tilt"].max()
           failures = sum(1 for r in runs if _failed(r))
           return ExtractResult(
               objectives={"failure_rate": failures / max(len(runs), 1)},
               measures={"max_tilt": worst},            # {} when unused
           )

``objectives`` and ``measures`` are named dicts, so single- and multi-objective
use the same shape. The framework records how many runs backed each result. Every
declared objective must be a finite number: a NaN, an infinity or a non-number is refused
when the result is read, naming the extractor and the configuration, because no strategy
can compare it.

``vast config validate`` refuses an extractor whose ``extract`` takes no ``rows``, or that
declares ``requires_run_files``, naming it. Register under ``robovast.extractors`` (referenced
by ``search.extract.plugin``), or load from a local file with
``extract.plugin: ./search/extract.py:MyExtract``:

.. code-block:: toml

   [tool.poetry.plugins."robovast.extractors"]
   my_extract = "your_package.extractors:MyExtract"

The extractor **reads** what a postprocessing step handed over (e.g. the ``metrics`` rows)
— it does not compute raw metrics itself. Pair it with a step (below) that hands those rows
over from raw artifacts: list it in ``search.postprocessing`` (run before extract) and/or in
``results_processing.postprocessing`` (analysis), so search and the analysis notebooks read
the same metrics. What a batch's steps handed over is kept as the search's trace
(``_search/``, read as ``search.<table>``); at the campaign's end the same step leaves each
run its own ``<table>.csv``. Postprocessing plugins load identically in both lists — by
entry-point name or a local ``./path.py:Class`` file reference.


.. _campaign-store:

Campaign Store
--------------

Every campaign — batch or search — is described by a single sqlite store,
``campaign.db`` (``robovast.common.store.STORE_FILENAME``), written at the
root of the campaign directory. It is the **single source of truth** the results
GUI reads, and the seam the service and web UI read and stream it through.

A campaign runs one or more **batches**: a batch-mode campaign (no ``search:``
block) has exactly one batch of the enumerated configs; a search campaign has one
batch per ask/tell round.

Schema
^^^^^^

``robovast.common.store.CampaignStore`` is a thin wrapper over eight tables: the six below, plus ``node`` (one row per
cluster node a job ran on, keyed by a hash of its name) and ``container_failure`` (one row per
container restart the runner saw under a job)::

    campaign (1) --< stage (search only) (1) --< batch (1) --< unit (one per param set / config) (1) --< run (one per repetition)
    campaign (1) --< job  (one per execution job)  ...............<  run (via run.job_id)

* **campaign** — ``mode`` (``batch``/``search``), ``config_dir`` (base directory
  against which ``visualization.results.explorer.notebooks`` notebooks resolve), ``config_json``
  (the full config), an opaque ``strategy_state`` blob for resumable
  strategies, and the campaign's **execution provenance**:
  ``robovast_version``, ``execution_type`` (``local``/``cluster``), ``image``,
  ``image_revision`` (the ``repo@sha256`` the runs actually used),
  ``execution_started_at``, ``elapsed_s``, plus ``execution_json`` holding the rest
  of ``_execution/execution.yaml``. Those are the fields one compares *across*
  campaigns, and the SQL interface can attach several campaigns at once — see
  :ref:`database-or-address-space`. They are written by ``record_execution`` once
  the backend has produced ``execution.yaml``, so they are NULL for a campaign that
  died before execution began. Note ``execution.yaml``'s own ``execution_time`` is a
  *start timestamp*, not a duration, hence the column name. What the campaign was
  **asked for** is not here: it lives in ``_execution/launch.yaml``, because the
  service can write that before the run starts while these columns can only be filled
  after it (see :ref:`the launch record <campaign-launch-record>`).
* **job** — one row per **execution job**, holding that job's ``sysinfo.yaml``
  verbatim in ``sysinfo_json``. It is a table rather than a column on ``run``
  because sysinfo is written by the *job*, the unit that ran on a host, and its run
  reaches it through the run dir's ``job`` symlink. ``job_dir`` is campaign-relative (``_jobs/batch-0/job-3``), or the
  run's own directory for an older layout that wrote sysinfo beside the run.
* **stage** — one stage of a search (:doc:`search`, "A search in stages"); a search without
  ``stages:`` has one, named ``search``. Every stage of the file has its row from launch, with
  ``outcome`` ``not_run`` until it starts, so a campaign that ends early records the stages that
  never ran. ``over_json`` and ``space_json`` are the dimensions it searched and their domains as
  searched, ``point_json`` the values it stood on for every other dimension, ``within`` and
  ``region_from_json`` the region it read. ``answer_json`` and ``region_json`` are what it
  selected and the region it left, with the rule that produced them -- or, on a stage whose
  condition failed, the rule and what it saw. ``stop_kind``/``stop_reason`` are what ended the
  stage, ``batches``/``evaluations``/``runs`` what it spent, ``definition_digest`` a hash of its
  resolved definition and of the point it stood on. A store from before schema 17 has its search
  campaigns migrated to one ``search`` stage holding every batch.
* **batch** — one ask/tell round (search), or the single batch (``idx=0``) of a
  batch-mode campaign. ``stage_id`` is the stage that proposed it (NULL in batch mode); ``idx``
  counts across the whole campaign, not per stage. ``asked`` is how many parameter sets the strategy proposed, and
  ``recalls_recorded`` is 1 on every batch whose recalled cells have rows (NULL on one
  written before schema 14). ``complete`` is 1 once every unit of the batch is recorded;
  NULL on a batch still running or interrupted, whose units are not what it ended with.
  For a batch written before schema 15 the migration sets it where the record decides it
  (:doc:`search`, "Surviving a service restart").
* **unit** — one evaluated parameter set (search) or one configuration (batch):
  the sampled ``params``, ``objectives``/``measures`` (JSON; ``{}`` for batch),
  and the ``result_dir``. ``n_samples`` and the aggregate ``status`` are roll-ups
  of the unit's ``run`` rows, kept for convenience. A search cell re-proposed after an
  earlier batch measured it is a ``recalled`` row whose ``recalled_from`` names the unit
  that measured it, with no outcome of its own.
* **run** — one repetition of a unit (schema v2+). Mirrors that run's
  ``test.xml``: ``status`` (``passed``/``failed``/``error``/``killed``/``invalid``/``unknown``),
  ``passed`` (0/1), ``errors``/``failures``/``tests``, ``duration_s``,
  ``start_time`` and ``failure_message``. ``run_id`` is the numeric run index
  within the config dir — so it is **not unique on its own**; ``config_name`` lives
  on ``unit``. ``job_id`` points at the job it ran in. A run whose ``test.xml`` is
  missing or unparseable is still recorded, as ``unknown`` — never dropped.

A search runs as a line of stages (:mod:`robovast.search.stages`; a search without
``stages:`` is one). ``CampaignController._run_search`` declares every stage's row, then for each
stage builds its strategy, stop conditions and repetition policy from the stage's
``SearchConfig`` -- its own dimensions, over their declared domains or the region it searches
within -- runs the ask/evaluate/tell loop, and applies its ``answer`` and ``region`` through
:mod:`robovast.search.chain` to its own cells. Each cell has two forms: the strategy proposes and
is told it over the stage's dimensions only, because strategies key their bookkeeping on
``ParamSet.id``, which is a hash of the values; composition, the ``unit`` row, the result
directory and recall use it over every dimension, completed with the point the stage stands on.
The evaluator scores every objective any stage reads, so a cell recalled by a later stage carries
that stage's objective, and ``unit.objective`` is the proposing stage's.

These rows are also a search's checkpoint: ``search.history.recorded_batches`` reads the
complete batches back into the ``ask``/``tell`` sequence a resumed strategy is re-driven
through (:doc:`search`, "Surviving a service restart"), and the live loop builds what it
tells from the same ``RecordedBatch`` type, so what a replay tells is what the live run told.
``search.history.unfinished_batch`` reads an incomplete last batch, which the loop's first
round finishes.

.. rubric:: Two definitions of the schema, on purpose

``_SCHEMA`` is the **full current layout**, applied in one step to a fresh database, so a
reader can see what a table looks like without replaying history. ``_MIGRATIONS`` is the
append-only ladder that upgrades an *existing* store; entry *i* takes ``user_version`` *i*
to *i+1* and is never edited once shipped, because some database on disk has already
applied it. Note migration 0→1 is a frozen copy of the v1 layout rather than ``_SCHEMA``
— reusing ``_SCHEMA`` there would jump an old store to the current tables and the later
``ALTER TABLE`` steps would then fail on columns that already exist.

Adding a column therefore means touching both, in the same position.
``test_fresh_and_migrated_schemas_match`` builds a store each way (from fresh, and from
every older ``user_version``) and compares the resulting ``sqlite_master`` column by
column, so the two cannot drift apart.

.. rubric:: Why ``run`` exists — the data-model layering

``run`` is the **operational source of truth for per-run outcomes**, and it is why
listing campaigns is cheap. ``test.xml`` (JUnit, one per run) is the runner's
on-disk contract; the controller already parses it at record time, so capturing a
``run`` row there is free. Pass/fail counts are then one ``GROUP BY status`` over
``run`` — no filesystem walk — and are available **live**, before postprocessing.
A SQL query sees the store as the ``campaign`` schema (``campaign.run``, ``campaign.job``, …;
:mod:`robovast_data.record`), read whole per query, so it sees a running campaign's latest
rows. The query-side ``runs`` table (:mod:`robovast_decode.runs`) and ``run_view``
(:mod:`robovast_data.views`) are the analytics-wide *views* over these rows, joining the job's
sysinfo and the unit's params as ``param_*`` columns; both are computed from ``campaign.db``
at query time rather than re-parsing every ``test.xml``. Per-run measurement data (poses,
logs, resource samples) stays in the run's records and is built into tables on first use —
``campaign.db`` remains the lightweight live store.

::

    test.xml         runner artifact (per run) — the on-disk contract
      -> captured live at record time (data already in hand)
    campaign.db.run  operational source of truth — queryable DURING the run
      -> read per query, joined with sysinfo and params
    runs / run_view  analytics-ready wide view (param_* columns, outcome) — DERIVED

.. note::

   Schema v1 stores (written before the ``run`` table) migrate forward on open to
   an empty ``run`` table.
   :func:`robovast.common.campaign_index.backfill_run_rows` fills them from disk
   ``test.xml``; the service does this lazily for finished campaigns, and the
   summary path falls back to the ``test.xml`` walk
   (:func:`~robovast.common.campaign_data.get_vast_configuration_info`) until it is
   backfilled, so counts are never under-reported.

Who writes it
^^^^^^^^^^^^^

* **The controller** (``robovast.execution.controller.CampaignController``) writes
  the store *live* for both modes as each batch is evaluated, so progress is
  queryable while a campaign runs. It owns the campaign id, the flat results
  layout (``<campaign>/<config>/<run>/``) and the batch loop; an
  :class:`~robovast.execution.backends.ExecutionBackend` (``KubernetesBackend``)
  only dispatches one batch's jobs.
* **The post-hoc indexer** ``robovast.common.campaign_index.build_campaign_store(campaign_dir)``
  reconstructs the same store by scanning a finished results tree (reusing the
  ``campaign_data`` readers). It is used for campaign dirs not produced by the
  controller — e.g. one unpacked from an archive somebody else made — and is idempotent
  (mtime-guarded; ``force=True`` to rebuild). Controller-written stores are left
  untouched. It has **no CLI entry point**, so a tree that has no store keeps none. The
  function itself is the register step of ``vast campaign import``: an archive somebody
  else produced usually has no store, and extraction alone leaves the campaign invisible
  to every store-driven view — which is what keeps the primitive alive, and out of a
  routine dead-code sweep.

Taking a campaign in
^^^^^^^^^^^^^^^^^^^^

``robovast.service.ingest`` owns both halves. :func:`~robovast.service.ingest.read_campaign_id`,
:func:`~robovast.service.ingest.claim_campaign_dir` and
:func:`~robovast.service.ingest.extract_archive` unpack an archive into a results root, as
separate steps so the importer can open the campaign's ``import.log`` once the directory is
claimed. The extraction confines every member to the campaign's own directory: an archive
is untrusted input, and a member that resolves to a sibling campaign -- through ``..``, a
symlink or a hard link -- fails the import naming the member rather than landing there.
Claiming also marks the directory as an import under way
(``_execution/importing.json``), and the importer clears the mark once the import has
concluded either way; :func:`~robovast.execution.status_recovery.reconstruct_status_from_disk`
reports a tree still carrying it as a failed import, ahead of the archived ``outcome.json``
that would otherwise describe the whole campaign over a partial tree.
:func:`~robovast.service.ingest.ingest_campaign` registers what came out and reports
**per stage** (``archive``, ``layout``, ``config``, ``completeness``, ``environment``,
``campaign_store``, ``tables``), since a campaign archive carries three version surfaces of its
own which can independently be older, newer, absent or corrupt: its **layout**, the ``.vast``'s
version and ``campaign.db``'s schema. This module re-implements none of their ladders -- it
runs the layout ladder, the config ladder is applied in memory and the store migrates on open
-- and reports what each did. The ``environment`` stage names what the
configuration needs that this deployment lacks -- variation types, postprocessing commands,
metadata processors and health checks not installed, ``./file.py:Class`` plugins not in the
archive, ``plugins:`` packages not installed -- and is degraded, never blocking: the
campaign lists without them, and only postprocessing and a re-run need them. The ``tables``
stage loads nothing: a table the archive carries is used where this decoder wrote it the same
way, and any other is built from the records the first time something names it. The stage
only says whether the records give any table at all.

.. rubric:: The archive layout

Everything in a campaign tree that carries no number of its own -- where its records sit, and
the formats of ``_execution/outcome.json``, ``launch.yaml``, ``execution.yaml`` and the other
records -- is versioned by one number, the **archive layout**
(:mod:`robovast.common.migrations.archive`). It is the single source of truth for those
formats: ``outcome.json`` carries no schema field of its own, because a field on ``Status``
would number one record and leave the others beside it unnumbered, and a record's format
changes by moving the layout with a step that rewrites it.

Both archive streams (:mod:`robovast.execution.campaign_archive`: the download and the
upload-to-share, on the service and on the cluster) add ``_execution/archive.json`` as they
write -- the layout, the robovast that wrote it, and the numbers of the surfaces that carry
their own -- and never copy a stamp already in the tree. The ``archive`` stage runs first,
because every other stage reads records whose paths and formats the layout decides:

* **no stamp** is layout 1, the first layout;
* **older** runs the steps in order over the extracted tree, then rewrites the stamp to the
  layout the tree is now at, with ``layout_from``;
* **newer** is ``newer``, not blocking, naming the layout and the robovast that wrote it;
* a stamp that states no layout, or a step that fails, **blocks**.

A step is ``migrate(campaign_dir) -> None`` and rewrites the tree in place; like a config step
it may not import the current model its record is read with. Layout 1 is the only layout so far,
so the ladder has no steps; ``src/robovast/common/migrations/README.md`` says how to add one.

Three entry points, one implementation: ``vast campaign import`` (locally, or streamed to a
reachable service), ``POST /campaigns/import`` behind the web UI's upload button, and the
``import_campaign`` MCP tool. Only the first two ever move bytes; both do it through the
archive side channel documented in :doc:`http_api`, and the import itself always takes a path
on the host that will hold the campaign.

Two refusals in ``read_campaign_id`` are load-bearing rather than defensive. The archive must
hold exactly **one** top-level entry, computed with a ``./`` root ignored -- reading the first
path segment literally makes ``tar czf x.tar.gz -C <results> .`` look like one entry named
``.``, which resolves to the results root, so a forced import would have deleted every
campaign to make room for itself. And that entry must satisfy
:func:`~robovast.common.execution.is_campaign_dir`, because the local listing and the delete
guard both filter on that shape: a differently-named directory would import, report every
stage ``ok``, and then be invisible and undeletable.

Store-driven results views
^^^^^^^^^^^^^^^^^^^^^^^^^^

The web UI's Results Explorer lists campaigns from the service's campaign listing and builds
each campaign's tree (campaign → *batch*, search only → config → run) from one query over
``run_view`` (``CAMPAIGN_RUNS_SQL`` in ``frontend/ui/src/lib/resultsTree.ts``). ``run_view`` is
computed from ``campaign.db``, so a campaign whose runs recorded nothing still lists them, and
the Run view's picker builds the same tree from the same rows. There is no filesystem walk or
depth-based heuristic.


.. _controller-control-interface:

Campaign state and control
--------------------------

A campaign is driven by a :class:`~robovast.execution.controller.CampaignController`
running **in the driving process** — the ``robovast-service``, one worker thread per
campaign. There is no
separate controller pod and no in-pod HTTP control channel: monitoring and control
are ordinary :class:`~robovast.service.interface.RobovastInterface` calls the
service answers directly, so the CLI, MCP and web UI all use one path.

Live state
^^^^^^^^^^

:class:`~robovast.execution.control_server.ControllerState` is the thread-safe
holder the controller **writes** and readers **snapshot**. The controller calls
``update`` / ``set_phase`` at each batch boundary; a reader takes a consistent
``snapshot`` (deep copy), which is exactly what ``get_status`` returns. The one
status model, :class:`~robovast.execution.control_server.Status`, is reused
verbatim by the interface, the MCP tools and the TS client.

Because the service drives many campaigns as threads in one process rather than one
pod each, per-campaign state is isolated explicitly: the container-runner factory is
a ``ContextVar``, ``controller.log`` is filtered to its worker thread, and each aux pod
/ result prefix is keyed by campaign id.

Status: phase and stage
^^^^^^^^^^^^^^^^^^^^^^^^^

``phase`` is an **open** string advanced through a documented vocabulary, with
``stage`` carrying finer markers so new states slot in without a schema change:

.. list-table::
   :header-rows: 1
   :widths: 20 80

   * - ``phase``
     - Meaning
   * - ``initializing``
     - Accepted: registered, listed, and addressable by id, with the service's pre-flight
       (project push, registry/base-image resolution) still to do. The first phase every
       campaign has, and the one that guarantees a caller can always find what it just
       started — see :ref:`a-started-campaign-is-findable`.
   * - ``building``
     - Building the experiment image (only when the ``.vast`` has a ``build:`` section).
   * - ``starting``
     - Image settled; handing off to the worker (campaign context, backend construction).
   * - ``plugin install``
     - Installing the declared ``plugins:`` (only when any are declared). ``pip``'s
       output streams live into ``_execution/plugin_install.log``.
   * - ``variation``
     - Expanding the config variations (batch mode); its log is ``variation.log``.
   * - ``running``
     - Batch loop executing.
   * - ``finishing``
     - Search stop condition met (or a ``stop`` was requested); winding down.
   * - ``sharing``
     - Streaming the raw pre-postprocessing archive to the configured share (only when
       ``upload_to_share`` was set).
   * - ``importing``
     - A campaign taken in from an archive or from the share, entering here and, when
       what arrived was raw, rolling straight on into ``postprocessing``. In the enum so
       that everything that knows "live" treats an import as work in progress.
   * - ``postprocessing``
     - Chained analysis postprocessing running in the service process: the campaign's own
       steps, then the campaign-end pass (the tables it declares, its health checks, its
       provenance record). See :ref:`cluster-postprocessing`.
   * - ``finished``
     - Done; every run's output is on the service's results volume. **A post-run step may still
       have failed:** the runs are the deliverable, so a failed upload-to-share or
       postprocessing keeps the phase ``finished`` and records the reason on
       ``share_error`` / ``postprocessing_error`` (durable, re-triggerable) rather than
       failing the campaign.
   * - ``failed``
     - The *runs* were aborted. ``stage``/``error`` say why (e.g. a bad ``config_filter``
       lists the available config names). Recorded to ``_execution/outcome.json`` so it
       is readable after the fact.
   * - ``stopped`` / ``crashed`` / ``unknown``
     - Terminal: cooperatively stopped; the driver died without recording an outcome; or
       (after a restart) not reconstructable from disk.

``phase_since`` records when the current phase was entered (and only moves on an actual
change, so a defensive re-set does not restart the clock). It exists because a phase name
alone cannot separate *slow* from *wedged*: an image build in progress and one that will
never finish both read ``building``. Readers render it as an age — the MCP status returns
``phase_age_s``, and the web UI's Campaigns page shows it beside the phase dot while a pre-run
phase is in effect, where there is no progress bar to watch instead.

.. _a-started-campaign-is-findable:

A started campaign is findable
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

**Invariant: from the moment the service accepts a campaign, its id resolves on every
read path** — ``get_status`` and ``list_campaigns`` (also the MCP's ``running_only`` filter). This is what
makes the standing advice ("a timed-out start is not a failed start; check, never retry")
actually true: retrying a start that in fact succeeded creates a second campaign, and the
only defense is that the first one can be found.

Two things back it. Registration happens *before* the slow work — ``create_campaign``
records the campaign in the service's registry and returns, and the driver builds the image —
so the campaign is live from ``t=0`` rather than from whenever its results directory
appears (see :ref:`campaign-building-phase`). ``list_campaigns`` unions that registry into
its id set beside the disk scan, so a campaign is listed for the whole length of its
pre-flight — without that it would be registered and addressable by id, but undiscoverable
by anyone who did not already know the id, which is precisely the caller whose start
response was lost.

.. _campaign-discovery:

Discovering campaigns across a service restart
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``list_campaigns`` builds its id set from two sources: the results root on disk, and the
in-memory registry of what is being driven.
The first is what survives the process, and it is the whole picture — a campaign is a
directory under ``<results_root>/<campaign_id>/`` on the service's results volume, so a
service that restarts finds every campaign from every previous life by the same
``iterdir``. There is no
second home to enumerate and no index of campaigns to keep in step with the tree.

That is also what makes the records cheap to read. ``_summary_for``, ``_started_at_for``,
``_description_for`` and ``_status_from_disk`` all resolve the campaign through one seam,
``campaign_dir``, and read ``campaign.db`` and ``_execution/outcome.json`` from it as
local files — no fetch, no per-row round trip on a listing, and nothing that can be
reachable for one reader and not another.

The order is computed over every id **before** the page is cut, so each sort key has to be
answerable without building a summary per campaign: the recency keys come from the memoized
``_started_at_for`` / ``_finished_at_for``, and ``sort="size"`` from ``_results_bytes_for``,
which reads the same ``outcome.json`` figure the row shows and memoizes it — ``None``
included — once a terminal record says it. Only the page's own campaigns get a
``_summary_for``.

.. _campaign-building-phase:

A campaign waits for its image; the request does not
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``create_campaign`` is fire-and-forget, so the image build runs on the campaign's worker,
not on the caller's thread. Awaiting it inline meant a cluster start for a project with a
``build:`` section died on the HTTP client's 30 s read timeout **while the server kept
going and the campaign succeeded** — a reported failure for work that worked — and, since
the campaign was created only after the build, none of that work was observable while it
ran.

What the caller gets instead: the campaign id immediately, and a campaign in phase
``building`` whose ``stage`` reads ``waiting for image <tag>``. ``list_campaigns(running_only=True)``
needed no change for it to appear there — a building campaign is a campaign, and the
listing already unions the in-memory registry. (Teaching that tool to enumerate *builds*
would have needed a listing endpoint that does not exist, returned entries that are not
campaigns, and created a second in-flight registry to keep consistent with the first.)

Builds are **shared** — ``build_hash`` is content-addressed over the spec and context, so
two campaigns needing the same image both wait on one build. Two consequences:

* The phase means *waiting for* its image, not *performing* the build; otherwise two
  campaigns each appear to be building the same one. The ``stage`` and the ``build.log``
  header both say so.
* Stopping a building campaign **detaches** it. ``_await_build_image`` raises
  ``CampaignStopped`` and touches neither the build Job nor the local build thread: a
  sibling may be waiting on that build, and the image is a cache entry rather than this
  campaign's property. Nothing cancels a build — the cluster teardown is label-scoped
  to ``jobgroup=scenario-runs`` and cannot reach a ``jobgroup=image-builds`` Job, and the
  local ``docker rm -f robovast`` cannot reach a ``buildx`` thread — and it must stay that
  way.

One wait loop: ``_await_build_image`` drives ``get_image_build_status``
and ``get_image_build_log``, which are interface operations each transport implements, so
the in-cluster BuildKit Job is waited on by the base's code rather than by a loop of
``ClusterService``'s own.

The loop also **tees the build log into the campaign's own** ``_execution/build.log``,
which ``INFRA_PHASES`` serves as a leading ``BUILD`` section (see :ref:`the MCP build workflow <mcp-build-phase>`). That
is the campaign's only durable record of the image it ran on: the live source dies with
the build, since a build Job is reaped at ``ttlSecondsAfterFinished``, and a failed build
is exactly when someone comes looking. It is also why
``controller._record_controller_outcome`` uploads ``build.log`` alongside ``outcome.json``
— a campaign that died waiting for its image never reaches ``finalize_campaign`` at all.

A failed build is therefore an inspectable ``failed`` campaign — reason in its status,
output in its own log — rather than a 500 and no campaign.
Building is part of the campaign's driven work, not a precondition of its existence.

Control operations
^^^^^^^^^^^^^^^^^^^

* ``stop`` (``client.stop``) — sets a cooperative flag on the campaign's
  ``ControllerState`` (``request_stop``); in the service this is a direct in-process call.
  Every wait the campaign's thread sits in ends on that flag (``wait_for_stop``), and
  every boundary between two steps gives up on it (``raise_if_stopped``), so the phase a
  campaign happens to be in does not decide how long the stop takes. Which work a stop
  lands on, and what each one leaves behind, is the
  :ref:`per-phase table <stopping-a-campaign>` in :doc:`architecture`.
* ``get_campaign_logs`` — serves the campaign's infrastructure log as rows after a cursor,
  read from the phase files under ``_execution/`` on the service's results volume while the
  campaign runs and after (:mod:`robovast.service.campaign_log`); ``phase``, ``min_level``
  and ``grep`` are applied in the read. The web UI and ``vast campaign log --follow`` read
  the same rows over its SSE stream; ``vast … monitor`` renders live status from
  ``get_status``.
* ``upload_to_share`` (launch flag on ``create_campaign``) — when set, the driver
  streams a raw, pre-postprocessing archive of the campaign to the configured share
  the moment the runs finish, *before* analysis postprocessing. A share failure never
  loses the campaign: it stays ``finished`` and the reason is recorded on
  ``share_error`` (durable). The backend streams it to the share provider with no on-disk
  copy. The download counterpart is the ``/data/campaigns/{id}/archive``
  stream (the campaign as the service holds it, tarred on the fly off the results volume).
* ``run_share`` (``client.run_share``) — re-triggers the upload-to-share on a finished
  campaign, from the stored campaign alone (works after a service restart, no live
  entry). The provider comes from the environment, so adjusting ``ROBOVAST_SHARE_TYPE``
  and re-triggering uploads to a different destination. Mirrors ``run_postprocessing``.

API reference
^^^^^^^^^^^^^

.. automodule:: robovast.execution.control_server
   :members: Status, ControllerState
   :undoc-members:


.. _cluster-resource-resolution:

Per-Cluster Resource Resolution
-------------------------------

The resolution logic for per-cluster resources (the ``{context-name: value}``
mappings documented under *Per-Cluster Resource Limits* in
:doc:`cluster_execution`) lives in :mod:`robovast.execution.cluster_execution.cluster_context`:

.. automodule:: robovast.execution.cluster_execution.cluster_context
   :members: get_active_kube_context, list_all_contexts, resolve_resource_value,
             resolve_resources
   :undoc-members:


.. _admission-internals:

Job admission internals
-----------------------

User-facing behaviour is in :doc:`cluster_execution`; this is the machinery
behind it.

**RoboVAST admits its own jobs.** A campaign's Jobs are created by
:class:`~robovast.execution.cluster_execution.node_admission.AdmissionController`,
one at a time, each only once the cluster has room for it — so nothing is ever
submitted to a queue and left to wait. Every run is its own Job, so a
typical campaign's plan is upwards of a thousand Jobs, and none is created before
the cluster can hold it.

**Why creation is the admission point.** A Job's ``spec.template`` is immutable:
patching it is rejected, so the request a Job is created with is permanent and
anything that wants to size a Job per node has to decide before it exists. Holding
the plan in RoboVAST's own store and creating on admit makes that immutability
irrelevant rather than something to work around.

**Ordering is a property of the queue, not of thread scheduling.** One global
queue drains in ``(priority, campaign rank, campaign start)`` order, and any campaign thread that
wakes drains it — so an older campaign's *later* batch still outranks a younger
campaign's first, which submission order alone would get backwards. A search
submits its batches one after another, so ordering by submission time makes an
older campaign look younger with every batch and the two take turns instead of
the older one finishing.

**Capacity, and the double-counting hazard.** Free capacity is
``allocatable − committed requests − headroom``, **per node** — a pod runs on one
machine, so a cluster-wide figure cannot see fragmentation and admitting against it
is how jobs end up ``Unschedulable`` while the cluster reports room. A Job created
moments ago has no pod bound yet, so the next measurement cannot see its requests;
handing the same cores out twice is exactly the over-admission this has to avoid.
The controller keeps an in-flight ledger and stops subtracting a reservation the
instant the measurement starts counting the real pod, which needs no timer and
leaves no window where the same cores are counted twice or not at all.

**A pin narrows, and only a probe claims its node.** A ``WorkItem`` may carry a
``pin`` (the one node id it may use) and an ``accepts_node`` gate (whether its owner's
work may go to a node yet); ``may_use`` requires both, and a pinned item never takes a
node without an identity label. Two kinds of work are pinned. A calibration probe is
pinned to the node it measures and, when it does not fit, **claims** that node for the
rest of the drain pass, so smaller lower-ranked work cannot keep taking the room it is
waiting for. A campaign confined with ``execution.kubernetes.jobs.node`` is pinned to
its node with ``reserves=False``: it always has another job queued, so a claim would
renew every pass for its whole life and shut every lower-ranked campaign out of that
node. It waits for room like any other work, and ``preflight`` judges it against its own
node's capacity instead, since no claim stands behind it. The alias is resolved inside
the job node pool before a Job of the campaign exists, and ``_pin`` falls back to the
campaign's node wherever the queue granted none. Postprocessing is not confined.

**Waiting for capacity is not a failure, and is not a stall.** A job that has not
been created yet is ``PLANNED`` in the controller — a fact it holds, not something
inferred from a pod. ``list_campaign_jobs`` reports it ``waiting``; the no-progress
deadline is suppressed while a batch is entirely queued, because that deadline is a
per-*run* budget and no run of the campaign is running. Getting this wrong is what
made a healthy third campaign report as wedged behind two others.

.. _web-ui-internals:

Web UI internals
----------------

The web frontend (user guide: :ref:`web_ui`) is a **plain Vite + React + TypeScript
app** (MUI + `TanStack Query <https://tanstack.com/query>`_) living at
``frontend/ui/``. It has its own ``package.json`` / ``node_modules`` and is
independent of the Python build; ``npm run build`` emits ``frontend/ui/dist``.

It is deliberately **not** a plugin framework or a shared UI shell — most of what a
bespoke shell would provide maps to stable, widely-used OSS (server-state polling →
TanStack Query, charts → Plotly, forms → Monaco/rjsf), so the app is an ordinary
React app that reuses those libraries directly.

**Thin client of the interface.** All service access goes through one seam,
``frontend/ui/src/lib/robovastClient.ts``, which mirrors
:class:`robovast.service.interface.RobovastInterface` — the ``Routes`` paths and the
request/response models (including :class:`~robovast.execution.control_server.Status`)
— **1:1**, exactly as the Python ``HTTPTransport`` does. When the interface changes,
update this file. Pages call the client via TanStack Query (``refetchInterval`` drives
the Campaigns page's live polling; mutations drive create/stop). Pages:
``pages/Monitor.tsx`` (the Campaigns page, which holds the launch bar),
``pages/config/ConfigPage.tsx``, ``pages/results/ResultsPage.tsx`` and
``pages/admin/AdminPage.tsx``, sharing ``components/StatusView.tsx`` for the live
``Status`` render.

**Two things on the Admin page are worth knowing before changing them.**

``NavTopic.footer`` renders a topic at the foot of the sidebar rather than in the main
list, and Admin is the only user of it: it is about the *service*, so it belongs beside the
usage meters reporting that same service, and listing it with Campaigns and Results would
rank it as their peer. It is a field on the one ``TOPICS`` declaration in ``App.tsx``
rather than a second prop, so navigation still resolves from one source and ``hashNav``
needs no change — a leaf topic already falls out of the existing grammar.

``components/LogPanel.tsx`` renders the one text log, the service's own, on the Admin page.
It is its own module rather than part of ``StatusView.tsx``: reaching it through there would
drag ``BatchObjectiveChart``, ``DetailsBox`` and the ETA maths into a lazily-loaded page that
needs none of them. It is a ``fetch(offset) -> LogChunk`` behind one SSE loop. A campaign's
log and a job's are rows, not text, and are rendered by
``components/runLog/RunLogView.tsx`` -- the viewer the ``run_log`` table uses -- fed by
``useCampaignLogStream`` and ``useJobLogStream``, which follow the newest row as it arrives.
Both streams are one server-side loop, ``_sse_rows_stream`` in ``service/app.py``, over the
pull their endpoint serves: frames of rows with the cursor as the event id, a wait on the
files between reads, ``eof`` when the log is over. The campaign log's viewer maps the row's
phase onto the view's container column and its logger onto the node column, and names the
facets accordingly (``facetTitles``).

**A log panel is a tail, and both ends of it are bounded.** The service log's ring is
bounded on the server, and the pane it is read through is a few hundred pixels tall — so
the stream serves an over-long frame from its end (``_sse_log_frame_cap`` in
``service/app.py``, which leaves a note naming ``vast service log`` for the whole thing),
and the panel keeps only a bounded tail of what it has received (``trimHead``). The second
bound is not about memory: the body is rebuilt from the whole buffer on every delta, so an
unbounded one re-renders a span per line of the entire log twice a second. Dropping the
head costs the offset protocol nothing — ``next_offset`` is where the *log* continues, not
how much was sent — so a resumed connection still resumes at the right byte. The row
viewers bound themselves the other way: they keep the newest ``MAX_LIVE_ROWS`` and say how
many older rows they dropped.

An open stream with nothing in it is ambiguous, and the panel must not resolve it by
guessing: these servers flush the response headers before their first pull, and that pull is
network I/O. So ``useLiveStream`` reports ``received`` — whether a frame has actually
arrived, a delta or the ``heartbeat`` that means "read it, there was nothing" — and only
then does the panel call the log empty rather than still loading (``logFooter``).

The usage recording and the service-log ring both live in the **serving layer**
(``service/app.py`` and ``service/service_log.py``), not on ``RobovastInterface``. The
precedent is ``_sse_campaign_list`` and ``/healthz``: they describe the process that is
serving rather than the campaigns it drives, and there is nothing a transport would
implement differently. The usage ring is per-app (on ``app.state``) so two apps built in one
process record separately; the log ring is process-global, because a logging handler cannot
sensibly be otherwise.

**The service serves the SPA.** :func:`robovast.service.app.build_app` mounts
``frontend/ui/dist`` at ``/`` (``_mount_ui`` / ``_ui_dist``) **after** registering the API
routes, so the interface routes win and the SPA is served from everything else. The
UI is therefore same-origin with the API (no CORS in production) and **starts with the
service**. The build location is ``frontend/ui/dist`` relative to the repo, overridable with
``ROBOVAST_UI_DIST``; package the built assets into the service/controller image so the
in-cluster service ships the UI. If no build is present the service runs API-only.

**The bundle ships compressed.** ``npm run build`` writes a ``.br`` and a ``.gz`` beside each
emitted text file of 1 KiB or more (``frontend/ui/precompress.ts``, a Vite plugin), and the
mount serves the one the request's ``Accept-Encoding`` admits, Brotli first, with
``Content-Encoding`` and ``Vary: Accept-Encoding``; a client that accepts neither gets the
original. Each coding is its own representation with its own ``ETag``, so the cache headers
above hold for all three. Compressing once per build rather than per request keeps the
work off the control plane's event loop, and serves the same bytes whether the service is
reached directly or through the cluster's front (:doc:`deployment`, "What runs in the
service pod"), which passes an already-encoded response through.

**Dev loop.** ``cd frontend/ui && npm run dev`` runs Vite (:5173) and proxies the API path
prefixes to a running ``vast serve`` (``ROBOVAST_SERVICE_URL`` to retarget), keeping the
browser same-origin for hot-reload development.

**Phones: two questions, one hook.** ``lib/compact.ts``'s ``useCompact()`` answers whether the
screen is *compact* (below 600 px wide, or 500 high) and whether the pointer is *coarse*, and the
two are kept apart on purpose: compactness decides layout (the overlay sidebar behind the app
bar in ``App.tsx``, wrapping rows, stacked columns), coarseness decides touch (sizes and taps).
Touch sizes are the theme's (``theme.ts``): under ``@media (pointer: coarse)`` buttons, tabs, list
entries and text fields are at least 44 px, and chips, checkboxes, switches and radios grow an
invisible 44 px hit area instead of their drawing; tooltips open on a tap. A component whose own
``sx`` sets a smaller ``minHeight`` would override that, so it uses ``denseHeight(px)``. A page
that fills the screen reads its height from ``--page-height``, which ``App`` sets for the shell it
draws. The run view on a compact screen is ``PanelHost``'s ``StackedPanels``: the pure
``lib/panels/stackedLayout.ts`` reads the declared specs as a stage, edge bars and tabs, and the
``.vast`` keeps one layout.

**The installable app.** ``frontend/ui/pwa.ts`` is a build-only Vite plugin that emits the web app
manifest (colours from ``colors.ts``), the icons, and ``sw.js``, built from ``src/sw/worker.ts``
with esbuild and the precache list and build id written in. The icons are the one part the build
cannot draw itself, having no SVG renderer: ``npm run icons`` (``icons/render.ts``) renders them
from ``public/favicon.svg`` with Playwright's Chromium into ``frontend/ui/icons/``, beside a
fingerprint of the mark, ground and sizes they were drawn from, and they are committed. The build
recomputes the fingerprint and refuses to run when it differs (``readIcons``), so a changed mark
cannot ship stale icons. The plugin also adds the page's manifest link (with credentials, so the
sign-in gate needs no exception) and the iOS tags. The precache list is the entry chunk, its static
imports and their CSS, from the bundle itself (``shellFiles``). The worker's policy is
``src/sw/shell.ts``, pure and tested: only a listed GET is served from the cache, page loads go to
the network with an offline page as the fallback, nothing else reaches ``respondWith``, and a new
build's worker deletes every cache that is not its own. The build id the plugin writes in is a
hash of the worker's code and of every cached URL with its bytes (``buildWorker``): the manifest and
the icons keep their names from build to build, so a build that changes only them is a new worker too. ``worker.ts`` needs a worker's globals, so
``tsconfig.json`` leaves it out and ``tsconfig.sw.json`` checks it (``npm run lint`` and
``build`` run both). ``lib/appInstall.ts`` registers it in a secure context in a production build
and keeps the state Admin reports; ``lib/browserNotify.ts`` posts through its registration when
there is one. The file names both sides use are ``lib/pwaFiles.ts``.

**The phone rig.** ``npm run e2e`` (``frontend/ui/e2e/``) is not a test suite and is not part of
``npm test``: it serves a built ``dist/``, answers the API from fixtures, and drives Playwright's
Chromium through every page with phone profiles and a desktop, reporting pages wider than their
viewport and targets a finger cannot hit in a 44 px square. ``--touch``/``--mouse`` script the 3D
scene, ``--pwa`` checks the app against a stand-in service with the sign-in gate (and
``--pwa-next`` a second build taking over), and ``--strict`` fails on any of it. Run it before and
after a layout change with ``--dist`` pointing at each build.

.. _web-ui-hash-grammar:

**Navigation is the URL hash, and nothing else holds it.** ``frontend/ui/src/lib/hashNav.ts``
is the whole grammar — pure, React-free, and the only place a hash is parsed or spelled::

   #/<topic>                                     a leaf topic (Config)
   #/<topic>/<view>[/<campaign>]                 a topic with views (Results)
   #/results/<view>/<campaign>/<config>[/<run>]  ...down to one node of that campaign
   #/results/<view>/<campaign>?batch=<i>         ...a search campaign's round
   #/results/explorer/<campaign>/…?tab=<name>    ...and which of its notebook tabs
   #/config/campaign/<campaign>                  the frozen ``_config/`` of one campaign
   #/execution?import=<search>                    the campaign view, share-import dialog on <search>

``navFromHash`` parses into ``Nav``; ``hashFor`` spells one back; ``nextNav`` is the transition
behind a sidebar click. Three rules live there rather than in a page, and each is pinned by
``hashNav.test.ts``:

The last form is the odd one out and says so in its own comment: ``?import=`` is a *request
carried by a link*, not an address. It is parsed for the ``execution`` topic **only** — every
page stays mounted (``KeepAlive``), so a ``#/config?import=x`` that resolved would have the
campaign view open a dialog over a page nobody is looking at, whereas a ``?tab=`` a view
ignores is simply inert. The campaign view clears it once taken, so the address stops
claiming a dialog that has been closed. It is also the one URL form with a reader outside the
browser: ``vast share import`` parses the same fragment (``share_cli.campaign_from_ui_link``),
parse-only, so the copy button produces something that works in both places a campaign is
imported.

* **The node address is positional**, matching the on-disk and ``/results`` spelling of a run
  (:ref:`file-address-space`) rather than inventing ``cfg``/``run`` markers. ``ResultsSel`` is a
  discriminated union over the four tree levels, so a config name *and* a batch index cannot both
  be held — an impossible URL is not representable rather than forbidden in prose.
* **A view's hash carries only what that view acts on.** ``hashFor`` gives the Explorer the whole
  selection plus its tab, the Run view a run-level selection only (it cannot replay a batch or a
  config), and the Data browser the campaign alone. A hash is a view's address, not a store for
  state the view ignores.
* **``configCampaignId`` is dropped by every transition.** A campaign's frozen config is reachable
  only from its card, and that guarantee *is* ``nextNav`` dropping the field — a mistake there does
  not misplace a view, it exposes one.

App owns the ``Nav`` state and writes the hash two ways, and the difference is load-bearing:
``select`` assigns ``location.hash`` (**pushes** a history entry, as do the cross-page jumps in
``lib/nav.ts``), while ``setResults`` uses ``replaceState`` — a selection made *inside* a view must
not cost a Back press. It is guarded on ``hashFor(next) === hashFor(nav)``, which is total by
construction and cannot go stale as ``Nav`` grows a field.

Turning a selection into the tree's node id, and back, is ``resultsTree.ts``'s
``selectionNodeId`` / ``selectionOf``, beside the id builders themselves — the URL is a *third*
builder of node ids, so it must not spell one itself. ``resolveSelection`` answers "does this
campaign have this node, and which round is it in" from the rows the tree already loaded; because
a finished campaign's runs are fixed, it is a ``useMemo`` and not a watcher. The Explorer resolves
through ``resolveLoadedSelection``, which takes the address as given until the rows have arrived:
resolved against no rows, every config and run of a link would be the campaign node, and the view
writes its selection back.

.. _frontend-tests:

**Saying something short-lived: useToasts.** ``frontend/ui/src/components/ToastProvider.tsx``
is the app-wide way to state a passing fact — mounted once in ``main.tsx``, used as
``const { notify } = useToasts()``. It is the sibling of ``DialogProvider``: that one asks a
question and blocks on the answer, this one states a fact and gets out of the way. Three rules
travel with it.

*A failure stays longer.* The ``Severity`` union in ``lib/toasts.ts`` has an ``error`` member
held for ``ERROR_DURATION_MS`` rather than the passing notice's clock, because a refusal or an
error carries backend text worth reading twice; hovering holds it for as long as the reader
needs.

*It is not a notifier.* The provider draws a rectangle and nothing else. A caller that also
wants an OS-level notification — the campaign lifecycle watcher in ``CampaignStreamProvider``,
and the upgrade handover in ``AdminPage`` — calls ``lib/browserNotify.post`` itself, beside its
``notify``. That keeps the Notification API out of a React component, and out of a flag threaded
through the queue that only some callers would set. ``post`` enforces its own preconditions,
including that the tab is actually hidden, so a later caller cannot forget them.

Both callers have the same shape, which is what the sink is for: work that **outlives the view
that started it**. A campaign runs on the service; a service roll keeps polling from a
``KeepAlive``-mounted Admin page. In each case the thing that finishes has no reason to expect
the user to still be looking at the page that started it.

*The opt-in is asked once, in context.* ``components/NotificationAsk.tsx`` is a banner above
every view, raised the first time ``useCampaignStream`` shows a running campaign and
``browserNotify.shouldAsk()`` is still true — a permission ask needs a reason on screen, and
arriving is not one. It is deliberately not a toast: a toast clears itself after ten seconds by
contract, and an ask nobody was looking at would be spent for nothing. Either button stores an
answer (``setOptedIn``), which is what makes the key in ``lib/browserNotify.ts`` three-state —
absent means *never asked*, and a decline that stored nothing would be re-asked on every
campaign. The standing switch lives in ``AdminPage``'s **This browser** paper; it is kept out of
``ServiceConfigPanel`` on purpose, since that panel reports one shared service environment and
this preference is per browser on an instance several people share.

The prompt itself can only be raised from a real click: Firefox and Safari resolve a
gesture-less ``requestPermission()`` to ``default`` without ever showing it. That constraint is
what shapes both surfaces — the banner exists to produce the click, and the Admin control is a
switch rather than a setting read at start-up.

*It is not a route to ntfy.* Campaign lifecycle already reaches a phone from the server
(``robovast.execution.notify``), once per campaign. Fanning out from the browser would send one
push per open tab and would put the ntfy token in the client.

The queue itself (``lib/toasts.ts``) and the phase diff behind the lifecycle notices
(``lib/campaignEvents.ts``) are pure and unit-tested; the provider around them is not. Note
that remote panels (``frontend/panel-kit/``) share only ``react``/``react-dom`` with the host,
so a federated panel **cannot** reach this context — one that needs it must be handed a builtin.

**Frontend tests stay minimal.** ``npm run test`` runs `vitest
<https://vitest.dev>`_ over the pure modules in ``frontend/ui/src/lib/`` — and nothing else.
The checks that matter most here are still ``npm run lint`` (``tsc --noEmit``) and
``npm run build``; a spec is the exception, not the habit.

A spec earns its place only where the logic is non-obvious and regression-prone **and**
checking it by hand means clicking through the UI: node-id and route stability, grouping,
rollups, formatting. ``src/lib/resultsTree.test.ts`` is the model — the Results tree's node
ids are a contract between two components that build them independently (the tree renders
them, the Run view reconstructs one to highlight the current run), so a drift shows up only
as "the picker stopped opening on the selected run", which no compiler catches.

What not to do, because each of these costs far more than it protects here:

* no component or DOM tests, no ``jsdom``, no ``@testing-library``, no snapshots of rendered
  output — the UI is a **thin client** of :class:`~robovast.service.interface.RobovastInterface`,
  so behaviour belongs in the Python tests, which is where it is enforced;
* no network mocking — if a test needs the service, it is testing the service;
* nothing ``tsc`` already proves (a required field being present, a union being exhaustive);
* no test framework stack beyond vitest's defaults over the existing ``vite.config.ts`` (which
  is also where the ``@`` alias comes from, so a spec needs no path config of its own).

Note that CI does not build ``frontend/ui`` at all, so these run locally and in agent
sessions rather than as a gate — another reason to keep them few and fast. They are ``npm run
test`` inside ``frontend/ui``; the Python suite is ``make test`` at the repo root (or ``make
test-<subtree>``, e.g. ``make test-service``, to re-run only what you are editing). CI calls
``make test`` too, so the command a developer runs and the one that gates a merge cannot
drift apart.

The Python suite needs no database server. SQL is answered in-process by DuckDB over a
campaign directory, so a test that queries builds one under its temporary directory — a
``campaign.db`` written with the store's own schema and the recordings of the
``tests/robovast_decode/fixtures/nav_run`` fixture (``make_campaign`` in
``tests/robovast_decode/conftest.py``, ``write_store`` in ``tests/robovast_data/conftest.py``)
— and its tables are built into that directory's ``.cache/`` like any campaign's.

**One colour scheme.** Every colour the UI paints that is not a one-off comes from
``frontend/ui/src/colors.ts``. A ``Style`` object holds them; ``buildTheme(style)`` in
``src/theme.ts`` maps one onto MUI's palette roles, so a component reaching for
``'primary.main'`` or ``'error.main'`` resolves there. The module keeps four groups apart
deliberately, because which group a colour is in decides whether it may move when the brand does:

* **surface** — the ground, a neutral dark grey, and deliberately *not* the marketing site's
  near-black green. This is a tool that stays open for hours in front of long log tails, 3D
  scenes and charts, and on a tinted ground every one of those picks up the tint; a colourless
  ground leaves the accent and the status colours as the only hues on screen, which is what makes
  them read as meaning something;
* **brand** — the accent (mint), transcribed from the site's CSS custom properties rather than
  imported (it is a static page with no build step and no package to depend on, and a shared
  palette package would couple a deployed service's bundle to a website). The favicon,
  ``frontend/ui/public/favicon.svg``, is the same mark in the same mint;
* **status** — phase chips, capacity meters, scenario-tree nodes, log severities. Semantics, not
  identity: they must stay put when the brand moves, or a re-brand silently re-labels every
  campaign. Held to one lightness band so no single status shouts and all of them sit clearly
  *below* the accent, with the hues kept meaningful (green good, amber attention, rose bad, blue
  working). The site has no equivalent, having no notion of a run that failed;
* **data** — the categorical series scale, shared by the Vega eval charts, the run-view time
  series and the variation previews so a series keeps its colour between them. Kept in a
  *brighter* register than status on purpose: status is painted as filled chips and bars where a
  deep tone reads well, while a series is a 1px line that has to survive being thin. An encoding,
  so its order is load-bearing — append rather than reorder.

One thing is pointedly **not** in the status group: ``src/components/runLog/ansi.tsx`` maps ANSI
SGR codes to colours, and those describe what the program printed. Harmonising them into the
scheme would misreport a tool's own output, so that table keeps its own values.

**A second style is a new object, not a refactor.** ``ACTIVE`` names the one style there is
(``midnightMint``); implementing ``Style`` and passing it to ``buildTheme`` is the whole of adding
another. What is deliberately not built is *runtime* switching: the flat tokens are module
constants resolved at build time, which is what lets a canvas-painting panel read a colour without
a hook. Switching while the app runs needs those panels to read from ``useTheme()`` instead, and
every token a panel uses to live on the theme — that is the entire delta, and nothing in the
current shape blocks it.

Import a token instead of writing a hex: a colour written out in a component is a second copy
of a token, and the two drift apart.

**Extending.** Add an operation by giving ``robovastClient.ts`` a method mirroring the
new interface op, then a page/tab that queries it.

**Resource usage (``/usage``).** ``resource_usage`` is a backend-agnostic interface op
returning :class:`~robovast.service.interface.ResourceUsage` (CPU cores + memory bytes,
capacity vs. used, and a ``parallel_runs`` flag). How the service measures lives entirely in
its ``_compute_resource_usage``: ``ClusterService`` sums node ``allocatable`` (capacity,
reusing ``kube_client.parse_resource``) and the requests of the non-terminal pods *bound
to those same nodes* (used) — so callers (the top-bar chip, the ``resource_usage`` MCP
tool) never branch on backend. Summing both sides over one node set is what keeps ``used <=
capacity``: a pod still queued for a node requests cores nothing has granted, and counting
it reported "29.7/24" on a 24-core cluster. Pending work is ``jobs_pending``, not usage.

That scenario-run tally is the other half of the op, and it is counted from **Jobs, not
pods**: ``running`` = executing, ``pending`` = accepted but not executing. A Job waiting its
turn has no pod at all — the state every cluster batch *starts* in, because the admission
queue has not created it yet — so a pod-based count reports a freshly launched sweep as
``0/0`` with its whole queue waiting for capacity.
``ClusterService._scenario_job_tally`` therefore delegates to
``cluster_execution.list_jobs_with_phase`` (the single place Jobs + pods become a phase, so no
consumer re-derives it and drifts) and folds ``waiting``/``blocked`` into ``pending``, namespace-
scoped because it answers "what is *this* service running" while CPU/memory must stay cluster-wide.
The UI's sidebar meter reads ``running/(running+pending)`` and hides itself when both are zero.

The reading goes through one TTL-cached path on the base class
(``ServiceBase.resource_usage`` memoizes for ``_USAGE_CACHE_TTL`` under a lock), so many
polling clients cost one sampling per window.
The cluster read needs cluster-scoped RBAC (nodes are not namespaced): setup grants the
service ServiceAccount a read-only ``ClusterRole`` over ``nodes``/``pods``
(``service_deploy._service_rbac_manifests``), so **upgrading an already-deployed service to
this version requires setting it up again** (``vast cluster cleanup`` then ``setup``,
or ``setup --force``) to add the grant.

**Config editor** (``frontend/ui/src/pages/config/``) is where a ``.vast`` is authored:
a **Monaco** editor (``frontend/ui/src/lib/monaco.ts`` bundles the editor + YAML workers and, via
``monaco-yaml``, drives completion/inline-validation from ``get_config_schema()``). It edits a
workspace's ``.vast`` (workspace = the project, since a browser has no CWD), autosaves +
debounce-validates through ``validate_project``, and previews resolved configurations through
``preview_configurations``. These four ops — ``validate_project`` / ``preview_configurations`` /
``get_config_schema`` / ``list_variation_types`` — live **on** ``RobovastInterface``, so
every client reaches them; ``ServiceBase`` wraps ``validate_project_file`` /
``generate_scenario_variations`` / ``ConfigV1.model_json_schema()`` / the
``robovast.variation_types`` entry points, and ``validate_project`` swallows unexpected errors into
a structured problem so the editor's live validation never 500s on in-progress YAML.

**Config names for the launcher.** ``preview_configurations(wait=False)`` is the same
preview without the wait: ``ServiceBase`` composes the ``.vast`` on a thread of its own, keyed
by workspace, path and ``max_configs``, and each call answers ``composing`` (with a
``StepProgress``, or the image build it waits on in ``stage``), ``ready`` (the preview) or
``failed`` at once. Either way the preview first runs
``config_validation.check_before_composing`` -- the checks ``validate_project_file`` runs before
its ``before_composing`` hook -- so a file with a problem of its own fails with
``ProjectFileInvalid``, one validation-worded line per problem, before any image build starts
or is waited on; the MCP tool runs it too for an address on its own host. A landed result is
given once, unless the ``.vast``'s mtime has moved since, and the next call composes again:
what it was composed from reaches past the ``.vast``, and the composition cache, which keys on
all of it, decides what to recompute. The launcher therefore asks only when the file's content changes, not on every window focus. A
search ``.vast`` previews one sample in it, marked ``search``. The config editor's Generate
polls it through ``frontend/ui/src/lib/awaitPreview.ts`` and shows the stage while it runs.
``robovast.client.preview.await_preview`` polls it for ``vast workspace preview`` and the MCP
``preview_configurations`` tool, so both say what a preview waits on; the tool stops after
``_PREVIEW_WAIT_S`` and answers ``composing`` with the call to repeat, and the repeated call
takes the preview that landed in between. Both it and
a campaign's ``variation`` phase read their step
counter from the composition progress line through ``config_generation.parse_composition_step``,
which a campaign publishes as ``Status.variation``. The launcher checks its filter against the names with
``frontend/ui/src/lib/configFilter.ts``, which matches as ``filter_configs_by_name`` does.

**Per-variation previews.** ``preview_configurations`` returns, per configuration, a ``previews``
list (``{variation_type, params, remote}``) read from the config's declared ``variations``. The
editor (``frontend/ui/src/preview/``) renders **built-in** variation types host-native — ``builtins.tsx``
maps a variation-type name to a Plotly component (distribution curves for
``ParameterVariationDistribution*``, a value list for ``ParameterVariationList``). An **external**
variation plugin may instead ship a web preview: it sets ``Variation.WEB_PREVIEW`` to a
package-relative dir holding a built **Module Federation** remote (``remoteEntry.js`` exposing a
``./preview`` React component); the service serves it at
``GET /variation_types/{name}/assets/{path}`` and ``preview_configurations`` fills in the ``remote``
descriptor, which ``RemotePreview.tsx`` loads at runtime (sharing the host's React singletons).
Built-ins ship no assets; a type with neither shows just the resolved parameters.

**Results viewer** (``frontend/ui/src/pages/results/``): pick a
campaign, browse its results schema, run read-only SQL, and chart the result with
**Vega-Lite** (``frontend/ui/src/components/VegaLiteChart.tsx`` — rows bound in as ``data.values``).
The two data-query ops — ``describe_campaign_data`` / ``query_campaign_data_sql`` — are
``RobovastInterface`` operations; the SQL goes through one shared, directory-based helper,
:mod:`robovast.results_processing.data_query`, which hands it to the DuckDB engine of
``robovast-data`` (:mod:`robovast_data.engine`): a single ``SELECT``, the campaign's record as
schema ``campaign``, a search's trace as schema ``search``, file access confined to the
campaign's ``.cache/tables/`` and ``_search/``, and the tables the statement names built
first for the runs it narrows to. Every caller reuses it: the service
methods resolve the campaign dir the same way (``campaign_dir`` under the results root), and
the MCP tools reach it through the service — so CLI, MCP, and the web UI query results
identically, and while a campaign is still running. User-declared plots (``visualization.results.data_browser.plots`` in the ``.vast``
:class:`robovast.common.config.PlotSpec`) are surfaced by ``list_campaign_plots`` and rendered by
the same Vega-Lite component.

**Run view panel framework** (``frontend/ui/src/lib/panels/``) — the Run view (user guide:
:ref:`web_ui`) is a small plugin framework with three deliberate seams, all designed so the
**live view** (watching a running system instead of replaying a rosbag) slots in without
touching any panel:

* **Panels** are plugins with **two delivery mechanisms behind one contract**. A
  ``PanelPlugin`` = manifest (type name + layout defaults) + React component implementing
  ``PanelProps`` (``{spec, clock, data}``). *Core built-in* panels self-register via
  ``registerPanel`` (``registry.ts``) by importing ``frontend/ui/src/panels/run_view/index.ts``.
  *Remote* panels — package-provided or user-authored — are loaded at runtime as
  Module-Federation remotes (see below) and never touch the static registry. The ``.vast``'s
  ``visualization.results.run_view.panels`` specs are normalized by ``parsePanels.ts`` (single-key
  shorthand → ``{type, ...fields}``; the same shorthand is accepted by the Pydantic schema,
  see ``PanelConfigBase._flatten_shorthand``). Valid ``type`` values are the core built-ins
  (``BUILTIN_PANEL_TYPES``) ∪ installed ``robovast.panel_types`` entry-point names ∪
  ``custom`` — validated in ``PanelConfigBase._known_type`` in :mod:`robovast.common.config`
  (so a package panel is valid only when its plugin is installed). Adding a core built-in
  is still one file + one ``BUILTIN_PANEL_TYPES`` entry.

  **Two surfaces, one framework.** The Config tab's column (:ref:`config-view`) uses the same
  registry factory, the same spec parsing and the same panel frame; what differs is the layout
  grammar (one column, so a panel declares only a ``height`` — ``ColumnHost.tsx``, not
  ``PanelHost.tsx``) and the props (``ConfigPanelProps``: a resolved configuration, and no
  clock). A config panel lives in ``frontend/ui/src/panels/config/``, registers with
  ``registerConfigPanel``, and its type joins ``BUILTIN_CONFIG_PANEL_TYPES``. Package-provided
  config panels use the **same** ``robovast.panel_types`` entry-point group and the same asset
  route; the panel class's ``SURFACE`` (``"run"`` by default, ``"config"`` otherwise) is what
  tells them apart, so naming a run panel in ``visualization.config.panels`` is refused --
  naming the surface the panel *does* belong to and the block to declare it under, rather than
  reporting it as unknown. **A config panel must set** ``SURFACE``: the default is ``"run"``, so
  a class that forgets it registers on the wrong surface and its own campaigns then read as
  "unknown config-view panel type".

  A panel type may also declare **what a** ``.vast`` **may say to it**, as ``CONFIG_CLASS`` -- the
  same attribute a variation type uses, so ``get_plugin_details`` describes a panel's fields
  without knowing anything about panels, and the editor completes them from the served schema.
  Fields take a :class:`~robovast.common.panel_bindings.Binding`: a literal, ``{param: ...}`` (a
  scenario parameter), ``{internal: ...}`` (a key a variation left on the configuration) or
  ``{role: ...}`` (a contributed file), resolved by one function in ``panel-kit``
  (``resolveBinding``) so no panel parses its own bindings. Declaring the model is **opt-in**:
  a type that declares none keeps the free-form ``extra`` rule, which is what lets the run
  view's ``vega_lite``/``layers``/``series`` bindings stay free-form. A type that declares one
  gets its keys checked, and a misspelled binding becomes an error naming the valid fields
  instead of a panel that silently draws nothing.

  A config panel that renders a contributed file may also draw it **without a browser**, for
  the ``draw_config`` MCP tool: it declares ``FILE_ROLE`` (the ``contribution.files`` role it
  reads) and ``plot(ax, path, projection, read)``, which draws the file onto a matplotlib
  ``Axes``. ``read(path)`` returns a campaign file's bytes by its campaign-relative path, so a
  format that names sibling files (a map YAML and its image) fetches them the same way.
  ``plot`` returns ``False`` for a projection it does not draw and raises when the file cannot
  be drawn; it imports matplotlib inside the function, so the panel module still imports
  without it. The package that renders a format in the browser is then the one that renders
  it here, and core never learns the format. Reference: ``Map2DPanelType`` in
  ``robovast_nav/panels.py``.
* **Data** comes only through ``DataProvider`` (``dataProvider.ts``): rows by table+time,
  nearest-sample lookups, a **generic run-scoped** ``fetchRun(endpoint, params)`` (GET a
  campaign endpoint with ``config_name``+``run_id`` applied — how a panel reaches a
  specialized endpoint without the generic seam knowing about it, e.g. the costmap panel's
  nav grids), and ``runFileUrl`` for per-run artifact files. ``dbDataProvider`` implements it
  over the read-only data-query endpoints and returns the host's ``LiveDataProvider``, whose
  ``subscribeLive`` follows a run that is still recording (``liveFeed.ts``). ``timeSeries.ts`` wraps one table as a time-indexed ``TimeSeriesSource``
  (``at(t)``/``upTo(t)``).
* **Time** comes only from the shared ``PlaybackClock`` (``frontend/panel-kit/src/clock.ts``), an external store
  (not React state) so display-rate updates don't re-render the tree; canvas panels
  subscribe imperatively via ``useCanvasClock``.

**Package-provided & user-authored panels (Module Federation).** A remote panel is loaded
at runtime by exactly the seam the variation-preview path uses (above) — the two share
their machinery. Server side, ``_resolve_plugin_asset(group, name, rel, asset_attr)`` (in
``service/app.py``) and ``_plugin_remotes(group, asset_attr, url_builder, module_attr)`` (in
``service/service_base.py``) are the generalized forms of the variation-only helpers;
``_variation_remotes`` and ``_panel_remotes`` are thin wrappers. A **package panel** is a
class in the ``robovast.panel_types`` entry-point group declaring ``WEB_PANEL`` (its built
bundle dir, shipped as package data) + ``PANEL_MODULE``; the service serves it at
``GET /panel_types/{name}/assets/{path}`` and ``list_campaign_panels`` attaches its ``remote``
descriptor. A **user-authored** ``custom`` panel names a bundle path relative to the ``.vast``;
``_collect_analysis_input_files`` stages the bundle into the campaign's ``_config/`` and it is
served at ``GET /campaigns/{id}/panel_assets/{path}`` (``resolve_campaign_panel_asset``,
path-confined). Both descriptors are ``{name, remote_entry_url, module}``; on the client,
``useRemoteComponent`` (``frontend/ui/src/lib/remote.ts``, factored out of ``RemotePreview.tsx``) loads
the module — seeding the host's React singletons — and ``PanelHost`` mounts it with the full
``PanelProps``. **Reference example:** the ``costmap`` panel, relocated out of the core UI into
``robovast_nav`` — Python descriptor in ``robovast_nav/panels.py``, build sources in
:repo_link:`src/robovast_nav/web` (a ``@module-federation/vite`` remote exposing ``./costmap``,
built into ``robovast_nav/web/dist``). It is the first real remote, and validates the
variation-preview loading path too. Its **data endpoint** is likewise package-provided —
see *Package-provided service data endpoints* below — so both halves of the costmap panel live in
``robovast_nav``.

**Write a remote against** :repo_link:`frontend/panel-kit` (``@robovast/panel-kit``), never against a copy
of the host's types. Sharing only ``react``/``react-dom`` at runtime is a *runtime* constraint, not
a source one: the contract (``PanelProps``, ``DataProvider``, ``PlaybackClock``) and the
clock-driven scaffolding (``useCanvasClock``, the time-index binary search, ``keyframes`` for
samples too large to preload) are in-tree source that both the host and each remote compile into
their own bundle. Resolve it with a ``tsconfig`` ``paths`` entry plus a matching vite
``resolve.alias`` — see ``src/robovast_nav/web`` for the two lines. Do **not** add it to the MF
``shared`` map: bundling a private copy is what keeps a version skew between an installed package
and a newer host UI an ordinary build rather than a remote-load failure. A hand-maintained
mirror of the contract, or a re-implementation of the host's canvas/clock scaffolding, would
let a bug exist in one panel and nowhere else.

A panel type may also declare an optional ``REMOTE_NAME`` — the Module-Federation *container*
name, defaulting to the entry-point name (one container per type). Panels that share a single
built bundle set the same ``REMOTE_NAME`` so ``_plugin_remotes`` emits that shared name while each
type keeps its own asset URL (``/panel_types/<name>/assets/...`` all resolve to the one bundle).
``robovast_nav`` uses this to host its panels in one ``robovast_nav`` container (see
``robovast_nav/web/vite.config.ts``), sharing React/vendor chunks.

**Nav2 behavior tree (when a package should ship no panel at all).** nav2's *internal* behavior
tree is shown in the run view, and ``robovast_nav`` contributes none of the rendering. nav2's
``/behavior_tree_log`` is the only generic, always-on source of BT state, but it is
**topology-free** — a flat stream of status transitions keyed by ``node_name``. The data half
splits across the two extension seams the same way costmap's does: the decoder's
``Nav2BtLog`` handler (:mod:`robovast_decode.handlers`; in the decoder because its handler set
is fixed by :mod:`robovast_decode.registry`, not a plugin group) builds the raw
``nav2_behavior_tree`` transitions table from the recording, and ``robovast_nav``'s
``nav2_bt_tree`` postprocessing plugin (a ``robovast.postprocessing_commands`` entry point)
reads that table, reconstructs structure from the BT **XML** nav2 ran and hands over the
``nav2_behaviors`` rows — each run's ``nav2_behaviors.csv`` when the campaign ends.

That table uses the **same schema as scenario_execution's** ``behaviors`` table, and that is the
whole point: the built-in ``scenario_tree`` panel renders *any* tree expressible in it. So
``robovast_nav`` ships the ``nav2_behavior_tree`` **type** but no renderer — its panel module is a
handful of lines that render the built-in one with nav2's table, title and empty-state hint.

**Deriving a panel** is what makes that possible. ``PanelProps.builtins`` carries the host's own
panel components to a remote (``PanelHost``'s ``RemotePanel`` reads them from the registry at
mount), because a Module-Federation remote shares only ``react``/``react-dom`` and cannot import
the host's modules. A derived panel inherits every later improvement to the built-in — child
ordering, node-kind glyphs, feedback, source lines, scrolling — instead of needing them
implemented twice.

A derived panel replaces a renderer; it never removes the *type*. A type name is not a
duplicate: configs name it (frozen ``_config`` copies of past campaigns included), and
``PanelConfigBase._known_type`` validates against installed entry points, so removing the entry point
turns every one of those configs into a validation error and an "Unknown panel type" box.

The rule, then: **a package needs a renderer only when the host cannot draw its data at all.**
``costmap`` qualifies — binary grids need their own service endpoint. A package whose data is a
table in an existing schema still gets a type of its own, but derives the panel.

**Package-provided service data endpoints** (``robovast.service_endpoints``,
:mod:`robovast.service.endpoint_plugin`) — an installed package contributes a run-scoped data
endpoint served at ``GET /campaigns/{id}/<name>?config_name=…&run_id=…&…`` → JSON, with **no core
edit and no frontend change** (the run view already reaches any such endpoint via
``data.fetchRun(name, params)``, ``frontend/ui/src/lib/panels/dataProvider.ts``). This closes the last
core-coupling for a self-contained analysis package: it ships a **postprocessing** plugin (writes a
run-level data file, which is a table), a **service endpoint** (serves it), and a **panel**
(renders it) — all via entry points; a table the decoder already builds needs only the last two. The mechanism mirrors the MCP-plugin loader: a ``ServiceEndpoint`` ``Protocol``
(``name`` + ``handle(ctx)``) and ``load_service_endpoints(reserved)``; ``build_app`` registers one route per
plugin (before the SPA mount) and dispatches to ``handle`` with a **``RunDataContext``** facade —
``ctx.open_db()`` (a read-only connection to this campaign's tables, from the public
``data_query.open_data_db``, which builds what a statement names),
``ctx.run_dir(config, run)``, ``ctx.params``. Handlers raise ``KeyError``/``ValueError``/
``DataQueryError`` → 404/400 via the shared ``_guard``. **Cluster-transparent** because dispatch
resolves the campaign dir through the public ``impl.campaign_dir(campaign_id)`` seam, which is
a directory under the results root — so a plugin endpoint works on every deployment
unchanged. Endpoint names should be **package-namespaced** (``nav/foo``) to avoid
collisions; every first segment a core ``/campaigns/{id}/`` route owns is reserved, read off the app's own routes (``core_campaign_segments``), and a plugin under one is skipped with a warning. **Scope:** run-scoped
GET→JSON only — *binary/large per-run artifacts* are already served by the file address space,
``GET /results/<campaign>/<config>/<run>/<path>`` (``DataProvider.runFileUrl``), and
*producing* data is a postprocessing plugin's job. **Reference:** ``robovast_nav``'s
``CostmapEndpoint`` (``robovast_nav/service_endpoints.py``) — it reads the ``costmaps`` table the
decoder builds via ``ctx.open_db()`` and returns the frame dict the costmap panel decodes.

**3D scene viewer core** (``frontend/ui/src/lib/scene3d/``) — renders the scene, one glTF file a
simulator backend's exporter produces to RoboVAST's contract (:ref:`scene-descriptor`).
``sceneLoader.ts`` parses it with three's ``GLTFLoader`` (with the meshopt decoder, both loaded with
the first scene), maps it onto a Z-up ``Group`` and returns an imperative animation API
(``jointMap`` / ``basePose``, from the body and joint ``extras``) and the scene's sensor cameras
(``sceneCameras.ts``, the contract is the scene's
:ref:`camera sensors <scene-descriptor-cameras>`): each a three ``PerspectiveCamera`` -- glTF's camera convention is
three's -- parented to its body's node, so the motion that moves the body moves the camera and the
renderer keeps its view matrix current with the rest of the graph; ``viewport.ts`` is a plain-three
viewport (renderer/camera/lights/grid/orbit
controls + the Z-up wrapper). The wheel is the viewport's own, not the orbit controller's
(``cursorDolly.ts``): scaling the orbit radius toward a fixed pivot makes the travel a geometric
series converging on that pivot, so a notch moves millimeters once you are close and the pivot can
never be passed through — flying the eye *and* the pivot along the cursor ray keeps the radius, and
with it the step size, constant. The same change makes a fixed far plane visible, so ``viewport.ts``
sizes the frustum each frame to enclose the world's bounding sphere — measured from the *scene*, not
from the pivot, which the wheel carries along and which is therefore constant by design.
Fingers are ``touch.ts`` (a recogniser: tap, double tap, drag, and a pinch, pan and twist past dead
zones) and ``touchNavigation.ts`` (what each moves: a pinch is the wheel's flight toward the
fingers' midpoint, two fingers pan by ``panOffset`` and twist turn in place, one finger stays the
orbit controls' rotate), both tested over synthetic pointer events.
**Extractability rule: files in this directory import only
``three`` — never ``@/…``** (see its README; ``imports.test.ts`` holds it) — it is shared-candidate
code, so all robovast-specific wiring, the palette included, lives in the two consumers,
``frontend/ui/src/panels/run_view/Scene3DPanel.tsx`` and
``frontend/ui/src/panels/config/Scene3DPanel.tsx``. Both resolve the scene through
``frontend/ui/src/lib/useSceneGeometry.ts``: the service compiles it on demand in the campaign's image and caches it
per world (``GET /campaigns/{id}/scene`` asks, one ``POST .../scene/run`` builds; the config view
uses the workspace's ``/workspaces/{id}/scene``). The run view's panel drives ``jointMap`` and
``basePose`` from the run's ``sim_poses`` and ``joint_states`` rows on the clock; the config
view's has no clock and draws what the variations placed as markers. ``SceneViewport.setViewpoint`` renders
through one of those cameras instead of the orbit camera, letterboxed to the sensor's shape. Its
one caller is the camera panel's ``kind: scene``: ``Scene3DView`` (the run view's 3D panel) with a
``look`` -- a camera of the scene by name, or a free view ``buildFreeCamera`` poses from a position
and a look-at point and parents to the world's node or an ``attach`` body's (``SceneModel.frameNode``),
taking it off again on unmount because the model outlives the panel. It asks the service for nothing
the 3D view does not already load. The
``scene3d`` panel itself never leaves the orbit camera.

Deferred: a bundle code-split (Monaco + Plotly + Vega + Module Federation make the SPA large).

.. _cluster-postprocessing:

Analysis postprocessing and the campaign's tables
-------------------------------------------------

The rows ``query_campaign_data_sql`` reads are **tables built from the campaign's records**, and
the campaign directory is the database. What a campaign recorded — its bags, its jobs'
infrastructure recordings, logs and resource samples, each run's ``test.xml`` and data files, and
``campaign.db`` — is the source of truth. A table is a set of parquet files under
``<campaign>/.cache/``, built for a run the first time something names it and kept; the cache is
disposable, and deleting it loses only the time to build it again. Nothing is converted into an
intermediate format and nothing is ingested anywhere, so SQL works the same over a running
campaign, a finished one and one imported from an archive.

Three distributions share the work, along the dependency direction the design rests on
(:ref:`architecture-distributions`):

* ``robovast-decode`` (:mod:`robovast_decode`) builds tables from records. It is plain Python —
  mcap, ``rosbags`` and pyarrow — with no ROS install, no execution image and no Docker.
* ``robovast-data`` (:mod:`robovast_data`) answers SQL and pandas reads over a campaign
  directory, building what a query names first.
* ``robovast`` (:mod:`robovast.results_processing.postprocessing`,
  :mod:`robovast.results_processing.campaign_tables`) runs what ends a campaign and writes the
  decoder's configuration.

.. _results-tables-build:

How the decoder builds a table
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:func:`robovast_decode.build.build` takes a campaign directory, the tables wanted (every one the
records can give, for ``None``) and the runs (``config/run`` keys). For every run it finds two
recordings: the run's scenario recording, ``<config>/<run>/rosbag2/`` (the last attempt, when a
recorder that restarted left several), and its job's wall-time infrastructure recording,
``_jobs/.../job-N/logs/rosout_bag/``, the job found through ``_transient/job_links.yaml`` — which
is written before a job starts, so a running campaign's runs find their job too.

**Which tables a recording gives** is :mod:`robovast_decode.registry`'s answer, from the topics
the recording actually carries: every recorded topic is a table unless there is a reason it is
not. ``/tf`` and ``/tf_static`` give ``poses``, ``/behavior_tree_log`` gives
``nav2_behavior_tree``, every ``nav_msgs/msg/OccupancyGrid`` topic gives ``costmaps``, every
action's feedback and status give ``action_<name>_feedback`` / ``_status``, every other topic
gives ``<bag>_<topic>`` with one row per message, and in the infrastructure recording
``/rosout`` gives ``rosout`` and ``/clock`` gives ``clock_map``. A campaign's configuration
refines these defaults: a configured handler replaces the default for its topics (``tf_to_csv``
with ``require`` asserts the frames an analysis depends on) and the rest of the recording keeps
its defaults. A camera image or a point cloud is read from the recording itself and never copied
into rows; what is recorded and not tabulated is said per topic, with the reason.

**What fills a table** is a handler (:mod:`robovast_decode.handlers`): ``TfPoses``,
``TopicTable``, ``Nav2BtLog``, ``ActionTopics``, ``Rosout``, ``Clock``, ``Costmaps`` and
``Videos`` (a declared ``rosbags_to_webm`` encodes each configured ``CompressedImage`` topic to a
WebM file with ``ffmpeg``, which must be installed where the table is built). A handler names
the topics it reads; :func:`robovast_decode.decode.decode_bag` reads every mcap segment of a
recording once, in order, and deserializes only a message some handler reads — once, however
many read it. Before a topic's messages, its readers are handed the topic's channel record
(``Handler.channel``: the message encoding and the channel's metadata), so a handler whose
messages carry values without their names (roqsim's ``cbor`` tracks) takes the names and the
layout from there; a live session following a growing recording calls it the same way. A
segment still being written, or one a killed recorder left without its summary,
is read up to its last complete record (:mod:`robovast_decode.framing`). Every table is joinable
on ``timestamp``, the bag's receive time, and carries ``campaign_id``, ``config_name`` and
``run_id`` in its own rows.

**Message definitions travel with the recording** (:mod:`robovast_decode.definitions`): first
the definitions rosbag2 writes into the mcap schema records — which is what decodes a stack's
own custom messages where they were never installed — then the definitions sidecar the run's
container writes beside the bag for the types rosbag2 leaves empty (every action-derived type),
then the distro's standard types as ``rosbags`` ships them. A type none of the three covers is
not skipped quietly: it is a row in the run's ``_recording`` table naming the topic, the type
and the reason, beside every recorded topic's message count and bytes.

**Derived tables** (:mod:`robovast_decode.derived`) come from a job's records rather than a
single recording. :func:`~robovast_decode.derived.derive_job` builds them per run, on its clock
and marked against its trial window (:mod:`robovast_decode.run_slices`). A job of one run gives
that run all of its records; a job whose job-link manifest points several runs at it
(``execution.runs_per_job``) gives each run its share, from its window's start up to the next
run's start, and its infrastructure recording to none of them:

* ``run_log`` — every container's stdout joined with ``/rosout``, one row per event, on the run's
  clock, with ``sim_time`` and ``in_window`` (:mod:`robovast_decode.run_log`);
* ``scenario_timestamps`` — the run's verdict line on both clocks
  (:mod:`robovast_decode.scenario_markers`);
* ``resource_usage`` and ``system_usage`` — the job's ``resource_usage_<container>.csv`` and
  ``system_usage_<container>.csv`` samples, per container and process
  (:mod:`robovast_decode.resource_usage`, :mod:`robovast_decode.system_usage`);
* ``run_clock`` — what relates the run's wall stamps to sim time, and how well
  (:mod:`robovast_decode.clock_map`).

They read the job's ``rosout`` and ``clock_map`` tables, which are built first. The decoder
configuration's ``containers`` names the containers a campaign ran, which is how one that
recorded nothing is reported rather than silently absent.

**A run's own data files are tables** (:mod:`robovast_decode.authored`): any ``*.csv`` or
``*.jsonl`` below a run directory, named after its stem, column types inferred from its values.
A ``#`` preamble before a CSV's header is skipped; two files in one run claiming one table are
refused for that table, naming both. A JSONL file declares its layout in the ``format`` key of
its **first record**, and ``JSONL_READERS`` maps that to the layout: the tables the file gives,
as suffixes on its name, and the function turning its records into their rows — dispatch on the
file's own declaration rather than on its name, so adding a producer does not mean hardcoding a
filename. The one such producer is ``behaviors.jsonl``, written by ``scenario_execution``'s
``--bt-log``, on for every run; its metadata record is the one-row table ``behaviors_meta``
beside ``behaviors`` (``scenario``, ``clock``, ``started_at``, ``tick_period``, ...), which is
what ``get_job_state`` folds the running tree's clock and origin from. Because the runner writes the file
itself — rather than the table being decoded from a recorded ``/scenario_execution/snapshots``
topic, which only works for ROS runs and would leave ``mode: base`` campaigns with no
behaviour-tree data at all — both kinds of run produce the ``behaviors`` table by the same path,
and the snapshots topic need not be in the bag. Its first seven columns are the ones
``nav2_behaviors`` (see above) shares, so the same panel renders both; to them it adds what the
JSONL carries: ``child_index``, ``type``, ``additional_detail``, ``feedback_message``,
``is_active``, ``tip_id``, ``osc_file``, ``osc_line``, ``osc_column`` and ``removed``. The
numeric ``status`` column is derived in the reader from the status name, because those 1–4
codes come from ``py_trees_ros_interfaces`` — plain py_trees ``Status`` values are strings.

**The catalog is segments, written once** (:mod:`robovast_decode.tables`). A table is accumulated
column-wise and written as ``.cache/tables/<table>/<config>/<run>-<id>.parquet``; the catalog
names, per table and run, exactly the files that make up that table, their schema, the source they
were built from, the decoder version that wrote them, and — for a run with no rows, or only part of
them — the reason. A build commits what it recorded for a run as a new segment under
``.cache/segments/`` (the newest entry for a table and run wins), marks the run with it under
``.cache/runs/``, and stores each schema once under ``.cache/schemas/``; a live session keeps its
run's entries in ``.cache/live/``. Files are written first and the segment is renamed into place
after them, so a reader that arrives mid-rebuild sees the old set or the new one, never a mixture,
and no segment that exists is written again: a run's build and a read of one run cost what that
run's entries cost, whatever the campaign holds, before compaction and after it
(``tests/robovast_decode/test_catalog_cost.py``). Each build writes its run's file under a name of
its own, so nothing that removes an earlier build's file removes a later one's. A table already
built for a run from the same source bytes by the same decoder version is left alone; a run that
has grown since, a table not yet asked for, or anything another decoder version wrote is built
again. A recording's source bytes include its definitions sidecar, and a query checks a final entry
that carries a reason, and the recording report, against them once more
(:func:`~robovast_decode.build.settled`): the sidecar is written after the run's verdict.
``robovast-decode build <campaign_dir>`` and ``robovast-decode tables <campaign_dir>`` do the same
from a shell, offline.

**The decoder's configuration** is the campaign's ``rosbags_*`` postprocessing entries (frames
to resolve, topics to tabulate, ``require``, cameras to encode) and the containers it runs,
written by :func:`~robovast.results_processing.campaign_tables.write_decoder_config` to
``_execution/tables.yaml`` (``{groups, containers}``) when the campaign's config is frozen at
launch and again when its postprocessing runs — so a copy of the campaign builds the same tables
anywhere. These entries do not run a step: ``campaign_postprocessing_commands`` leaves them out
of the list it runs.

How a query builds what it reads
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`robovast_data.engine.Engine` answers SQL over one or more campaign scopes with an
in-process DuckDB connection that lives for one query. :mod:`robovast_data.statement` parses the
statement with DuckDB itself: it must be a single ``SELECT``; the relations it names are the
tables to build; and an equality or ``IN`` on ``config_name`` or ``run_id`` in the top-level
``WHERE``, attributable to one table, narrows that table to those runs, so a query about one run
builds that run's table and no other. Anything less plain narrows nothing, and the whole scope
is built — the answer is the same, only the work differs. Before the query runs,
:meth:`~robovast_data.engine.Engine.ensure` builds what is missing for the runs in scope; a
finished run's entry is final, a run still going is looked at again, and what could not be built
is reported with the answer by table and run, never dropped.

The connection then sees every table as a view over the parquet files the catalog names for
the runs in scope — never a directory listing — plus ``runs`` (computed from ``campaign.db``,
:mod:`robovast_decode.runs`), the ``campaign`` schema (:mod:`robovast_data.record`) and the views
over them (``run_view``, ``config_view``, ``container_failure_view``, ``run_validity_view``,
``pose_track_view``, ``run_rtf_view``; :mod:`robovast_data.views`). A view declares the tables it reads, so a query
naming one builds what the view needs. The connection may read the campaigns' ``.cache/tables/``
files and nothing else: external access is off, the configuration is locked, and a query that
runs past its time is interrupted. A query sees one campaign unless further campaigns are passed
explicitly, and then each view is the union of theirs, with ``campaign_id`` in every row.

What ends a campaign
^^^^^^^^^^^^^^^^^^^^

:func:`~robovast.results_processing.postprocessing.run_postprocessing` runs in the service process
— no Kubernetes Job, no execution image, no containers of its own — beside the
campaign on the results volume:

1. the campaign's own ``results_processing.postprocessing`` steps, in order (plugins by
   entry-point name or ``./path.py:Class``; :ref:`extending-postprocessing`), after writing the
   decoder's configuration; with ``force``, the campaign's built tables are cleared first
   (:func:`~robovast.results_processing.campaign_tables.clear_tables`), so everything declared is
   built again from the records;
2. the campaign-end pass (:mod:`robovast.results_processing.campaign_tables`):
   :func:`~robovast.results_processing.campaign_tables.declared_tables` — the derived tables every
   run view reads, the tables the campaign's declared plots query, and ``videos`` when a
   ``rosbags_to_webm`` entry asks for it — are built for every run
   (:func:`~robovast.results_processing.campaign_tables.build_tables`); then ``run_health`` (its
   health checks, each ``check(conn, campaign_id)`` given a read-only DuckDB connection to the
   campaign's tables) and ``postprocessing_steps`` (one row per step's output, one per decoded
   table) are written as campaign-level tables. A table that could not be built for a run fails
   postprocessing rather than being skipped;
3. the provenance record ``_transient/postprocessing.yaml``, written last among the derived data,
   because its presence is what ``Status.postprocessed`` reads;
4. the campaign's metadata.

Everything the campaign does not declare is built when first asked for. Building ahead is never
needed for an answer, but a campaign about to be analyzed at length can pay for it now: "Build
all tables" in a finished campaign's menu in the web UI, ``vast campaign tables build <id>
[--table …]``, the MCP ``build_campaign_tables`` tool, and ``POST /campaigns/{id}/tables/build``
build in the background and write progress to the campaign log's TABLES section
(``_execution/tables.log``). ``vast campaign tables clear <id>``, ``clear_campaign_tables`` and
``DELETE /campaigns/{id}/tables`` remove a campaign's tables to free storage; both are refused
while the campaign is running or its tables are being built. The admin page's service cache
panel has a **table cache** entry summing every campaign's ``.cache/tables/``, and clearing it
keeps a campaign whose tables are being built.

Two entry points share one implementation:

* **auto-chain** — the campaign driver, when ``create_campaign(postprocess=True)`` sets
  ``RunOptions.postprocess`` (an option, not a process-global env var, so concurrent campaigns in the
  one service process stay distinct). The builder chains it (``_chain_postprocessing``) **after
  ``store.close()``** (``campaign.db`` must be flushed — the ``runs`` table reads it) and **before
  ``_finalize``**.
* **explicit re-run** — ``ServiceBase.run_postprocessing``. It backs the web **Retrigger
  postprocessing** dialog, the MCP ``run_postprocessing`` tool, and ``vast campaign postprocess``.
  It reads the campaign's own ``_config/<name>.vast`` (which the edit dialog overwrites in place
  — the single source of truth resolved by ``common.results_utils.campaign_vast``), writes its
  narrative to ``_execution/postprocessing.log``, refreshes the durable outcome (clearing/setting
  ``postprocessing_error``), and is **dispatched in the background** via
  ``ServiceBase._dispatch_background``, which registers a tracked campaign entry set to the
  ``postprocessing`` phase (busy-guarded against a second concurrent op) and returns at once, so
  the campaign view shows it live. A minutes-to-hours re-run therefore never blocks the caller.

The **upload-to-share** step mirrors this: a failure records ``share_error`` (durable) instead of
being swallowed, and :meth:`~robovast.service.service_base.ServiceBase.run_share` re-triggers it (web *Retrigger upload-to-share*,
MCP ``run_share``, ``POST /campaigns/{id}/share/run``) — also via ``_dispatch_background``
(``sharing`` phase). Both re-triggers need no live in-memory campaign entry, so they work after a
service restart. A share archive carries the campaign's records and never ``.cache/``; a download
(``vast campaign download``, the web UI's) carries its built tables too, unless ``--raw``.
Wherever either lands, a table not written by that decoder the same way is built from the
records on first use.

A post-run step failure is deliberately **not** a campaign failure: the phase stays ``finished`` and
the reason lives on ``postprocessing_error`` / ``share_error``. After a restart the service
reconstructs a campaign's status from the ``_execution/outcome.json`` in its directory, falling
back to the on-disk run artifacts
(:func:`~robovast.execution.status_recovery.reconstruct_status_from_disk`) when no outcome was
recorded — so a finished campaign reads as ``finished``, never a bare ``unknown``.

Querying RoboVAST campaigns
---------------------------

Using [rdflib](https://rdflib.readthedocs.io/), you can query the generated metadata graph using [SPARQL](https://www.w3.org/TR/sparql11-query/).

Load the metadata graph
^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: python

  from rdflib import Graph

  g = Graph()
  g.parse("metadata.prov.json")



Loading SPARQL queries
^^^^^^^^^^^^^^^^^^^^^^^

To do so, you can load any of the queries below as text, and use the `query` method for any graph `g`:

.. code-block:: python

  with open("query-file.rq", "r") as f:
    query_string = f.read()

  qres = g.query(query_string)
  for row in qres:
    # Process your results
    print(row)

Below are a few example queries demonstrating the PROV relationships in the metadata graph.

Scenario inputs
^^^^^^^^^^^^^^^

FloorPlan models:

.. code-block:: sparql

   SELECT ?floorplan ?creator ?date
   WHERE {
        ?floorplan rdf:type env:FloorPlanModel .
        OPTIONAL {?floorplan prov:wasAttributedTo ?creator .}
        OPTIONAL {?floorplan dcterms:modified ?date .}
  }

Vast file:

.. code-block:: sparql

    SELECT ?vast_file ?creator ?date ?abstract_scenario
    WHERE {
        ?vast_file rdf:type robovast:VastConfiguration .
        ?vast_file dcterms:references ?abstract_scenario .
        ?abstract_scenario rdf:type scenarios:AbstractScenario .
        OPTIONAL {?vast_file prov:wasAttributedTo ?creator .}
        OPTIONAL {?vast_file dcterms:modified ?date .}
    }

Generation
^^^^^^^^^^^

FloorPlan Model-to-Model Transformation:

.. code-block:: sparql

    SELECT ?floorplan ?activity ?jsonld_file ?agent
    WHERE {
        ?floorplan rdf:type env:FloorPlanModel .
        ?activity rdf:type robovast:FloorPlanTransformation .
        ?activity prov:used ?floorplan .
        ?jsonld_file prov:wasGeneratedBy ?activity .
        OPTIONAL {?activity prov:wasAssociatedWith ?agent .}
    }

FloorPlan Artefact Generation:

.. code-block:: sparql

    SELECT ?source_files ?activity ?gen_file ?agent
    WHERE {
        ?activity rdf:type robovast:FloorPlanGeneration .
        ?activity prov:used ?source_files .
        ?gen_file prov:wasGeneratedBy ?activity .
        OPTIONAL {?activity prov:wasAssociatedWith ?agent .}
    }

Generation of Concrete Scenario

.. code-block:: sparql

    SELECT ?vast_file ?ref_file ?activity ?agent ?gen_file
    WHERE {
        ?vast_file rdf:type robovast:VastConfiguration .
        ?activity prov:used ?vast_file .
        ?vast_file dcterms:references ?ref_file .
        ?gen_file prov:wasGeneratedBy ?activity .
        OPTIONAL {?activity prov:wasAssociatedWith ?agent .}

Test Execution
^^^^^^^^^^^^^^

Test results generated from a test run:

.. code-block:: sparql

    SELECT ?scenario ?config_files ?activity ?agent ?gen_file ?start_time ?end_time
    WHERE {
        ?scenario rdf:type smm:ConcreteScenario .
        ?activity prov:used ?scenario .
        ?activity prov:used ?config_files .
        OPTIONAL{?activity prov:startedAtTime ?start_time .}
        OPTIONAL{ ?activity prov:endedAtTime ?end_time . }
        ?gen_file prov:wasGeneratedBy ?activity .
        OPTIONAL {?activity prov:wasAssociatedWith ?agent .}

Postprocessing
^^^^^^^^^^^^^^

Postprocessing of a bagfile:

.. code-block:: sparql

    SELECT ?bag_file ?activity ?agent ?gen_file ?start_time ?end_time
    WHERE {
        ?bag_file rdf:type robovast:ROSBag .
        ?activity prov:used ?bag_file .
        ?gen_file prov:wasGeneratedBy ?activity .
        OPTIONAL {?activity prov:wasAssociatedWith ?agent .}
        OPTIONAL{?activity prov:startedAtTime ?start_time .}
        OPTIONAL{ ?activity prov:endedAtTime ?end_time . }
    }


Metadata and Graph postprocessing:

.. code-block:: sparql

    SELECT ?metadata_file ?graph_file ?md_activity ?graph_activity ?agent ?start_time ?end_time
    WHERE {
        ?md_activity rdf:type robovast:PostprocessingMetadata .
        ?graph_activity rdf:type robovast:PostprocessingGraph .
        ?metadata_file prov:wasGeneratedBy ?md_activity .
        ?graph_file prov:wasGeneratedBy ?graph_activity .
        ?graph_activity prov:used ?metadata_file
        OPTIONAL {?md_activity prov:wasAssociatedWith ?agent .
        ?graph_activity prov:wasAssociatedWith ?agent .}
        OPTIONAL{?md_activity prov:startedAtTime ?start_time .}
        OPTIONAL{ ?md_activity prov:endedAtTime ?end_time . }
    }

Analysis
^^^^^^^^

Identifying which variation types were used on each config:

.. code-block:: sparql

    SELECT ?config ?variation_type
    WHERE {
        ?config rdf:type smm:ConcreteScenario .
        ?config robovast:variations/rdf:rest*/rdf:first ?variation .
        ?variation rdf:type ?variation_type .
        FILTER (?variation_type != prov:Activity)
        FILTER (?variation_type != robovast:Variation)
    }

Getting the failure rate by environment:

.. code-block:: sparql

    SELECT  ?env_model (SUM(?failures)/COUNT (?activity) * 100 AS ?result) (COUNT (?activity) AS ?total)
    WHERE {
        ?conf rdf:type smm:ConcreteScenario .
        ?activity prov:used ?conf .
        ?activity rdf:type robovast:TestExecution .
        ?activity robovast:success ?success .
        BIND(IF(?success=true, 0, 1) AS ?failures) .
        ?conf dcterms:references ?env_model .
        ?env_model rdf:type env:FloorPlanModel .
    } GROUP BY ?env_model
