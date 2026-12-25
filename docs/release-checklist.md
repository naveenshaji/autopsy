# Release Checklist

Use this checklist before tagging or publishing Autopsy Memory.

## Required

- `python -m compileall -q src tests` passes.
- `python -m unittest discover -s tests` passes.
- `python -m pip install -e ".[dev]"` works in a fresh virtual environment.
- `python -m build --wheel` works in a fresh virtual environment.
- The release interpreter is Python 3.12 or newer.
- `scripts/homebrew-constraints.txt` has been reviewed for intentional packaged dependency upgrades.
- `brew install autopsy-memory` installs and links the standalone CLI on macOS 14+ Apple Silicon.
- `which autopsy` points at the standalone memory CLI wrapper or package entrypoint.
- `autopsy version --json` prints package metadata.
- `autopsy doctor` passes in the target release environment.
- `autopsy install --dry-run --smoke-test --skip-write-smoke` reports a skipped dry-run smoke payload without writing.
- `autopsy install --smoke-test` passes in at least one clean target release environment.
- `autopsy health` passes in an isolated release-check graph.
- `autopsy init --check` reports target instruction state without writing.
- `autopsy instructions` prints copy-pasteable agent instructions.
- `autopsy export --limit 1` returns valid JSON.
- `autopsy restore <export.json> --dry-run` validates without writing.
- `autopsy benchmark --sample-size 5 --include-sync` passes before any health claim.
- `autopsy activity --limit 3` returns valid JSON for lightweight UI clients.
- `./scripts/install-matrix-check.sh` passes inside the release-check virtual environment.
- GitHub Actions `release-check` passes on Ubuntu for Python 3.12 and 3.13.
- GitHub Actions `mac` passes: `scripts/mac-check.sh` with `release` (Python 3.12), `homebrew-formula` and `homebrew-current-source`. It runs on the project's own Mac, and on GitHub's for pull requests from forks and Dependabot.
- GitHub Actions `linux-install` passes: `scripts/install-global.sh` installs CPU-only torch and `autopsy install --smoke-test` passes on Ubuntu 24.04.
- `autopsy menubar --print-path` resolves the installed menu bar app source.
- `autopsy menubar --launch-agent-status` reports LaunchAgent state without writing.
- `./scripts/menubar-check.sh` passes when shipping the macOS menu bar app.
- `scripts/update-homebrew-formula.py --version <version>` regenerates `Formula/autopsy-memory.rb` from the public release tag using Apple Silicon macOS Python 3.12.
- `brew style naveenshaji/autopsy/autopsy-memory` passes against a local tap copy.
- `brew audit --formula --strict naveenshaji/autopsy/autopsy-memory` passes against a local tap copy.
- `brew fetch --formula --deps naveenshaji/autopsy/autopsy-memory` verifies the public tag and resource checksums.
- `./scripts/homebrew-current-check.sh` passes against a generated current-checkout formula.

## Packaging

- Version in `pyproject.toml` matches `src/autopsy_memory/__init__.py`.
- README install commands work from a clean checkout.
- CLI entrypoints exist: `autopsy`, `autopsy-memory-worker`, and `autopsy-memory-mcp`.
- `LICENSE` contains the Apache License, Version 2.0.
- Package metadata and Homebrew formula license fields use `Apache-2.0`.
- If publishing through the owned Homebrew tap, copy `Formula/autopsy-memory.rb` to `naveenshaji/homebrew-autopsy`.

## Product Safety

- Falkor failure is loud.
- No alternate persistence backend is introduced.
- No secrets are checked in.
- Backup/export behavior is documented.
- Restore defaults to merge, supports dry-run, and requires explicit confirmation for replace.
- Public claims distinguish internal benchmark gates from public leaderboards.
- Menu Bar stays CLI/Falkor-backed and does not introduce a separate memory store or graph browser.

## Optional Public Release

- Confirm release notes and package metadata reflect the Apache-2.0 license.
- Add GitHub release notes.
- Add signed artifacts or package provenance if distributing binaries.
- Add a public benchmark harness before making comparative claims.
