# Working on NeoMyelin

NeoMyelin installs memory tools into a user's Markdown vault. Read CONTRIBUTING.md
before submitting a change and INSTALL.md before changing installation behavior.

## Code map

- engine/brain.py handles records. brain/scripts/ contains the memory tools.
- brain/scripts/config.py supplies paths and names. render_hooks.py generates
  harness registrations. The adapters live in brain/hooks/.
- templates/ supplies starter content and instructions for installed vaults.
  Keep those instructions separate from this contributor guide.
- install.py and uninstall.py manage setup and removal. scripts/release.py
  builds local packages. Merging a change does not publish a release.

## Constraints and verification

- Use Python 3.11+ and the standard library. Keep Ollama optional.
- Keep installs repeatable and reversible. Back up harness configuration
  before writing it and preserve unrelated entries and user text.
- Preserve UTF-8 and existing line endings. Never commit real vault data,
  transcripts, credentials or machine-specific paths.
- Test with a temporary home and synthetic vault. For installer or hook changes,
  check the affected harness and report any untested clients.
- The tests use temporary homes and synthetic vaults. Run them, fix what your change broke and
  rerun the affected ones without asking. While working, run only the affected tests.
- At the end run `python scripts/gate.py` once from the repository root. Expect exit 0 after
  compilation, unit and acceptance tests, and the personal data scan.
