"""Dialogs for analyzing calibration sweep results."""

from __future__ import annotations

import matplotlib as mpl

mpl.use('QtAgg')

import contextlib
import logging
import re
import time
import warnings
from collections.abc import Callable
from pathlib import Path
from threading import Thread
from typing import Any, Concatenate, override

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.backend_bases import MouseButton, MouseEvent, PickEvent
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
from pdfjs_viewer import PDFViewerWidget
from PySide6.QtCore import QCoreApplication, Qt, Slot
from PySide6.QtGui import QCloseEvent, QDoubleValidator
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSizeGrip,
    QSizePolicy,
    QSpacerItem,
    QVBoxLayout,
    QWidget,
)

from rfsocinterface.core.params import RFSoCParameters
from rfsocinterface.core.rfsoc import RFSoCWrapper
from rfsocinterface.core.sweeps import (
    DEFAULT_NCOLS,
    LoSweepData,
    PowerSweepData,
    ResonatorData,
)
from rfsocinterface.core.utils import (
    BAD_RESONANCE_COLOR,
    COLLIDED_RESONANCE_COLOR,
    DEFAULT_PARAMS_DIRECTORY,
    DOUBLE_RESONANCE_COLOR,
    FLAGGED_RESONANCE_COLOR,
    OFF_RESONANCE_COLOR,
    ON_RESONANCE_COLOR,
    ChanmaskValue,
    convert_path,
    ensure_path,
    reset_axes,
)
from rfsocinterface.gui.uic.lodiagnostics_ui import Ui_Dialog as Ui_DiagnosticsDialog
from rfsocinterface.gui.uic.loresonator_ui import Ui_Dialog as Ui_ResonatorDialog
from rfsocinterface.gui.widgets import (
    IncrementalProgressDialog,
    Section,
    ToolbarCanvas,
    get_num_value,
    make_progress_dialog_incrementer,
)

_logger = logging.getLogger(__name__)

DPI = 100

# Max x difference in Hz to count as the mouse being close to the line
RTOL_EPSILON = 1e-6
ATOL_EPSILON = 50e3  # 50 KHz


class ResonatorDialog(QDialog, Ui_ResonatorDialog):
    """Window displaying information about the resonator.

    Attributes:
        resonator (ResonatorData): The data for the resonator corresponding to this
            window.
        dragging (bool): Whether the line is currently being dragged.
        ax (plt.Axes): The axes in which the data is plotted.
        figcanvas (matplotlib.backends.backend_qtagg.FigureCanvasQTAgg): The canvas
            responsible for drawing / displaying the plot.
        error_label (QLabel | None): The error label to display when the provided
            frequency is outside of the bounds of the plot. If None, then there is no
            error.
    """

    def __init__(self, resonator: ResonatorData, parent: QWidget | None = None):
        """Initialize a ResonatorWindow."""
        super().__init__(parent=parent)
        self.setupUi(self)
        self.layout().addWidget(QSizeGrip(self))
        self.layout().setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.setSizeGripEnabled(True)

        self.resonator = resonator
        self.dragging = False
        self.error_label = None

        self.setWindowTitle(f'Resonator {self.resonator.idx}')

        # Setup the plot
        self.setup_connections()
        self.replot_figure(self.resonator.plot)
        # fig = self.resonator.plot()
        # self.set_figure(fig)
        self.canvas.line.set_label('New Frequency')
        self.axes.axvline(
            self.resonator.tone,
            0,
            1,
            color='gray',
            linestyle='--',
            label='Old Frequency',
        )
        self.axes.legend()

        # Fill in the necessary values in the UI
        self.old_freq_value_label.setText(f'{self.resonator.tone * 1e-6:.5f}')
        self.depth_value_label.setText('N/A')  # TODO: Resonance depth
        self.initial_chanmask = self.resonator.chanmask
        self.current_chanmask = self.resonator.chanmask
        self.set_chanmask(self.current_chanmask)

        # Temporary values for saving / undoing changes
        self.temp_fit_f0 = resonator.fit_f0
        self.temp_fit_qc = resonator.fit_qc
        self.temp_fit_qi = resonator.fit_qi

        # Setup text validator
        freq_range = self.axes.get_xlim()
        self.validator = QDoubleValidator(
            freq_range[0] * 1e-6, freq_range[1] * 1e-6 + 0.001, 9, parent=self
        )
        self.new_freq_lineEdit.setValidator(self.validator)

        # Setup connections to signals
        self.buttonBox.accepted.connect(self.accept_changes)
        # self.buttonBox.rejected.connect(self.reject)
        self.buttonBox.button(QDialogButtonBox.StandardButton.Reset).clicked.connect(
            self.reset_freq
        )
        self.buttonBox.button(QDialogButtonBox.StandardButton.Reset).clicked.connect(
            self.reset_chanmask
        )
        self.buttonBox.button(QDialogButtonBox.StandardButton.Cancel).clicked.connect(
            self.reject_changes
        )
        self.refit_pushButton.clicked.connect(self.refit)
        self.new_freq_lineEdit.textEdited.connect(self.change_freq)

        # This line will call change_freq since the signal has been connected
        self.move_line(self.resonator.fit_f0)

    @property
    def figure_canvas(self) -> FigureCanvas:
        """Return the canvas's FigureCanvas."""
        return self.canvas.figure_canvas

    @property
    def figure(self) -> Figure:
        """Return the canvas's figure."""
        return self.canvas.figure

    @property
    def axes(self) -> plt.Axes:
        """Return the axes."""
        return self.figure.axes[0]

    @property
    def _editing(self) -> bool:
        """Return whether the plot is in editing mode."""
        return self.canvas.canvas.editing

    def accept_changes(self):
        """Handle accepting changes."""
        self.resonator.fit_f0 = self.temp_fit_f0
        self.resonator.fit_qc = self.temp_fit_qc
        self.resonator.fit_qi = self.temp_fit_qi
        self.resonator.chanmask = self.current_chanmask
        plt.close(self.figure)
        self.accept()

    def reject_changes(self):
        """Handle rejecting changes."""
        plt.close(self.figure)
        self.reject()

    def move_line(self, x: float, update_line_edit: bool = True):
        """Move the line to the specified x value."""
        self.temp_fit_f0 = x
        self.canvas.line.set_xdata([x, x])
        self.figure_canvas.draw_idle()
        self.delta_value_label.setText(f'{(x - self.resonator.tone) * 1e-3:.3f}')
        if update_line_edit:
            self.new_freq_lineEdit.setText(f'{x * 1e-6:.9f}')

    def set_chanmask(self, val: int):
        """Set the chanmask to the specified value."""
        match val:
            case ChanmaskValue.ON_RESONANCE:
                self.onres_radioButton.click()
            case ChanmaskValue.OFF_RESONANCE:
                self.offres_radioButton.click()
            case ChanmaskValue.COLLIDED:
                self.collided_res_radioButton.click()
            case ChanmaskValue.DOUBLE_RESONANCE:
                self.double_res_radioButton.click()
            case ChanmaskValue.LOW_RESPONSE:
                self.low_response_radioButton.click()
            case _:
                self.bad_res_radioButton.click()

    def refit(self):
        """Refit the resonator."""
        fit_f0, fit_qc, fit_qi = self.resonator.fit(
            self.resonator.data.df, self.temp_fit_f0
        )
        self.temp_fit_f0 = fit_f0
        self.temp_fit_qc = fit_qc
        self.temp_fit_qi = fit_qi
        self.move_line(np.real(fit_f0))

    def reset_freq(self):
        """Reset the line to the initial frequency."""
        self.move_line(self.resonator.fit_f0)

    def reset_chanmask(self):
        """Reset the chanmask value to its initial value."""
        self.set_chanmask(self.initial_chanmask)

    def change_freq(self):
        """Handle changes to the frequency in the lineEdit."""
        freq_range = self.axes.get_xlim()
        new_freq = self.new_freq_lineEdit.text()

        valid = self.validator.validate(new_freq, 0)[0]

        if valid != QDoubleValidator.State.Acceptable:  # Value is invalid
            # Highlight in red
            self.new_freq_lineEdit.setStyleSheet(
                'background-color: "#FFCCCC"; border: 1px solid red;'
            )

            # Create the error_label if needed
            if self.error_label is None:
                self.error_label = QLabel(self)
                self.error_label.setText(
                    f'New frequency must be in the range '
                    f'[{freq_range[0] * 1e-6:.3f}, {freq_range[1] * 1e-6:.3f}] MHz'
                )
                self.error_label.setStyleSheet('color: red;')
                self.formLayout.insertRow(2, None, self.error_label)
        else:  # Value is valid
            # Remove the error label since the value is valid
            if self.error_label is not None:
                self.new_freq_lineEdit.setStyleSheet('')
                self.formLayout.removeRow(self.error_label)
                self.error_label = None
            self.new_freq_lineEdit.setStyleSheet('')

            # Update the line's position
            new_freq = float(new_freq) * 1e6  # Convert MHz to Hz
            self.move_line(new_freq, update_line_edit=False)

    def setup_connections(self):
        """Setup signal connections."""
        # Setup the event handling logic to click and drag the line
        self.figure_canvas.mpl_connect('button_press_event', self.mouse_press)
        self.figure_canvas.mpl_connect('button_release_event', self.mouse_release)
        self.figure_canvas.mpl_connect('motion_notify_event', self.mouse_move)

        self.resonance_buttonGroup.buttonClicked.connect(self.swap_chanmask)

    @Slot(QRadioButton)
    def swap_chanmask(self, button: QRadioButton):
        """Change the chanmask value for this resonator."""
        match button:
            case self.onres_radioButton:
                self.current_chanmask = ChanmaskValue.ON_RESONANCE
                if self.resonator.flagged:
                    self.axes.set_facecolor(FLAGGED_RESONANCE_COLOR)
                else:
                    self.axes.set_facecolor(ON_RESONANCE_COLOR)
            case self.offres_radioButton:
                self.current_chanmask = ChanmaskValue.OFF_RESONANCE
                self.axes.set_facecolor(OFF_RESONANCE_COLOR)
            case self.collided_res_radioButton:
                self.current_chanmask = ChanmaskValue.COLLIDED
                self.axes.set_facecolor(COLLIDED_RESONANCE_COLOR)
            case self.double_res_radioButton:
                self.current_chanmask = ChanmaskValue.DOUBLE_RESONANCE
                self.axes.set_facecolor(DOUBLE_RESONANCE_COLOR)
            case self.bad_res_radioButton | self.low_response_radioButton:
                self.current_chanmask = ChanmaskValue.MISC_BAD
                self.axes.set_facecolor(BAD_RESONANCE_COLOR)
        self.figure_canvas.draw_idle()

    def set_figure(self, fig: Figure):
        """Change the figure in the canvas."""
        self.canvas.set_figure(fig)

        self.axes = fig.axes[0]
        # self.figcanvas = self.canvas.canvas

        self.setup_connections()

        self.adjustSize()

    def replot_figure[**P](
        self,
        plotting_function: Callable[Concatenate[Figure, P], None],
        *args: P.args,
        **kwargs: P.kwargs,
    ):
        """Replot inside the figure."""
        self.canvas.replot_figure(plotting_function, *args, **kwargs)

    def close_to_line(self, xdata: float, epsilon: float = RTOL_EPSILON) -> bool:
        """Return whether a value is close to the line."""
        return np.allclose(self.canvas.line.get_xdata()[0], xdata, rtol=epsilon)

    def mouse_release(self, event: MouseEvent):
        """Handle releasing a mouse button."""
        if not self._editing:
            return
        if event.button != 1:
            return  # Not left click
        if event.inaxes != self.axes:
            return  # Not inside the plot

        if self.dragging:
            # Stop dragging and update the line's position
            self.dragging = False
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            self.move_line(event.xdata)

    def mouse_press(self, event: MouseEvent):
        """Handle left clicking."""
        if not self._editing:
            return
        if event.button != 1:
            return  # Not left button
        if event.inaxes != self.axes:
            return  # Not in the plot

        # Move the line to the mouse when double clicking
        if event.dblclick:
            self.move_line(event.xdata)

        # Begin dragging if close to the line
        if self.close_to_line(event.xdata):
            self.dragging = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouse_move(self, event: MouseEvent):
        """Handle mouse movement."""
        if not self._editing:
            return
        # If mouse moves out of plot, unhighlight the line and stop dragging
        if event.inaxes != self.axes:
            self.canvas.line.set_linewidth('1.5')
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.dragging = False
            self.figure_canvas.draw_idle()
            return
        if not self.dragging:
            # Check if the mouse is close to the line and highlight it if so
            if self.close_to_line(event.xdata):
                self.canvas.line.set_linewidth('3')
                self.setCursor(Qt.CursorShape.OpenHandCursor)
            else:
                self.canvas.line.set_linewidth('1.5')
                self.setCursor(Qt.CursorShape.ArrowCursor)
            self.figure_canvas.draw_idle()
            return

        # Moving while holding left mouse and dragging, so update the line's position
        self.move_line(event.xdata)


class DiagnosticsDialog(QDialog, Ui_DiagnosticsDialog):
    """Window displaying all resonator plots.

    Attributes:
        sweep (LoSweepData): The relevant LO sweep data.
    """

    def __init__(
        self,
        sweep_data: LoSweepData,
        rfsoc: RFSoCWrapper | None = None,
        channel: int | None = None,
        parent: QWidget | None = None,
    ):
        """Initialize a DiagnosticsWindow."""
        super().__init__(parent=parent)
        self.setupUi(self)
        self.setSizeGripEnabled(True)
        self.set_sweep(sweep_data)
        self.savefile = convert_path(sweep_data.filename)
        self.flagged_checkBox.clicked.connect(self.toggle_unflagged)
        self.buttonBox.clicked.connect(self.click_button_box)
        self.save_plots_pushButton.clicked.connect(self.save_plots_as)

        self.edited = False
        self.redrawn_axes = set()
        self.rfsoc = rfsoc
        self.channel = channel
        if rfsoc is not None and channel is None:
            raise ValueError('Must specify a channel when `rfsoc` is set.')

    def set_window_name(self, name: str):
        """Set the dialog's window name."""
        self.setWindowTitle(
            QCoreApplication.translate('Dialog', f'LO Sweep Diagnostics - {name}', None)
        )

    def click_button_box(self, button: QAbstractButton):
        """Handle clicking an optiona in the QDialogButtonBox."""
        if (
            self.buttonBox.buttonRole(button)
            == QDialogButtonBox.ButtonRole.DestructiveRole
        ):
            self.close_without_saving()
        elif (
            self.buttonBox.buttonRole(button) == QDialogButtonBox.ButtonRole.AcceptRole
        ):
            self.accept()

    def set_sweep(self, sweep_data: LoSweepData):
        """Set the sweep data to use for this dialog."""
        self.sweep_data = sweep_data
        self.update_median_shift()

    def save_plots(self):
        """Save the plots to a pdf."""
        savefile = self.savefile.with_suffix('.pdf')
        self.get_figure().savefig(savefile)
        _logger.info(f'Saved plots to {savefile}')

    def save_plots_as(self):
        """Select a file and save the plots to a pdf."""
        folder = self.savefile.parent
        fname, _ = QFileDialog.getSaveFileName(
            parent=self,
            caption='Save Plot',
            dir=str(folder),
            filter='Images (*.png *.jpg *.xpm);;PDF (*.pdf);;All Files (*)',
        )
        if fname:
            fig = self.get_figure()
            if Path(fname).suffix == 'pdf':
                with PdfPages(fname) as pdf:
                    pdf.savefig(fig)
            else:
                fig.savefig(fname)

    @override
    def accept(self):
        if self.edited:
            self.sweep_data.save()
            if self.rfsoc is not None:
                # Update chanmask if it was edited
                self.rfsoc.set_chanmask(self.channel, self.sweep_data.chanmask)
                self.rfsoc.save_changes_to_params_file(self.channel)

        super().accept()

    @override
    def closeEvent(self, event: QCloseEvent):
        if self.edited and not self.close_without_saving():
            event.ignore()
            return
        event.accept()

    def close_without_saving(self) -> bool:
        """Ensure the user wants to close the dialog without saving changes."""
        if not self.edited:
            self.reject()
            return True

        msg = QMessageBox(
            QMessageBox.Icon.Warning,
            f'Do you want to save the changes you made to {self.savefile.stem}?',
            "Your changes will be lost if you don't save them",
            parent=self,
        )
        msg.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
        )
        msg.setDefaultButton(QMessageBox.StandardButton.Cancel)
        ret = msg.exec()
        match ret:
            case QMessageBox.StandardButton.Save:
                self.accept()
                return True
            case QMessageBox.StandardButton.Cancel:
                return False  # Don't close
            case QMessageBox.StandardButton.Discard:
                self.reject()
                return True
            case _:
                raise RuntimeError(
                    f'Unexpected option returned from QMessageBox: {ret}'
                )

    def click_plot(self, event: MouseEvent):
        """Handle clicking the plots."""
        axes = event.inaxes
        if axes is None or event.button == MouseButton(3):
            self.canvas.select_axis(None)  # Deselect the currently selected plot
        elif event.button == MouseButton(1):
            idx = self.canvas.canvas.figure.axes.index(axes)
            resonator = self.sweep_data.resonator_data[idx]
            if idx not in self.redrawn_axes:
                self.redraw_axes(resonator, axes)
                self.redrawn_axes.add(idx)
            self.canvas.select_axis(axes)  # Select the clicked axes

            # If double clicking, open a new resonator window
            if event.dblclick:
                self.make_resonator_window(resonator)

    def redraw_axes(self, resonator: ResonatorData, ax: plt.Axes):
        """Redraw the specified axes."""
        reset_axes(ax)
        resonator.plot(ax=ax)
        # ax.set_box_aspect(1.0)

        fig = self.get_figure()
        fig.draw_artist(ax.patch)
        fig.draw_artist(ax)

        self.canvas.select_axis(self.canvas.selected_axes)
        self.update_median_shift()

    def update_median_shift(self):
        """Update the median shift value in the GUI."""
        val = np.median(self.sweep_data.difference[self.sweep_data.onres_ind]) * 1e-3
        self.median_shift_label.setText(f'Median shift (KHz): {val:.2f}')

    def set_edited(self):
        """Indicate that there have been changes."""
        self.edited = True
        self.setWindowTitle('*LO Sweep Diagnostics')

    def get_ax_by_index(self, idx: int) -> plt.Axes:
        """Get the desired axes by index."""
        return self.get_figure().get_axes()[idx]

    @Slot(int)
    def handle_resonator_dialog_finish(self, result: int):
        """Handle a resonator dialog completing."""
        dialog: ResonatorDialog = self.sender()
        resonator = dialog.resonator
        ax = self.get_ax_by_index(resonator.idx)
        if result == QDialog.DialogCode.Accepted:
            self.set_edited()
            self.canvas.set_edited(resonator.idx)
        self.redraw_axes(resonator, ax)

    def make_resonator_window(self, resonator: ResonatorData):
        """Create and open a ResonatorWindow using the provided ResonatorData."""
        rw = ResonatorDialog(resonator, parent=self)
        rw.finished.connect(self.handle_resonator_dialog_finish)
        # rw.accepted.connect(self.set_edited)

        rw.show()

    def set_figure(self, fig: Figure):
        """Set the figure for the dialog's canvas."""
        fig.canvas.mpl_connect('button_press_event', self.click_plot)
        self.canvas.set_figure(fig)
        self.canvas.set_flagged(self.sweep_data.flagged)

    def get_width_in_inches(self) -> float:
        """Get the dialog's width in inches."""
        width_pixels = self.canvas.width()
        screen_dpix = self.screen().logicalDotsPerInchX()
        return width_pixels / screen_dpix

    def plot(
        self, callback: Callable | None = None, fig: Figure | None = None
    ) -> Figure | None:
        """Plot all of the resonators."""
        if not self.isHidden():
            # Get the width of the window and determine how many columns will fit
            width = self.get_width_in_inches()
            ncols = int(np.floor(width))
        else:
            ncols = DEFAULT_NCOLS

        if fig is None:
            nrows = int(np.ceil(self.sweep_data.n_tones / ncols))
            fig = plt.figure(figsize=(ncols, nrows))
            for i in range(1, self.sweep_data.n_tones + 1):
                ax = fig.add_subplot(nrows, ncols, i, xticks=[], yticks=[])
                # ax.set_aspect('equal', adjustable='box')
                ax.set_box_aspect(1.0)

        res = self.sweep_data.plot(ncols, callback=callback, fig=fig)

        # Only continue it if the plotting wasn't canceled
        if res is not None:
            #     # self.set_figure(res)
            return res
        return None

    def toggle_unflagged(self):
        """Toggle whether the unflagged resonator plots are shown."""
        self.canvas.set_flagged(self.sweep_data.flagged)
        if self.flagged_checkBox.isChecked():
            self.canvas.hide_unflagged()
        else:
            self.canvas.show_all()

    def get_figure(self) -> Figure:
        """Return the window's figure."""
        return self.canvas.canvas.figure

    @classmethod
    @ensure_path(1)
    def from_h5(
        cls, filepath: Path, parent: QWidget | None = None
    ) -> DiagnosticsDialog:
        """Create a DiagnosticsDialog from an HDF5 file."""
        sweep_data = LoSweepData.load(filepath)
        dialog = cls(sweep_data, parent=parent)
        dialog.plot_and_show()

        return dialog

    def plot_and_show(self):
        """Plot the sweep and show the results."""
        pd = IncrementalProgressDialog(
            'Plotting LO sweep...',
            'Cancel',
            0,
            self.sweep_data.n_tones,
            parent=self,
        )
        pd.setWindowTitle('Opening Lo Sweep Diagnostics')
        pd.setAutoClose(True)
        pd.setValue(0)
        pd.show()

        QApplication.processEvents()
        increment_progress = make_progress_dialog_incrementer(pd)

        fig = self.plot(callback=increment_progress)
        self.set_figure(fig)
        self.show()


def line_picker(line: plt.Line2D, event: MouseEvent, epsilon: float = ATOL_EPSILON):
    """Picker for selecting a line close to the mouse."""
    return np.allclose(np.real(line.get_xdata()[0]), event.xdata, atol=epsilon), {}


class SaveParamsDialog(QDialog):
    """Dialof for saving to a parameters file."""

    def __init__(self, parent: QWidget | None = None):
        """Initialize a SaveParamsDialog."""
        super().__init__(parent=parent)
        self.setup_ui()

    def setup_ui(self):
        """Initialize the dialog."""
        layout = QGridLayout()

        self.setWindowTitle('Save New Parameters File')

        self.label = QLabel('Enter New Tile Name:', parent=self)
        self.lineEdit = QLineEdit(parent=self)
        font_metrics = self.lineEdit.fontMetrics()
        # Calculate width for 30 'x' characters plus some padding
        width = font_metrics.horizontalAdvance('x' * 30) + 10
        self.lineEdit.setMinimumWidth(width)

        self.pushButton = QPushButton('Choose From File...', parent=self)
        self.pushButton.clicked.connect(self.choose_from_file)
        self.buttonBox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.buttonBox.accepted.connect(self.accept)
        self.buttonBox.rejected.connect(self.reject)

        layout.addWidget(self.label, 0, 0)
        layout.addWidget(self.lineEdit, 0, 1)
        layout.addWidget(self.pushButton, 0, 2)
        layout.addWidget(self.buttonBox, 1, 0, 1, -1)
        self.setLayout(layout)

    def choose_from_file(self):
        """Choose the tile from an existing file."""
        fname, _ = QFileDialog.getOpenFileName(
            parent=self,
            caption='Select Parameters File',
            dir=DEFAULT_PARAMS_DIRECTORY,
            filter='HDF5 (*.h5);;All Files (*)',
        )
        if fname:
            path = Path(fname).with_suffix('.h5')
            if re.match(r'^params_tile_', path.stem):
                tile_name = path.stem[12:]
                self.lineEdit.setText(tile_name)

    def get_current_tile_name(self) -> str:
        """Return the current tile name in the line edit."""
        return self.lineEdit.text()

    def check_overwrite(self, path: Path) -> bool:
        """Confirm with the user if overwriting an exisitng file."""
        msg = QMessageBox(
            QMessageBox.Icon.Warning,
            f'Overwriting "{path.name}"',
            f'"{path.name}" already exists. '
            'Save anyway and overwrite the existing file?',
            parent=self,
        )
        msg.setStandardButtons(
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel
        )
        msg.setDefaultButton(QMessageBox.StandardButton.Cancel)
        ret = msg.exec()
        match ret:
            case QMessageBox.StandardButton.Save:
                return True
            case QMessageBox.StandardButton.Cancel:
                return False  # Don't close
            case _:
                raise RuntimeError(
                    f'Unexpected option returned from QMessageBox: {ret}'
                )

    @override
    def accept(self):
        tile_name = self.get_current_tile_name()
        if tile_name:
            path = Path(DEFAULT_PARAMS_DIRECTORY) / f'params_tile_{tile_name}.h5'
            if path.exists():
                overwrite = self.check_overwrite(path)
                if not overwrite:
                    return None
            return super().accept()
        return None


class BlindSweepDialog(QDialog):
    """Dialog for analyzing the results of a blind sweep."""

    def __init__(self, data: LoSweepData, parent: QWidget | None = None):
        """Initializea BlindSweepDialog."""
        super().__init__(parent)
        self.setup_ui()
        self.setSizeGripEnabled(True)
        # self.canvas.add_edit_button()
        # self.canvas.add_add_button(self.add_line)
        # self.canvas.add_remove_button(self.remove_line)
        # self.canvas.add_undo_button(self.undo)
        # self.canvas.add_redo_button(self.redo)
        self.setup_connections()

        self.data = data
        self.f0 = data.detector_f
        self.selected_line = None
        self.dragging = False
        self.action_stack: list[tuple[str, Any]] = []
        self.stack_pointer = -1
        self._cancelled = False

    def cancel(self):
        """Cancel refitting / plotting of the data."""
        self._cancelled = True
        self.data.cancel_fit()
        self.data.cancel_plot()

    def setup_ui(self):
        """Setup the dialog."""
        layout = QGridLayout()

        self.canvas = ToolbarCanvas(
            parent=self,
            add_edit=True,
            add_function=self.add_line,
            add_description='Add a vertical line to the plot.',
            remove_function=self.remove_line,
            remove_description='Remove the currently selected line from the plot.',
            undo_function=self.undo,
            redo_function=self.redo,
        )
        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        button_box.accepted.connect(self.save_tones)
        button_box.rejected.connect(self.close_without_saving)

        pdf_button = QPushButton('Generate PDF', parent=self)
        pdf_button.clicked.connect(self.generate_pdf)

        layout.addWidget(self.canvas, 0, 0, 1, -1)
        layout.addWidget(pdf_button, 1, 1)
        layout.addWidget(button_box, 2, 0, 1, -1)
        self.setLayout(layout)

    def set_window_name(self, name: str):
        """Set the name of the window."""
        self.setWindowTitle(
            QCoreApplication.translate(
                'Dialog', f'Fitted Resonance Adjustment - {name}', None
            )
        )

    def _handle_save_params_finished(self, result: int):
        dialog: SaveParamsDialog = self.sender()
        if result == QDialog.DialogCode.Accepted:
            tile_name = dialog.get_current_tile_name()
            f0 = np.real(np.array([line.get_xdata()[0] for line in self.get_vlines()]))
            bb_freqs = f0 - self.data.f_center
            bb_freqs = np.sort(bb_freqs)
            params = RFSoCParameters.from_tile_name(tile_name, 'a')
            if params is None:
                params = RFSoCParameters.new_file(tile_name, bb_freqs.size)
                params.f_center = self.data.f_center
            params.baseband_freqs[:] = bb_freqs
            self.accept()

    def save_tones(self):
        """Save the new tones to a parameters file."""
        self.tile_name_dialog = SaveParamsDialog(parent=self)
        self.tile_name_dialog.finished.connect(self._handle_save_params_finished)
        self.tile_name_dialog.open()

    def close_without_saving(self):
        """Ensure the user wants to close the dialog without saving changes."""
        msg = QMessageBox(
            QMessageBox.Icon.Warning,
            'Close without saving?',
            "Your changes will be lost if you don't save them",
            parent=self,
        )
        msg.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
        )
        msg.setDefaultButton(QMessageBox.StandardButton.Cancel)
        ret = msg.exec()
        match ret:
            case QMessageBox.StandardButton.Save:
                self.save_tones()
            case QMessageBox.StandardButton.Cancel:
                pass
            case QMessageBox.StandardButton.Discard:
                super().reject()
            case _:
                raise RuntimeError(
                    f'Unexpected option returned from QMessageBox: {ret}'
                )

    @override
    def reject(self):
        self.close_without_saving()

    @property
    def figure_canvas(self) -> FigureCanvas:
        """Return the canvas's figure canvas."""
        return self.canvas.figure_canvas

    @property
    def figure(self) -> Figure:
        """Return the canvas's figure."""
        return self.canvas.figure

    @property
    def axes(self) -> plt.Axes:
        """Return the axes."""
        return self.figure.axes[0]

    @property
    def _editing(self) -> bool:
        """Return whether the plot is in editing mode."""
        return self.canvas.editing

    @property
    def n_tones(self) -> int:
        """The number of tones in the sweep."""
        return self.data.n_tones

    def get_vlines(self) -> list[plt.Line2D]:
        """Get the vertical lines in the plot."""
        # The first n_tones lines should be the S21 traces for each tone
        return self.axes.lines[self.n_tones :]

    def find_resonances(self, callback: Callable | None = None, **kwargs):
        """Find new resonances."""
        f0, depths = self.data.find_resonances(**kwargs)
        self.f0 = f0
        self.depths = depths
        if callback is not None:
            callback()

    def find_resonances_and_plot(self, callback: Callable | None = None, **kwargs):
        """Find new resonances and plot the results."""
        self.find_resonances(**kwargs)
        self.plot(callback=callback)

    def plot(self, callback: Callable | None = None):
        """Plot the blind swep fit results."""
        self.replot_figure(self.data.plot_blind_sweep, self.f0, callback=callback)
        # fig = self.data.plot_blind_sweep(f0)
        # self.set_figure(fig)

    def generate_pdf(self):
        """Generate a plot for each probe tone with nearby identifed resonances."""
        # Get the savefile
        filename, _ = QFileDialog.getSaveFileName(
            parent=self,
            caption='Save PDF',
            dir='blind_sweep.pdf',  # TODO: Get the directory the sweep is saved to (or today's date)
            filter='PDF (*.pdf);;All Files (*)',
        )
        if filename:
            pd = IncrementalProgressDialog(
                'Generating PDF of new resonances...',
                'Cancel',
                0,
                self.data.n_tones,
                parent=self,
            )
            pd.setWindowTitle('Generating PDF')
            pd.canceled.connect(self.data.cancel_plot)
            pd.setValue(0)
            pd.show()
            increment_progress = make_progress_dialog_incrementer(pd)
            self.data.plot_new_resonances(
                self.f0, savefile=filename, callback=increment_progress
            )

    def closest_vline(self, x: float) -> tuple[int, plt.Line2D]:
        """Return the closest line to the x value."""
        lines = self.get_vlines()
        x_pos = [line.get_xdata()[0] for line in lines]
        closest_idx = np.argmin(np.abs(np.subtract(x_pos, x)))
        return closest_idx, lines[closest_idx]

    def setup_connections(self):
        """Setup the event handling logic to click and drag the line."""
        self.figure_canvas.mpl_connect('button_press_event', self.mouse_press)
        self.figure_canvas.mpl_connect('button_release_event', self.mouse_release)
        self.figure_canvas.mpl_connect('motion_notify_event', self.mouse_move)
        self.figure_canvas.mpl_connect('pick_event', self.pick_line)

    def replot_figure[**P](
        self,
        plotting_function: Callable[Concatenate[Figure, P], None],
        *args: P.args,
        **kwargs: P.kwargs,
    ):
        """Replot inside the figure."""
        self.canvas.replot_figure(plotting_function, *args, **kwargs)
        for line in self.get_vlines():
            line.set_picker(line_picker)
            line.set_pickradius(10)

    def set_figure(self, fig: Figure):
        """Change the figure in the canvas."""
        self.canvas.set_figure(fig)

        self.axes = fig.axes[0]
        self.figure_canvas = self.canvas.canvas

        self.axes = fig.axes[0]

        self.setup_connections()

        self.adjustSize()

    def move_selected_line(self, x: float, add_to_stack: bool = False):
        """Move the currentyl selected line to the specified x value."""
        if add_to_stack:
            self.push_to_stack(
                'move_line', self.selected_line, self.selected_line_start, x
            )

        self.selected_line.set_xdata([x, x])
        self.axes.draw_artist(self.selected_line)
        self.figure_canvas.draw_idle()

    def close_to_line(
        self, line: plt.Line2D, xdata: float, epsilon: float = ATOL_EPSILON
    ) -> bool:
        """Return whether a value is close to a line."""
        return np.allclose(line.get_xdata()[0], xdata, atol=epsilon)

    def add_line(self):
        """Add a new vertical line to the plot."""
        if not self._editing:
            return
        xlims = self.axes.get_xlim()
        x = (xlims[0] + xlims[1]) / 2
        line = self.axes.axvline(x, color='red')
        self.figure_canvas.draw_idle()
        line.set_picker(line_picker)
        line.set_pickradius(10)

        self.push_to_stack('add_line', line, x)

    def push_to_stack(self, action: str, *data):
        """Add an action to the undo/rdo stack."""
        self.stack_pointer += 1
        self.action_stack = self.action_stack[: self.stack_pointer]
        self.action_stack.append((action, *data))
        # print(f'Pushed action "{action}" to stack with data {data}')

    def undo(self):
        """Undo the last action."""
        # If nothing to undo return
        if len(self.action_stack[: self.stack_pointer + 1]) == 0:
            return
        action, *data = self.action_stack[self.stack_pointer]
        # print(f'UNDO: action={action} with data {data}')
        match action:
            case 'move_line':
                line, old_x, _ = data
                line.set_xdata([old_x, old_x])
            case 'add_line':
                line, _ = data
                line.remove()
            case 'remove_line':
                line, _ = data
                self.axes.add_artist(line)
                # line.set_picker(line_picker)
                # line.set_pickradius(10)
            case _:
                raise NotImplementedError(
                    f'Undoing action "{action}" is not yet supported.'
                )

        self.figure_canvas.draw_idle()
        self.stack_pointer -= 1

    def redo(self):
        """Redo the last undone action."""
        # If nothing to redo return
        if self.stack_pointer + 2 > len(self.action_stack):
            return
        action, *data = self.action_stack[self.stack_pointer + 1]
        # print(f'REDO: action={action} with data {data}')
        match action:
            case 'move_line':
                line, _, new_x = data
                line.set_xdata([new_x, new_x])
            case 'add_line':
                line, _ = data
                self.axes.add_artist(line)
            case 'remove_line':
                line, _ = data
                line.remove()
            case _:
                raise NotImplementedError(
                    f'Redoing action "{action}" is not yet supported.'
                )

        self.figure_canvas.draw_idle()
        self.stack_pointer += 1

    def set_selected_line(self, line: plt.Line2D):
        """Set the currently selected line."""
        # Reset previously selected line
        if self.selected_line is not None:
            self.selected_line.set_linewidth('1.5')
            self.selected_line.set_linestyle('-')

        self.selected_line = line

        if line is not None:
            self.selected_line_start = self.selected_line.get_xdata()[0]
            self.selected_line.set_linewidth('3')
            self.selected_line.set_linestyle('--')

    def remove_line(self):
        """Remove a vertical line from the plot."""
        if not self._editing:
            return
        if self.selected_line is not None:
            self.push_to_stack(
                'remove_line', self.selected_line, self.selected_line.get_xdata()[0]
            )
            self.selected_line.remove()
            self.selected_line = None

    def pick_line(self, event: PickEvent):
        """Event handler for picking lines."""
        if not self._editing:
            return

        self.set_selected_line(event.artist)
        # self.dragging = True
        QApplication.restoreOverrideCursor()

    def mouse_release(self, event: MouseEvent):
        """Handle releasing a mouse button."""
        if not self._editing:
            return
        if event.button != 1:
            return  # Not left click
        if event.inaxes != self.axes:
            return  # Not inside the plot

        if self.dragging:
            # Stop dragging and update the line's position
            self.dragging = False
            # self.figure_canvas.set_cursor(Cursors.HAND)
            QApplication.restoreOverrideCursor()
            # QApplication.setOverrideCursor(Qt.CursorShape.OpenHandCursor)
            self.move_selected_line(event.xdata, add_to_stack=True)

    def mouse_press(self, event: MouseEvent):
        """Event handler for mouse presses."""
        if not self._editing:
            return
        if event.button != 1:
            return  # Not left click
        if event.inaxes != self.axes:
            return  # Not inside the plot

        # clicking far away from lines deselects the current line
        _, closest_line = self.closest_vline(event.xdata)
        if not self.close_to_line(closest_line, event.xdata):
            self.set_selected_line(None)
            closest_line.set_linewidth('1.5')

    def mouse_move(self, event: MouseEvent):
        """Handle mouse movement."""
        if not self._editing:
            return
        # If mouse moves out of plot, unhighlight the line and stop dragging
        if event.inaxes != self.axes:
            # if self.selected_line is not None:
            #     self.selected_line.set_linewidth('1.5')
            # self.setCursor(Qt.CursorShape.ArrowCursor)
            # QApplication.restoreOverrideCursor()
            self.dragging = False
            self.figure_canvas.draw_idle()
            return
        if event.button == MouseButton.LEFT and self.selected_line is not None:
            self.dragging = True
            QApplication.setOverrideCursor(Qt.CursorShape.ClosedHandCursor)
        if not self.dragging:
            # Check if the mouse is close to a line and highlight it if so
            _, closest_line = self.closest_vline(event.xdata)
            if self.close_to_line(closest_line, event.xdata):
                closest_line.set_linewidth('3')
                QApplication.setOverrideCursor(Qt.CursorShape.OpenHandCursor)
            else:
                # TODO: The highlighting isn't quite right but ah well

                # Not close to any lines, so unhighlight all lines and reset the cursor
                # for line in self.get_vlines():
                #     if line != self.selected_line:
                #         line.set_linewidth('1.5')
                # if self.selected_line is not None:
                #     self.selected_line.set_linewidth('1.5')
                if closest_line != self.selected_line:
                    closest_line.set_linewidth('1.5')
                QApplication.restoreOverrideCursor()
            self.figure_canvas.draw_idle()
        else:
            # Moving while holding left mouse and dragging,
            # so update the line's position
            self.move_selected_line(event.xdata)


# TODO: Finish this
class PowerSweepDialog(QDialog):
    """Dialog for analyzing power sweep results."""

    def __init__(self, sweep_data: PowerSweepData, parent: QWidget | None = None):
        """Initialize a PowerSweepDialog."""
        super().__init__(parent)

        self.sweep_data = sweep_data
        self.filename = sweep_data.filename.with_suffix('.pdf')
        self.setup_ui()
        self._setup_connections()
        self.setSizeGripEnabled(True)

    def setup_ui(self):
        """Setup the dialog."""
        vlayout = QVBoxLayout()

        # self.document = QPdfDocument(parent=self)
        # self.document.load(str(self.filename))
        # self.pdf_view = QPdfView(
        #     parent=self,
        #     document=self.document,
        #     pageMode=QPdfView.PageMode.MultiPage,
        #     zoomMode=QPdfView.ZoomMode.FitToWidth,
        # )
        # vlayout.addWidget(self.pdf_view)

        self.pdf_viewer = PDFViewerWidget(parent=self, preset='simple')
        self.pdf_viewer.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding
        )
        self.try_load_pdf()
        vlayout.addWidget(self.pdf_viewer)

        self.section = Section(parent=self, animation_duration=0)
        section_layout = QGridLayout()
        self.percentile_label = QLabel('Baseline Percentage', parent=self)
        self.percentile_lineEdit = QLineEdit(parent=self)
        self.percentile_lineEdit.setPlaceholderText('33')
        section_layout.addWidget(self.percentile_label, 0, 0)
        section_layout.addWidget(self.percentile_lineEdit, 0, 2)
        self.bad_power_cutoff_label = QLabel('Power Cutoff Percentage', parent=self)
        self.bad_power_cutoff_lineEdit = QLineEdit(parent=self)
        self.bad_power_cutoff_lineEdit.setPlaceholderText('75')
        section_layout.addWidget(self.bad_power_cutoff_label, 1, 0)
        section_layout.addWidget(self.bad_power_cutoff_lineEdit, 1, 2)
        self.max_deviation_label = QLabel('Max Deviation from Median (dB)', parent=self)
        self.max_deviation_lineEdit = QLineEdit(parent=self)
        self.max_deviation_lineEdit.setPlaceholderText('5')
        section_layout.addWidget(self.max_deviation_label, 2, 0)
        section_layout.addWidget(self.max_deviation_lineEdit, 2, 2)
        self.refit_button = QPushButton('Refit', parent=self)
        section_layout.addWidget(self.refit_button, 3, 1)
        self.horizontalSpacer = QSpacerItem(
            40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        section_layout.addItem(self.horizontalSpacer, 0, 1)

        self.section.set_content_layout(section_layout)
        self.section.set_title('Refit Optimal Power Levels')
        vlayout.addWidget(self.section)  # , alignment=Qt.AlignmentFlag.AlignBottom)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        vlayout.addWidget(self.button_box)

        self.setLayout(vlayout)
        self.setMinimumSize(600, 600)

    def _setup_connections(self):
        self.refit_button.clicked.connect(self.refit_and_plot)
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)

    def try_load_pdf(self):
        """Try to load the sweep's PDF."""
        try:
            self.pdf_viewer.load_pdf(self.filename)
        except (FileNotFoundError, FileExistsError, ValueError):
            _logger.debug(f'"{self.filename}" does not exist. Showing blank page.')
            self.pdf_viewer.show_blank_page()
            return False
        except PermissionError:
            _logger.debug(
                f'Missing required permissions to view "{self.filename}". '
                'Showing blank page.'
            )
            self.pdf_viewer.show_blank_page()
            return False
        return True

    def set_window_name(self, name: str):
        """Set the name of the window."""
        self.setWindowTitle(
            QCoreApplication.translate('Dialog', f'Power Sweep Results - {name}', None)
        )

    def _cleanup_pdf_viewer(self):
        """Ensure the PDF viewer backend is cleaned up before destroying the dialog ."""
        try:
            if hasattr(self, 'pdf_viewer') and self.pdf_viewer is not None:
                try:
                    # Call the backend cleanup which deletes page before profile.
                    # Suppress RuntimeWarning from PySide6 disconnect() during
                    # cleanup by catching warnings here instead of modifying
                    # the installed pdfjs_viewer package.
                    if hasattr(self.pdf_viewer, 'backend'):
                        with warnings.catch_warnings():
                            warnings.simplefilter('ignore', RuntimeWarning)
                            self.pdf_viewer.backend.cleanup()
                except Exception:  # noqa: BLE001
                    pass
                with contextlib.suppress(Exception):
                    self.pdf_viewer.deleteLater()
        except Exception:  # noqa: BLE001
            pass

    def refit_and_plot(self):
        """Refit the power sweep and plot the reults."""
        fit_successful = self.refit()
        if fit_successful:
            self.replot()

    def refit(self) -> bool:
        """Refit the power sweep."""
        # Get parameters from the GUI
        try:
            baseline_percentage = (
                get_num_value(self.percentile_lineEdit, use_placeholder_text=True) / 100
            )
            cutoff_percentile = (
                get_num_value(self.bad_power_cutoff_lineEdit, use_placeholder_text=True)
                / 100
            )
            max_deviation = get_num_value(
                self.max_deviation_lineEdit, use_placeholder_text=True
            )
        except ValueError:
            # Handle case when a line edit doesn't have a valid value
            _logger.warning(
                'Unable to get fit parameters properly from PowerSweepDialog. '
                'Cancelling refit.'
            )
            return False

        # Find optimnal power levels again using new parameters
        pd = IncrementalProgressDialog(
            'Refitting Power Sweep...',
            'Cancel',
            0,
            self.sweep_data.onres_ind.size,
            parent=self,
        )
        pd.setWindowTitle('Running Sweep')
        pd.setAutoClose(True)
        pd.setValue(0)
        pd.show()
        increment_progress = make_progress_dialog_incrementer(pd)

        thread = Thread(
            target=self.sweep_data.find_optimal_readout_power,
            kwargs={
                'baseline_percentage': baseline_percentage,
                'bad_power_cutoff_percentile': cutoff_percentile,
                'max_power_deviation_from_median_dB': max_deviation,
                'callback': increment_progress,
            },
        )
        pd.canceled.connect(self.sweep_data.cancel_fit)

        self.sweep_data.reset_stop_signals()

        thread.start()

        while not (self.sweep_data.was_fitted() or self.sweep_data.fitting_canceled()):
            QApplication.processEvents()
            time.sleep(0.1)

        thread.join()

        if pd.wasCanceled() or self.sweep_data.fitting_canceled():
            return False
        pd.finish()

        self.sweep_data.save()
        return True

    def replot(self):
        """Replot the optimal readout powers."""
        # Close PDF while editing
        self.pdf_viewer.show_blank_page()
        QApplication.processEvents()

        # Regenerate PDF
        pd = IncrementalProgressDialog(
            'Replotting Power Sweep...',
            'Cancel',
            0,
            self.sweep_data.n_plots,
            parent=self,
        )
        pd.setWindowTitle('Running Sweep')
        pd.setAutoClose(True)
        pd.setValue(0)
        pd.show()
        increment_progress = make_progress_dialog_incrementer(pd)
        pd.canceled.connect(self.sweep_data.cancel_plot)

        self.sweep_data.plot(callback=increment_progress)
        QApplication.processEvents()

        if pd.wasCanceled() or self.sweep_data.plotting_canceled():
            return False
        pd.finish()

        # Load PDF after regenerating
        self.try_load_pdf()

        return True

    @override
    def closeEvent(self, event):
        # Clean up PDF viewer (page/profile) before closing to avoid Qt warning
        self._cleanup_pdf_viewer()
        super().closeEvent(event)

    @override
    def accept(self) -> None:
        self._cleanup_pdf_viewer()
        super().accept()

    @override
    def reject(self) -> None:
        self._cleanup_pdf_viewer()
        super().reject()
