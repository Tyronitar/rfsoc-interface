"""Run one profiling case of the data pipeline and record per-stage time and memory.

This mirrors `Pipeline.from_tod` (or `Pipeline.from_consolidated_data` with
`--start consolidated`), but times each stage separately:

    ConsolidatedData.from_tod  ->  create_processed_data  ->  each DataRoutine

For every stage it records wall time, CPU time (this process plus finished children),
RSS at the start and end, and peak RSS (sampled, including child processes). The
results are written to `<outdir>/stages.json` and printed as a table.

Run it on its own for clean timings, or under a profiler (see `profiling/profile.sh`).
The timings from a profiled run are inflated by the profiler and should not be
compared against unprofiled ones.

Examples:
    poetry run python profiling/run_case.py small_map --ds 16
    poetry run python profiling/run_case.py long_beammap --ds 4 --only BinTODIntoMap
    poetry run python profiling/run_case.py --list
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import resource
import sys
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# Must be set before matplotlib is imported anywhere
os.environ.setdefault('MPLBACKEND', 'Agg')

import psutil
from cases import CASES, build_routines, unexercised_routines

from rfsocinterface.core.data import ConsolidatedData

_logger = logging.getLogger('profiling')

MB = 1024**2


class RssSampler(threading.Thread):
    """Background thread that tracks peak RSS of this process and its children.

    Child RSS is summed, so pages shared after fork are counted once per process; treat
    the total as an upper bound when a process pool is running.
    """

    def __init__(self, interval_s: float = 0.05):
        super().__init__(daemon=True, name='RssSampler')
        self.interval_s = interval_s
        self._proc = psutil.Process()
        self._lock = threading.Lock()
        self._peak = 0
        self._stop = threading.Event()

    def current(self) -> int:
        """Return the current total RSS in bytes."""
        total = self._proc.memory_info().rss
        for child in self._proc.children(recursive=True):
            with suppress(psutil.Error):
                total += child.memory_info().rss
        return total

    def reset(self) -> int:
        """Reset the peak to the current RSS and return it."""
        now = self.current()
        with self._lock:
            self._peak = now
        return now

    def peak(self) -> int:
        """Return the peak RSS since the last reset."""
        now = self.current()
        with self._lock:
            self._peak = max(self._peak, now)
            return self._peak

    def run(self):
        """Sample until stopped."""
        while not self._stop.wait(self.interval_s):
            try:
                now = self.current()
            except psutil.Error:
                continue
            with self._lock:
                self._peak = max(self._peak, now)

    def stop(self):
        """Stop sampling."""
        self._stop.set()


class CountingContext:
    """A TaskContext that does nothing except count how often it is called.

    The GUI always passes a context, so running with one exercises the same
    progress / cancellation code paths. The counts show how chatty each stage is.
    """

    def __init__(self):
        self.progress_calls = 0
        self.cancel_checks = 0

    def emit(self, kind: str, payload: Any):  # noqa: D102
        pass

    def progress(self, value=None, *, minimum=None, maximum=None, label=None):  # noqa: D102
        self.progress_calls += 1

    def eta(self, value: float):  # noqa: D102
        pass

    def is_cancelled(self) -> bool:  # noqa: D102
        self.cancel_checks += 1
        return False

    def check_cancelled(self) -> None:  # noqa: D102
        self.cancel_checks += 1


@dataclass
class StageResult:
    """Measurements for one stage of the pipeline."""

    name: str
    status: str = 'ok'
    wall_s: float = 0.0
    cpu_s: float = 0.0
    rss_start_mb: float = 0.0
    rss_end_mb: float = 0.0
    rss_peak_mb: float = 0.0
    progress_calls: int = 0
    cancel_checks: int = 0
    error: str | None = None


@dataclass
class RunResult:
    """Measurements for a whole run."""

    case: str
    date: str
    setnum: int
    downsampling_factor: int | None
    start: str
    dataset: str
    context: str
    stages: list[StageResult] = field(default_factory=list)
    total_wall_s: float = 0.0
    maxrss_self_mb: float = 0.0
    maxrss_children_mb: float = 0.0
    profiler: str | None = None


def _cpu_seconds() -> float:
    self_ = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return self_.ru_utime + self_.ru_stime + children.ru_utime + children.ru_stime


class StageRunner:
    """Runs stages and measures each one."""

    def __init__(self, result: RunResult, sampler: RssSampler, use_context: bool):
        self.result = result
        self.sampler = sampler
        self.use_context = use_context

    @contextmanager
    def stage(self, name: str) -> Iterator[CountingContext | None]:
        """Measure the enclosed block as one stage."""
        stage = StageResult(name)
        ctx = CountingContext() if self.use_context else None
        stage.rss_start_mb = self.sampler.reset() / MB
        cpu0 = _cpu_seconds()
        t0 = time.perf_counter()
        _logger.info(f'[profiling] >>> {name}')
        try:
            yield ctx
        except BaseException as e:
            stage.status = 'error'
            stage.error = f'{type(e).__name__}: {e}'
            raise
        finally:
            stage.wall_s = time.perf_counter() - t0
            stage.cpu_s = _cpu_seconds() - cpu0
            stage.rss_peak_mb = self.sampler.peak() / MB
            stage.rss_end_mb = self.sampler.current() / MB
            if ctx is not None:
                stage.progress_calls = ctx.progress_calls
                stage.cancel_checks = ctx.cancel_checks
            self.result.stages.append(stage)
            _logger.info(
                f'[profiling] <<< {name}: {stage.status}, {stage.wall_s:.2f} s, '
                f'peak {stage.rss_peak_mb:.0f} MB'
            )


def _detect_profiler() -> str | None:
    if 'memray' in sys.modules:
        return 'memray'
    if 'cProfile' in sys.modules:
        return 'cProfile'
    if 'line_profiler' in sys.modules or 'kernprof' in sys.modules:
        return 'line_profiler'
    return os.environ.get('PROFILER')  # py-spy is invisible; profile.sh sets this


def print_table(result: RunResult) -> None:
    """Print the stage results as a table."""
    header = (
        f'{"stage":<28} {"status":<6} {"wall s":>9} {"cpu s":>9} {"cpu/wall":>8} '
        f'{"start MB":>9} {"peak MB":>9} {"end MB":>9} {"progress":>9}'
    )
    print()
    print(
        f'{result.case} ({result.date}_set{result.setnum}), '
        f'ds={result.downsampling_factor}, start={result.start}, '
        f'dataset={result.dataset}, profiler={result.profiler}'
    )
    print(header)
    print('-' * len(header))
    for s in result.stages:
        ratio = s.cpu_s / s.wall_s if s.wall_s else 0
        print(
            f'{s.name:<28} {s.status:<6} {s.wall_s:9.2f} {s.cpu_s:9.2f} {ratio:8.2f} '
            f'{s.rss_start_mb:9.0f} {s.rss_peak_mb:9.0f} {s.rss_end_mb:9.0f} '
            f'{s.progress_calls:9d}'
        )
    print('-' * len(header))
    print(
        f'total wall {result.total_wall_s:.2f} s, max RSS self '
        f'{result.maxrss_self_mb:.0f} MB, largest child {result.maxrss_children_mb:.0f} MB'
    )
    for s in result.stages:
        if s.error:
            print(f'  ! {s.name}: {s.error}')


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments."""
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument('case', nargs='?', choices=sorted(CASES), help='Case to run')
    p.add_argument('--list', action='store_true', help='List cases and exit')
    p.add_argument(
        '--ds', type=int, default=16, help='Downsampling factor (default 16)'
    )
    p.add_argument(
        '--start',
        choices=['tod', 'consolidated'],
        default='tod',
        help=(
            'Start from the raw TOD (default) or from the existing consolidated file. '
            'With "consolidated", --ds is ignored: the downsampling is whatever the '
            'consolidated file was made with.'
        ),
    )
    p.add_argument(
        '--dataset', choices=['data_mK', 'data_freq'], help='Override case dataset'
    )
    p.add_argument(
        '--only', nargs='+', default=None, metavar='ROUTINE',
        help='Run only these routines (by name). Data creation stages always run.',
    )
    p.add_argument(
        '--skip', nargs='+', default=[], metavar='ROUTINE', help='Skip these routines'
    )
    p.add_argument(
        '--no-context', action='store_true',
        help='Pass context=None instead of a counting TaskContext',
    )
    p.add_argument(
        '--fail-fast', action='store_true',
        help='Stop at the first routine that raises (default: record and continue)',
    )
    p.add_argument(
        '--outdir', type=Path, default=None,
        help='Where to write stages.json, the log and plots '
        '(default profiling/results/<case>_ds<N>)',
    )
    args = p.parse_args(argv)
    if not args.list and args.case is None:
        p.error('a case is required (or use --list)')
    return args


def list_cases() -> None:
    """Print the available cases."""
    for c in CASES.values():
        print(f'{c.name:<14} {c.date}_set{c.setnum:<6} {c.kind:<8} {c.description}')
    missing = unexercised_routines()
    if missing:
        print(f'\nWARNING: registered routines not run by any case: {sorted(missing)}')
    else:
        print('\nEvery registered DataRoutine is run by at least one case.')


def setup_logging(outdir: Path) -> None:
    """Log INFO to the console and DEBUG to a file in outdir."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s')
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    logfile = logging.FileHandler(outdir / 'run.log', mode='w')
    logfile.setLevel(logging.DEBUG)
    logfile.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(logfile)
    # Quieten very chatty third party loggers
    for name in ('matplotlib', 'PIL', 'h5py'):
        logging.getLogger(name).setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    """Run a case."""
    args = parse_args(argv)
    if args.list:
        list_cases()
        return 0

    case = CASES[args.case]
    outdir = (
        args.outdir
        or Path(__file__).parent / 'results' / f'{case.name}_ds{args.ds}'
    ).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    setup_logging(outdir)

    routines = build_routines(case, outdir, args.dataset)
    if args.only is not None:
        routines = [r for r in routines if r.name in args.only]
    routines = [r for r in routines if r.name not in args.skip]

    result = RunResult(
        case=case.name,
        date=case.date,
        setnum=case.setnum,
        downsampling_factor=args.ds if args.start == 'tod' else None,
        start=args.start,
        dataset=args.dataset or case.dataset,
        context='none' if args.no_context else 'counting',
        profiler=_detect_profiler(),
    )

    sampler = RssSampler()
    # Python 3.12's cProfile records every thread into one call stack, so a sampling
    # thread corrupts its results. Without it, peak RSS only covers stage start and end.
    if result.profiler != 'cProfile':
        sampler.start()
    runner = StageRunner(result, sampler, use_context=not args.no_context)

    # CheckFocus writes its pdf to the working directory
    os.chdir(outdir)

    t_start = time.perf_counter()
    exit_code = 0
    pdata = None
    try:
        if args.start == 'tod':
            with runner.stage('ConsolidatedData.from_tod') as ctx:
                cd = ConsolidatedData.from_tod(
                    case.date, case.setnum, downsampling_factor=args.ds, context=ctx
                )
        else:
            with runner.stage('ConsolidatedData.load') as ctx:
                cd = ConsolidatedData.load(case.date, case.setnum)
                result.downsampling_factor = _read_ds(cd)

        try:
            with runner.stage('create_processed_data') as ctx:
                pdata = cd.create_processed_data(context=ctx)
        finally:
            cd.close()

        for routine in routines:
            try:
                with runner.stage(routine.name) as ctx:
                    routine.apply(pdata, context=ctx)
            except Exception:
                _logger.exception(f'[profiling] {routine.name} failed')
                exit_code = 1
                if args.fail_fast:
                    break
    except Exception:
        _logger.exception('[profiling] data creation failed')
        traceback.print_exc()
        exit_code = 2
    finally:
        if pdata is not None:
            pdata.close()
        sampler.stop()
        result.total_wall_s = time.perf_counter() - t_start
        # ru_maxrss is in KiB on Linux
        result.maxrss_self_mb = (
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        )
        result.maxrss_children_mb = (
            resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024
        )
        (outdir / 'stages.json').write_text(json.dumps(asdict(result), indent=2))
        print_table(result)
        print(f'\nResults written to {outdir}')
    return exit_code


def _read_ds(cd: ConsolidatedData) -> int | None:
    """Read the downsampling factor from the consolidated file's processing history."""
    try:
        history = cd.file['processing_history']
        step_0 = history[sorted(history)[0]]
        return int(json.loads(step_0.attrs['params'])['downsampling_factor'])
    except Exception:  # noqa: BLE001
        _logger.warning('[profiling] Could not read downsampling factor', exc_info=True)
        return None


if __name__ == '__main__':
    sys.exit(main())
