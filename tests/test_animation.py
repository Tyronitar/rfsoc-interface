"""Tests for creating and saving animations."""

import io
import shutil

import matplotlib.pyplot as plt
import numpy as np
import pytest
from matplotlib.backends.backend_agg import FigureCanvasAgg

from rfsocinterface.core import utils
from rfsocinterface.core.data.map import shrink_video


def test_shrink_video():
    """Frames are averaged down to the maximum size, and never enlarged."""
    rng = np.random.default_rng(0)
    video = rng.integers(0, 256, (3, 20, 40, 3), dtype=np.uint8)
    shrunk = shrink_video(video, 10, 20)
    assert shrunk.shape == (3, 10, 20, 3)
    expected = video.reshape(3, 10, 2, 20, 2, 3).mean(axis=(2, 4))
    np.testing.assert_allclose(shrunk, expected, atol=1)
    np.testing.assert_array_equal(shrink_video(video, 100, 100), video)


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='requires ffmpeg')
def test_save_image_animation_matches_savefig(tmp_path, monkeypatch):
    """Frames are identical to redrawing the whole figure, which is left unchanged."""
    rng = np.random.default_rng(0)
    data = rng.random((4, 2, 12, 15))
    fig, axes = plt.subplots(2, 1, sharex=True, gridspec_kw={'hspace': 0})
    canvas = FigureCanvasAgg(fig)
    images = []
    for ax in axes:
        image = ax.imshow(np.zeros((12, 15)), vmin=0, vmax=1, extent=(0, 3, 2, 0))
        utils.add_colorbar(fig, ax, image, 'Signal')
        images.append(image)
    original_dpi = fig.dpi

    def update(i_frame: int):
        for image, frame in zip(images, data[i_frame], strict=True):
            image.set_array(frame)

    frames = []
    grab_frame = utils._CanvasFFMpegWriter.grab_frame  # noqa: SLF001

    def record_frame(self, **kwargs):
        frames.append(np.array(self.fig.canvas.buffer_rgba()))
        grab_frame(self, **kwargs)

    monkeypatch.setattr(utils._CanvasFFMpegWriter, 'grab_frame', record_frame)  # noqa: SLF001
    savefile = tmp_path / 'animation.mp4'
    utils.save_image_animation(fig, update, len(data), images, savefile, fps=10, dpi=90)

    assert savefile.stat().st_size > 0
    assert fig.canvas is canvas
    assert fig.dpi == original_dpi
    assert not any(image.get_animated() for image in images)
    assert len(frames) == len(data)
    for i_frame, frame in enumerate(frames):
        update(i_frame)
        buffer = io.BytesIO()
        fig.savefig(buffer, format='rgba', dpi=90)
        expected = np.frombuffer(buffer.getvalue(), np.uint8).reshape(frame.shape)
        np.testing.assert_array_equal(frame, expected)
    plt.close(fig)
