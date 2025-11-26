# Copyright 2025 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

from dataclasses import dataclass

from pants.core.util_rules.external_tool import ExternalTool
from pants.core.util_rules.system_binaries import (
    BinaryPath,
    BinaryPathRequest,
    BinaryPathTest,
    SystemBinariesSubsystem,
    find_binary,
)
from pants.engine.platform import Platform
from pants.engine.rules import collect_rules, implicitly, rule
from pants.util.logging import LogLevel


class Uv(ExternalTool):
    """The uv tool from Astral, used to manage Python and install packages.
    """

    help = "The uv tool from Astral, used to manage Python and install packages."

    options_scope = "uv"
    name = "uv"

    default_version = "0.9.7"

    default_known_versions = [
        "0.9.7|macos_x86_64|41946d87e1576c297d6d3cca88b089b6942b8777a5a25e70de1ef8c57b94b9cf|19699509",
        "0.9.7|macos_arm64|35572b9619fc14d67fc1cd72582c3cfc5c9c66d97f310192e04f26fb3fe96005|18372336",
        "0.9.7|linux_x86_64|b26fcc8dfa1c39b5a5613445af3be3eefda45d9a39359bee271eafe34913583e|21420448",
        "0.9.7|linux_arm64|8b3d31a154673c6d357727d2083a33525b515589d153fa5b5455e1db9e9e6363|20300539",
    ]

    def generate_url(self, plat: Platform) -> str:
        plat_to_triple = {
            "macos_arm64": "aarch64-apple-darwin",
            "macos_x86_64": "x86_64-apple-darwin",
            "linux_arm64": "aarch64-unknown-linux-gnu",
            "linux_x86_64": "x86_64-unknown-linux-gnu",
        }
        triple = plat_to_triple.get(plat.value)
        if not triple:
            # Fallback to a neutral name to allow repos to override via known_versions url_override.
            triple = plat.value
        return f"https://github.com/astral-sh/uv/releases/download/{self.version}/uv-{triple}.tar.gz"

    def generate_exe(self, plat: Platform) -> str:
        # The tar.gz archives contain the binary at uv-{triple}/uv
        plat_to_triple = {
            "macos_arm64": "aarch64-apple-darwin",
            "macos_x86_64": "x86_64-apple-darwin",
            "linux_arm64": "aarch64-unknown-linux-gnu",
            "linux_x86_64": "x86_64-unknown-linux-gnu",
        }
        triple = plat_to_triple.get(plat.value, plat.value)
        return f"./uv-{triple}/uv"


@dataclass(frozen=True)
class UvBinary(BinaryPath):
    """The `uv` binary found on the system."""


@rule(desc="Finding the `uv` binary", level=LogLevel.DEBUG)
async def get_uv(
    system_binaries_env: SystemBinariesSubsystem.EnvironmentAware,
) -> UvBinary:
    """Find the uv binary on the system.

    This uses the system binary approach (similar to Docker) rather than downloading,
    which is necessary for cross-platform builds where the downloaded binary may not
    match the execution environment (e.g., x86_64 image running on aarch64 host).
    """
    search_path = system_binaries_env.system_binary_paths

    request = BinaryPathRequest(
        binary_name="uv",
        search_path=search_path,
        test=BinaryPathTest(args=["--version"]),
    )
    paths = await find_binary(request, **implicitly())
    first_path = paths.first_path_or_raise(
        request, rationale="generate Python lockfiles with pylock format"
    )

    return UvBinary(first_path.path, first_path.fingerprint)


def rules():
    return collect_rules()


