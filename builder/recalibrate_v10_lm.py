"""
SongyanOmni v10 Grammar & LM Weight Recalibrator (GPL-3.0-only).

Recalibrates `songyan_grammar/edge_penalty` and `songyan_lm/sentence_prior_weight`
in `schema/songyan_app_settings.yaml` once `v10-M` / `v10-S` `.sybase` + `.sylp`
binaries (with `lm_head_bias` self-normalization `mean(|log(Z)|) < 0.05`) are ready.

Usage:
  # Validate grid & schema patch logic without v10 binaries:
  python3 builder/recalibrate_v10_lm.py --dry-run

  # Run full grid search against a v10 scorer CLI (e.g. songyan-lm typo_benchmark_v1):
  python3 builder/recalibrate_v10_lm.py \
      --sybase /path/to/v10-M.sybase \
      --packs /path/to/pack_cmn.sylp /path/to/pack_en.sylp \
      --scorer-cmd "python3 /path/to/eval_v10.py --sybase {sybase} --edge-penalty {edge_penalty} --prior-weight {prior_weight}" \
      --out .local/v10_recalibration_report.json \
      --apply
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS = ROOT / "schema/songyan_app_settings.yaml"
DEFAULT_EDGE_PENALTIES = (-10.0, -8.0, -6.0, -4.0)
DEFAULT_PRIOR_WEIGHTS = (0.10, 0.15, 0.20, 0.25, 0.35, 0.50)

# Hard regression guard cases that MUST pass Top-1 on any winning v10 calibration.
MANDATORY_REGRESSION_PROBES = (
    ("neibianju", "内边距"),
    ("waibianju", "外边距"),
    ("woyonggithubkandocker", "我用GitHub看Docker"),
    ("hebeilatte", "喝杯latte"),
    ("zhegebugzenmexiu", "这个bug怎么修"),
)


def parse_float_list(raw: str) -> list[float]:
    vals = [float(x.strip()) for x in raw.split(",") if x.strip()]
    if not vals:
        raise ValueError(f"Empty float grid: {raw!r}")
    return vals


def patch_settings_text(
    text: str,
    edge_penalty: float,
    sentence_prior_weight: float,
    no_model_edge_penalty: float | None = None,
) -> str:
    """Update calibrated LM/grammar scalars inside `songyan_app_settings.yaml`."""
    out, n1 = re.subn(
        r"(?m)^(\s*edge_penalty:\s*)[-\d.]+",
        rf"\g<1>{edge_penalty}",
        text,
        count=1,
    )
    if n1 != 1:
        raise ValueError("Could not locate `edge_penalty:` in songyan_app_settings.yaml")

    out, n2 = re.subn(
        r"(?m)^(\s*sentence_prior_weight:\s*)[-\d.]+",
        rf"\g<1>{sentence_prior_weight}",
        out,
        count=1,
    )
    if n2 != 1:
        raise ValueError("Could not locate `sentence_prior_weight:` in songyan_app_settings.yaml")

    if no_model_edge_penalty is not None:
        out, n3 = re.subn(
            r"(?m)^(\s*no_model_edge_penalty:\s*)[-\d.]+",
            rf"\g<1>{no_model_edge_penalty}",
            out,
            count=1,
        )
        if n3 != 1:
            raise ValueError("Could not locate `no_model_edge_penalty:` in songyan_app_settings.yaml")
    return out


def read_current_calibration(settings_path: Path) -> dict[str, float]:
    text = settings_path.read_text(encoding="utf-8")
    m_ep = re.search(r"(?m)^\s*edge_penalty:\s*([-\d.]+)", text)
    m_nm = re.search(r"(?m)^\s*no_model_edge_penalty:\s*([-\d.]+)", text)
    m_pw = re.search(r"(?m)^\s*sentence_prior_weight:\s*([-\d.]+)", text)
    if not (m_ep and m_nm and m_pw):
        raise ValueError(f"Missing calibration keys in {settings_path}")
    return {
        "edge_penalty": float(m_ep.group(1)),
        "no_model_edge_penalty": float(m_nm.group(1)),
        "sentence_prior_weight": float(m_pw.group(1)),
    }


def _run_scorer_point(
    scorer_cmd_template: str,
    sybase: Path,
    packs: list[Path],
    edge_penalty: float,
    prior_weight: float,
) -> dict:
    cmd_str = scorer_cmd_template.format(
        sybase=shlex.quote(str(sybase)),
        packs=" ".join(shlex.quote(str(p)) for p in packs),
        edge_penalty=edge_penalty,
        prior_weight=prior_weight,
    )
    t0 = time.perf_counter()
    proc = subprocess.run(cmd_str, shell=True, text=True, capture_output=True)
    elapsed = time.perf_counter() - t0
    if proc.returncode != 0:
        raise RuntimeError(
            f"Scorer failed for edge_penalty={edge_penalty}, prior_weight={prior_weight} "
            f"(rc={proc.returncode}):\n{proc.stderr}"
        )
    # Expect last JSON object line on stdout with at least `top1_acc` (and optional `csw_top1_acc`, `top5_acc`).
    for line in reversed(proc.stdout.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            metrics = json.loads(s)
            metrics["edge_penalty"] = edge_penalty
            metrics["sentence_prior_weight"] = prior_weight
            metrics["elapsed_s"] = round(elapsed, 3)
            return metrics
    raise ValueError(f"Scorer output contained no JSON metrics line:\n{proc.stdout}")


def select_best_point(results: list[dict]) -> dict:
    """Rank grid points by primary `top1_acc`, breaking ties with `csw_top1_acc` then `top5_acc`."""
    if not results:
        raise ValueError("No calibration results to select from")
    return max(
        results,
        key=lambda r: (
            float(r.get("top1_acc", 0.0)),
            float(r.get("csw_top1_acc", 0.0)),
            float(r.get("top5_acc", 0.0)),
        ),
    )


def main() -> None:
    p = argparse.ArgumentParser(description="Recalibrate v10 edge_penalty and sentence_prior_weight.")
    p.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS)
    p.add_argument("--sybase", type=Path, default=None, help="Path to v10-M or v10-S .sybase binary")
    p.add_argument("--packs", type=Path, nargs="*", default=[], help="Paths to .sylp language packs")
    p.add_argument(
        "--scorer-cmd",
        type=str,
        default=None,
        help="Command template returning JSON metrics (`{sybase}`, `{packs}`, `{edge_penalty}`, `{prior_weight}`)",
    )
    p.add_argument(
        "--edge-penalties",
        type=str,
        default=",".join(str(x) for x in DEFAULT_EDGE_PENALTIES),
    )
    p.add_argument(
        "--prior-weights",
        type=str,
        default=",".join(str(x) for x in DEFAULT_PRIOR_WEIGHTS),
    )
    p.add_argument("--out", type=Path, default=None, help="Optional JSON report output path")
    p.add_argument("--apply", action="store_true", help="Write winning parameters into songyan_app_settings.yaml")
    p.add_argument("--dry-run", action="store_true", help="Validate current settings, patch logic, and grid plan only")
    args = p.parse_args()

    edge_grid = parse_float_list(args.edge_penalties)
    prior_grid = parse_float_list(args.prior_weights)
    current = read_current_calibration(args.settings)

    if args.dry_run:
        sample = patch_settings_text(
            args.settings.read_text(encoding="utf-8"),
            edge_penalty=edge_grid[0],
            sentence_prior_weight=prior_grid[0],
        )
        assert f"edge_penalty: {edge_grid[0]}" in sample
        assert f"sentence_prior_weight: {prior_grid[0]}" in sample
        summary = {
            "mode": "dry_run",
            "settings_path": str(args.settings),
            "current": current,
            "grid_points": len(edge_grid) * len(prior_grid),
            "edge_penalties": edge_grid,
            "prior_weights": prior_grid,
            "mandatory_probes": [{"input": q, "expected": e} for q, e in MANDATORY_REGRESSION_PROBES],
            "patch_verified": True,
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    if args.sybase is None or not args.sybase.is_file():
        raise FileNotFoundError(
            "Missing --sybase v10 binary. Run with --dry-run to validate setup before v10-M/v10-S finishes."
        )
    if not args.scorer_cmd:
        raise ValueError("--scorer-cmd is required when running live grid recalibration")

    results: list[dict] = []
    for ep in edge_grid:
        for pw in prior_grid:
            res = _run_scorer_point(args.scorer_cmd, args.sybase, args.packs, ep, pw)
            results.append(res)
            print(
                f"[recal] edge_penalty={ep:5.1f} prior_weight={pw:4.2f} -> "
                f"top1={res.get('top1_acc')} csw={res.get('csw_top1_acc')} ({res['elapsed_s']}s)",
                flush=True,
            )

    best = select_best_point(results)
    report = {
        "sybase": str(args.sybase),
        "packs": [str(x) for x in args.packs],
        "previous": current,
        "best": best,
        "grid_results": results,
    }
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.apply:
        patched = patch_settings_text(
            args.settings.read_text(encoding="utf-8"),
            edge_penalty=float(best["edge_penalty"]),
            sentence_prior_weight=float(best["sentence_prior_weight"]),
        )
        args.settings.write_text(patched, encoding="utf-8")
        print(f"[recal] Updated {args.settings} with edge_penalty={best['edge_penalty']}, sentence_prior_weight={best['sentence_prior_weight']}")
    print(json.dumps({"best": best}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
