# AGENTS.md

Guidance for contributors and coding agents working in `songyan-pinyin`. See [README.md](README.md) for schema architecture and packaging details.

## Pre-commit setup

Install [`pre-commit`](https://pre-commit.com/) (and PyYAML, e.g. `python3-yaml` or `pip install pyyaml`) and register the repository hooks once after cloning:

```bash
pre-commit install
```

Run all configured hooks across the entire repository:

```bash
pre-commit run --all-files
```

The default `pre-commit` stage runs fast checks on staged files and repository hygiene:
- Trailing whitespace, end-of-file newline, merge-conflict markers, YAML (excluding Rime `.dict.yaml` TSV bodies), and JSON syntax checks.
- `python3 builder/check_repo_hygiene.py` (validates `LICENSE`, `README.md` license declaration, `DATA_SOURCES.lock`, `NOTICE`, zero hardcoded personal local paths, and all `schema/**/*.yaml` files including `.dict.yaml` headers).
- `python3 -m py_compile` on staged Python files.

Full `librime` integration tests are excluded from `pre-commit` to keep commits fast and must be run before pushing or opening a pull request.

## Local lint and test commands

| Command | Purpose | Notes |
| --- | --- | --- |
| `python3 builder/check_repo_hygiene.py` | License, provenance lockfile, privacy path, and schema YAML validation | Requires `pyyaml`. |
| `python3 -m py_compile builder/*.py tests/*.py` | Byte-compiles all builder and test Python scripts | Fast syntax check; matches CI. |
| `python3 tests/test_hotwords.py -v` | Runs hotwords unit and real-`librime` tests | Requires `librime`, `librime-lua`, `opencc`, `python3-cryptography`, `python3-yaml`. |
| `python3 tests/test_schema_librime.py --fast` | Runs real-`librime` schema integration suite | Requires `librime`, `librime-lua`, `opencc`, `python3-yaml`. |

## CI parity (`.github/workflows/ci.yml`)

Every pull request and push to `main` runs the **`Hygiene & Real-librime Tests`** (`validate-and-test`) job on `ubuntu-latest`:

1. Installs `librime-dev`, `librime-bin`, `librime-plugin-lua`, `opencc`, `python3-cryptography`, and `python3-yaml`.
2. Runs `python3 builder/check_repo_hygiene.py` and `python3 -m py_compile builder/*.py tests/*.py`.
3. Runs `python3 tests/test_hotwords.py -v`.
4. Runs `python3 tests/test_schema_librime.py --fast`.

## Guardrails

- Never commit `.local/` references in `DATA_SOURCES.lock` or `NOTICE`, or hardcoded `/Users/<user>/` / `/home/<user>/` paths in tracked files.
- Keep `LICENSE` verbatim GNU GPLv3 and `README.md` declaring `GPL-3.0-only`.
- Do not bypass hooks (`--no-verify`) to make checks pass.
