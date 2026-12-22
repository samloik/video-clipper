"""Tests for source handling: local files, yt-dlp download (mocked)."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from video_clipper.config import load_config
from video_clipper.probe import MediaInfo
from video_clipper.segments import Segment, is_open_end, parse_range_spec
from video_clipper.source import (
    SECTION_RETRY_ATTEMPTS,
    ChallengeCooldown,
    Source,
    SourceError,
    explain_error,
    fit_segments_to_source,
    is_url,
    prepare_source,
    resolve_open_ends_after_download,
    resolve_open_ends_for_source,
    validate_against_source,
)

@pytest.fixture(autouse=True)
def _no_section_pause(monkeypatch):
    """Повтор участка не должен спать 75 секунд в тестах."""
    from video_clipper import source as source_module

    monkeypatch.setattr(source_module, "SECTION_RETRY_PAUSE", 0.0)


def _clean_config(**overrides):
    """Конфиг только из кодовых значений: тесты не должны зависеть от config.json."""
    cfg = load_config(Path("/nonexistent/video-clipper-config.json"))
    return cfg.with_overrides(**overrides) if overrides else cfg


pytestmark = pytest.mark.skipif(
    subprocess.run(["which", "ffmpeg"], capture_output=True).returncode != 0,
    reason="нужен ffmpeg",
)


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory) -> Path:
    """A 10-second synthetic mp4 with audio."""
    path = tmp_path_factory.mktemp("media") / "sample.mp4"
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


class TestIsUrl:
    @pytest.mark.parametrize("value", ["https://youtu.be/x", "http://a.b/c"])
    def test_urls(self, value):
        assert is_url(value) is True

    @pytest.mark.parametrize("value", ["video.mp4", "/tmp/a.mp4", "ftp://x"])
    def test_not_urls(self, value):
        assert is_url(value) is False


class TestLocalSource:
    def test_reads_media_info(self, sample_video):
        src = prepare_source(str(sample_video), _clean_config())
        assert isinstance(src, Source)
        assert src.is_temporary is False
        assert src.info.has_video and src.info.has_audio
        assert src.info.duration == pytest.approx(10.0, abs=0.2)

    def test_missing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            prepare_source(str(tmp_path / "nope.mp4"), _clean_config())


class TestCookieHints:
    def test_hint_added_for_signin_error(self, tmp_path):
        from video_clipper.source import _with_cookie_hint

        cfg = _clean_config().with_overrides(cookies=str(tmp_path / "c.txt"))
        msg = _with_cookie_hint(
            RuntimeError("ERROR: [youtube] x: Sign in to confirm you're not a bot"), cfg
        )
        assert "Экспортируй их из браузера" in msg
        assert str(tmp_path / "c.txt") in msg

    def test_plain_error_untouched(self):
        from video_clipper.source import _with_cookie_hint

        msg = _with_cookie_hint(RuntimeError("network unreachable"), _clean_config())
        assert msg == "network unreachable"

    def test_stale_cookie_warning(self, tmp_path, caplog):
        import os
        import time as _time

        from video_clipper.source import cookie_warning

        path = tmp_path / "cookies.txt"
        path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        old = _time.time() - 40 * 86400
        os.utime(path, (old, old))
        cfg = _clean_config().with_overrides(cookies=str(path))
        with caplog.at_level("WARNING"):
            cookie_warning(cfg)
        assert "не менялся" in caplog.text

    def test_fresh_cookies_no_warning(self, tmp_path, caplog):
        from video_clipper.source import cookie_warning

        path = tmp_path / "cookies.txt"
        path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        cfg = _clean_config().with_overrides(cookies=str(path))
        with caplog.at_level("WARNING"):
            cookie_warning(cfg)
        assert caplog.text == ""


class TestShiftSegments:
    def test_shift_for_section_file(self):
        from video_clipper.source import shift_segments

        shifted = shift_segments([Segment(2415, 2553)], 2415)
        assert (shifted[0].start, shifted[0].end) == (0.0, 138.0)

    def test_no_offset_keeps_segments(self):
        from video_clipper.source import shift_segments

        segs = [Segment(10, 20)]
        assert shift_segments(segs, 0.0) is segs

    def test_offset_is_applied_to_every_segment(self):
        from video_clipper.source import shift_segments

        shifted = shift_segments([Segment(100, 110), Segment(200, 210)], 100)
        assert [(s.start, s.end) for s in shifted] == [(0, 10), (100, 110)]


class TestChallengeCooldown:
    def test_second_attempt_is_refused_without_touching_the_network(self, tmp_path, monkeypatch):
        from video_clipper import source as source_module

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        until = source_module.note_challenge(600)
        calls: list[int] = []

        def fake_fetch(url, **kw):
            calls.append(1)
            raise AssertionError("во время паузы запросов к сайту быть не должно")

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        monkeypatch.setattr("mediafetch.fetch.metadata", lambda url, cfg, ttl=0: {"duration": 10})
        try:
            with pytest.raises(ChallengeCooldown) as excinfo:
                prepare_source("https://youtu.be/x", cfg, segments=[(0, 10)])
            assert excinfo.value.until == until
            assert "Следующая попытка" in str(excinfo.value)
            assert calls == []
        finally:
            source_module.clear_challenge()

    def test_cooldown_expires(self, tmp_path):
        from video_clipper import source as source_module

        _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        source_module.note_challenge(0.01)
        time.sleep(0.05)
        assert source_module.challenge_until() < time.time()
        source_module.clear_challenge()


class TestExplainError:
    def _cfg(self, tmp_path, age_days=None):
        path = tmp_path / "c.txt"
        path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        if age_days is not None:
            stamp = time.time() - age_days * 86400
            os.utime(path, (stamp, stamp))
        return _clean_config().with_overrides(cookies=str(path))

    def test_bot_check_with_fresh_cookies_mentions_both_attempts(self, tmp_path):
        """Свежий файл не оправдание: бот-чек воспроизводился именно с cookies."""
        text = explain_error(RuntimeError("Sign in to confirm you're not a bot"), self._cfg(tmp_path, 0.2))
        assert "Пробовал и без cookies" in text
        assert "перевыгрузи" in text.lower()
        assert "повтори через 10–15 минут" in text.lower()

    def test_bot_check_with_stale_cookies_asks_for_refresh(self, tmp_path):
        text = explain_error(RuntimeError("Sign in to confirm you're not a bot"), self._cfg(tmp_path, 60))
        assert "не менялся 60 дн." in text

    def test_bot_check_without_file_says_so(self, tmp_path):
        cfg = _clean_config().with_overrides(cookies=str(tmp_path / "нет.txt"))
        assert "файла cookies нет" in explain_error(RuntimeError("not a bot"), cfg)

    def test_ordinary_error_stays_ordinary(self, tmp_path):
        assert explain_error(RuntimeError("boom"), self._cfg(tmp_path, 1)) == "boom"


@pytest.fixture(autouse=True)
def clear_meta_cache():
    """Metadata caching must not leak between tests (they reuse the same fake URL)."""
    from video_clipper import source as source_module

    source_module._META_CACHE.clear()
    source_module.clear_challenge()
    yield
    source_module._META_CACHE.clear()
    source_module.clear_challenge()


class TestResolveOpenEnds:
    def test_metadata_is_called_with_url_first(self, monkeypatch):
        """Регрессия: аргументы fetch_metadata перепутаны местами — падало на cfg.strip."""
        cfg = load_config(Path("/nonexistent/video-clipper-config.json"))
        seen = {}

        def fake_metadata(url, config):
            seen["url"], seen["cfg"] = url, config
            return {"duration": 27.0}

        monkeypatch.setattr("video_clipper.source.fetch_metadata", fake_metadata)
        resolved = resolve_open_ends_for_source(
            [parse_range_spec("11-*")], "https://www.youtube.com/shorts/abc", cfg
        )
        assert seen["url"] == "https://www.youtube.com/shorts/abc"
        assert seen["cfg"] is cfg
        assert resolved[0].end == 27.0 and not is_open_end(resolved[0])

    def test_local_file_uses_probe(self, sample_video):
        cfg = load_config(Path("/nonexistent/video-clipper-config.json"))
        resolved = resolve_open_ends_for_source([parse_range_spec("2-*")], str(sample_video), cfg)
        assert resolved[0].end == pytest.approx(10.0, abs=0.5)

    def test_closed_segments_do_not_touch_the_network(self, monkeypatch):
        cfg = load_config(Path("/nonexistent/video-clipper-config.json"))

        def boom(*args, **kwargs):
            raise AssertionError("сеть не нужна, если конец задан")

        monkeypatch.setattr("video_clipper.source.fetch_metadata", boom)
        segs = [parse_range_spec("0-10")]
        assert resolve_open_ends_for_source(segs, "https://youtu.be/x", cfg) == segs


class TestSectionDuration:
    """Регрессия: клип «11-*» обрезался по длине скачанного фрагмента, а не ролика."""

    def _section_source(self, offset: float, length: float) -> Source:
        return Source(
            path=Path("/tmp/section.mp4"),
            title="section",
            is_temporary=True,
            info=MediaInfo(duration=length, has_video=True, has_audio=True),
            offset=offset,
            kind="section",
        )

    def test_absolute_duration_adds_the_offset(self):
        src = self._section_source(offset=11.0, length=17.2)
        assert src.absolute_duration == pytest.approx(28.2)

    def test_absolute_duration_floors_to_a_whole_millisecond(self):
        """11 + 17.2005 = 28.2005 → 28.200, иначе конец «до конца» уходит за ролик."""
        src = self._section_source(offset=11.0, length=17.2005)
        assert src.absolute_duration == 28.2

    def test_full_source_has_no_offset(self):
        src = self._section_source(offset=0.0, length=28.2)
        assert src.absolute_duration == pytest.approx(28.2)

    def test_open_end_resolves_to_the_end_of_the_original_video(self):
        src = self._section_source(offset=11.0, length=17.2)
        resolved = resolve_open_ends_after_download([parse_range_spec("11-*")], src)
        assert resolved[0].end == pytest.approx(28.2), "конец — конец ролика, а не фрагмента"

    def test_closed_segments_are_left_alone(self):
        src = self._section_source(offset=11.0, length=17.2)
        segments = [parse_range_spec("11-20")]
        assert resolve_open_ends_after_download(segments, src) == segments


class TestMediafetchDownload:
    """Загрузка по умолчанию идёт через общий mediafetch (без подставного downloader)."""

    @pytest.fixture(autouse=True)
    def _clean_caches(self):
        from video_clipper import source as source_module

        source_module._DOWNLOADED.clear()
        source_module._META_CACHE.clear()
        source_module.clear_challenge()
        yield
        source_module._DOWNLOADED.clear()
        source_module._META_CACHE.clear()
        source_module.clear_challenge()

    @staticmethod
    def _cfg(tmp_path, **overrides):
        base = {"cache_dir": tmp_path / "cache"}
        base.update(overrides)
        return _clean_config().with_overrides(**base)

    @staticmethod
    def _meta(monkeypatch, duration):
        monkeypatch.setattr(
            "mediafetch.fetch.metadata",
            lambda url, cfg, ttl=0: {"title": "Sample", "duration": duration},
        )

    @staticmethod
    def _media(sample_video, tmp_path, *, kind="video", offset=0.0, title="Sample", vid="abc123"):
        from mediafetch.fetch import Media

        dl = tmp_path / f"dl-{vid}-{kind}"
        dl.mkdir(parents=True, exist_ok=True)
        path = dl / f"{vid}-{title}.mp4"
        path.write_bytes(sample_video.read_bytes())
        return Media(
            path=path, kind=kind, title=title, video_id=vid,
            url="https://youtu.be/abc123", duration=10.0, offset=offset,
        )

    def test_full_download_goes_through_mediafetch(self, sample_video, tmp_path, monkeypatch):
        self._meta(monkeypatch, 30)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            return self._media(sample_video, tmp_path)

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        cfg = self._cfg(tmp_path, keep_source=True)
        src = prepare_source("https://youtu.be/abc123", cfg, segments=[(0, 28)], keep_source=True)

        assert calls[0]["want"] == "video"
        assert calls[0]["quality"] == {"video": 720, "audio": False}
        assert "start" not in calls[0] and calls[0]["out_dir"] == cfg.cache_dir
        assert src.kind == "full" and src.offset == 0.0
        assert src.path.parent == cfg.cache_dir
        assert src.path.name == "Sample-abc123.mp4", "имя должно находиться find_cached_source"
        assert src.is_temporary is False

    def test_section_download_passes_range(self, sample_video, tmp_path, monkeypatch):
        self._meta(monkeypatch, 600)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            return self._media(sample_video, tmp_path, kind="section", offset=10.0)

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        cfg = self._cfg(tmp_path)
        src = prepare_source("https://youtu.be/abc123", cfg, segments=[(10, 20)])

        assert calls[0]["start"] == 10 and calls[0]["end"] == 20
        assert src.kind == "section" and src.offset == 10.0
        assert src.is_temporary is True

    def test_bot_check_on_section_is_not_retried(self, tmp_path, monkeypatch):
        from mediafetch.ladder import Refused

        self._meta(monkeypatch, 600)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            raise Refused([("visionos", "бот-чек")], RuntimeError("Sign in to confirm you're not a bot"))

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        with pytest.raises(SourceError) as err:
            prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(10, 20)])
        assert "Секционная загрузка отклонена сайтом" in str(err.value)
        assert len(calls) == 1, "бот-чек не повторяем"

    def test_refusal_wave_is_retried_then_reported(self, tmp_path, monkeypatch):
        from mediafetch.ladder import Refused

        self._meta(monkeypatch, 600)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            raise Refused([("mweb", "формат недоступен")], RuntimeError("Requested format is not available"))

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        seen_progress = []
        with pytest.raises(SourceError) as err:
            prepare_source(
                "https://youtu.be/abc123", self._cfg(tmp_path), segments=[(10, 20)],
                progress=lambda stage, fraction, detail: seen_progress.append((stage, detail)),
            )
        assert "YouTube временно не отдал участок" in str(err.value)
        assert len(calls) == SECTION_RETRY_ATTEMPTS
        assert [s for s, _ in seen_progress].count("wait") == SECTION_RETRY_ATTEMPTS - 1

    def test_section_wave_then_success(self, sample_video, tmp_path, monkeypatch):
        from mediafetch.ladder import Refused

        self._meta(monkeypatch, 600)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            if len(calls) == 1:
                raise Refused([("mweb", "403 на CDN")], RuntimeError("HTTP Error 403"))
            return self._media(sample_video, tmp_path, kind="section", offset=10.0)

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        src = prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(10, 20)])
        assert src.kind == "section" and len(calls) == 2

    def test_short_video_section_failure_falls_back_to_full(self, sample_video, tmp_path, monkeypatch):
        from mediafetch.ladder import FetchError

        self._meta(monkeypatch, 30)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            if "start" in kw:
                raise FetchError("ERROR: ffmpeg exited with code 1")
            return self._media(sample_video, tmp_path)

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        src = prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(0, 10)])
        assert src.kind == "full" and len(calls) == 2
        assert "start" not in calls[-1]

    def test_bot_check_on_full_download_sets_cooldown(self, tmp_path, monkeypatch):
        from mediafetch.ladder import FetchError

        from video_clipper import source as source_module

        self._meta(monkeypatch, 30)

        def fake_fetch(url, **kw):
            raise FetchError("Sign in to confirm you're not a bot")

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        try:
            with pytest.raises(SourceError) as err:
                prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(0, 28)])
            assert "Не удалось скачать" in str(err.value)
            assert source_module.challenge_until() > time.time()
        finally:
            source_module.clear_challenge()

    def test_progress_reaches_caller_and_cancel_aborts(self, sample_video, tmp_path, monkeypatch):
        import threading

        self._meta(monkeypatch, 30)
        cancel = threading.Event()
        seen = []

        def fake_fetch(url, **kw):
            kw["progress"](0.5, "скачиваю 1.0 МБ")
            return self._media(sample_video, tmp_path)

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        src = prepare_source(
            "https://youtu.be/abc123", self._cfg(tmp_path), segments=[(0, 28)],
            progress=lambda stage, fraction, detail: seen.append((stage, fraction, detail)),
        )
        assert src.path.is_file()
        assert ("download", 0.5, "скачиваю 1.0 МБ") in seen

        cancel.set()

        def cancelling_fetch(url, **kw):
            kw["progress"](0.1, "…")

        monkeypatch.setattr("mediafetch.fetch.fetch", cancelling_fetch)
        with pytest.raises(RuntimeError, match="остановлено"):
            prepare_source(
                "https://youtu.be/other", self._cfg(tmp_path), segments=[(0, 28)],
                cancel_event=cancel,
            )

    def test_metadata_and_cache_use_mediafetch(self, tmp_path, monkeypatch):
        from video_clipper.source import cached_metadata, fetch_metadata

        seen = []

        def fake_metadata(url, cfg, ttl=0):
            seen.append((url, cfg.proxy, cfg.cookies_path))
            return {"title": "Проверка", "duration": 42.0}

        monkeypatch.setattr("mediafetch.fetch.metadata", fake_metadata)
        url = "https://youtu.be/metadata-only-1"
        cfg = self._cfg(tmp_path, proxy="socks5://127.0.0.1:10808")
        meta = fetch_metadata(url, cfg)
        assert meta["duration"] == 42.0
        assert cached_metadata(url)["title"] == "Проверка"
        assert seen and seen[0][1] == "socks5://127.0.0.1:10808"

    def test_two_far_ranges_are_merged(self, sample_video, tmp_path, monkeypatch):
        self._meta(monkeypatch, 600)
        calls = []

        def fake_fetch(url, **kw):
            calls.append((kw.get("start"), kw.get("end")))
            return self._media(sample_video, tmp_path, kind="section", offset=kw["start"],
                               vid=f"{int(kw['start'])}")

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        src = prepare_source("https://youtu.be/abc123", self._cfg(tmp_path),
                             segments=[(10, 20), (300, 310)])
        assert calls == [(10, 20), (300, 310)]
        assert src.path.is_file() and src.kind == "section" and src.offset == 10.0
        assert src.info.duration == pytest.approx(20.0, abs=0.5)

    def test_unknown_duration_refusal_does_not_start_a_blind_full_download(self, tmp_path, monkeypatch):
        from mediafetch.ladder import Refused

        monkeypatch.setattr("mediafetch.fetch.metadata", lambda url, cfg, ttl=0: {})
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            raise Refused([("mweb", "формат недоступен")], RuntimeError("Requested format is not available"))

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        with pytest.raises(SourceError) as err:
            prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(0, 30)])
        assert "длительность ролика неизвестна" in str(err.value)
        assert len(calls) == SECTION_RETRY_ATTEMPTS

    def test_range_past_the_end_never_starts_a_download(self, tmp_path, monkeypatch):
        self._meta(monkeypatch, 30)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            return self._media(tmp_path / "unused", tmp_path)

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        with pytest.raises(SourceError) as err:
            prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(0, 60)])
        assert "выходит за конец" in str(err.value)
        assert calls == [], "скачивание не должно начинаться"

    def test_short_section_is_an_error_not_a_clip(self, sample_video, tmp_path, monkeypatch):
        self._meta(monkeypatch, 600)
        monkeypatch.setattr(
            "mediafetch.fetch.fetch",
            lambda url, **kw: self._media(sample_video, tmp_path, kind="section", offset=10.0),
        )
        with pytest.raises(SourceError) as err:
            prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(10, 30)])
        assert "Участок скачался не полностью" in str(err.value)
        assert "10 с из 20" in str(err.value)

    def test_long_video_section_failure_does_not_start_full_download(self, tmp_path, monkeypatch):
        from mediafetch.ladder import FetchError

        self._meta(monkeypatch, 90 * 60)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            raise FetchError("ERROR: ffmpeg exited with code 1")

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        with pytest.raises(SourceError) as err:
            prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(10, 20)])
        assert "Не удалось взять только участки" in str(err.value)
        assert "90-минутного" in str(err.value)
        assert len(calls) == 1, "полной загрузки быть не должно"

    def test_keep_source_flag_controls_temporary(self, sample_video, tmp_path, monkeypatch):
        self._meta(monkeypatch, 30)
        monkeypatch.setattr(
            "mediafetch.fetch.fetch",
            lambda url, **kw: self._media(sample_video, tmp_path, vid="keep1"),
        )
        cfg = self._cfg(tmp_path)
        temp_src = prepare_source("https://youtu.be/keep1", cfg, segments=[(0, 28)], keep_source=False)
        assert temp_src.is_temporary is True
        from video_clipper import source as source_module
        source_module._DOWNLOADED.clear()
        kept = prepare_source("https://youtu.be/keep2", cfg, segments=[(0, 28)], keep_source=True)
        assert kept.is_temporary is False

    def test_two_parallel_requests_download_once(self, sample_video, tmp_path, monkeypatch):
        import threading
        import time as _time

        self._meta(monkeypatch, 30)
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            _time.sleep(0.25)
            return self._media(sample_video, tmp_path, vid="same1")

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        cfg = self._cfg(tmp_path)
        results, errors = [], []

        def run():
            try:
                results.append(prepare_source("https://youtu.be/same1", cfg,
                                              segments=[(0, 28)], keep_source=True))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors
        assert len(calls) == 1, "вторая заявка должна дождаться первой загрузки"
        assert results[0].path == results[1].path

    def test_download_failure_is_reported(self, tmp_path, monkeypatch):
        from mediafetch.ladder import FetchError

        self._meta(monkeypatch, 30)

        def fake_fetch(url, **kw):
            raise FetchError("network unreachable")

        monkeypatch.setattr("mediafetch.fetch.fetch", fake_fetch)
        with pytest.raises(SourceError) as err:
            prepare_source("https://youtu.be/abc123", self._cfg(tmp_path), segments=[(0, 28)])
        assert "Не удалось скачать" in str(err.value)
        assert "network unreachable" in str(err.value)


class TestFitAndValidate:
    """Проверка отрезков по скачанному источнику (живёт в pipeline, не в загрузке)."""

    def test_section_validation_names_the_shortfall(self, sample_video):
        src = Source(
            path=sample_video, title="x", is_temporary=True,
            info=MediaInfo(duration=167.389, has_video=True, has_audio=True),
            offset=0.0, kind="section",
        )
        with pytest.raises(ValueError) as err:
            validate_against_source([Segment(0.0, 447.0)], src)
        assert "короче запроса" in str(err.value), str(err.value)
        assert "длительность видео" not in str(err.value)

    def test_fit_clips_the_rounded_end_for_the_whole_video(self, sample_video):
        src = Source(
            path=sample_video, title="x", is_temporary=True,
            info=MediaInfo(duration=389.721, has_video=True, has_audio=True),
            offset=0.0, kind="full",
        )
        out = fit_segments_to_source([Segment(285.0, 390.0)], src)
        assert out[0].end == 389.721
        validate_against_source(out, src)

    def test_fit_uses_absolute_duration_for_a_section(self, sample_video):
        src = Source(
            path=sample_video, title="x", is_temporary=True,
            info=MediaInfo(duration=105.0, has_video=True, has_audio=True),
            offset=285.0, kind="section",
        )
        out = fit_segments_to_source([Segment(285.0, 390.0)], src)
        assert out[0].end == 390.0
        with pytest.raises(ValueError, match="короче запроса"):
            validate_against_source([Segment(0.0, 106.0)], src)
