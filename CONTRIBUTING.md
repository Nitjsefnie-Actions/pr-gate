# Contributing to pr-gate

This repository ships a GitHub composite action, not a wheel or application.
Changes affect a privileged admission workflow, so tests must exercise real
parser/controller behavior and place fakes only at GitHub's external API boundary.

## Local setup

Use Python 3.14 or 3.15. Bash and GitHub CLI are required for
action-entrypoint tests; tests replace GitHub with a local executable fixture,
so they need no token and make no live PR/comment/state changes.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r requirements-test.txt
python -m pip install --require-hashes --only-binary=:all: -r requirements-lint.txt
```

On Windows, create the environment with `python -m venv .venv` and activate
`.venv\Scripts\Activate.ps1`. The action test uses Git Bash. The pinned
development tools (PyYAML, Ruff, and the `requirements-lint.txt` toolchain)
are development tools only; runtime modules must stay standard-library-only.

## Required checks

Run these from the repository root with the virtual environment active:

```bash
python -m pytest -n auto tests/
python -m ruff check --select E9,F63,F7,F82 .
git ls-files "*.py" | xargs python -m pycodestyle
git ls-files "*.py" | xargs pylint --rcfile=.pylintrc
dir="$(mktemp -d)"
curl -fsSL --max-time 60 -o "$dir/type_ratchet.py" \
  "https://raw.githubusercontent.com/Nitjsefnie-Actions/type-ratchet/<sha>/type_ratchet.py"
pyright --outputjson > "$dir/pyright-report.json"
python3 "$dir/type_ratchet.py" "$dir/pyright-report.json"
actionlint -color .github/workflows/*.yml
zizmor --no-progress action.yml .github/workflows/
git diff --check
```

`<sha>` is the commit `.github/workflows/types.yml` pins (the 40-character SHA
after `type-ratchet@`); the type-ratchet README's Local use section documents
the script's command line.

pytest runs every `tests/test_*.py` module; `tests/conftest.py` gives each test
its private `tmp` directory and fails the run on a module that collects no test
or on any skipped test. Individual suites run the same way, for example
`python -m pytest tests/test_action.py`.
CI runs the same tests and Python lint on Linux, Windows, and macOS across both
supported Python versions. The separate workflow audit pins actionlint
1.7.12-queue.3 and zizmor — zizmor's version lives in `requirements-zizmor.txt`,
hash-verified at install time and updated by Dependabot; its installation
steps checksum-verify actionlint.
Zizmor can run offline locally; disclose that limitation when reporting results.

The coverage cell is `ubuntu-latest / Python 3.15`, not the
`ubuntu-latest-py3.15` of test-ratchet's README. test-ratchet treats the cell
as an opaque label, and that spelling keys every recorded timing in
`.github/test-times.json`: a rename changes no check and orphans those timings.

The Python lint and type gates run the tools pinned in
`requirements-lint.txt` (installed with `--require-hashes`, as the workflows
do; Dependabot proposes the version bumps). pycodestyle's line ceiling is the
tree's measured convention — `setup.cfg` sets 100 columns — and admits E402
for the deliberate `sys.path`-before-import harness pattern. pylint's checked
in policy (`.pylintrc`) turns the style categories off; every per-message
disable in it names the real finding that forced it. The type gate is the
ratchet: pyright's error count is compared against `pyright-baseline.json`
and fails only when it rises. Fix the error instead of editing the baseline;
lower the baseline in the same commit as the fix it records. Never raise the
recorded number to admit a new error.

Use strict test-driven development: add a behavioral regression, run it RED for
the intended reason, implement the smallest fix, and run it GREEN. For gate
changes, plant a representative defect in the actual runtime/action file,
prove the control catches it, restore the correct code, and rerun the suite.
Use captured GitHub HTML for disputed rendering behavior; do not approximate
Markdown with another source parser. Enumerate constructions and consumers
before changing structured parser outputs.

## Security boundaries

Consumer workflows use `pull_request_target` only for opened, edited,
reopened, synchronize, and ready_for_review events, skip Bot authors, grant
only the permissions documented in README, and never cancel an in-progress run
for the same PR. Their action reference must be a reviewed full SHA. Drafts are
not skipped by the workflow: it sets `drafts: skip`, and the action passes a
run without judging only when both its event and the pull request's live state
say draft, since an event payload can still say draft after the pull request
was marked ready for review.

The action executes only code under its immutable `github.action_path`.
Never add a PR-head checkout, execute consumer scripts, interpolate PR text
into shell source, or read policy from a moving branch/head revision. Consumer
templates are fetched at the PR snapshot's base SHA. Keep the state
revalidation before every write and the bounded issue lookup cache.

Use pinned action references and explicit least-privilege permissions in this
repository's own CI. Add new code paths to the deny-by-default `.gitignore` and
prove they are visible with `git check-ignore -q` (exit 1) and `git status`.
Seed representative junk when reopening directories and prove it stays ignored.

## Issues, pull requests, and commits

Use the shipped [bug report](.github/ISSUE_TEMPLATE/bug-report.md) and
[PR template](.github/PULL_REQUEST_TEMPLATE.md). Keep required sections, remove
inapplicable optional/conditional sections and instructions, report exact
commands/results, and put closing references only in Related Issues and Pull
Requests. Bugs Discovered is a pointer list to already-filed issues with exact
titles, not a narrative findings section. The Footer is the final attribution line.

Every agent-authored commit carries the actual model's plain-name trailer:

```text
Co-Authored-By: GPT-6 Astra <noreply@openai.com>
```

Substitute the model that actually authored the work; omit effort or context
suffixes. Stage explicit paths, keep commits focused, and verify before
pushing. Commit subjects follow Conventional Commits (`type: summary`, with an
optional scope), and a workflow's `name:` under `.github/workflows/` is a
scope only with the `ci` type — `ci(claim)` changes the workflow, while any
other type on that scope is refused by the actionlint job's
`Nitjsefnie-Actions/commit-scopes` step, which derives the workflow-name set
from the workflows themselves; take any other scope from the file or area the
commit is about.
Published action revisions are immutable commit SHAs; do not create mutable
release tags as a substitute for reviewable pins.

Releases follow semantic versioning: a breaking commit bumps the major
version, a `feat` commit the minor, and anything else the patch. `v*` tags
are permanent reviewability metadata naming reviewed states; consumer pins
stay full SHAs with `# vX.Y.Z` version comments. Dependabot is expected to
propose moving the workflow's pin — SHA and version comment together — when
a release is cut. README's pin moves with it: the actionlint job fails when
the two differ, and the `readme-pin` workflow fails when README's pin is
neither of the two newest releases.

Follow the [Code of Conduct](CODE_OF_CONDUCT.md). Enforcement reports go privately
to Nitjsefnie at [zmatek.peter@gmail.com](mailto:zmatek.peter@gmail.com).
