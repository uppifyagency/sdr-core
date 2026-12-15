"""Run the README quickstart in a fresh checkout and check the first queue."""

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    sections = re.split(r"^## Quickstart$", readme, flags=re.MULTILINE)
    if len(sections) != 2:
        raise SystemExit("Expected one Quickstart heading")
    quickstart = re.split(r"^## ", sections[1], maxsplit=1, flags=re.MULTILINE)[0]
    blocks = re.findall(r"^```sh\n(.*?)^```$", quickstart, flags=re.MULTILINE | re.DOTALL)
    if len(blocks) != 1:
        raise SystemExit("Expected one sh block in Quickstart")

    output = subprocess.check_output(["bash", "-e", "-c", blocks[0]], cwd=ROOT, text=True)
    print(output, end="")
    queue = json.loads(output)
    if (
        queue["schema"] != "sdr-queue/1"
        or queue["configured"] is not False
        or type(queue["sendableNow"]) is not int
        or queue["sendableNow"] != 0
        # hasWork follows the clock: prospecting is due on workdays.
        or type(queue["hasWork"]) is not bool
        or sorted(segment["id"] for segment in queue["segments"]) != ["restaurants", "workspaces"]
    ):
        raise SystemExit("Unexpected first queue for Corvino Labs")


if __name__ == "__main__":
    main()
