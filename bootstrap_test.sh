#!/usr/bin/env bash

# This script bootstraps a minimal Pants repo, generates a lockfile, and builds a pex file.
# It uses mktempd to create a temporary repo and heredocs to write files.

set -euo pipefail

# Get the directory where this script is located (the pants repo root)
PANTS_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Create a temporary directory for our test repo
# Note: mktempd is not a standard command, using mktemp -d instead
TEST_REPO=$(mktemp -d)
#trap "rm -rf '${TEST_REPO}'" EXIT

echo "Created test repo at: ${TEST_REPO}"
cd "${TEST_REPO}"

# Create pants.toml with minimal configuration
cat > pants.toml <<'EOF'
[GLOBAL]
pants_version = "2.24.0.dev0"

backend_packages.add = [
  "pants.backend.python",
]

[python]
enable_resolves = true
resolves_generate_lockfiles = true
lockfile_generator = "pylock"
interpreter_constraints = ["CPython>=3.9,<4"]

[python.resolves]
python-default = "pylock.python-default.toml"

EOF

# Create source root structure
mkdir -p src/python/hello

# Create a simple Python module
cat > src/python/hello/__init__.py <<'EOF'
"""A simple hello module."""
EOF

# Create the main Python file
cat > src/python/hello/main.py <<'EOF'
#!/usr/bin/env python3
"""A simple hello world application."""

import sys

def main():
    """Print a greeting."""
    if len(sys.argv) > 1:
        name = sys.argv[1]
    else:
        name = "world"
    print(f"Hello, {name}!")

if __name__ == "__main__":
    main()
EOF

# Create BUILD file with python_sources and pex_binary targets
cat > src/python/hello/BUILD <<'EOF'
python_sources(
    name="lib",
)

pex_binary(
    name="bin",
    entry_point="main.py",
    dependencies=[":lib"],
)
EOF

# Create a python_requirement target for a dependency
cat > src/python/hello/requirements.txt <<'EOF'
requests>=2.31.0
EOF

# Update BUILD to include the requirement
cat >> src/python/hello/BUILD <<'EOF'

python_requirement(
    name="requests",
    requirements=["requests>=2.31.0"],
    resolve="python-default",
)
EOF

# Update the main.py to use requests
cat > src/python/hello/main.py <<'EOF'
#!/usr/bin/env python3
"""A simple hello world application that uses requests."""

import sys

import requests

def main():
    """Print a greeting."""
    if len(sys.argv) > 1:
        name = sys.argv[1]
    else:
        name = "world"

    greeting = f"Hello, {name}!"
    print(greeting)

if __name__ == "__main__":
    main()
EOF

# Update BUILD to add requests as a dependency
cat > src/python/hello/BUILD <<'EOF'
python_sources(
    name="lib",
    dependencies=[":requests"],
)

python_requirement(
    name="requests",
    requirements=["requests>=2.31.0"],
    resolve="python-default",
)

python_requirement(
    name="torch",
    requirements=["torch"],
    resolve="python-default",
)

pex_binary(
    name="bin",
    entry_point="main.py",
    dependencies=[":lib"],
)
EOF

echo "Created test repo structure"
echo "Files created:"
find . -type f | sort

export PANTS_SOURCE=${PANTS_REPO_ROOT}

echo ""
echo "Bootstrapping Pants..."
# Run pants to bootstrap (this will use pants from source)
pants --version

echo ""
echo "Generating lockfile..."
# Generate the lockfile for python-default resolve
time pants generate-lockfiles --resolve=python-default

echo ""
echo "Lockfile generated. Contents:"
if [ -f "pylock.python-default.toml" ]; then
    head -20 pylock.python-default.toml
else
    echo "Lockfile not found at expected location"
    ls -la *.toml 2>/dev/null || echo "No .toml files found"
fi

echo ""
echo "Building pex file..."
# Build the pex binary
pants package src/python/hello:bin

echo ""
echo "Pex file built. Contents of dist/:"
ls -lrh dist/*/*.pex 2>/dev/null || echo "dist/ directory not found"

echo ""
echo "Running pex file..."
pants run src/python/hello:bin

echo ""
echo "Test complete! Test repo is at: ${TEST_REPO}"
echo "To clean up, the directory will be removed on script exit."

