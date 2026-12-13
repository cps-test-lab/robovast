# robovast-controller image
#
# Hosts the in-cluster CampaignController for `vast workspace run` (search and
# batch). It contains robovast and its Python dependencies so the controller can
# compose, postprocess, evaluate and drive the search loop from inside the
# cluster — reading per-batch results from the service's own results volume
# instead of round-tripping them to the laptop. Beyond Python it carries `curl`
# (the service's own probes and the data-plane checks), `pigz` (every tar.gz the
# service writes, robovast/execution/campaign_archive.py) and `git` (resolving
# a campaign's VCS-pinned plugins); `tar` ships in the base image.
#
# It does NOT contain the ROS runtime: scenario execution runs in the ROS robovast image (job
# pods / a ROS-enabled container), not here. It does carry roqsim and roqsim_ros_messages, to read
# a roqsim run's recording (below).
#
# Seven distributions are installed at build time: robovast, its robovast-client,
# robovast-decode, robovast-data, robovast-nav and robovast-sim-roqsim path dependencies,
# and robovast-cluster (the service implementation -- the only one needing its own step,
# added separately below). robovast-client is not optional and not an extra: it is the
# layer robovast is built on, so `poetry install` brings it in with the root project.
# There is no wheel-injection shortcut, so changing any of them means rebuilding this
# image and rolling the Deployment with `vast service upgrade`.
# The cheaper loop is `mirrord exec` running `vast serve` from an editable checkout
# inside the cluster's network (see the serve command's help).
#
# Build context is the repository root (so pyproject + src are available):
#   docker build -f container/controller/Dockerfile -t <you>/robovast-controller:dev .
# or use container/controller/build.sh. Point a run at a dev image via the
# ROBOVAST_CONTROLLER_IMAGE env var.
#
# This image also runs the persistent `robovast-service` Deployment (mode 3), which
# serves the **web UI** alongside the REST API on one port — so the SPA is built
# here (stage below) and pointed at via ROBOVAST_UI_DIST. Without it the in-cluster
# service comes up API-only and the browser gets a 404 on `/`.

# Where roqsim comes from: the commit container/robovast/Dockerfile.roqsim pins, the same line
# (tests/service/test_build_pins.py holds the two equal; tools/refresh_source_pins.py moves both).
# This image reads a roqsim run's recording -- the tables of the simulator's topics come from it
# through roqsim_ros_messages, the converter the run's bridge published with -- so it carries the
# roqsim that wrote the recordings it reads.
ARG ROQSIM_REPO=https://github.com/cps-test-lab/roqsim.git
ARG ROQSIM_REF=5389e03587e34b7ba7a11954becdb4234abe9c54

# Cloned as container/robovast/Dockerfile.roqsim clones it, for the reasons given there: a commit,
# not a branch; an optional token as a BuildKit secret; overridable with
# `--build-context roqsim-src=<checkout>`. Same alpine/git digest -- refresh with
# make refresh-build-pins.
FROM alpine/git@sha256:a299a963fbe31628ab481ca42907bcf0691d004f86734c02638abdf513691d42 AS roqsim-clone
ARG ROQSIM_REPO
ARG ROQSIM_REF
RUN --mount=type=secret,id=git_token \
    url="$ROQSIM_REPO"; \
    if [ -s /run/secrets/git_token ]; then \
      url="https://x-access-token:$(cat /run/secrets/git_token)@${ROQSIM_REPO#https://}"; \
    fi; \
    if ! { git clone "$url" /src 2>/tmp/clone.err \
           && git -C /src checkout --quiet "$ROQSIM_REF" 2>>/tmp/clone.err; }; then \
      sed 's/x-access-token:[^@]*@/x-access-token:***@/g' /tmp/clone.err >&2; \
      echo "Could not clone $ROQSIM_REPO at '$ROQSIM_REF' (--build-arg ROQSIM_REF=<ref>)." >&2; \
      exit 1; \
    fi \
 && rm -rf /src/.git

FROM scratch AS roqsim-src
COPY --from=roqsim-clone /src /

# -- web UI (frontend/ui/dist), served by `vast serve` from this image -------
# Digest-pinned: an untagged or merely tagged FROM resolves to whatever that tag points at
# on the day of the build, so two builds of the same commit can start from different bytes.
# This also freezes the apt state the base image itself baked in, which no amount of pinning
# *our* apt calls can reach. The tag is kept beside the digest because a bare digest tells a
# reader nothing about what it is. Refresh both with: make refresh-build-pins
FROM node:20-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0 AS ui-build
WORKDIR /ui
# Install deps against the lockfile first so this layer caches across UI edits.
COPY frontend/ui/package.json frontend/ui/package-lock.json ./
RUN npm ci
COPY frontend/ui/ ./
# @robovast/panel-kit is in-tree source, not an npm package -- resolved via a
# tsconfig/vite path alias at ../panel-kit relative to this WORKDIR, so it must
# land as a sibling of /ui for that alias to resolve inside the build.
COPY frontend/panel-kit/ /panel-kit
RUN npm run build          # -> /ui/dist

# -- robovast_nav's panel remote (costmap, map2d, nav2_behavior_tree) ---------
# Built here for the same reason the SPA is, and it is easy to miss: this bundle is
# *package data* of robovast-nav (pyproject `include = robovast_nav/web/dist/**`), it is
# git-ignored, and nothing in the Python install builds it. Without this stage the image
# ships whatever `dist/` happened to be lying in the build context -- a stale bundle from
# someone's laptop, or, from a clean clone, none at all: the service then serves the panel
# TYPE (the entry point is installed either way) with no assets behind it, and every nav
# panel in the run and config views fails to load at runtime.
#
# The directory layout is reproduced rather than flattened: the package's vite/tsconfig
# resolve @robovast/panel-kit at ../../../frontend/panel-kit relative to web/, so the two
# must sit where that alias points.
# Digest-pinned, for the reason given at the first FROM. Refresh with: make refresh-build-pins
FROM node:20-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0 AS nav-panels-build
WORKDIR /build/src/robovast_nav/web
COPY src/robovast_nav/web/package.json src/robovast_nav/web/package-lock.json ./
RUN npm ci
COPY frontend/panel-kit/ /build/frontend/panel-kit/
COPY src/robovast_nav/web/ ./
RUN npm run build          # -> /build/src/robovast_nav/robovast_nav/web/dist

# Digest-pinned, for the reason given at the first FROM. Refresh with: make refresh-build-pins
FROM python:3.12-slim@sha256:2c941e860699f878900b0edc2403613c234d4b32eda3cc9fa7036991a2a63c4a

# A pipe reports the LAST command's status without this, so a checksum piped into a verifier
# passes when the thing producing it failed. Stated for the stage rather than per RUN.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# No X/GL shared objects here, deliberately: nothing in the controller imports Qt, and a
# plugin that did at module level would fail to register rather than draw anything.
# ffmpeg encodes the video table a campaign declares with `rosbags_to_webm`; the service
# builds it from the recording like any other table.
# hadolint ignore=DL3008
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates pigz git ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/robovast

# Project metadata + source, then install robovast with its dependencies, the
# search-strategy extras the controller runs (qd → pyribs/shapely, optuna), the
# nav extra (robovast-nav, a path dependency on src/robovast_nav) so the
# controller can resolve nav-specific variation plugins (FloorplanVariation,
# PathVariation*, ObstacleVariation*) when composing scenario variations
# in-cluster, and the roqsim extra (robovast-sim-roqsim, a path dependency on
# src/robovast_sim_roqsim) for the `backend: roqsim` entry point.
#
# The roqsim extra is here because a simulator backend has to be importable
# wherever a campaign is COMPOSED, and for `vast serve --attach` that is this
# image — the client side holds only a tunnel. Without it a campaign has to ship
# the backend itself in `plugins:`, which is a wheel to build per campaign. It
# costs nothing to carry: the backend is container specs and strings, its only
# dependency (pydantic) is already here, and it imports nothing from roqsim. roqsim
# itself is installed further down, for reading recordings. Contrast the nav extra below.
# Split into two layers so editing robovast/robovast_nav source doesn't force a
# full reinstall of the (large, slow) third-party dependency set.
#
# Layer 1 (heavy, rarely invalidated): install only the third-party dependencies.
# Its cache key is just pyproject.toml + poetry.lock, so source edits below don't
# touch it. --no-root skips the robovast project and --no-directory skips every
# path dependency (src/robovast_client, src/robovast_decode, src/robovast_data,
# src/robovast_nav, src/robovast_sim_roqsim); all six are installed in layer 2.
COPY pyproject.toml poetry.lock ./
RUN pip install --no-cache-dir poetry==1.8.2 \
 && poetry config virtualenvs.create false \
 && poetry install --only main --extras "qd optuna nav roqsim analysis notebooks fair sftp" \
        --no-root --no-directory --no-cache

# Layer 2 (cheap, invalidated by any source edit): copy the source and install
# the six local packages (robovast root + the robovast-client, robovast-decode,
# robovast-data, robovast-nav and robovast-sim-roqsim path deps) on top of the
# already-present dependencies. Poetry sees the heavy deps as satisfied, so this only
# builds/installs the six — fast.
COPY README.md ./
COPY src ./src
# The panel bundle, into the package that declares it as data -- so the wheel poetry builds
# below carries it. After `COPY src` (which would otherwise shadow it) and before the
# install (which is what packages it).
COPY --from=nav-panels-build /build/src/robovast_nav/robovast_nav/web/dist \
     ./src/robovast_nav/robovast_nav/web/dist
RUN poetry install --only main --extras "qd optuna nav roqsim analysis notebooks fair sftp" --no-cache

# The Kubernetes service implementation. It is a separate distribution that depends on robovast --
# not an extra of it -- so it cannot join the --extras string above and needs its own step.
# Without it the pod starts, serves, and then fails every create_campaign for want of an
# implementation: the service comes up looking healthy and can run nothing. Its dependencies
# resolve here rather than in layer 1, which costs a little cache; they are small next to
# the scientific stack layer 1 protects.
# Kept as its own layer against DL3059: consolidating with the RUN above is exactly what the
# comment rules out -- layer 1 exists to keep the scientific stack out of the cache key of
# everything that changes more often, and merging the two would put it back. The directive
# below has to be the last line before the instruction, so the reasoning goes here.
# hadolint ignore=DL3059
RUN pip install --no-cache-dir ./src/robovast_cluster

# roqsim and roqsim_ros_messages, to read a roqsim run's recording: the tables of the simulator's
# topics are built from its stored outputs through the converter the run's bridge published with,
# so their rows are the bridge's messages. Nothing here renders -- a camera is rebuilt in the run's
# own image -- but `import roqsim` imports MuJoCo, which binds an offscreen GL backend at import;
# on this CPU-only image roqsim selects osmesa, hence libosmesa6.
# hadolint ignore=DL3008
RUN apt-get update \
 && apt-get install -y --no-install-recommends libosmesa6 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=roqsim-src / /opt/roqsim
# hadolint ignore=DL3059
RUN pip install --no-cache-dir "mujoco>=4.0,<4.1" /opt/roqsim/roqsim /opt/roqsim/roqsim_ros_messages \
 && python -c "import roqsim_ros_messages.export"

# The built SPA + the env `robovast.service.app._ui_dist()` reads. The in-image
# path cannot be derived from the source tree (robovast is installed into
# site-packages here), so it is stated explicitly.
COPY --from=ui-build /ui/dist /opt/robovast/ui
ENV ROBOVAST_UI_DIST=/opt/robovast/ui

# The documentation the `search_docs` MCP tool serves, and the env it reads. Same reason
# the UI needs one: the tool's fallback walks *up* from its own module, which here is in
# site-packages with nothing above it, so without this the only doc source an agent has
# answers every query with "documentation directory not found".
#
# Placed under /opt/robovast because the page set is resolved relative to the docs
# directory's parent: README.md and each src/*/README.md are served as pages too, and
# those are already at that path.
COPY docs /opt/robovast/docs
ENV ROBOVAST_DOCS_DIR=/opt/robovast/docs
# The `.. literalinclude::` targets in docs/example.rst, which are repository paths
# outside docs/; and, under examples/, what `get_example` serves. Without the first that
# page renders as unreadable-file placeholders; without the second the tool has no
# catalog. `configs/examples/MANIFEST` travels with them and is what tells the tool which
# of those files are authored -- git cannot answer that here, because `.git` is not in
# the build context and nothing above site-packages is the repository.
COPY configs /opt/robovast/configs
ENV ROBOVAST_EXAMPLES_DIR=/opt/robovast/configs/examples

# The revision this image's `COPY src` came from, captured here because this is the ONLY
# point at which it is knowable. `get_app_version` asks git, from the directory the module
# lives in -- which in this image is site-packages, with no `.git` anywhere above it, so the
# lookup cannot succeed however present the git binary is. Without this the service could
# report only the package semver, which stays the same across every edit and so cannot answer
# the one question it is asked: is the change I just made loaded?
#
# Last, and deliberately: an ARG that changes on every commit invalidates every layer after
# it, so it goes after the expensive installs. Empty is honest -- `code_revision` then
# reports "" rather than a value that looks like a revision and is not.
#
# container/controller/build.sh (and therefore `make release-images`) passes this automatically
# from the checkout it lives in -- see container/image_stamp.sh. A `docker build` invoked by
# hand has to pass it itself:
#   docker build -f container/controller/Dockerfile \
#     --build-arg ROBOVAST_GIT_REVISION="$(git rev-parse --short HEAD)$(git status --porcelain \
#       | grep -q . && echo +dirty)" .
ARG ROBOVAST_GIT_REVISION=""
ENV ROBOVAST_GIT_REVISION=${ROBOVAST_GIT_REVISION}

# When, for the same reason and with one difference. A revision answers "is my change loaded?";
# this answers "how old is what is deployed?" -- the question an operator looking at an upgrade
# button actually has, and one a revision cannot answer without a checkout to resolve it against.
# It is an ENV rather than only a label because a container cannot read its own labels, which is
# why the revision is baked this way too.
#
# The difference: a revision changes per commit, this changes per *build*, so it invalidates
# everything after it on every build. That is why it sits after every install step -- what
# follows is ENV, LABEL, ARG and CMD instructions, no install work. Empty is honest; `build_date()` then reports "" rather than a
# timestamp that describes nothing.
ARG ROBOVAST_BUILD_DATE=""
ENV ROBOVAST_BUILD_DATE=${ROBOVAST_BUILD_DATE}

# The same fact as a label, for a different reader. The ENV answers "which code is the running
# service executing?"; these answer "which controller is sitting in this registry?" -- readable
# with `buildx imagetools inspect` from a *remote* image, without pulling it or starting
# anything, which is what checking a project before pointing a cluster at it needs. Standard OCI
# names, as container/robovast/Dockerfile already uses. In CI docker/metadata-action supplies its
# own --label here (a full sha), and a CLI --label wins over this instruction; locally these are
# the only source.
LABEL org.opencontainers.image.source="https://github.com/cps-test-lab/robovast"
LABEL org.opencontainers.image.revision="${ROBOVAST_GIT_REVISION}"
LABEL org.opencontainers.image.created="${ROBOVAST_BUILD_DATE}"

# Compatibility marker, the same contract as the ROS image: the build derives the value from
# COMPAT_VERSION in src/robovast/common/execution.py (container/image_stamp.sh). Without this
# label the image reports no protocol at all.
ARG ROBOVAST_COMPAT_VERSION
LABEL org.robovast.compat-version="${ROBOVAST_COMPAT_VERSION}"

# This image is the robovast-service image (and the source of the robovast the
# postprocessing Job's initContainer copies in). The campaign controller is a
# library, not an entrypoint — it runs inside the service process — so the
# default command is just a sane smoke check.
CMD ["vast", "--help"]
