"""Profiling cases for the data pipeline.

Each case is a real dataset plus the pipeline of DataRoutines that is normally run on
that kind of data. Between them the cases run every registered DataRoutine:

    beammap: preprocessing, PSD, BinTODIntoMap (beam map mode), AnalyzeBeamMap,
             PlotBeamMap
    map:     preprocessing, PSD, BinTODIntoMap, PlotMap
    video:   preprocessing, BinTODIntoVideo, AnimateVideo
    focus:   HighPassFilter, LowPassFilter, CheckFocus

where preprocessing is RemoveElectronicsNoise, HighPassFilter, LowPassFilter, CleanTOD
and PSD is ComputeNoisePSD, PlotPSD.

Parameters mirror `rfsocinterface.gui.imaging.process_data` and `examples/pipeline.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np

from rfsocinterface.analysis import (
    AnalyzeBeamMap,
    CheckFocus,
    ComputeNoisePSD,
    PlotBeamMap,
    PlotPSD,
    PsdBasis,
)
from rfsocinterface.core.data import (
    AnimateVideo,
    BinTODIntoMap,
    BinTODIntoVideo,
    CleanTOD,
    DataRoutine,
    HighPassFilter,
    LowPassFilter,
    PlotMap,
    RemoveElectronicsNoise,
)
from rfsocinterface.core.data.routines import ROUTINE_REGISTRY
from rfsocinterface.core.params import RFSoCParameters

type Dataset = Literal['data_mK', 'data_freq']

LP_FILTER_FREQ = 15
HP_FILTER_FREQ = 0.03

# Regex used by the cutoff filters for each dataset choice
FILTER_REGEX: dict[str, str] = {
    'data_mK': '.*/data_mK',
    'data_freq': '.*/data_freq_diss',
}


@dataclass(frozen=True)
class Case:
    """A dataset to profile and the kind of pipeline to run on it."""

    name: str
    date: str
    setnum: int
    kind: Literal['beammap', 'map', 'video', 'focus']
    description: str
    dataset: Dataset = 'data_mK'
    # Focus cases only: the detector the telescope was centered on, given as a tone
    # index on `focus_tile`. CheckFocus analyzes it and every detector at the same ZA,
    # since they all cross the source during the dither.
    focus_tile: str | None = None
    focus_center_tone: int | None = None


# Detectors count as being at the same ZA as the center detector if their
# detector_delta_y is within this many degrees and they have the same polarization.
SAME_ZA_TOLERANCE_DEG = 0.05


CASES: dict[str, Case] = {
    c.name: c
    for c in [
        Case(
            'long_beammap',
            '20261105',
            1004,
            'beammap',
            'Long beam map (~6 GB TOD, one tile)',
            dataset='data_freq',
        ),
        Case('large_map', '20260917', 1005, 'map', 'Large normal map (2 tiles)'),
        Case('small_map', '20260820', 1005, 'map', 'Small normal map (2 tiles)'),
        Case('long_video', '20260828', 1003, 'video', 'Long video (45 s)'),
        Case('short_video', '20260828', 1002, 'video', 'Short video (15 s)'),
        Case(
            'focus',
            '20261120',
            1009,
            'focus',
            'Focus test (AZ dither, 2 repeats, no secondary dither; one tile)',
            dataset='data_freq',
            focus_tile='Device_aSi1_Channel2_telescope_275mK_20260804',
            focus_center_tone=245,
        ),
    ]
}


def same_za_tones(tile_name: str, center_tone: int) -> list[int]:
    """Return the tones on a tile at the same ZA and polarization as center_tone.

    The indices are relative to the tile. They equal the absolute tone indices only
    when the dataset contains this tile alone (or it is the first channel).
    """
    params = RFSoCParameters.from_tile_name(tile_name)
    delta_y = params.detector_delta_y[:]
    pol = params.detector_pol[:]
    same_za = np.abs(delta_y - delta_y[center_tone]) < SAME_ZA_TOLERANCE_DEG
    same_pol = pol == pol[center_tone]
    return np.flatnonzero(same_za & same_pol).tolist()


def build_routines(
    case: Case, outdir: Path, dataset: Dataset | None = None
) -> list[DataRoutine]:
    """Build the list of routines to run for a case.

    All plot output is written to `outdir` so that existing figures next to the data
    are left alone. (CheckFocus always writes to the working directory, so the runner
    changes into `outdir` before running it.)
    """
    dataset = dataset or case.dataset
    filter_datasets = [FILTER_REGEX[dataset]]

    preprocessing: list[DataRoutine] = [
        RemoveElectronicsNoise(),
        HighPassFilter(filter_freq=HP_FILTER_FREQ, datasets=filter_datasets),
        LowPassFilter(filter_freq=LP_FILTER_FREQ, datasets=filter_datasets),
        CleanTOD(dataset=dataset),
    ]
    psd: list[DataRoutine] = [
        ComputeNoisePSD(PsdBasis.FREQ_DISS, cut_time=2, selection_indices='all'),
        PlotPSD(PsdBasis.FREQ_DISS, show=False, savefile=outdir / 'psd.pdf'),
    ]

    match case.kind:
        case 'beammap':
            return [
                *preprocessing,
                *psd,
                BinTODIntoMap(
                    hp_filter_freq=HP_FILTER_FREQ,
                    lp_filter_freq=LP_FILTER_FREQ,
                    beam_map_mode=True,
                    dataset=dataset,
                    az_trim=0,
                    za_trim=0,
                    dpix=0.02,
                    r0=0.0,
                ),
                AnalyzeBeamMap(),
                PlotBeamMap(savefile=str(outdir / 'beammap.pdf')),
            ]
        case 'map':
            return [
                *preprocessing,
                *psd,
                BinTODIntoMap(
                    hp_filter_freq=HP_FILTER_FREQ,
                    lp_filter_freq=LP_FILTER_FREQ,
                    beam_map_mode=False,
                    dataset=dataset,
                    az_trim=0,
                    za_trim=0,
                    dpix=0.03,
                    r0=0.0,
                ),
                PlotMap(
                    show=False,
                    max_abs_threshold=0.4,
                    show_optical_overlay=True,
                    savefile=outdir / 'map.png',
                    overwrite=True,
                ),
            ]
        case 'video':
            return [
                *preprocessing,
                BinTODIntoVideo(
                    hp_filter_freq=HP_FILTER_FREQ,
                    lp_filter_freq=LP_FILTER_FREQ,
                    dataset=dataset,
                    block_size_s=0.1,
                    dpix=0.04,
                    az_trim=0,
                    za_trim=0,
                ),
                AnimateVideo(dpi=120, savefile=outdir / 'animation.mp4'),
            ]
        case 'focus':
            return [
                HighPassFilter(filter_freq=HP_FILTER_FREQ, datasets=filter_datasets),
                LowPassFilter(filter_freq=LP_FILTER_FREQ, datasets=filter_datasets),
                CheckFocus(
                    'az',
                    same_za_tones(case.focus_tile, case.focus_center_tone),
                    dataset=dataset,
                    overwrite=True,
                ),
            ]
    raise ValueError(f'Unknown case kind {case.kind!r}')


def unexercised_routines() -> set[str]:
    """Return registered routines that no case runs (CutoffFilter is a base class)."""
    used = {
        r.name
        for c in CASES.values()
        for r in build_routines(c, Path('/nonexistent'))
    }
    return set(ROUTINE_REGISTRY) - used - {'CutoffFilter'}
