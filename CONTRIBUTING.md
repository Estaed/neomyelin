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
