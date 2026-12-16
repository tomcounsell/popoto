"""Build requirements that are also in ``uv.lock`` must be declared in a
``[dependency-groups]`` group too, with the same specifier (CLAUDE.md,
Dependency Updates).

Dependabot's uv updater treats a package declared only under
``[build-system] requires`` as build-only and never updates ``uv.lock`` for it;
under ``versioning-strategy: lockfile-only`` that update changes no file and
fails the whole job. setuptools is both a build requirement and locked (via
torch), so it is listed in the ``build`` group as well. No Redis, no network.
"""

from __future__ import annotations

import pathlib
import re

import pytest

tomllib = pytest.importorskip("tomllib")

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*)")


def _split(requirement: str) -> tuple[str, str]:
    """``"Setup_Tools[x] >= 83 ; marker"`` -> ``("setup-tools", ">=83")``."""
    match = _NAME.match(requirement)
    assert match, requirement
    name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
    return name, match.group(2).replace(" ", "")


def missing_group_declarations(pyproject: dict, lock: dict) -> list[str]:
    """Return a message for each locked build requirement lacking a matching
    dependency-group entry; empty when the invariant holds."""
    locked = {_split(p["name"])[0] for p in lock.get("package", [])}
    grouped: dict[str, set[str]] = {}
    for entries in pyproject.get("dependency-groups", {}).values():
        for entry in entries:
            if isinstance(entry, str):
                name, spec = _split(entry)
                grouped.setdefault(name, set()).add(spec)
    problems = []
    for requirement in pyproject.get("build-system", {}).get("requires", []):
        name, spec = _split(requirement)
        if name not in locked:
            continue
        if name not in grouped:
            problems.append(f"{name}: in [build-system] and uv.lock, no group")
        elif spec not in grouped[name]:
            problems.append(f"{name}: build floor {spec!r} != group {grouped[name]}")
    return problems


def _pyproject(requires, groups=None):
    data = {"build-system": {"requires": requires}}
    if groups is not None:
        data["dependency-groups"] = groups
    return data


_LOCK = {"package": [{"name": "setuptools"}, {"name": "torch"}]}


def test_repository_build_requirements_are_grouped():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
    assert missing_group_declarations(pyproject, lock) == []
    # The case that broke Dependabot is actually covered, not vacuously passed.
    assert "setuptools" in {p["name"] for p in lock["package"]}
    assert "setuptools>=83" in pyproject["dependency-groups"]["build"]


def test_group_removed_fails():
    problems = missing_group_declarations(_pyproject(["setuptools>=83"]), _LOCK)
    assert problems == ["setuptools: in [build-system] and uv.lock, no group"]


def test_differing_floor_fails():
    pyproject = _pyproject(["setuptools>=84"], {"build": ["setuptools>=83"]})
    assert len(missing_group_declarations(pyproject, _LOCK)) == 1


def test_build_only_package_not_in_lock_is_exempt():
    pyproject = _pyproject(["setuptools>=83", "wheel"], {"build": ["setuptools>=83"]})
    assert missing_group_declarations(pyproject, _LOCK) == []


def test_names_normalised_and_extras_markers_ignored():
    pyproject = _pyproject(
        ["Setup.Tools >= 83"],
        {
            "other": [{"include-group": "x"}],
            "build": ["setup_tools[ssl]>=83 ; python_version >= '3.11'"],
        },
    )
    lock = {"package": [{"name": "setup-tools"}]}
    assert missing_group_declarations(pyproject, lock) == []
    # Not vacuous: the same names without the group entry are caught.
    del pyproject["dependency-groups"]["build"]
    assert len(missing_group_declarations(pyproject, lock)) == 1
