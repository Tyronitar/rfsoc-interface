"""Tests for the pages that PlotPSD and PlotBeamMap draw in other processes."""

import pickle

import matplotlib.pyplot as plt
import numpy as np
import pikepdf
import pytest
from matplotlib.backends.backend_agg import FigureCanvasAgg

from rfsocinterface.analysis import beammap, psd
from rfsocinterface.analysis.beammap import PlotBeamMap, _GridPage, _TonePages
from rfsocinterface.analysis.psd import PlotPSD, PsdBasis, _TonePsdPages
from rfsocinterface.core.sweeps import LoSweepData, PowerSweepData
from rfsocinterface.core.utils import ChanmaskValue

N_TONES = 4


def _render(group):
    """Draw each page of a group to an image."""
    images = []
    for fig in pickle.loads(pickle.dumps(group)).draw():
        canvas = FigureCanvasAgg(fig)
        canvas.draw()
        images.append(np.array(canvas.buffer_rgba()))
    return images


def _psd_pages(tones, offres=True):
    rng = np.random.default_rng(0)
    freq = np.linspace(0.1, 60, 200)
    psd = 10 ** rng.uniform(-18, -14, size=(2, N_TONES, freq.size))
    psd *= 10.0 ** np.arange(N_TONES)[:, np.newaxis]  # Every page has other limits
    return _TonePsdPages(
        freq=freq,
        psd=psd[:, tones],
        titles=[f'Tone {i}' for i in range(N_TONES)][tones],
        offres_median=np.median(psd, axis=1) if offres else None,
        offres_norm=np.arange(1, N_TONES + 1)[tones],
    )


def _beam_map_pages(tones):
    az, za = np.linspace(4, 6, 40), np.linspace(88, 89, 20)
    az_center = np.array([4.5, 5.0, np.nan, 5.5])
    za_center = np.array([88.4, 88.5, np.nan, 88.6])
    maps = np.stack(
        [
            np.exp(-((az - x) ** 2 + (za[:, np.newaxis] - y) ** 2) / 0.01)
            for x, y in zip(az_center, za_center, strict=True)
        ]
    )  # The map of the tone with the failed fit is all NaN
    values = np.arange(1.0, N_TONES + 1)
    return _TonePages(
        PlotBeamMap(),
        maps[tones],
        az,
        za,
        extent=(4, 6, 89, 88),
        dpix=0.05,
        units='df/f',
        has_stats=np.array([True, False, True, True])[tones],
        titles=[f'Tone {i}' for i in range(N_TONES)][tones],
        facecolors=[None, 'lightgrey', 'lightcoral', None][tones],
        az_center=az_center[tones],
        za_center=za_center[tones],
        amplitude=values[tones],
        snr=values[tones],
        chisq=values[tones],
        fwhm_az=values[tones] / 20,
        fwhm_za=values[tones] / 20,
    )


@pytest.mark.filterwarnings('ignore:All-NaN slice encountered')
@pytest.mark.parametrize(
    'make_pages',
    [_psd_pages, lambda tones: _psd_pages(tones, offres=False), _beam_map_pages],
    ids=['psd', 'psd_without_offres', 'beam_map'],
)
def test_reused_figures_match_new_ones(make_pages, monkeypatch):
    """Nothing from the previous tones is left on a page."""
    # The layout is set by the first tone if its labels need more room than these
    # margins leave. Use larger margins so that only the contents are compared.
    monkeypatch.setattr(beammap, '_TONE_PAGE_RIGHT', 0.85)
    monkeypatch.setattr(beammap, '_TONE_PAGE_WSPACE', 0.4)

    images = _render(make_pages(slice(None)))
    assert len(images) == N_TONES
    for i, image in enumerate(images):
        (new_image,) = _render(make_pages(slice(i, i + 1)))
        np.testing.assert_array_equal(image, new_image)


def test_grid_page():
    """A page that isn't full is still drawn."""
    page = _GridPage(
        PlotBeamMap(nrows=2, ncols=3),
        np.random.default_rng(0).random((N_TONES, 20, 40)),
        extent=(4, 6, 89, 88),
        chanmask=np.array([1, 0, -1, 1]),
    )
    (fig,) = page.draw()
    assert [len(ax.images) for ax in fig.axes] == [1, 1, 1, 1, 0, 0]
    assert [len(ax.patches) for ax in fig.axes] == [0, 1, 1, 0, 0, 0]


class _FakeData(dict):
    """The parts of ProcessedData that PlotPSD uses."""

    onres_ind = np.arange(N_TONES - 1)
    offres_ind = np.array([N_TONES - 1])
    adc_units_to_hz = np.ones(N_TONES)

    def detector_f(self):
        return np.full(N_TONES, 1e9)

    def get_relative_tone_index(self, i_tone):
        return 0, i_tone

    def get_tile_name(self, i_chan):
        return f'Tile {i_chan}'


@pytest.mark.parametrize('show', [True, False])
def test_show_psd(show, monkeypatch, tmp_path):
    """Only the plot of all on-resonance tones is shown, once the file is saved."""
    pages = _psd_pages(slice(None))
    pdata = _FakeData(
        {
            f'psd/{PsdBasis.FREQ_DISS}': {
                'selection_indices': np.arange(N_TONES),
                'freq': pages.freq,
                'psd': pages.psd,
            }
        }
    )
    savefile = tmp_path / 'psd.pdf'
    shown = []

    def fake_show():
        assert savefile.exists()
        shown.append([plt.figure(i).axes[0].get_title() for i in plt.get_fignums()])

    plt.close('all')
    monkeypatch.setattr(plt, 'show', fake_show)
    routine = PlotPSD(PsdBasis.FREQ_DISS, show=show, savefile=savefile, n_workers=1)
    routine._run(pdata, [])  # noqa: SLF001

    assert shown == ([['On-Resonance Tones']] if show else [])
    assert not plt.get_fignums()


class _FakeContext:
    """Records the progress."""

    def __init__(self):
        self.steps = []

    def progress(self, value, *, minimum, maximum, **kwargs):
        self.steps.append((value, minimum, maximum))

    def check_cancelled(self):
        pass


def _all_bases_data():
    pages = _psd_pages(slice(None))
    group = {
        'selection_indices': np.arange(N_TONES),
        'freq': pages.freq,
        'psd': pages.psd,
    }
    return _FakeData({f'psd/{basis}': group for basis in PsdBasis})


def test_psd_progress_with_several_bases(monkeypatch, tmp_path):
    """The maximum stays the same, and the progress never goes back."""
    monkeypatch.setattr(psd, 'TONES_PER_GROUP', 2)
    pdata = _all_bases_data()
    pdata.folder, pdata.file_stub = tmp_path, 'data'
    context = _FakeContext()
    routine = PlotPSD(PsdBasis.IQ, PsdBasis.FREQ_DISS, PsdBasis.GAIN_PHASE, n_workers=1)
    routine._run(pdata, [], context=context)  # noqa: SLF001

    # One step for IQ, two for the groups of tones, and one for gain / phase
    assert context.steps == [(i, 0, 4) for i in (0, 1, 2, 3, 3)]
    for basis, n_pages in (('IQ', 3), ('freq_diss', 1 + N_TONES), ('gain_phase', 3)):
        with pikepdf.open(tmp_path / f'data_psd_{basis}.pdf') as pdf:
            assert len(pdf.pages) == n_pages


def test_psd_savefile_with_several_bases(tmp_path):
    """Each basis has its own file if there are several."""
    savefile = tmp_path / 'my.psd.pdf'
    for bases in ([PsdBasis.IQ], [PsdBasis.IQ, PsdBasis.GAIN_PHASE]):
        routine = PlotPSD(*bases, savefile=savefile)
        routine._run(_all_bases_data(), [])  # noqa: SLF001
        names = {path.name for path in tmp_path.iterdir()}
        if len(bases) == 1:
            assert names == {'my.psd.pdf'}
            savefile.unlink()
    assert names == {'my.psd_IQ.pdf', 'my.psd_gain_phase.pdf'}


@pytest.mark.parametrize('show', [True, False])
def test_show_iq_psd(show, monkeypatch, tmp_path):
    """Pyplot is only used if the plots are shown, once the file is saved."""
    savefile = tmp_path / 'psd.pdf'
    shown = []
    made = []
    make_figure = plt.figure

    def fake_show():
        with pikepdf.open(savefile) as pdf:
            assert len(pdf.pages) == 3
        shown.append([plt.figure(i).axes[0].get_title() for i in plt.get_fignums()])

    def fake_figure(*args, **kwargs):
        made.append(None)
        return make_figure(*args, **kwargs)

    plt.close('all')
    monkeypatch.setattr(plt, 'show', fake_show)
    monkeypatch.setattr(plt, 'figure', fake_figure)
    routine = PlotPSD(PsdBasis.IQ, show=show, savefile=savefile)
    routine._run(_all_bases_data(), [])  # noqa: SLF001

    assert shown == ([['I', 'Q', 'Average']] if show else [])
    assert bool(made) == show
    assert not plt.get_fignums()


def _sweep(n_tones):
    freq = 400e6 + np.arange(n_tones)[:, np.newaxis] * 1e6 + np.linspace(0, 5e5, 50)
    s21 = 1 - 0.5 * np.exp(-(((freq - freq[:, 25:26]) / 2e4) ** 2))
    return LoSweepData(
        np.zeros(n_tones), 400e6, np.stack([freq, s21]), np.ones(n_tones), 'tile'
    )


@pytest.mark.parametrize('n_workers', [1, 2])
def test_new_resonance_pages(n_workers, tmp_path):
    """There is one callback for each tone, and the last page isn't full."""
    sweep = _sweep(n_tones=30)
    f0 = sweep.freq[:, 25]
    callbacks = []
    savefile = tmp_path / 'new.pdf'
    sweep.plot_new_resonances(
        f0,
        old_f0=f0 + 1e4,
        nrows=2,
        ncols=2,
        savefile=savefile,
        callback=lambda: callbacks.append(None),
        n_workers=n_workers,
    )
    assert sweep.was_plotted()
    assert len(callbacks) == sweep.n_tones
    with pikepdf.open(savefile) as pdf:
        assert len(pdf.pages) == 8


def test_cancel_new_resonance_pages(tmp_path):
    """Cancelling keeps the existing file."""
    sweep = _sweep(n_tones=30)
    savefile = tmp_path / 'new.pdf'
    savefile.write_text('old')
    sweep.plot_new_resonances(
        sweep.freq[:, 25],
        nrows=1,
        ncols=1,
        savefile=savefile,
        callback=sweep.cancel_plot,
        n_workers=2,
    )
    assert sweep.plotting_canceled()
    assert not sweep.was_plotted()
    assert savefile.read_text() == 'old'


def _power_sweep(n_tones):
    power_levels = np.linspace(-6, 8, 8)
    sweep = PowerSweepData(
        np.zeros(n_tones), 400e6, [_sweep(n_tones)], power_levels, 15.0, 15.0
    )
    sweep.sweeps[0].chanmask[::5] = ChanmaskValue.OFF_RESONANCE
    rng = np.random.default_rng(0)
    sweep._power_level_non_linear = rng.uniform(0, 4, n_tones)  # noqa: SLF001
    sweep._non_linear_slope = np.full(n_tones, 1e-5)  # noqa: SLF001
    sweep._df = -1e-5 * rng.random((n_tones, power_levels.size))  # noqa: SLF001
    sweep._good_powers_mask = power_levels < rng.uniform(3, 9, (n_tones, 1))  # noqa: SLF001
    sweep._fitted = True  # noqa: SLF001
    return sweep


@pytest.mark.parametrize('n_workers', [1, 2])
def test_readout_power_pages(n_workers, tmp_path):
    """There is one callback for each plot, and the histogram is on the first page."""
    sweep = _power_sweep(n_tones=30)  # 24 on resonance
    callbacks = []
    savefile = tmp_path / 'powers.pdf'
    sweep.plot_optimal_readout_powers(
        savefile,
        nrows=2,
        ncols=2,
        callback=lambda: callbacks.append(None),
        n_workers=n_workers,
    )
    assert sweep.was_plotted()
    assert len(callbacks) == sweep.n_plots
    with pikepdf.open(savefile) as pdf:
        assert len(pdf.pages) == 1 + 6
        # The histogram is smaller than the pages of tones
        sizes = [pdf.pages[i].MediaBox[2] for i in range(len(pdf.pages))]
        assert sizes[0] < min(sizes[1:])


def test_cancel_readout_power_pages(tmp_path):
    """Cancelling keeps the existing file."""
    sweep = _power_sweep(n_tones=30)
    savefile = tmp_path / 'powers.pdf'
    savefile.write_text('old')
    sweep.plot_optimal_readout_powers(
        savefile, nrows=1, ncols=1, callback=sweep.cancel_plot, n_workers=2
    )
    assert sweep.plotting_canceled()
    assert not sweep.was_plotted()
    assert savefile.read_text() == 'old'
