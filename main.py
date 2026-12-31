"""Grading-sandbox entrypoint for the `predicted-perps-week-01` make.fun bounty.

The sandbox that runs this file is deliberately boxed in: `env_secrets:
false`, no outbound network. It cannot hold the predicted.gg API key and it
cannot reach predicted.gg's servers, so it has no way to place the real
orders this bounty is judged on -- that happens on a separate machine, on a
fixed launchd schedule, driven by `strategy.py`. The one job left for this
file is to hand the sandbox the repo's signed `PREDICTED.json`, copied to
`/output/PREDICTED.json`, which is the artifact that ties this submission to
the live predicted.gg agent being scored.
"""

from pathlib import Path
from shutil import copyfile


def publish_binding_receipt() -> Path:
    repo_root = Path(__file__).resolve().parent
    source = repo_root / "PREDICTED.json"
    destination_dir = Path("/output")
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / "PREDICTED.json"
    copyfile(source, destination)
    return destination


if __name__ == "__main__":
    written_to = publish_binding_receipt()
    print(f"wrote {written_to}")
