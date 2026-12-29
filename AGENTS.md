# AGENTS.md — Guidelines for AI Agents working on anyio

## Project Overview

AnyIO is a high-level asynchronous concurrency and networking library for Python that works on top of both **asyncio** and **Trio**. Source code lives in `src/`, tests in `tests/`.

## Building & Testing

- **Python**: Check the minimum Python version by looking at the `requires-python` field in `pyproject.toml`.
- **Install the project and test dependencies**: `pip install --group test -e .`.
- **Run tests**: `pytest` (runs from the `tests/` directory automatically via `pyproject.toml` config). Tests run against all supported backends by default.
- **Linting**: The project uses **pre-commit** for linting and formatting. Run `pre-commit run -a` to check everything.
- **Type checking**: The project uses **Zuban** for static type checking. Install it with `pip install --group zuban -e .[trio]` and run `zuban check`.

## Code Style

- Follow the existing code style — the project enforces it via Ruff (see `[tool.ruff]` in `pyproject.toml`).
- Import order is managed by Ruff's isort integration; always add `from __future__ import annotations` as the first import (except in documentation snippets, see below).
- Use the latest idioms supported by the minimum Python version (such as `X | Y` union syntax in annotations, etc.).
- Always add a blank line after a control block ends, and there is more code to follow. Do not add blank lines between related parts of the same control block (e.g. `if...elif...else`).

## Documentation Code Snippets

- Complete Python examples in the docs live in `docs/snippets/<page>/<name>.py` (where `<page>` is the `.rst` file name) and are included with `.. literalinclude:: snippets/<page>/<name>.py`. Do not add complete examples inline in `.rst` files.
- Snippets are linted, formatted and type checked (strict Zuban) like the rest of the code base, so they must be fully annotated. Do not add `from __future__ import annotations` to them.
- Only partial fragments (e.g. code that uses `await` outside a function or references undefined placeholder names) may stay inline.
- When a snippet intentionally violates a lint rule or type check, disable it in `pyproject.toml` (per-file ignores / Zuban overrides) rather than with inline `noqa` or `type: ignore` comments, which would show up in the rendered docs.

## Writing Tests

Maintainers must review and maintain every line of test code you add, so overly broad or elaborate tests are a common reason for PRs being rejected. Test the public behavior your PR adds or changes, and nothing else.

### General rules

- Add tests next to the existing tests for the same feature (usually in the relevant test class), and reuse existing fixtures and helpers instead of creating new ones.
- Do not parametrize over backends: the anyio pytest plugin already runs every test against all backends. Only use `pytest.mark.parametrize` when the behavior genuinely differs per parameter.
- Test through the public API. Do not mock or monkeypatch anyio internals unless the behavior cannot be triggered otherwise.
- Do not use `sleep()` to coordinate timing; use events or other synchronization primitives.
- Do not add helper classes, factories, or abstractions for use in a single test.
- Do not re-test behavior of the standard library, third-party libraries or existing anyio features that are already covered elsewhere.

### Bug fixes

- Write the **smallest test that fails without the fix and passes with it**. This is usually a single test function, comparable in size to the fix itself.
- Do not add tests for adjacent edge cases or unrelated existing behavior.
- Before submitting, **revert your fix and confirm the new test fails**, then restore the fix. Remove any test or assertion that still passes without the fix.
- Example: `test_start_started_twice` in `tests/test_from_thread.py` (https://github.com/agronholm/anyio/pull/1519).

### New features

- Write **one test per documented behavior**: each new parameter, each documented exception and each documented guarantee (e.g. "safe to call from other threads") gets a test. Behavior that is not documented does not need a test.
- Do not test combinations of parameters unless their interaction is itself documented behavior.
- Before submitting, check each test: if no plausible change to your implementation would make it fail, remove it; if two tests would fail from the same change, merge or remove one.
- Example: `TestTryRunSyncSoon` in `tests/test_lowlevel.py` (https://github.com/agronholm/anyio/pull/1493), where each test maps to one guarantee stated in the method's docstring.

## Before Opening a Pull Request

Only open a pull request for a problem that real users can plausibly run into. Pull requests that "fix" problems found purely by reading code, with no practical impact, waste maintainer time and will be closed.

- Behavior that only occurs when an API is called in a way that violates its type annotations or its documentation is **not a bug**. Before opening a PR, run your reproducer through `zuban check`; if it reports a type error at the call into anyio, do not open the PR.
- An inconsistency between two similar code paths is not a bug by itself. The difference is often deliberate (e.g. one compares values returned by `getaddrinfo()`, the other compares a typed parameter). Work out why the code differs before assuming one side is wrong.
- The PR description must explain the practical situation in which a user would encounter the problem. If you cannot describe one, do not open the PR.
- If you are unsure whether something is a bug or whether a change is wanted, open an issue instead of a PR.
- Do not open PRs for purely stylistic changes, speculative hardening, or "consistency" refactors unless a maintainer has asked for them in an issue.

## Pull Request Guidelines

Important: Before making a pull request, check if anyone else has already made a PR that fixes the same issue or implements the same feature.
If there is an existing PR that does what your PR would do, and your PR would not be substantially superior, then do not send it.
Instead, collaborate with the original PR author to improve that one. Duplicate AI-generated PRs are grounds for a ban.

Every pull request **must** follow the PR template in `.github/pull_request_template.md`. Do **not** erase or replace the template contents — PRs that do so will be closed without review.

A properly filled-out PR contains:

### 1. Changes section

- Reference the related issue number, if applicable (e.g., `Fixes #123.`).
- Provide a short description of what the PR changes and why. This should be a terse, information-dense summary of what problem was fixed or what feature was added, or otherwise what was changed.

### 2. Checklist

Complete the checklist where applicable:
- **Tests** — Add or update tests in `tests/` that would fail without the patch, following the [Writing Tests](#writing-tests) guidelines.
- **Documentation** — Update docs in `docs/` only if the PR adds a new feature or makes a statement in the existing docs incorrect. Bug fixes normally need no documentation changes; the changelog entry is enough.
- **Changelog** — Add a news fragment in `changelog.d/` (see below).

Trivial changes (typo fixes, code reformatting) may skip the checklist items.

### 3. Changelog entry format

Changelogs are generated with [Towncrier](https://towncrier.readthedocs.io/) at release time.
Do **not** edit `docs/versionhistory.rst` directly; instead, add a news fragment file to `changelog.d/`.
A news fragment contains only a brief summary of the change, without any issue link or author credit (those are generated on release from the file name and the pull request):

```rst
Fixed big bad boo-boo in task groups
```

If there is no linked issue, name the fragment after the pull request itself instead (add the fragment after the PR is created to get the PR number).

### 4. News fragment naming

Name the fragment `changelog.d/<issue or PR number>.<type>.rst` (e.g. `changelog.d/123.fixed.rst`), where `<type>` is one of:

- `breaking`: backwards incompatible changes
- `added`: new features (the text should start with the word `Added`)
- `changed`: backwards compatible uncategorized but user-visible code changes (the text should start with the word `Changed`)
- `fixed`: bug fixes (the text should start with the word `Fixed`)

### 5. Good and bad examples

Here is a good example of a PR that fixes a bug: https://github.com/agronholm/anyio/pull/1365
Here is a bad example of a PR that overwrites the PR template and lacks tests and a changelog entry: https://github.com/agronholm/anyio/pull/1112

## Repository Layout

| Path                               | Description                        |
|------------------------------------|------------------------------------|
| `src/anyio/`                       | Main library source                |
| `src/anyio/_backends/`             | Backend implementations            |
| `tests/`                           | Test suite (pytest + anyio plugin) |
| `docs/`                            | Sphinx documentation               |
| `docs/snippets/`                   | Code examples included in the docs |
| `docs/versionhistory.rst`          | Changelog (generated by Towncrier) |
| `changelog.d/`                     | Changelog news fragments           |
| `.github/pull_request_template.md` | PR template (must be respected)    |
