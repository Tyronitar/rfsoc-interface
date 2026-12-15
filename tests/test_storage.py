"""Tests for storage classes."""

import pickle
from pathlib import Path

import h5py
import pytest

from rfsocinterface.core.data.storage import DataStorage
from rfsocinterface.core.utils import DEFAULT_DATA_DIRECTORY

# ruff: disable[ARG004, D102]


class DummyStorage(DataStorage):
    """Dummy storage class for testing templates."""

    @staticmethod
    def get_template(date, setnum, data_dir=DEFAULT_DATA_DIRECTORY):
        return f'{date}-{setnum}-{data_dir}'


@pytest.mark.smoke
def test_load_accepts_positional_mode_for_filename(tmp_path):
    """Test that loading works using the filename as a positional argument."""
    path = tmp_path / 'example.h5'
    with h5py.File(path, 'w'):
        pass

    storage = DummyStorage.load(str(path), 'r')
    assert storage.filename == Path(path)
    assert storage.mode == 'r'
    storage.close()


@pytest.mark.smoke
def test_load_accepts_positional_mode_for_date_and_setnum(tmp_path):
    """Test that loading works using the date and setnum as positional arguments."""
    path = tmp_path / 'example.h5'
    with h5py.File(path, 'w'):
        pass

    class TemplateStorage(DataStorage):
        @staticmethod
        def get_template(date, setnum, data_dir=DEFAULT_DATA_DIRECTORY):
            return str(path)

    storage = TemplateStorage.load('20240101', 3, 'r')
    assert storage.filename == Path(path)
    assert storage.mode == 'r'
    storage.close()


@pytest.mark.smoke
@pytest.mark.parametrize('mode', ['r', 'a', 'w'])
def test_pickle_open_file_is_reopened(tmp_path, mode):
    """Test that an open file is closed, then reopened with its data intact."""
    path = tmp_path / 'example.h5'
    if mode == 'r':
        with h5py.File(path, 'w') as file:
            file['x'] = [1, 2, 3]
    storage = DummyStorage(path, mode=mode)
    if mode != 'r':
        storage.file['x'] = [1, 2, 3]

    data = pickle.dumps(storage)
    assert not storage.is_open

    received = pickle.loads(data)
    assert received.is_open
    assert received.filename == path
    assert list(received['x'][:]) == [1, 2, 3]
    received.close()


@pytest.mark.smoke
def test_pickle_closed_file_stays_closed(tmp_path):
    """Test that a file closed before pickling is not reopened by the receiver."""
    storage = DummyStorage(tmp_path / 'example.h5', mode='a')
    storage.file['x'] = [1, 2, 3]
    storage.close()

    received = pickle.loads(pickle.dumps(storage))
    assert not received.is_open

    # It can still be opened by hand
    received.open()
    assert list(received['x'][:]) == [1, 2, 3]
    received.close()


# ruff: enable[ARG004, D102]
