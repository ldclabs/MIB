"""Copy a repository demo into a self-contained directory for hosted evaluation."""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", choices=("reference-stdio", "no-memory-stdio"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    source = Path(__file__).with_name(args.fixture + ".json")
    spec = json.loads(source.read_text(encoding="utf-8"))
    args.directory.mkdir(parents=True, exist_ok=True)
    for entry in spec["stage"]:
        src = source.parent / entry["source"]
        dst = args.directory / entry["dest"]
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        entry["source"] = entry["dest"]
    output = args.directory / source.name
    output.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
