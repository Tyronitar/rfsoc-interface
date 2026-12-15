"""Tests for splitting work between processes."""

import multiprocessing as mp
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pikepdf
import pytest
from matplotlib.figure import Figure

from rfsocinterface.core.parallel import (
    get_n_workers,
    map_in_processes,
    save_pdf_pages,
    split_into_slices,
)
from rfsocinterface.core.tasks import TaskCancelled


class FakeContext:
    """A TaskContext that is cancelled after a number of progress updates."""

    def __init__(self, cancel_after=None):  # noqa: D107
        self.values = []
        self.cancel_after = cancel_after

    def progress(self, value, *, minimum, maximum, label=None):  # noqa: D102
        self.values.append((value, minimum, maximum, label))

    def check_cancelled(self):  # noqa: D102
        if self.cancel_after is not None and len(self.values) >= self.cancel_after:
            raise TaskCancelled


@dataclass
class Pages:
    """Draws one line per page, with the same figure."""

    data: npt.NDArray
    delay: float = 0
    fail: bool = False

    def draw(self):  # noqa: D102
        fig = Figure(figsize=(3, 2))
        ax = fig.add_subplot()
        (line,) = ax.plot(np.zeros(self.data.shape[1]))
        ax.set_ylim(0, 100)
        for row in self.data:
            time.sleep(self.delay)
            if self.fail:
                raise RuntimeError('Failed to draw')
            line.set_ydata(row)
            ax.set_title(f'Page {row[0]}')
            yield fig


def _groups(n_pages=12, size=3, **kwargs):
    data = np.arange(n_pages)[:, np.newaxis] * np.ones(5)
    return [Pages(data[s], **kwargs) for s in split_into_slices(n_pages, size)]


def _page_contents(path):
    with pikepdf.open(path) as pdf:
        return [page.Contents.read_bytes() for page in pdf.pages]


def _square(x):
    time.sleep(0.01 * (5 - x))
    return x**2, os.getpid()


def _record_pid_and_wait(folder: Path):
    (folder / str(os.getpid())).touch()
    time.sleep(60)


def _run_stuck_workers(folder: Path):
    for _ in map_in_processes(_record_pid_and_wait, [folder] * 2, n_workers=2):
        pass


def _is_running(pid):
    try:
        status = Path(f'/proc/{pid}/stat').read_text()
    except FileNotFoundError:
        return False
    return status.rpartition(')')[2].split()[0] != 'Z'


def _wait_for(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, 'Timed out'
        time.sleep(0.05)


def test_split_into_slices():
    """Every item is in one slice, and only the last one is shorter."""
    assert split_into_slices(7, 3) == [slice(0, 3), slice(3, 6), slice(6, 7)]
    assert split_into_slices(6, 3) == [slice(0, 3), slice(3, 6)]
    assert split_into_slices(0, 3) == []


def test_get_n_workers():
    """There are never more workers than items, but always at least one."""
    assert get_n_workers(3, 8) == 3
    assert get_n_workers(100, 4) == 4
    assert get_n_workers(0) == 1
    with pytest.raises(ValueError, match='at least 1'):
        get_n_workers(3, 0)


@pytest.mark.parametrize('n_workers', [1, 3])
def test_map_in_processes(n_workers):
    """Each result is returned with the index of its item."""
    results = dict(map_in_processes(_square, range(5), n_workers=n_workers))
    assert {i: value for i, (value, _) in results.items()} == {
        i: i**2 for i in range(5)
    }
    in_main_process = os.getpid() in {pid for _, pid in results.values()}
    assert in_main_process == (n_workers == 1)


def test_works_without_main_guard(tmp_path):
    """Scripts don't need a main guard, and only run once."""
    script = tmp_path / 'script.py'
    script.write_text(
        'from rfsocinterface.core.parallel import map_in_processes\n'
        "print('started')\n"
        'def double(x):\n'
        '    return 2 * x\n'
        'print(sorted(map_in_processes(double, range(3), n_workers=2)))\n'
    )
    result = subprocess.run(
        [sys.executable, script], capture_output=True, text=True, timeout=60, check=True
    )
    assert result.stdout.splitlines() == ['started', '[(0, 0), (1, 2), (2, 4)]']


def test_cancel_stops_workers(tmp_path):
    """Cancelling stops the functions that are already running."""

    class CancelWhenRunning(FakeContext):
        def check_cancelled(self):
            if any(tmp_path.iterdir()):
                raise TaskCancelled

    results = map_in_processes(
        _record_pid_and_wait, [tmp_path] * 4, n_workers=2, context=CancelWhenRunning()
    )
    with pytest.raises(TaskCancelled):
        list(results)
    assert not any(_is_running(int(file.name)) for file in tmp_path.iterdir())


def test_workers_exit_if_parent_is_killed(tmp_path):
    """Workers don't keep running if the process that started them is killed."""
    parent = mp.get_context('spawn').Process(
        target=_run_stuck_workers, args=(tmp_path,)
    )
    parent.start()
    _wait_for(lambda: len(list(tmp_path.iterdir())) == 2)
    pids = [int(file.name) for file in tmp_path.iterdir()]
    assert all(_is_running(pid) for pid in pids)
    os.kill(parent.pid, signal.SIGKILL)
    parent.join()
    _wait_for(lambda: not any(_is_running(pid) for pid in pids))


def test_parallel_pages_match_serial(tmp_path):
    """Pages are in order and the same as when one process draws them."""
    summary = list(Pages(np.full((1, 5), 50.0)).draw())
    context = FakeContext()
    save_pdf_pages(
        tmp_path / 'parallel.pdf',
        _groups(),
        summary,
        n_workers=3,
        context=context,
        label='Plotting',
    )
    save_pdf_pages(tmp_path / 'serial.pdf', _groups(), summary, n_workers=1)

    pages = _page_contents(tmp_path / 'parallel.pdf')
    assert len(pages) == len(set(pages)) == 13
    assert pages == _page_contents(tmp_path / 'serial.pdf')
    assert context.values == [(i, 0, 4, 'Plotting') for i in range(1, 5)]


@pytest.mark.parametrize('n_workers', [1, 2])
@pytest.mark.parametrize('reason', ['cancelled', 'failed'])
def test_existing_file_is_kept_if_unfinished(tmp_path, n_workers, reason):
    """The old file is kept, and nothing else is left behind."""
    path = tmp_path / 'plots.pdf'
    path.write_text('old')
    if reason == 'cancelled':
        context, groups, error = FakeContext(1), _groups(delay=0.05), TaskCancelled
    else:
        context, groups, error = None, _groups(fail=True), RuntimeError
    with pytest.raises(error):
        save_pdf_pages(path, groups, n_workers=n_workers, context=context)
    assert path.read_text() == 'old'
    assert list(tmp_path.iterdir()) == [path]


def test_no_pages(tmp_path):
    """Saving nothing is an error instead of an invalid file."""
    with pytest.raises(ValueError, match='no pages'):
        save_pdf_pages(tmp_path / 'plots.pdf', [])
