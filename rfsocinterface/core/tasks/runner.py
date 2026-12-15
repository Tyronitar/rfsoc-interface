"""Interface between the manager and the backend that runs in a separate thread."""

from __future__ import annotations

import logging
import queue
import threading
import time
import traceback
from dataclasses import dataclass
from enum import Enum, auto
from uuid import UUID

from PySide6.QtCore import QObject, Signal

from .backend import TaskBackend
from .task import Task

_logger = logging.getLogger(__name__)


class BackendCommandType(Enum):
    """Type of message to send to a backend."""

    START = auto()
    CANCEL = auto()
    TERMINATE = auto()
    STOP = auto()


@dataclass(frozen=True)
class BackendCommand:
    """A command issued to a manager's backend."""

    kind: BackendCommandType
    task_id: UUID | None = None
    task: Task | None = None

    def __str__(self) -> str:
        """Describe the command, without the task's arguments since they can be huge."""
        if self.task is not None:
            return f'{self.kind.name} for task "{self.task.name}" ({self.task_id})'
        if self.task_id is not None:
            return f'{self.kind.name} for task {self.task_id}'
        return self.kind.name


class BackendRunner(QObject):
    """Execute backend operations outside the GUI thread."""

    updated = Signal(object)
    command_failed = Signal(object, object, str, str)
    command_succeeded = Signal(object, object)
    stopped = Signal()
    fatal_error = Signal(str, str)

    def __init__(
        self,
        backend: TaskBackend,
        poll_interval: float = 0.03,
        parent: QObject | None = None,
    ):
        """Initialize a BackendRunner."""
        super().__init__(parent)

        self.backend = backend
        self.poll_interval = poll_interval

        self._commands: queue.Queue[BackendCommand] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stopping = False

    def start(self) -> None:
        """Start the BackendRunner's polling thread."""
        if self._thread is not None:
            raise RuntimeError('BackendRunner already started')

        self._thread = threading.Thread(
            target=self._run,
            name='TaskBackendRunner',
            daemon=False,
        )
        self._thread.start()

    def submit(self, task: Task) -> None:
        """Submit a task to the backend."""
        self._enqueue(BackendCommand(BackendCommandType.START, task.id, task))

    def cancel(self, task_id: UUID) -> None:
        """Cancel execution of a task."""
        self._enqueue(BackendCommand(BackendCommandType.CANCEL, task_id))

    def terminate(self, task_id: UUID) -> None:
        """Forceibly terminate execution of a task."""
        self._enqueue(BackendCommand(BackendCommandType.TERMINATE, task_id))

    def _enqueue(self, command: BackendCommand) -> None:
        """Add a command to the queue to be processed."""
        if self._stopping:
            raise RuntimeError('BackendRunner is stopping')
        self._commands.put(command)

    def request_stop(self) -> None:
        """Request that the BackendRunner end it's polling thread."""
        if not self._stopping:
            self._stopping = True
            self._commands.put(BackendCommand(BackendCommandType.STOP))

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for shutdown. Call only when blocking is acceptable."""
        if self._thread is None:
            return True

        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _execute(self, command: BackendCommand) -> None:
        """Pass a command to the backend for execution."""
        match command.kind:
            case BackendCommandType.START:
                assert command.task is not None
                self.backend.start(command.task)
            case BackendCommandType.CANCEL:
                assert command.task_id is not None
                self.backend.cancel(command.task_id)
            case BackendCommandType.TERMINATE:
                assert command.task_id is not None
                self.backend.terminate(command.task_id)
            case _:
                raise ValueError(f'Unexpected command: {command.kind}')

        self.command_succeeded.emit(command.task_id, command.kind)
        _logger.debug(f'Succesfully executed command {command}')

    def _run(self) -> None:
        """Wrapper around run loop for handling backend errors."""
        try:
            self._run_loop()
        except BaseException as exc:
            self.fatal_error.emit(
                f'{type(exc).__name__}: {exc}',
                traceback.format_exc(),
            )
            _logger.exception('Encountered fatal error in runner polling thread')
        finally:
            self._stop()

    def _run_loop(self) -> None:
        """Core loop for handling communications."""
        _logger.debug('Started backend polling thread')
        while True:
            # # If stopping, wait until the backend is finished with cleanup
            # if self._stopping:
            #     if self.backend.close():
            #         break
            #     update = self.backend.poll()
            #     if update.events or update.exited_workers:
            #         self.updated.emit(update)
            #     continue

            # Wait briefly for a command. This also determines
            # the normal polling interval.
            try:
                command = self._commands.get(timeout=self.poll_interval)
            except queue.Empty:
                command = None

            if command is not None:
                _logger.debug(f'Received command {command}')
                if command.kind == BackendCommandType.STOP:
                    self._stopping = True  # Probably redundant
                    break  # Go to the stopping block

                try:
                    self._execute(command)
                except Exception as exc:  # noqa: BLE001
                    # The manager logs the error
                    self.command_failed.emit(
                        command.kind,
                        command.task_id,
                        f'{type(exc).__name__}: {exc}',
                        traceback.format_exc(),
                    )

            # Drain additional commands without waiting.
            # Bound the batch so polling cannot be starved.
            for _ in range(99):
                try:
                    command = self._commands.get_nowait()
                except queue.Empty:
                    break

                _logger.debug(f'Received command {command}')
                if command.kind == BackendCommandType.STOP:
                    self._stopping = True
                    break

                try:
                    self._execute(command)
                except Exception as exc:  # noqa: BLE001
                    # The manager logs the error
                    self.command_failed.emit(
                        command.kind,
                        command.task_id,
                        f'{type(exc).__name__}: {exc}',
                        traceback.format_exc(),
                    )

            update = self.backend.poll()

            if update.events or update.exited_workers:
                self.updated.emit(update)

    def _stop(self):
        """Stop the backend and wait for resources to be cleaned up."""
        try:
            _logger.debug('Waiting for backend to close')
            while not self.backend.close():
                # Keep polling for WorkerExits and other events
                update = self.backend.poll()
                if update.events or update.exited_workers:
                    self.updated.emit(update)
                time.sleep(0.05)
            _logger.debug('Backend sucessfully closed')
        except BaseException as exc:
            self.fatal_error.emit(
                f'Backend cleanup failed: {exc}',
                traceback.format_exc(),
            )
            _logger.exception('Backend cleanup failed')
        finally:
            self.stopped.emit()
