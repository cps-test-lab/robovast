"""Config version 5 -> 6: ``execution.timeout`` is the budget of one run.

In v5 ``timeout`` was the budget of a whole job, which ``runs_per_job`` could pack with several
runs. In v6 it is the budget of one run, and a job's deadline is that budget times the runs it
holds. A file that packed ``k`` runs behind ``timeout: T`` asked for ``T`` seconds for ``k``
runs; each run is now given ``ceil(T / k)``, the share the file allotted it.

``runs_per_job`` is kept where the file says ``mode: base`` and dropped under every other mode,
the default included. The current schema packs runs by it in the stepped shape only, so under
``base`` it keeps the packing the author asked for, and anywhere else it is a packing the
current schema refuses, which an archived campaign must not fail on.

**An exception to the ladder's append-only rule** (``migrations/README.md``): keeping the key
under ``base`` is an edit to a shipped step. It changes only what a packed ``base`` file becomes
-- one that would otherwise run as one job per run -- and the golden fixtures
``v5_to_v6.packed_*`` pin both branches.

At ``runs_per_job: 1`` the two meanings of ``timeout`` coincide, so it is left exactly as the
author wrote it, comments and all.

**Pure ``dict`` -> ``dict``.** Nothing here may import :mod:`robovast.common.config`;
``test_migration_purity`` enforces it. Deep-copy the input and mutate the copy -- never
``dict(raw)``, which drops a ruamel ``CommentedMap``'s comments.
"""

import copy


def migrate(raw: dict) -> dict:
    """Return *raw* restructured as a version 6 config. Does not mutate the input."""
    out = copy.deepcopy(raw)

    execution = out.get("execution")
    if isinstance(execution, dict):
        runs_per_job = execution.get("runs_per_job")
        # Guarded on both values being sane rather than coerced: a malformed timeout is the
        # schema's to reject, and rewriting it here would hide where it came from.
        timeout = execution.get("timeout")
        if (isinstance(timeout, int) and not isinstance(timeout, bool)
                and isinstance(runs_per_job, int) and not isinstance(runs_per_job, bool)
                and runs_per_job > 1):
            execution["timeout"] = -(-timeout // runs_per_job)
        if execution.get("mode") != "base":
            execution.pop("runs_per_job", None)

    out["version"] = 6
    return out
