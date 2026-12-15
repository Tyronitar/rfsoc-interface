"""GUI tab for creating maps."""

import copy
import logging
import pickle
import time
from collections.abc import Callable
from multiprocessing import Process
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Concatenate

import h5py
import numpy as np
from kidpy3 import capture
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import (
    QDialog,
    QLayout,
    QMessageBox,
    QProgressDialog,
    QSizeGrip,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from rfsocinterface.core.camera import MAX_FRAME_HEIGHT, MAX_FRAME_WIDTH
from rfsocinterface.core.data import (
    AnimateVideo,
    BinTODIntoMap,
    BinTODIntoVideo,
    CleanTOD,
    HighPassFilter,
    LowPassFilter,
    Pipeline,
    PlotMap,
)
from rfsocinterface.core.rfsoc import RFSoCWrapper
from rfsocinterface.core.utils import (
    PERMISSIONS_ALL_FULL,
    PathLike,
    TabName,
    get_filename,
)
from rfsocinterface.gui.main_widget import DataCollectionMainWidget, TelescopeMainWidget
from rfsocinterface.gui.pipeline import PipelineDialog
from rfsocinterface.gui.uic.imaging_ui import Ui_ImagingWidget
from rfsocinterface.gui.utils import DATA_ROUTINE_FUNCTION_WIDGET_ARGS
from rfsocinterface.gui.widgets import ArgumentType, FunctionWidget, ToolbarCanvas

if TYPE_CHECKING:
    from rfsocinterface.gui.main_window import MainWindow


_logger = logging.getLogger(__name__)
_camera_logger = logging.getLogger('rfsocinterface.cameraControl')

enum_choices = ['hello', 'world']


class DitherPatternWidget[**P](FunctionWidget):
    """FunctionWidget representing a telescope dither pattern."""

    def __init__(
        self,
        fn: Callable[Concatenate[str, PathLike, P], Any],
        command: str,
        file_func: Callable[[], PathLike],
        args: list[tuple] | None = None,
        parent=None,
    ):
        """Initialize a DitherPatternWidget."""
        if args is None:
            args = []
        super().__init__(fn, args, parent)
        self.command = command
        self.file_func = file_func

    def call_function(self):
        """Call the function tied to this widget."""
        values = self.get_inputs()
        file = self.file_func()
        self.fn(self.command, file, *values)


class ImagingWidget(TelescopeMainWidget, DataCollectionMainWidget, Ui_ImagingWidget):
    """GUI tab for dithering the telescope and creating maps."""

    tab_name = TabName.IMAGING

    def __init__(
        self,
        main_window: 'MainWindow',
        rfsocs: list[RFSoCWrapper],
        settings: dict,
        parent: QWidget | None = None,
    ) -> None:
        """Initialize an ImagingWidget."""
        super().__init__(main_window, rfsocs, settings, parent=parent)
        self.setupUi(self)
        self.pipeline_dialog = PipelineDialog(self)
        self.pipeline = Pipeline()
        # self._add_default_routines()
        self.video_file: h5py.File = None
        self.video_file_lock = Lock()
        self.video_thread = None
        self._recording = False
        self._video_frames = []
        self._timestamps = []
        self.optical_frame_rate = 5  # Frames / second

        self._file = '.'
        self.channel_comboBox.set_default_title('Select Channels...')
        self.update_channel_choices(self.channel_comboBox)
        main_window.channel_names_updated.connect(
            lambda: self.update_channel_choices(self.channel_comboBox)
        )
        self.patterns: list[FunctionWidget] = []

        self.stacked_layout = QStackedLayout()
        self.dither_groupBox.layout().addLayout(self.stacked_layout, 2, 0, 1, 2)
        self.add_dither_pattern(
            'Dither Pattern',
            'dither_pattern',
            [
                (('Primary start: ', ArgumentType.FLOAT), {'default': -5}),
                (('Primary stop: ', ArgumentType.FLOAT), {'default': 5}),
                (('N Repeats: ', ArgumentType.INT), {'default': 2}),
                (('Secondary Dither: ', ArgumentType.FLOAT), {'default': 0.04}),
                (('Return to starting position', ArgumentType.BOOL), {'default': True}),
                (('Large Map Mode', ArgumentType.BOOL), {'default': False}),
                (
                    ('Primary Direction', ArgumentType.ENUM),
                    {'options': ['AZ', 'ZA'], 'default': 'AZ'},
                ),
            ],
        )
        self.add_dither_pattern(
            'Stared Image',
            'stared_image',
            [
                (('Duration (s): ', ArgumentType.FLOAT), {'default': 60}),
            ],
        )
        # self.dither_comboBox.setPlaceholderText('Choose dither pattern...')
        self.dither_comboBox.activated.connect(self.choose_pattern)
        self.start_pushButton.clicked.connect(self.run)
        self.mapping_pushButton.clicked.connect(self.choose_mapping_routines)
        self.choose_pattern(1)

    def _add_default_routines(self):
        default_routines = self.settings['defaults']['imaging']['mappingRoutines']
        for routine_dict in default_routines:
            routine_type = routine_dict['type']
            base_args = copy.copy(DATA_ROUTINE_FUNCTION_WIDGET_ARGS[routine_type])
            if 'defaults' in routine_dict:
                default_args_dict = routine_dict['defaults']
                for base_arg in base_args[2]:
                    base_arg_name = base_arg[0][0].strip(': ')
                    if base_arg_name in default_args_dict:
                        base_arg[1]['default'] = default_args_dict[base_arg_name]
            self.pipeline_dialog.add_routine(routine_type, *base_args)
            # self.pipeline_dialog.drag_function_widget.add_item(*base_args)
        self.pipeline_dialog.accept()
        self.pipeline = self.pipeline_dialog.make_pipeline()

    def run_telescope_scan(self, command: str, *args) -> int:
        """Send a command to the telescope controller and wait for the scan to end."""
        pd = QProgressDialog(
            'Running...', 'Cancel and Stop Telescope', 0, 100, parent=self
        )
        pd.canceled.connect(lambda: self.send_telescope_command('stop_telescope'))
        pd.setAutoClose(False)
        pd.setAutoReset(False)
        pd.setValue(0)
        pd.setWindowTitle('rfsocinterface')
        pd.setModal(True)

        self.active_command = command
        self.connect_to_telescope_command(f'{command}_maximum', pd.setMaximum)
        self.connect_to_telescope_command(f'{command}_progress', pd.setValue)
        self.connect_to_telescope_command(f'{command}_label', pd.setLabelText)
        _logger.debug('Connected to telescope commands')

        # Tell the controller to start moving the telescope according to the scan type
        self.send_telescope_command(command, *args)
        _logger.debug('Started telescope command')
        pd.show()

        # Wait until the motor controller indicates the scan is complete
        self.wait_for_telescope_command(
            f'{command}_complete',
            err_msg=f'Error occured while running command "{command}"',
        )
        _logger.info(f'{command} completed with data {self._telescope_command_data}.')
        self.disconnect_telescope_command(f'{command}_maximum', pd.setMaximum)
        self.disconnect_telescope_command(f'{command}_progress', pd.setValue)
        self.disconnect_telescope_command(f'{command}_label', pd.setLabelText)
        # TODO: Qt emits `canceled` whenever a progress dialog is closed, so this also
        # sends 'stop_telescope' after every scan that finished normally. Hiding the
        # dialog instead would avoid that, but check that nothing relies on the extra
        # stop command before changing it.
        pd.close()

    def make_map(self):
        """Process the data from the observation."""
        current_file = self.get_current_file().stem
        date = current_file[:8]
        setnum = int(current_file[-4:])

        #
        # Begin hacky implementation for live demo
        #

        # Create indeterminate progress bar
        pbar = QProgressDialog(
            f'Processing data from {date}_set{setnum}...',
            'Cancel',
            0,
            0,
        )
        pbar.setWindowTitle('Processing Data')
        pbar.show()

        # Process data in a subprocess
        subproc = Process(target=process_data, args=(date, setnum))
        subproc.start()

        # Wait for processing to finish or for the user to cancel
        while subproc.is_alive():
            subproc.join(1e-1)
            QCoreApplication.processEvents()
            if pbar.wasCanceled():
                subproc.kill()
        if not pbar.wasCanceled():
            pbar.setValue(0)

        # Show plot if there was one
        pickle_file = Path(f'/data/{date}/{date}_set{setnum}_plot.pkl')
        _logger.info(f'Looking for pickle file {pickle_file}')
        if pickle_file.exists():
            with open(pickle_file, 'rb') as f:
                fig = pickle.load(f)
            fig_dialog = QDialog(parent=self)
            fig_dialog.setWindowTitle(f'{date}_set{setnum}')
            fig_dial_layout = QVBoxLayout()
            canvas = ToolbarCanvas(parent=fig_dialog, fig=fig)
            fig_dial_layout.addWidget(canvas)
            fig_dial_layout.addWidget(QSizeGrip(fig_dialog))
            fig_dial_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
            fig_dialog.setLayout(fig_dial_layout)
            fig_dialog.setSizeGripEnabled(True)
            fig_dialog.exec()
        else:
            # Show popup saying where video is
            msg = QMessageBox(self)
            savefile = f'/data/{date}/{date}_set{setnum}_Map_Animation.mp4'
            msg.setText(f'Video saved to {savefile}')
            msg.exec()

    def update_current_file(self) -> Path:
        """Update the current save location."""
        f = self.save_location_widget.get_chosen_save_location()
        self._file = f
        return f

    def get_current_file(self) -> Path:
        """Get the current save location."""
        return self._file

    def get_azel_file(self) -> Path:
        """Get the name for the azel file."""
        return Path(str(self._file).replace('TOD', 'AZEL'))

    def add_dither_pattern(
        self, label: str, command: str, args: list[tuple[str, ArgumentType]]
    ):
        """Add a dither pattern option."""
        pattern = DitherPatternWidget(
            self.run_telescope_scan,
            command,
            # lambda: get_filename(file_type='azel').with_suffix('.h5'),
            self.get_azel_file,
            args=args,
            parent=self,
        )
        self.patterns.append(pattern)
        self.dither_comboBox.addItem(label)
        self.stacked_layout.addWidget(pattern)

    def choose_pattern(self, index: int):
        """Select the current dither pattern."""
        self.dither_comboBox.setCurrentIndex(index)
        self.stacked_layout.setCurrentIndex(index)
        self.active_pattern = self.patterns[index]

    def choose_mapping_routines(self):
        """Select the data processing routines."""
        if self.pipeline_dialog.exec():
            self.pipeline = self.pipeline_dialog.make_pipeline()
            # Get the selected routines, instantiate them, and store in the class
            # TODO: validate the inputs somehow...

    def capture_image(self):
        """Capture an optical image and save to file."""
        savefile = get_filename(file_type='optcam').with_suffix('.h5')
        savefile.parent.mkdir(mode=PERMISSIONS_ALL_FULL, parents=True, exist_ok=True)
        savefile.touch(PERMISSIONS_ALL_FULL, exist_ok=True)
        optcam_file = h5py.File(savefile, 'a')
        optical_image_array = optcam_file.create_dataset(
            'optical_image',
            shape=(MAX_FRAME_HEIGHT, MAX_FRAME_WIDTH, 3),
            dtype=np.uint8,
            compression='lzf',
            # chunks=(MAX_FRAME_HEIGHT, MAX_FRAME_WIDTH, 3),
            # TODO: Is this a valid chunk shape?
        )
        image, _ = self.get_current_image()
        optical_image_array[:] = image
        optcam_file.close()

    def start_recording_video(self):
        """Start recording the optical camera to file."""
        optcam_savefile = get_filename(file_type='optcam').with_suffix('.h5')
        video_savefile = get_filename(file_type='optcam_video').with_suffix('.mp4')
        optcam_savefile.parent.mkdir(
            mode=PERMISSIONS_ALL_FULL, parents=True, exist_ok=True
        )
        optcam_savefile.touch(PERMISSIONS_ALL_FULL, exist_ok=True)
        video_savefile.touch(PERMISSIONS_ALL_FULL, exist_ok=True)
        self.send_camera_command(
            'start_recording', str(video_savefile), str(optcam_savefile)
        )
        self.wait_for_camera_command('recording_started')
        _logger.info('Optical video recording started')

    def video_loop(self):
        """Append video frames to the optcam file until stopped."""
        self._recording = True
        while self._recording:
            t0 = time.time()
            self.append_video_frame()
            while time.time() < t0 + (1 / self.optical_frame_rate):
                time.sleep(1e-3)
        _logger.debug('Video loop thread done')

    def stop_recording_video(self):
        """Stop the optical video recording."""
        self.send_camera_command('stop_recording')
        self.wait_for_camera_command('recording_stopped')
        _logger.info('Optical video recording ended')

    def append_video_frame(self):
        """Add a frame to the optam video dataset."""
        with self.video_file_lock:
            if self.video_file is not None:
                t0 = time.time()
                n_frames = self.video_file['optical_video'].shape[-1]
                image, timestamp = self.get_current_image()
                # self._video_frames.append(image)
                # self._timestamps.append(timestamp[:])
                self.video_file['optical_video'].resize(n_frames + 1, axis=3)
                self.video_file['timestamp'].resize(n_frames + 1, axis=0)
                self.video_file['timestamp'][-1] = timestamp
                self.video_file['optical_video'][:, :, :, -1] = image
                t1 = time.time()
                _camera_logger.debug(
                    f'Wrote frame to optcam file in {t1 - t0:.3f} seconds'
                )

    def run(self):
        """Run the telescope scan."""
        # Update the current save file
        self.update_current_file()
        self.save_location_widget.update_timer.stop()
        rfsocs, channels, rfchans, _, _ = self.setup_data_collection()
        if not self.check_for_lo_sweep(rfsocs, channels):
            _logger.info('Missing 1 or more LO sweeps, cancelling data collection.')
            self.remove_TOD_files(rfchans)
            self.save_location_widget.update_timer.start()
            return

        # Take optical image
        if self.buttonGroup.checkedButton() == self.video_radioButton:
            self.start_recording_video()
        else:
            self.capture_image()

        # Dither telescope and collect data in separate thread
        _logger.info('Beginning data capture')
        capture(rfchans, self.active_pattern.call_function)
        _logger.info('Data capture complete')
        self.save_location_widget.update_default_save_location()
        self.save_location_widget.update_timer.start()
        self.append_global_data(rfsocs, channels, rfchans)
        if self.buttonGroup.checkedButton() == self.video_radioButton:
            self.stop_recording_video()

        # self.make_map()
        # if (
        #     self._telescope_command_data == 0
        # ):  # Value other than 1 idicates the scan stopped early
        #     self.make_map()


def process_data(date: str, setnum: int):
    """Hacky hard-coded processing for the demo.

    Intended to be run in a subprocess.
    """
    dataset = 'data_mK'
    datasets = ['.*/data_mK']
    lp_filter_freq = 15
    hp_filter_freq = 0.03

    ds_factor = 16
    lp_filter = LowPassFilter(filter_freq=lp_filter_freq, datasets=datasets)
    hp_filter = HighPassFilter(filter_freq=hp_filter_freq, datasets=datasets)
    clean_tod = CleanTOD(dataset=dataset)
    bin_tod_to_map = BinTODIntoMap(
        hp_filter_freq=hp_filter_freq,
        lp_filter_freq=lp_filter_freq,
        beam_map_mode=False,
        dataset=dataset,
        az_trim=0,
        za_trim=0,
        dpix=0.03,
        r0=0.0,
    )
    plot_map_routine = PlotMap(
        show=False,  # Don't show since it's a subprocess
        max_abs_threshold=0.4,
        keep_figure_open=True,  # Needed to pickle the figure
        channel=None,
        show_optical_overlay=True,
        vmin=-400,
        vmax=400,
    )
    bin_tod_to_video = BinTODIntoVideo(
        hp_filter_freq=hp_filter_freq,
        lp_filter_freq=lp_filter_freq,
        dataset=dataset,
        block_size_s=0.1,
        dpix=0.04,
        az_trim=0,
        za_trim=0,
    )
    animate_video = AnimateVideo(vmin=-400, vmax=400)

    # Check if this dataset was a video or not
    video_savefile = get_filename(
        file_type='optcam_video', date=date, setnum=setnum
    ).with_suffix('.mp4')
    _logger.info(f'Looking for video file {video_savefile}')
    is_video = video_savefile.exists()
    if is_video:
        pipeline = Pipeline(
            [
                hp_filter,
                lp_filter,
                clean_tod,
                bin_tod_to_video,
                animate_video,
            ]
        )
    else:
        pipeline = Pipeline(
            [
                hp_filter,
                lp_filter,
                clean_tod,
                bin_tod_to_map,
                plot_map_routine,
            ]
        )

    _pdata, res = pipeline.from_tod(date, setnum, ds_factor, use_pps=True)
    if not is_video:
        # Pickle plot and reopen in main process
        fig = res[-1]
        pickle_file = Path(f'/data/{date}/{date}_set{setnum}_plot.pkl')
        _logger.info(f'Saving plot to pickle file {pickle_file}')
        with open(pickle_file, 'wb') as f:
            pickle.dump(fig, f)
            _logger.debug(f'Pickled figure to {pickle_file}')
