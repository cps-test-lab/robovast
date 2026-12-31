# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A distribution that imports a sibling requires it.

In this tree every sibling is installed, so an import of one that the importing distribution
does not declare works here and fails in a standalone install of it, far from the cause.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

#: The siblings an import names, by module.
SIBLINGS = {"robovast_client": "robovast-client", "robovast_data": "robovast-data",
            "robovast_decode": "robovast-decode", "robovast_nav": "robovast-nav"}

_IMPORT = re.compile(r"^\s*(?:from|import)\s+(robovast_[a-z]+)\b", re.M)


def _requires(manifest: Path) -> set:
    text = manifest.read_text()
    block = text.split("[tool.poetry.dependencies]", 1)[1].split("\n[", 1)[0]
    return set(re.findall(r"^(robovast[-a-z]*)\s*=", block, re.M))


def test_every_sibling_a_distribution_imports_is_one_it_requires():
    through_robovast = _requires(REPO / "pyproject.toml")
    for manifest in sorted((REPO / "src").glob("*/pyproject.toml")):
        package = manifest.parent
        requires = _requires(manifest)
        if "robovast" in requires:
            requires |= through_robovast
        imported = {SIBLINGS[m] for path in package.rglob("*.py")
                    for m in _IMPORT.findall(path.read_text())
                    if m in SIBLINGS and m != package.name}
        missing = imported - requires
        assert not missing, (f"{package.name} imports {sorted(missing)} and does not require "
                             "it: a standalone install of it cannot import it")
