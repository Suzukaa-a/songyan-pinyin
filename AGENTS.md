# Repository Guidelines for Agents

This repository contains the RIME schemas, lexicon builders, community hotwords pipeline, and real-`librime` integration tests for `songyan-pinyin`.

## Local Lint & Syntax Checks

CI enforces pinned `ruff==0.17.6` configured via `ruff.toml` (`target-version = "py310"`, `lint.select = ["E9", "F", "B033"]`) alongside `py_compile`.

Before committing or pushing Python changes, install `ruff==0.17.6` and run the exact checks used in `.github/workflows/ci.yml`:

```bash
python3 -m pip install --no-cache-dir ruff==0.17.6
python3 -m py_compile builder/*.py tests/*.py
ruff check builder tests
```

Do not silence lint findings with inline `# noqa` suppressions or `continue-on-error`; fix the underlying issue.

## Tests

Run the test suites (requires `librime`, `librime-lua`, OpenCC, `cryptography`, and `PyYAML`):

```bash
python3 tests/test_hotwords.py -v
python3 tests/test_schema_librime.py --fast
```

## Hygiene

- Never commit hardcoded local home paths or `.local/` references in tracked files.
- Keep `LICENSE`, `NOTICE`, and `DATA_SOURCES.lock` intact and valid.
