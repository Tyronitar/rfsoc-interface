"""Tests for the progress dialogs."""

import pytest

from rfsocinterface.gui.widgets import IncrementalProgressDialog


@pytest.mark.parametrize('method, cancels', [('finish', False), ('close', True)])
def test_finish_does_not_cancel(qtbot, method, cancels):
    """Closing a progress dialog cancels the work, but finishing it doesn't."""
    pd = IncrementalProgressDialog('Working...', 'Cancel', 0, 10)
    qtbot.addWidget(pd)
    cancelled = []
    pd.canceled.connect(lambda: cancelled.append(True))
    pd.show()

    getattr(pd, method)()

    assert not pd.isVisible()
    assert bool(cancelled) == cancels
