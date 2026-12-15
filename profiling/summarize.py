"""Summarize profiling results into tables and a CSV.

Usage:
    poetry run python profiling/summarize.py profiling/results/<timestamp>

Finds every stages.json under the given directory, writes all rows to
`<dir>/stages.csv`, and prints one table per (mode, case): each stage's wall time and
peak RSS for every downsampling factor. Repeated bench runs are reduced to the median
wall time and max peak RSS.
"""

from __future__ import annotations

import csv
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def load_rows(root: Path) -> list[dict]:
    """Load one row per stage from every stages.json under root."""
    rows = []
    for path in sorted(root.rglob('stages.json')):
        rel = path.relative_to(root).parts
        mode = rel[0] if len(rel) > 2 else 'run'  # noqa: PLR2004
        run = json.loads(path.read_text())
        for i, stage in enumerate(run['stages']):
            rows.append(
                {
                    'mode': mode,
                    'case': run['case'],
                    'ds': run['downsampling_factor'],
                    'start': run['start'],
                    'order': i,
                    'path': str(path.parent.relative_to(root)),
                    **{k: v for k, v in stage.items() if k != 'name'},
                    'stage': stage['name'],
                }
            )
    return rows


def write_csv(rows: list[dict], path: Path) -> None:
    """Write all rows to a CSV file."""
    if not rows:
        return
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def print_tables(rows: list[dict]) -> None:
    """Print a stage x downsampling-factor table for each mode and case."""
    grouped: dict[tuple, dict] = defaultdict(lambda: defaultdict(list))
    order: dict[tuple, dict[str, int]] = defaultdict(dict)
    for r in rows:
        key = (r['mode'], r['case'])
        grouped[key][(r['stage'], r['ds'])].append(r)
        order[key].setdefault(r['stage'], r['order'])

    for (mode, case), cells in sorted(grouped.items()):
        ds_values = sorted(
            {ds for (_, ds) in cells}, key=lambda d: (d is None, d or 0)
        )
        stages = sorted(order[(mode, case)], key=order[(mode, case)].get)
        col = 22
        print(f'\n## {mode}: {case}')
        print(f'{"stage":<28}' + ''.join(f'{f"ds={d}":>{col}}' for d in ds_values))
        print(f'{"":<28}' + ''.join(f'{"wall s / peak MB":>{col}}' for _ in ds_values))
        totals = defaultdict(float)
        for stage in stages:
            line = f'{stage:<28}'
            for d in ds_values:
                runs = cells.get((stage, d), [])
                if not runs:
                    line += f'{"-":>{col}}'
                    continue
                wall = statistics.median(r['wall_s'] for r in runs)
                peak = max(r['rss_peak_mb'] for r in runs)
                flag = '!' if any(r['status'] != 'ok' for r in runs) else ''
                totals[d] += wall
                line += f'{f"{flag}{wall:.1f} / {peak:.0f}":>{col}}'
            print(line)
        print(f'{"TOTAL wall":<28}' + ''.join(f'{totals[d]:>{col}.1f}' for d in ds_values))
    if any(r['status'] != 'ok' for r in rows):
        print('\n! = stage raised an error; see the run.log next to its stages.json')
    if any(r['mode'] != 'bench' for r in rows):
        print('Note: times from profiled modes include profiler overhead.')


def main() -> int:
    """Summarize a results directory."""
    if len(sys.argv) != 2:  # noqa: PLR2004
        print(__doc__)
        return 1
    root = Path(sys.argv[1])
    rows = load_rows(root)
    if not rows:
        print(f'No stages.json found under {root}')
        return 1
    write_csv(rows, root / 'stages.csv')
    print_tables(rows)
    print(f'\nAll rows: {root / "stages.csv"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
