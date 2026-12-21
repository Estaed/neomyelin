# Contributing to NeoMyelin

For a bug, include the affected version, synthetic steps, expected behavior and actual output.
Discuss new features in an issue first. Small corrections can go straight to a pull request.
Never include personal notes, real vaults or credentials.

Fork the repository and branch from `main`. Include a regression test for a fix.
From the checkout root with Python 3.11 or newer, run the relevant tests and the full gate.
For example, to test session context:

```sh
python -m unittest discover -s tests/unit -p test_memory_context.py
python scripts/gate.py
```

Link the issue in the pull request. Describe how you tested the change and any untested limits.
Add user-facing changes under Unreleased in CHANGELOG.md. Merging does not publish a release.

## Preview packages

Use a numbered `alpha`, `beta` or `rc` suffix for an optional test build.
Keep the proposed changes under Unreleased and write matching notes in
`docs/releases/vX.Y.Z-beta.1.md`. Run `python scripts/release.py X.Y.Z-beta.1`
with actual numbers from a clean checkout. The builder validates the intended
stable version against the changes and produces a local ZIP and checksum.
Do not change the stable VERSION or tag a stable release for a preview.
Use the unpacked installer with `--scope project` in a fresh test vault.
Preview builds are outside the stable update channel. Discard the test vault after testing.
