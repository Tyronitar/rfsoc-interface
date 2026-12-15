"""Forwarding of log records from worker processes to the main process.

Worker processes don't share the logging configuration of the main process. Instead,
they send their records over the same connection as their events, and the main process
handles each one as if it was logged there.
"""

import logging
import logging.handlers
import typing
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID

from rfsocinterface.core.tasks.task import TaskEvent


@dataclass(frozen=True)
class LogEmitted(TaskEvent):
    """Event containing a log record from a worker process."""

    record: logging.LogRecord


class _ForwardingHandler(logging.handlers.QueueHandler):
    """Handler that sends records to the main process."""

    def __init__(self, task_id: UUID, send_event: Callable[[TaskEvent], None]):
        """Initialize a _ForwardingHandler."""
        super().__init__(queue=None)
        self.task_id = task_id
        self.send_event = send_event

    @typing.override
    def enqueue(self, record: logging.LogRecord) -> None:
        # The base class already made the record picklable
        self.send_event(LogEmitted(self.task_id, record))


def _existing_loggers() -> dict[str, logging.Logger]:
    """Get every logger other than the root, by name."""
    return {
        name: logger
        for name, logger in logging.root.manager.loggerDict.copy().items()
        if isinstance(logger, logging.Logger)  # Others are placeholders
    }


def get_log_levels() -> dict[str, int]:
    """Get the level of each logger that has one, with '' for the root logger."""
    levels = {
        name: logger.level
        for name, logger in _existing_loggers().items()
        if logger.level != logging.NOTSET
    }
    levels[''] = logging.root.level
    return levels


@contextmanager
def forward_logs(
    task_id: UUID,
    send_event: Callable[[TaskEvent], None],
    levels: dict[str, int],
) -> Generator[None, None, None]:
    """Send all log records of this process to the main process.

    Arguments:
        task_id (UUID): The task that this process is executing.
        send_event (Callable[[TaskEvent], None]): Sends an event to the main process.
            Must support calls from several threads.
        levels (dict[str, int]): The levels in the main process, from
            :func:`get_log_levels`. Records below these are not sent.
    """
    # Importing the main script can configure logging in this process. Remove that, or
    # those records would be handled both here and in the main process.
    for logger in _existing_loggers().values():
        logger.handlers.clear()
        logger.propagate = True
        logger.disabled = False
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)

    handler = _ForwardingHandler(task_id, send_event)
    logging.root.handlers[:] = [handler]
    try:
        yield
    finally:
        logging.root.removeHandler(handler)


def handle_forwarded_record(record: logging.LogRecord) -> None:
    """Handle a record from a worker according to this process's configuration."""
    logger = logging.getLogger(record.name)
    if logger.isEnabledFor(record.levelno):
        logger.handle(record)
