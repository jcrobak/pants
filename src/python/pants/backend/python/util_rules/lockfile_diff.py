# Copyright 2022 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

import toml
from packaging.version import Version, parse

from pants.backend.python.util_rules.pex_requirements import (
    LoadedLockfileRequest,
    Lockfile,
    is_pylock_path,
    load_lockfile,
    strip_comments_from_pex_json_lockfile,
)
from pants.base.exceptions import EngineError
from pants.core.goals.generate_lockfiles import LockfileDiff, LockfilePackages, PackageName
from pants.engine.fs import Digest
from pants.engine.intrinsics import get_digest_contents
from pants.engine.rules import implicitly
from pants.util.frozendict import FrozenDict

logger = logging.getLogger(__name__)


@dataclass(frozen=True, order=True)
class PythonRequirementVersion:
    _parsed: Version

    @classmethod
    def parse(cls, version: str) -> PythonRequirementVersion:
        return cls(parse(version))

    def __str__(self) -> str:
        return str(self._parsed)

    def __getattr__(self, key: str) -> Any:
        return getattr(self._parsed, key)


def _pylock_requirements(
    lockfile_data: Mapping[str, Any] | None, path: str | None = None
) -> LockfilePackages:
    """Extract requirements from a pylock.toml structure."""
    if not lockfile_data:
        return LockfilePackages({})

    try:
        # pylock.toml uses [[packages]] array structure (PEP 751)
        packages = lockfile_data.get("packages", [])
        requirements = {
            PackageName(pkg["name"]): PythonRequirementVersion.parse(pkg["version"])
            for pkg in packages
            if "name" in pkg and "version" in pkg
        }
    except (KeyError, ValueError) as e:
        if path:
            logger.warning(f"{path}: Failed to parse pylock.toml: {e}")
        requirements = {}

    return LockfilePackages(requirements)


def _pex_lockfile_requirements(
    lockfile_data: Mapping[str, Any] | None, path: str | None = None
) -> LockfilePackages:
    if not lockfile_data:
        return LockfilePackages({})

    try:
        # Setup generators
        locked_resolves = (
            (
                (PackageName(r["project_name"]), PythonRequirementVersion.parse(r["version"]))
                for r in resolve["locked_requirements"]
            )
            for resolve in lockfile_data["locked_resolves"]
        )
        requirements = dict(itertools.chain.from_iterable(locked_resolves))
    except KeyError as e:
        if path:
            logger.warning(f"{path}: Failed to parse lockfile: {e}")

        requirements = {}

    return LockfilePackages(requirements)


async def _parse_lockfile(lockfile: Lockfile) -> FrozenDict[str, Any] | None:
    try:
        loaded = await load_lockfile(LoadedLockfileRequest(lockfile), **implicitly())
        fc = await get_digest_contents(loaded.lockfile_digest)
        parsed = await _parse_lockfile_content(next(iter(fc)).content, lockfile.url)
        return parsed
    except EngineError:
        # May fail in case the file doesn't exist, which is expected when parsing the "old" lockfile
        # the first time a new lockfile is generated.
        return None


async def _parse_lockfile_content(content: bytes, url: str) -> FrozenDict[str, Any] | None:
    # Detect if this is a pylock.toml file
    path = PurePath(url)
    is_pylock = is_pylock_path(path.as_posix())

    try:
        if is_pylock:
            # Parse as TOML
            parsed_lockfile = toml.loads(content.decode())
        else:
            # Parse as JSON (PEX format)
            parsed_lockfile = json.loads(content)
        return FrozenDict.deep_freeze(parsed_lockfile)
    except (json.JSONDecodeError, toml.TomlDecodeError, UnicodeDecodeError) as e:
        logger.debug(f"{url}: Failed to parse lockfile contents: {e}")
        return None


async def _generate_python_lockfile_diff(
    digest: Digest, resolve_name: str, path: str
) -> LockfileDiff:
    new_digest_contents = await get_digest_contents(digest)
    new_content = next(c for c in new_digest_contents if c.path == path).content

    # For JSON, strip // comments before parsing (they're not valid JSON).
    # For TOML, comments are valid syntax - the parser will ignore them automatically.
    is_pylock = is_pylock_path(path)
    if not is_pylock:
        new_content = strip_comments_from_pex_json_lockfile(new_content)

    new = await _parse_lockfile_content(new_content, path)
    old = await _parse_lockfile(
        Lockfile(
            url=path,
            url_description_of_origin="existing lockfile",
            resolve_name=resolve_name,
        )
    )

    # Use appropriate parser based on lockfile format
    if is_pylock:
        old_requirements = _pylock_requirements(old, path)
        new_requirements = _pylock_requirements(new, path)
    else:
        old_requirements = _pex_lockfile_requirements(old)
        new_requirements = _pex_lockfile_requirements(new, path)

    return LockfileDiff.create(
        path=path,
        resolve_name=resolve_name,
        old=old_requirements,
        new=new_requirements,
    )
