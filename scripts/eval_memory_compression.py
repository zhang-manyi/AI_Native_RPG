"""Run the frozen memory compression experiment (evals/MEMORY_COMPRESSION.md)."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_native_rpg.memory_compression_evaluation import run, working_memory_check
from ai_native_rpg.memory_evaluation import MODEL_DIR

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--output", type=Path, required=True)
parser.add_argument("--max-requests", type=int, default=60)
parser.add_argument("--max-seconds", type=float, default=900)
parser.add_argument("--model-path", type=Path, default=MODEL_DIR)
args = parser.parse_args()
report = run(
    output=args.output,
    max_requests=args.max_requests,
    max_seconds=args.max_seconds,
    model_path=args.model_path,
)
report["working_memory_check"] = working_memory_check()
(args.output / "report.json").write_text(
    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(
    json.dumps(
        {k: report.get(k) for k in ("status", "error_type", "summary")},
        ensure_ascii=False,
        indent=1,
    )
)
sys.exit(0 if report["status"] == "completed" else 2)
