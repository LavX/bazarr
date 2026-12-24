# coding=utf-8
"""Guards for ALASS synchronization output (LavX/bazarr#1039).

ALASS exits 0 even when a bad alignment warps a subtitle across minutes or
collapses opening cues onto 00:00:00,000. Bazarr measures the actual cue shift
and framerate scale factor from input vs output, rejects collapsed or out-of-
bounds results, records real offset/scale in sync history, and lets the runner
fall back to the next configured engine.
"""

import pathlib
import subprocess
from types import SimpleNamespace

import pytest

import app.database  # noqa: F401


def _fmt_srt_time(ms):
    ms = int(round(ms))
    sign = "-" if ms < 0 else ""
    ms = abs(ms)
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _build_srt(cues):
    blocks = []
    for index, (start_ms, end_ms, text) in enumerate(cues, start=1):
        blocks.append(
            f"{index}\n{_fmt_srt_time(start_ms)} --> {_fmt_srt_time(end_ms)}\n{text}\n"
        )
    return "\n".join(blocks)


def _write_srt(path, cues, encoding="utf-8"):
    path.write_bytes(_build_srt(cues).encode(encoding))


def _regular_cues(count, start_ms=30_000, step_ms=30_000, duration_ms=3_000):
    return [
        (start_ms + i * step_ms, start_ms + i * step_ms + duration_ms, f"Line {i + 1}")
        for i in range(count)
    ]


def _issue_1039_cues():
    """Reproduce the exact LavX/bazarr#1039 timing geometry (1197 cues, 2h01m film).

    Dialogue starts after the 4m24s opening credits; ALASS applied a 25/23.976
    framerate scale with a -297.14s shift, clamping the first 9 cues to
    00:00:00,000 and drifting from -4m24s at the start to +13s at the end.
    """
    scale = 25.0 / 23.976
    shift_ms = -297_136
    # Anchor lines 1..9 in the 04:20..04:43 window (all clamp to 0),
    # line 10 at 04:45,200 (-> 00:00:00,245), then span linearly to 02:00:50,749.
    in_starts = [
        260_000,
        261_500,
        263_000,
        264_971,  # Line 4 from #1039
        267_500,
        270_000,
        273_000,
        276_500,
        280_000,
        285_200,  # Line 10 from #1039
    ]
    # Add lines 11..1197 covering the exact reported landmarks.
    remaining = 1197 - len(in_starts)
    start_after_10 = 290_000
    end_1197 = 7_250_749
    for idx in range(remaining):
        frac = idx / (remaining - 1)
        in_starts.append(
            int(round(start_after_10 + frac * (end_1197 - start_after_10)))
        )

    in_cues = [
        (start, start + 2_500, f"Dijalog {i + 1}") for i, start in enumerate(in_starts)
    ]
    out_cues = []
    for start, end, text in in_cues:
        duration = end - start
        warped_start = int(round(start * scale + shift_ms))
        if warped_start < 0:
            warped_start = 0
            warped_end = duration
        else:
            warped_end = int(round(end * scale + shift_ms))
        out_cues.append((warped_start, warped_end, text))
    return in_cues, out_cues


@pytest.fixture
def in_memory_runner(monkeypatch):
    from subtitles.tools import subsyncer as subsyncer_module
    from subtitles.tools.subsync_engines import (
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
    )

    store = InMemorySubsyncFailureStore()
    monkeypatch.setattr(
        subsyncer_module,
        "SubsyncEngineRunner",
        lambda: SubsyncEngineRunner(store),
    )
    return store


def _run_sync(
    subtitle,
    tmp_path,
    enabled_engines,
    *,
    max_offset_seconds="60",
    no_fix_framerate=False,
    output_mode="overwrite",
):
    from subtitles.tools.subsyncer import SubSyncer

    video = tmp_path / "Movie.mkv"
    if not video.exists():
        video.touch()
    return SubSyncer().sync(
        video_path=str(video),
        srt_path=str(subtitle),
        srt_lang="hr",
        hi=False,
        forced=False,
        max_offset_seconds=max_offset_seconds,
        no_fix_framerate=no_fix_framerate,
        gss=True,
        force_sync=True,
        output_mode=output_mode,
        enabled_engines=enabled_engines,
        write_history=False,
    )


def test_alass_analysis_does_not_import_numpy():
    """ALASS is the fallback sync engine on CPUs that cannot import numpy."""
    import subtitles.tools.alass_analysis as module

    assert hasattr(module, "analyze_alass_output")
    assert "numpy" not in module.__dict__


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        (
            "Guessing framerate ratio...\n"
            "info: 'reference file FPS/input file FPS' ratio is 25/23.976\n"
            "shifted block of 1197 subtitles with length 1:56:25.000 by -0:04:57.136\n"
            "warn: some subtitles now have negative timings, which can cause invalid subtitle files\n"
        ),
    ],
    ids=["without stdout", "with real alass stdout"],
)
def test_issue_1039_warped_and_clamped_output_is_measured_and_rejected(
    tmp_path, stdout
):
    from subtitles.tools.alass_analysis import analyze_alass_output

    in_cues, out_cues = _issue_1039_cues()
    in_path = tmp_path / "input.hr.srt"
    out_path = tmp_path / "output.hr.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(
        str(in_path), str(out_path), stdout=stdout, no_fix_framerate=False
    )

    assert metrics["clamped_to_zero_count"] == 9
    assert metrics["framerate_scale_factor"] == pytest.approx(25.0 / 23.976, abs=0.002)
    assert metrics["offset_seconds"] == pytest.approx(-297.136, abs=0.5)
    assert "output_rejected_reason" in metrics
    assert "9 subtitle cues" in metrics["output_rejected_reason"]
    assert "00:00:00,000" in metrics["output_rejected_reason"]


def test_issue_1039_alass_rejection_falls_back_to_ffsubsync_and_preserves_original(
    monkeypatch, in_memory_runner, tmp_path
):
    """In overwrite mode with ALASS -> FFsubsync, warped ALASS output is rejected
    and discarded so FFsubsync receives the untouched original subtitle."""
    from subtitles.tools.subsync_engines import REASON_RESULT_REJECTED
    from subtitles.tools.subsyncer import SubSyncer

    in_cues, warped_cues = _issue_1039_cues()
    good_cues = [(s + 1_500, e + 1_500, t) for s, e, t in in_cues]

    subtitle = tmp_path / "Movie.hr.srt"
    _write_srt(subtitle, in_cues)
    original_bytes = subtitle.read_bytes()

    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which", lambda name: "/usr/bin/alass"
    )
    monkeypatch.setattr(SubSyncer, "_alass_environment", lambda self: {})

    calls = []
    ffsubsync_seen_input = {}

    def fake_alass_run(command, **kwargs):
        calls.append("alass")
        _write_srt(pathlib.Path(command[3]), warped_cues)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=(
                "info: 'reference file FPS/input file FPS' ratio is 25/23.976\n"
                "shifted block of 1197 subtitles with length 1:56:25.000 by -0:04:57.136\n"
            ),
            stderr="",
        )

    def fake_ffsubsync(self, output_path, **kwargs):
        calls.append("ffsubsync")
        ffsubsync_seen_input["bytes"] = pathlib.Path(self.srtin).read_bytes()
        _write_srt(pathlib.Path(output_path), good_cues)
        return {
            "retval": 0,
            "sync_was_successful": True,
            "offset_seconds": 1.5,
            "framerate_scale_factor": 1.0,
        }

    monkeypatch.setattr("subtitles.tools.subsyncer.subprocess.run", fake_alass_run)
    monkeypatch.setattr(SubSyncer, "_run_ffsubsync_engine", fake_ffsubsync)

    result = _run_sync(
        subtitle,
        tmp_path,
        ["alass", "ffsubsync"],
        max_offset_seconds="60",
        no_fix_framerate=False,
        output_mode="overwrite",
    )

    assert calls == ["alass", "ffsubsync"]
    assert ffsubsync_seen_input["bytes"] == original_bytes
    assert result.success
    assert [r.engine for r in result.failed_results] == ["alass"]
    assert result.failed_results[0].reason == REASON_RESULT_REJECTED
    assert "00:00:00,000" in result.failed_results[0].message
    assert [r.engine for r in result.successful_results] == ["ffsubsync"]
    assert subtitle.read_text(encoding="utf-8") == _build_srt(good_cues)
    assert in_memory_runner.failure_count(str(subtitle), "alass") == 1


def test_alass_only_rejection_keeps_original_untouched_even_with_max_offset_disabled(
    monkeypatch, in_memory_runner, tmp_path
):
    from subtitles.tools.subsync_engines import REASON_RESULT_REJECTED
    from subtitles.tools.subsyncer import SubSyncer

    in_cues, warped_cues = _issue_1039_cues()
    subtitle = tmp_path / "Movie.hr.srt"
    _write_srt(subtitle, in_cues)
    original_text = subtitle.read_text(encoding="utf-8")

    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which", lambda name: "/usr/bin/alass"
    )
    monkeypatch.setattr(SubSyncer, "_alass_environment", lambda self: {})
    monkeypatch.setattr(
        "subtitles.tools.subsyncer.subprocess.run",
        lambda command, **kwargs: (
            _write_srt(pathlib.Path(command[3]), warped_cues)
            or subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        ),
    )

    result = _run_sync(
        subtitle,
        tmp_path,
        ["alass"],
        max_offset_seconds="0",
        no_fix_framerate=False,
        output_mode="overwrite",
    )

    assert not result.success
    assert result.failed_results[0].reason == REASON_RESULT_REJECTED
    assert subtitle.read_text(encoding="utf-8") == original_text
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Movie.hr.srt", "Movie.mkv"]


def test_keep_all_discards_rejected_alass_output_and_reports_reason_in_job_message(
    monkeypatch, in_memory_runner, tmp_path
):
    from subtitles.sync import _sync_outcome_message
    from subtitles.tools.subsync_engines import engine_output_path
    from subtitles.tools.subsyncer import SubSyncer

    in_cues, warped_cues = _issue_1039_cues()
    good_cues = [(s + 2_000, e + 2_000, t) for s, e, t in in_cues]

    subtitle = tmp_path / "Movie.hr.srt"
    _write_srt(subtitle, in_cues)
    original_text = subtitle.read_text(encoding="utf-8")

    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which", lambda name: "/usr/bin/alass"
    )
    monkeypatch.setattr(SubSyncer, "_alass_environment", lambda self: {})
    monkeypatch.setattr(
        "subtitles.tools.subsyncer.subprocess.run",
        lambda command, **kwargs: (
            _write_srt(pathlib.Path(command[3]), warped_cues)
            or subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        ),
    )
    monkeypatch.setattr(
        SubSyncer,
        "_run_ffsubsync_engine",
        lambda self, output_path, **kwargs: (
            _write_srt(pathlib.Path(output_path), good_cues)
            or {
                "retval": 0,
                "sync_was_successful": True,
                "offset_seconds": 2.0,
                "framerate_scale_factor": 1.0,
            }
        ),
    )

    result = _run_sync(
        subtitle,
        tmp_path,
        ["alass", "ffsubsync"],
        max_offset_seconds="60",
        output_mode="keep_all",
    )

    assert result.success
    assert subtitle.read_text(encoding="utf-8") == original_text
    assert not engine_output_path(str(subtitle), "alass").exists()
    assert engine_output_path(str(subtitle), "ffsubsync").exists()
    outcome = _sync_outcome_message(result)
    assert "ALASS result rejected:" in outcome
    assert "00:00:00,000" in outcome


def test_alass_large_constant_offset_is_rejected_by_max_offset_seconds_and_falls_back(
    monkeypatch, in_memory_runner, tmp_path
):
    """A large positive shift has no clamped cues, so Max Offset Seconds must catch it."""
    from subtitles.tools.subsync_engines import REASON_RESULT_REJECTED
    from subtitles.tools.subsyncer import SubSyncer

    in_cues = _regular_cues(60, start_ms=60_000, step_ms=20_000)
    shifted_too_far = [(s + 180_000, e + 180_000, t) for s, e, t in in_cues]
    good_cues = [(s + 4_000, e + 4_000, t) for s, e, t in in_cues]

    subtitle = tmp_path / "Movie.en.srt"
    _write_srt(subtitle, in_cues)

    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which", lambda name: "/usr/bin/alass"
    )
    monkeypatch.setattr(SubSyncer, "_alass_environment", lambda self: {})
    monkeypatch.setattr(
        "subtitles.tools.subsyncer.subprocess.run",
        lambda command, **kwargs: (
            _write_srt(pathlib.Path(command[3]), shifted_too_far)
            or subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        ),
    )
    monkeypatch.setattr(
        SubSyncer,
        "_run_ffsubsync_engine",
        lambda self, output_path, **kwargs: (
            _write_srt(pathlib.Path(output_path), good_cues)
            or {
                "retval": 0,
                "sync_was_successful": True,
                "offset_seconds": 4.0,
                "framerate_scale_factor": 1.0,
            }
        ),
    )

    result = _run_sync(
        subtitle, tmp_path, ["alass", "ffsubsync"], max_offset_seconds="60"
    )

    assert result.success
    assert [r.engine for r in result.failed_results] == ["alass"]
    assert result.failed_results[0].reason == REASON_RESULT_REJECTED
    assert "180.000" in result.failed_results[0].message
    assert [r.engine for r in result.successful_results] == ["ffsubsync"]


def test_alass_large_offset_is_accepted_when_within_higher_max_offset_seconds(
    monkeypatch, in_memory_runner, tmp_path
):
    from subtitles.tools.subsyncer import SubSyncer

    in_cues = _regular_cues(60, start_ms=60_000, step_ms=20_000)
    shifted = [(s + 180_000, e + 180_000, t) for s, e, t in in_cues]

    subtitle = tmp_path / "Movie.en.srt"
    _write_srt(subtitle, in_cues)

    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which", lambda name: "/usr/bin/alass"
    )
    monkeypatch.setattr(SubSyncer, "_alass_environment", lambda self: {})
    monkeypatch.setattr(
        "subtitles.tools.subsyncer.subprocess.run",
        lambda command, **kwargs: (
            _write_srt(pathlib.Path(command[3]), shifted)
            or subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        ),
    )

    result = _run_sync(subtitle, tmp_path, ["alass"], max_offset_seconds="300")

    assert result.success
    assert result.first_success.raw_result["offset_seconds"] == pytest.approx(180.0)
    assert result.first_success.raw_result["framerate_scale_factor"] == pytest.approx(
        1.0
    )


def test_valid_alass_sync_records_real_offset_and_scale_in_history(
    monkeypatch, in_memory_runner, tmp_path
):
    """History must record the real shift and scale factor, never fake 0 / 0.00."""
    from subtitles.tools import subsyncer as module
    from subtitles.tools.subsyncer import SubSyncer

    in_cues = _regular_cues(80, start_ms=60_000, step_ms=25_000)
    synced_cues = [(s - 12_400, e - 12_400, t) for s, e, t in in_cues]

    subtitle = tmp_path / "Movie.en.srt"
    _write_srt(subtitle, in_cues)

    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which", lambda name: "/usr/bin/alass"
    )
    monkeypatch.setattr(SubSyncer, "_alass_environment", lambda self: {})
    monkeypatch.setattr(
        "subtitles.tools.subsyncer.subprocess.run",
        lambda command, **kwargs: (
            _write_srt(pathlib.Path(command[3]), synced_cues)
            or subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        ),
    )

    result = _run_sync(
        subtitle, tmp_path, ["alass"], max_offset_seconds="60", no_fix_framerate=True
    )

    assert result.success
    raw = result.first_success.raw_result
    assert raw["offset_seconds"] == pytest.approx(-12.4)
    assert raw["framerate_scale_factor"] == pytest.approx(1.0)

    recorded = []
    monkeypatch.setattr(module, "language_from_alpha2", lambda code: "English")
    monkeypatch.setattr(
        module,
        "history_log_movie",
        lambda **kwargs: recorded.append(kwargs["result"].message),
    )
    monkeypatch.setattr(
        module,
        "path_mappings",
        SimpleNamespace(path_replace_reverse_instance=lambda p, i, m: p),
    )

    syncer = SubSyncer()
    syncer.reference = str(tmp_path / "Movie.mkv")
    syncer._log_sync_history(
        result.first_success, "overwrite", "en", False, False, radarr_id=42
    )

    assert recorded
    assert "offset of -12.4 seconds" in recorded[0]
    assert "framerate scale factor of 1.00." in recorded[0]


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "info: 'reference file FPS/input file FPS' ratio is 25/23.976\n"
        "shifted block of 120 subtitles with length 1:55:00.000 by 0:00:01.500\n",
    ],
    ids=["without stdout", "with stdout ratio"],
)
def test_valid_framerate_conversion_is_accepted_under_max_offset(tmp_path, stdout):
    """A genuine 25 -> 23.976 fps conversion with a 1.5s initial offset moves cues
    near the end of a 2h movie by ~295s, and must still be accepted under max_offset=60."""
    from subtitles.tools.alass_analysis import analyze_alass_output
    from subtitles.tools.subsync_engines import validate_engine_result

    scale = 25.0 / 23.976
    in_cues = _regular_cues(120, start_ms=30_000, step_ms=58_000)
    out_cues = [
        (int(round(s * scale + 1_500)), int(round(e * scale + 1_500)), t)
        for s, e, t in in_cues
    ]
    in_path = tmp_path / "in.srt"
    out_path = tmp_path / "out.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(
        str(in_path), str(out_path), stdout=stdout, no_fix_framerate=False
    )

    assert "output_rejected_reason" not in metrics
    assert metrics["offset_seconds"] == pytest.approx(1.5, abs=0.1)
    assert metrics["framerate_scale_factor"] == pytest.approx(scale, abs=0.002)
    validate_engine_result("alass", metrics, "60")


def test_framerate_drift_is_rejected_when_no_fix_framerate_is_enabled(tmp_path):
    """When -g (no_fix_framerate) is enabled, drift across a film is not a valid FPS fix."""
    from subtitles.tools.alass_analysis import analyze_alass_output
    from subtitles.tools.subsync_engines import (
        SyncResultRejectedError,
        validate_engine_result,
    )

    in_cues = _regular_cues(100, start_ms=30_000, step_ms=60_000)
    out_cues = [
        (int(round(s * 1.0427)), int(round(e * 1.0427)), t) for s, e, t in in_cues
    ]
    in_path = tmp_path / "in.srt"
    out_path = tmp_path / "out.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(
        str(in_path), str(out_path), stdout="", no_fix_framerate=True
    )

    with pytest.raises(SyncResultRejectedError, match="maximum offset"):
        validate_engine_result("alass", metrics, "60")


def test_valid_commercial_cut_split_within_max_offset_is_accepted(tmp_path):
    from subtitles.tools.alass_analysis import analyze_alass_output
    from subtitles.tools.subsync_engines import validate_engine_result

    in_cues = _regular_cues(60, start_ms=20_000, step_ms=20_000)
    out_cues = [
        (s + (2_000 if i < 30 else 42_000), e + (2_000 if i < 30 else 42_000), t)
        for i, (s, e, t) in enumerate(in_cues)
    ]
    in_path = tmp_path / "in.srt"
    out_path = tmp_path / "out.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(
        str(in_path), str(out_path), stdout="", no_fix_framerate=False
    )

    assert "output_rejected_reason" not in metrics
    assert metrics["framerate_scale_factor"] == pytest.approx(1.0)
    assert metrics["p90_offset_seconds"] == pytest.approx(42.0)
    validate_engine_result("alass", metrics, "60")


@pytest.mark.parametrize("no_fix_framerate", [False, True])
def test_bad_split_warp_exceeding_max_offset_is_rejected(tmp_path, no_fix_framerate):
    """First half stays at +2s while second half warps by +200s."""
    from subtitles.tools.alass_analysis import analyze_alass_output
    from subtitles.tools.subsync_engines import (
        SyncResultRejectedError,
        validate_engine_result,
    )

    in_cues = _regular_cues(100, start_ms=20_000, step_ms=30_000)
    out_cues = [
        (s + (2_000 if i < 60 else 200_000), e + (2_000 if i < 60 else 200_000), t)
        for i, (s, e, t) in enumerate(in_cues)
    ]
    in_path = tmp_path / "in.srt"
    out_path = tmp_path / "out.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(
        str(in_path), str(out_path), stdout="", no_fix_framerate=no_fix_framerate
    )

    with pytest.raises(SyncResultRejectedError, match="maximum offset"):
        validate_engine_result("alass", metrics, "60")


def test_single_cue_clamped_near_zero_is_not_falsely_rejected(tmp_path):
    """A legitimate -2s shift clamping one cue originally at 00:00:01,500 is valid."""
    from subtitles.tools.alass_analysis import analyze_alass_output
    from subtitles.tools.subsync_engines import validate_engine_result

    in_cues = [(1_500, 3_500, "Opening title")] + _regular_cues(
        50, start_ms=10_000, step_ms=15_000
    )
    out_cues = [(0, 2_000, "Opening title")] + [
        (s - 2_000, e - 2_000, t) for s, e, t in in_cues[1:]
    ]
    in_path = tmp_path / "in.srt"
    out_path = tmp_path / "out.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(str(in_path), str(out_path))

    assert "output_rejected_reason" not in metrics
    assert metrics["offset_seconds"] == pytest.approx(-2.0)
    validate_engine_result("alass", metrics, "60")


def test_input_cues_already_at_zero_are_not_counted_as_clamped(tmp_path):
    from subtitles.tools.alass_analysis import analyze_alass_output
    from subtitles.tools.subsync_engines import validate_engine_result

    in_cues = [
        (0, 2_000, "Credit 1"),
        (0, 2_500, "Credit 2"),
        (0, 3_000, "Credit 3"),
    ] + _regular_cues(40, start_ms=15_000, step_ms=15_000)
    out_cues = in_cues[:3] + [(s + 500, e + 500, t) for s, e, t in in_cues[3:]]
    in_path = tmp_path / "in.srt"
    out_path = tmp_path / "out.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(str(in_path), str(out_path))

    assert "output_rejected_reason" not in metrics
    assert metrics["clamped_to_zero_count"] == 0
    validate_engine_result("alass", metrics, "60")


def test_severe_monotonicity_corruption_is_rejected(tmp_path):
    from subtitles.tools.alass_analysis import analyze_alass_output
    from subtitles.tools.subsync_engines import (
        SyncResultRejectedError,
        validate_engine_result,
    )

    in_cues = _regular_cues(40, start_ms=20_000, step_ms=10_000)
    # Reverse pairs so every second step jumps backward by > 1s.
    out_cues = []
    for i, (s, e, t) in enumerate(in_cues):
        shift = 15_000 if i % 2 == 0 else -15_000
        out_cues.append((s + shift, e + shift, t))
    in_path = tmp_path / "in.srt"
    out_path = tmp_path / "out.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(str(in_path), str(out_path))

    assert "output_rejected_reason" in metrics
    assert "ordering" in metrics["output_rejected_reason"]
    with pytest.raises(SyncResultRejectedError):
        validate_engine_result("alass", metrics, "60")


def test_timestamp_collapse_to_nonzero_timestamp_is_rejected(tmp_path):
    from subtitles.tools.alass_analysis import analyze_alass_output

    in_cues = _regular_cues(30, start_ms=20_000, step_ms=10_000)
    out_cues = [(50_000, 52_000, t) for _, _, t in in_cues]
    in_path = tmp_path / "in.srt"
    out_path = tmp_path / "out.srt"
    _write_srt(in_path, in_cues)
    _write_srt(out_path, out_cues)

    metrics = analyze_alass_output(str(in_path), str(out_path))

    assert "output_rejected_reason" in metrics
    assert "collapsed" in metrics["output_rejected_reason"]


def test_unreadable_or_truncated_output_from_valid_input_is_rejected(tmp_path):
    from subtitles.tools.alass_analysis import analyze_alass_output

    in_cues = _regular_cues(20, start_ms=20_000, step_ms=10_000)
    in_path = tmp_path / "in.srt"
    bad_path = tmp_path / "bad.srt"
    truncated_path = tmp_path / "truncated.srt"
    _write_srt(in_path, in_cues)
    bad_path.write_text("not a subtitle", encoding="utf-8")
    _write_srt(truncated_path, in_cues[:4])

    bad_metrics = analyze_alass_output(str(in_path), str(bad_path))
    assert "output_rejected_reason" in bad_metrics
    assert "unreadable" in bad_metrics["output_rejected_reason"]

    trunc_metrics = analyze_alass_output(str(in_path), str(truncated_path))
    assert "output_rejected_reason" in trunc_metrics
    assert "dropped too many" in trunc_metrics["output_rejected_reason"]


def test_cp1250_croatian_srt_and_ass_with_comments_are_measured_cleanly(tmp_path):
    from subtitles.tools.alass_analysis import analyze_alass_output

    # Croatian cp1250 SRT
    in_cues = [
        (30_000 + i * 10_000, 32_500 + i * 10_000, f"Čovjek živi ovdje, šuma đak {i}")
        for i in range(25)
    ]
    out_cues = [(s + 3_200, e + 3_200, t) for s, e, t in in_cues]
    in_srt = tmp_path / "croatian.hr.srt"
    out_srt = tmp_path / "croatian.out.srt"
    _write_srt(in_srt, in_cues, encoding="cp1250")
    _write_srt(out_srt, out_cues, encoding="cp1250")

    srt_metrics = analyze_alass_output(str(in_srt), str(out_srt))
    assert "output_rejected_reason" not in srt_metrics
    assert srt_metrics["offset_seconds"] == pytest.approx(3.2)
    assert srt_metrics["framerate_scale_factor"] == pytest.approx(1.0)

    # ASS with Comment lines and an out-of-order sign at the end
    ass_header = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
        "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,"
        "100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    in_events = [
        "Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Metadata comment",
        "Dialogue: 0,0:01:00.00,0:01:03.00,Default,,0,0,0,,First line",
        "Dialogue: 0,0:02:00.00,0:02:03.00,Default,,0,0,0,,Second line",
        "Dialogue: 0,0:03:00.00,0:03:03.00,Default,,0,0,0,,Third line",
        "Dialogue: 0,0:00:30.00,0:00:33.00,Default,,0,0,0,,Out-of-order sign",
    ]
    out_events = [
        "Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Metadata comment",
        "Dialogue: 0,0:01:02.50,0:01:05.50,Default,,0,0,0,,First line",
        "Dialogue: 0,0:02:02.50,0:02:05.50,Default,,0,0,0,,Second line",
        "Dialogue: 0,0:03:02.50,0:03:05.50,Default,,0,0,0,,Third line",
        "Dialogue: 0,0:00:32.50,0:00:35.50,Default,,0,0,0,,Out-of-order sign",
    ]
    in_ass = tmp_path / "show.en.ass"
    out_ass = tmp_path / "show.out.ass"
    in_ass.write_text(ass_header + "\n".join(in_events) + "\n", encoding="utf-8")
    out_ass.write_text(ass_header + "\n".join(out_events) + "\n", encoding="utf-8")

    ass_metrics = analyze_alass_output(str(in_ass), str(out_ass))
    assert "output_rejected_reason" not in ass_metrics
    assert ass_metrics["offset_seconds"] == pytest.approx(2.5)
    assert ass_metrics["framerate_scale_factor"] == pytest.approx(1.0)


def test_non_text_subtitle_falls_back_to_alass_stdout_parsing(tmp_path):
    """Binary subtitle formats like .idx still get measured offset/scale from stdout."""
    from subtitles.tools.alass_analysis import analyze_alass_output
    from subtitles.tools.subsync_engines import (
        SyncResultRejectedError,
        validate_engine_result,
    )

    in_idx = tmp_path / "movie.idx"
    out_idx = tmp_path / "movie.out.idx"
    in_idx.write_bytes(b"# VobSub index file, v7\n")
    out_idx.write_bytes(b"# VobSub index file, v7\n")

    stdout = (
        "info: 'reference file FPS/input file FPS' ratio is 25/23.976\n"
        "shifted block of 10 subtitles with length 0:05:00.000 by -0:00:05.000\n"
        "shifted block of 90 subtitles with length 1:40:00.000 by -0:03:15.500\n"
    )
    metrics = analyze_alass_output(
        str(in_idx), str(out_idx), stdout=stdout, no_fix_framerate=False
    )

    assert metrics["framerate_scale_factor"] == pytest.approx(25.0 / 23.976, abs=0.001)
    assert metrics["offset_seconds"] == pytest.approx(-195.5)
    assert metrics["alass_split_blocks"] == 2
    with pytest.raises(SyncResultRejectedError, match="195.500"):
        validate_engine_result("alass", metrics, "60")
