"""Harbor verifier entrypoint, uploaded after the agent finishes."""

import json
from pathlib import Path

from client import call


def main() -> None:
    output = Path("/logs/verifier")
    output.mkdir(parents=True, exist_ok=True)
    # An infrastructure failure must fail verification without a numeric agent reward.
    result = call("finish", {})
    (output / "offsecgym.json").write_text(json.dumps(result, indent=2) + "\n")
    if result["reward"] is None:
        raise RuntimeError("OffSecGym trial has no valid score; inspect offsecgym.json")
    (output / "reward.txt").write_text(str(result["reward"]) + "\n")


if __name__ == "__main__":
    main()
