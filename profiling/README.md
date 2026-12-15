# Data pipeline profiling

| File | What it does |
|---|---|
| `cases.py` | The six datasets and the routine list run on each. Between them every registered `DataRoutine` runs (`run_case.py --list` checks this). |
| `run_case.py` | Runs one case at one downsampling factor and records wall time, CPU time, progress-call count and RSS (start, peak, end) for each stage in `stages.json`. |
| `profile.sh` | Sweeps cases × downsampling factors under one tool: `bench`, `pyspy`, `memray`, `cprofile`, `line`, or `all`. |
| `summarize.py` | Builds stage × ds tables and `stages.csv` from a results folder (`profile.sh` runs it automatically). |

```bash
poetry run python profiling/run_case.py --list       # cases + routine coverage
DS="16 4 1" REPEAT=3 profiling/profile.sh bench      # clean timings
profiling/profile.sh pyspy long_beammap              # where the time goes
profiling/profile.sh memray large_map                # where the memory goes
LINE_TARGETS=rfsocinterface.core.data.map.BinTODIntoVideo._compute_new_maps \
    profiling/profile.sh line short_video -- --only BinTODIntoVideo
```

Anything after `--` is passed to `run_case.py` (`--only`, `--skip`, `--start consolidated`,
`--dataset`, `--no-context`). Results go to `profiling/results/<timestamp>/<mode>/<case>_ds<N>/`.

Viewing: `*.speedscope.json` at <https://www.speedscope.app>; `memray_flamegraph.html` in a
browser; `profile.prof` with `poetry run snakeviz`; `line_profile.txt` and `cprofile_top.txt` as text.

## Things to know

- **Runs rewrite `/data/<date>/<date>_set<N>_{consolidated,processed}_data.h5`.** Raw files
  are only read, and plots go into the results folder. Never run two cases on the same
  dataset at once.
- **Only compare times from `bench` runs.** Every profiler adds overhead. py-spy with
  `--native` is especially costly on MKL code that runs many threads
  (RemoveElectronicsNoise ran about 6× slower under it).
- **Peak RSS includes child processes.** AnimateVideo starts ffmpeg, which reached about 5 GB
  on short_video at 300 dpi and 0.8 GB at 120 dpi. memray cannot see inside ffmpeg; the RSS
  column is the only place that memory shows up.
- **ds above 16 breaks the 15 Hz low-pass filter.** The raw sample rate is about 490 Hz, so
  ds=32 puts 15 Hz above the Nyquist frequency.
- `MEMRAY_ARGS` defaults to `--native --aggregate`, which keeps files small enough for the
  ds=1 beam map but turns off `memray stats` and the temporal flamegraph. Set
  `MEMRAY_ARGS=--native` to get those back on smaller cases.
- In `cprofile` mode, peak RSS only covers the start and end of each stage, because the
  sampling thread corrupts cProfile's results. Prefer own time over cumulative time there.
- `focus` runs CheckFocus on tone 245 of the aSi1 Channel2 (20260804) tile and every detector
  at the same ZA. It needs a scan with 2 repeats and no secondary dither.
