"""Config version 5 -> 6: ``execution.timeout`` is the budget of one run.

In v5 ``timeout`` was the budget of a whole job, which ``runs_per_job`` could pack with several
runs. In v6 it is the budget of one run, and a job's deadline is that budget times the runs it
holds. A file that packed ``k`` runs behind ``timeout: T`` asked for ``T`` seconds for ``k``
runs; each run is now given ``ceil(T / k)``, the share the file allotted it.

``runs_per_job`` itself is kept as written: in both versions it bounds the runs one job holds,
and the current schema packs a configuration's own runs by it. Where that schema refuses it --
more than one run per job outside ``mode: base`` -- validation names it, rather than the step
dropping a packing the author asked for.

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

    out["version"] = 6
    return out
