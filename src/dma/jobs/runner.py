"""The detached job runner: `python -m dma.jobs.runner --config dma.yaml MIGRATION JOB`.

`dma.service.jobs` starts it in its own session, its output going to the job's log. It loads
the same settings as the process that started it and runs the queued job (ADR-0013).
"""

from __future__ import annotations

import argparse
import sys

from dma.service import open_service


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m dma.jobs.runner")
    parser.add_argument("--config", required=True)
    parser.add_argument("--env-file", default=None)
    parser.add_argument("migration_id")
    parser.add_argument("job_id")
    args = parser.parse_args(argv)
    service = open_service(args.config, env_file=args.env_file)
    job = service.run_job(args.migration_id, args.job_id)
    return 0 if job.status == "succeeded" else 1


if __name__ == "__main__":
    sys.exit(main())
