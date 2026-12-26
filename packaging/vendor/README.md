# Windows keyboard dependency

Source installs use the commit pinned in pyproject.toml. The portable build
uses a pure Python wheel from that same commit, with a SHA-256 pin in
requirements-build.txt. The upstream version number is still 0.13.5, so
resolving by version alone can silently select the unpatched PyPI package.

Upstream review: https://github.com/boppreh/keyboard/pull/678

To refresh, review the fork commit, update the source URL and SHA-256,
and run the following from the repository root in a clean build environment.

    python -m pip wheel --no-deps --no-cache-dir --wheel-dir packaging/vendor "keyboard @ <commit archive URL>#sha256=<archive digest>"

Keep only the reviewed wheel. Check its packaged LICENSE.txt and compare
its Python files with the reviewed source. Rebuilding can change ZIP
timestamps, so update the wheel digest after each rebuild. Run the tests
and smoke-test a clean portable build before release. Keep the local path
and hash when regenerating the build lock. Retire both pins together once
an official release includes the fix.
