"""Tests for filling in the data from missed packets."""

import h5py
import numpy as np
import pytest

from rfsocinterface.core.data.utils import (
    find_missed_packets_with_indices,
    interpolate_missing_data,
)

FS = 488.28125


@pytest.mark.parametrize('n_missed', [1, 2, 5])
def test_missing_samples_are_interpolated_at_their_own_times(n_missed):
    """A smooth signal is recovered at each of the missed samples."""
    n_samples = 400
    t = np.arange(n_samples) / FS
    signal = np.stack([100 + 50 * t + 900 * t**2, 20 - 80 * t + 300 * t**2])
    missed = np.arange(200, 200 + n_missed)
    # The index of the first packet is arbitrary
    received = np.setdiff1d(np.arange(n_samples), missed)
    packet_indices = received + 1000

    with h5py.File('missed.h5', 'w', driver='core', backing_store=False) as f:
        adc_i = f.create_dataset('adc_i', data=signal[:, received])
        adc_q = f.create_dataset('adc_q', data=-signal[:, received])
        timestamp = f.create_dataset('timestamp', data=t)
        output = f.create_dataset('output', shape=(2, 2, n_samples), dtype='f8')
        pps = f.create_dataset('pps', data=np.ones(n_samples, dtype=np.uint8))
        indices = f.create_dataset(
            'indices', shape=(0,), maxshape=(None,), dtype=np.uint32
        )
        interpolate_missing_data(
            adc_i,
            adc_q,
            timestamp,
            output,
            pps,
            indices,
            packet_indices,
            find_missed_packets_with_indices(packet_indices),
            np.arange(2),
        )
        np.testing.assert_array_equal(indices[:], missed)
        np.testing.assert_allclose(output[0][:, missed], signal[:, missed], rtol=1e-6)
        np.testing.assert_allclose(output[1][:, missed], -signal[:, missed], rtol=1e-6)
        assert not pps[missed].any()
