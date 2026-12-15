"""Common functions to be used anywhere in the project."""

import functools
import inspect
import io
import json
import logging
import os
import re
import stat
import subprocess
import typing
import warnings
from collections.abc import (
    Callable,
    Collection,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, EnumMeta, IntEnum, StrEnum
from functools import partial
from multiprocessing.connection import Connection
from pathlib import Path
from types import GenericAlias, UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

import docstring_parser
from matplotlib.axes import Axes
from matplotlib.colorbar import Colorbar
from matplotlib.image import AxesImage
from mpl_toolkits.axes_grid1 import make_axes_locatable

try:
    import thread  # type: ignore
except ImportError:
    import _thread as thread

import git
import h5py
import matplotlib as mpl
import matplotlib.pyplot as plt
import numpy as np
import numpy.typing as npt
from git import GitError
from matplotlib.animation import FFMpegWriter
from matplotlib.artist import Artist
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter
from PIL import Image
from scipy import ndimage
from scipy.signal import cheby1, resample_poly, sosfilt, sosfilt_zi, sosfiltfilt
from scipy.spatial import KDTree

DEFAULT_DATA_DIRECTORY = '/data'
DEFAULT_PARAMS_DIRECTORY = DEFAULT_DATA_DIRECTORY + '/params/'


_tele_logger = logging.getLogger('telescopeControl')

IPV4_REGEX = r'^((25[0-5]|(2[0-4]|1\d|[1-9]|)\d)\.?\b){4}$'
MAC_REGEX = r'^([0-9A-Fa-f]{2}[:-]?){5}([0-9A-Fa-f]{2})$'


GLOBAL_SETTINGS_PATH = Path('/etc/rfsocinterface/settings.json')
USER_SETTINGS_PATH = Path('~/.rfsocinterface/settings.json')

# Generic types for type hints
type PathLike = str | Path | bytes | os.PathLike
type FileType = Literal['lo', 'tonelist', 'tod', 'azel', 'attenuator']
type H5pyObject = h5py.Dataset | h5py.Group
type TypeAnnotation = Any
type Empty = type[inspect.Parameter.empty]

NONE_TYPE = type(None)
MAX_INT = np.iinfo(np.int32).max
MIN_INT = np.iinfo(np.int32).min
MAX_FLOAT = np.finfo(np.float64).max
MIN_FLOAT = np.finfo(np.float64).min


GAUSSIAN_SIGMA = (0.5, 0.33)
BUTTER_ORDER = 2


PERMISSIONS_USR_RW = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH
PERMISSIONS_ALL_RW = PERMISSIONS_USR_RW | stat.S_IWGRP | stat.S_IWOTH
PERMISSIONS_ALL_FULL = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH | PERMISSIONS_ALL_RW

DEFAULT_CHUNK_SIZE = 100

AMBER_HEX = '#ffbf00'
ON_RESONANCE_COLOR = 'white'
OFF_RESONANCE_COLOR = 'sandybrown'
COLLIDED_RESONANCE_COLOR = 'plum'
DOUBLE_RESONANCE_COLOR = 'pink'
BAD_RESONANCE_COLOR = 'lightgray'
FLAGGED_RESONANCE_COLOR = 'yellow'
SELECTED_RESONANCE_COLOR = 'dodgerblue'
EDITED_RESONANCE_COLOR = 'limegreen'

MAX_ATTENUATION = 31.75

# Length of the blocks filtered by decimate_in_chunks, as a multiple of their overlap
DECIMATION_BLOCK_OVERLAPS = 8
# Number of rows (e.g. tones) that decimate_in_chunks filters at once
DECIMATION_ROWS = 64

# Approximate amount of time-ordered data to hold in memory at once
TIME_BLOCK_MB = 64


class ChanmaskValue(IntEnum):
    """Values for different chanmask descriptors."""

    ON_RESONANCE = 1
    OFF_RESONANCE = 0
    MISC_BAD = -1
    COLLIDED = -2
    DOUBLE_RESONANCE = -3
    LOW_RESPONSE = -4


class TabName(StrEnum):
    """Possible tab names for the GUI."""

    INITIALIZATION = 'initialization'
    LOSWEEP = 'losweep'
    TELESCOPE = 'telescope'
    DATA = 'data'
    IMAGING = 'imaging'


class MetaEnum(EnumMeta):
    """Enum class that has a contains method."""

    def __contains__(cls, item):
        """Check if item is a valid member of the enum."""
        try:
            cls(item)
        except ValueError:
            return False
        return True


def create_axis_formatter(precision: int) -> Callable[[float, int], str]:
    """Create a MHz axis formatter with the speicifed precision."""

    def formatter(x: float, pos: int) -> str:  # noqa: ARG001
        return f'{x * 1e-6:.{precision}f}'

    return formatter


@FuncFormatter
def mHz_axis_formatter(x: float, pos: int) -> str:  # noqa: ARG001
    """Format the x-axis labels for the resonator plot, converting to MHz.

    Arguments:
        x (float): The x value to format.
        pos (int): The position of the tick.

    Returns:
        str: The formatted string for the x-axis label.
    """
    return f'{x * 1e-6:.1f}'


def mHz_coordinate_formatter(x: float, y: float) -> str:
    """Format the actual coordinates in the axes to MHz, with higher precision."""
    return f'x={x * 1e-6:.5f}, y={y}'


def convert_path[PathLike: (str, Path, bytes, os.PathLike)](
    path: PathLike | None,
) -> Path | None:
    """Ensure that a Path is a Path object."""
    if path is None:
        return path
    if isinstance(path, Path):
        return path
    if isinstance(path, bytes):
        return Path(path.decode())
    if isinstance(path, str | os.PathLike):
        return Path(path)

    # Input was not a PathLike
    raise ValueError(f'Argument must be PathLike or None, got {type(path)}')


def ensure_path[**P, **Q, R](
    *targets: int | str,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Function decorator factory for converting PathLike's to Path's.

    Arguments:
        *targets (int | str): The arguments to convert to Path's before evaluating the
            function. If a target is an integer, it indicates the index of the
            positional argument. If it is a string, it indicates the key in kwargs to
            convert.
    """

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        """Decorator that converts PathLike's into Path's before calling the function.

        Arguments:
            func (Callable[P, R]): A function that may take Path objects as arguments.

        Returns:
            (Callable[Q, R]): A function that can take PathLike arguments and converts
                them to Path objects.
        """

        @functools.wraps(func)
        def wrapper(
            *args: Q.args,
            **kwargs: Q.kwargs,
        ) -> R:
            new_args = [
                convert_path(arg) if i in targets else arg for i, arg in enumerate(args)
            ]
            new_kwargs = {
                k: (convert_path(v) if k in targets else v) for k, v in kwargs.items()
            }
            return func(*new_args, **new_kwargs)

        return wrapper

    return decorator


class MetadataJSONEncoder(json.JSONEncoder):
    """JSON encoder that converts Path objects to strings and iterables to lists."""

    @typing.override
    def default(self, obj):
        if isinstance(obj, Path):
            return str(obj)
        if not isinstance(obj, str | bytes) and isinstance(obj, Iterable | Collection):
            return list(obj)
        return super().default(obj)


def analog_to_digital(a: int, minimum: float, maximum: float, bits: int) -> int:  # noqa: ARG001
    """Convert an analog number to digital.

    Needed because DAQ inputs/outputs have different resolutions.

    Arguments:
        a (int): The analog number
        minimum (float): The minimum possible digital number
        maximum (float): The maximum possible digital number
        bits (int): The number of bits for representing the numbers.

    Returns:
        (int): The digital equivalent number.
    """
    # vals = np.linspace(minimum, maximum, (2**bits) - 1)
    # d = int(np.argmin(np.abs(vals - a)))
    # TODO: This method is only needed for windows? Email Dan
    return a


def digital_to_analog(d: int, minimum: float, maximum: float, bits: int) -> int:
    """Convert a digital number to analog.

    Needed because DAQ inputs/outputs have different resolutions.

    Arguments:
        d (int): The digital number
        minimum (float): The minimum possible analog number
        maximum (float): The maximum possible analog number
        bits (int): The number of bits for representing the numbers.

    Returns:
        (int): The analog equivalent number.
    """
    vals = np.linspace(minimum, maximum, (2**bits) - 1)
    return vals[d]


def recursive_update(d: Mapping, u: Mapping):
    """Update a dictionary-like object recursively."""
    for k, v in u.items():
        if isinstance(v, Mapping):
            d[k] = recursive_update(d.get(k, {}), v)
        else:
            d[k] = v
    return d


def get_git_hash() -> str:
    """Get the current GIT hash of the repository."""
    try:
        repo = git.Repo(search_parent_directories=True)
    except GitError:
        return 'unknown'
    else:
        return repo.head.object.hexsha


# From onrkidpy.py
def get_yymmdd():
    """Return today's date string in YYYYMMDD format."""
    return datetime.today().strftime('%Y%m%d')


def get_filename(
    base_dir: Path = Path('/data/'),
    file_type='lo',
    tile_name='',
    attenuation=0.0,
    date: str | None = None,
    setnum: int | None = None,
    hour: str | None = None,
    mkdir: bool = False,
):
    """Get a file name with the appropriate formatting."""
    # see if we already have the parent folder for today's date
    if date is None:
        date = get_yymmdd()
    date_folder = base_dir / date
    if mkdir:
        date_folder.mkdir(mode=PERMISSIONS_ALL_FULL, exist_ok=True)

    # provide the name of the file
    match file_type.lower():
        case 'lo' | 'tonelist' | 'power':
            if hour is None:
                hour = get_current_lo_sweep_hour_string()
            match file_type.lower():
                case 'lo':
                    strings = [date, tile_name, 'LO_Sweep', hour]
                case 'tonelist':
                    strings = [date, tile_name, 'tone_list', hour]
                case 'power':
                    strings = [date, tile_name, 'Power_Sweep', hour]
        case 'tod' | 'azel' | 'optcam' | 'optcam_video':
            if setnum is None:
                this_dir_files = list(date_folder.glob('*TOD_set*'))
                if not this_dir_files:
                    setnum = 1001
                else:
                    this_dir_files.sort()
                    offset = 1 if file_type == 'tod' else 0
                    setnums = [f.name[-7:-3] for f in this_dir_files]
                    setnums.sort()
                    setnum = int(setnums[-1]) + offset
            if file_type.lower() == 'optcam' or file_type.lower() == 'optcam_video':
                strings = [date, file_type.lower(), f'set{setnum}']
            else:
                strings = [date, tile_name, file_type.upper(), f'set{setnum}']
        case 'attenuator':
            strings = [date, tile_name, f'attenuator{attenuation:02d}']
        case _:
            raise ValueError(
                f'Invalid file type: "{file_type.lower()}"; must be one of {FileType}'
            )
    return date_folder / '_'.join(filter(None, strings))


def get_current_lo_sweep_hour_string() -> str:
    """Return the current time in the LO sweep filename format.

    The format is `hourHHpMMSS`
    """
    hour = (
        float(datetime.now().strftime('%H'))
        + float(datetime.now().strftime('%M')) / 60.0
        + float(datetime.now().strftime('%S')) / 3600.0
    )
    return f'hour{hour:07.4f}'.replace('.', 'p')


@ensure_path('data_dir')
def get_sweep_filename(
    data_dir: Path = Path(DEFAULT_DATA_DIRECTORY),
    sweep_type: Literal['lo', 'power', 'temperature', 'blind'] = 'lo',
    tile_name='',
    suffix: str = '',
    date: str | None = None,
    hour: str | None = None,
    mkdir: bool = False,
):
    """Get a sweep file name with the appropriate formatting."""
    # See if we already have the parent folder for today's date
    if date is None:
        date = get_yymmdd()
    date_folder = data_dir / date
    if mkdir:
        date_folder.mkdir(mode=PERMISSIONS_ALL_FULL, exist_ok=True)

    # provide the name of the file
    if hour is None:
        hour = get_current_lo_sweep_hour_string()
    match sweep_type.lower():
        case 'lo':
            sweep_name = 'LO_Sweep'
        case 'power':
            sweep_name = 'Power_Sweep'
        case 'temperature':
            sweep_name = 'Temperature_Sweep'
        case 'blind':
            sweep_name = 'Blind_Sweep'
        case _:
            raise ValueError(
                f'Invalid file type: "{sweep_type.lower()}"; must be one of {FileType}'
            )
    strings = [date, tile_name, sweep_name, hour, suffix]
    return date_folder / '_'.join(filter(None, strings))


def cartesian(*arrays: npt.ArrayLike, out: npt.NDArray | None = None):
    """Generate a Cartesian product of input arrays.

    Code from: https://stackoverflow.com/a/1235363

    Parameters
    ----------
    arrays : list of array-like
        1-D arrays to form the Cartesian product of.
    out : ndarray
        Array to place the Cartesian product in.

    Returns:
    -------
    out : ndarray
        2-D array of shape (M, len(arrays)) containing Cartesian products
        formed of input arrays.

    Examples:
    --------
    >>> cartesian(([1, 2, 3], [4, 5], [6, 7]))
    array([[1, 4, 6],
           [1, 4, 7],
           [1, 5, 6],
           [1, 5, 7],
           [2, 4, 6],
           [2, 4, 7],
           [2, 5, 6],
           [2, 5, 7],
           [3, 4, 6],
           [3, 4, 7],
           [3, 5, 6],
           [3, 5, 7]])

    """
    arrays = [np.asarray(x) for x in arrays]
    dtype = arrays[0].dtype

    n = np.prod([x.size for x in arrays])
    if out is None:
        out = np.zeros([n, len(arrays)], dtype=dtype)

    # m = n / arrays[0].size
    m = int(n / arrays[0].size)
    out[:, 0] = np.repeat(arrays[0], m)
    if arrays[1:]:
        cartesian(*arrays[1:], out=out[0:m, 1:])
        for j in range(1, arrays[0].size):
            # for j in xrange(1, arrays[0].size):
            out[j * m : (j + 1) * m, 1:] = out[0:m, 1:]
    return out


def ordinal(n: int) -> str:
    """Append the english ordinal suffix to an integer.

    From https://stackoverflow.com/a/20007730.
    """
    if 11 <= (n % 100) <= 13:  # noqa: PLR2004
        suffix = 'th'
    else:
        suffix = ['th', 'st', 'nd', 'rd', 'th'][min(n % 10, 4)]
    return str(n) + suffix


def gaussian_filter(x: npt.NDArray, sigma: tuple[float, float]) -> npt.NDArray:
    """Apply a gaussian filter to an array."""
    return ndimage.gaussian_filter(
        x,
        sigma,
        mode='reflect',
        truncate=1.0 / sigma[1],
    )


def wait_for_telescope_command(
    conn: Connection, conn_id: str, command: str, err_msg: str = ''
):
    """Wait to receive a command from the telescope controller process."""
    if not err_msg:
        err_msg = f'Error occured while waiting for command "{command}": '
    while True:
        if not conn.poll(1e-4):
            continue
        response, *data = conn.recv()
        _tele_logger.debug(f'{conn_id} got response: "{response}", data: {data}')
        if response.lower() == f'{command}':
            break
        if response.lower() == 'err':
            raise RuntimeError(f'{err_msg}: {data}')


def list_datasets(
    group: h5py.Group, full_names: bool = False
) -> list[tuple[str, h5py.Dataset]]:
    """Recursively list all datasets in the specified group."""
    datasets = []

    def search_fn(name: str, obj: H5pyObject):
        if isinstance(obj, h5py.Dataset):
            if full_names:
                datasets.append((obj.name, obj))
            else:
                datasets.append((name, obj))

    group.visititems(search_fn)
    return datasets


def search(
    src: h5py.Group, name: str, full_name: bool = True, exact_match: bool = False
) -> tuple[str, H5pyObject] | None:
    """Search recursively through an HDF5 group for the specified name.

    This function will return the first object found whose name matches `name`.
    Returns `None` if no match is found.

    Arguments:
        src (h5py.Group): The group to search within.
        name (str): The target name to search for.
        full_name (bool): Whether to return the full name of the object. Defaults to
            True.
        exact_match (bool): Whether to only accept exact name matches. If False, this
            function will succeed if an object is found whose name contains `name`.
            Defaults to False.


    Returns:
        obj_name (str): The name of the found object.
        obj (h5py.Group | h5py.Dataset): The object matching the search query.

    """
    res = search_regex(src, name, full_name=full_name, exact_match=exact_match)
    if res:
        return res[0]
    return None


def search_regex(
    src: h5py.Group, pattern: str, full_name: bool = True, exact_match: bool = False
) -> tuple[tuple[str, H5pyObject], ...]:
    """Search recursively through an HDF5 group for the specified name.

    This function will return the first object found whose name matches `name`.
    Returns `None` if no match is found.

    Arguments:
        src (h5py.Group): The group to search within.
        pattern (str): The regex pattern to match.
        full_name (bool): Whether to return the full name of the object. Defaults to
            True.
        exact_match (bool): Whether to only accept exact name matches. If False, this
            function will succeed if an object is found whose name contains `name`.
            Defaults to False.

    Returns:
        obj_name (str): The name of the found object.
        obj (h5py.Group | h5py.Dataset): The object matching the search query.
    """
    regex = re.compile(pattern)
    objects = []

    def match_object(name: str, obj: H5pyObject):
        success = regex.match(obj.name) if exact_match else regex.search(obj.name)
        if success:
            if full_name:
                objects.append((obj.name, obj))
            else:
                objects.append((name, obj))

    src.visititems(match_object)
    return tuple(objects)


#
# Chunked array handling utils
#
def compute_chunk_shape(
    data_shape: tuple[int, ...],
    dtype_size: int,
    target_mb: float = 4,
    max_chunk_size: int | None = None,
):
    """Compute the chunk shape to have the target chunk size in MB.

    Arguments:
        data_shape (tuple[int, ...]): The shape of the data excluding the chunked
            dimension.
        dtype_size (int): The size of the dtype in bytes.
        target_mb (float, optional): The target size of the chunk in MB. Defaults to 4.
        max_chunk_size (int, optional): The maximum size a chunk is allowed to be.
            Ignored if set to None. Defaults to None.

    """
    target_bytes = target_mb * 1024 * 1024
    time_chunk = target_bytes // (np.prod(data_shape) * dtype_size)
    if max_chunk_size is not None:
        time_chunk = min(time_chunk, max_chunk_size)

    return (*data_shape, int(time_chunk))


def chunked_downsample(
    dset: h5py.Dataset,
    out_dset: h5py.Dataset,
    q: int,
    chunk_size: int,
    axis: int = -1,
    use_filter: bool = True,
):
    """Downsample a dataset in chunks."""
    overlap = 32 * q
    n = dset.shape[axis]

    out_index = 0

    def downsampled_equiv(x):
        return int((x + q - 1) / q)

    for start in range(0, n, chunk_size):
        if use_filter:
            read_start = max(0, start - overlap)
            read_stop = min(n, start + chunk_size + overlap)

            chunk = axis_slice(dset, start=read_start, stop=read_stop, axis=axis)

            dec = resample_poly(chunk, up=1, down=q, axis=axis)
        else:
            read_start = max(0, start)
            # read_start = int(q * np.ceil(start / q))  # Start reading at multiple of q
            read_stop = min(n, start + chunk_size)
            chunk = axis_slice(dset, start=read_start, stop=read_stop, axis=axis)
            # dec = axis_slice(chunk, step=q, axis=axis)
            dec_start = (
                int(q * np.ceil(start / q)) - start
            )  # Make sure we start on a multiple of q
            dec = axis_slice(chunk, start=dec_start, step=q, axis=axis)

        valid_start = downsampled_equiv(start - read_start)
        valid_stop = valid_start + min(
            downsampled_equiv(min(chunk_size, n - start)),
            out_dset.shape[axis] - out_index,
        )

        valid = axis_slice(dec, start=valid_start, stop=valid_stop, axis=axis)

        write_slice = get_axis_slice(
            out_dset, start=out_index, stop=out_index + valid.shape[axis], axis=axis
        )
        out_dset[write_slice] = valid

        out_index += valid.shape[axis]


def build_interp_map(x: npt.ArrayLike, x_new: npt.ArrayLike):
    """Compute the indices and wieghts to interpolate x_new to x."""
    idx = np.searchsorted(x_new, x) - 1
    idx = np.clip(idx, 0, len(x_new) - 2)

    t0 = x_new[idx]
    t1 = x_new[idx + 1]

    w = (x - t0) / (t1 - t0)

    return idx, w


def apply_interp(y: npt.ArrayLike, idx: int, w: float):
    """Apply the indices and weights to interpolate an array y."""
    return (1 - w) * y[idx] + w * y[idx + 1]


def get_axis_slice(
    a, start=None, stop=None, step=None, axis: int | Iterable[int] = -1
) -> tuple[slice, ...]:
    """Return the slice to use in order to slice along axis 'axis' from 'a'.

    Parameters
    ----------
    a : numpy.ndarray
        The array to be sliced.
    start, stop, step : int or None
        The slice parameters.
    axis : int, optional
        The axis of `a` to be sliced.

    Examples:
    --------
    >>> import numpy as np
    >>> from scipy.signal._arraytools import axis_slice
    >>> a = np.array([[1, 2, 3], [4, 5, 6], [7, 8, 9]])
    >>> axis_slice(a, start=0, stop=1, axis=1)
    array([[1],
           [4],
           [7]])
    >>> axis_slice(a, start=1, axis=0)
    array([[4, 5, 6],
           [7, 8, 9]])

    Notes:
    -----
    The keyword arguments start, stop and step are used by calling
    slice(start, stop, step). This implies axis_slice() does not
    handle its arguments the exactly the same as indexing. To select
    a single index k, for example, use
        axis_slice(a, start=k, stop=k+1)
    In this case, the length of the axis 'axis' in the result will
    be 1; the trivial dimension is not removed. (Use numpy.squeeze()
    to remove trivial axes.)
    """
    a_slice = [slice(None)] * a.ndim
    if isinstance(axis, Iterable):
        if start is None:
            start = [None for _ in range(len(axis))]
        if stop is None:
            stop = [None for _ in range(len(axis))]
        if step is None:
            step = [None for _ in range(len(axis))]
        for ax in axis:
            a_slice[ax] = slice(start[ax], stop[ax], step[ax])
    else:
        a_slice[axis] = slice(start, stop, step)
    return tuple(a_slice)


def axis_slice(
    a, start=None, stop=None, step=None, axis=-1, direct_read: bool = False
) -> npt.NDArray:
    """Take a slice along axis 'axis' from 'a'.

    Parameters
    ----------
    a : numpy.ndarray
        The array to be sliced.
    start, stop, step : int or None
        The slice parameters.
    axis : int, optional
        The axis of `a` to be sliced.

    Examples:
    --------
    >>> import numpy as np
    >>> from scipy.signal._arraytools import axis_slice
    >>> a = np.array([[1, 2, 3], [4, 5, 6], [7, 8, 9]])
    >>> axis_slice(a, start=0, stop=1, axis=1)
    array([[1],
           [4],
           [7]])
    >>> axis_slice(a, start=1, axis=0)
    array([[4, 5, 6],
           [7, 8, 9]])

    Notes:
    -----
    The keyword arguments start, stop and step are used by calling
    slice(start, stop, step). This implies axis_slice() does not
    handle its arguments the exactly the same as indexing. To select
    a single index k, for example, use
        axis_slice(a, start=k, stop=k+1)
    In this case, the length of the axis 'axis' in the result will
    be 1; the trivial dimension is not removed. (Use numpy.squeeze()
    to remove trivial axes.)
    """
    a_slice = get_axis_slice(a, start, stop, step, axis)
    if direct_read:
        buf_shape = list(a.shape)
        start = 0 if start is None else start
        stop = buf_shape[axis] if stop is None else stop
        step = 1 if step is None else step
        buf_shape[axis] = np.ceil((stop - start) / step).astype(int)
        buf = np.empty(buf_shape)
        h5py.Dataset.read_direct(a, buf, source_sel=a_slice)
        return buf
    return a[a_slice]


def axis_index(
    a: npt.NDArray,
    indices: npt.ArrayLike | tuple[npt.ArrayLike, ...],
    axis: int | tuple[int, ...] = -1,
):
    """Index `a` along axis `axis` with `indices`.

    Parameters
    ----------
    a : numpy.ndarray
        The array to be indexed.
    indices : array-like
        The indices to use for indexing.
    axis : int, optional
        The axis of `a` to be indexed.

    Examples:
    --------
    >>> import numpy as np
    >>> from scipy.signal._arraytools import axis_index
    >>> a = np.array([[1, 2, 3], [4, 5, 6], [7, 8, 9]])
    >>> axis_index(a, [0, 2], axis=1)
    array([[1, 3],
           [4, 6],
           [7, 9]])
    >>> axis_index(a, [1, 2], axis=0)
    array([[4, 5, 6],
           [7, 8, 9]])
    """
    if isinstance(axis, tuple) and len(indices) != len(axis):
        raise ValueError(
            'If axis is a tuple, indices must be a tuple of the same length.'
        )
    a_index = [slice(None)] * a.ndim
    if isinstance(axis, tuple):
        for i, ax in enumerate(axis):
            a_index[ax] = indices[i]
    else:
        a_index[axis] = indices
    return a[tuple(a_index)]


def axis_reverse(a, axis=-1):
    """Reverse the 1-D slices of `a` along axis `axis`.

    Returns axis_slice(a, step=-1, axis=axis).
    """
    return axis_slice(a, step=-1, axis=axis)


def _decimation_filter(q: int) -> tuple[npt.NDArray, int]:
    """Design the anti-aliasing filter used to decimate by a factor of ``q``.

    Returns:
        (tuple[npt.NDArray, int]): The filter's second-order sections, normalized to
            unit gain at DC, and the number of samples its impulse response takes to
            settle. Chunks filtered with at least this much overlap join seamlessly.
    """
    sos = cheby1(8, 0.05, 0.8 / q, output='sos')
    # An even-order Chebyshev filter has a gain of -0.05 dB at DC, which would be
    # applied twice by a forward-backward pass.
    sos[0, :3] /= np.prod(sos[:, :3].sum(axis=1) / sos[:, 3:].sum(axis=1))

    impulse = np.zeros(400 * q)
    impulse[0] = 1
    response = np.abs(sosfilt(sos, impulse))
    settled = np.flatnonzero(response > 1e-6 * response.max())[-1] + 1
    return sos, int(settled)


def decimate_in_chunks(dset: h5py.Dataset, out_dset, q: int, axis=-1, chunk_shape=None):
    """Low-pass filter and decimate a dataset in chunks, without any time shift.

    Output sample ``k`` corresponds to input sample ``k * q``, the same samples that
    :func:`chunked_downsample` selects with ``use_filter=False``. Data decimated here
    therefore stays aligned with timestamps and telescope positions decimated there.

    The filter is applied forward and backward so that it has zero phase. A causal
    filter's delay varies with frequency and is generally not a whole number of output
    samples, so it cannot be removed afterwards, and the leftover error would appear
    as a pointing offset proportional to the scan speed.

    The data is filtered in blocks, each extended on both sides by the length that the
    filter takes to settle. That length grows with ``q`` and can be several times longer
    than a chunk, so a block spans enough chunks to keep the repeated filtering small.
    """
    n = dset.shape[axis]

    if chunk_shape is None:
        chunk_shape = dset.chunks
    chunk_size = chunk_shape[axis]
    if q == 1:
        for start in range(0, n, chunk_size):
            stop = min(start + chunk_size, n)
            out_sl = get_axis_slice(out_dset, start=start, stop=stop, axis=axis)
            out_dset[out_sl] = axis_slice(dset, start, stop, axis=axis)
        return

    sos, overlap = _decimation_filter(q)
    n_out = out_dset.shape[axis]

    # Use a whole number of output chunks per block where possible, so that compressed
    # chunks are only written once
    out_chunks = getattr(out_dset, 'chunks', None)
    block_unit = chunk_size if out_chunks is None else out_chunks[axis] * q
    block_size = block_unit * int(
        np.ceil(DECIMATION_BLOCK_OVERLAPS * overlap / block_unit)
    )

    # Samples [buffer_start, buffer_stop) are held in memory. Whole chunks are read
    # so that the overlap with the neighboring blocks doesn't decompress them twice.
    buffer = None
    buffer_start = 0
    buffer_stop = 0
    for start in range(0, n, block_size):
        stop = min(start + block_size, n)
        window_start = max(0, start - overlap)
        window_stop = min(n, stop + overlap)

        new_data = [] if buffer is None else [buffer]
        while buffer_stop < window_stop:
            read_stop = min(buffer_stop + chunk_size, n)
            new_data.append(axis_slice(dset, buffer_stop, read_stop, axis=axis))
            buffer_stop = read_stop
        buffer = np.concatenate(new_data, axis=axis)
        buffer = axis_slice(buffer, start=window_start - buffer_start, axis=axis)
        buffer_start = window_start

        # Output samples whose input sample (a multiple of q) is in this block
        k_start = int(np.ceil(start / q))
        k_stop = min(int(np.ceil(stop / q)), n_out)
        if k_stop <= k_start:
            continue

        first = k_start * q - window_start
        last = first + (k_stop - k_start - 1) * q
        window = axis_slice(buffer, stop=window_stop - window_start, axis=axis)
        # Only matters at the ends of the data; the rest is inside the overlap
        padlen = min(3 * (2 * sos.shape[0] + 1), window.shape[axis] - 1)

        # Filter a few rows at a time, because sosfiltfilt makes several copies
        rows = np.moveaxis(window, axis, -1)
        row_shape = rows.shape[:-1]
        rows = rows.reshape(-1, rows.shape[-1])
        dec = np.empty((rows.shape[0], k_stop - k_start), dtype=out_dset.dtype)
        with warnings.catch_warnings():
            warnings.filterwarnings('ignore', r'^Invalid value encountered in')
            for i in range(0, rows.shape[0], DECIMATION_ROWS):
                filtered = sosfiltfilt(
                    sos, rows[i : i + DECIMATION_ROWS], axis=-1, padlen=padlen
                )
                dec[i : i + DECIMATION_ROWS] = filtered[:, first : last + 1 : q]

        out_sl = get_axis_slice(out_dset, start=k_start, stop=k_stop, axis=axis)
        out_dset[out_sl] = np.moveaxis(dec.reshape(*row_shape, -1), -1, axis)


def iterate_chunks(
    x: npt.NDArray | h5py.Dataset, chunk_size: int | None = None, axis: int = -1
) -> Iterator[tuple[int, int, npt.NDArray]]:
    """Return an iterator over the array in chunks."""
    n = x.shape[axis]
    if chunk_size is None:
        chunk_size = x.chunks[-1] if isinstance(x, h5py.Dataset) else DEFAULT_CHUNK_SIZE

    for chunk_start in range(0, n, chunk_size):
        chunk_end = min(chunk_start + chunk_size, n)
        yield chunk_start, chunk_end, axis_slice(x, chunk_start, chunk_end, axis=axis)


def get_time_block_size(
    x: npt.NDArray | h5py.Dataset, target_mb: float = TIME_BLOCK_MB
) -> int:
    """Return how many samples of time-ordered data to process at once.

    Time is the last axis. The result is a whole number of chunks, so that iterating
    over blocks only reads and writes each chunk once.
    """
    chunks = getattr(x, 'chunks', None)
    chunk_size = 1 if chunks is None else chunks[-1]
    bytes_per_chunk = int(np.prod(x.shape[:-1])) * x.dtype.itemsize * chunk_size
    n_chunks = int(target_mb * 1024 * 1024) // max(bytes_per_chunk, 1)
    return chunk_size * max(n_chunks, 1)


def iterate_time_blocks(
    x: npt.NDArray | h5py.Dataset,
) -> Iterator[tuple[slice, npt.NDArray]]:
    """Iterate over blocks of time-ordered data and their slices of the time axis."""
    for start, stop, block in iterate_chunks(x, chunk_size=get_time_block_size(x)):
        yield slice(start, stop), block


def sosfiltfilt_in_chunks(
    sos: npt.NDArray,
    dset: npt.NDArray | h5py.Dataset,
    out_dset: npt.NDArray | h5py.Dataset | None = None,
):
    """Apply :func:`scipy.signal.sosfiltfilt` along time without loading all the data.

    The state of the filter is carried from one block to the next, so the result is the
    same as filtering all of the data at once.

    Arguments:
        sos (npt.NDArray): The second-order sections of the filter.
        dset (npt.NDArray | h5py.Dataset): The data to filter. Time is the last axis.
        out_dset (npt.NDArray | h5py.Dataset, optional): Where to write the result.
            Defaults to None, which overwrites `dset`.
    """
    if out_dset is None:
        out_dset = dset
    n = dset.shape[-1]

    # The same padding as sosfiltfilt: an odd extension at both ends
    n_taps = 2 * sos.shape[0] + 1
    n_taps -= min((sos[:, 2] == 0).sum(), (sos[:, 5] == 0).sum())
    padlen = int(3 * n_taps)
    if n <= padlen:
        raise ValueError(f'The data must have more than {padlen} samples to filter it.')
    head = dset[..., : padlen + 1]
    tail = dset[..., n - padlen - 1 :]
    head = 2 * head[..., :1] - head[..., :0:-1]
    tail = 2 * tail[..., -1:] - tail[..., -2::-1]

    zi = sosfilt_zi(sos)
    zi = zi.reshape(zi.shape[0], *([1] * (len(dset.shape) - 1)), 2)
    block_size = get_time_block_size(out_dset)

    # Forward
    _, state = sosfilt(sos, head, zi=zi * head[..., :1])
    for start in range(0, n, block_size):
        block = slice(start, min(start + block_size, n))
        out_dset[..., block], state = sosfilt(sos, dset[..., block], zi=state)
    tail, _ = sosfilt(sos, tail, zi=state)

    # Backward
    _, state = sosfilt(sos, tail[..., ::-1], zi=zi * tail[..., -1:])
    for start in reversed(range(0, n, block_size)):
        block = slice(start, min(start + block_size, n))
        filtered, state = sosfilt(sos, out_dset[..., block][..., ::-1], zi=state)
        out_dset[..., block] = filtered[..., ::-1]


def linregress_in_chunks(
    x: npt.ArrayLike | h5py.Dataset,
    y: npt.ArrayLike | h5py.Dataset,
    chunk_size: int | None = None,
) -> tuple[float, float]:
    """Compute linear regression using x and y in chunks.

    Assumes x and y are 1D arrays.
    """
    sum_x = 0.0
    sum_y = 0.0
    sum_x2 = 0.0
    sum_xy = 0.0
    n = 0

    for c0, c1, x_chunk in iterate_chunks(x, chunk_size=chunk_size):
        y_chunk = y[c0:c1]

        sum_x += np.sum(x_chunk)
        sum_y += np.sum(y_chunk)
        sum_x2 += np.sum(x_chunk * x_chunk)
        sum_xy += np.sum(x_chunk * y_chunk)

        n += x_chunk.size

    a = (n * sum_xy - sum_x * sum_y) / (n * sum_x2 - sum_x**2)
    b = (sum_y - a * sum_x) / n
    return a, b


#
# File Templates
#


def get_tod_template(
    date: str,
    setnum: int,
    data_dir: str = DEFAULT_DATA_DIRECTORY,
    chan_name: str | None = None,
) -> str:
    """Get a TOD filename in the proper format."""
    if chan_name is None:
        chan_name = '*'
    return f'{data_dir}/{date}/{date}_{chan_name}_TOD_set{setnum}.h5'


def get_azel_template(
    date: str, setnum: int, data_dir: str = DEFAULT_DATA_DIRECTORY
) -> str:
    """Get an AZEL filename in the proper format."""
    return f'{data_dir}/{date}/{date}_AZEL_set{setnum}.h5'
    # return f'{data_dir}/{date}/{date}_set{setnum}_AZEL.h5'


def get_optcam_template(
    date: str, setnum: int, data_dir: str = DEFAULT_DATA_DIRECTORY, old: bool = False
) -> str:
    """Get an optcam filename in the proper format."""
    if old:
        return f'{data_dir}/{date}/{date}_optcam_set{setnum}.h5'
    return f'{data_dir}/{date}/{date}_set{setnum}_optcam.h5'


def get_processed_file_template(
    date: str, setnum: int, data_dir: str = DEFAULT_DATA_DIRECTORY
) -> str:
    """Get a processed data filename in the proper format."""
    return f'{data_dir}/{date}/{date}_set{setnum}_processed_data.h5'


def get_consolidated_file_template(
    date: str, setnum: int, data_dir: str = DEFAULT_DATA_DIRECTORY
) -> str:
    """Get a consolidated data filename in the proper format."""
    return f'{data_dir}/{date}/{date}_set{setnum}_consolidated_data.h5'


def get_file_stub(date: str, setnum: int) -> str:
    """Get the file stub for filenames (i.e. "[date]_set[setnum]")."""
    return f'{date}_set{setnum}'


def get_params_file_template(
    tile_name: str, params_dir: str = DEFAULT_PARAMS_DIRECTORY
) -> str:
    """Get a parameters filename in the proper format."""
    return f'{params_dir}/params_tile_{tile_name}.h5'


def get_beammap_pdf_template(
    date: str, setnum: int, data_dir: str = DEFAULT_DATA_DIRECTORY
) -> str:
    """Get a beammap PDF filename in the proper format."""
    return str(Path(data_dir) / f'{date}/{date}_set{setnum}_beammap.pdf')


def get_detector_pos_pdf_template(
    date: str, tile_name: str, data_dir: str = DEFAULT_DATA_DIRECTORY
) -> str:
    """Get a detector positions PDF filename in the proper format."""
    return str(Path(data_dir) / f'{date}/{tile_name}_detector_pos.pdf')


#
# Parallelized Plotting
#


def rasterize(fig: Figure):
    """Rasterize a figure to an image."""
    buf = io.BytesIO()
    fig.savefig(buf, format='png', bbox_inches='tight', dpi=200, pad_inches=0)
    buf.seek(0)
    pil_img = deepcopy(Image.open(buf))
    buf.close()

    return pil_img


def _parallel_plot_worker(*args, plot_fn):
    """Perform parallelized plotting work."""
    fig = plt.figure(figsize=(1, 1))

    # Necessary to reduce text corruption artifacts
    mpl.font_manager._get_font.cache_clear()  # noqa: SLF001

    ax = fig.add_subplot(xticks=[], yticks=[])

    plot_fn(fig, ax, *args)
    pil_img = rasterize(fig)
    plt.close()

    return pil_img


def parallel_plot(
    fig: Figure,
    axes: plt.Axes,
    plot_fn: Callable,
    *iterables,
    callback: Callable | None = None,
):
    """Perform plotting code across parallel processes."""
    with ProcessPoolExecutor(max_workers=8) as executor:
        plots = executor.map(
            partial(_parallel_plot_worker, plot_fn=plot_fn),
            *iterables,
        )
        for ax, rastered in zip(np.ravel(axes), plots, strict=False):
            im = ax.imshow(rastered)

            ax.draw_artist(ax.patch)
            ax.draw_artist(im)
            # ax.set_aspect('equal', adjustable='box')
            fig.canvas.update()
            fig.canvas.flush_events()
            if callback is not None:
                callback()

    # fig.subplots_adjust(left=0, right=1, top=1, bottom=0, hspace=0, wspace=0)
    fig.tight_layout()

    return fig


def reset_axes(ax: plt.Axes):
    """Restore a Matplotlib Axes to a clean, default state.

    Useful after imshow(), pcolormesh(), etc. cine they change state that isn't reset
    by ax.cla().
    """
    ax.cla()

    # Reset aspect and layout
    ax.set_aspect('auto', adjustable='box')

    # Autoscaling
    ax.autoscale(enable=True, axis='both', tight=False)
    ax.set_autoscale_on(True)

    # Remove fixed limits (important after imshow)
    ax.set_xlim(auto=True)
    ax.set_ylim(auto=True)

    # Turn off image-style behavior
    for im in ax.images:
        im.remove()

    # Reset scale (in case log/symlog was used)
    ax.set_xscale('linear')
    ax.set_yscale('linear')

    # Reset margins to Matplotlib defaults
    ax.margins(x=0.05, y=0.05)

    # Grid & ticks (optional, but predictable)
    ax.grid(False)


def add_colorbar_outside(mappable, ax: plt.Axes, position='right', orientation=None):
    """Add a colorbar outside of the axes."""
    if orientation is None:
        orientation = 'vertical' if position in ['right', 'left'] else 'horizontal'
    fig = ax.get_figure()
    bbox = ax.get_position()
    cax = fig.add_axes([bbox.x1 + 0.01, bbox.y0, 0.01, bbox.height])
    fig.colorbar(mappable, cax=cax, location='right', orientation='vertical')


def closest(x: npt.NDArray, y: float) -> float:
    """Find the closest value in x to y."""
    return x[np.argmin(np.abs(x - y))]


def argclosest(x: npt.NDArray, y: float) -> int:
    """Find the index of the closest value in x to y."""
    return np.argmin(np.abs(x - y))


def sigma_to_fwhm(sigma: float) -> float:
    """Convert the sigma of a Gaussian to FWHM."""
    return 2 * np.sqrt(2 * np.log(2)) * sigma


def dict_get_by_path(d: dict, keys: Sequence[str], default: Any = None) -> Any:
    """Get a value from a nested dictionary following the desired path."""
    root = d
    try:
        for key in keys[:-1]:
            root = root[key]
        return root[keys[-1]]
    except (KeyError, IndexError):
        return default


def dict_set_by_path(d: dict, keys: Sequence[str], val: Any):
    """Set a value in a nested dictionary following the desired path."""
    root = d
    for key in keys[:-1]:
        root = root.setdefault(key, {})
    root[keys[-1]] = val


def dict_del_by_path(d: dict, keys: Sequence[str]):
    """Remove a value from a nested dictionary following the desired path."""
    root = d
    for key in keys[:-1]:
        root = root[key]
    del root[keys[-1]]


def dict_get_by_path_with_default(
    keys: Sequence[str], d1: dict, defaults: dict, fallback_value: Any = None
) -> Any:
    """Get a value by path using a default dictionary for missing values."""
    return dict_get_by_path(
        d1, keys, default=dict_get_by_path(defaults, keys, default=fallback_value)
    )


def dict_get_with_default(
    key: str, d1: dict, defaults: dict, fallback_value: Any = None
) -> Any:
    """Get a value from a dictionary, using a default dictionary for missing values."""
    return d1.get(key, defaults.get(key, fallback_value))


def load_dict_or_defaults(
    d1: dict, d2: dict, items: list[tuple[str | tuple, Any]]
) -> dict:
    """Load the desired items from a dictionary (or fallback) into a new dictionary."""
    out_dict = {}
    for key, fallback in items:
        if isinstance(key, tuple):
            val = dict_get_by_path_with_default(key, d1, d2, fallback_value=fallback)
            dict_set_by_path(out_dict, key, val)
        else:
            val = dict_get_with_default(key, d1, d2, fallback_value=fallback)
            out_dict[key] = val
    return out_dict


def mutual_nearest_pairs(
    points: np.ndarray,
    r: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Find mutually nearest-neighbor pairs separated by less than r.

    Parameters
    ----------
    points
        Array with shape (n_points, n_dimensions).
    r
        Strict maximum allowed distance.

    Returns:
    -------
    pairs
        Integer array with shape (n_pairs, 2). Each row contains (i, j),
        with i < j.
    distances
        Distance corresponding to each pair.
    """
    points = np.asarray(points)

    if points.ndim != 2:  # noqa: PLR2004
        raise ValueError('points must have shape (n_points, n_dimensions)')
    if r <= 0:
        raise ValueError('r must be positive')

    n = len(points)
    if n < 2:  # noqa: PLR2004
        return (
            np.empty((0, 2), dtype=int),
            np.empty(0, dtype=float),
        )

    tree = KDTree(points)

    # k=2 because each point is normally its own nearest neighbor.
    distances, indices = tree.query(
        points,
        k=2,
        distance_upper_bound=r,
    )

    nearest_distance = distances[:, 1]
    nearest_index = indices[:, 1]

    point_index = np.arange(n)

    # A missing neighbor is reported with index n and distance inf.
    has_neighbor = nearest_index < n

    # Only index nearest_index where it is valid.
    mutual = np.zeros(n, dtype=bool)
    valid_points = point_index[has_neighbor]
    valid_neighbors = nearest_index[has_neighbor]

    mutual[has_neighbor] = nearest_index[valid_neighbors] == valid_points

    # i < nearest_index removes the duplicate (j, i).
    keep = has_neighbor & mutual & (point_index < nearest_index)

    pairs = np.column_stack((point_index[keep], nearest_index[keep]))
    pair_distances = nearest_distance[keep]

    return pairs, pair_distances


def mutual_nearest_pairs_between_groups(
    points: np.ndarray,
    group_a_indices: np.ndarray,
    group_b_indices: np.ndarray,
    r: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Find mutual nearest-neighbor pairs between groups A and B.

    Each returned pair (i, j) satisfies:
      - i belongs to group A
      - j belongs to group B
      - j is i's nearest point in group B
      - i is j's nearest point in group A
      - distance(i, j) < r

    Parameters
    ----------
    points
        Array of shape (n_points, n_dimensions).
    group_a_indices
        Indices into `points` belonging to group A.
    group_b_indices
        Indices into `points` belonging to group B.
    r
        Strict maximum pair distance.

    Returns:
    -------
    pairs
        Array of shape (n_pairs, 2), containing global point indices.
        The first column is from group A and the second from group B.
    distances
        Distance for each returned pair.
    """
    points = np.asarray(points)
    group_a_indices = np.asarray(group_a_indices, dtype=int)
    group_b_indices = np.asarray(group_b_indices, dtype=int)

    if points.ndim != 2:  # noqa: PLR2004
        raise ValueError('points must have shape (n_points, n_dimensions)')
    if r <= 0:
        raise ValueError('r must be positive')

    if len(group_a_indices) == 0 or len(group_b_indices) == 0:
        return (
            np.empty((0, 2), dtype=int),
            np.empty(0, dtype=float),
        )

    points_a = points[group_a_indices]
    points_b = points[group_b_indices]

    tree_a = KDTree(points_a)
    tree_b = KDTree(points_b)

    # For each A point, find its nearest B point.
    distance_a_to_b, nearest_b = tree_b.query(
        points_a,
        k=1,
        distance_upper_bound=r,
    )

    # For each B point, find its nearest A point.
    _distance_b_to_a, nearest_a = tree_a.query(
        points_b,
        k=1,
        distance_upper_bound=r,
    )

    a_local = np.arange(len(points_a))

    # A missing neighbor is represented by index len(points_b)
    # and distance infinity.
    has_b_neighbor = nearest_b < len(points_b)

    mutual = np.zeros(len(points_a), dtype=bool)

    valid_a = a_local[has_b_neighbor]
    valid_b = nearest_b[has_b_neighbor]

    mutual[has_b_neighbor] = nearest_a[valid_b] == valid_a

    # Enforce the strict condition distance < r.
    keep = mutual & (distance_a_to_b < r)

    pairs = np.column_stack(
        (
            group_a_indices[a_local[keep]],
            group_b_indices[nearest_b[keep]],
        )
    )

    distances = distance_a_to_b[keep]

    return pairs, distances


def quit_function():
    """Quit/interrupt a thread."""
    thread.interrupt_main()  # raises KeyboardInterrupt


def mean_histogram(val: npt.NDArray, freq: npt.NDArray) -> float:
    """Compute a weighted mean using historgram frequencies as weights."""
    return np.average(val, weights=freq)


def var_histogram(val: npt.NDArray, freq: npt.NDArray) -> float:
    """Compute variance using historgram frequencies as weights."""
    dev = freq * (val - mean_histogram(val, freq)) ** 2
    return dev.sum() / freq.sum()


def std_histogram(val: npt.NDArray, freq: npt.NDArray) -> float:
    """Compute standard deviation using historgram frequencies as weights."""
    return np.sqrt(var_histogram(val, freq))


def add_colorbar(
    fig: Figure,
    ax: Axes,
    im: AxesImage,
    label: str,
    position: Literal['right', 'left', 'bottom', 'top'] = 'right',
    size: str | float = '2.5%',
    pad: str | float = 0.05,
    label_rotation: float = 270,
    labelpad: float = 15,
    horizontal_alignment: Literal['left', 'center', 'right'] = 'left',
    vertical_alignment: Literal[
        'bottom', 'baseline', 'center', 'center_baseline', 'top'
    ] = 'top',
    offset_position: tuple[float, float] = (1.05, 0),
    keep_ticks_in_bounds: bool = True,
) -> tuple[Axes, Colorbar]:
    """Split an axes into two and append a colorbar to the side."""
    divider = make_axes_locatable(ax)
    cax = divider.append_axes(position, size=size, pad=pad)
    cb = fig.colorbar(im, cax=cax)
    cb.set_label(label, rotation=label_rotation, labelpad=labelpad)
    offset_text = cb.ax.yaxis.get_offset_text()
    offset_text.set_horizontalalignment(horizontal_alignment)
    offset_text.set_verticalalignment(vertical_alignment)
    cb.ax.yaxis.get_offset_text().set_position(offset_position)

    # Align first and last tick labels so they stay within the colorbar's bounding box
    if keep_ticks_in_bounds:
        match position:
            case 'right' | 'left':
                ylabels = cb.ax.get_ymajorticklabels()
                ylabels[0].set_verticalalignment('bottom')
                ylabels[-1].set_verticalalignment('top')
            case 'top' | 'bottom':
                xlabels = cb.ax.get_xmajorticklabels()
                xlabels[0].set_horizontalalignment('right')
                xlabels[-1].set_horizontalalignment('left')
    cb.update_ticks()
    return cax, cb


def elide_text(text: str, max_len=30) -> str:
    """Truncates text and adds ellipses if it exceeds max_len."""
    return text[:max_len] + '...' if len(text) > max_len else text


def get_video_size_ffprobe(video_path: str | Path) -> tuple[int, int] | None:
    """Execute ffprobe to determine the dimensions of an mp4 video.

    Arguments:
        video_path (str | Path): Path to the video file.

    Returns:
        tuple[int, int] | None: The height and width of the video in pixels. If using
            ffprobe failed returns `None`.

    """
    command = [
        'ffprobe',
        '-v',
        'error',
        '-select_streams',
        'v:0',
        '-show_entries',
        'stream=width,height',
        '-of',
        'json',
        str(video_path),
    ]

    # Run the command and capture standard output via pipe
    pipe = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    stdout, _ = pipe.communicate()

    # Parse JSON output
    data = json.loads(stdout)
    if 'streams' in data and len(data['streams']) > 0:
        width = data['streams'][0]['width']
        height = data['streams'][0]['height']
        return height, width

    return None


def load_mp4_ffmpeg(
    video_path: str | Path,
    pixel_format: str = 'rgb24',
    shape: tuple[int, int] | None = None,
) -> npt.NDArray:
    """Execute ffmpeg to load an mp4 video into a numpy array.

    Arguments:
        video_path (str | Path): Path to the video file.
        pixel_format (str, optional): The pixel format of the video. Defaults to
            'rgb24'.
        shape (tuple[int, int], optional): The height and widht of the output array.
            If `None` will attempt to determine the shape with ffprobe. Defaults to
            `None`.

    Returns:
        npt.NDArray: The full video as a numpy array with shape
            (n_frames, height, width, 3).

    Raises:
        RuntimeError: If no shape was provided and ffprobe was unable to determine the
            shape.
    """
    if shape is None:
        shape = get_video_size_ffprobe(video_path)
        if shape is None:
            raise RuntimeError(
                f'Unable to automatically determine shape of mp4 video "{video_path}"'
            )
    cmd = [
        'ffmpeg',
        '-i',
        str(video_path),
        '-f',
        'rawvideo',
        '-pix_fmt',
        pixel_format,
        '-',
    ]

    # Run the process and capture stdout
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    # Read the entire raw video stream from memory
    raw_video, _ = process.communicate()
    # video = np.frombuffer(raw_video, dtype=np.uint8)
    return np.frombuffer(raw_video, np.uint8).reshape([-1, *shape, 3])


class _CanvasFFMpegWriter(FFMpegWriter):
    """Movie writer that sends the canvas to ffmpeg as is, without redrawing it."""

    @typing.override
    def grab_frame(self, **savefig_kwargs):
        self._proc.stdin.write(self.fig.canvas.buffer_rgba())


def save_image_animation(
    fig: Figure,
    update: Callable[[int], Any],
    n_frames: int,
    images: Sequence[AxesImage],
    savefile: str | Path,
    fps: float,
    dpi: float,
):
    """Save an animation in which only the contents of images change between frames.

    `Animation.save` redraws the entire figure for every frame. This draws everything
    other than the images once, and then only draws the images on top of it for each
    frame, which is much faster.

    Within their axes, the images must be below everything else, and only the spines may
    overlap them. Anything else drawn on top of an image will be hidden by it.

    Arguments:
        fig (Figure): The figure to animate.
        update (Callable[[int], Any]): Function that takes the index of a frame and
            updates the data in `images` for that frame.
        n_frames (int): The number of frames in the animation.
        images (Sequence[AxesImage]): Every image that is modified by `update`.
        savefile (str | Path): The path to save the animation to.
        fps (float): The frame rate of the animation.
        dpi (float): The resolution of the animation in dots per inch.
    """
    # Draw in the same order as matplotlib: one axes at a time, images then spines
    artists: list[Artist] = []
    for ax in fig.axes:
        ax_images = [im for im in images if im.axes is ax]
        if ax_images:
            artists.extend(sorted(ax_images, key=lambda im: im.zorder))
            artists.extend(ax.spines.values())
    was_animated = [artist.get_animated() for artist in artists]

    # Draw on a separate canvas so this works for any backend and leaves any window
    # displaying the figure alone
    original_canvas = fig.canvas
    original_dpi = fig.dpi
    canvas = FigureCanvasAgg(fig)
    writer = _CanvasFFMpegWriter(fps=fps)
    try:
        fig.set_dpi(dpi)
        with writer.saving(fig, str(savefile), dpi):
            # Animated artists are left out when drawing the canvas
            for artist in artists:
                artist.set_animated(True)
            canvas.draw()
            background = canvas.copy_from_bbox(fig.bbox)
            renderer = canvas.get_renderer()
            for i_frame in range(n_frames):
                update(i_frame)
                canvas.restore_region(background)
                for artist in artists:
                    artist.draw(renderer)
                writer.grab_frame()
    finally:
        for artist, animated in zip(artists, was_animated, strict=True):
            artist.set_animated(animated)
        fig.set_dpi(original_dpi)
        fig.set_canvas(original_canvas)


def iter_mp4_frames_ffmpeg(
    video_path: str | Path,
    pixel_format: str = 'rgb24',
    shape: tuple[int, int] | None = None,
) -> Iterator[npt.NDArray]:
    """Execute ffmpeg to stream an mp4 video one frame at a time.

    Unlike `load_mp4_ffmpeg`, only a single decoded frame is held in memory at once,
    so this is suitable for long or high resolution videos. Stopping iteration early
    terminates the ffmpeg process.

    Arguments:
        video_path (str | Path): Path to the video file.
        pixel_format (str, optional): The pixel format of the video. Defaults to
            'rgb24'.
        shape (tuple[int, int], optional): The height and widht of the output frames.
            If `None` will attempt to determine the shape with ffprobe. Defaults to
            `None`.

    Yields:
        npt.NDArray: Each frame of the video as a read-only numpy array with shape
            (height, width, 3).

    Raises:
        RuntimeError: If no shape was provided and ffprobe was unable to determine the
            shape.
    """
    if shape is None:
        shape = get_video_size_ffprobe(video_path)
        if shape is None:
            raise RuntimeError(
                f'Unable to automatically determine shape of mp4 video "{video_path}"'
            )
    frame_shape = (*shape, 3)
    frame_bytes = int(np.prod(frame_shape))
    cmd = [
        'ffmpeg',
        '-i',
        str(video_path),
        '-f',
        'rawvideo',
        '-pix_fmt',
        pixel_format,
        '-',
    ]
    # stderr is discarded rather than piped: an unread stderr pipe can fill up and
    # deadlock ffmpeg while we are only reading stdout.
    process = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=frame_bytes
    )
    assert process.stdout is not None
    try:
        while True:
            raw_frame = process.stdout.read(frame_bytes)
            if len(raw_frame) < frame_bytes:
                break
            yield np.frombuffer(raw_frame, np.uint8).reshape(frame_shape)
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.kill()
        process.wait()


#
# Typing Utils
#


def is_type(type_: type, ref: type) -> bool:
    """Whether the type is the same type as ref.

    If type_ is a union type, will check if any of its types are the same as ref.
    """
    return type_ is ref or (is_union(type_) and ref in get_args(type_))


def is_type_annotation(val: Any) -> bool:
    """Return whther the value is a type / type annotation."""
    return (
        # Standard classes (e.g. int, float, custom classes)
        isinstance(val, type)  # noqa: SIM101
        or
        # Generic type aliases (e.g. list[int], dict[str, int])
        isinstance(val, GenericAlias)
        or
        # Special typing forms (e.g. Optional, Union, Any)
        isinstance(val, typing._SpecialForm)  # noqa: SLF001
    )


@dataclass(frozen=True)
class CallableInfo:
    """Information describing a callable or a class's __init__ method.

    Attributes:
        func: The callable or class __init__ method this represents.
        signature: The signature of the callable or class.
        owner: The class that owns the callable if it is a method.
        method_name: The name of the method if the callable was a method. If describing
            a class, this will be '__init__'.
    """

    func: Callable[..., Any]
    signature: inspect.Signature
    owner: type | None
    method_name: str | None


def get_callable_info(
    obj: type | Callable[..., Any],
) -> CallableInfo:
    """Get the CallableInfo for a callable or class."""
    if inspect.isclass(obj):
        return CallableInfo(
            func=obj.__init__,
            signature=inspect.signature(obj),
            owner=obj,
            method_name='__init__',
        )

    owner = get_method_owner(obj)

    return CallableInfo(
        func=obj,
        signature=inspect.signature(obj),
        owner=owner,
        method_name=obj.__name__ if owner is not None else None,
    )


def get_method_owner(func: Callable) -> type | None:
    """Return the owner of this callable if it is a method."""
    if not inspect.ismethod(func):
        return None

    owner = func.__self__

    if inspect.isclass(owner):
        # Bound classmethod
        return owner

    # Bound instance method
    return type(owner)


@dataclass(frozen=True)
class GuiMeta:
    """GuiArg metadata for later use during widget initialization.

    For proper usage, use with `typing.Annotated` in the function's signature.
    For example:
    ```
    class A:
        def __init__(
            self,
            order: int = 4,
            cutoff: Annotated[
                float,
                GuiMeta(
                    label="Cutoff frequency",
                    minimum=0.0,
                    tooltip="Low-pass cutoff frequency.",
                ),
            ] = 10.0,
            enabled: bool = True,
        ):
            ...
    ```
    """

    label: str | None = None
    tooltip: str | None = None
    # QSpinBox specific values
    minimum: float | None = None
    maximum: float | None = None
    prefix: str | None = None
    suffix: str | None = None
    # Enum specific value
    multi_input: bool = False
    # Sequence / tuple specific values
    internal_labels: str | list[str] | None = None


@dataclass(frozen=True)
class GuiArg[T]:
    """Dataclass representing arguments from a function for GUI integration."""

    name: str
    annotation: TypeAnnotation  # Runtime representation of T's value
    metadata: GuiMeta | None = None  # Gui information associated with T
    default: T | Empty = inspect.Parameter.empty
    kind: inspect._ParameterKind = inspect.Parameter.POSITIONAL_OR_KEYWORD

    @property
    def required(self) -> bool:
        """Whether the argument is required."""
        return self.default is inspect.Parameter.empty


def get_gui_args(target: Callable | type, use_defaults: bool = True) -> list[GuiArg]:
    """Get all arguments from a function in a GUI-compatible format."""
    info = get_callable_info(target)

    type_hints = get_type_hints(
        info.func,
        include_extras=True,
    )

    args = []
    for name, param in info.signature.parameters.items():
        # Make sure that type annotations are present
        try:
            annotation = type_hints[name]
        except KeyError:
            # Can't infer type from "**kwargs", so just skip this
            if param.kind is inspect.Parameter.VAR_KEYWORD:
                continue
            raise TypeError(
                f'{info.func.__qualname__} parameter '
                f'{name!r} must have a type annotation.'
            ) from None

        # Check if metadata was provided
        annotation, gui_meta = unwrap_annotated(annotation)

        # Handle Any types
        if annotation is Any:
            # Generic **kwargs used for programmatic extensibility. Don't expose it to
            # the GUI.
            if param.kind is inspect.Parameter.VAR_KEYWORD:
                continue
            # Any is not allowed for type hints for non **kwargs
            raise TypeError(
                f'GUI argument {name!r} is annotated with Any; '
                'a concrete type is required.'
            )

        if info.owner is not None and info.method_name is not None:
            # Use inherited metadata where appropriate
            inherited_meta = get_inherited_gui_meta(info.owner, info.method_name, name)
            # gui_meta = get_inherited_gui_meta(info.owner, info.method_name, name)
            gui_meta = merge_gui_meta(parent=inherited_meta, child=gui_meta)

        if use_defaults:
            # Use docstring for default tooltip
            if info.owner is not None and info.method_name is not None:
                docstring_tooltip = get_inherited_parameter_description(
                    info.owner, info.method_name, name, replace_newlines=True
                )
            else:
                docstring_tooltip = get_parameter_descriptions(
                    info.func,
                    replace_newlines=True,
                ).get(name)
            # Use parameter name for default label
            default_meta = GuiMeta(
                tooltip=docstring_tooltip,
                label=f'{name}:',
            )
            gui_meta = merge_gui_meta(parent=default_meta, child=gui_meta)

        args.append(
            GuiArg(
                name=name,
                annotation=annotation,
                metadata=gui_meta,
                default=param.default,
                kind=param.kind,
            )
        )

    return tuple(args)


def is_empty(v: any) -> bool:
    """Return whether the value is empty (i.e. inspect.Parameter.empty)."""
    return v is inspect.Parameter.empty


def unwrap_annotated(
    annotation: TypeAnnotation,
) -> tuple[TypeAnnotation, GuiMeta | None]:
    """Extract the underlying type and GuiMeta from an Annotated type."""
    if get_origin(annotation) is not Annotated:
        return annotation, None

    inner_type, *metadata = get_args(annotation)
    gui_meta = next(
        (meta for meta in metadata if isinstance(meta, GuiMeta)),
        None,
    )

    return inner_type, gui_meta


def check_type(value: Any, expected_type: TypeAnnotation) -> bool:  # noqa: PLR0911
    """Recursively check that a value is the correct type."""
    expected_type, _ = unwrap_annotated(expected_type)
    base_type = get_origin(expected_type)

    # Base type of None means it's not a generic, so just check the type directly.
    if base_type is None:
        return isinstance(value, expected_type)

    # Recursively check each element
    internal_type = get_args(expected_type)
    if base_type is Literal:
        # Test type and value to prevent spurious cases like True == 1
        return any(
            type(value) is type(literal) and value == literal
            for literal in internal_type
        )
    if is_union(expected_type) or is_optional(expected_type):
        return any(check_type(value, t) for t in internal_type)
    if issubclass(base_type, Mapping):
        # Chec kkey and values separately for a dictionary
        key_type, val_type = internal_type
        internals = [
            check_type(k, key_type) and check_type(v, val_type)
            for k, v in value.items()
        ]
        return all(internals) and isinstance(value, base_type)
    if issubclass(base_type, Collection):
        # Check each element in a collection
        if len(internal_type) == 1:
            # Single type so just check if each one is the right one
            internals = [check_type(v, internal_type) for v in value]
        elif len(internal_type) < len(value):
            return False
        else:
            # Multiple types, so each element should be the corresponsing type
            internals = [
                check_type(v, type_)
                for (v, type_) in zip(value, internal_type, strict=True)
            ]
        return all(internals) and isinstance(value, base_type)
    # Unhandled generic type scenario; just check base class
    return isinstance(value, base_type)


def is_enum_value(value: Any, enum_cls: type[Enum]) -> bool:
    """Return whether a value is a valid value for the specified enum class."""
    try:
        enum_cls(value)
    except ValueError:
        return False
    else:
        return True


def is_union(annotation: TypeAnnotation) -> bool:
    """Return whether a type annotation is a union type."""
    origin = get_origin(annotation)
    return origin is Union or origin is UnionType


def is_optional(annotation: TypeAnnotation) -> bool:
    """Return whether a type annotation is optional."""
    if not is_union(annotation):
        return False

    args = get_args(annotation)

    return len(args) == 2 and NONE_TYPE in args  # noqa: PLR2004


def get_optional_type(annotation: TypeAnnotation) -> TypeAnnotation | None:
    """Extract the type from an optional type annotation."""
    args = get_args(annotation)

    if type(None) not in args:
        return None

    non_none = tuple(arg for arg in args if arg is not type(None))

    if len(non_none) != 1:
        # Type was not Optional[T] but of the form T1 | T2 | ... | None
        return None

    return non_none[0]


def convert_type_to_string(annotation: TypeAnnotation) -> str:  # noqa: PLR0911
    """Return a string representation of types."""
    origin = get_origin(annotation)
    args = get_args(annotation)
    if annotation is NONE_TYPE:
        return 'None'
    if annotation is Ellipsis:
        return '...'
    if origin is None:
        if not is_type_annotation(annotation):
            if isinstance(annotation, str):
                return f"'{annotation}'"
            return str(annotation)
        return annotation.__name__
    if origin is Annotated:
        annotation, gui_meta = unwrap_annotated(annotation)
        if (
            gui_meta is not None
            and issubclass(annotation, Enum)
            and gui_meta.multi_input
        ):
            return f'{convert_type_to_string(annotation)} (Multi-input)'
        return convert_type_to_string(annotation)
    if is_union(annotation):
        return f'{" | ".join(convert_type_to_string(arg) for arg in args)}'
    return (
        f'{origin.__name__}[{", ".join(convert_type_to_string(arg) for arg in args)}]'
    )


def get_parameter_descriptions(
    func: Callable, replace_newlines: bool = False
) -> dict[str, str]:
    """Get docstring descriptions for function parameters."""
    docstring = inspect.getdoc(func)
    if docstring is None:
        return {}

    parsed = docstring_parser.parse(docstring)

    return {
        # Remove newline characters in description
        param.arg_name: param.description.replace('\n', ' ')
        if replace_newlines
        else param.description
        for param in parsed.params
        if param.description is not None
    }


def get_inherited_parameter_description(
    child_cls: type,
    method_name: str,
    parameter_name: str,
    replace_newlines: bool = False,
) -> str | None:
    """Get the description of the parameter from nearest parent class's docstring."""
    for parent_cls in child_cls.__mro__:
        method = parent_cls.__dict__.get(method_name)
        if method is None:
            continue

        # __dict__ gives us the descriptor itself for class/static methods.
        if isinstance(method, (classmethod, staticmethod)):
            method = method.__func__

        signature = inspect.signature(method)

        if parameter_name not in signature.parameters:
            continue

        tooltips = get_parameter_descriptions(method, replace_newlines=replace_newlines)

        if description := tooltips.get(parameter_name):
            return description

    return None


def get_inherited_gui_meta(
    child_cls: type,
    method_name: str,
    parameter_name: str,
) -> GuiMeta | None:
    """Get GuiMeta data from any parent classes for the parameter, if possible."""
    final_meta = None
    for parent_cls in child_cls.__mro__[1:]:
        method = parent_cls.__dict__.get(method_name)
        if method is None:
            continue

        # __dict__ gives us the descriptor itself for class/static methods.
        if isinstance(method, (classmethod, staticmethod)):
            method = method.__func__

        type_hints = get_type_hints(method, include_extras=True)
        annotation = type_hints.get(parameter_name)

        if annotation is None:
            continue

        _, gui_meta = unwrap_annotated(annotation)
        final_meta = merge_gui_meta(parent=gui_meta, child=final_meta)

    return final_meta


def merge_gui_meta(
    parent: GuiMeta | None,
    child: GuiMeta | None,
) -> GuiMeta | None:
    """Merge two GuiMeta objects, with the child having precedence."""
    if child is None:
        return parent

    if parent is None:
        return child

    return GuiMeta(
        label=child.label if child.label is not None else parent.label,
        tooltip=child.tooltip if child.tooltip is not None else parent.tooltip,
        minimum=child.minimum if child.minimum is not None else parent.minimum,
        maximum=child.maximum if child.maximum is not None else parent.maximum,
        prefix=child.prefix if child.prefix is not None else parent.prefix,
        suffix=child.suffix if child.suffix is not None else parent.suffix,
        multi_input=child.multi_input,
        internal_labels=child.internal_labels
        if child.internal_labels is not None
        else parent.internal_labels,
    )


@contextmanager
def nullcontext[T](obj: T | None = None) -> Generator[T | None, None, None]:
    """Context manager that does nothing."""
    yield obj
