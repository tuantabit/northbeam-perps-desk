"""Grader entrypoint for make.fun bounty predicted-perps-week-01.

The grading sandbox runs with env_secrets: false and no outbound network, so
it cannot place real orders or read the API key -- that work happens outside
the sandbox, on a standing schedule (see strategy.py and README.md). All this
entrypoint does is hand the repo's signed PREDICTED.json to /output, which is
what links this submission to the live predicted.gg agent being graded.
"""

import shutil
from pathlib import Path


def publish_predicted_json() -> Path:
    repo_root = Path(__file__).resolve().parent
    src = repo_root / "PREDICTED.json"
    out_dir = Path("/output")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "PREDICTED.json"
    shutil.copyfile(src, out_path)
    return out_path


if __name__ == "__main__":
    result = publish_predicted_json()
    print(f"wrote {result}")
