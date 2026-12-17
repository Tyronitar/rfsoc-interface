"""Code pertaining to performing and anayzing calibration sweeps."""

from __future__ import annotations

import datetime
import logging
import typing
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import h5py
import matplotlib.pyplot as plt
import numpy as np
import numpy.typing as npt
from kidpy3 import RawDataFile
from kidpy3.data_handler import Rfchan
from kidpy3.measure import ResonatorFinder
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from numpy.polynomial import Polynomial
from scipy.optimize import curve_fit
from scipy.signal import savgol_filter

from rfsocinterface.core.parallel import save_pdf_pages, split_into_slices
from rfsocinterface.core.params import RFSoCParameters
from rfsocinterface.core.tasks import TaskCancelled
from rfsocinterface.core.utils import (
    BAD_RESONANCE_COLOR,
    COLLIDED_RESONANCE_COLOR,
    DEFAULT_DATA_DIRECTORY,
    DOUBLE_RESONANCE_COLOR,
    FLAGGED_RESONANCE_COLOR,
    MAX_ATTENUATION,
    OFF_RESONANCE_COLOR,
    ON_RESONANCE_COLOR,
    PERMISSIONS_ALL_FULL,
    ChanmaskValue,
    convert_path,
    ensure_path,
    get_current_lo_sweep_hour_string,
    get_sweep_filename,
    get_yymmdd,
    mHz_axis_formatter,
    mHz_coordinate_formatter,
    parallel_plot,
)

if TYPE_CHECKING:
    from rfsocinterface.core.rfsoc import RFSoCWrapper


_logger = logging.getLogger(__name__)

DEFAULT_NCOLS = 10
POWER_SWEEP_FRACTIONAL_FREQ_SHIFT = 1e-5
POWER_SWEEP_NOMINAL_NON_LINEAR_POWER_DB = 0

# Number of pages of plots for individual tones to make at a time in each process
NEW_RESONANCE_PAGES_PER_GROUP = 2
READOUT_POWER_PAGES_PER_GROUP = 2

NEW_LO_SWEEP_FORMAT_DATE = '20260612'  # For backwards compatibility


def simple_derivative_fits(
    df: npt.NDArray,  # noqa: ARG001
    freq: npt.NDArray,
    tone_list: npt.NDArray,
    s21: npt.NDArray,
):
    """Perform a basic resoance fit finding the local minima."""
    # set up some preliminary values that we'll need
    n_freq = np.size(freq)
    old_tone_freq = tone_list
    center_ind = np.argwhere(
        abs(freq - old_tone_freq) == min(abs(freq - old_tone_freq))
    ).flatten()[0]

    # smooth the data
    s21 = savgol_filter(s21, 7, 3, mode='mirror')

    # search for local minima
    if s21[center_ind] != min(s21):
        keepgoing = True
        while keepgoing:
            lo_ind = int(max(center_ind - 1, 0))
            hi_ind = int(min(center_ind + 2, n_freq))
            min_ind = np.argmin(s21[lo_ind:hi_ind])
            if min_ind == (center_ind - lo_ind):
                keepgoing = False
            else:
                center_ind = lo_ind + min_ind

    return freq[center_ind]


def create_resonator_mini_plot(
    fig: Figure,  # noqa: ARG001
    ax: plt.Axes,
    idx: int,
    freq: npt.NDArray,
    s21: npt.NDArray,
    fit_f0: float,
    chanmask: int,
    flagged: bool,
):
    """Create a mini scale plot fo the resoannce and surrounding S_21."""
    ax.set_box_aspect(1.0)
    ax.set_facecolor(ON_RESONANCE_COLOR)
    ax.set_yticks([])
    ax.set_xticks([])
    ax.plot(freq, s21)
    ax.axvline(x=fit_f0, color='r')

    ax.set_xlim(freq.min(), freq.max())

    # Add a label showing the resonator number
    ax.legend(
        [f'{idx:d}'],
        fontsize=8,
        loc=3,
        frameon=False,
        framealpha=0,
        handlelength=0,
        alignment='center',
        edgecolor='black',
    )  # Add a label showing the resonator number
    match chanmask:
        case ChanmaskValue.ON_RESONANCE:
            if flagged:
                ax.set_facecolor(FLAGGED_RESONANCE_COLOR)
        case ChanmaskValue.OFF_RESONANCE:
            ax.set_facecolor(OFF_RESONANCE_COLOR)
        case ChanmaskValue.COLLIDED:
            ax.set_facecolor(COLLIDED_RESONANCE_COLOR)
        case ChanmaskValue.DOUBLE_RESONANCE:
            ax.set_facecolor(DOUBLE_RESONANCE_COLOR)
        case _:
            ax.set_facecolor(BAD_RESONANCE_COLOR)


class LoSweep:
    """Class for performing an LO Sweep."""

    def __init__(
        self,
        rfsoc: RFSoCWrapper,
        chan: int,
        tone_shift: float,
        freq_step: float,
        full_span: float,
        diff_to_flag: float = 3e3,
        savefile: Path | None = None,
        sweep_type: Literal['lo', 'power', 'temperature', 'blind'] = 'lo',
        filename_suffix: str = '',
        date: str | None = None,
        hour: str | None = None,
        mkdir: bool = False,
    ):
        """Initialize an LoSweep."""
        _logger.info(f'Initializing LO Sweep with {rfsoc.get_tile_name(chan)}...')

        self.rfsoc = rfsoc
        self.chan = chan
        self.valon = rfsoc.get_valon(chan)
        self.tone_shift = tone_shift
        self.freq_step = freq_step
        self.full_span = full_span
        self.f_center = rfsoc.get_channel(chan).lo_freq
        self.diff_to_flag = diff_to_flag
        self._data = None

        if date is None:
            date = get_yymmdd()
        self.date = date

        if hour is None:
            hour = get_current_lo_sweep_hour_string()
        self.hour = hour

        if savefile is None:
            savefile = get_sweep_filename(
                sweep_type=sweep_type,
                tile_name=self.tile_name,
                suffix=filename_suffix,
                date=self.date,
                hour=self.hour,
                mkdir=mkdir,
            )
        self.savefile = savefile

        rfsoc.set_frequency(chan, self.f_center)
        if tone_shift != 0:
            _logger.debug('Tone shift != 0. Computing new tones...')
            self.f_center = rfsoc.get_frequency(chan)  # Hz
            curr_tone_list, curr_amp_list = rfsoc.get_tone_list(chan)
            new_tones = np.ndarray.tolist(
                curr_tone_list
                + float(tone_shift) * (curr_tone_list + self.f_center) / self.f_center
            )
            _logger.debug(
                f'LoConfigWidget calling `set_tone_list` for RFSoC {rfsoc.name} '
                f'channel {chan}'
            )
            _logger.info(
                'Waiting for the RFSOC to finish writing the updated frequency list'
            )
            rfsoc.set_tone_list(chan, new_tones, curr_amp_list.tolist())

        self.tone_list = rfsoc.get_tone_list(chan)[0]

        # Set up LO frequencies for sweep
        n_steps = self.full_span // self.freq_step + 1
        flo_step = self.freq_step

        flo_start = self.f_center - flo_step * n_steps / 2.0
        flo_stop = self.f_center + flo_step * n_steps / 2.0

        self.flos = np.arange(flo_start, flo_stop + flo_step, flo_step)

        self._processed = False
        self._canceled = False

    def was_processed(self) -> bool:
        """Whether the sweep has been processed."""
        return self._processed

    def was_canceled(self) -> bool:
        """Whether the sweep has been canceled."""
        return self._canceled

    @property
    def tile_name(self) -> str:
        """The name of the tile this sweep was performed on."""
        return self.rfsoc.get_tile_name(self.chan)

    @property
    def n_steps(self) -> int:
        """Number of steps in the LO sweep."""
        return self.flos.size

    def cancel(self):
        """Cancel the LO sweep."""
        self._canceled = True

    @property
    def data(self) -> LoSweepData:
        """The results of the sweep."""
        if self._data is None:
            raise RuntimeWarning(
                'Attempting to access nonexistant data of an LO sweep. '
                'Has the sweep been run yet?'
            )
        return self._data

    def _get_data_at(self, lo_freq: float) -> npt.NDArray:
        """Set the LO frequency and collect data."""
        self.rfsoc.set_frequency(self.chan, lo_freq)

        # Read values and trash initial read, suspecting linear delay is cause..
        # toss 20 packets in the garbage
        packets = self.rfsoc.capture_packets(self.chan, 20)

        # Actually use this data
        # TODO: Can reduce Naccums to speed up LO sweep
        n_accums = 100
        packets = self.rfsoc.capture_packets(self.chan, n_accums)
        data_i = []
        data_q = []
        # for packet in packets:
        for i in range(packets.shape[1]):
            packet = packets[:, i]
            packet_i = packet[::2]
            packet_q = packet[1::2]
            data_i.append(packet_i)
            data_q.append(packet_q)
        data_i = np.array(data_i)
        data_q = np.array(data_q)

        i_med = np.median(data_i, axis=0)
        q_med = np.median(data_q, axis=0)

        z = i_med + 1j * q_med
        return z[: len(self.tone_list)]

    def run_sweep(
        self, callback: Callable | None = None, save: bool = True
    ) -> LoSweepData | None:
        """Perform a stepped frequency sweep."""
        _logger.info('Performing final setup before LO sweep...')
        # Final setup before sweep
        chanmask = self.rfsoc.get_chanmask(self.chan).copy()

        if np.size(chanmask) == 0:  # Chanmask hasn't been set, so use all ones
            chanmask = np.ones(np.size(self.tone_list), dtype=int)

        self._processed = False

        flo_start = self.flos[0]
        flo_stop = self.flos[-1]

        # Perform LO Sweep
        _logger.info('Starting LO sweep...')
        _logger.debug(
            f'Starting LO sweep from {flo_start:.6f} MHz to {flo_stop:.6f} MHz '
            f'in {self.n_steps} steps'
        )
        z = np.zeros((np.size(self.flos), np.size(self.tone_list)), dtype=complex)
        for i, flo in enumerate(self.flos):
            if self._canceled:
                z = None
                break
            z[i, :] = self._get_data_at(flo)
            if callback is not None:
                callback()

        # Process LO sweep
        if z is None:
            _logger.info('Sweep canceled. Exiting...')
            data = None
        else:
            _logger.info('Processing sweep results')
            f = np.zeros([np.size(self.tone_list), np.size(self.flos)])

            for itone, ftone in enumerate(self.tone_list):
                f[itone, :] = self.flos + ftone
            sweep_data = np.array((f, z.T))
            _logger.debug(f'Shape of LO sweep data: {sweep_data.shape}')

            data = LoSweepData(
                self.tone_list,
                self.f_center,
                sweep_data,
                chanmask,
                self.rfsoc.get_tile_name(self.chan),
                diff_to_flag=self.diff_to_flag,
                filename=self.savefile,
                date=self.date,
                hour=self.hour,
            )
            if save:
                data.save()

        # Set the LO back to the original frequency
        self.rfsoc.set_frequency(self.chan, self.f_center)
        self._data = data

        if z is not None:
            self._processed = True
            _logger.info('Finished processing sweep results')
        return data


class ResonatorData:
    """Class for accessing and plotting the data of a single resonator.

    All of the data for this resonator comes directly from the provided LoSweepData
    object.

    Attributes:
        data (LoSweepData): The LO sweep to reference the data of.
        idx (int): The index of this resonator within the LO sweep.
        flagged (bool): Whether this resonator has been flagged for follow up.
    """

    def __init__(self, data: LoSweepData, idx: int):
        """Initialize a ResonatorData object."""
        self.data = data
        self.idx = idx

    def plot(
        self, fig: Figure = None, ax: plt.Axes | None = None, animated: bool = False
    ) -> Figure | None:
        """Plot the results of the LO sweep fitting for this resonator.

        Arguments:
            fig (plt.Axes, optional): The figure to place the plot in. If None, this
                method will create a new figure. Defaults to None.
            ax (plt.Axes, optional): The axes to place the plot in. If None, this method
                will create a new figure. Defaults to None.
            animated (bool, optional): Whether to make the vertical line animated.
                Defaults to False.

        Returns:
            (Figure | None): The newly created figure. Will only return something if
                no axes was provided.
        """
        # If axes is provided, make the mini plot inside
        if ax is not None:
            create_resonator_mini_plot(
                None,
                ax,
                self.idx,
                self.freq,
                self.s21,
                self.fit_f0,
                self.chanmask,
                self.flagged,
            )
            return None

        # If axes not provided, create a new figure
        if fig is None:
            fig = plt.figure(figsize=(8, 5))
        ax = fig.add_subplot()
        ax.set_title(f'Transmission Magnitude near Resonator #{self.idx}')
        ax.set_xlabel('Frequency (MHz)')
        ax.set_ylabel(r'$|S_{21}|$')
        ax.xaxis.set_major_formatter(mHz_axis_formatter)
        ax.format_coord = mHz_coordinate_formatter

        ax.plot(self.freq, self.s21)
        ax.axvline(x=self.fit_f0, color='r', animated=animated)

        ax.set_xlim(self.freq.min(), self.freq.max())

        ax.legend(
            [f'{self.idx:d}'],
            fontsize=6,
            loc=3,
            frameon=False,
            framealpha=0,
            handlelength=0,
            alignment='center',
            edgecolor='black',
        )  # Add a label showing the resonator number
        match self.chanmask:
            case ChanmaskValue.ON_RESONANCE:
                if self.flagged:
                    ax.set_facecolor(FLAGGED_RESONANCE_COLOR)
            case ChanmaskValue.OFF_RESONANCE:
                ax.set_facecolor(OFF_RESONANCE_COLOR)
            case ChanmaskValue.COLLIDED:
                ax.set_facecolor(COLLIDED_RESONANCE_COLOR)
            case ChanmaskValue.DOUBLE_RESONANCE:
                ax.set_facecolor(DOUBLE_RESONANCE_COLOR)
            case _:
                ax.set_facecolor(BAD_RESONANCE_COLOR)

        return fig

    @property
    def baseband_tone(self) -> float:
        """float: The tone for this resonator relative to the f center, in Hz."""
        return self.data.detector_f[self.idx] - self.data.f_center

    @property
    def tone(self) -> float:
        """float: The absolute tone for this resonator, in Hz."""
        return self.data.detector_f[self.idx]

    @property
    def freq(self) -> npt.NDArray:
        """npt.NDArray: The frequency window of this resonator, in Hz."""
        return self.data.freq[self.idx, :]

    @property
    def s21(self) -> npt.NDArray:
        """npt.NDArray: The absolute value of $$S_{21}$$."""
        return self.data.s21[self.idx, :]

    @property
    def difference(self) -> float:
        """float: The difference in the fitted value and the original tone, in Hz."""
        return self.data.fit_f0[self.idx] - self.data.detector_f[self.idx]

    @property
    def is_onres(self) -> bool:
        """bool: Whether this resonator is on-resonance."""
        return self.data.chanmask[self.idx] == ChanmaskValue.ON_RESONANCE

    @property
    def freq_ratio(self) -> float:
        """float: The ratio of the original tone and the maximum tone in the sweep."""
        return self.tone / self.data.detector_f.max()

    @property
    def chanmask(self) -> int:
        """The chanmask value for this resonator."""
        return self.data.chanmask[self.idx]

    @chanmask.setter
    def chanmask(self, val: int):
        self.data.chanmask[self.idx] = val

    @property
    def fit_f0(self) -> float:
        """float: The fitted value for the resonance frequency, in Hz."""
        return self.data.fit_f0[self.idx]

    @fit_f0.setter
    def fit_f0(self, val: float):
        self.data.fit_f0[self.idx] = val

    @property
    def flagged(self) -> bool:
        """Whether this resonator has been flagged."""
        return np.abs(self.difference) > self.data.diff_to_flag[self.idx]

    @property
    def fit_qi(self) -> float:
        """float: The qi factor for the fitted resonance, in Hz."""
        return self.data.fit_qi[self.idx]

    @fit_qi.setter
    def fit_qi(self, val: float):
        self.data.fit_qi[self.idx] = val

    @property
    def fit_qc(self) -> float:
        """float: The qc factor for the fitted resonance, in Hz."""
        return self.data.fit_qc[self.idx]

    @fit_qc.setter
    def fit_qc(self, val: float):
        self.data.fit_qc[self.idx] = val

    @property
    def span(self) -> float:
        """float: The span of the frequency window for the resonator, in Hz."""
        return np.ptp(self.freq)

    def fit(
        self, df: float, start: float | None = None, callback: Callable | None = None
    ) -> tuple[float, float, float]:
        """Perform a fit to find the resonance frequency."""
        if start is None:
            start = self.tone
        fit_f0 = simple_derivative_fits(df, self.freq, start, self.s21)
        fit_qi = 0.0
        fit_qc = 0.0

        if callback is not None:
            callback()
        return fit_f0, fit_qi, fit_qc


@dataclass
class _NewResonancePages:
    """Pages with the new resonances near each tone, to draw in another process."""

    freq: npt.NDArray  # N_tones x N_freq
    s21: npt.NDArray  # N_tones x N_freq
    first_tone: int
    f0: npt.NDArray
    old_f0: npt.NDArray | None
    nrows: int
    ncols: int

    def draw(self) -> Iterator[Figure]:
        """Yield the figure for each page."""
        for page in split_into_slices(len(self.freq), self.nrows * self.ncols):
            yield self._draw_page(page)

    def _draw_page(self, page: slice) -> Figure:
        """Draw the tones on one page."""
        custom_lines = [
            Line2D([0], [0], color='blue', linestyle='-'),
            Line2D([0], [0], color='red', linestyle='-'),
        ]
        custom_labels = [r'$S_{21}$', 'New Resonances']
        if self.old_f0 is not None:
            custom_lines.append(Line2D([0], [0], color='green', linestyle='--'))
            custom_labels.append('Old Resonances')

        fig = Figure(figsize=(self.nrows * 4, self.ncols * 4))
        axes = fig.subplots(self.nrows, self.ncols, squeeze=False).flatten()
        for i, ax in zip(range(page.start, page.stop), axes, strict=False):
            ax.set_title(f'Tone {self.first_tone + i + 1}')
            this_freq = self.freq[i]
            ax.plot(this_freq, self.s21[i], color='blue')
            self._draw_resonances(ax, this_freq, self.f0, color='red', linestyle='-')
            if self.old_f0 is not None:
                self._draw_resonances(
                    ax, this_freq, self.old_f0, color='green', linestyle='--'
                )
            ax.set_xlabel('Frequency (MHz)')
            ax.set_ylabel(r'$|S_{21}|$')
            ax.xaxis.set_major_formatter(mHz_axis_formatter)

        fig.legend(
            custom_lines,
            custom_labels,
            loc='lower center',
            bbox_to_anchor=(0.5, 0.0),
            bbox_transform=fig.transFigure,
            ncol=len(custom_lines),
        )
        fig.tight_layout(rect=[0, 0.05, 1, 1])
        # tight_layout leaves a placeholder that makes savefig draw everything twice
        fig.set_layout_engine(None)
        return fig

    @staticmethod
    def _draw_resonances(ax: plt.Axes, freq: npt.NDArray, f0: npt.NDArray, **kwargs):
        """Draw a vertical line at each resonance within the range of frequencies."""
        for resonance in f0[(freq.min() <= f0) & (f0 <= freq.max())]:
            ax.axvline(resonance, **kwargs)


class _SweepPlotContext:
    """Lets `save_pdf_pages` use the callback and cancellation of a sweep."""

    def __init__(
        self,
        data: LoSweepData | CompositeSweepData,
        n_plots: int,
        plots_per_group: int,
        callback: Callable | None,
    ):
        self.data = data
        self.n_plots = n_plots
        self.plots_per_group = plots_per_group
        self.callback = callback
        self.n_plots_done = 0

    def progress(self, value: int, **kwargs):
        """Call the callback once for each plot that has been made."""
        if self.callback is None:
            return
        # Groups can finish in any order, and some can be smaller, so this is only an
        # estimate until all of them are done
        n_plots_done = min(value * self.plots_per_group, self.n_plots)
        for _ in range(n_plots_done - self.n_plots_done):
            self.callback()
        self.n_plots_done = n_plots_done

    def check_cancelled(self):
        """Stop if plotting the sweep was cancelled."""
        if self.data.plotting_canceled():
            raise TaskCancelled


class LoSweepData:
    """Class for storing and plotting the data from an entire LO sweep.

    This class contains the data from an LO sweep. It also provides methods for fitting
    the data to determine new resonance frequencies, and plotting the results.

    Attributes:
        data (npt.NDArray): The data from the LO sweep.
        tone_list (npt.NDArray): The tone for each resonator, in Hz.
        freq (npt.NDArray): The full frequency sprectrum of the sweep, in Hz.
        s21 (npt.NDArray): The value of S_{21} at all frequencies in `freq`.
        chanmask (npt.NDarray): A mask to determine which frequencies are on-resonance.
        resonator_data (list[ResonatorData]): List of the data for each resonator.
        fit_f0 (npt.NDArray): The fitted resonance frequencies for each resonator,
            in Hz.
        fit_qi (npt.NDArray): The qi factor of the fitted resonance frequency for each
            resonator, in Hz.
        fit_qc (npt.NDArray): The qc factor of the fitted resonance frequency for each
            resonator, in Hz.
        diff_to_flag (npt.NDArray): The mimimum difference in tone and fitted frequency
            to flag for further inspection, in Hz.
    """

    def __init__(
        self,
        baseband_freqs: npt.NDArray,
        f_center: float,
        sweep_data: npt.NDArray,
        chanmask: npt.NDArray,
        tile_name: str,
        diff_to_flag: float = 3e3,
        filename: str | None = None,
        date: str | None = None,
        hour: str | None = None,
    ) -> None:
        """Initialize a LoSweepData object."""
        self.filename = convert_path(filename)
        self.date = date
        self.hour = hour

        self.data = sweep_data
        self.f_center = f_center  # Center frequency of the sweep in Hz
        self.detector_f = baseband_freqs[:] + f_center  # Frequencies in Hz
        self.freq = np.real(self.data[0, :, :])
        self.s21 = np.real(10.0 * np.log10(np.abs(self.data[1, :, :])))
        self.chanmask = chanmask
        self.resonator_data = [ResonatorData(self, i) for i in range(self.n_tones)]
        self.tile_name = tile_name

        self.fit_f0 = self.detector_f.copy()
        self.fit_qi = np.zeros(self.n_tones)
        self.fit_qc = np.zeros(self.n_tones)
        self.set_diff_to_flag(val=diff_to_flag)
        self._fitted = False
        self._plotted = False
        self._fit_canceled = False
        self._plot_canceled = False

    def set_diff_to_flag(self, val: float = 3e3):
        """Set the flagging threshold.

        Arguments:
            val (float): The minimumum difference to flag in Hz. (defaults to 3000.0)
        """
        # self.diff_to_flag = (val * 1e3 / 2e8) * self.tone_list
        self.diff_to_flag = np.abs(val / self.f_center * self.detector_f)

    @ensure_path(1)
    def save_new_tone_list(self, fname: Path):
        """Save the tone list to a numpy file."""
        path = fname.with_suffix('.npy')
        path.parent.mkdir(mode=PERMISSIONS_ALL_FULL, parents=True, exist_ok=True)
        path.touch(PERMISSIONS_ALL_FULL, exist_ok=True)
        np.save(fname, self.new_baseband_freqs)
        _logger.debug(f'LoSweepData saved new tone list to {path!s}')

    def save(self):
        """Save the LO Sweep to the current HDF5 file."""
        if self.filename is None:
            msg = (
                'No filename specified for this sweep. '
                'Use `save_as` to specify a filename.'
            )
            raise RuntimeWarning(msg)
        self.save_as(self.filename)

    @ensure_path(1)
    def save_as(self, fname: Path):
        """Save the LO Sweep to an HDF5 file."""
        path = fname.with_suffix('.h5')
        path.parent.mkdir(mode=PERMISSIONS_ALL_FULL, parents=True, exist_ok=True)
        path.touch(PERMISSIONS_ALL_FULL)
        with h5py.File(path, 'w') as fh:
            fh.attrs['f_center'] = self.f_center
            fh.attrs['tile_name'] = self.tile_name
            if self.date is not None:
                fh.attrs['date'] = self.date
            if self.hour is not None:
                fh.attrs['hour'] = self.hour
            fh.create_dataset('lo_sweep', data=self.data, dtype=np.complex128)
            fh.create_dataset(
                'baseband_freqs',
                data=np.real(self.detector_f - self.f_center),
                dtype=np.float64,
            )
            fh.create_dataset('chanmask', data=self.chanmask, dtype=np.int8)
            fh.create_dataset('fit_f0', data=self.fit_f0, dtype=np.float64)
            fh.create_dataset('fit_qi', data=self.fit_qi, dtype=np.float64)
            fh.create_dataset('fit_qc', data=self.fit_qc, dtype=np.float64)
        _logger.info(f'LoSweepData saved to {path!s}')

    @classmethod
    @ensure_path(1)
    def load(cls, path: Path) -> LoSweepData:
        """Load an LO sweep from an HDF5 file."""
        path = path.with_suffix('.h5')
        with h5py.File(path, 'r') as f:
            if 'global_data' in f or datetime.datetime.fromtimestamp(
                path.stat().st_mtime
            ) < datetime.datetime.strptime(NEW_LO_SWEEP_FORMAT_DATE, '%Y%m%d'):
                _logger.warning(
                    f'LO sweep file {path!s} is from before {NEW_LO_SWEEP_FORMAT_DATE}.'
                    ' Attempting to load with backwards compatibility.'
                )
                tone_list = f['global_data/baseband_freqs'][:]
                data = f['global_data/lo_sweep'][:]
                chanmask = f['global_data/chanmask'][:]
                fit_f0 = f['global_data/fit_f0'][:]
                fit_qi = f['global_data/fit_qi'][:]
                fit_qc = f['global_data/fit_qc'][:]
                if 'lo_freq' in f['global_data']:
                    f_center = f['global_data/lo_freq'][()]
                elif 'f_center' in f.attrs:
                    f_center = f.attrs['f_center']
                else:
                    raise ValueError('Unkown LO Sweep file format encountered.')
                tile_name = ''
                date = None
                hour = None
            else:
                tone_list = f['baseband_freqs'][:]
                data = f['lo_sweep'][:]
                chanmask = f['chanmask'][:]
                fit_f0 = f['fit_f0'][:]
                fit_qi = f['fit_qi'][:]
                fit_qc = f['fit_qc'][:]
                f_center = f.attrs['f_center']
                tile_name = f.attrs['tile_name']

                date = f.attrs.get('date', None)
                hour = f.attrs.get('hour', None)

        sweep = cls(
            tone_list,
            f_center,
            data,
            chanmask,
            tile_name,
            filename=path,
            date=date,
            hour=hour,
        )
        sweep.fit_f0 = fit_f0
        sweep.fit_qi = fit_qi
        sweep.fit_qc = fit_qc
        _logger.debug(f'Loaded LO sweep data from {path!s}')
        return sweep

    @property
    def difference(self) -> npt.NDArray:
        """The absolute difference of the fitted frequencies and the provided tones."""
        return np.abs(self.fit_f0 - self.detector_f)

    @property
    def n_tones(self) -> int:
        """The number of resonators."""
        return np.size(self.chanmask)

    @property
    def nfreq(self) -> int:
        """The number of frequency points in the sweep."""
        return np.size(self.freq[0, :])

    @property
    def n_good_tones(self) -> int:
        """The number of good resonators."""
        return np.size(self.onres_ind)

    @property
    def n_fits(self) -> int:
        """The number of fits to perform."""
        return np.size(self.non_offres_ind)

    @property
    def n_plots(self) -> int:
        """The number of plots to generate."""
        return self.n_tones

    @property
    def df(self) -> float:
        """The difference between two frequency data points, in Hz."""
        return self.freq[0, 1] - self.freq[0, 0]

    @property
    def onres_ind(self) -> npt.NDArray:
        """Indices of on-resonance tones."""
        return np.argwhere(self.chanmask == ChanmaskValue.ON_RESONANCE).flatten()

    @property
    def non_offres_ind(self) -> npt.NDArray:
        """Indices of non-off-resonance tones."""
        return np.argwhere(self.chanmask != ChanmaskValue.OFF_RESONANCE).flatten()

    @property
    def offres_ind(self) -> npt.NDArray:
        """Indices of off-resonance tones."""
        return np.argwhere(self.chanmask == ChanmaskValue.OFF_RESONANCE).flatten()

    @property
    def bad_ind(self) -> npt.NDArray:
        """Indices of bad resonances (i.e. negative chanmask values)."""
        return np.argwhere(self.chanmask < 0).flatten()

    @property
    def collided_ind(self) -> npt.NDArray:
        """Indices of collided resonances."""
        return np.argwhere(self.chanmask == ChanmaskValue.COLLIDED).flatten()

    @property
    def double_ind(self) -> npt.NDArray:
        """Indices of double resonances."""
        return np.argwhere(self.chanmask == ChanmaskValue.DOUBLE_RESONANCE).flatten()

    @property
    def low_response_ind(self) -> npt.NDArray:
        """Indices of resonances with a low response."""
        return np.argwhere(self.chanmask == ChanmaskValue.LOW_RESPONSE).flatten()

    @property
    def misc_bad_ind(self) -> npt.NDArray:
        """Indices of bad resonances not marked otherwise."""
        return np.argwhere(self.chanmask == ChanmaskValue.MISC_BAD).flatten()

    @property
    def data_I(self) -> npt.NDArray:
        """The real part of the data."""
        return np.real(self.data[1, ...])

    @property
    def data_Q(self) -> npt.NDArray:
        """The imaginary part of the data."""
        return np.imag(self.data[1, ...])

    @property
    def flagged(self) -> npt.NDArray:
        """The indices of the resonators which are flagged."""
        return np.argwhere(np.abs(self.difference) > self.diff_to_flag)

    @property
    def new_baseband_freqs(self) -> npt.NDArray:
        """The new base band frequencies, based on the fit."""
        return self.fit_f0 - self.f_center

    @property
    def baseband_freqs(self) -> npt.NDArray:
        """The baseband frequencies used during the LO sweep."""
        return self.detector_f - self.f_center

    def was_fitted(self) -> bool:
        """Whether the sweep's fitting was completed."""
        return self._fitted

    def fitting_canceled(self) -> bool:
        """Whether the sweep's fitting was canceled before completion."""
        return self._fit_canceled

    def was_plotted(self) -> bool:
        """Whether the sweep's plotting was completed."""
        return self._plotted

    def plotting_canceled(self) -> bool:
        """Whether the sweep's plotting was canceled before completion."""
        return self._plot_canceled

    def cancel_fit(self):
        """Cancel fitting resonances."""
        self._fit_canceled = True

    def cancel_plot(self):
        """Cancel plotting of this sweep."""
        self._plot_canceled = True

    def fit(self, callback: Callable | None = None, max_workers: int = 4):
        """Perform a fit to determine the resoncance frequencies of each resonator."""
        self._fitted = False
        self._fit_canceled = False
        _logger.debug('Fitting LO sweep results...')
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            res = executor.map(
                simple_derivative_fits,
                (self.df for _ in range(self.non_offres_ind.size)),
                self.freq[self.non_offres_ind, :],
                self.detector_f[self.non_offres_ind],
                self.s21[self.non_offres_ind, :],
            )
            for i, f0 in enumerate(res):
                if self._fit_canceled:
                    return
                i_res = self.non_offres_ind[i]
                self.fit_f0[i_res] = f0
                self.fit_qc[i_res] = 0.0
                self.fit_qi[i_res] = 0.0
                if callback is not None:
                    callback()

        self._fitted = True

    def plot(
        self,
        ncols: int = DEFAULT_NCOLS,
        callback: Callable | None = None,
        fig: Figure = None,
    ) -> Figure:
        """Plot the results of fitting the LO sweep.

        Arguments:
            ncols (int, optional): The number of columns to use in the figure. The
                figure will have one inch width for each column.
            callback (Callable, optional): Callback function to call after every plot is
                generated. Defaults to None.
            fig (Figure, optional): The figure to plot to. Will create a new figure if
                set to None. Defaults to None

        Returns:
            (Figure): The generated figure showing the plot for each resonator.
        """
        self._plotted = False
        self._plot_canceled = False

        # Setup for plots
        if fig is None:
            nrows = int(np.ceil(self.n_tones / ncols))
            fig = plt.figure(figsize=(ncols, nrows), dpi=100)
            for i in range(1, self.n_tones + 1):
                fig.add_subplot(nrows, ncols, i, aspect='equal', xticks=[], yticks=[])
        axes = fig.axes

        # Make this wrapper so `parallel_plot` can be canceled
        def callback_wrapper():
            if self._plot_canceled:
                raise InterruptedError('Plotting Canceled')
            if callback is not None:
                callback()

        try:
            parallel_plot(
                fig,
                axes,
                create_resonator_mini_plot,
                np.arange(self.n_tones),
                self.freq[: self.n_tones],
                self.s21[: self.n_tones],
                self.fit_f0[: self.n_tones],
                self.chanmask,
                np.isin(np.arange(self.n_tones), self.flagged[: self.n_tones]),
                callback=callback_wrapper,
            )
        except InterruptedError:
            return None

        self._plotted = True
        return fig

    def freq_direction(
        self, fit_order: int = 3, deriv_length: int = 5
    ) -> tuple[npt.NDArray, npt.NDArray, npt.NDArray]:
        """Compute dIQ/df and the proper conversion factors from IQ to freq/diss."""
        dIQ_df = np.zeros((2, self.n_tones))
        mid_ind = self.nfreq // 2
        edge_indices = [mid_ind - deriv_length, mid_ind + deriv_length + 1]
        ind_val = np.arange(edge_indices[0], edge_indices[1])
        freq_val = self.freq[:, ind_val] - self.detector_f[:, np.newaxis]

        for i_tone in range(self.n_tones):
            fit_I = Polynomial.fit(
                freq_val[i_tone],
                self.data_I[i_tone, edge_indices[0] : edge_indices[1]],
                fit_order,
            )
            fit_I_deriv = fit_I.deriv()
            dIQ_df[0, i_tone] = fit_I_deriv(freq_val[i_tone, deriv_length])
            fit_Q = Polynomial.fit(
                freq_val[i_tone],
                self.data_Q[i_tone, edge_indices[0] : edge_indices[1]],
                fit_order,
            )
            fit_Q_deriv = fit_Q.deriv()
            dIQ_df[1, i_tone] = fit_Q_deriv(freq_val[i_tone, deriv_length])

        # Q in y direction, I in x direction
        # NOTE: This is the angle (counter-clockwise) from the I-axis to the freq-axis
        # Negative because we're rotating the coordinate axes, not the point
        rotation_angle = -np.atan2(dIQ_df[1, :], dIQ_df[0, :])

        # For a fixed readout tone, a positive shift in the resonance freq appears
        # as a perceived positive shift in the I/Q data, which thus necessitates the
        # positive sign
        adc_units_to_hz = np.sqrt((dIQ_df[0]) ** 2 + (dIQ_df[1]) ** 2)
        with np.printoptions(threshold=20):
            _logger.debug(
                f'Computed frequency direction:\n\ttheta = {rotation_angle}\n\t'
                'adc_units_to_hz = {adc_units_to_hz}'
            )
        return rotation_angle, adc_units_to_hz, dIQ_df

    def plot_full_trace(
        self, fig: Figure = None, callback: Callable | None = None
    ) -> Figure | None:
        """Plot the full trace of the LO sweep in one axes."""
        # Only return if we're creating a new figure
        if fig is None:
            fig, ax = plt.subplots(figsize=(10, 6))

        ax = fig.add_subplot() if len(fig.axes) == 0 else fig.axes[0]

        ax.set_xlabel('Frequency (MHz)')
        ax.set_ylabel(r'$|S_{21}|$')
        ax.xaxis.set_major_formatter(mHz_axis_formatter)
        ax.format_coord = mHz_coordinate_formatter

        for i_tone in range(self.n_tones):
            if self._plot_canceled:
                return None
            ax.plot(self.freq[i_tone], self.s21[i_tone], color='blue')
            if callback is not None:
                callback()

        return fig

    def reset_stop_signals(self):
        """Reset all of the stop signals."""
        self._fit_canceled = False
        self._fitted = False
        self._plot_canceled = False
        self._plotted = False

    def plot_blind_sweep(
        self, f0: npt.NDArray, fig: Figure = None, callback: Callable | None = None
    ) -> Figure:
        """Plot blind sweep results."""
        self.reset_stop_signals()
        fig = self.plot_full_trace(fig=fig, callback=callback)
        if self._plot_canceled:
            return None
        ax = fig.axes[0]
        for resonance in f0:
            ax.axvline(resonance, linestyle='-', color='red')

        custom_lines = [
            Line2D([0], [0], color='blue', linestyle='-'),
            Line2D([0], [0], color='red', linestyle='-'),
        ]

        custom_labels = [r'$S_{21}$', 'New Resonances']
        fig.legend(
            custom_lines,
            custom_labels,
            loc='lower center',
            bbox_to_anchor=(0.5, 0.0),
            bbox_transform=fig.transFigure,
            ncol=2,
        )
        fig.tight_layout(rect=[0, 0.05, 1, 1])

        self._plotted = True
        return fig

    def find_resonances(
        self,
        min_resonance_depth_dB: float = 0.2,
        spacing_threshold_Hz: float = 3e3,
        min_samples_per_resonance: float = 2,
        max_noise_fluctuation_dB: float = 0.05,
        baseline_percentile: float = 50,
    ) -> tuple[npt.NDArray, npt.NDArray]:
        """Find resonances in a blind sweep."""
        rf = ResonatorFinder(self.data, self.f_center, self.df)
        res_freq, res_depth = rf.find_resonators(
            min_resonance_depth_dB=min_resonance_depth_dB,
            spacing_threshold_Hz=spacing_threshold_Hz,
            min_samples_per_resonance=min_samples_per_resonance,
            max_noise_fluctuation_dB=max_noise_fluctuation_dB,
            baseline_percentile=baseline_percentile,
        )
        return res_freq, res_depth

    def plot_new_resonances(
        self,
        f0: npt.NDArray,
        old_f0: npt.NDArray | None = None,
        nrows: int = 4,
        ncols: int = 3,
        tile_name: str = 'blind_sweep',
        savefile: str | None = None,
        callback: Callable | None = None,
        n_workers: int | None = None,
    ):
        """Plot the new resonances and surrounding S21 in a PDF.

        If it is cancelled, then the PDF isn't saved and an existing one is kept.

        Arguments:
            f0 (npt.NDArray): The new resonance frequencies, in Hz.
            old_f0 (npt.NDArray, optional): Previous resonance frequencies to compare
                to, in Hz. Defaults to None.
            nrows (int, optional): Number of rows of plots on each page. Defaults to 4.
            ncols (int, optional): Number of columns of plots on each page. Defaults
                to 3.
            tile_name (str, optional): Name of the tile, used for the default filename.
            savefile (str, optional): Where to save the PDF. Defaults to None, which
                uses the name of the tile.
            callback (Callable, optional): Function to call once for each tone that has
                been plotted. Defaults to None.
            n_workers (int, optional): The most processes to use. Each one uses a few
                hundred MB of memory. Defaults to None, which uses up to 8.
        """
        self.reset_stop_signals()
        if savefile is None:
            savefile = f'{tile_name}_new_tones.pdf'
        tones_per_group = nrows * ncols * NEW_RESONANCE_PAGES_PER_GROUP
        groups = [
            _NewResonancePages(
                freq=self.freq[tones],
                s21=self.s21[tones],
                first_tone=tones.start,
                f0=f0,
                old_f0=old_f0,
                nrows=nrows,
                ncols=ncols,
            )
            for tones in split_into_slices(self.n_tones, tones_per_group)
        ]
        try:
            save_pdf_pages(
                savefile,
                groups,
                n_workers=n_workers,
                context=_SweepPlotContext(
                    self, self.n_tones, tones_per_group, callback
                ),
                label='Plotting new resonances...',
            )
        except TaskCancelled:
            _logger.debug('Canceled before finishing plotting new resonances.')
            return
        self._plotted = True

    def generate_new_params_file(
        self,
        tile_name: str,
        old_params: RFSoCParameters | None = None,
        plot: bool = False,
    ):
        """Create a new parameters file from blind sweep results."""
        f0, _ = self.find_resonances()
        if plot:
            old_f0 = None
            if old_params is not None:
                old_f0 = old_params.detector_f[:]
            self.plot_new_resonances(f0, old_f0, tile_name=tile_name)

        with RFSoCParameters.new_file(tile_name, f0.size) as params:
            params.baseband_freqs[:] = f0 - self.f_center
            params.f_center = self.f_center

    @ensure_path(1)
    def append_to_TOD(self, file: Path):
        """Append this LO sweep to a TOD file."""
        rdf = RawDataFile(file, 'a')
        rdf.fh.create_dataset('/global_data/lo_sweep', data=self.data)
        rdf.fh.attrs['has_lo_sweep'] = True
        rdf.close()

    @classmethod
    def load_most_recent(
        cls,
        tile_name: str,
        high_res: bool = True,
        date: str = 'today',
        data_dir: str = DEFAULT_DATA_DIRECTORY,
    ) -> LoSweepData | None:
        """Load the most recent LO sweep for the specified tile.

        Arguments:
            tile_name (str): The name of the tile to find sweep files for.
            high_res (bool, optional): Whether to look for high-resolution sweeps only.
                Defaults to True.
            date (str, optional): The date to search for the sweep. Should be in YYMMDD
                format, or 'today' to search using the current date. Defaults to
                'today'.
            data_dir (str, optional): The directory data is being stored in. Defaults to
                '/data'.

        Returns:
            (LoSweepData | None): The most recent LO sweep. `None` if no files matching
                the search critera were found.
        """
        yymmdd = get_yymmdd() if date == 'today' else date
        date_folder = Path(data_dir) / yymmdd
        search_string = (
            f'{yymmdd}*{tile_name}_LO_Sweep_*{"_high_res*" if high_res else ""}'
        )
        if date_folder.exists():
            sweeps = sorted(date_folder.glob(search_string))
            if len(sweeps) > 0:
                last_sweep = sweeps[-1]
                return cls.load(last_sweep)
        return None


class CompositeSweep[CompositeSweepDataType: 'CompositeSweepData']:
    """Class for a sweep consisting of multiple LO sweeps."""

    sweep_type = ''

    def __init__(
        self,
        rfsoc: RFSoCWrapper,
        chan: int,
        tone_shift: float,
        freq_step: float,
        full_span: float,
        savefile: Path | None = None,
        filename_suffix: str = '',
        date: str | None = None,
        hour: str | None = None,
        mkdir: bool = False,
        **kwargs,
    ):
        """Initialize a CompositeSweep."""
        self.rfsoc = rfsoc
        self.chan = chan

        if date is None:
            date = get_yymmdd()
        self.date = date

        if hour is None:
            hour = get_current_lo_sweep_hour_string()
        self.hour = hour

        if savefile is None:
            savefile = get_sweep_filename(
                sweep_type=self.sweep_type,
                tile_name=self.tile_name,
                suffix=filename_suffix,
                date=self.date,
                hour=self.hour,
                mkdir=mkdir,
            )
        self.savefile = savefile

        self.tone_shift = tone_shift
        self.freq_step = freq_step
        self.full_span = full_span

        self.bb_freqs = rfsoc.get_tone_list(chan)[0]
        self.f_center = rfsoc.get_frequency(chan)

        self.params = kwargs

        self._data = []
        self._sweeps = []
        self._processed = False
        self._canceled = False

    def was_processed(self) -> bool:
        """Whether the sweep has been processed."""
        return self._processed

    def was_canceled(self) -> bool:
        """Whether the sweep has been canceled."""
        return self._canceled

    @property
    def tile_name(self) -> str:
        """The name of the tile this sweep was performed on."""
        return self.rfsoc.get_tile_name(self.chan)

    @property
    def rfchan(self) -> Rfchan:
        """The Rfchan for this sweep's tile."""
        return self.rfsoc.get_channel(self.chan)

    @property
    def data(self) -> CompositeSweepDataType:
        """The results of this sweep."""
        if self._data is None:
            raise RuntimeWarning(
                f'Attempting to access nonexistant data of a {self.sweep_type} sweep. '
                f'Has the sweep been run yet?'
            )
        return self._data

    @property
    def n_sweeps(self) -> int:
        """Number of sweeps this sweep is comprised of."""
        return len(self._sweeps)

    @property
    def n_steps(self) -> int:
        """Total number of steps in the sweep."""
        return sum(sweep.n_steps for sweep in self._sweeps)

    def cancel(self):
        """Cancel the sweep."""
        self._canceled = True
        for sweep in self._sweeps:
            sweep.cancel()

    def _setup_sweeps(self):
        """Setup component sweeps before running."""
        raise NotImplementedError

    def _between_sweep_callback(self, i_sweep: int, sweep: LoSweep):
        """Function to call between each component sweep."""
        raise NotImplementedError

    def _end_sweeps_callback(self):
        """Function to call after all component sweeps are done.

        Intended for cleanup (e.g. resetting the attenuation after a power sweep).
        """
        raise NotImplementedError

    def save_sweeps(self, data: list[LoSweepData]):
        """Save the sweep results to the corresponding CompositeSweepData.

        All subclasses MUST store the resuting object t oattribute `self._data`.
        """
        raise NotImplementedError

    def run_sweep(self, callback: Callable | None = None) -> ...:
        """Run the CompositeSweep."""
        data = []
        try:
            for i_sweep, sweep in enumerate(self._sweeps):
                if self._canceled:
                    data = None
                    break
                self._between_sweep_callback(i_sweep, sweep)

                this_sweep_data = sweep.run_sweep(callback=callback, save=False)
                if self._canceled:
                    data = None
                    break
                data.append(this_sweep_data)

            if data is None:
                _logger.info('Sweep canceled. Exiting...')
                self._data = None
            else:
                self.save_sweeps(data)
        except Exception:
            _logger.exception('Exception encountered during sweep. Canceling...')
            self._data = None
            self.cancel()
            return
        finally:
            # Make sure the cleanup is always run afterwards
            self._end_sweeps_callback()

        self._processed = True


class CompositeSweepData:
    """Class for storing the data from a CompositeSweep."""

    sweep_type = ''

    def __init__(
        self,
        bb_freqs: npt.NDArray,
        f_center: float,
        sweeps: list[LoSweepData],
        filename: Path | None = None,
        date: str | None = None,
        hour: str | None = None,
    ):
        """Initialize a CompositeSweepData."""
        self.filename = convert_path(filename)
        self.date = date
        self.hour = hour

        self.f_center = f_center
        self.bb_freqs = bb_freqs
        self.sweeps = sweeps
        self._fit_f0 = np.zeros(self.n_tones)

        # Signals for fitting and plotting
        self._fitted = False
        self._plotted = False
        self._fit_canceled = False
        self._plot_canceled = False

    def reset_stop_signals(self):
        """Reset all of the stop signals."""
        self._fit_canceled = False
        self._fitted = False
        self._plot_canceled = False
        self._plotted = False

    def reset_fit_stop_signals(self):
        """Reset all of the fitting-related stop signals."""
        self._fit_canceled = False
        self._fitted = False

    def reset_plot_stop_signals(self):
        """Reset all of the plotting-related stop signals."""
        self._plot_canceled = False
        self._plotted = False

    @property
    def chanmask(self) -> npt.NDArray:
        """The chanmask used during the sweep."""
        return self.sweeps[0].chanmask

    @property
    def onres_ind(self) -> npt.NDArray:
        """Indices of on-resonance tones."""
        return np.argwhere(self.chanmask == ChanmaskValue.ON_RESONANCE).flatten()

    @property
    def offres_ind(self) -> npt.NDArray:
        """Indices of off-resonance tones."""
        return np.argwhere(self.chanmask == ChanmaskValue.OFF_RESONANCE).flatten()

    @property
    def bad_ind(self) -> npt.NDArray:
        """Indices of bad resonances (i.e. negative chanmask values)."""
        return np.argwhere(self.chanmask < 0).flatten()

    @property
    def collided_ind(self) -> npt.NDArray:
        """Indices of collided resonances."""
        return np.argwhere(self.chanmask == ChanmaskValue.COLLIDED).flatten()

    @property
    def double_ind(self) -> npt.NDArray:
        """Indices of double resonances."""
        return np.argwhere(self.chanmask == ChanmaskValue.DOUBLE_RESONANCE).flatten()

    @property
    def low_response_ind(self) -> npt.NDArray:
        """Indices of resonances with a low response."""
        return np.argwhere(self.chanmask == ChanmaskValue.LOW_RESPONSE).flatten()

    @property
    def misc_bad_ind(self) -> npt.NDArray:
        """Indices of bad resonances not marked otherwise."""
        return np.argwhere(self.chanmask == ChanmaskValue.MISC_BAD).flatten()

    @property
    def combined_sweep_array(self) -> npt.NDArray:
        """The LO sweep data from each LO sweep as one array.

        Resulting array will have shape (N_sweeps, 2, N_tones, N_samples).
        """
        return np.stack([sweep.data for sweep in self.sweeps], axis=0)

    @property
    def n_tones(self) -> int:
        """The number of resonators."""
        return self.sweeps[0].n_tones

    @property
    def n_sweeps(self) -> int:
        """The number of component sweeps."""
        return len(self.sweeps)

    @property
    def tile_name(self) -> str:
        """The name of the tile this sweep was performed on."""
        return self.sweeps[0].tile_name

    @property
    def detector_f(self) -> npt.NDArray:
        """The frequencies of eahc tone."""
        return self.bb_freqs + self.f_center

    def fit_f0(self, callback: Callable | None = None):
        """Fit f0 for each sweep in this sweep."""
        with ThreadPoolExecutor() as executor:
            executor.map(LoSweepData.fit, self.sweeps, [callback] * len(self.sweeps))
        self.get_fit_f0()

    def get_fit_f0(self) -> npt.NDArray:
        """Compile fit_f0 from each component sweep into one array."""
        fit_f0 = np.stack([sweep.fit_f0 for sweep in self.sweeps], axis=0)
        self._fit_f0 = fit_f0
        return fit_f0

    @property
    def n_fits(self) -> int:
        """The number of fits to perform for each sweep."""
        return sum(sweep.n_fits for sweep in self.sweeps)

    def was_fitted(self) -> bool:
        """Whether the sweep's fitting was completed."""
        return self._fitted

    def fitting_canceled(self) -> bool:
        """Whether the sweep's fitting was canceled before completion."""
        return self._fit_canceled

    def fit(self, callback: Callable | None = None):
        """Fit each sweep in this sweep."""
        raise NotImplementedError

    def cancel_fit(self):
        """Cancel the fit for each sweep in this sweep."""
        for sweep in self.sweeps:
            sweep.cancel_fit()
        self._fit_canceled = True

    @property
    def n_plots(self) -> int:
        """The number of plots to generate."""
        raise NotImplementedError

    def was_plotted(self) -> bool:
        """Whether the sweep's plotting was completed."""
        return self._plotted

    def plotting_canceled(self) -> bool:
        """Whether the sweep's plotting was canceled before completion."""
        return self._plot_canceled

    def plot(self, callback: Callable | None = None):
        """Plot the results of the sweep."""
        raise NotImplementedError

    def cancel_plot(self):
        """Cancel the plotting for each sweep in this sweep."""
        for sweep in self.sweeps:
            sweep.cancel_plot()
        self._plot_canceled = True

    def save(self):
        """Save the sweep to the current HDF5 file."""
        if self.filename is None:
            raise RuntimeWarning(
                'No filename specified for this sweep. '
                'Use `save_as` to specify a filename.'
            )
        self.save_as(self.filename)

    @ensure_path(1)
    def save_as(self, fname: Path):
        """Save the sweep to an HDF5 file."""
        path = fname.with_suffix('.h5')
        path.parent.mkdir(mode=PERMISSIONS_ALL_FULL, parents=True, exist_ok=True)
        path.touch(PERMISSIONS_ALL_FULL)
        with h5py.File(path, 'w') as fh:
            fh.attrs['f_center'] = self.f_center
            fh.attrs['tile_name'] = self.tile_name
            if self.date is not None:
                fh.attrs['date'] = self.date
            if self.hour is not None:
                fh.attrs['hour'] = self.hour
            fh.create_dataset(
                'sweeps', data=self.combined_sweep_array, dtype=np.complex128
            )
            fh.create_dataset('baseband_freqs', data=self.bb_freqs, dtype=np.float64)
            fh.create_dataset('chanmask', data=self.chanmask, dtype=np.int8)
            fh.create_dataset('fit_f0', data=self._fit_f0, dtype=np.float64)
        self.filename = path

    @classmethod
    @ensure_path(1)
    def load(cls, fname: Path) -> CompositeSweepData:
        """Load a sweep from an HDF5 file."""
        raise NotImplementedError


def power_sweep_fit_function(x: npt.NDArray, amp: float, cutoff: float):
    """Optimization target for determining optimal readout powers."""
    vals = amp * (cutoff - x)
    vals[x <= cutoff] = 0
    return vals


@dataclass
class _ReadoutPowerPages:
    """Pages with the fit of the optimal readout power of each tone.

    Drawn in another process.
    """

    tones: npt.NDArray
    detector_f: npt.NDArray  # Each of the following arrays has one row for each tone
    good_powers_mask: npt.NDArray  # N_tones x N_powers
    df: npt.NDArray  # N_tones x N_powers
    non_linear_slope: npt.NDArray
    power_level_non_linear: npt.NDArray
    power_levels: npt.NDArray  # N_powers
    nrows: int
    ncols: int

    def draw(self) -> Iterator[Figure]:
        """Yield the figure for each page."""
        for page in split_into_slices(len(self.tones), self.nrows * self.ncols):
            yield self._draw_page(page)

    def _draw_page(self, page: slice) -> Figure:
        """Draw the tones on one page."""
        fig = Figure(figsize=(self.nrows * 4, self.ncols * 4))
        axes = fig.subplots(self.nrows, self.ncols, squeeze=False).flatten()
        for i, ax in zip(range(page.start, page.stop), axes, strict=False):
            this_good_power_mask = self.good_powers_mask[i]
            this_power_levels = self.power_levels[this_good_power_mask]
            this_df = self.df[i, this_good_power_mask]
            ax.set_title(rf'Tone {self.tones[i]} ($f_0$ = {self.detector_f[i]})')
            ax.scatter(this_power_levels, this_df, c='orange', marker='x')
            ax.plot(
                this_power_levels,
                power_sweep_fit_function(
                    this_power_levels,
                    self.non_linear_slope[i],
                    self.power_level_non_linear[i],
                ),
                color='blue',
            )
            ax.axvline(self.power_level_non_linear[i], color='red')
            ax.set_xlabel('Power Level (dB)')
            ax.set_ylabel('df0 / f0')

        custom_lines = [
            Line2D([0], [0], color='orange', linestyle='-'),
            Line2D([0], [0], color='blue', linestyle='-'),
            Line2D([0], [0], color='red', linestyle='-'),
        ]
        custom_labels = ['df', 'Fit', 'Max Readout Power']
        fig.legend(
            custom_lines,
            custom_labels,
            loc='lower center',
            bbox_to_anchor=(0.5, 0.0),
            bbox_transform=fig.transFigure,
            ncol=3,
        )
        fig.tight_layout(rect=[0, 0.05, 1, 1])
        # tight_layout leaves a placeholder that makes savefig draw everything twice
        fig.set_layout_engine(None)
        return fig


class PowerSweepData(CompositeSweepData):
    """Class for storing the results of a PowerSweep."""

    def __init__(
        self,
        bb_freqs: npt.NDArray,
        f_center: float,
        sweeps: list[LoSweepData],
        power_levels: npt.NDArray,
        rfin: float,
        rfout: float,
        filename: Path | None = None,
        date: str | None = None,
        hour: str | None = None,
    ):
        """Initialize a PowerSweepData."""
        super().__init__(
            bb_freqs=bb_freqs,
            f_center=f_center,
            sweeps=sweeps,
            filename=filename,
            date=date,
            hour=hour,
        )
        self.power_levels = np.array(power_levels)
        self.rfin = rfin
        self.rfout = rfout

        self._fitted = False
        self._power_level_non_linear = None
        self._non_linear_slope = None
        self._df = None
        self._good_powers_mask = None

    @ensure_path(1)
    def save_as(self, fname: Path):
        """Save the power sweep to an HDF5 file."""
        path = fname.with_suffix('.h5')
        super().save_as(path)
        with h5py.File(path, 'a') as fh:
            fh.attrs['rfin'] = self.rfin
            fh.attrs['rfout'] = self.rfout
            fh.create_dataset('power_levels', data=self.power_levels, dtype=np.float64)
            if self._fitted:
                fit_group = fh.create_group('power_fit')
                fit_group.create_dataset(
                    'power_level_non_linear',
                    data=self._power_level_non_linear,
                )
                fit_group.create_dataset(
                    'non_linear_slope',
                    data=self._non_linear_slope,
                )
                fit_group.create_dataset(
                    'df',
                    data=self._df,
                )
                fit_group.create_dataset(
                    'good_powers_mask',
                    data=self._good_powers_mask,
                )
        _logger.info(f'PowerSweepData saved to {path!s}')

    @classmethod
    @ensure_path(1)
    @typing.override
    def load(cls, fname: Path) -> PowerSweepData:
        with h5py.File(fname, 'r') as fh:
            f_center = fh.attrs['f_center']
            tile_name = fh.attrs['tile_name']
            sweep_data = fh['sweeps'][:]
            bb_freqs = fh['baseband_freqs'][:]
            chanmask = fh['chanmask'][:]
            fit_f0 = fh['fit_f0'][:]

            # Fields specific to power sweeps
            rfin = fh.attrs['rfin']
            rfout = fh.attrs['rfout']
            power_levels = fh['power_levels'][:]
            date = fh.attrs.get('date', None)
            hour = fh.attrs.get('hour', None)
            if 'power_fit' in fh:
                fitted = True
                power_level_non_linear = fh['power_fit/power_level_non_linear'][:]
                non_linear_slope = fh['power_fit/non_linear_slope'][:]
                df = fh['power_fit/df'][:]
                good_powers_mask = fh['power_fit/good_powers_mask'][:]
            else:
                fitted = False

        sweeps = []
        for this_fit_f0, arr in zip(fit_f0, sweep_data, strict=False):
            sweep = LoSweepData(bb_freqs, f_center, arr, chanmask, tile_name)
            sweep.fit_f0[:] = this_fit_f0
            sweeps.append(sweep)

        power_sweep = cls(
            bb_freqs,
            f_center,
            sweeps,
            power_levels,
            rfin,
            rfout,
            filename=fname,
            date=date,
            hour=hour,
        )
        power_sweep.get_fit_f0()
        if fitted:
            power_sweep._power_level_non_linear = power_level_non_linear
            power_sweep._non_linear_slope = non_linear_slope
            power_sweep._df = df
            power_sweep._good_powers_mask = good_powers_mask
            power_sweep._fitted = True

        return power_sweep

    @property
    def n_fits(self) -> int:
        """The number of fits to perform for the power sweep."""
        return super().n_fits + self.onres_ind.size

    @property
    def max_readout_power(self) -> npt.NDArray | None:
        """Return the relative maximum power level for each tone."""
        if self._power_level_non_linear is not None:
            return self._power_level_non_linear - np.max(self._power_level_non_linear)
        return None

    def fit(self, callback: Callable | None = None):
        """Fit the power sweep data to determine the optimal readout powers."""
        _logger.debug('Fitting PowerSweepData...')
        super().fit_f0(callback=callback)  # Must find f0 first
        self.find_optimal_readout_power(callback=callback)
        self._fitted = True

    def find_optimal_readout_power(
        self,
        baseline_percentage: float = 0.33,
        bad_power_cutoff_percentile: float = 0.75,
        max_power_deviation_from_median_dB: float = 5,
        callback: Callable | None = None,
    ):
        """Determine the optimal readout powers for all on-resonance tones."""
        _logger.debug('Finding optimal readout power...')
        self._fitted = False
        self._fit_canceled = False

        f0_data = self._fit_f0[:]
        power_levels = self.power_levels[:]
        n_powers = power_levels.size

        sorted_data_ind = np.argsort(power_levels)
        power_levels = power_levels[sorted_data_ind]
        f0_data = f0_data[sorted_data_ind, :]

        # Final data products
        good_powers_mask = np.ones((self.n_tones, n_powers), dtype=bool)
        df = np.zeros((self.n_tones, n_powers), dtype=float)
        power_level_non_linear = np.zeros(self.n_tones)
        non_linear_slope = np.zeros(self.n_tones)

        defaults = []  # resonators that needed to use default values
        for i_res in self.onres_ind:
            if self._fit_canceled:
                return None

            # First let's remove f0 values that are invalid at high power
            this_power_level = power_levels[:]
            this_df = (f0_data[:, i_res] - f0_data[0, i_res]) / f0_data[0, i_res]
            median_baseline = np.median(
                this_df[: int(self.n_sweeps * baseline_percentage)]
            )
            this_df -= median_baseline
            this_deriv = np.diff(this_df)
            df[i_res, :] = this_df

            # Only look at the f0 values at the highest 25% of powers
            bad_power_indices = np.argwhere(this_deriv > 0).flatten()
            valid_bad = np.argwhere(
                bad_power_indices >= bad_power_cutoff_percentile * self.n_sweeps
            ).flatten()
            bad_power_indices = bad_power_indices[valid_bad]

            if np.size(bad_power_indices) > 0:
                stop_index = np.min(bad_power_indices)
                this_power_level = this_power_level[:stop_index]
                this_df = this_df[:stop_index]
                good_powers_mask[i_res, stop_index:] = 0

            nominal_non_linear_db = np.median(this_power_level)

            try:
                popt, _ = curve_fit(
                    power_sweep_fit_function,
                    this_power_level,
                    this_df,
                    p0=(
                        POWER_SWEEP_FRACTIONAL_FREQ_SHIFT,
                        nominal_non_linear_db,
                    ),
                )
                non_linear_slope[i_res] = popt[0]
                power_level_non_linear[i_res] = popt[1]
            except (RuntimeError, ValueError):
                defaults.append(int(i_res))
                non_linear_slope[i_res] = POWER_SWEEP_FRACTIONAL_FREQ_SHIFT
                power_level_non_linear[i_res] = POWER_SWEEP_NOMINAL_NON_LINEAR_POWER_DB
            if callback is not None:
                callback()

        if len(defaults) > 0:
            _logger.warning(
                f'The following tones were unable to fit properly, '
                f'and have default values: {defaults}'
            )

        with np.errstate(divide='ignore', invalid='ignore'):
            med = np.median(power_level_non_linear)
            bad_ind = np.argwhere(
                np.abs(power_level_non_linear - med)
                > max_power_deviation_from_median_dB
            ).flatten()
            power_level_non_linear[bad_ind] = med

            power_level_non_linear[self.offres_ind] = med  # Set off-resonance to median
            negative_ind = np.argwhere(non_linear_slope < 0).flatten()
            power_level_non_linear[negative_ind] = med

            max_readout_power = power_level_non_linear - np.max(power_level_non_linear)

        # Assign values of final data products
        self._power_level_non_linear = power_level_non_linear
        self._non_linear_slope = non_linear_slope
        self._df = df
        self._good_powers_mask = good_powers_mask

        _logger.debug('Finished finding optimal readout powers.')
        self._fitted = True
        return max_readout_power

    @property
    def n_plots(self) -> int:
        """The number of plots to make for the power sweep.

        Number of on-resonance tones + 1 for the summary histogram.
        """
        return self.onres_ind.size + 1

    def plot(self, callback: Callable | None = None):
        """Plot the power sweep data."""
        self.plot_optimal_readout_powers(callback=callback)

    def plot_optimal_readout_powers(
        self,
        pdf_filename: str | None = None,
        nrows: int = 4,
        ncols: int = 3,
        callback: Callable | None = None,
        n_workers: int | None = None,
    ):
        """Plot the optimal readout powers for each on-resonance tone.

        The first page has the distribution of the optimal readout powers. If it is
        cancelled, then the PDF isn't saved and an existing one is kept.

        Arguments:
            pdf_filename (str, optional): Where to save the PDF. Defaults to None, which
                uses the name of the sweep's file, or else the name of the tile.
            nrows (int, optional): Number of rows of plots on each page. Defaults to 4.
            ncols (int, optional): Number of columns of plots on each page. Defaults
                to 3.
            callback (Callable, optional): Function to call once for each tone that has
                been plotted, and once for the histogram. Defaults to None.
            n_workers (int, optional): The most processes to use. Each one uses a few
                hundred MB of memory. Defaults to None, which uses up to 8.
        """
        if not self._fitted:
            raise ValueError(
                'Cannot plot optimal readout powers. Has the sweep been fitted?'
            )
        _logger.info('Generating optimal readout power plots...')
        self._plotted = False
        self._plot_canceled = False
        if pdf_filename is None:
            if self.filename is not None:
                pdf_filename = self.filename.with_suffix('.pdf')
            else:
                pdf_filename = f'{self.tile_name}_optimal_readout_powers.pdf'

        onres_ind = self.onres_ind
        tones_per_group = nrows * ncols * READOUT_POWER_PAGES_PER_GROUP
        groups = []
        for group in split_into_slices(onres_ind.size, tones_per_group):
            tones = onres_ind[group]
            groups.append(
                _ReadoutPowerPages(
                    tones=tones,
                    detector_f=self.detector_f[tones],
                    good_powers_mask=self._good_powers_mask[tones],
                    df=self._df[tones],
                    non_linear_slope=self._non_linear_slope[tones],
                    power_level_non_linear=self._power_level_non_linear[tones],
                    power_levels=self.power_levels,
                    nrows=nrows,
                    ncols=ncols,
                )
            )
        histogram = self._plot_readout_power_histogram()
        if callback is not None:
            callback()
        try:
            save_pdf_pages(
                pdf_filename,
                groups,
                summary=[histogram],
                n_workers=n_workers,
                context=_SweepPlotContext(
                    self, onres_ind.size, tones_per_group, callback
                ),
                label='Plotting optimal readout powers...',
            )
        except TaskCancelled:
            _logger.debug('Canceled before finishing plotting optimal readut powers.')
            return

        _logger.debug('Finished plotting optimal readut powers.')
        self._plotted = True

    def _plot_readout_power_histogram(self) -> Figure:
        """Plot the distribution of optimal readout powers."""
        counts, bins = np.histogram(
            self._power_level_non_linear, bins=60, range=(-10, 10)
        )
        fig = Figure()
        ax = fig.add_subplot()
        ax.set_title('Optimal Readout Power Distribution')
        ax.set_xlabel(
            f'Optimal Readout Power (dB relative to nominal RFIN/RFOUT of '
            f'{self.rfin:.2f}/{self.rfout:.2f} dB)'
        )
        ax.set_ylabel('Frequency')
        ax.stairs(counts, bins, fill=True)
        return fig

    def save_to_params_file(self, target_tile_name: str) -> RFSoCParameters:
        """Save the tone powers to a params file for the specified tile."""
        if self.max_readout_power is None:
            raise ValueError(
                'Unable to save power sweep to params file; sweep has not been fitted.'
            )
        params = RFSoCParameters.from_tile_name(target_tile_name, 'a')
        if params is not None:
            # Either self.tile_name == target_tile_name, or we're updating an existing
            # file for a diffent tile
            _logger.debug(f'Updating params file for tile "{target_tile_name}"')
            params.tone_powers[:] = self.max_readout_power
        else:
            # The new tile doesn't exist yet. Populate values with current tile params
            _logger.debug(f'Creating new params file for tile "{target_tile_name}"')
            old_params = RFSoCParameters.from_tile_name(self.tile_name)
            if old_params is None:
                raise FileNotFoundError(
                    f'Unable to load original params file for tile "{self.tile_name}"'
                )
            params = old_params.copy_and_update(
                target_tile_name,
                tone_powers=self.max_readout_power,
            )
        return params


class PowerSweep(CompositeSweep[PowerSweepData]):
    """Sweep stepping over various attenuation levels."""

    sweep_type = 'power'

    def __init__(  # noqa: D417
        self,
        rfsoc: RFSoCWrapper,
        chan: int,
        tone_shift: float,
        freq_step: float,
        full_span: float,
        power_levels: npt.NDArray,
        savefile: Path | None = None,
        filename_suffix: str = '',
        date: str | None = None,
        hour: str | None = None,
        mkdir: bool = False,
        **kwargs,
    ):
        """Initialize a PowerSweep.

        Arguments:
            power_levels (npt.NDArray): Power at the resonator relative to the nominal
                rfout and rfin values, in dB.
        """
        super().__init__(
            rfsoc,
            chan,
            tone_shift,
            freq_step,
            full_span,
            savefile=savefile,
            filename_suffix=filename_suffix,
            date=date,
            hour=hour,
            mkdir=mkdir,
        )

        self.power_levels = power_levels
        self.starting_rfin = self.rfsoc.get_rfin(self.chan)
        self.starting_rfout = self.rfsoc.get_rfout(self.chan)

        self._setup_sweeps()

    @typing.override
    def _setup_sweeps(self):
        self.rfins = []
        self.rfouts = []
        for power_level in self.power_levels:
            this_rfout = self.starting_rfout - power_level
            this_rfin = self.starting_rfin + power_level
            if (
                this_rfin < 0
                or this_rfin > MAX_ATTENUATION
                or this_rfout < 0
                or this_rfout > MAX_ATTENUATION
            ):
                raise ValueError('All power levels must be in range [0, 31.75].')
            self.rfins.append(this_rfin)
            self.rfouts.append(this_rfout)
            this_savefile = self.savefile.with_stem(
                f'{self.savefile.stem}_{power_level:+f}dB'.replace('.', '_')
            )
            sweep = LoSweep(
                self.rfsoc,
                self.chan,
                self.tone_shift,
                self.freq_step,
                self.full_span,
                savefile=this_savefile,
                date=self.date,
                hour=self.hour,
            )
            self._sweeps.append(sweep)

    @typing.override
    def _between_sweep_callback(self, i_sweep: int, sweep: LoSweep):
        # Set the appropriate power level for this sweep
        self.rfsoc.set_rfin(self.chan, self.rfins[i_sweep])
        self.rfsoc.set_rfout(self.chan, self.rfouts[i_sweep])

    @typing.override
    def _end_sweeps_callback(self):
        # Reset to original power level
        self.rfsoc.set_rfin(self.chan, self.starting_rfin)
        self.rfsoc.set_rfout(self.chan, self.starting_rfout)

    @typing.override
    def save_sweeps(self, data: list[LoSweepData]):
        self._data = PowerSweepData(
            self.bb_freqs,
            self.f_center,
            data,
            self.power_levels,
            self.starting_rfin,
            self.starting_rfout,
            filename=self.savefile,
            date=self.date,
            hour=self.hour,
        )
        self._data.save_as(self.savefile)
