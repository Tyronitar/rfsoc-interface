"""Task creation and orchestration handling."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from PySide6.QtCore import QObject, Signal, Slot

from rfsocinterface.core.tasks.backend import BackendUpdate, TaskBackend
from rfsocinterface.core.tasks.runner import BackendCommandType, BackendRunner
from rfsocinterface.core.tasks.task import (
    ETA,
    TERMINAL_STATUSES,
    CancellationPolicy,
    Cancelled,
    Failed,
    IPCFailed,
    Message,
    Progress,
    Started,
    SubtaskETA,
    SubtaskFinished,
    SubtaskProgress,
    SubtasksDefined,
    SubtaskStarted,
    Succeeded,
    Task,
    TaskStatus,
)

_logger = logging.getLogger(__name__)


@dataclass
class TaskRecord:
    """A record of a task and its current state."""

    task: Task
    status: TaskStatus = TaskStatus.PENDING
    progress: Progress | None = None
    subtasks: dict[tuple[str, ...], SubtaskRecord] = field(default_factory=dict)
    result: Any = None
    error: str | None = None
    traceback: str | None = None
    worker_exited: bool = False
    start_time: float | None = None
    end_time: float | None = None
    eta: float | None = None
    cancel_requested: bool = False
    """Whether cancellation was requested for this task or one of its dependencies.

    A task may still finish as SUCCEEDED if it completes before reacting to the
    request, but its pending dependents are cancelled either way.
    """

    @property
    def subtask_progress(self) -> dict[tuple[str, ...], SubtaskProgress]:
        """Dictionary of each subtask's progress, if applicable."""
        return {
            path: subtask.progress
            for path, subtask in self.subtasks.items()
            if subtask.progress is not None
        }


@dataclass
class SubtaskRecord:
    """A record of a subtask and its current state."""

    name: str
    weight: float

    start_time: float | None = None
    end_time: float | None = None

    progress: SubtaskProgress | None = None
    eta: float | None = None

    @property
    def is_active(self) -> bool:
        """Whether the subtask is actively executing or not."""
        return self.start_time is not None and self.end_time is None


def _describe(task: Task) -> str:
    """Name a task in the log."""
    return f'"{task.name}" ({task.id})'


def _log_outcome(record: TaskRecord) -> None:
    """Log how a task ended.

    Call this once, when the task gets its final status. Every outcome reaches the
    manager, so the runner and backend don't log the errors that they report to it.
    """
    task = _describe(record.task)
    after = ''
    if record.start_time is not None:
        after = f' after {time.time() - record.start_time:.2f} seconds'

    match record.status:
        case TaskStatus.SUCCEEDED:
            _logger.info(f'Task {task} succeeded{after}')
        case TaskStatus.CANCELLED:
            reason = f': {record.error}' if record.error else ''
            _logger.info(f'Task {task} was cancelled{after}{reason}')
        case TaskStatus.SKIPPED:
            _logger.warning(f'Task {task} was skipped: {record.error}')
        case TaskStatus.FAILED:
            # The traceback ends with the error
            details = (record.traceback or record.error or 'Unknown error').rstrip()
            _logger.error(f'Task {task} failed{after}: {details}')
        case TaskStatus.UNKNOWN:
            _logger.warning(f'Lost track of task {task}{after}: {record.error}')


class TaskManager(QObject):
    """Widget for tracking task state and communicating with the GUI."""

    changed = Signal(object)
    event_received = Signal(object)

    def __init__(
        self,
        backend: TaskBackend,
        max_workers: int = 4,
        parent: QObject | None = None,
    ):
        """Initialize a TaskManager."""
        super().__init__(parent)

        self.backend = backend
        self.records: dict[UUID, TaskRecord] = {}

        self._stopping = False
        self._active: set[UUID] = set()
        self._resource_owners: dict[str, UUID] = {}
        self.max_workers = max_workers

        self.runner = BackendRunner(backend)
        self.runner.updated.connect(self._handle_update)
        self.runner.command_failed.connect(self._command_failed)
        self.runner.command_succeeded.connect(self._command_succeeded)
        self.runner.fatal_error.connect(self._handle_fatal_error)
        self.runner.start()

    def _validate_dependencies(self, task: Task) -> None:
        """Check that a task's dependencies are valid."""
        if task.id in task.depends_on:
            raise ValueError('A task cannot depend on itself')

        missing = task.depends_on - self.records.keys()

        if missing:
            raise ValueError(f'Task has unknown dependencies: {missing}')

    def submit(self, task: Task) -> UUID:
        """Submit a task to the manager."""
        if task.id in self.records:
            raise ValueError('Duplicate task ID')

        self._validate_dependencies(task)

        record = TaskRecord(task)
        self.records[task.id] = record

        self.changed.emit(record)
        self._schedule()

        _logger.debug(f'Succesfully scheduled new task {task.id}')

        return task.id

    def _dependencies_succeeded(self, task: Task) -> bool:
        """Check if all of a task's dependencies succeeded."""
        return all(
            self.records[dep_id].status == TaskStatus.SUCCEEDED
            and self.records[dep_id].worker_exited
            for dep_id in task.depends_on
        )

    def _resources_available(self, task: Task) -> bool:
        """Check that a task's required resources are available."""
        return all(resource not in self._resource_owners for resource in task.resources)

    def _acquire_resources(self, task: Task) -> None:
        """Assign resource ownership of the task."""
        for resource in task.resources:
            self._resource_owners[resource] = task.id

    def _release_resources(self, task: Task) -> None:
        """Free ownership of this task's resources after completion."""
        for resource in task.resources:
            if self._resource_owners.get(resource) == task.id:
                del self._resource_owners[resource]

    def _schedule(self) -> None:
        """Schedule submitted tasks for execution."""
        if self._stopping:
            return

        # Propagate failed dependencies
        for record in self.records.values():
            if record.status != TaskStatus.PENDING:
                continue

            dependencies = [self.records[dep_id] for dep_id in record.task.depends_on]

            # Cancelling a task cancels everything waiting on it. Records are in
            # submission order and dependencies must be submitted first, so this
            # single pass propagates through the whole chain.
            if any(dep.cancel_requested for dep in dependencies):
                record.status = TaskStatus.CANCELLED
                record.cancel_requested = True
                record.error = 'A dependency was cancelled'
                _log_outcome(record)
                self.changed.emit(record)
            elif any(
                dep.status
                in {
                    TaskStatus.FAILED,
                    TaskStatus.CANCELLED,
                    TaskStatus.SKIPPED,
                }
                for dep in dependencies
            ):
                record.status = TaskStatus.SKIPPED
                record.error = 'A dependency did not succeed'
                _log_outcome(record)
                self.changed.emit(record)

        # Dispatch ready tasks
        for record in self.records.values():
            if len(self._active) >= self.max_workers:
                break

            if record.status != TaskStatus.PENDING:
                continue

            task = record.task

            if not self._dependencies_succeeded(task):
                continue

            if not self._resources_available(task):
                continue

            self._acquire_resources(task)
            self._active.add(task.id)
            record.status = TaskStatus.STARTING
            self.changed.emit(record)

            try:
                self.runner.submit(task)
                _logger.debug(f'Dispatched task {task.id}')
            except Exception:
                self._active.remove(task.id)
                self._release_resources(task)
                raise

    def cancel(self, task_id: UUID):
        """Cancel a task."""
        record = self.records[task_id]
        match record.status:
            # Ignore for tasks that have already completed
            case (
                TaskStatus.CANCELLED
                | TaskStatus.SUCCEEDED
                | TaskStatus.FAILED
                | TaskStatus.SKIPPED
            ):
                return
            # Ignore duplicate requests
            case TaskStatus.CANCELLING:
                return
            # Cancel pending tasks locally without contacting the backend
            case TaskStatus.PENDING:
                if record.task.cancellation_policy == CancellationPolicy.DISABLED:
                    return
                record.cancel_requested = True
                record.status = TaskStatus.CANCELLED
                _log_outcome(record)
                self.changed.emit(record)
                self._schedule()
                return
            # Send cancellation request to the backend to handle for starting tasks
            case TaskStatus.STARTING:
                self.runner.cancel(task_id)
                record.cancel_requested = True
                record.status = TaskStatus.CANCELLING
                self.changed.emit(record)
            # Cancel a running task according to its policy
            case TaskStatus.RUNNING:
                match record.task.cancellation_policy:
                    case CancellationPolicy.COOPERATIVE:
                        self.runner.cancel(task_id)
                        record.cancel_requested = True
                        record.status = TaskStatus.CANCELLING
                        self.changed.emit(record)
                    case CancellationPolicy.TERMINATE:
                        self.terminate(task_id)
                    case CancellationPolicy.DISABLED:
                        return
        _logger.debug(f'Requested cancellation of task {task_id}')
        # Cancel dependents
        self._schedule()

    def terminate(self, task_id: UUID) -> None:
        """Forcibly terminate a currently executing task."""
        record = self.records[task_id]
        if record.status not in TERMINAL_STATUSES:
            self.runner.terminate(task_id)
            record.cancel_requested = True
            record.status = TaskStatus.CANCELLING
            self.changed.emit(record)
            _logger.debug(f'Requested forced termination of task {task_id}')
            # Cancel dependents
            self._schedule()

    @Slot(object)
    def _handle_update(self, updates: BackendUpdate):
        """Check for and handle updates from existing tasks."""
        for event in updates.events:
            record = self.records.get(event.task_id)

            if record is None:
                continue

            # Presevre message events, even if the task has already reached a terminal
            # state
            if isinstance(event, Message):
                self.event_received.emit(event)
                continue

            if record.status in TERMINAL_STATUSES:
                continue

            match event:
                case Started():
                    if record.status != TaskStatus.CANCELLING:
                        record.status = TaskStatus.RUNNING
                        record.start_time = event.start_time
                        _logger.info(f'Started task {_describe(record.task)}')
                case SubtasksDefined():
                    subtasks = {}
                    for path, name, weight in event.subtasks:
                        subtasks[path] = SubtaskRecord(
                            name=name,
                            weight=weight,
                        )
                    record.subtasks = subtasks
                case Progress():
                    record.progress = event
                case ETA():
                    record.eta = event.eta
                case SubtaskStarted():
                    subtask = record.subtasks[event.path]
                    subtask.start_time = event.start_time
                    _logger.debug(
                        f'Started subtask "{subtask.name}" of task '
                        f'{_describe(record.task)}'
                    )
                case SubtaskFinished():
                    subtask = record.subtasks[event.path]
                    subtask.end_time = event.end_time
                case SubtaskProgress():
                    subtask = record.subtasks[event.path]
                    subtask.progress = event
                case SubtaskETA():
                    subtask = record.subtasks[event.path]
                    subtask.eta = event.eta
                case Succeeded():
                    record.status = TaskStatus.SUCCEEDED
                    record.result = event.result
                case Failed():
                    record.status = TaskStatus.FAILED
                    record.error = event.error
                    record.traceback = event.traceback
                case Cancelled():
                    record.status = TaskStatus.CANCELLED
                case IPCFailed():
                    if record.status not in TERMINAL_STATUSES:
                        record.status = TaskStatus.FAILED
                    record.error = event.error

            if record.status in TERMINAL_STATUSES:
                _log_outcome(record)
            self.changed.emit(record)

        # Handle workers that have exited and been cleaned up by the backend
        for task_id, exit_info in updates.exited_workers.items():
            record = self.records.get(task_id)

            if record is None:
                continue

            record.worker_exited = True
            record.end_time = time.time()

            if record.status not in TERMINAL_STATUSES:
                if exit_info.receiver_error:
                    record.status = TaskStatus.FAILED
                    record.error = f'IPC failure: {exit_info.receiver_error}'
                elif exit_info.termination_requested:
                    record.status = TaskStatus.CANCELLED
                else:
                    record.status = TaskStatus.FAILED
                    record.error = (
                        f'Worker exited with code {exit_info.exit_code} '
                        'without reporting a terminal outcome'
                    )
                _log_outcome(record)
            self.changed.emit(record)

        # Release resources
        for task_id in updates.exited_workers:
            if task_id in self._active:
                self._active.remove(task_id)
                self._release_resources(self.records[task_id].task)

        # Schedule tasks if resources are available
        self._schedule()

    @Slot(object, object, str, str)
    def _command_failed(
        self, command: BackendCommandType, task_id: UUID, error: str, traceback: str
    ):
        """Handle failed commands sent to the runner."""
        record = self.records.get(task_id)

        if record is None or record.status in TERMINAL_STATUSES:
            # Likely harmless, such as cancelling a task that just finished
            _logger.debug(
                f'{command.name} failed for task {task_id}, which already ended: '
                f'{error}'
            )
            return

        match command:
            case BackendCommandType.START:
                record.status = TaskStatus.FAILED
                record.error = error
                record.traceback = traceback
                self._active.discard(task_id)
                self._release_resources(record.task)
                _log_outcome(record)
            case BackendCommandType.CANCEL | BackendCommandType.TERMINATE:
                # TODO: Report cancellation error to the GUI
                record.error = error
                record.traceback = traceback
                _logger.error(
                    f'{command.name} failed for task {_describe(record.task)}: '
                    f'{traceback.rstrip()}'
                )

        self.changed.emit(record)
        self._schedule()

    @Slot(str, str)
    def _handle_fatal_error(self, error: str, traceback: str):
        """Handle fatal errors reported by the runner."""
        # TODO: Mark affected tasks as failed or indicate unknown execution state
        for record in self.records.values():
            if record.worker_exited:
                continue

            record.error = f'Backend failure: {error}'
            record.traceback = traceback
            if record.status not in TERMINAL_STATUSES:
                # Backend crashed before verfiying that the task was completed
                record.status = TaskStatus.UNKNOWN
                _log_outcome(record)  # The runner logs the traceback
            self.changed.emit(record)

    @Slot(object, object)
    def _command_succeeded(self, task_id: UUID, command: BackendCommandType):
        """Hook for acknowledging command completion."""
        # TODO: Add some acknowledgment logic if desired.

    def close(self) -> None:
        """Close the manager and do the necessary cleanup."""
        self._stopping = True
        self.runner.request_stop()
        _logger.debug('Succesfully closed TaskManager')
