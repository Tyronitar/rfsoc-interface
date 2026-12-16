"""Code for finding and characterizing peaks in the detector response."""

import logging
import typing
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Literal

import matplotlib.patches as mpatches
import numpy as np
import numpy.typing as npt
from matplotlib.figure import Figure
from scipy.optimize import least_squares

from rfsocinterface.core.data import (
    DataRoutine,
    ProcessedData,
    RoutineResult,
    register_routine,
)
from rfsocinterface.core.parallel import PageGroup, save_pdf_pages, split_into_slices
from rfsocinterface.core.tasks import TaskContext
from rfsocinterface.core.utils import (
    ensure_path,
    mean_histogram,
    sigma_to_fwhm,
    std_histogram,
)

_logger = logging.getLogger(__name__)

# Number of the plots for individual tones to make at a time in each process
TONES_PER_GROUP = 25


def gaussian_profile(parameters: npt.NDArray, x_vals: npt.NDArray) -> npt.NDArray:
    """Return a Gaussian. Used for peak fitting."""
    a0, a1, mu, sigma = parameters
    return a0 + a1 * np.exp(-0.5 * ((x_vals - mu) / sigma) ** 2)


def loss_function(
    parameters: npt.NDArray, x_vals: npt.NDArray, y_vals: npt.NDArray
) -> npt.NDArray:
    """Compare the expected Gaussian to the expected result."""
    model_vals = gaussian_profile(parameters, x_vals)
    return y_vals - model_vals


# The classes below hold everything that another process needs to draw some of the pages


@dataclass
class _PeakPage:
    """The page with the fits to the peaks of one tone."""

    title: str
    direction: Literal['az', 'za']
    units: str
    telescope_pos: npt.NDArray
    data: npt.NDArray
    right_peak_idx: int
    right_fit_ind: npt.NDArray
    left_fit_ind: npt.NDArray
    right_params: npt.NDArray
    left_params: npt.NDArray
    time_delay: float

    def draw(self) -> Figure:
        """Create the figure for the page."""
        fig = Figure(figsize=(8, 5))
        ax = fig.add_subplot()
        ax.set_title(self.title)
        ax.plot(self.telescope_pos, self.data, label='Full Trace', color='b')

        patches = []
        for side, color, fit_ind, params in (
            ('Right', 'orange', self.right_fit_ind, self.right_params),
            ('Left', 'green', self.left_fit_ind, self.left_params),
        ):
            _, amplitude, center, sigma = params
            fit_pos = self.telescope_pos[fit_ind]
            ax.plot(
                fit_pos,
                self.data[fit_ind],
                label=f'{side} (${{{self.direction.upper()}}}_0$ = {center:.3f})',
                color=color,
            )
            ax.plot(
                fit_pos, gaussian_profile(params, fit_pos), linestyle='--', color=color
            )
            patches.append(
                mpatches.Patch(
                    color=color,
                    label=(
                        f'Amplitude = {amplitude:.3e} {self.units}, '
                        f'FWHM = {np.abs(sigma_to_fwhm(sigma)):.3f} deg'
                    ),
                )
            )

        ax.plot([], [], label=f'Time Delay = {self.time_delay:.3f}s')
        handles = ax.get_legend_handles_labels()[0] + patches
        ax.legend(
            loc='lower center',
            bbox_transform=fig.transFigure,
            bbox_to_anchor=(0.5, 0.0),
            ncol=3,
            handles=[handles[i] for i in [0, 3, 1, 2, 4, 5]],
            fontsize=8,
        )
        ax.set_xlim(
            self.telescope_pos[max(0, self.right_peak_idx - 50)],
            self.telescope_pos[
                min(self.right_peak_idx + 50, len(self.telescope_pos) - 1)
            ],
        )
        direction_name = 'Azimuth' if self.direction.lower() == 'az' else 'Zenith Angle'
        ax.set_xlabel(f'{direction_name} (degrees)')
        ax.set_ylabel(f'Detector Response ({self.units})')
        fig.tight_layout(rect=(0, 0.15, 1, 1))
        # tight_layout leaves a placeholder that makes savefig draw everything twice
        fig.set_layout_engine(None)
        return fig


@dataclass
class _PeakPages:
    """Pages with the fits to the peaks of one tone each."""

    pages: list[_PeakPage]

    def draw(self) -> Iterator[Figure]:
        """Yield the figure for each tone."""
        for page in self.pages:
            yield page.draw()


@register_routine
class CheckFocus(DataRoutine):
    """Routine to check the detector's focus determine timing offsets.

    Assumes the data was collected in two dithers, out and back, with no secondary
    dither.
    """

    name = 'CheckFocus'
    version = '2.0.2'

    produces: ClassVar[set] = {
        '/focus',
        '/focus/fwhms',
        '/focus/amplitudes',
        '/focus/good_resonators',
    }

    @ensure_path('savefile')
    def __init__(
        self,
        primary_direction: Literal['az', 'za'],
        resonators: Sequence[int],
        fit_radius_deg: float = 0.5,
        fractional_difference_threshold: float = 0.5,
        dataset: Literal['data_mK', 'data_freq'] = 'data_mK',
        overwrite: bool = True,
        savefile: Path | None = None,
        n_workers: int | None = None,
    ):
        """Initialize the CheckFocus routine.

        Arguments:
            primary_direction (str): What the primary direction of the dither was. Must
                be either 'az' (azimuth) or 'za' (zenith angle).
            resonators (Sequence[int]): The index of each resonator to analyze.
            fit_radius_deg (float, optional): The radius of the data to use in fitting,
                in degrees. Defaults to 3.
            fractional_difference_threshold (float, optional): The maximum allowed
                fractional difference between the fit on the left and right passes.
                Defaults to 0.5.
            dataset (str, optional): The name of the dataset to clean. Must be either
                'data_mK' or 'data_freq'. Defaults to 'data_mK'.
            overwrite (bool, optional): Whether to overwrite existing focus datasets in
                the HDF5 file. If False, they are kept and only the PDF is updated.
                Defaults to True.
            savefile (Path, optional): Path to save the plots to as a PDF. If None, the
                plots will be saved to the same directory as the data with a default
                name based on the data file. Defaults to None.
            n_workers (int, optional): The most processes to use for plotting. Each one
                uses a few hundred MB of memory. Defaults to None, which uses up to 8.
        """
        super().__init__(
            primary_direction=primary_direction,
            resonators=resonators,
            fit_radius_deg=fit_radius_deg,
            fractional_difference_threshold=fractional_difference_threshold,
            dataset=dataset,
            overwrite=overwrite,
            savefile=savefile,
            n_workers=n_workers,
        )

    @typing.override
    def _inputs(self, pdata: ProcessedData):
        direction = self.params['primary_direction']
        inputs = []
        datasets = pdata.search_regex_names(self.params['dataset'])
        inputs.extend(datasets)
        detector_pos = list(pdata.search_regex_names(f'detector_{direction}'))
        inputs.extend(detector_pos)
        return inputs

    def _initialize_arrays(self, pdata: ProcessedData) -> bool | None:
        """Initialize the new arrays in the processed data file.

        Returns:
            (bool | None): Whether the arrays are new (True) or replaced existing ones
                (False). None if the existing ones should be kept as they are.
        """
        created_new = True
        if pdata.has('/focus', exact_match=True):
            if not self.params['overwrite']:
                _logger.info(
                    f'{self.name}: "focus" group already exists in the file; '
                    'keeping existing datasets.'
                )
                return None
            _logger.info(
                f'{self.name}: "focus" group group already exists in the file; '
                'overwriting datasets.'
            )
            del pdata['focus']
            created_new = False
        focus_group = pdata.create_group('focus')
        focus_group.create_dataset(
            'fwhms', shape=(pdata.total_tones,), dtype=np.float64
        )
        focus_group.create_dataset(
            'amplitudes', shape=(pdata.total_tones,), dtype=np.float64
        )
        focus_group.create_dataset(
            'good_resonators', shape=(pdata.total_tones,), dtype=np.uint8
        )
        return created_new

    @typing.override
    def _run(
        self,
        pdata: ProcessedData,
        inputs: list[str],
        context: TaskContext | None = None,
    ):
        created_new = self._initialize_arrays(pdata)
        primary_direction = self.params['primary_direction']
        resonators = self.params['resonators']
        fit_radius_deg = self.params['fit_radius_deg']
        dataset = self.params['dataset']
        units = 'mK' if dataset == 'data_mK' else 'df/f'
        fractional_difference_threshold = self.params['fractional_difference_threshold']
        relative_tone_indices = pdata.split_to_relative_tone_indices(resonators)
        # The data of each channel that has any of the resonators
        all_data = {
            i_chan: pdata.get_data_mK(i_chan)[:]
            if dataset == 'data_mK'
            else pdata.get_data_freq_diss(i_chan)[0]
            / pdata.get_detector_f(i_chan)[:, np.newaxis]
            for i_chan in range(pdata.n_chan)
            if relative_tone_indices[i_chan]
        }
        tel_pos = {
            i_chan: pdata.get_detector_az(i_chan)[:]
            if primary_direction.lower() == 'az'
            else pdata.get_detector_za(i_chan)[:]
            for i_chan in range(pdata.n_chan)
            if relative_tone_indices[i_chan]
        }

        amplitudes = []
        fwhms = []
        good_resonators = []
        label = f'{self.name}: Analyzing selected resonators...'
        _logger.info(label)
        pages = []
        step = -1
        # Fitting the tones of a group takes about as long as it takes the workers to
        # finish plotting a group, so both count as one step.
        groups_per_stage = len(split_into_slices(len(resonators), TONES_PER_GROUP))
        n_steps = 2 * groups_per_stage
        for i_chan in range(pdata.n_chan):
            if not relative_tone_indices[i_chan]:
                continue
            tile_name = pdata.get_tile_name(i_chan)
            timestamp = pdata.get_timestamp(i_chan)[:]
            time = timestamp - timestamp[0]
            for i_tone_relative in relative_tone_indices[i_chan]:
                if context is not None:
                    step += 1
                    context.progress(
                        step / TONES_PER_GROUP, minimum=0, maximum=n_steps, label=label
                    )
                    context.check_cancelled()
                i_res_abs = pdata.get_absolute_tone_index(i_chan, i_tone_relative)
                data = all_data[i_chan][i_tone_relative]
                telescope_pos = tel_pos[i_chan][i_tone_relative]

                first_good_sample = np.argwhere(~np.isnan(telescope_pos))[0]
                last_good_sample = np.argwhere(~np.isnan(telescope_pos))[-1]
                relative_pos = np.abs(telescope_pos - telescope_pos[first_good_sample])
                samples_0 = np.argmax(
                    (relative_pos >= fit_radius_deg) & ~np.isnan(telescope_pos)
                )
                relative_pos = np.abs(telescope_pos - telescope_pos[last_good_sample])
                samples_1 = np.where(
                    (relative_pos >= fit_radius_deg) & ~np.isnan(telescope_pos)
                )[0][-1]
                samples = slice(samples_0, samples_1)
                telescope_pos = telescope_pos[samples]

                # diff = telescope_pos - np.roll(telescope_pos, 1)
                # turn_point = np.nanargmax(diff)
                turn_point = np.nanargmax(telescope_pos)
                left_indices = np.arange(0, turn_point)
                right_indices = np.arange(turn_point, len(telescope_pos))

                data_segment = data[samples]
                right_peak_idx = right_indices[np.argmax(data_segment[right_indices])]
                left_peak_idx = left_indices[np.argmax(data_segment[left_indices])]

                right_fit_ind = np.argwhere(
                    np.isclose(telescope_pos, telescope_pos[right_peak_idx], atol=0.5)
                ).flatten()
                right_fit_ind = right_fit_ind[
                    np.isclose(right_fit_ind, right_peak_idx, atol=100)
                ]
                left_fit_ind = np.argwhere(
                    np.isclose(telescope_pos, telescope_pos[left_peak_idx], atol=0.5)
                ).flatten()
                left_fit_ind = left_fit_ind[
                    np.isclose(left_fit_ind, left_peak_idx, atol=100)
                ]

                amplitude_guess = np.max(data)
                x0 = [
                    amplitude_guess / 100,
                    amplitude_guess,
                    telescope_pos[right_peak_idx],
                    0.1 / (2 * np.sqrt(2 * np.log(2))),
                ]
                res_right = least_squares(
                    loss_function,
                    x0,
                    args=(
                        telescope_pos[right_fit_ind],
                        data_segment[right_fit_ind],
                    ),
                    bounds=(
                        [-1, 0, -15, 0.05 / (2 * np.sqrt(2 * np.log(2)))],
                        [1, 1, 15, 0.2 / (2 * np.sqrt(2 * np.log(2)))],
                    ),
                )

                amplitude_right = res_right.x[1]
                fwhm_right = np.abs(sigma_to_fwhm(res_right.x[3]))
                right_az_0 = res_right.x[2]

                x0 = [
                    amplitude_guess / 100,
                    amplitude_guess,
                    telescope_pos[left_peak_idx],
                    0.1 / (2 * np.sqrt(2 * np.log(2))),
                ]
                res_left = least_squares(
                    loss_function,
                    x0,
                    args=(telescope_pos[left_fit_ind], data_segment[left_fit_ind]),
                    bounds=(
                        [-1, 0, -15, 0.05 / (2 * np.sqrt(2 * np.log(2)))],
                        [1, 1, 15, 0.2 / (2 * np.sqrt(2 * np.log(2)))],
                    ),
                )

                amplitude_left = res_left.x[1]
                fwhm_left = np.abs(sigma_to_fwhm(res_left.x[3]))
                left_az_0 = res_left.x[2]

                # if left and right agree...
                amplitude_mean = np.mean([amplitude_left, amplitude_right])
                fwhm_mean = np.mean([fwhm_left, fwhm_right])
                if (
                    np.abs(amplitude_left - amplitude_right) / amplitude_mean
                    < fractional_difference_threshold
                    and np.abs(fwhm_left - fwhm_right) / fwhm_mean
                    < fractional_difference_threshold
                ):
                    amplitudes.append(amplitude_mean)
                    fwhms.append(fwhm_mean)
                    good_resonators.append(i_res_abs)

                scan_rate = (
                    telescope_pos[min(right_peak_idx + 10, len(telescope_pos) - 1)]
                    - telescope_pos[max(right_peak_idx - 10, 0)]
                ) / (
                    time[min(right_peak_idx + 10, len(telescope_pos) - 1)]
                    - time[max(right_peak_idx - 10, 0)]
                )
                time_delay = (
                    (left_az_0 - right_az_0) / scan_rate / 2
                )  # Amount RFSoC is behind the telescope
                pages.append(
                    _PeakPage(
                        title=(
                            f'{tile_name}\n'
                            f'Tone {i_tone_relative} Peak Finding '
                            f'(Polarization {pdata.detector_pol[i_res_abs]})'
                        ),
                        direction=primary_direction,
                        units=units,
                        telescope_pos=telescope_pos,
                        data=data_segment,
                        right_peak_idx=right_peak_idx,
                        right_fit_ind=right_fit_ind,
                        left_fit_ind=left_fit_ind,
                        right_params=res_right.x,
                        left_params=res_left.x,
                        time_delay=time_delay,
                    )
                )

        amplitudes = np.array(amplitudes)
        fwhms = np.array(fwhms)

        groups: list[PageGroup] = [
            _PeakPages(pages[group])
            for group in split_into_slices(len(pages), TONES_PER_GROUP)
        ]
        summary_figures = self._plot_summary_statistics(
            fwhms, amplitudes, good_resonators, pdata
        )
        savefile = self.params['savefile']
        if savefile is None:
            savefile = pdata.folder / f'{pdata.file_stub}_focus_check.pdf'
        if groups:
            label = f'{self.name}: Plotting selected resonators...'
            _logger.info(label)
            save_pdf_pages(
                savefile,
                groups,
                summary=summary_figures,
                n_workers=self.params['n_workers'],
                context=context,
                label=label,
                first_step=groups_per_stage,
                n_steps=n_steps,
            )

        if created_new is None:
            return RoutineResult()
        pdata['focus/fwhms'][good_resonators] = fwhms
        pdata['focus/amplitudes'][good_resonators] = amplitudes
        pdata['focus/good_resonators'][good_resonators] = 1

        if created_new:
            return RoutineResult(created={'input': self.produces})
        return RoutineResult(modified={'input': self.produces})

    def _plot_summary_statistics(
        self,
        fwhms: npt.NDArray,
        amplitudes: npt.NDArray,
        good_resonators: npt.NDArray,
        pdata: ProcessedData,
    ) -> list[Figure]:
        """Create the histograms, skipping any that can't be made."""
        figures = []
        dataset = self.params['dataset']
        units = 'mK' if dataset == 'data_mK' else 'df/f'
        polarizations = pdata.detector_pol[good_resonators]

        for i_pol in [1, 2]:
            try:
                fig = Figure()
                ax = fig.add_subplot()
                ax.set_title(f'FWHM Histogram - Polarization {i_pol}')
                counts, bins = np.histogram(fwhms[polarizations == i_pol], bins='fd')
                mean = mean_histogram(bins[:-1], counts)
                std = std_histogram(bins[:-1], counts)
                ax.set_ylabel('Frequency')
                ax.set_xlabel('FWHM (Degrees)')
                ax.stairs(
                    counts,
                    bins,
                    fill=True,
                    label=rf'$\mu$ = {mean:.3f} deg; $\sigma$ = {std:.3f} deg',
                )
                ax.legend()
                figures.append(fig)
            except Exception:  # noqa: BLE001
                pass

        for i_pol in [1, 2]:
            try:
                fig = Figure()
                ax = fig.add_subplot()
                ax.set_title(f'Amplitude Histogram - Polarization {i_pol}')
                counts, bins = np.histogram(
                    amplitudes[polarizations == i_pol], bins='fd'
                )
                mean = mean_histogram(bins[:-1], counts)
                std = std_histogram(bins[:-1], counts)
                ax.set_ylabel('Frequency')
                ax.set_xlabel(f'Amplitude ({units})')
                if dataset == 'data_mK':
                    label = rf'$\mu$ = {mean:.3f} {units}; $\sigma$ = {std:.3f} {units}'
                else:
                    label = rf'$\mu$ = {mean:.2e}; $\sigma$ = {std:.2e}'
                ax.stairs(counts, bins, fill=True, label=label)
                ax.legend()
                figures.append(fig)
            except Exception:  # noqa: BLE001
                pass
        return figures
