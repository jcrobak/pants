# Copyright 2021 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import itertools
import logging
import os
import os.path
from collections import defaultdict
from dataclasses import dataclass
from operator import itemgetter
from typing import Any

import toml

from pants.backend.python.subsystems.python_tool_base import PythonToolBase
from pants.backend.python.subsystems.setup import LockfileGenerator, PythonSetup
from pants.backend.python.target_types import (
    PythonRequirementFindLinksField,
    PythonRequirementResolveField,
    PythonRequirementsField,
)
from pants.backend.python.util_rules.interpreter_constraints import InterpreterConstraints
from pants.backend.python.util_rules.lockfile_diff import _generate_python_lockfile_diff
from pants.backend.python.util_rules.lockfile_metadata import PythonLockfileMetadata
from pants.backend.python.util_rules.pex import find_interpreter
from pants.backend.python.util_rules.pex_cli import PexCliProcess, maybe_log_pex_stderr
from pants.backend.python.util_rules.pex_environment import PexSubsystem
from pants.backend.python.util_rules.pex_requirements import (
    PexRequirements,
    ResolvePexConfig,
    ResolvePexConfigRequest,
    determine_resolve_pex_config,
)
from pants.backend.python.util_rules.uv import Uv
from pants.core.goals.generate_lockfiles import (
    DEFAULT_TOOL_LOCKFILE,
    GenerateLockfile,
    GenerateLockfileResult,
    GenerateLockfilesSubsystem,
    KnownUserResolveNames,
    KnownUserResolveNamesRequest,
    RequestedUserResolveNames,
    UserGenerateLockfiles,
    WrappedGenerateLockfile,
)
from pants.core.goals.resolves import ExportableTool
from pants.core.util_rules.external_tool import download_external_tool
from pants.core.util_rules.lockfile_metadata import calculate_invalidation_digest
from pants.engine.fs import CreateDigest, Digest, FileContent, MergeDigests
from pants.engine.internals.synthetic_targets import SyntheticAddressMaps, SyntheticTargetsRequest
from pants.engine.internals.target_adaptor import TargetAdaptor
from pants.engine.intrinsics import create_digest, get_digest_contents, merge_digests
from pants.engine.platform import Platform
from pants.engine.process import Process, ProcessCacheScope, fallible_to_exec_result_or_raise
from pants.engine.rules import collect_rules, implicitly, rule
from pants.engine.target import AllTargets
from pants.engine.unions import UnionMembership, UnionRule
from pants.option.subsystem import _construct_subsystem
from pants.util.docutil import bin_name
from pants.util.logging import LogLevel
from pants.util.ordered_set import FrozenOrderedSet
from pants.util.pip_requirement import PipRequirement
from pants.util.strutil import softwrap

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GeneratePythonLockfile(GenerateLockfile):
    requirements: FrozenOrderedSet[str]
    find_links: FrozenOrderedSet[str]
    interpreter_constraints: InterpreterConstraints

    @property
    def requirements_hex_digest(self) -> str:
        """Produces a hex digest of the requirements input for this lockfile."""
        return calculate_invalidation_digest(self.requirements)


@rule
async def wrap_python_lockfile_request(request: GeneratePythonLockfile) -> WrappedGenerateLockfile:
    return WrappedGenerateLockfile(request)


@dataclass(frozen=True)
class _PipArgsAndConstraintsSetup:
    resolve_config: ResolvePexConfig
    args: tuple[str, ...]
    digest: Digest


async def _setup_pip_args_and_constraints_file(resolve_name: str) -> _PipArgsAndConstraintsSetup:
    resolve_config = await determine_resolve_pex_config(
        ResolvePexConfigRequest(resolve_name), **implicitly()
    )

    args = list(resolve_config.pex_args())
    digests: list[Digest] = []

    if resolve_config.constraints_file:
        args.append(f"--constraints={resolve_config.constraints_file.path}")
        digests.append(resolve_config.constraints_file.digest)

    input_digest = await merge_digests(MergeDigests(digests))
    return _PipArgsAndConstraintsSetup(resolve_config, tuple(args), input_digest)


async def _detect_execution_platform(configured_platform: Platform) -> Platform:
    """Detect the actual execution platform at runtime.

    This handles cases where podman/Docker doesn't respect the platform setting
    (e.g., image is amd64/x86_64 but container runs as aarch64).
    """
    # Run uname -m to detect actual architecture
    uname_result = await fallible_to_exec_result_or_raise(
        **implicitly(
            Process(
                ["uname", "-m"],
                description="Detect execution platform architecture",
                level=LogLevel.DEBUG,
                cache_scope=ProcessCacheScope.PER_SESSION,
            )
        )
    )
    arch = uname_result.stdout.strip().decode().lower()

    # Map uname -m output to Platform
    # For Linux, we only care about the architecture
    if configured_platform.value.startswith("linux_"):
        if arch in ("x86_64", "amd64"):
            return Platform.linux_x86_64
        elif arch in ("aarch64", "arm64"):
            return Platform.linux_arm64
        # If we can't detect, fall back to configured platform
        logger.warning(
            f"Could not detect execution platform from uname -m output '{arch}', "
            f"using configured platform {configured_platform}"
        )
        return configured_platform

    # For macOS, use configured platform (uname detection happens at host level)
    return configured_platform


@rule(desc="Generate Python lockfile", level=LogLevel.DEBUG)
async def generate_lockfile(
    req: GeneratePythonLockfile,
    generate_lockfiles_subsystem: GenerateLockfilesSubsystem,
    python_setup: PythonSetup,
    pex_subsystem: PexSubsystem,
    uv: Uv,
    platform: Platform,
) -> GenerateLockfileResult:
    if not req.requirements:
        raise ValueError(
            f"Cannot generate lockfile with no requirements. Please add some requirements to {req.resolve_name}."
        )

    pip_args_setup = await _setup_pip_args_and_constraints_file(req.resolve_name)
    # Pylock uses "#" for comments (TOML format), PEX uses "//" (JSON format)
    header_delimiter = "#" if python_setup.lockfile_generator is LockfileGenerator.PYLOCK else "//"

    if python_setup.lockfile_generator is LockfileGenerator.PYLOCK:
        # Validate that the lockfile filename matches uv's requirements for pylock.toml format.
        # uv lock requires the filename to start with "pylock." and end with ".toml"
        lockfile_basename = os.path.basename(req.lockfile_dest)
        if not (lockfile_basename.startswith("pylock.") and lockfile_basename.endswith(".toml")):
            raise ValueError(
                softwrap(
                    f"""
                    When using `[python].lockfile_generator = "pylock"`, the lockfile filename must
                    start with `pylock.` and end with `.toml` (e.g., `pylock.toml`, `pylock.python-default.toml`).

                    The lockfile path for resolve `{req.resolve_name}` is `{req.lockfile_dest}`, which
                    doesn't match this requirement.

                    Please update `[python].resolves.{req.resolve_name}` to use a filename like
                    `pylock.toml` or update the filename to match the required pattern.
                    """
                )
            )

        uv_python_version = req.interpreter_constraints.minimum_python_version(
            python_setup.interpreter_versions_universe
        )

        # Detect the actual execution platform at runtime to handle cases where
        # podman/Docker doesn't respect the platform setting (e.g., configured as x86_64
        # but actually running as aarch64)
        actual_platform = await _detect_execution_platform(platform)
        uv_tool = await download_external_tool(uv.get_request(actual_platform))
        uv_tool_relpath = "uv"

        uv_exe_path = os.path.join(uv_tool_relpath, uv_tool.exe.lstrip("./"))

        # Build complete pyproject.toml with all dependencies and configuration
        pyproject_toml = "pyproject.toml"

        pyproject_dict: dict[str, Any] = {
            "project": {
                "name": "pants-lockfile-generator",
                "version": "0.0.0",
                "requires-python": f">={uv_python_version or '3.7'}",
                "dependencies": list(req.requirements),
            },
        }

        tool_uv = {}

        # Add override-dependencies section if we have overrides
        if pip_args_setup.resolve_config.overrides:
            tool_uv["override-dependencies"] = list(pip_args_setup.resolve_config.overrides)

        # Add constraint-dependencies section if we have constraints
        if pip_args_setup.resolve_config.constraints_file:
            tool_uv["constraint-dependencies"] = [
                str(constraint)
                for constraint in pip_args_setup.resolve_config.constraints_file.constraints
            ]

        if tool_uv:
            pyproject_dict["tool"] = {"uv": tool_uv}

        # Serialize to TOML
        pyproject_toml_content = toml.dumps(pyproject_dict)
        pyproject_digest = await create_digest(
            CreateDigest([FileContent(pyproject_toml, pyproject_toml_content.encode())])
        )

        # Merge input digests (including constraints file if present)
        input_digests = [pyproject_digest]
        if pip_args_setup.resolve_config.constraints_file:
            input_digests.append(pip_args_setup.resolve_config.constraints_file.digest)
        current = await merge_digests(MergeDigests(tuple(input_digests)))

        # Build uv lock args from resolve config
        uv_lock_args: list[str] = ["lock"]

        # Map Python version
        if uv_python_version:
            uv_lock_args.extend(["--python", uv_python_version])

        # Map indexes
        if pip_args_setup.resolve_config.indexes:
            # First index is the default, rest are extra indexes
            for i, index in enumerate(pip_args_setup.resolve_config.indexes):
                if i == 0:
                    uv_lock_args.extend(["--default-index", index])
                else:
                    uv_lock_args.extend(["--index", index])

        # Map find-links
        for fl in pip_args_setup.resolve_config.find_links:
            uv_lock_args.extend(["--find-links", fl])

        # Map no-binary
        if pip_args_setup.resolve_config.no_binary:
            for pkg in pip_args_setup.resolve_config.no_binary:
                uv_lock_args.extend(["--no-binary-package", pkg])

        # Map only-binary using --no-build (equivalent to --only-binary in pip)
        if pip_args_setup.resolve_config.only_binary:
            # Check if :all: is in the list (which means all packages)
            if ":all:" in pip_args_setup.resolve_config.only_binary:
                uv_lock_args.append("--no-build")
            else:
                # For specific packages, use --no-build-package
                for pkg in pip_args_setup.resolve_config.only_binary:
                    uv_lock_args.extend(["--no-build-package", pkg])

        # Use uv lock to generate lockfile from pyproject.toml
        uv_lock_argv = [
            uv_exe_path,
            *uv_lock_args,
        ]
        uv_lock_result = await fallible_to_exec_result_or_raise(
            **implicitly(
                Process(
                    argv=tuple(uv_lock_argv),
                    input_digest=current,
                    output_files=("uv.lock",),
                    description=f"Generate lockfile for {req.resolve_name}",
                    level=LogLevel.DEBUG,
                    cache_scope=ProcessCacheScope.PER_SESSION,
                    immutable_input_digests={uv_tool_relpath: uv_tool.digest},
                )
            )
        )
        current = await merge_digests(MergeDigests((current, uv_lock_result.output_digest)))

        # Now use uv export to generate pylock.toml from the project's lockfile
        uv_export_argv = [
            uv_exe_path,
            "export",
            "-q",
            "--format",
            "pylock.toml",
            "--no-emit-project",
            "-o",
            req.lockfile_dest,
        ]
        result = await fallible_to_exec_result_or_raise(
            **implicitly(
                Process(
                    argv=tuple(uv_export_argv),
                    input_digest=current,
                    output_files=(req.lockfile_dest,),
                    description=f"Export pylock.toml for {req.resolve_name}",
                    level=LogLevel.DEBUG,
                    cache_scope=ProcessCacheScope.PER_SESSION,
                    immutable_input_digests={uv_tool_relpath: uv_tool.digest},
                )
            )
        )
    else:
        python = await find_interpreter(req.interpreter_constraints, **implicitly())

        result = await fallible_to_exec_result_or_raise(
            **implicitly(
                PexCliProcess(
                    subcommand=("lock", "create"),
                    extra_args=(
                        f"--output={req.lockfile_dest}",
                        # See https://github.com/pantsbuild/pants/issues/12458. For now, we always
                        # generate universal locks because they have the best compatibility. We may
                        # want to let users change this, as `style=strict` is safer.
                        "--style=universal",
                        "--pip-version",
                        python_setup.pip_version,
                        "--resolver-version",
                        "pip-2020-resolver",
                        "--preserve-pip-download-log",
                        "pex-pip-download.log",
                        # PEX files currently only run on Linux and Mac machines; so we hard code this
                        # limit on lock universality to avoid issues locking due to irrelevant
                        # Windows-only dependency issues. See this Pex issue that originated from a
                        # Pants user issue presented in Slack:
                        #   https://github.com/pex-tool/pex/issues/1821
                        #
                        # At some point it will probably make sense to expose `--target-system` for
                        # configuration.
                        "--target-system",
                        "linux",
                        "--target-system",
                        "mac",
                        # This makes diffs more readable when lockfiles change.
                        "--indent=2",
                        f"--python-path={python.path}",
                        *(f"--find-links={link}" for link in req.find_links),
                        *pip_args_setup.args,
                        *req.interpreter_constraints.generate_pex_arg_list(),
                        *(
                            f"--override={override}"
                            for override in pip_args_setup.resolve_config.overrides
                        ),
                        *req.requirements,
                    ),
                    additional_input_digest=pip_args_setup.digest,
                    output_files=(req.lockfile_dest,),
                    description=f"Generate lockfile for {req.resolve_name}",
                    # Instead of caching lockfile generation with LMDB, we instead use the invalidation
                    # scheme from `lockfile_metadata.py` to check for stale/invalid lockfiles. This is
                    # necessary so that our invalidation is resilient to deleting LMDB or running on a
                    # new machine.
                    #
                    # We disable caching with LMDB so that when you generate a lockfile, you always get
                    # the most up-to-date snapshot of the world. This is generally desirable and also
                    # necessary to avoid an awkward edge case where different developers generate
                    # different lockfiles even when generating at the same time. See
                    # https://github.com/pantsbuild/pants/issues/12591.
                    cache_scope=ProcessCacheScope.PER_SESSION,
                )
            )
        )

        maybe_log_pex_stderr(result.stderr, pex_subsystem.verbosity)
    metadata = PythonLockfileMetadata.new(
        valid_for_interpreter_constraints=req.interpreter_constraints,
        requirements={
            PipRequirement.parse(
                i,
                description_of_origin=f"the lockfile {req.lockfile_dest} for the resolve {req.resolve_name}",
            )
            for i in req.requirements
        },
        manylinux=pip_args_setup.resolve_config.manylinux,
        requirement_constraints=(
            set(pip_args_setup.resolve_config.constraints_file.constraints)
            if pip_args_setup.resolve_config.constraints_file
            else set()
        ),
        only_binary=set(pip_args_setup.resolve_config.only_binary),
        no_binary=set(pip_args_setup.resolve_config.no_binary),
        excludes=set(pip_args_setup.resolve_config.excludes),
        overrides=set(pip_args_setup.resolve_config.overrides),
        sources=set(pip_args_setup.resolve_config.sources),
    )
    regenerate_command = (
        generate_lockfiles_subsystem.custom_command
        or f"{bin_name()} generate-lockfiles --resolve={req.resolve_name}"
    )
    if python_setup.separate_lockfile_metadata_file:
        descr = f"This lockfile was generated by Pants. To regenerate, run: {regenerate_command}"
        metadata_digest = await create_digest(
            CreateDigest(
                [
                    FileContent(
                        PythonLockfileMetadata.metadata_location_for_lockfile(req.lockfile_dest),
                        metadata.to_json(with_description=descr).encode(),
                    ),
                ]
            )
        )
        final_lockfile_digest = await merge_digests(
            MergeDigests([metadata_digest, result.output_digest])
        )
    else:
        initial_lockfile_digest_contents = await get_digest_contents(result.output_digest)
        # Find the lockfile content (it may be at req.lockfile_dest or lock.json depending on path)
        lockfile_content = None
        for content in initial_lockfile_digest_contents:
            if content.path == req.lockfile_dest or content.path == "lock.json":
                lockfile_content = content.content
                break
        if lockfile_content is None:
            raise ValueError(
                f"Could not find lockfile output in {[c.path for c in initial_lockfile_digest_contents]}"
            )
        lockfile_with_header = metadata.add_header_to_lockfile(
            lockfile_content,
            regenerate_command=regenerate_command,
            delimeter=header_delimiter,
        )
        final_lockfile_digest = await create_digest(
            CreateDigest(
                [
                    FileContent(req.lockfile_dest, lockfile_with_header),
                ]
            )
        )

    if req.diff:
        diff = await _generate_python_lockfile_diff(
            final_lockfile_digest, req.resolve_name, req.lockfile_dest
        )
    else:
        diff = None

    return GenerateLockfileResult(final_lockfile_digest, req.resolve_name, req.lockfile_dest, diff)


class RequestedPythonUserResolveNames(RequestedUserResolveNames):
    pass


class KnownPythonUserResolveNamesRequest(KnownUserResolveNamesRequest):
    pass


@rule
async def determine_python_user_resolves(
    _: KnownPythonUserResolveNamesRequest,
    python_setup: PythonSetup,
    union_membership: UnionMembership,
) -> KnownUserResolveNames:
    """Find all know Python resolves, from both user-created resolves and internal tools."""
    python_tool_resolves = ExportableTool.filter_for_subclasses(union_membership, PythonToolBase)

    tools_using_default_resolve = [
        resolve_name
        for resolve_name, subsystem_cls in python_tool_resolves.items()
        if (await _construct_subsystem(subsystem_cls)).install_from_resolve is None
    ]

    return KnownUserResolveNames(
        names=(
            *python_setup.resolves.keys(),
            *tools_using_default_resolve,
        ),  # the order of the keys doesn't matter since shadowing is done in `setup_user_lockfile_requests`
        option_name="[python].resolves",
        requested_resolve_names_cls=RequestedPythonUserResolveNames,
    )


@rule
async def setup_user_lockfile_requests(
    requested: RequestedPythonUserResolveNames,
    all_targets: AllTargets,
    python_setup: PythonSetup,
    union_membership: UnionMembership,
) -> UserGenerateLockfiles:
    """Transform the names of resolves requested into the `GeneratePythonLockfile` request object.

    Shadowing is done here by only checking internal resolves if the resolve is not a user-created
    resolve.
    """
    if not (python_setup.enable_resolves and python_setup.resolves_generate_lockfiles):
        return UserGenerateLockfiles()

    resolve_to_requirements_fields = defaultdict(set)
    find_links: set[str] = set()
    for tgt in all_targets:
        if not tgt.has_fields((PythonRequirementResolveField, PythonRequirementsField)):
            continue
        resolve = tgt[PythonRequirementResolveField].normalized_value(python_setup)
        resolve_to_requirements_fields[resolve].add(tgt[PythonRequirementsField])
        find_links.update(tgt[PythonRequirementFindLinksField].value or ())

    tools = ExportableTool.filter_for_subclasses(union_membership, PythonToolBase)

    out = set()
    for resolve in requested:
        if resolve in python_setup.resolves:
            out.add(
                GeneratePythonLockfile(
                    requirements=PexRequirements.req_strings_from_requirement_fields(
                        resolve_to_requirements_fields[resolve]
                    ),
                    find_links=FrozenOrderedSet(find_links),
                    interpreter_constraints=InterpreterConstraints(
                        python_setup.resolves_to_interpreter_constraints.get(
                            resolve, python_setup.interpreter_constraints
                        )
                    ),
                    resolve_name=resolve,
                    lockfile_dest=python_setup.resolves[resolve],
                    diff=False,
                )
            )
        else:
            tool_cls: type[PythonToolBase] = tools[resolve]
            tool = await _construct_subsystem(tool_cls)

            # TODO: we shouldn't be managing default ICs in lockfile identification.
            #   We should find a better place to do this or a better way to default
            if tool.register_interpreter_constraints:
                ic = tool.interpreter_constraints
            else:
                ic = InterpreterConstraints(tool.default_interpreter_constraints)

            out.add(
                GeneratePythonLockfile(
                    requirements=FrozenOrderedSet(sorted(tool.requirements)),
                    find_links=FrozenOrderedSet(find_links),
                    interpreter_constraints=ic,
                    resolve_name=resolve,
                    lockfile_dest=DEFAULT_TOOL_LOCKFILE,
                    diff=False,
                )
            )

    return UserGenerateLockfiles(out)


@dataclass(frozen=True)
class PythonSyntheticLockfileTargetsRequest(SyntheticTargetsRequest):
    """Register the type used to create synthetic targets for Python lockfiles.

    As the paths for all lockfiles are known up-front, we set the `path` field to
    `SyntheticTargetsRequest.SINGLE_REQUEST_FOR_ALL_TARGETS` so that we get a single request for all
    our synthetic targets rather than one request per directory.
    """

    path: str = SyntheticTargetsRequest.SINGLE_REQUEST_FOR_ALL_TARGETS


def synthetic_lockfile_target_name(resolve: str) -> str:
    return f"_{resolve}_lockfile"


@rule
async def python_lockfile_synthetic_targets(
    request: PythonSyntheticLockfileTargetsRequest,
    python_setup: PythonSetup,
) -> SyntheticAddressMaps:
    if not python_setup.enable_synthetic_lockfiles:
        return SyntheticAddressMaps()

    resolves = [
        (os.path.dirname(lockfile), os.path.basename(lockfile), name)
        for name, lockfile in python_setup.resolves.items()
    ]

    return SyntheticAddressMaps.for_targets_request(
        request,
        [
            (
                os.path.join(spec_path, "BUILD.python-lockfiles"),
                tuple(
                    TargetAdaptor(
                        "_lockfiles",
                        name=synthetic_lockfile_target_name(name),
                        sources=(lockfile,),
                        __description_of_origin__=f"the [python].resolves option {name!r}",
                    )
                    for _, lockfile, name in lockfiles
                ),
            )
            for spec_path, lockfiles in itertools.groupby(sorted(resolves), key=itemgetter(0))
        ],
    )


def rules():
    return (
        *collect_rules(),
        UnionRule(GenerateLockfile, GeneratePythonLockfile),
        UnionRule(KnownUserResolveNamesRequest, KnownPythonUserResolveNamesRequest),
        UnionRule(RequestedUserResolveNames, RequestedPythonUserResolveNames),
        UnionRule(SyntheticTargetsRequest, PythonSyntheticLockfileTargetsRequest),
    )
