"""Module for data storage classes."""

from __future__ import annotations

import glob
import json
import logging
import shutil
import tempfile
import typing
from collections.abc import Iterator
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Self, overload

import h5py
import numpy as np
import numpy.typing as npt
from kidpy3.data_handler import RawDataFile
from packaging.version import Version

from rfsocinterface import __version__ as VERSION
from rfsocinterface.core.data.utils import (
    AZ_BACKLASH_DEG,
    CALIBRATION_TABLE_DTYPE,
    TONES_TABLE_DTYPE,
    TelescopeAlignment,
    align_telescope_positions,
    apply_backlash,
    compute_df_per_mK,
    find_missed_packets,
    find_missed_packets_with_indices,
    generate_calibrated_data,
    get_channel_group_name,
    get_detector_positions_no_interp,
    get_initial_position_from_params,
    get_parked_position,
    get_step_group_name,
    interpolate_missing_data,
    interpolate_timestamp_streaming,
    rotate_basis,
    subtract_mean,
    summarize_alignment,
)
from rfsocinterface.core.params import DEFAULT_DFOVERF_PER_MK
from rfsocinterface.core.sweeps import LoSweepData
from rfsocinterface.core.tasks import TaskContext
from rfsocinterface.core.utils import (
    DEFAULT_DATA_DIRECTORY,
    PERMISSIONS_ALL_FULL,
    ChanmaskValue,
    H5pyObject,
    PathLike,
    chunked_downsample,
    compute_chunk_shape,
    decimate_in_chunks,
    ensure_path,
    get_azel_template,
    get_consolidated_file_template,
    get_file_stub,
    get_git_hash,
    get_optcam_template,
    get_processed_file_template,
    get_tod_template,
    iterate_chunks,
    list_datasets,
    search,
    search_regex,
)

_logger = logging.getLogger(__name__)


TELESCOPE_ALIGNMENT_GROUP = 'telescope_alignment'

# Number of steps for tracking progress of ConsolidatedData.from_tod
FROM_TOD_BASE_STEPS = 3  # Steps for general file creation
FROM_TOD_STEPS_PER_CHANNEL = 11  # Steps taken when procesing any channel
FROM_TOD_TELESCOPE_STEPS = 2  # Steps for getting telescope / detector positions
# + 1 for copying telescope data, if applicable
# + 1 for copying optical camera data, if applicable

PROCESSED_INIT_BASE_STEPS = 2  # Steps for general processed data creation
PROCESSED_INIT_STEPS_PER_CHANNEL = 4  # Steps taken when procesing any channel

# Use higher weights for DataStorage methods, since they're slower than most routines
FROM_TOD_PROGRESS_WEIGHT = 4.0
PROCESSED_INIT_PROGRESS_WEIGHT = 2.5


def store_telescope_alignment(
    channel_group: h5py.Group,
    alignment: TelescopeAlignment | None,
    note: str | None = None,
):
    """Save the statistics of a telescope alignment in a channel group.

    Creates ``<channel>/telescope_alignment``, replacing any existing one, containing:
    - attrs['summary']: JSON of :func:`summarize_alignment`, in seconds.
    - attrs['code_version'], attrs['created'] and, if given, attrs['note'].
    - pulse_time, pulse_axis, pulse_offset, pulse_residual, pulse_used: every
        telescope pulse found, if the PPS was used (seconds, telescope clock).
    - clock_knots, clock_values: the fitted clock offset curve shared by the axes,
        if the PPS was used (seconds).

    Arguments:
        channel_group (h5py.Group): The channel group to save the statistics in.
        alignment (TelescopeAlignment | None): The result of
            :func:`align_telescope_positions`, or None if the telescope positions were
            interpolated without using the PPS.
        note (str | None, optional): A note to save with the statistics.
    """
    if TELESCOPE_ALIGNMENT_GROUP in channel_group:
        del channel_group[TELESCOPE_ALIGNMENT_GROUP]
    group = channel_group.create_group(TELESCOPE_ALIGNMENT_GROUP)
    if alignment is None:
        summary = {'aligned': False}
        note = note or 'The PPS was not used to align the telescope positions.'
    else:
        summary = summarize_alignment(alignment)
    group.attrs['summary'] = json.dumps(summary)
    group.attrs['code_version'] = get_git_hash()
    group.attrs['created'] = datetime.now(UTC).isoformat()
    if note is not None:
        group.attrs['note'] = note

    if alignment is None or not alignment.aligned:
        return
    info = alignment.info
    group.create_dataset('pulse_time', data=info['pulse_times'])
    group.create_dataset('pulse_axis', data=info['pulse_axes'].astype('S2'))
    group.create_dataset('pulse_offset', data=info['pulse_offsets'])
    group.create_dataset('pulse_residual', data=info['pulse_residuals'])
    group.create_dataset('pulse_used', data=info['pulse_inliers'], dtype=bool)
    group.create_dataset('clock_knots', data=info['clock_model'].knots)
    group.create_dataset('clock_values', data=info['clock_model'].values)


class DataStorage:
    """Thin wrapper around HDF5 files for data storage.

    Attributes:
        file (h5py.File): The file that the file is stored in.
    """

    @ensure_path(1)
    def __init__(self, filename: Path, open_file: bool = True, mode: str = 'a'):
        """Initialize a DataStorage Object."""
        self.filename = filename
        self.file = None
        self.mode = None
        if open_file:
            self.open(mode=mode)

    @overload
    @classmethod
    def load(cls, filename: str, mode: str = 'a') -> Self:
        pass

    @overload
    @classmethod
    def load(
        cls,
        date: str,
        setnum: int,
        mode: str = 'a',
        data_dir: str = DEFAULT_DATA_DIRECTORY,
    ) -> Self:
        pass

    # ruff: disable[PLR2004]
    @classmethod
    def load(
        cls, *args, mode: str = 'a', data_dir: str = DEFAULT_DATA_DIRECTORY
    ) -> Self:
        """Load a data file."""
        if len(args) == 1:
            # Just the filename was provided
            assert isinstance(args[0], str)
            if not Path(args[0]).exists():
                raise FileNotFoundError(f'File {args[0]} does not exist.')
            return cls(args[0], mode=mode)
        if len(args) == 2:
            if isinstance(args[1], (int, np.integer)):
                # Date / setnum provided
                date, setnum = args
                filename = cls.get_template(date, setnum, data_dir=data_dir)
                if not Path(filename).exists():
                    raise FileNotFoundError(
                        f'Could not find processed data for {date}_set{setnum}.'
                    )
                return cls(filename, mode=mode)
            # filename / mode provided
            return cls(args[0], mode=args[1])
        if len(args) == 3 and isinstance(args[1], (int, np.integer)):
            # date, setnum, mode provided
            date, setnum, mode = args
            filename = cls.get_template(date, setnum, data_dir=data_dir)
            if not Path(filename).exists():
                raise FileNotFoundError(
                    f'Could not find processed data for {date}_set{setnum}.'
                )
            return cls(filename, mode=mode)
        if len(args) == 4 and isinstance(args[1], (int, np.integer)):
            # date, setnum, mode, data_dir provided
            date, setnum, mode, data_dir = args
            filename = cls.get_template(date, setnum, data_dir=data_dir)
            if not Path(filename).exists():
                raise FileNotFoundError(
                    f'Could not find processed data for {date}_set{setnum}.'
                )
            return cls(filename, mode=mode)
        raise TypeError(
            'Expected either load(filename[, mode]) or '
            'load(date, setnum[, mode, data_dir]).'
            f'Got {args}.'
        )

    # ruff: enable[PLR2004]

    @classmethod
    def from_h5py(cls, file: h5py.File) -> DataStorage:
        """Create an object from an existing h5py file object."""
        data = cls(file.filename, open_file=False)
        data.file = file
        data.mode = file.mode
        return data

    @property
    def is_open(self) -> bool:
        """Whether this object currently has its file open."""
        return self.file is not None

    def open(self, mode: str | None = None):
        """Open the file in the specified mode."""
        if mode is None:
            mode = self.mode if self.mode is not None else 'r'
        self.file = h5py.File(self.filename, mode=mode)
        self.mode = mode

    def close(self):
        """Close the file."""
        if self.file is None:
            raise OSError(f'Attempting to close {self.filename} before opening file.')
        self.file.close()
        self.file = None

    def get(self, name: str) -> H5pyObject:
        """Get an object from the file."""
        return self.file[name]

    def __getitem__(self, key):
        """Get an object from the file."""
        return self.get(key)

    def __delitem__(self, key: str):
        """Remove an object from the file."""
        del self.file[key]

    def __getstate__(self):
        """Close the file, if it's open, before pickling.

        The receiver reopens the file only if it was open here. An already closed file
        stays closed.
        """
        was_open = self.is_open
        if was_open:
            self.close()
        state = self.__dict__.copy()
        state['file'] = None
        state['_reopen'] = was_open
        return state

    def __setstate__(self, state):
        """Load the pickled state and reopen the file if it was open when pickled."""
        state = state.copy()
        reopen = state.pop('_reopen')
        self.__dict__.update(state)
        if reopen:
            # The file already exists, so reopening with a creation mode would either
            # erase it ('w') or fail ('w-' and 'x')
            self.open('a' if self.mode in {'w', 'w-', 'x'} else self.mode)

    def has(self, name: str, exact_match: bool = False) -> bool:
        """Whether an key is present in the file."""
        res = self.search(name, exact_match=exact_match)
        return res is not None

    def __contains__(self, key: str) -> bool:
        """Whether an key is present in the file."""
        return self.has(key)

    def search(
        self, name: str, full_name: bool = True, exact_match: bool = False
    ) -> tuple[str, H5pyObject] | None:
        """Search for a key in the file."""
        return search(self.file, name, full_name=full_name, exact_match=exact_match)

    def search_regex(
        self, pattern: str, full_name: bool = True, exact_match: bool = False
    ) -> tuple[tuple[str, H5pyObject]]:
        """Search for a regular expression in the file."""
        return search_regex(
            self.file, pattern, full_name=full_name, exact_match=exact_match
        )

    def search_regex_names(
        self, pattern: str, full_name: bool = True, exact_match: bool = False
    ) -> tuple[str]:
        """Search the file and return the name of every match."""
        res = search_regex(
            self.file, pattern, full_name=full_name, exact_match=exact_match
        )
        return tuple(name for name, _ in res)

    def list_datasets(self, full_names: bool = False) -> list[tuple[str, h5py.Dataset]]:
        """Return a list of all datasets in the file."""
        return list_datasets(self.file, full_names=full_names)

    def list_dataset_names(self, full_names: bool = False) -> list[str]:
        """Return a list of all dataset names in the file."""
        return [name for (name, _) in self.list_datasets(full_names=full_names)]

    def create_group(
        self,
        name: str,
        track_order: bool | None = None,
        track_times: bool | None = None,
    ) -> h5py.Group:
        """Create a group in the file."""
        return self.file.create_group(
            name, track_order=track_order, track_times=track_times
        )

    def create_dataset(
        self,
        name: str,
        shape: tuple | None = None,
        dtype: npt.DTypeLike | None = None,
        data: npt.ArrayLike | None = None,
        chunks: tuple | bool | None = True,
        **kwargs,
    ) -> h5py.Dataset:
        """Create a new dataset in the file.

        Auto chunking enabled by default.
        """
        return self.file.create_dataset(
            name,
            shape=shape,
            dtype=dtype,
            data=data,
            chunks=chunks,
            **kwargs,
        )

    @property
    def attrs(self) -> h5py.AttributeManager:
        """The file's attributes."""
        return self.file.attrs

    @property
    def date(self) -> str:
        """The date of data collection."""
        date = self.attrs['date']
        if isinstance(date, bytes):
            return str(self.attrs['date'], encoding='utf-8')
        return str(date)

    @date.setter
    def date(self, date: str):
        self.attrs['date'] = date

    @property
    def setnum(self) -> int:
        """The set number."""
        return self.attrs['setnum']

    @setnum.setter
    def setnum(self, setnum: int):
        self.attrs['setnum'] = setnum

    @staticmethod
    def get_template(
        date: str, setnum: int, data_dir: str = DEFAULT_DATA_DIRECTORY
    ) -> str:
        """Get the filename template for this file."""
        raise NotImplementedError('Must be implemented by subclass')

    @property
    def tod_template(self) -> str:
        """The TOD filename for this data's date and setnum."""
        return get_tod_template(self.date, self.setnum, data_dir=self.data_dir)

    @property
    def azel_template(self) -> str:
        """The AZEL filename for this data's date and setnum."""
        return get_azel_template(self.date, self.setnum, data_dir=self.data_dir)

    @property
    def optcam_template(self) -> str:
        """The optcam filename for this data's date and setnum."""
        return get_optcam_template(self.date, self.setnum, data_dir=self.data_dir)

    @property
    def consolidated_file_template(self) -> str:
        """The consolidated data filename for this data's date and setnum."""
        return get_consolidated_file_template(
            self.date, self.setnum, data_dir=self.data_dir
        )

    @property
    def processed_file_template(self) -> str:
        """The processed data filename for this data's date and setnum."""
        return get_processed_file_template(
            self.date, self.setnum, data_dir=self.data_dir
        )

    @property
    def file_stub(self) -> str:
        """The file stub (i.e. [date]_set[setnum])."""
        return get_file_stub(self.date, self.setnum)

    @property
    def folder(self) -> Path:
        """The folder this data is stored in."""
        return Path(self.filename).parent

    @property
    def data_dir(self) -> Path:
        """The grandparent folder where this data is stored.

        This is the folder where subfolders for collections dates are created.
        Typically, this is "/data", and the subfolders would have the name
        "/data/[date]".
        """
        return Path(self.filename).parent.parent

    def __enter__(self):
        """Load the data file."""
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """Clean up  the data file."""
        self.close()

    #
    # Useful Getter Methods
    #
    def get_history_step(self, step: int) -> h5py.Group:
        """Get the desired step from the processing history."""
        res = search(self['processing_history'], f'{get_step_group_name(step, '')}')
        if res is not None:
            return res[1]
        raise IndexError(
            f'ProcessedData {self.file_stub} has no processing step with index {step}'
        )

    def get_version(self) -> Version:
        """Return the rfsocinterface version that this data was processed in."""
        step0 = self.get_history_step(0)
        version_string = step0.attrs['rfsocinterface_version']
        return Version(version_string)

    def find_most_recent_history_step(self, pattern: str) -> tuple[str, h5py.Group]:
        """Get the most recent processing step matching the search pattern."""
        res = search_regex(
            self['processing_history'],
            pattern,
        )
        if len(res) > 0:
            return res[-1]
        raise KeyError(
            f'ProcessedData {self.file_stub} has no processing steps matching the '
            f'search pattern: {pattern}'
        )

    def list_history(self) -> list[dict]:
        """Return a list of each processing step."""
        if not self.has('processing_history'):
            return []
        hist = self['processing_history']
        return list(hist.keys())

    def print_history(self, verbose: bool = False):
        """Print the processing history for this file."""
        if not self.has('processing_history'):
            print('No history')  # noqa: T201
            return

        hist = self.file['processing_history']

        for k in sorted(hist.keys()):
            step = hist[k]
            name = step.attrs.get('name', '?')
            if verbose:
                print(f'[{k}]:\n{json.dumps(dict(step.attrs), indent=4)}')  # noqa: T201
            else:
                params = json.loads(step.attrs.get('params', '{}'))

                param_str = ', '.join(f'{k}={v}' for k, v in params.items())
                print(f'[{k}] {name}({param_str})')  # noqa: T201

    def channels(self) -> Iterator[h5py.Group]:
        """Return an iterator over each channel group."""
        yield from self['channels'].values()

    def get_channel_group(self, i_chan: int) -> h5py.Group:
        """Return the specified channel group."""
        return self[f'channels/channel_{i_chan:03d}']

    def get_channel_group_from_tile_name(self, tile_name: str) -> h5py.Group:
        """Return the specified channel group by tile name."""
        tile_names = []
        for channel_group in self['channels'].values():
            this_tile_name = channel_group.attrs['tile_name']
            tile_names.append(this_tile_name)
            if this_tile_name == tile_name:
                return channel_group
        msg = (
            f'Unable to find channel with name "{tile_name}". Tile names found: '
            f'{tile_names}'
        )
        raise KeyError(msg)

    def get_from_channel(self, i_chan: int, obj_name: str) -> H5pyObject:
        """Return the object from the specified channel group."""
        return self.get_channel_group(i_chan)[obj_name]

    def get_from_all_channels(self, obj_name: str) -> list[H5pyObject]:
        """Return a list of `obj_name` from each channel group."""
        return [channel_group[obj_name] for channel_group in self['channels'].values()]

    def search_in_channel(
        self, i_chan: int, name: str, full_name: bool = True, exact_match: bool = False
    ) -> tuple[str, H5pyObject] | None:
        """Search for the name in the specified channel group."""
        return search(
            self.get_channel_group(i_chan),
            name,
            full_name=full_name,
            exact_match=exact_match,
        )

    def search_in_all_channels(
        self, name: str, full_name: bool = True, exact_match: bool = False
    ) -> list[tuple[str, H5pyObject]] | None:
        """Search for the name in the each channel group."""
        return [
            search(channel_group, name, full_name=full_name, exact_match=exact_match)
            for channel_group in self['channels'].values()
        ]

    @property
    def tile_names(self) -> tuple[str]:
        """The name for each tile."""
        return tuple(
            self.get_channel_group(i_chan).attrs['tile_name']
            for i_chan in range(self.n_chan)
        )

    def get_tile_name(self, i_chan: int) -> tuple[str]:
        """Get the tile name of the specifeid channel."""
        return self.tile_names[i_chan]

    def get_absolute_tone_index(self, i_chan: int, i_tone_relative: int) -> int:
        """Return the absolute tone index for the tone within the channel."""
        tone_cutoffs = np.cumsum((0, *self.n_tones))
        if (
            i_tone_relative < 0
            or (tone_cutoffs[i_chan + 1] - tone_cutoffs[i_chan]) <= i_tone_relative
        ):
            return -1
        return int(tone_cutoffs[i_chan] + i_tone_relative)

    def get_absolute_tone_indices(self, i_chan: int) -> npt.NDArray[int]:
        """Return the absolute tone indices for all tones within the channel."""
        tone_cutoffs = np.cumsum((0, *self.n_tones))
        return np.arange(tone_cutoffs[i_chan], tone_cutoffs[i_chan + 1], dtype=int)

    def split_to_relative_tone_indices(
        self, indices: npt.NDArray[int]
    ) -> list[list[int]]:
        """Split a list of absolute tone indices into per-channel relative indices."""
        bins = [[] for _ in range(self.n_chan)]
        tone_cutoffs = np.cumsum((0, *self.n_tones))
        bin_indices = np.digitize(indices, tone_cutoffs) - 1
        for i, i_bin in enumerate(bin_indices):
            i_tone_abs = indices[i]
            i_tone_relative = int(i_tone_abs - tone_cutoffs[i_bin])
            bins[i_bin].append(i_tone_relative)
        return bins

    def get_channel_from_tone_index(self, i_tone_absolute: int) -> int:
        """Return the index of channel that contains the tone."""
        tone_cutoffs = np.cumsum((0, *self.n_tones)) - 1
        if i_tone_absolute < 0 or self.total_tones <= i_tone_absolute:
            return -1
        return int(np.where(tone_cutoffs <= i_tone_absolute)[0][-1])

    def get_relative_tone_index(self, i_tone_absolute: int) -> tuple[int, int]:
        """Return the channel and index of the tone within its channel."""
        tone_cutoffs = np.cumsum((0, *self.n_tones))
        if i_tone_absolute < 0 or i_tone_absolute >= tone_cutoffs[-1]:
            return -1, -1
        diff = np.astype((i_tone_absolute - tone_cutoffs), int)
        i_tone_relative = np.min(diff[diff >= 0]).item()
        return np.where(diff == i_tone_relative)[0].item(), i_tone_relative

    def get_n_tones(self, i_chan: int) -> int:
        """Return n_tones for the specified channel."""
        return self.get_channel_group(i_chan).attrs['n_tones']

    def get_n_samples(self, i_chan: int) -> int:
        """The number of samples collected for the specified channel."""
        return self.get_channel_group(i_chan).attrs['n_samples']

    def get_fs(self, i_chan: int) -> float:
        """The sampling rate for the specified channel."""
        return self.get_channel_group(i_chan).attrs['fs']

    def get_chanmask(self, i_chan: int) -> npt.NDArray:
        """Return the chanmask for the specified channel."""
        return self.get_from_channel(i_chan, 'tones')['chanmask']

    def get_onres_ind(self, i_chan: int) -> npt.NDArray:
        """Return on-resonance indices for the specified channel."""
        return np.argwhere(
            self.get_chanmask(i_chan) == ChanmaskValue.ON_RESONANCE
        ).flatten()

    def get_offres_ind(self, i_chan: int) -> npt.NDArray:
        """Return off-resonance indices for the specified channel."""
        return np.argwhere(
            self.get_chanmask(i_chan) == ChanmaskValue.OFF_RESONANCE
        ).flatten()

    def get_bad_ind(self, i_chan: int) -> npt.NDArray:
        """Return bad resonance indices for the specified channel."""
        return np.argwhere(self.get_chanmask(i_chan) < 0).flatten()

    def get_collided_ind(self, i_chan: int) -> npt.NDArray:
        """Return collided resonance indices for the specified channel."""
        return np.argwhere(
            self.get_chanmask(i_chan) == ChanmaskValue.COLLIDED
        ).flatten()

    def get_double_ind(self, i_chan: int) -> npt.NDArray:
        """Return double resonance indices for the specified channel."""
        return np.argwhere(
            self.get_chanmask(i_chan) == ChanmaskValue.DOUBLE_RESONANCE
        ).flatten()

    def get_low_response_ind(self, i_chan: int) -> npt.NDArray:
        """Return collided resonance indices for the specified channel."""
        return np.argwhere(
            self.get_chanmask(i_chan) == ChanmaskValue.LOW_RESPONSE
        ).flatten()

    def get_misc_bad_ind(self, i_chan: int) -> npt.NDArray:
        """Return miscellaneous bad resonance indices for the specified channel."""
        return np.argwhere(
            self.get_chanmask(i_chan) == ChanmaskValue.MISC_BAD
        ).flatten()

    #
    # Useful properties
    #
    @property
    def n_chan(self) -> int:
        """The nmuber of channels."""
        return self['channels'].attrs['n_channels']

    @property
    def n_samples(self) -> tuple[int, ...]:
        """The nmuber of samples collected for each channel."""
        return self['global_data'].attrs['n_samples']

    @property
    def n_tones(self) -> tuple[int, ...]:
        """The nmuber of tones for each channel."""
        return self['global_data'].attrs['n_tones']

    @property
    def total_tones(self) -> int:
        """The total nmuber of tones."""
        return self['global_data'].attrs['total_tones']

    @property
    def fs(self) -> tuple[float, ...]:
        """Sampling rate for each channel."""
        return tuple(self.get_fs(i_chan) for i_chan in range(self.n_chan))

    @property
    def virtual_datasets(self) -> h5py.Group:
        """The virtual dataset group in the file."""
        return self['vdsets']

    # Global data
    @property
    def optical_image(self) -> h5py.Dataset:
        """The optical image."""
        return self['global_data/optical_image']

    @property
    def optical_visibility(self) -> h5py.Dataset:
        """The optical visibility at the time of data capture."""
        return self['global_data/optical_visibility']

    #
    # Time-ordered data
    #
    def get_timestamp(self, i_chan: int) -> h5py.Dataset:
        """Return the data timestamps for the specified channel."""
        return self.get_from_channel(i_chan, 'time_ordered_data/timestamp')

    def get_telescope_params(self) -> dict | None:
        """Return the parameters used for the telescope dither, if available."""
        params_str = self['global_data'].attrs.get('telescope_params', None)
        if params_str is not None:
            return json.loads(params_str)
        return None

    def get_initial_telescope_position(self) -> tuple[float, float] | None:
        """Return the initial azimuth / zenith angle of the telescope.

        Returns `None` if the position was not saved, unless the telescope was parked
        for the whole observation.
        """
        pos = self['global_data'].attrs.get('initial_telescope_pos', None)
        if pos is None:
            # Backwards compatible check
            pos = get_initial_position_from_params(self.get_telescope_params() or {})
            if pos is not None:
                if self.file.mode != 'r':
                    # Store the position for easy access later
                    self['global_data'].attrs['initial_telescope_pos'] = pos
                return pos
            try:
                return get_parked_position(
                    self.get_telescope_az(0)[:], self.get_telescope_za(0)[:]
                )
            except KeyError:
                return None
        return pos

    def get_telescope_az(self, i_chan: int) -> h5py.Dataset:
        """Return the telescope azimuth positions for the channel's timstamps."""
        return self.get_from_channel(i_chan, 'time_ordered_data/telescope_az')

    def get_telescope_za(self, i_chan: int) -> h5py.Dataset:
        """Return the telescope zenith angle positions for the channel's timstamps."""
        return self.get_from_channel(i_chan, 'time_ordered_data/telescope_za')

    def get_map_signal_mask(self, i_chan: int) -> h5py.Dataset:
        """Return the telescope signal mask for the channel's timstamps."""
        try:
            return self.get_from_channel(i_chan, 'time_ordered_data/map_signal_mask')
        except KeyError:
            # Backwards compatible fix.
            # If mask doesn't exist yet, make it all True
            tod_group = self.get_from_channel(i_chan, 'time_ordered_data')
            try:
                tel_az = self.get_telescope_az(i_chan)
                tel_za = self.get_telescope_za(i_chan)
            except KeyError:
                return None
            nan_idx = np.argwhere(np.isnan(tel_az) | np.isnan(tel_za)).flatten()

            map_signal_mask = tod_group.create_dataset(
                'map_signal_mask',
                shape=tel_az.shape,
                chunks=tel_az.chunks,
                dtype=bool,
                compression='lzf',
                shuffle=True,
            )
            map_signal_mask[:] = True
            map_signal_mask[nan_idx] = False
            return map_signal_mask

    def get_data_IQ(self, i_chan: int) -> h5py.Dataset:
        """Return the data for the specified channel in ADC units."""
        return self.get_from_channel(i_chan, 'time_ordered_data/data_IQ')

    def get_interpolated_samples(self, i_chan: int) -> h5py.Dataset:
        """Return which sample indices correspond to interpolated IQ data."""
        return self.get_from_channel(i_chan, 'time_ordered_data/interpolated_samples')

    def get_n_missed_packets(self, i_chan: int) -> int | None:
        """Return how many packets were dropped while recording the channel.

        Returns:
            (int | None): The number of dropped packets, or None if the file was
                created before this was saved.
        """
        n_missed = self.get_channel_group(i_chan).attrs.get('n_missed_packets')
        return None if n_missed is None else int(n_missed)

    def get_telescope_alignment(self, i_chan: int) -> dict | None:
        """Return the statistics of the telescope alignment for the channel.

        See :func:`store_telescope_alignment` and :func:`summarize_alignment`. Times
        are in seconds, and offsets are ``data_time - tel_time``.

        Returns:
            (dict | None): The summary, with the ``code_version`` and ``created`` time
                of the statistics, any ``note``, and, if the PPS was used, ``pulses``
                (a dict of the per-pulse arrays, keyed by name without the ``pulse_``
                prefix) and ``clock_model`` (a dict of ``knots`` and ``values``). None
                if the file was created before these statistics were saved.
        """
        channel_group = self.get_channel_group(i_chan)
        if TELESCOPE_ALIGNMENT_GROUP not in channel_group:
            return None
        group = channel_group[TELESCOPE_ALIGNMENT_GROUP]
        result = json.loads(group.attrs['summary'])
        for key in ('code_version', 'created', 'note'):
            if key in group.attrs:
                result[key] = group.attrs[key]
        if 'pulse_time' in group:
            result['pulses'] = {
                'time': group['pulse_time'][:],
                'axis': group['pulse_axis'][:].astype(str),
                'offset': group['pulse_offset'][:],
                'residual': group['pulse_residual'][:],
                'used': group['pulse_used'][:],
            }
            result['clock_model'] = {
                'knots': group['clock_knots'][:],
                'values': group['clock_values'][:],
            }
        return result

    def get_detector_az(self, i_chan: int) -> h5py.Dataset:
        """Return the azimuthal angle of each detector at each timestamp."""
        return self.get_from_channel(i_chan, 'time_ordered_data/detector_az')

    def get_detector_za(self, i_chan: int) -> h5py.Dataset:
        """Return the zenith angle of each detector at each timestamp."""
        return self.get_from_channel(i_chan, 'time_ordered_data/detector_za')

    #
    # Tone/detector properties
    #
    @property
    def tones_table(self) -> h5py.Dataset:
        """The table containing tone-specific values.

        Contains the keys:
            baseband_freq: The frequency of the tone relative to the baseband.
            power: The relative power of this tone.
            delta_x: The x position relative to the center of the focal plane.
            delta_y: The y position relative to the center of the focal plane.
            beam_amplitude: The beam amplitude for this resonator.
            polarization: The polarization for this resonator.
            dfoverf_per_mK: The change in df/f per mK for this tone.
            chanmask: Mask value indicating if this tone is on-resonance (1),
                off-resonance (0), or flagged as bad (-1).
        """
        return self['vdsets/tones']

    def _set_table_field(
        self, table_name: str, field_name: str, new_values: npt.NDArray
    ):
        """Utility function for setting table fields.

        Setting values through virtual datasets doesn't work for tables, so this is the
        work around.
        """
        i_tone = 0
        for i_chan in range(self.n_chan):
            channel_group = self.get_channel_group(i_chan)
            n_tones = channel_group.attrs['n_tones']
            channel_group[table_name][field_name] = new_values[
                i_tone : i_tone + n_tones
            ]
            i_tone += n_tones

    @property
    def tone_counts(self) -> npt.NDArray:
        """The number of tones for each channel."""
        counts = [self.get_n_tones(i_chan) for i_chan in range(self.n_chan)]
        return np.array(counts)

    def get_channel_index_from_tone_index(self, tone_index: int) -> int:
        """Get which channel `tone_index` is a part of."""
        cumulative_counts = np.cumsum(self.tone_counts)
        return np.searchsorted(cumulative_counts, tone_index, side='right')

    @property
    def baseband_freqs(self) -> npt.NDArray:
        """The frequencies relative to baseband."""
        return self.tones_table['baseband_freq']

    def get_baseband_freqs(self, i_chan: int) -> npt.NDArray:
        """Return the baseband frequencies for the specifeid channel."""
        return self.baseband_freqs[self.get_absolute_tone_indices(i_chan)]

    def set_baseband_freqs(self, new_freqs: npt.NDArray):
        """Set the frequencies relative to baseband."""
        self._set_table_field('tones', 'baseband_freq', new_freqs)

    def get_f_center(self, i_chan: int) -> float:
        """Return the LO frequency for the specified channel."""
        return self.get_channel_group(i_chan).attrs['f_center']

    def get_detector_f(self, i_chan: int) -> npt.NDArray:
        """Return the absolute frequency of the tones for the specified channel."""
        channel_group = self.get_channel_group(i_chan)
        tones_table = channel_group['tones']
        return tones_table['baseband_freq'] + channel_group.attrs['f_center']

    def detector_f(self) -> npt.NDArray:
        """The absolute frequency of each tone."""
        f = self.baseband_freqs
        i_tone = 0
        for channel_group in self.channels():
            n_tones = channel_group.attrs['n_tones']
            f[i_tone : i_tone + n_tones] += channel_group.attrs['f_center']
            i_tone += n_tones
        return f

    def get_lo_sweep(self, i_chan: int) -> LoSweepData:
        """Get the LO sweep for the specified channel."""
        sweep_data = self.get_from_channel(i_chan, 'lo_sweep')[:]
        return LoSweepData(
            self.get_baseband_freqs(i_chan),
            self.get_f_center(i_chan),
            sweep_data,
            self.get_chanmask(i_chan),
            self.get_tile_name(i_chan),
        )

    @property
    def tone_powers(self) -> npt.NDArray:
        """The relative power level for each tone."""
        return self.tones_table['power']

    def set_tone_powers(self, new_powers: npt.NDArray):
        """Set the relative power level for each tone."""
        self._set_table_field('tones', 'power', new_powers)

    @property
    def chanmask(self) -> npt.NDArray:
        """Mask indicating on/off resonance tones and bad resonators."""
        return self.tones_table['chanmask']

    def set_chanmask(self, new_chanmask: npt.NDArray):
        """Update the chanmask."""
        self._set_table_field('tones', 'chanmask', new_chanmask)

    @property
    def onres_ind(self) -> npt.NDArray:
        """Indices of on-resonance tones."""
        return (
            np.argwhere(self.chanmask == ChanmaskValue.ON_RESONANCE)
            .flatten()
            .astype(int)
        )

    @property
    def non_offres_ind(self) -> npt.NDArray:
        """Indices of non-off-resonance tones."""
        return (
            np.argwhere(self.chanmask != ChanmaskValue.OFF_RESONANCE)
            .flatten()
            .astype(int)
        )

    @property
    def offres_ind(self) -> npt.NDArray:
        """Indices of off-resonance tones."""
        return (
            np.argwhere(self.chanmask == ChanmaskValue.OFF_RESONANCE)
            .flatten()
            .astype(int)
        )

    @property
    def bad_ind(self) -> npt.NDArray:
        """Indices of bad resonances (i.e. negative chanmask values)."""
        return np.argwhere(self.chanmask < 0).flatten().astype(int)

    @property
    def collided_ind(self) -> npt.NDArray:
        """Indices of collided resonances."""
        return (
            np.argwhere(self.chanmask == ChanmaskValue.COLLIDED).flatten().astype(int)
        )

    @property
    def double_ind(self) -> npt.NDArray:
        """Indices of double resonances."""
        return (
            np.argwhere(self.chanmask == ChanmaskValue.DOUBLE_RESONANCE)
            .flatten()
            .astype(int)
        )

    @property
    def low_response_ind(self) -> npt.NDArray:
        """Indices of resonances with a low response."""
        return (
            np.argwhere(self.chanmask == ChanmaskValue.LOW_RESPONSE)
            .flatten()
            .astype(int)
        )

    @property
    def misc_bad_ind(self) -> npt.NDArray:
        """Indices of bad resonances not marked otherwise."""
        return (
            np.argwhere(self.chanmask == ChanmaskValue.MISC_BAD).flatten().astype(int)
        )

    @property
    def detector_pol(self) -> npt.NDArray:
        """The polarization of each resonator."""
        return self.tones_table['polarization']

    def set_detector_pol(self, new_pols: npt.NDArray):
        """Update detector_pol."""
        self._set_table_field('tones', 'polarization', new_pols)

    @property
    def pol_ind_1(self) -> npt.NDArray:
        """Which tones are polarization 1."""
        return np.argwhere(self.detector_pol == 1).flatten()

    @property
    def pol_ind_2(self) -> npt.NDArray:
        """Which tones are polarization 2."""
        return np.argwhere(self.detector_pol == 2).flatten()  # noqa: PLR2004

    @property
    def detector_beam_ampl(self) -> npt.NDArray:
        """The beam amplitude for each resonator."""
        return self.tones_table['beam_amplitude']

    def set_detector_beam_ampl(self, new_ampls: npt.NDArray):
        """Update the detector_beam_ampl."""
        self._set_table_field('tones', 'beam_amplitude', new_ampls)

    @property
    def detector_delta_x(self) -> npt.NDArray:
        """The x position relative to the center of the focal plane."""
        return self.tones_table['delta_x']

    def set_detector_delta_x(self, new_delta_x: npt.NDArray):
        """Update detector_delta_x."""
        self._set_table_field('tones', 'delta_x', new_delta_x)

    @property
    def detector_delta_y(self) -> npt.NDArray:
        """The y position relative to the center of the focal plane."""
        return self.tones_table['delta_y']

    def set_detector_delta_y(self, new_delta_y: npt.NDArray):
        """Update detector_delta_y."""
        self._set_table_field('tones', 'delta_y', new_delta_y)

    @property
    def dfoverf_per_mK(self) -> npt.NDArray:
        """The change in df/f per mK for each resonator."""
        return self.tones_table['dfoverf_per_mK']

    def set_dfoverf_per_mK(self, new_dfoverf_per_mK: npt.NDArray):
        """Update dfoverf_per_mK."""
        self._set_table_field('tones', 'dfoverf_per_mK', new_dfoverf_per_mK)


class ConsolidatedData(DataStorage):
    """Class representing the data from the various sources consolidated into one file.

    Combines the data from the TOD files, LO sweeps, and params files into one file.
    """

    @typing.override
    @staticmethod
    def get_template(date: str, setnum: int, data_dir=DEFAULT_DATA_DIRECTORY):
        return get_consolidated_file_template(date, setnum, data_dir=data_dir)

    def __str__(self):
        """Return a string representation of the ConsolidatedData file."""
        return (
            f'ConsolidatedData {self.date}_set{self.setnum}'
            if self.file is not None
            else f'ConsolidatedData {self.filename!s}'
        )

    @classmethod
    def from_tod(  # noqa: PLR0912, PLR0915
        cls,
        date: str,
        setnum: int,
        data_dir: PathLike = DEFAULT_DATA_DIRECTORY,
        downsampling_factor: int = 1,
        use_pps: bool = True,
        az_backlash: float = AZ_BACKLASH_DEG,
        za_backlash: float = 0.0,
        context: TaskContext | None = None,
    ) -> ConsolidatedData:
        """Consolidate the data for the specified data set.

        Arguments:
            date (str): The date of the data set.
            setnum (int): The number of the data set.
            data_dir (PathLike, optional): The directory containing the data.
            downsampling_factor (int, optional): The factor to downsample the data by.
            use_pps (bool, optional): Whether to align the telescope positions to the
                data using the PPS signal, if available.
            az_backlash (float, optional): Backlash to remove from the azimuth positions
                in degrees (see :func:`apply_backlash`).
            za_backlash (float, optional): Backlash to remove from the zenith angle
                positions in degrees (see :func:`apply_backlash`).
            context (TaskContext, optional): Context to use for reporting progress, if
                running in the GUI.
        """
        file_stub = f'{date}_set{setnum}'
        name = 'ConsolidatedData'
        step = 0
        if context is not None:
            context.progress(
                0,
                label=f'{name}: Finding files for {file_stub}...',
            )
            context.check_cancelled()
        todtemplate = get_tod_template(date, setnum, data_dir=data_dir)
        tele_template = Path(get_azel_template(date, setnum, data_dir=data_dir))
        optcam_template = Path(get_optcam_template(date, setnum, data_dir=data_dir))

        azel_exists = tele_template.exists()
        optcam_exists = optcam_template.exists()
        if not optcam_exists:
            # Try old file naming format
            optcam_template = Path(
                get_optcam_template(date, setnum, old=True, data_dir=data_dir)
            )
            optcam_exists = optcam_template.exists()

        if azel_exists:
            azel_file = h5py.File(tele_template, 'r')

        if optcam_exists:
            optcam_file = h5py.File(optcam_template, 'r')

        # Find TOD files
        todlist = sorted(glob.glob(todtemplate))
        nchan = len(todlist)
        if nchan == 0:
            raise FileNotFoundError(f'No TOD files found for {date} set {setnum}')

        n_steps = (
            FROM_TOD_BASE_STEPS
            + int(azel_exists)
            + int(optcam_exists)
            + FROM_TOD_STEPS_PER_CHANNEL * nchan
            + FROM_TOD_TELESCOPE_STEPS * nchan * int(azel_exists)
        )
        if azel_exists:
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=f'{name}: Loading telescope data...',
                )
                context.check_cancelled()
            # pdb.set_trace()
            az_tel = azel_file['az_tel']
            telescope_params = json.loads(azel_file.attrs.get('params', '{}'))
            try:
                za_tel = azel_file['za_tel']
            except KeyError:
                za_tel = azel_file['el_tel']
            timestamp_tel = azel_file['timestamp_tel']
            if 'az_pps' in azel_file:
                az_pps_tel = azel_file['az_pps']
                za_pps_tel = azel_file['za_pps']
            else:
                az_pps_tel = za_pps_tel = None
            if 'map_signal_mask' in azel_file:
                raw_map_signal_mask = azel_file['map_signal_mask']
            else:
                # For backwards compatibility, the entire dataset is marked as signal
                raw_map_signal_mask = np.ones(za_tel.size, dtype=bool)
            # vis = azel_tfile.root.optical_visibility[0]
            vis = np.nan
            if isinstance(vis, bytes):
                vis = np.nan
        else:
            vis = 0.0

        # Initialize consolidated data file
        if context is not None:
            step += 1
            context.progress(
                step,
                minimum=0,
                maximum=n_steps,
                label=f'{name}: Initializing file structure...',
            )
            context.check_cancelled()
        cfile_path = Path(
            get_consolidated_file_template(date, setnum, data_dir=data_dir)
        )
        if not cfile_path.exists():
            cfile_path.parent.mkdir(
                mode=PERMISSIONS_ALL_FULL, parents=True, exist_ok=True
            )
            cfile_path.touch(PERMISSIONS_ALL_FULL)
        cdata = cls(cfile_path, mode='w')
        cdata.date = date
        cdata.setnum = setnum

        # Create processing history
        processing_history = cdata.create_group('processing_history')
        step_0 = processing_history.create_group(get_step_group_name(0, 'consolidated'))
        step_0.attrs['name'] = 'ConsolidatedData'
        step_0.attrs['params'] = json.dumps(
            {
                'downsampling_factor': downsampling_factor,
                'az_backlash': az_backlash,
                'za_backlash': za_backlash,
            }
        )
        step_0.attrs['rfsocinterface_version'] = VERSION
        step_0.attrs['code_version'] = get_git_hash()

        try:
            kidpy_version = version('kidpy3')
        except Exception as e:  # noqa: BLE001
            _logger.warning(f'kidpy3 version could not be accessed: {e}')
            kidpy_version = 'N/A'
        step_0.attrs['kidpy_version'] = kidpy_version

        # Initialize global data group
        global_data_group = cdata.create_group('global_data')

        if azel_exists:
            global_data_group.attrs['telescope_params'] = json.dumps(telescope_params)
            initial_tel_pos = get_initial_position_from_params(telescope_params)
            if initial_tel_pos is None:
                # Older files don't have the initial position, but it is still known if
                # the telescope didn't move (e.g. for videos)
                initial_tel_pos = get_parked_position(az_tel[:], za_tel[:])
            if initial_tel_pos is not None:
                global_data_group.attrs['initial_telescope_pos'] = initial_tel_pos

        # Optical image
        if optcam_exists:
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=f'{name}: Loading optical camera data...',
                )
                context.check_cancelled()
            _logger.info('ConsolidatedData: Copying optical data...')
            # optical_image = optcam_file.root.optical_image
            if 'optical_image' in optcam_file:
                global_data_group.create_dataset(
                    'optical_image', data=optcam_file['optical_image'][:]
                )
            elif 'optical_video' in optcam_file:
                global_data_group.create_dataset(
                    'optical_image', data=optcam_file['optical_video'][..., 0]
                )
                optical_video = optcam_file['optical_video']
                chunk_shape = (*optical_video.shape[:-1], 1)
                global_data_group.create_dataset(
                    'optical_video',
                    data=optical_video,
                    compression='lzf',
                    chunks=chunk_shape,
                )
                global_data_group.create_dataset(
                    'optical_video_timestamp', data=optcam_file['timestamp']
                )
            elif 'timestamp' in optcam_file:
                # Only 'timestamp' exists (i.e. video was saved in a seperate file)
                global_data_group.attrs['optical_video_file'] = optcam_file.attrs[
                    'video_file'
                ]
                global_data_group.create_dataset(
                    'optical_video_timestamp', data=optcam_file['timestamp']
                )
                global_data_group.create_dataset('optical_image', data=np.array([]))
            optcam_file.close()
        else:
            global_data_group.create_dataset('optical_image', data=np.array([]))
        global_data_group.create_dataset('optical_visibility', data=vis)
        tone_counts = []
        sample_counts = []

        # Intiialize group for storing data per-channel
        all_channels_group = cdata.create_group('channels')
        all_channels_group.attrs['n_channels'] = nchan

        # Get the data from each channel
        for i_chan, file in enumerate(todlist):
            _logger.info(
                f'ConsolidatedData: Consolidating data for channel {i_chan}...'
            )
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Determining dataset dimensions...'
                    ),
                )
                context.check_cancelled()
            raw_data = RawDataFile(file, 'r')

            # Verify the LO sweep exists
            if raw_data.lo_sweep is None:
                msg = f'File "{file}" does not have an LO sweep. Cannot process data.'
                _logger.error(msg)
                raise KeyError(msg)

            # TODO: Make kidpy store the tile name in the file
            # NOTE: Temporary way to determine tile name from file names
            this_file_stem = Path(file).stem
            tile_name = '_'.join(
                filter(
                    None, this_file_stem[: this_file_stem.index('TOD')].split('_')[1:]
                )
            )
            _logger.debug(
                f'ConsolidatedData: Tile name for channel {i_chan} is "{tile_name}"'
            )

            # Find the relevant dimensions
            n_tones = raw_data.n_tones[0]
            # NOTE: Temporary fix until n_sample is fixed in the raw files
            # n_samples = f.n_sample[0]
            n_samples_raw = raw_data.adc_i.shape[-1]

            # Find missed packets
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Finding missed packets...'
                    ),
                )
                context.check_cancelled()
            _logger.info('ConsolidatedData: Finding missed packets...')
            if raw_data.pkt_idx is not None:
                _logger.debug('ConsolidatedData: Using pkt_idx to find missed packets')
                missed_packets = find_missed_packets_with_indices(raw_data.pkt_idx)
            else:
                _logger.debug(
                    'ConsolidatedData: Finding missed packets from timestamps'
                )
                missed_packets = find_missed_packets(raw_data.timestamp, n_samples_raw)

            n_missed = int(np.sum(missed_packets[:, 1]))
            n_samples = n_samples_raw + n_missed
            n_samples_ds = int(np.ceil(n_samples / downsampling_factor))
            _logger.info(
                f'ConsolidatedData: Raw samples = {n_samples_raw}, '
                f'missed samples = {n_missed}, total samples = {n_samples}'
            )

            tone_counts.append(n_tones)
            sample_counts.append(n_samples_ds)

            # Create the HDF5 group for this channel
            _logger.info('ConsolidatedData: Initializing HDF5 group in file...')
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Initializing HDF5 group in file...'
                    ),
                )
                context.check_cancelled()
            this_channel_group = all_channels_group.create_group(
                get_channel_group_name(i_chan)
            )
            this_channel_group.attrs['tile_name'] = tile_name
            this_channel_group.attrs['f_center'] = raw_data.lo_freq[0]
            this_channel_group.attrs['detector_dx_dy_elevation_angle'] = (
                raw_data.detector_dx_dy_elevation_angle[:]
            )
            this_channel_group.attrs['attenuator_settings'] = (
                raw_data.attenuator_settings[:]
            )
            this_channel_group.attrs['n_tones'] = n_tones
            this_channel_group.attrs['n_samples'] = n_samples_ds
            this_channel_group.attrs['n_missed_packets'] = n_missed

            # Store the tone parameters
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Storing tone parameters...'
                    ),
                )
                context.check_cancelled()
            tones_table = this_channel_group.create_dataset(
                'tones', shape=(n_tones,), dtype=TONES_TABLE_DTYPE
            )

            tones_table['baseband_freq'] = raw_data.baseband_freqs[:]
            tones_table['power'] = raw_data.tone_powers[:]
            # if i_chan == 0:
            #     params = h5py.File(
            #         '/data/params/params_tile_Device_aSi1_Channel2_telescope_275mK_'
            #         '20260804.h5',
            #         'r',
            #     )
            # else:
            #     params = h5py.File(
            #         '/data/params/params_tile_Device_aSi2_Channel3_telescope_275mK_'
            #         '20260804.h5',
            #         'r',
            #     )
            # tones_table['delta_x'] = params['detector_delta_x'][:]
            # tones_table['delta_y'] = params['detector_delta_y'][:]
            # tones_table['beam_amplitude'] = params['detector_beam_ampl'][:]
            # tones_table['polarization'] = params['detector_pol'][:]
            # chanmask = params['chanmask'][:]
            # params.close()
            tones_table['delta_x'] = raw_data.detector_delta_x[:]
            tones_table['delta_y'] = raw_data.detector_delta_y[:]
            # tones_table['delta_x'] = np.zeros(n_tones)
            # tones_table['delta_y'] = np.zeros(n_tones)
            tones_table['beam_amplitude'] = raw_data.detector_beam_ampl[:]
            tones_table['polarization'] = raw_data.detector_pol[:]
            # tones_table['dfoverf_per_mK'] = raw_data.dfoverf_per_mK[:]
            raw_dfoverf_per_mK = raw_data.dfoverf_per_mK[:]
            if np.all(np.abs(raw_dfoverf_per_mK) == 1):  # For backwards compatibility
                raw_dfoverf_per_mK = (
                    np.ones(n_tones, dtype=np.float64) * DEFAULT_DFOVERF_PER_MK
                )
            tones_table['dfoverf_per_mK'] = raw_dfoverf_per_mK
            chanmask = raw_data.chanmask[:]
            # Flag tones with no polarization
            no_pol = tones_table['polarization'] < 1
            on_res = chanmask == ChanmaskValue.ON_RESONANCE
            chanmask[no_pol & on_res] = ChanmaskValue.MISC_BAD
            tones_table['chanmask'] = chanmask

            # Copy LO sweep
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) Copying LO sweep...'
                    ),
                )
                context.check_cancelled()
            this_channel_group.create_dataset('lo_sweep', data=raw_data.lo_sweep[:])

            # Compute the chunk sizes to use
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Initializing time-ordered data...'
                    ),
                )
                context.check_cancelled()
            chunk_shape_1d = compute_chunk_shape((), 8, max_chunk_size=n_samples)
            chunk_shape_1d_ds = compute_chunk_shape((), 8, max_chunk_size=n_samples_ds)
            azel_shape_ds = (n_tones, n_samples_ds) if azel_exists else (n_tones, 1)
            azel_shape_1d_ds = (n_samples_ds,) if azel_exists else (1,)
            chunk_shape_azel_1d_ds = compute_chunk_shape(
                (), 8, max_chunk_size=azel_shape_1d_ds[-1]
            )
            chunk_shape_3d = compute_chunk_shape(
                (2, n_tones), 8, max_chunk_size=n_samples
            )
            chunk_shape_3d_ds = compute_chunk_shape(
                (2, n_tones), 8, max_chunk_size=n_samples_ds
            )
            chunk_shape_azel_ds = compute_chunk_shape(
                (1,), 8, max_chunk_size=azel_shape_ds[-1]
            )

            # Time ordered data
            time_ordered_data_group = this_channel_group.create_group(
                'time_ordered_data'
            )
            timestamp = time_ordered_data_group.create_dataset(
                'timestamp',
                shape=(n_samples_ds,),
                chunks=chunk_shape_1d_ds,
                dtype=np.float64,
            )
            interpolated_samples = time_ordered_data_group.create_dataset(
                'interpolated_samples',
                shape=(0,),
                maxshape=(None,),
                dtype=np.uint32,
            )
            data_IQ = time_ordered_data_group.create_dataset(
                'data_IQ',
                shape=(2, n_tones, n_samples_ds),
                dtype=np.float64,
                # Not compressed, because noisy floats only shrink by 10-20% and it
                # makes every read and write several times slower
                chunks=chunk_shape_3d_ds,
            )
            # Telescope positions
            telescope_az = time_ordered_data_group.create_dataset(
                'telescope_az',
                shape=azel_shape_1d_ds,
                chunks=chunk_shape_azel_1d_ds,
                dtype=np.float64,
                compression='lzf',
                shuffle=True,
            )
            telescope_za = time_ordered_data_group.create_dataset(
                'telescope_za',
                shape=azel_shape_1d_ds,
                chunks=chunk_shape_azel_1d_ds,
                dtype=np.float64,
                compression='lzf',
                shuffle=True,
            )
            map_signal_mask = time_ordered_data_group.create_dataset(
                'map_signal_mask',
                shape=azel_shape_1d_ds,
                chunks=chunk_shape_azel_1d_ds,
                dtype=bool,
                compression='lzf',
                shuffle=True,
            )
            # Detector Positions
            detector_az = time_ordered_data_group.create_dataset(
                'detector_az',
                shape=azel_shape_ds,
                chunks=chunk_shape_azel_ds,
                dtype=np.float64,
                compression='lzf',
                shuffle=True,
            )
            detector_za = time_ordered_data_group.create_dataset(
                'detector_za',
                shape=azel_shape_ds,
                chunks=chunk_shape_azel_ds,
                dtype=np.float64,
                compression='lzf',
                shuffle=True,
            )

            # Create temporary datasets for the pre-downsampled data
            temp_data_file = tempfile.TemporaryFile()  # noqa: SIM115
            temp_data = h5py.File(temp_data_file, mode='w')
            temp_timestamp = temp_data.create_dataset(
                'temp_timestamp',
                shape=(n_samples,),
                chunks=chunk_shape_1d,
                dtype=np.float64,
            )
            temp_interpolated_samples = temp_data.create_dataset(
                'temp_interpolated_samples',
                shape=(0,),
                maxshape=(None,),
                dtype=np.uint32,
            )
            temp_data_IQ = temp_data.create_dataset(
                'temp_data_IQ',
                shape=(2, n_tones, n_samples),
                dtype=np.float64,
                chunks=chunk_shape_3d,
            )
            temp_pps = temp_data.create_dataset(
                'temp_pps',
                shape=(n_samples,),
                dtype=np.uint8,
                chunks=chunk_shape_1d,
            )

            # Get packet indices
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Determinig data packet indices...'
                    ),
                )
                context.check_cancelled()
            _logger.info('ConsolidatedData: Determining packet indices...')
            if raw_data.pkt_idx is not None:
                pkt_idx = raw_data.pkt_idx
            else:
                pkt_idx = np.arange(n_samples)
                for sample, this_n_missed in missed_packets:
                    pkt_idx[sample:] += this_n_missed
            valid_tone_index = np.arange(n_tones, dtype=int) + 0

            # Interpolate timestamp so that it is equally spaced
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Creating timestamp...'
                    ),
                )
                context.check_cancelled()
            _logger.info('ConsolidatedData: Interpolating timestamp...')
            interpolate_timestamp_streaming(
                raw_data.timestamp,
                temp_timestamp,
                pkt_idx,
            )
            _logger.info('ConsolidatedData: Downsampling timestamp...')
            chunked_downsample(
                temp_timestamp,
                timestamp,
                downsampling_factor,
                temp_timestamp.chunks[-1],
                use_filter=False,
            )
            fs = 1 / (timestamp[1] - timestamp[0])
            this_channel_group.attrs['fs'] = fs

            # Interpolate missing IQ data
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Interpolating missing IQ data...'
                    ),
                )
                context.check_cancelled()
            if n_missed > 0:
                _logger.info('ConsolidatedData: Interpolating missing IQ data...')
                interpolate_missing_data(
                    raw_data.adc_i,
                    raw_data.adc_q,
                    temp_timestamp,
                    temp_data_IQ,
                    temp_pps,
                    temp_interpolated_samples,
                    pkt_idx,
                    missed_packets,
                    valid_tone_index,
                )

            # Copy raw PPS and IQ data
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) Copying raw data...'
                    ),
                )
                context.check_cancelled()
            if raw_data.pps is not None:
                _logger.info('ConsolidatedData: Copying pps dataset...')
                for chunk_start, chunk_end, chunk in iterate_chunks(
                    raw_data.pps, chunk_size=4096
                ):
                    sample_indices = pkt_idx[chunk_start:chunk_end] - pkt_idx[0]
                    temp_pps[sample_indices] = chunk

            _logger.info('ConsolidatedData: Copying Raw IQ data...')
            chunk_shape_read_adc = compute_chunk_shape(
                (1024,), 8, max_chunk_size=n_samples
            )
            # I and Q share chunks, so write them together to compress each chunk once
            for chunk_start, chunk_end, chunk_i in iterate_chunks(
                raw_data.adc_i, chunk_size=chunk_shape_read_adc[-1]
            ):
                chunk_q = raw_data.adc_q[:, chunk_start:chunk_end]
                sample_indices = pkt_idx[chunk_start:chunk_end] - pkt_idx[0]
                temp_data_IQ[:, :, sample_indices] = np.stack(
                    (chunk_i[valid_tone_index], chunk_q[valid_tone_index])
                )

            # Detector Positions
            if azel_exists:
                if (
                    use_pps
                    and raw_data.pps is not None
                    and az_pps_tel is not None
                    and za_pps_tel is not None
                ):
                    _logger.info(
                        'ConsolidatedData: Correlating telescope '
                        'pointing information...'
                    )
                    if context is not None:
                        step += 1
                        context.progress(
                            step,
                            minimum=0,
                            maximum=n_steps,
                            label=(
                                f'{name}: (Channel {i_chan + 1} / {nchan}) '
                                'Determining telescope positions...'
                            ),
                        )
                        context.check_cancelled()
                    # Use the primary dither direction's clock mapping for the signal
                    # mask, if available. Otherwise, use azimuth.
                    primary_axis = (
                        'za'
                        if telescope_params.get('primary_dither_direction', '').lower()
                        == 'za'
                        else 'az'
                    )
                    alignment = align_telescope_positions(
                        temp_timestamp[:],
                        temp_pps[:],
                        timestamp_tel[:],
                        az_tel[:],
                        za_tel[:],
                        az_pps_tel[:],
                        za_pps_tel[:],
                        raw_map_signal_mask[:],
                        primary_axis=primary_axis,
                        az_backlash=az_backlash,
                        za_backlash=za_backlash,
                    )
                    if not alignment.aligned:
                        _logger.warning(
                            'ConsolidatedData: Could not align telescope positions '
                            'using the PPS; using the raw telescope timestamps.'
                        )
                    corrected_az_tel = alignment.az
                    corrected_za_tel = alignment.za
                    corrected_signal_mask = alignment.signal_mask
                    store_telescope_alignment(this_channel_group, alignment)
                else:
                    store_telescope_alignment(this_channel_group, None)
                    corrected_az_tel = np.interp(
                        temp_timestamp,
                        timestamp_tel[:],
                        apply_backlash(az_tel[:], az_backlash),
                        left=np.nan,
                        right=np.nan,
                    )
                    corrected_za_tel = np.interp(
                        temp_timestamp,
                        timestamp_tel[:],
                        apply_backlash(za_tel[:], za_backlash),
                        left=np.nan,
                        right=np.nan,
                    )
                    float_signal_mask = raw_map_signal_mask[:].astype(float)
                    interp_float = np.interp(
                        temp_timestamp,
                        timestamp_tel[:],
                        float_signal_mask[:],
                        left=0,
                        right=0,
                    )
                    corrected_signal_mask = interp_float >= 1 / 2
                    corrected_signal_mask[
                        np.isnan(corrected_az_tel) | np.isnan(corrected_za_tel)
                    ] = False
                _logger.info('ConsolidatedData: Downsampling telescope positions...')
                chunked_downsample(
                    corrected_az_tel,
                    telescope_az,
                    downsampling_factor,
                    temp_timestamp.chunks[-1],
                    use_filter=False,
                )
                chunked_downsample(
                    corrected_za_tel,
                    telescope_za,
                    downsampling_factor,
                    temp_timestamp.chunks[-1],
                    use_filter=False,
                )
                chunked_downsample(
                    corrected_signal_mask,
                    map_signal_mask,
                    downsampling_factor,
                    temp_timestamp.chunks[-1],
                    use_filter=False,
                )
                _logger.info('ConsolidatedData: Computing detector positions...')
                if context is not None:
                    step += 1
                    context.progress(
                        step,
                        minimum=0,
                        maximum=n_steps,
                        label=(
                            f'{name}: (Channel {i_chan + 1} / {nchan}) '
                            'Computing detector positions...'
                        ),
                    )
                    context.check_cancelled()
                get_detector_positions_no_interp(
                    telescope_az,
                    telescope_za,
                    detector_az,
                    detector_za,
                    tones_table['delta_x'][:],
                    tones_table['delta_y'][:],
                    this_channel_group.attrs['detector_dx_dy_elevation_angle'],
                )

            # Downsample IQ data
            if context is not None:
                step += 1
                context.progress(
                    step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {nchan}) '
                        'Downsampling IQ data...'
                    ),
                )
                context.check_cancelled()
            _logger.info('ConsolidatedData: Downsampling IQ data...')
            decimate_in_chunks(
                temp_data_IQ,
                data_IQ,
                downsampling_factor,
                chunk_shape=temp_data_IQ.chunks,
            )
            downsampled_interpolated_samples = np.array(
                [
                    sample // downsampling_factor
                    for sample in temp_interpolated_samples
                    if sample % downsampling_factor == 0
                ]
            )
            interpolated_samples.resize(downsampled_interpolated_samples.shape)
            interpolated_samples[:] = downsampled_interpolated_samples

            # Delete temporary datasets
            temp_data.close()
            temp_data_file.close()
            _logger.info(
                f'ConsolidatedData: Finished consolidating data for channel {i_chan}.'
            )

        if context is not None:
            step += 1
            context.progress(
                step,
                minimum=0,
                maximum=n_steps,
                label='Creating virtual datasets...',
            )
            context.check_cancelled()
        total_tones = np.sum(tone_counts)
        global_data_group.attrs['n_samples'] = tuple(sample_counts)
        global_data_group.attrs['n_tones'] = tuple(tone_counts)
        global_data_group.attrs['total_tones'] = total_tones
        # Create virtual datasets
        vdsets = cdata.create_group('vdsets')
        channel_groups = all_channels_group.items()
        tones_table_layout = h5py.VirtualLayout((total_tones,), TONES_TABLE_DTYPE)

        i_tone = 0
        for _, channel_group in channel_groups:
            n_tones = channel_group.attrs['n_tones']
            tones_table_layout[i_tone : i_tone + n_tones] = h5py.VirtualSource(
                channel_group['tones']
            )
            i_tone += n_tones

        vdsets.create_virtual_dataset('tones', tones_table_layout)

        _logger.info(
            f'ConsolidatedData: Finished consolidating data for {date}_set{setnum}.'
        )

        return cdata

    def create_processed_data(
        self,
        mode: str = 'a',
        context: TaskContext | None = None,
    ) -> ProcessedData:
        """Create the processed data from this consolidated data."""
        _logger.info('ConsolidatedData: Creating processed data file...')
        n_steps = (
            PROCESSED_INIT_BASE_STEPS + PROCESSED_INIT_STEPS_PER_CHANNEL * self.n_chan
        )
        if context is not None:
            context.progress(
                0,
                minimum=0,
                maximum=n_steps,
                label=('ConsolidatedData: Initializing processed data file...'),
            )
            context.check_cancelled()
        pfile_path = Path(self.processed_file_template)
        self.close()
        shutil.copy2(self.filename, pfile_path)
        if self.mode == 'w':
            self.mode = 'a'
        self.open(self.mode)

        pd = ProcessedData(pfile_path, mode=mode)
        pd.initialize_processed_data_fields(current_step=0, context=context)
        return pd


class ProcessedData(DataStorage):
    """Storage of downstream processed data."""

    @typing.override
    @staticmethod
    def get_template(date: str, setnum: int, data_dir=DEFAULT_DATA_DIRECTORY):
        return get_processed_file_template(date, setnum, data_dir=data_dir)

    def __str__(self):
        """Return a string representation of the ProcessedData file."""
        return (
            f'ProcessedData {self.date}_set{self.setnum}'
            if self.file is not None
            else f'ProcessedData {self.filename!s}'
        )

    def initialize_processed_data_fields(
        self, current_step: int = 0, context: TaskContext | None = None
    ):
        """Initialize the datasets unique to the ProcessedData File.

        Will create the following datasets for each channel:
            * data_gain_phase (2, n_tones, n_samples): Detector data rotated to
                gain/phase basis.
            * data_freq_diss (2, n_tones, n_samples): Detector data rotated to
                frequency/dissipation basis.
            * data_mK (n_tones, n_samples): Calibrated detector data in mK units.
            * carrier_amplitudes (2, n_tones): The median I/Q values for each tone.
            * calibration_info (n_tones,): Structered datset containing various
                information for creating the calibrated data. Contains:
                * adc_units_to_hz: Conversion factor from ADC units (IQ data) to
                    Hz (frequency/dissipation).
                * IQ_to_gain_phase_angle: Angle in radians to rotate IQ basis to
                    gain/phase.
                * IQ_to_freq_diss_angle: Angle in radians to rotate IQ basis to
                    frequency/dissipation.
                * df_per_mK: Conversion factor to convert Hz to mK.
        Also creates virtual datasets for each dataset, combined across channels.

        Arguments:
            current_step (int, optional): The current step in this task's context. Used
                by `ConsolidatedData.create_processed_data`.
            context (TaskContext, optional): Context to use for reporting progress, if
                running in the GUI.
        """
        n_steps = (
            PROCESSED_INIT_BASE_STEPS + PROCESSED_INIT_STEPS_PER_CHANNEL * self.n_chan
        )
        name = 'ProcessedData'
        _logger.info(
            f'ProcessedData: Initializing processed data fields for {self.file_stub}...'
        )
        for i_chan, channel_group in enumerate(self['channels'].values()):
            _logger.info(
                f'ProcessedData: Creating procesed data for channel {i_chan}...'
            )
            if context is not None:
                current_step += 1
                context.progress(
                    current_step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {self.n_chan}) '
                        f'Initializing calibration datasets...'
                    ),
                )
                context.check_cancelled()
            time_ordered_data_group: h5py.Group = channel_group['time_ordered_data']
            n_tones = channel_group.attrs['n_tones']
            n_samples = channel_group.attrs['n_samples']
            data_IQ = time_ordered_data_group['data_IQ']
            tones_table = channel_group['tones']

            # Initialize caliibration-related datasets
            data_gain_phase = time_ordered_data_group.create_dataset_like(
                'data_gain_phase', data_IQ, compression=None, shuffle=False
            )
            data_freq_diss = time_ordered_data_group.create_dataset_like(
                'data_freq_diss', data_IQ, compression=None, shuffle=False
            )
            mK_chunks = compute_chunk_shape((n_tones,), 8, max_chunk_size=n_samples)
            data_mK = time_ordered_data_group.create_dataset(
                'data_mK',
                (n_tones, n_samples),
                dtype=np.float64,
                chunks=mK_chunks,
            )
            calibration_info = channel_group.create_dataset(
                'calibration_info',
                shape=(n_tones,),
                dtype=CALIBRATION_TABLE_DTYPE,
            )
            carrier_amplitudes = np.nanmedian(data_IQ[:], axis=-1)
            calibration_info['carrier_amplitudes'] = carrier_amplitudes.T

            # Collect calibration information
            if context is not None:
                current_step += 1
                context.progress(
                    current_step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {self.n_chan}) '
                        f'Determining calibration parameters...'
                    ),
                )
                context.check_cancelled()
            _logger.info('ProcessedData: Determining parameters from LO sweep...')
            sweep = LoSweepData(
                tones_table['baseband_freq'],
                # channel_group.attrs['lo_freq'],
                channel_group.attrs['f_center'],
                channel_group['lo_sweep'][:],
                tones_table['chanmask'],
                channel_group.attrs['tile_name'],
            )
            IQ_to_freq_diss_angle, adc_units_to_hz, _ = sweep.freq_direction()

            # # Compute IQ to freq/diss angle based on the source crossing
            # # First mean center IQ data
            # from scipy import signal

            # data_IQ[:] = data_IQ[:] - np.mean(data_IQ, axis=-1, keepdims=True)

            # data_iq = data_IQ[:]
            # filt_sos_lp = signal.butter(
            #     2,
            #     15,
            #     btype='lowpass',
            #     fs=self.get_fs(i_chan),
            #     output='sos',
            #     analog=False,
            # )
            # filt_sos_hp = signal.butter(
            #     2,
            #     0.5,
            #     btype='highpass',
            #     fs=self.get_fs(i_chan),
            #     output='sos',
            #     analog=False,
            # )
            # filt_data_IQ = signal.sosfiltfilt(filt_sos_hp, data_iq)
            # filt_data_IQ = signal.sosfiltfilt(filt_sos_lp, filt_data_IQ)

            # cut_time = 5
            # cut_samples = int(cut_time * self.get_fs(i_chan))
            # cut_data_IQ = filt_data_IQ[..., cut_samples:-cut_samples]
            # cut_data_IQ_normalized = (
            #     cut_data_IQ / carrier_amplitudes[:][..., np.newaxis]
            # )

            # max_i_samples = np.argmax(
            #     np.abs(cut_data_IQ_normalized[0]), axis=-1
            # ).flatten()
            # max_i = cut_data_IQ_normalized[0, range(n_tones), max_i_samples]
            # max_q_samples = np.argmax(
            #     np.abs(cut_data_IQ_normalized[1]), axis=-1
            # ).flatten()
            # max_q = cut_data_IQ_normalized[1, range(n_tones), max_q_samples]
            # source_cut_sample = np.where(
            #     np.abs(max_i) >= np.abs(max_q), max_i_samples, max_q_samples
            # )
            # # Actual sample index of the source crossing
            # source_sample = source_cut_sample + cut_samples
            # source_amplitudes = data_iq[:, range(n_tones), source_sample]
            # IQ_to_freq_diss_angle = -np.atan2(
            #     source_amplitudes[1], source_amplitudes[0]
            # )

            calibration_info['IQ_to_freq_diss_angle'] = IQ_to_freq_diss_angle
            calibration_info['adc_units_to_hz'] = adc_units_to_hz

            _logger.info('ProcessedData: Computing df/f per mK...')
            detector_f = tones_table['baseband_freq'] + channel_group.attrs['f_center']
            df_per_mK = compute_df_per_mK(
                tones_table['polarization'],
                tones_table['beam_amplitude'],
                detector_f,
                tones_table['dfoverf_per_mK'],
            )
            calibration_info['df_per_mK'] = df_per_mK

            # Rotate to Gain / Phase
            if context is not None:
                current_step += 1
                context.progress(
                    current_step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {self.n_chan}) '
                        f'Rotating IQ data to gain / phase basis...'
                    ),
                )
                context.check_cancelled()
            _logger.info('ProcessedData: Rotating to gain/phase basis...')
            IQ_to_gain_phase_angle = np.atan2(
                carrier_amplitudes[0], carrier_amplitudes[1]
            )
            calibration_info['IQ_to_gain_phase_angle'] = IQ_to_gain_phase_angle
            rotate_basis(
                data_IQ,
                data_gain_phase,
                IQ_to_gain_phase_angle,
            )

            # Generate calibrated data
            if context is not None:
                current_step += 1
                context.progress(
                    current_step,
                    minimum=0,
                    maximum=n_steps,
                    label=(
                        f'{name}: (Channel {i_chan + 1} / {self.n_chan}) '
                        f'Computing calibrated data...'
                    ),
                )
                context.check_cancelled()
            # First mean center IQ data
            _logger.info('ProcessedData: Generating calibrated data...')
            subtract_mean(data_IQ)
            generate_calibrated_data(
                data_IQ,
                data_freq_diss,
                data_mK,
                IQ_to_freq_diss_angle,
                adc_units_to_hz,
                df_per_mK,
            )

        # Make virtual datasets for the new stuff
        if context is not None:
            current_step += 1
            context.progress(
                current_step,
                minimum=0,
                maximum=n_steps,
                label='Creating virtual datasets...',
            )
            context.check_cancelled()
        total_tones = self['global_data'].attrs['total_tones']
        calibration_info_layout = h5py.VirtualLayout(
            (total_tones,), CALIBRATION_TABLE_DTYPE
        )

        i_tone = 0
        for channel_group in self['channels'].values():
            n_tones = channel_group.attrs['n_tones']
            calibration_info_layout[i_tone : i_tone + n_tones] = h5py.VirtualSource(
                channel_group['calibration_info']
            )
            i_tone += n_tones

        self['vdsets'].create_virtual_dataset(
            'calibration_info', calibration_info_layout
        )
        _logger.info('ProcessedData: Finished initializing processed data fields.')

    #
    # Time-ordered data
    #
    def get_data_gain_phase(self, i_chan: int) -> h5py.Dataset:
        """Return the data for the specified channel in the gain/phase basis."""
        return self.get_from_channel(i_chan, 'time_ordered_data/data_gain_phase')

    def get_data_freq_diss(self, i_chan: int) -> h5py.Dataset:
        """Return the data for the specified channel in the freq/diss basis."""
        return self.get_from_channel(i_chan, 'time_ordered_data/data_freq_diss')

    def get_data_mK(self, i_chan: int) -> h5py.Dataset:
        """Return the data for the specified channel in milikelvin."""
        return self.get_from_channel(i_chan, 'time_ordered_data/data_mK')

    #
    # Calibration information
    #
    @property
    def calibration_info(self) -> h5py.Dataset:
        """Table containing calibration-relevant information.

        Contains the keys:
            adc_units_to_hz: The conversion factor from ADC units to Hz.
            calibration_info: The median amplitude of the raw I and Q signals. Has shape
                (2, n_tones).
            IQ_to_gain_phase_angle: The rotation angle from ADC units to gain/phase.
            IQ_to_freq_diss_angle: The rotation angle from ADC units to frequency/
                dissipation.
            df_per_mK: The change in frequency per mK.
        """
        return self['vdsets/calibration_info']

    @property
    def adc_units_to_hz(self) -> npt.NDArray:
        """The conversion factor from ADC units to Hz."""
        return self.calibration_info['adc_units_to_hz']

    def get_adc_units_to_hz(self, i_chan: int) -> npt.NDArray:
        """Return the conversion factor from ADC units to Hz."""
        return self.calibration_info['adc_units_to_hz'][
            self.get_absolute_tone_indices(i_chan)
        ]

    def set_adc_units_to_hz(self, new_adc_units_to_hz: npt.NDArray):
        """Update adc_units_to_hz."""
        self._set_table_field(
            'calibration_info', 'adc_units_to_hz', new_adc_units_to_hz
        )

    @property
    def carrier_amplitudes(self) -> npt.NDArray:
        """The median amplitude of the raw I and Q signals."""
        return self.calibration_info['carrier_amplitudes']

    def get_carrier_amplitudes(self, i_chan: int) -> npt.NDArray:
        """The median amplitude of the raw I and Q signals for the channel."""
        return self.get_from_channel(i_chan, 'calibration_info')['carrier_amplitudes']

    def carrier_amplitude_norm(self) -> float:
        """The norm of the carrier amplitudes."""
        amps = self.carrier_amplitudes[:]
        z = amps[:, 0] + amps[:, 1] * 1j
        return np.mean(np.abs(z))

    def get_carrier_amplitude_norm(self, i_chan: int) -> float:
        """The norm of the carrier amplitudes for the channel."""
        amps = self.get_carrier_amplitudes(i_chan)
        z = amps[:, 0] + amps[:, 1] * 1j
        return np.mean(np.abs(z))

    @property
    def IQ_to_gain_phase_angle(self) -> npt.NDArray:
        """The rotation angle from ADC units to gain/phase."""
        return self.calibration_info['IQ_to_gain_phase_angle']

    def get_IQ_to_gain_phase_angle(self, i_chan: int) -> npt.NDArray:
        """Return the rotation angle from ADC units to gain/phase."""
        return self.calibration_info['IQ_to_gain_phase_angle'][
            self.get_absolute_tone_indices(i_chan)
        ]

    def set_IQ_to_gain_phase_angle(self, new_angle: npt.NDArray):
        """Update IQ_to_gain_phase_angle."""
        self._set_table_field('calibration_info', 'IQ_to_gain_phase_angle', new_angle)

    @property
    def IQ_to_freq_diss_angle(self) -> npt.NDArray:
        """The rotation angle from ADC units to frequency/dissipation."""
        return self.calibration_info['IQ_to_freq_diss_angle']

    def get_IQ_to_freq_diss_angle(self, i_chan: int) -> npt.NDArray:
        """Return the rotation angle from ADC units to frequency/dissipation."""
        return self.calibration_info['IQ_to_freq_diss_angle'][
            self.get_absolute_tone_indices(i_chan)
        ]

    def set_IQ_to_freq_diss_angle(self, new_angle: npt.NDArray):
        """Update IQ_to_freq_diss_angle."""
        self._set_table_field('calibration_info', 'IQ_to_freq_diss_angle', new_angle)

    @property
    def df_per_mK(self) -> npt.NDArray:
        """The change in frequency per mK."""
        return self.calibration_info['df_per_mK']

    def get_df_per_mK(self, i_chan: int) -> npt.NDArray:
        """Return the change in frequency per mK."""
        return self.calibration_info['df_per_mK'][
            self.get_absolute_tone_indices(i_chan)
        ]

    def set_df_per_mK(self, new_df_per_mK: npt.NDArray):
        """Update df_per_mK."""
        self._set_table_field('calibration_info', 'df_per_mK', new_df_per_mK)


def decode_tone_indices(
    pdata: ProcessedData,
    selection_indices: npt.NDArray | str,
    i_chan: int | None = None,
) -> npt.NDArray:
    """Helper method for decoding the selected indices for routines.

    Arguments:
        pdata (ProcessedData): ProcessedData object containing the data.
        selection_indices (npt.NDArray | str, optional): Either a string specifying the
            type of tones to select or an array of indices to select. Possible string
            values are:
                - 'onres' or 'on_res' or 'on_resonance': Select on-resonance tones
                - 'offres' or 'off_res' or 'off_resonance': Select off-resonance tones
                - 'all': Select all tones
        i_chan (int, optional): The channel index to select the tones for. If None,
            will use the tone indices for all channels.

    Returns:
        (npt.NDArray): The indices of the tones to select.
    """
    if isinstance(selection_indices, str):
        match selection_indices.lower():
            case 'onres' | 'on_res' | 'on_resonance':
                return (
                    pdata.get_onres_ind(i_chan)
                    if i_chan is not None
                    else pdata.onres_ind
                )
            case 'offres' | 'off_res' | 'off_resonance':
                return (
                    pdata.get_offres_ind(i_chan)
                    if i_chan is not None
                    else pdata.offres_ind
                )
            case 'all':
                return (
                    np.arange(pdata.get_n_tones(i_chan), dtype=int)
                    if i_chan is not None
                    else np.arange(pdata.total_tones, dtype=int)
                )
            case _:
                _logger.warning(
                    f'Unkown index selection string: {selection_indices}; defaulting to'
                    ' all tones'
                )
                return (
                    np.arange(pdata.get_n_tones(i_chan), dtype=int)
                    if i_chan is not None
                    else np.arange(pdata.n_tones, dtype=int)
                )
    else:
        return selection_indices
