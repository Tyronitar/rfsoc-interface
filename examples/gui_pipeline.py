import pdb
import logging
import logging.config
from uuid import UUID

import matplotlib.pyplot as plt
import numpy as np

from rfsocinterface.core.data import (
    ConsolidatedData,
    ProcessedData,
    Pipeline,
    CleanTOD,
    RemoveElectronicsNoise,
    HighPassFilter,
    LowPassFilter,
    BinTODIntoMap,
    PlotMap,
    BinTODIntoVideo,
    AnimateVideo,
)
from rfsocinterface.analysis import (
    ComputeNoisePSD,
    PlotPSD,
    PsdBasis,
    AnalyzeBeamMap,
    PlotBeamMap,
    CheckFocus,
)
from rfsocinterface.core.params import RFSoCParameters, DEFAULT_DFOVERF_PER_MK

from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


from rfsocinterface.core.tasks import (
    MultiprocessingBackend,
    ThreadingBackend,
    TaskManager,
    TaskRecord,
    TaskProgress,
    CancellationPolicy,
    Task,
    TaskStatus,
)
from rfsocinterface.gui.widgets import TaskProgressWidget


def same_za_tones(tile_name: str, center_tone: int) -> list[int]:
    """Return the tones on a tile at the same ZA and polarization as center_tone.

    The indices are relative to the tile. They equal the absolute tone indices only
    when the dataset contains this tile alone (or it is the first channel).
    """
    params = RFSoCParameters.from_tile_name(tile_name)
    delta_y = params.detector_delta_y[:]
    pol = params.detector_pol[:]
    same_za = np.abs(delta_y - delta_y[center_tone]) < 0.05
    same_pol = pol == pol[center_tone]
    return np.flatnonzero(same_za & same_pol).tolist()

class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Background task demo')
        self.resize(750, 350)
        self.manager = TaskManager(MultiprocessingBackend(0.25))
        self.rows: dict[UUID, TaskProgressWidget] = {}
        layout = QVBoxLayout(self)
        self.add_button = QPushButton('Start pipeline')
        # add_button.clicked.connect(self.create_task)
        layout.addWidget(self.add_button)
        self.tasks_layout = QVBoxLayout()
        layout.addLayout(self.tasks_layout)
        layout.addStretch()
        self.manager.changed.connect(self.on_changed)
        self.manager.event_received.connect(self.on_event)

    def create_task(self, pipeline: Pipeline, date: str, setnum: int, **kwargs):
        kwargs['close_file'] = True
        task = Task(
            # pipeline.from_tod,
            pipeline.from_consolidated_data,
            args=(date, setnum),
            kwargs=kwargs,
            name=f'Process data from {date}_set{setnum}',
            with_context=True,
            cancellation_policy=CancellationPolicy.COOPERATIVE,
            resources=frozenset({f'{date}_set{setnum}'}),
        )
        self.add_task(task)

    def add_task(self, task: Task):
        row = TaskProgressWidget(self.manager, task.id, parent=self)
        self.rows[task.id] = row
        self.tasks_layout.addWidget(row)
        self.manager.submit(task)

    def on_changed(self, record: TaskRecord):
        row = self.rows.get(record.task.id)
        if row is not None:
            if record.status == TaskStatus.FAILED:
                print(f'Task failed: {record.error}\n{record.traceback}')
            elif record.status == TaskStatus.SUCCEEDED and record.worker_exited:
                pdata: ProcessedData = record.result[0]
                if pdata.is_open:
                    print(f'{pdata}: File still open')
                else:
                    print(f'{pdata}: File sucessfully closed')

            row.update_record(record)

    def on_event(self, event):
        if event.kind == 'plot_request':
            print('Received plot request:', event.payload)
            # Construct a matplotlib FigureCanvasQTAgg here in the GUI thread.
        elif event.kind == 'plot':
            # dialog = show_figure(event.data, parent=main_window)

            # Retain a reference so the dialog stays alive.
            # main_window.plot_dialogs.append(dialog)
            ...

    def closeEvent(self, event):
        self.manager.close()
        self.manager.runner.wait()
        super().closeEvent(event)




if __name__ == '__main__':
    logging.config.fileConfig('rfsocinterface/logging.conf')
    _logger = logging.getLogger('rfsocinterface')
    _logger.handlers[0].setLevel(logging.INFO)

    lp_filter_freq = 15
    hp_filter_freq = 0.03

    ds_factor = 16

    dataset = 'data_freq'
    datasets = ['.*/data_freq_diss']

    focus_tile='Device_aSi1_Channel2_telescope_275mK_20260804'
    focus_tone = 245
    same_za = same_za_tones(focus_tile, focus_tone)

    check_focus = CheckFocus(
        'az',
        same_za,
        dataset=dataset,
    )

    noise_removal_lp_filt_freq_offres = 0  # Filter disabled if set to 0
    noise_removal_lp_filt_freq_onres = 0  # Filter disabled if set to 0
    noise_removal_offres = RemoveElectronicsNoise(
        template_selection_indices='offres',
        lp_filt_freq=noise_removal_lp_filt_freq_offres,
    )
    noise_removal_onres = RemoveElectronicsNoise(
        template_selection_indices='onres',
        lp_filt_freq=noise_removal_lp_filt_freq_onres,
    )
    compute_psd = ComputeNoisePSD(
        PsdBasis.GAIN_PHASE,
        PsdBasis.FREQ_DISS,
        cut_time=2,
        selection_indices='all',
    )
    psd_plotter = PlotPSD(
        PsdBasis.GAIN_PHASE,
        PsdBasis.FREQ_DISS,
        show=False,
    )
    noise_removal = RemoveElectronicsNoise()
    lp_filter = LowPassFilter(filter_freq=lp_filter_freq, datasets=datasets)
    hp_filter = HighPassFilter(filter_freq=hp_filter_freq, datasets=datasets)
    clean_tod = CleanTOD(dataset=dataset)
    bin_tod_to_map = BinTODIntoMap(
        hp_filter_freq=hp_filter_freq,
        lp_filter_freq=lp_filter_freq,
        beam_map_mode=True,
        dataset=dataset,
        az_trim=0,
        za_trim=0,
        dpix=0.02,
        r0=0.0,
    )
    plot_map_routine = PlotMap(
        show=False,
        # max_abs_threshold=0.4,
        keep_figure_open=False,
        channel=None,
        # show_optical_overlay=True,
        # vmin=-400,
        # vmax=400,
        overwrite=True,
        )
    bin_tod_to_video = BinTODIntoVideo(
        hp_filter_freq=hp_filter_freq,
        lp_filter_freq=lp_filter_freq,
        dataset=dataset,
        block_size_s=0.1,
        dpix=0.04,
        az_trim=0,
        za_trim=0,
        # overwrite=False,
        # show=True,
        # savefile='test.gif',
    )
    animate_video = AnimateVideo(
        # vmin=-400,
        # vmax=400,
    )
    analyze_beammap = AnalyzeBeamMap()
    plot_beammap = PlotBeamMap()

    pipeline = Pipeline([
        noise_removal_offres,
        noise_removal_onres,
        hp_filter,
        lp_filter,
        clean_tod,
        bin_tod_to_map,
        analyze_beammap,
        plot_beammap,

        # compute_psd,
        # psd_plotter,
        # noise_removal,
        # hp_filter,
        # lp_filter,
        # clean_tod,
        # check_focus,
        # bin_tod_to_map,
        # plot_map_routine,
        # bin_tod_to_video,
        # animate_video,
        # analyze_beammap,
        # plot_beammap,
    ])

    # date = '20260820'  # For testing normal maps
    # setnum = 1005
    # date = '20260710'  # For testing beammaps
    # setnum = 1006
    # date = '20260917'  # For testing video
    # setnum = 1007
    # date = '20261001'  # For testing normal maps
    # setnum = 1006

    # date = '20260917'
    # setnum = 1005

    date = '20261120'
    setnum = 1009


    app = QApplication()
    win = Window()

    date = '20261211'
    for setnum in [1006, 1007, 1008]:
        win.create_task(pipeline, date, setnum)

    # win.add_button.clicked.connect(
    #     # lambda: win.create_task(pipeline, date, setnum, downsampling_factor=ds_factor)
    #     lambda: win.create_task(pipeline, date, setnum)
    # )

    win.show()
    app.exec()

    # pdata, _ = pipeline.from_tod(date, setnum, ds_factor, use_pps=True)
    # pdata, _ = pipeline.from_consolidated_data(date, setnum)
    # cdata = ConsolidatedData.load(date, setnum)
    # pdata = ProcessedData.load(date, setnum)
    # pdb.set_trace()

    # bin_tod_to_map.apply(pdata)
    # plot_map_routine.apply(pdata)
    # plot_map_routine = PlotMap(
    #     show=True,
    #     # max_abs_threshold=0.4,
    #     channel=1,
    #     # show_optical_overlay=True,
    #     vmin=-500,
    #     vmax=500,
    #     overwrite=False,
    # )
    # plot_map_routine.apply(pdata)
    # pdb.set_trace()
