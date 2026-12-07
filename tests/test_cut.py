"""Tests for ffmpeg command building and real cutting on synthetic video."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from video_clipper.cut import (
    CutCancelled,
    clamp_horizontal,
    CutError,
    build_ffmpeg_command,
    cut_segment,
    remove_source,
    split_for_telegram,
    vertical_args,
)
from video_clipper.probe import probe_media
from video_clipper.segments import Segment

FFMPEG = subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0
pytestmark = pytest.mark.skipif(not FFMPEG, reason="нужен ffmpeg")


@pytest.fixture(scope="module")
def ten_seconds(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("media") / "ten.mp4"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )
    return path


class TestTimeout:
    """Зависший ffmpeg обязан упираться в дедлайн, а не жить вечно."""

    def _slow_ffmpeg(self, tmp_path: Path) -> Path:
        script = tmp_path / "slow_ffmpeg"
        script.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, sys, time\n"
            "pathlib.Path(sys.argv[-1]).write_bytes(b'partial')\n"
            "time.sleep(30)\n"
        )
        script.chmod(0o755)
        return script

    def test_stalled_encoder_times_out_and_leaves_no_partial_file(self, tmp_path, ten_seconds):
        script = self._slow_ffmpeg(tmp_path)
        out = tmp_path / "cut.mp4"
        started = time.monotonic()
        with pytest.raises(CutError) as exc:
            cut_segment(
                ten_seconds, out, Segment(0.0, 60.0), fast=False,
                ffmpeg_path=str(script), progress=lambda *args: None, timeout=1.0,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 6, f"дедлайн не сработал: {elapsed:.1f} с"
        message = str(exc.value)
        assert "не успел обработать" in message and "готово 0%" in message, message
        assert not out.exists(), "битый файл остался в output/"


class TestCommand:
    def test_accurate_default(self):
        cmd = build_ffmpeg_command("in.mp4", "out.mp4", Segment(1, 2))
        assert cmd[0] == "ffmpeg"
        assert "-ss" in cmd and cmd[cmd.index("-ss") + 1] == "1.000"
        assert "-t" in cmd and cmd[cmd.index("-t") + 1] == "1.000"
        assert "libx264" in cmd and "aac" in cmd
        assert "copy" not in cmd

    def test_fast_uses_stream_copy(self):
        cmd = build_ffmpeg_command("in.mp4", "out.mp4", Segment(1, 2), fast=True)
        assert "-c" in cmd and cmd[cmd.index("-c") + 1] == "copy"
        assert "libx264" not in cmd

    def test_no_audio_stream(self):
        cmd = build_ffmpeg_command("in.mp4", "out.mp4", Segment(1, 2), has_audio=False)
        assert "-an" in cmd

    def test_input_seek_before_input_file(self):
        cmd = build_ffmpeg_command("in.mp4", "out.mp4", Segment(1, 2))
        assert cmd.index("-ss") < cmd.index("-i")


class TestVertical:
    def test_crop_filter(self):
        cmd = build_ffmpeg_command("in.mp4", "out.mp4", Segment(0, 1), vertical=True)
        joined = " ".join(cmd)
        assert "force_original_aspect_ratio=increase" in joined
        assert "crop=1080:1920" in joined
        assert "libx264" in cmd

    def test_blur_filter_uses_two_inputs(self):
        cmd = build_ffmpeg_command("in.mp4", "out.mp4", Segment(0, 1), vertical=True, layout="blur")
        joined = " ".join(cmd)
        assert "-filter_complex" in cmd
        # blur is computed on a small backdrop (270x480) and scaled up
        assert "gblur=sigma=8" in joined
        assert "scale=270:480" in joined
        assert "overlay=(W-w)*0.5000:(H-h)/2" in joined

    def test_vertical_ignores_fast(self):
        cmd = build_ffmpeg_command("in.mp4", "out.mp4", Segment(0, 1), fast=True, vertical=True)
        assert "copy" not in cmd

    def test_custom_size(self):
        cmd = build_ffmpeg_command("in.mp4", "out.mp4", Segment(0, 1), vertical=True, vertical_size=(720, 1280))
        assert "crop=720:1280" in " ".join(cmd)

    def test_pick_vertical_size_caps_720p_sources(self):
        from video_clipper.cut import pick_vertical_size

        assert pick_vertical_size(720) == (720, 1280)
        assert pick_vertical_size(480) == (720, 1280)
        assert pick_vertical_size(1080) == (1080, 1920)
        assert pick_vertical_size(None) == (1080, 1920)

    def test_vertical_name(self):
        from video_clipper.cut import vertical_name

        assert vertical_name("a__1__2.mp4", False) == "a__1__2.mp4"
        assert vertical_name("a__1__2.mp4", True) == "a__1__2_vertical.mp4"
        assert vertical_name("a__1__2.mp4", True, "blur") == "a__1__2_vertical_blur.mp4"

    def test_real_vertical_cut(self, ten_seconds, tmp_path):
        out = tmp_path / "v.mp4"
        res = cut_segment(
            ten_seconds, out, Segment(1, 2), vertical=True, vertical_size=(360, 640)
        )
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
            capture_output=True, text=True,
        )
        assert probe.stdout.strip() == "360,640"
        assert res.mode == "accurate+vertical"

    def test_real_vertical_blur_cut(self, ten_seconds, tmp_path):
        out = tmp_path / "vb.mp4"
        res = cut_segment(
            ten_seconds, out, Segment(1, 2), vertical=True, layout="blur",
            vertical_size=(360, 640),
        )
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
            capture_output=True, text=True,
        )
        assert probe.stdout.strip() == "360,640"
        assert res.mode == "accurate+vertical-blur"


class TestWholeAndShrink:
    def test_copy_whole_keeps_duration(self, ten_seconds, tmp_path):
        from video_clipper.cut import copy_whole

        out = tmp_path / "full.mp4"
        res = copy_whole(ten_seconds, out)
        assert out.is_file()
        assert res.duration == pytest.approx(10.0, abs=0.2)
        assert res.mode.startswith("whole")

    def test_shrink_stops_when_fits(self, tmp_path):
        from video_clipper.cut import shrink_to_fit

        src = tmp_path / "in.mp4"
        src.write_bytes(b"x" * 1000)
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            out = Path(cmd[-1])
            out.write_bytes(b"x" * 10)

            class R:
                returncode = 0
                stderr = ""

            return R()

        result = shrink_to_fit(src, tmp_path / "out.mp4", limit_bytes=100, runner=runner)
        assert result.stat().st_size == 10
        assert len(calls) == 1

    def test_shrink_retries_second_pass(self, tmp_path):
        from video_clipper.cut import shrink_to_fit

        src = tmp_path / "in.mp4"
        src.write_bytes(b"x" * 1000)
        sizes = [500, 50]
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            Path(cmd[-1]).write_bytes(b"x" * sizes[len(calls) - 1])

            class R:
                returncode = 0
                stderr = ""

            return R()

        result = shrink_to_fit(src, tmp_path / "out.mp4", limit_bytes=100, runner=runner)
        assert len(calls) == 2
        assert "480" in " ".join(calls[1])
        assert result.stat().st_size == 50


@pytest.fixture(scope="module")
def gop_clip(tmp_path_factory) -> Path:
    """Ten seconds with a keyframe every 0.4 s — a normal web video looks like this."""
    path = tmp_path_factory.mktemp("media") / "gop.mp4"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "10",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )
    return path


class TestSplitForTelegram:
    def test_small_file_is_returned_as_is(self, gop_clip, tmp_path):
        assert split_for_telegram(gop_clip, tmp_path, limit_bytes=10_000_000) == [gop_clip]

    def test_big_file_is_split_without_re_encoding(self, gop_clip, tmp_path):
        ten_seconds = gop_clip
        limit = ten_seconds.stat().st_size // 3
        parts = split_for_telegram(ten_seconds, tmp_path / "parts", limit_bytes=limit)
        assert len(parts) >= 2, parts
        assert all(part.stat().st_size <= limit for part in parts)
        total = sum(probe_media(str(part), "ffprobe").duration for part in parts)
        original = probe_media(str(ten_seconds), "ffprobe").duration
        # части режутся по ключевым кадрам, поэтому немного перекрываются
        assert original <= total <= original * 1.5, (total, original)
        for part in parts:
            info = probe_media(str(part), "ffprobe")
            assert (info.width, info.height) == (320, 240), "качество не должно меняться"

    def test_names_are_numbered(self, gop_clip, tmp_path):
        parts = split_for_telegram(gop_clip, tmp_path, limit_bytes=gop_clip.stat().st_size // 2)
        assert [p.name for p in parts] == [
            f"gop_part{i}.mp4" for i in range(1, len(parts) + 1)
        ]

    def test_clip_without_keyframes_is_refused(self, ten_seconds, tmp_path):
        """Один ключевой кадр на весь клип: copy-split продублировал бы видео."""
        with pytest.raises(CutError, match="ключевых кадров"):
            split_for_telegram(ten_seconds, tmp_path, limit_bytes=ten_seconds.stat().st_size // 3)


class TestCutProgress:
    def test_ffmpeg_reports_growing_fractions(self, ten_seconds, tmp_path):
        seen: list[tuple[str, float | None, str]] = []
        result = cut_segment(
            ten_seconds,
            tmp_path / "out.mp4",
            Segment(1.0, 6.0),
            progress=lambda stage, fraction, detail: seen.append((stage, fraction, detail)),
        )
        assert result.duration > 4.5
        stages = {stage for stage, _, _ in seen}
        assert stages == {"encode"}
        fractions = [f for _, f, _ in seen if f is not None]
        assert fractions, "ffmpeg должен был сообщить прогресс"
        assert fractions == sorted(fractions), "прогресс обязан расти"
        assert fractions[-1] > 0.9

    def test_missing_ffmpeg_still_fails_cleanly(self, tmp_path):
        with pytest.raises(CutError):
            cut_segment(
                tmp_path / "нет.mp4",
                tmp_path / "out.mp4",
                Segment(0.0, 1.0),
                progress=lambda *a: None,
            )


class TestCutSegment:
    def test_accurate_duration(self, ten_seconds, tmp_path):
        out = tmp_path / "accurate.mp4"
        res = cut_segment(ten_seconds, out, Segment(2, 4), fast=False)
        assert out.is_file() and out.stat().st_size > 0
        assert res.duration == pytest.approx(2.0, abs=0.15)
        assert res.mode == "accurate"
        assert res.size_bytes == out.stat().st_size

    def test_fast_duration(self, ten_seconds, tmp_path):
        out = tmp_path / "fast.mp4"
        res = cut_segment(ten_seconds, out, Segment(2, 4), fast=True)
        assert out.is_file()
        assert res.mode == "fast"
        assert res.duration == pytest.approx(2.0, abs=0.6)

    def test_audio_is_kept(self, ten_seconds, tmp_path):
        out = tmp_path / "with_audio.mp4"
        cut_segment(ten_seconds, out, Segment(1, 2))
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=codec_type", "-of", "csv=p=0", str(out)],
            capture_output=True, text=True,
        )
        assert "audio" in probe.stdout

    def test_ffmpeg_failure_raises(self, tmp_path):
        with pytest.raises(CutError, match="ffmpeg завершился"):
            cut_segment(
                tmp_path / "missing.mp4", tmp_path / "out.mp4", Segment(0, 1),
                ffmpeg_path="ffmpeg",
            )

    def test_remove_source(self, tmp_path):
        f = tmp_path / "tmp" / "file.mp4"
        f.parent.mkdir()
        f.write_bytes(b"x")
        remove_source(f)
        assert not f.exists() and not f.parent.exists()


class TestCancel:
    def test_cancel_before_the_encoder_starts(self, ten_seconds, tmp_path):
        stop = threading.Event()
        stop.set()
        out = tmp_path / "never.mp4"
        with pytest.raises(CutCancelled):
            cut_segment(
                ten_seconds, out, Segment(0, 5), progress=lambda *a: None, cancel=stop
            )
        assert not out.exists()

    def test_cancel_midway_removes_the_partial_file(self, ten_seconds, tmp_path):
        stop = threading.Event()
        out = tmp_path / "half.mp4"

        def progress(stage, fraction, detail):
            if fraction is not None and fraction >= 0.05:
                stop.set()

        with pytest.raises(CutCancelled):
            cut_segment(ten_seconds, out, Segment(0, 10), progress=progress, cancel=stop)
        assert not out.exists(), "недописанный файл не должен оставаться"

    def test_job_control_kills_the_process_it_started(self):
        from video_clipper.gui import JobControl

        class FakeProc:
            def __init__(self):
                self.killed = False

            def kill(self):
                self.killed = True

        proc = FakeProc()
        control = JobControl()
        control.register(proc)
        assert control.is_set() is False
        control.stop()
        assert control.is_set() is True
        assert proc.killed is True


class TestHorizontalWindow:
    def test_crop_window_moves_left_and_right(self):
        left = vertical_args("crop", (720, 1280), 0.0)
        right = vertical_args("crop", (720, 1280), 1.0)
        centre = vertical_args("crop", (720, 1280), 0.5)
        assert "crop=720:1280:(iw-720)*0.0000" in left[1]
        assert "crop=720:1280:(iw-720)*1.0000" in right[1]
        assert "crop=720:1280:(iw-720)*0.5000" in centre[1]

    def test_blur_overlay_uses_the_same_shift(self):
        _, filt = vertical_args("blur", (720, 1280), 0.25)
        assert "overlay=(W-w)*0.2500" in filt

    def test_values_are_clamped(self):
        assert clamp_horizontal(-3) == 0.0
        assert clamp_horizontal(9) == 1.0
        assert clamp_horizontal(None) == 0.5
        assert clamp_horizontal(float("nan")) == 0.5
        assert clamp_horizontal("0.3") == 0.3

    def test_filename_marks_the_window(self):
        from video_clipper.cut import vertical_name

        assert vertical_name("a.mp4", True, "crop", 0.5) == "a_vertical.mp4"
        assert vertical_name("a.mp4", True, "crop", 0.7) == "a_vertical_krop70.mp4"
        assert vertical_name("a.mp4", True, "blur", 0.0) == "a_vertical_blur_krop0.mp4"
        assert vertical_name("a.mp4", False, "crop", 0.7) == "a.mp4"

    def test_command_carries_the_position(self):
        cmd = build_ffmpeg_command(
            "in.mp4", "out.mp4", Segment(0, 1), vertical=True, vertical_size=(720, 1280),
            horizontal=0.75,
        )
        joined = " ".join(cmd)
        assert "(iw-720)*0.7500" in joined
