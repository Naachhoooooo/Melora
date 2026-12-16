#!/usr/bin/env python3
"""Extract concise Gradle 'What went wrong' and 'Caused by' failure lines to the end of CI logs."""

from __future__ import annotations

import argparse
import os
from pathlib import Path


def extract_failure_summary(log_paths: list[Path], max_lines: int = 45) -> list[str]:
    summary: list[str] = []
    seen: set[str] = set()

    def add(line: str) -> None:
        cleaned = line.rstrip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            summary.append(cleaned)

    for path in log_paths:
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()

        in_what_wrong = False
        what_wrong_budget = 0
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("* What went wrong:"):
                in_what_wrong = True
                what_wrong_budget = 18
                add(line)
                continue
            if in_what_wrong:
                if stripped.startswith("* Try:") or stripped.startswith("* Exception is:"):
                    in_what_wrong = False
                elif what_wrong_budget > 0:
                    add(line)
                    what_wrong_budget -= 1
                else:
                    in_what_wrong = False

        for line in lines:
            stripped = line.strip()
            if (
                stripped.startswith("Execution failed for task")
                or stripped.startswith("Caused by:")
                or stripped.startswith("> A failure occurred while executing")
                or stripped.startswith("> Could not ")
                or stripped.startswith("FAILURE:")
                or stripped.startswith("error:")
                or stripped.startswith("Error:")
            ):
                add(line)

        if not summary:
            tail = [ln for ln in lines[-30:] if ln.strip()]
            for line in tail:
                add(line)

    return summary[:max_lines]


def main() -> None:
    parser = argparse.ArgumentParser(description="Print concise Gradle failure summary")
    parser.add_argument("logs", nargs="+", help="Log file paths to inspect")
    args = parser.parse_args()

    paths = [Path(p) for p in args.logs]
    summary = extract_failure_summary(paths)

    banner = [
        "",
        "================ ANDROID GRADLE FAILURE SUMMARY ================",
        *(summary or ["No Gradle failure lines captured."]),
        "================================================================",
        "",
    ]
    output = "\n".join(banner)
    print(output, flush=True)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if step_summary and summary:
        with Path(step_summary).open("a", encoding="utf-8") as fh:
            fh.write("### Android Gradle Failure Summary\n\n```text\n")
            fh.write("\n".join(summary))
            fh.write("\n```\n")


if __name__ == "__main__":
    main()
