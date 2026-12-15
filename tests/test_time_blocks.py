"""Tests that processing data in blocks of time matches processing it all at once."""

import h5py
import numpy as np
import pytest
from scipy import signal

from rfsocinterface.analysis.psd import _welch_in_chunks
from rfsocinterface.core.data.routines import _compute_templates, _remove_templates
from rfsocinterface.core.utils import get_time_block_size, sosfiltfilt_in_chunks

FS = 122.0
N_TONES = 12
N_SAMPLES = 5003
CHUNK_SIZE = 100


@pytest.fixture(autouse=True)
def small_blocks(monkeypatch):
    """Use blocks of three chunks, so that the data is split into many blocks."""
    block_mb = 3.5 * 2 * N_TONES * CHUNK_SIZE * 8 / 1024**2
    monkeypatch.setattr(get_time_block_size, '__defaults__', (block_mb,))


@pytest.fixture
def data():
    """Noise with a few signals that are shared by all tones, and an offset."""
    rng = np.random.default_rng(0)
    common = np.cumsum(rng.normal(size=(2, 3, N_SAMPLES)), axis=-1)
    gains = rng.normal(size=(2, N_TONES, 3))
    noise = rng.normal(size=(2, N_TONES, N_SAMPLES))
    return 1000 + gains @ common + noise


@pytest.fixture
def dset(data):
    """The data in a chunked dataset."""
    with h5py.File('blocks.h5', 'w', driver='core', backing_store=False) as f:
        yield f.create_dataset(
            'data', data=data, chunks=(2, N_TONES, CHUNK_SIZE), compression='lzf'
        )


def test_blocks_are_whole_chunks(dset):
    """Blocks never split a chunk, even if a chunk is larger than the target."""
    assert get_time_block_size(dset) == 3 * CHUNK_SIZE
    assert get_time_block_size(dset, target_mb=1e-6) == CHUNK_SIZE


@pytest.mark.parametrize('freq,btype', [(0.03, 'high'), (15, 'low')])
def test_filter(data, dset, freq, btype):
    """The filter is the same as sosfiltfilt, including at the ends."""
    sos = signal.butter(2, freq, btype=btype, fs=FS, output='sos')
    expected = signal.sosfiltfilt(sos, data)

    out = np.empty_like(data)
    sosfiltfilt_in_chunks(sos, dset, out)
    np.testing.assert_allclose(out, expected, rtol=0, atol=1e-9)
    np.testing.assert_array_equal(dset[:], data)

    sosfiltfilt_in_chunks(sos, dset)
    np.testing.assert_allclose(dset[:], expected, rtol=0, atol=1e-9)


def test_filter_too_short():
    """Data shorter than the padding is rejected, as in sosfiltfilt."""
    sos = signal.butter(2, 15, fs=FS, output='sos')
    with pytest.raises(ValueError, match='samples'):
        sosfiltfilt_in_chunks(sos, np.ones((2, 5)))


def test_remove_templates(data, dset):
    """Templates are removed one after the other, each from what is left."""
    tones = np.arange(0, N_TONES, 2)
    templates = _compute_templates(dset, tones, max_modes=4)
    _remove_templates(dset, templates)

    # Templates are sums of the tones, weighted by the largest eigenmodes
    deproj = data - np.mean(data, axis=-1, keepdims=True)
    selected = deproj[:, tones]
    std = np.std(selected, axis=-1, keepdims=True)
    values, vectors = np.linalg.eig(selected / std @ selected.transpose(0, 2, 1))
    clean = deproj.copy()
    for i in range(2):
        order = np.argsort(values[i])[::-1][: templates.shape[1]]
        for mode, template in zip(order, templates[i], strict=True):
            expected = np.real(vectors[i][:, mode]) @ selected[i]
            assert abs(np.corrcoef(expected, template)[0, 1]) == pytest.approx(1)
            corr = clean[i] @ expected / (expected @ expected)
            clean[i] -= np.outer(corr, expected)
    np.testing.assert_allclose(dset[:], clean, rtol=0, atol=1e-7)


@pytest.mark.parametrize('n_cut', [0, 244])
@pytest.mark.parametrize('n_per_segment', [256, 1024, 4001])
def test_welch(data, dset, n_cut, n_per_segment):
    """The PSD is the same as Welch's method on all the data, with or without a cut."""
    tones = np.array([1, 4, 5])
    norm = np.arange(1, N_TONES + 1)[np.newaxis, :, np.newaxis]
    freq, psd = _welch_in_chunks(dset, norm, tones, FS, n_per_segment, n_cut)

    selected = (data / norm)[:, tones, n_cut : N_SAMPLES - n_cut]
    expected_freq, expected = signal.welch(selected, FS, nperseg=n_per_segment)
    np.testing.assert_array_equal(freq, expected_freq)
    np.testing.assert_allclose(psd, expected, rtol=1e-9)
