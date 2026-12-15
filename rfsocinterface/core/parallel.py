"""Tools for splitting work between processes.

The worker processes are started with loky. By default, Python's own
`ProcessPoolExecutor` forks the current process, which can make the workers hang if it
uses Qt or threads. Its alternative, "spawn", only works in scripts that put all of
their code under ``if __name__ == '__main__':``. Neither applies to loky.
"""

import os
import signal
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
from pathlib import Path
from typing import Protocol

import matplotlib as mpl
import pikepdf
import tqdm
from loky import ProcessPoolExecutor
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure

from rfsocinterface.core.tasks import TaskContext

__all__ = (
    'PageGroup',
    'get_n_workers',
    'map_in_processes',
    'save_pdf_pages',
    'split_into_slices',
)

# Each worker that makes plots uses a few hundred MB
DEFAULT_MAX_WORKERS = 8
# How often to check whether the task was cancelled while waiting for the workers
CANCEL_POLL_SECONDS = 0.2
# How often the workers check whether the main process is still running
PARENT_POLL_SECONDS = 1


def _exit_with_parent(parent_pid: int):
    """Exit this worker soon after the process that started it is gone."""
    while os.getppid() == parent_pid:
        time.sleep(PARENT_POLL_SECONDS)
    os._exit(1)


def _initialize_worker(parent_pid: int):
    """Set up a worker process."""
    # Ctrl+C is sent to every process. Let the main process decide what to do.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # The workers would keep running if the main process was killed
    threading.Thread(target=_exit_with_parent, args=(parent_pid,), daemon=True).start()
    # Workers only draw to files, so they don't need a GUI backend
    mpl.use('Agg')


def get_n_workers(n_items: int, n_workers: int | None = None) -> int:
    """Return how many processes to use for a number of items.

    Arguments:
        n_items (int): The number of items to split between the processes.
        n_workers (int, optional): The most processes to use. Defaults to None, which
            uses up to `DEFAULT_MAX_WORKERS` or the number of available CPUs.
    """
    if n_workers is None:
        n_workers = min(DEFAULT_MAX_WORKERS, len(os.sched_getaffinity(0)))
    if n_workers < 1:
        raise ValueError(f'n_workers must be at least 1, not {n_workers}')
    return max(1, min(n_workers, n_items))


def split_into_slices(n_items: int, size: int) -> list[slice]:
    """Split a range of items into consecutive slices of up to `size` items."""
    return [
        slice(start, min(start + size, n_items)) for start in range(0, n_items, size)
    ]


def map_in_processes[T, R](
    function: Callable[[T], R],
    items: Sequence[T],
    n_workers: int | None = None,
    context: TaskContext | None = None,
) -> Generator[tuple[int, R], None, None]:
    """Call a function on each item, using several processes.

    Results are yielded as soon as they are ready, which is not necessarily in order. If
    an item fails, the task is cancelled, or the generator is closed, then the items
    that haven't started are dropped and the workers are killed. If that could leave
    something unfinished, such as a file, then the caller has to clean it up.

    Arguments:
        function (Callable[[T], R]): The function to call. Must be picklable.
        items (Sequence[T]): The items to call the function on. Must be picklable.
        n_workers (int, optional): The most processes to use. Everything runs in the
            current process if it is 1. Defaults to None, see :func:`get_n_workers`.
        context (TaskContext, optional): Used to check for cancellation.

    Yields:
        (tuple[int, R]): The index of an item and its result.

    Raises:
        TaskCancelled: If the task is cancelled.
    """
    n_workers = get_n_workers(len(items), n_workers)
    if n_workers == 1:
        for i, item in enumerate(items):
            if context is not None:
                context.check_cancelled()
            yield i, function(item)
        return

    executor = ProcessPoolExecutor(
        max_workers=n_workers,
        initializer=_initialize_worker,
        initargs=(os.getpid(),),
    )
    finished = False
    try:
        indices = {executor.submit(function, item): i for i, item in enumerate(items)}
        pending = set(indices)
        while pending:
            if context is not None:
                context.check_cancelled()
            done, pending = wait(
                pending, timeout=CANCEL_POLL_SECONDS, return_when=FIRST_COMPLETED
            )
            for future in done:
                yield indices[future], future.result()
        finished = True
    finally:
        executor.shutdown(wait=True, kill_workers=not finished)


class PageGroup(Protocol):
    """Draws some of the pages of a PDF.

    Groups are sent to other processes, so they must be picklable. Only store arrays and
    settings in them. In particular, h5py objects can't be pickled, so load the data
    that the pages need beforehand.
    """

    def draw(self) -> Iterator[Figure]:
        """Yield the figure for each page.

        Each figure is saved before the next one is requested, so the same figure can be
        changed and yielded again. This is much faster than making new ones.
        """


def _save_figures(figures: Iterable[Figure], path: Path):
    """Save each figure to a page of a PDF."""
    with PdfPages(path) as pdf:
        for fig in figures:
            pdf.savefig(fig)


def _draw_group(args: tuple[PageGroup, Path]):
    """Save a group of pages to its own PDF."""
    group, path = args
    _save_figures(group.draw(), path)


def _merge_pdfs(paths: Sequence[Path], output: Path):
    """Combine several PDFs into one."""
    with pikepdf.new() as merged:
        sources = []
        try:
            for path in paths:
                source = pikepdf.open(path)
                # The pages are only copied when saving, so the file has to stay open
                sources.append(source)
                merged.pages.extend(source.pages)
            merged.save(output)
        finally:
            for source in sources:
                source.close()


def save_pdf_pages(
    path: Path | str,
    groups: Sequence[PageGroup],
    summary: Sequence[Figure] = (),
    n_workers: int | None = None,
    context: TaskContext | None = None,
    label: str | None = None,
    first_step: int = 0,
    n_steps: int | None = None,
):
    """Save plots to the pages of a PDF, using several processes to draw them.

    An existing file is only replaced after all of the pages are finished.

    Arguments:
        path (Path | str): Where to save the PDF.
        groups (Sequence[PageGroup]): The pages to draw, in order. Each group is drawn
            by one process. Groups should take at least a second or so, or sending them
            to the other processes takes longer than it saves.
        summary (Sequence[Figure], optional): Figures to put on the first pages, before
            the groups. Defaults to no figures.
        n_workers (int, optional): The most processes to use. Everything is drawn in the
            current process if it is 1. Defaults to None, see :func:`get_n_workers`.
        context (TaskContext, optional): Used to report progress after each group and to
            check for cancellation.
        label (str, optional): The label for the progress.
        first_step (int, optional): The number of steps that the task finished before
            this, if saving the pages is only part of it. Each group is one step.
            Defaults to 0.
        n_steps (int, optional): The total number of steps in the task, including the
            groups. Defaults to None, which is `first_step` plus the number of groups.

    Raises:
        TaskCancelled: If the task is cancelled.
    """
    if not summary and not groups:
        raise ValueError('There are no pages to save')
    if n_steps is None:
        n_steps = first_step + len(groups)

    # Resolve links, so that the file they point to is replaced instead of the link
    path = Path(path).resolve()
    # Needs to be in the same folder, so that it can be moved without copying it
    unfinished_path = path.with_name(f'.{path.stem}_{os.getpid()}_unfinished.pdf')

    with tempfile.TemporaryDirectory(prefix='rfsocinterface_pdf_') as temp_dir:
        summary_paths = []
        if summary:
            summary_paths.append(Path(temp_dir) / 'summary.pdf')
            _save_figures(summary, summary_paths[0])

        group_paths = [Path(temp_dir) / f'{i}.pdf' for i in range(len(groups))]
        results = map_in_processes(
            _draw_group,
            list(zip(groups, group_paths, strict=True)),
            n_workers=n_workers,
            context=context,
        )
        progress_bar = tqdm.tqdm(results, total=len(groups), desc=label)
        for n_done, _ in enumerate(progress_bar, start=1):
            if context is not None:
                context.progress(
                    first_step + n_done, minimum=0, maximum=n_steps, label=label
                )

        try:
            _merge_pdfs(summary_paths + group_paths, unfinished_path)
            unfinished_path.replace(path)
        finally:
            unfinished_path.unlink(missing_ok=True)
