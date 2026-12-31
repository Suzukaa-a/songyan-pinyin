# Contributing to songyan-pinyin

Thank you for contributing to `songyan-pinyin`. Please run the local syntax, lint, and test checks below before opening a pull request so your changes match CI.

## Python Lint & Syntax Checks

This repository uses pinned `ruff==0.17.6` configured in `ruff.toml` (`E9`, `F`, and `B033` bug-detection rules targeting Python 3.10+).

Install the pinned linter version:

```bash
python3 -m pip install --no-cache-dir ruff==0.17.6
```

Run the exact syntax and lint commands enforced in `.github/workflows/ci.yml`:

```bash
python3 -m py_compile builder/*.py tests/*.py
ruff check builder tests
```

## Running Tests

To run the hotwords and real-`librime` schema test suites locally (requires `librime`, `librime-lua`, OpenCC, `python3-cryptography`, and `python3-yaml`):

```bash
python3 tests/test_hotwords.py -v
python3 tests/test_schema_librime.py --fast
```

## Pull Request Checklist

- `python3 -m py_compile builder/*.py tests/*.py` passes with exit code `0`.
- `ruff check builder tests` passes with exit code `0` using `ruff==0.17.6`.
- All relevant tests pass with no regressions.
- No hardcoded local home paths or `.local/` references are introduced in tracked files.
