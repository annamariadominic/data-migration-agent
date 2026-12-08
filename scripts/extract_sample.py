"""Extract a seeded reservoir sample of a JSON Lines file into data_dir (ADR-0015).

    uv run python scripts/extract_sample.py ~/Downloads/yelp/yelp_academic_dataset_business.json

Writes `<data_dir>/samples/<stem>.sample<N>.seed<S>.jsonl` plus a `.sha256` next to it. Size and
seed default to `sampling` in dma.yaml (2,000 and 42). Lines keep their source order. The
output must never be committed: a target that git would track is refused.
"""

from __future__ import annotations

import argparse
import hashlib
import random
import subprocess
import sys
from pathlib import Path

from dma.config import load_config

REPO_DMA_YAML = Path(__file__).resolve().parents[1] / "dma.yaml"


def reservoir(path: Path, size: int, seed: int) -> list[str]:
    """Algorithm R over non-empty lines; returns the chosen lines in source order."""
    rng = random.Random(seed)
    chosen: list[tuple[int, str]] = []
    with path.open(encoding="utf-8") as handle:
        index = 0
        for line in handle:
            if not line.strip():
                continue
            if index < size:
                chosen.append((index, line))
            else:
                slot = rng.randint(0, index)
                if slot < size:
                    chosen[slot] = (index, line)
            index += 1
    return [line if line.endswith("\n") else line + "\n" for _, line in sorted(chosen)]


def git_would_track(path: Path) -> bool:
    """True if `path` is inside a git work tree and already tracked, or not ignored there."""
    probe = path.parent  # git -C needs a folder; `path` may be an existing file
    while not probe.exists():
        probe = probe.parent
    top = subprocess.run(
        ["git", "-C", str(probe), "rev-parse", "--show-toplevel"], capture_output=True, text=True
    )
    if top.returncode != 0:
        return False  # not inside a repository
    tracked = subprocess.run(
        ["git", "-C", top.stdout.strip(), "ls-files", "--error-unmatch", str(path.resolve())],
        capture_output=True,
    )
    if tracked.returncode == 0:
        return True  # ignore rules do not apply to a tracked file
    ignored = subprocess.run(
        ["git", "-C", top.stdout.strip(), "check-ignore", "-q", str(path.resolve())]
    )
    return ignored.returncode != 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("input", type=Path, help="JSON Lines file to sample")
    parser.add_argument(
        "--config", type=Path, default=REPO_DMA_YAML, help="default: the repo's dma.yaml"
    )
    parser.add_argument("--size", type=int, help="records to keep (default: sampling in config)")
    parser.add_argument("--seed", type=int, help="random seed (default: sampling in config)")
    args = parser.parse_args()

    config = load_config(args.config, env_file=None).config
    sampling, data_dir = config.sampling, config.data_dir
    size = args.size if args.size is not None else sampling.design_sample_size
    seed = args.seed if args.seed is not None else sampling.seed

    out = data_dir / "samples" / f"{args.input.stem}.sample{size}.seed{seed}.jsonl"
    checksum = out.parent / (out.name + ".sha256")
    for target in (out, checksum):
        if git_would_track(target):
            print(
                f"refusing to write {target}: it would be tracked by git. "
                "Point data_dir outside the repo or at a gitignored folder.",
                file=sys.stderr,
            )
            return 1

    lines = reservoir(args.input, size, seed)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(lines), encoding="utf-8")
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    checksum.write_text(f"{digest}  {out.name}\n")
    print(f"{len(lines)} records -> {out}")
    print(f"sha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
