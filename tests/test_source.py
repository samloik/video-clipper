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
    SECTION_CLIENTS,
    SECTION_RETRY_ATTEMPTS,
    SectionRefused,
    YT_CLIENTS,
    resolve_open_ends_after_download,
    resolve_open_ends_for_source,
    ChallengeCooldown,
    Source,
    SourceError,
    _extract_with_clients,
    explain_error,
    fit_segments_to_source,
    is_url,
    prepare_source,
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
    def test_second_attempt_is_refused_without_touching_the_network(self, tmp_path):
        from video_clipper import source as source_module

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        until = source_module.note_challenge(600)
        calls = []

        def downloader(url, opts):
            calls.append(1)
            return {}

        with pytest.raises(ChallengeCooldown) as excinfo:
            prepare_source("https://youtu.be/x", cfg, segments=[(0, 10)], downloader=downloader)
        assert calls == [], "во время паузы запросов к сайту быть не должно"
        assert excinfo.value.until == until
        assert "Следующая попытка" in str(excinfo.value)
        source_module.clear_challenge()

    def test_cooldown_expires(self, tmp_path):
        from video_clipper import source as source_module

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        source_module.note_challenge(0.01)
        time.sleep(0.05)
        assert source_module.challenge_until() < time.time()
        source_module.clear_challenge()


class TestClientFallback:
    def test_visionos_is_tried_first(self):
        """Замер 12.12.2026: visionos отвечает за 5 с, 48 форматов и отдаёт байты с CDN."""
        calls = []

        def extractor(url, opts):
            client = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
            calls.append(client)
            return {"title": "ок", "duration": 10}

        info, used = _extract_with_clients(
            "https://www.youtube.com/watch?v=x", {"quiet": True}, extractor
        )
        assert info["title"] == "ок"
        assert calls == [["visionos"]], calls
        assert used["extractor_args"]["youtube"]["player_client"] == ["visionos"]

    def test_challenge_moves_to_the_next_client(self):
        calls = []

        def extractor(url, opts):
            client = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
            calls.append(client)
            if client in (["visionos"], ["web_embedded"]):
                raise RuntimeError("The page needs to be reloaded.")
            return {"title": "ок"}

        info, used = _extract_with_clients("https://youtu.be/x", {}, extractor)
        assert info["title"] == "ок"
        assert calls == [["visionos"], ["web_embedded"], ["tv_samsung"]], "следующий клиент по порядку"

    def test_missing_format_falls_back_to_the_best_available(self):
        """mweb отдаёт только 360p: «до 720p» у него нет — берём что есть."""
        calls = []

        def extractor(url, opts):
            client = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
            calls.append((client, opts.get("format")))
            if opts.get("format"):
                raise RuntimeError("ERROR: [youtube] X: Requested format is not available")
            return {"duration": 10, "title": "360p"}

        info, used = _extract_with_clients(
            "https://youtu.be/x", {"format": "bv*[height<=720]+ba/b"}, extractor
        )
        assert info["title"] == "360p"
        assert calls[0] == (["visionos"], "bv*[height<=720]+ba/b")
        assert calls[1] == (["visionos"], None), "второй заход — тот же клиент без формата"

    def test_cookies_are_not_tried_after_format_errors(self):
        """Без бот-чека cookies не помогут: это ещё один круг запросов."""
        calls: list[dict] = []

        def extractor(url, opts):
            calls.append(opts)
            raise RuntimeError("ERROR: [youtube] X: Requested format is not available")

        with pytest.raises(RuntimeError):
            _extract_with_clients(
                "https://youtu.be/x", {"cookiefile": "/tmp/cookies.txt"}, extractor
            )
        assert calls, "анонимная лестница должна была пройти"
        assert all("cookiefile" not in opts for opts in calls), "cookies без бот-чека — лишние полминуты"

    def test_client_that_yt_dlp_dropped_is_not_tried(self, monkeypatch):
        """Имя, которого нет в текущем yt-dlp, не тратит попытку и не попадает в лог."""
        from video_clipper import source as source_module

        monkeypatch.setattr(source_module, "YT_CLIENTS", ("definitely_not_a_client", "visionos"))
        calls = []

        def extractor(url, opts):
            calls.append((opts.get("extractor_args") or {}).get("youtube", {}).get("player_client"))
            return {"title": "ок"}

        source_module._extract_with_clients("https://youtu.be/x", {}, extractor)
        assert calls == [["visionos"]], calls

    def test_other_errors_are_not_retried(self):
        calls = []

        def extractor(url, opts):
            calls.append(1)
            raise RuntimeError("HTTP Error 404: Not Found")

        with pytest.raises(RuntimeError):
            _extract_with_clients("https://www.youtube.com/watch?v=x", {}, extractor)
        assert len(calls) == 1

    def test_non_youtube_is_never_retried(self):
        calls = []

        def extractor(url, opts):
            calls.append(1)
            raise RuntimeError("Sign in to confirm you're not a bot")

        with pytest.raises(RuntimeError):
            _extract_with_clients("https://vimeo.com/1", {}, extractor)
        assert len(calls) == 1

    def test_anonymous_is_tried_before_the_cookie_file(self):
        """Cookies — запасной вариант: с ними YouTube отвечал бот-чеком на всех клиентах."""
        seen = []

        def extractor(url, opts):
            seen.append(dict(opts))
            return {"title": "анонимно", "duration": 10}

        opts = {"quiet": True, "cookiefile": "/tmp/c.txt"}
        info, used = _extract_with_clients("https://youtu.be/x", opts, extractor)
        assert info["title"] == "анонимно"
        assert "cookiefile" not in seen[0], "первый заход должен быть без cookies"
        assert "cookiefile" not in used

    def test_cookies_after_anonymous_ladder_fails(self):
        seen = []

        def extractor(url, opts):
            client = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
            seen.append((client, opts.get("cookiefile")))
            if "cookiefile" not in opts:
                raise RuntimeError("Sign in to confirm you're not a bot")
            return {"title": "с cookies", "duration": 10}

        info, _ = _extract_with_clients(
            "https://youtu.be/x", {"quiet": True, "cookiefile": "/tmp/c.txt"}, extractor
        )
        assert info["title"] == "с cookies"
        anonymous = [c for c, cookie in seen if cookie is None]
        assert anonymous == [[client] for client in YT_CLIENTS], "сначала все клиенты анонимно"
        assert seen[-1] == ([YT_CLIENTS[0]], "/tmp/c.txt"), "и только потом с cookies"

    def test_base_opts_pull_a_fresh_js_solver(self):
        """Без JS-решателя web/mweb остаются без форматов («формат недоступен»)."""
        from video_clipper.source import _base_opts

        assert _base_opts(_clean_config())["remote_components"] == ["ejs:github"]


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


class TestWindowTitle:
    """Имя клипа — название ролика, а не имя временного участка."""

    def _run(self, tmp_path, monkeypatch, meta_title, site_title):
        import video_clipper.source as source_module

        window = tmp_path / "segment.mp4"
        window.write_bytes(b"x")

        def fake_window(url, cfg, start, end, out_dir):
            return window, 10.0, {"title": meta_title, "duration": 100.0}

        monkeypatch.setattr(source_module, "download_window", fake_window)
        monkeypatch.setattr(
            source_module, "fetch_metadata",
            lambda url, cfg: {"title": site_title, "duration": 1000.0},
        )
        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache", use_sections=True)

        def downloader(url, opts):
            if opts.get("skip_download"):
                return {"duration": 1000.0}
            raise AssertionError("yt-dlp не должен качать")

        return prepare_source("https://youtu.be/89tlUjUJS3Q", cfg, segments=[(38, 90)],
                              downloader=downloader)

    def test_title_comes_from_the_stream(self, tmp_path, monkeypatch):
        src = self._run(tmp_path, monkeypatch, "Название из потока", "Из сайта")
        assert src.title == "Название из потока"

    def test_falls_back_to_site_metadata(self, tmp_path, monkeypatch):
        src = self._run(tmp_path, monkeypatch, "", "Название с сайта")
        assert src.title == "Название с сайта"

    def test_window_stem_is_never_a_title(self, tmp_path, monkeypatch):
        src = self._run(tmp_path, monkeypatch, "window-38-90-7844", "")
        assert src.title == "89tlUjUJS3Q", "вместо имени временного файла — id ролика"


class TestWindowDownload:
    """Участок берём прямо из потока (ffmpeg + Range), а не через yt-dlp-секции."""

    def test_compact_segments_make_one_window(self):
        from video_clipper.source import _window_is_compact

        assert _window_is_compact([(10.0, 20.0)])
        assert _window_is_compact([(10.0, 20.0), (20.0, 30.0)])
        assert _window_is_compact([(10.0, 20.0), (23.0, 30.0)]), "небольшой зазор — одно окно"
        assert not _window_is_compact([(10.0, 20.0), (500.0, 510.0)]), "далёкие отрезки"
        assert not _window_is_compact([])

    def test_compact_window_is_downloaded_without_yt_dlp(self, sample_video, tmp_path, monkeypatch):
        import video_clipper.source as source_module

        calls = []

        def fake_window(url, cfg, start, end, out_dir):
            calls.append((start, end))
            return sample_video, 4.0, {"title": "Из потока"}

        monkeypatch.setattr(source_module, "download_window", fake_window)
        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache", use_sections=True)

        def no_download(url, opts):
            if opts.get("skip_download"):
                return {"duration": 600}
            raise AssertionError("yt-dlp не должен качать участок")

        src = prepare_source("https://youtu.be/w", cfg, segments=[(10, 20)], downloader=no_download)
        assert calls == [(10, 20)]
        assert src.path == sample_video
        assert src.offset == 4.0, "смещение берём из файла, а не из запроса"
        assert src.kind == "section"

    def test_failed_window_falls_back_to_yt_dlp(self, sample_video, tmp_path, monkeypatch):
        import video_clipper.source as source_module

        def boom(*args, **kwargs):
            raise RuntimeError("ffmpeg упал")

        monkeypatch.setattr(source_module, "download_window", boom)
        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache", use_sections=True)
        seen = []

        def downloader(url, opts):
            seen.append(opts)
            if opts.get("skip_download"):
                return {"duration": 600}
            return {"requested_downloads": [{"filepath": str(sample_video)}]}

        src = prepare_source("https://youtu.be/w", cfg, segments=[(10, 20)], downloader=downloader)
        assert src.path == sample_video
        assert any("download_ranges" in o for o in seen), "должен сработать обычный путь"


class TestDownload:
    def _cfg_with_cookies(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cookies = tmp_path / "cookies.txt"
        cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        cfg_file.write_text(
            f'{{"proxy": "socks5://127.0.0.1:10808", "cookies": "{cookies}", '
            f'"cache_dir": "{tmp_path / "cache"}", "default_resolution": 480}}',
            encoding="utf-8",
        )
        return load_config(cfg_file).with_overrides(use_sections=True), cookies

    def test_uses_config_proxy_and_anonymous_first(self, tmp_path, sample_video):
        cfg, cookies = self._cfg_with_cookies(tmp_path)
        seen: list[dict] = []

        def fake_downloader(url, opts):
            seen.append(opts)
            if opts.get("skip_download"):
                return {"duration": 600, "title": "Sample"}
            return {
                "title": "Sample",
                "requested_downloads": [{"filepath": str(sample_video)}],
            }

        src = prepare_source("https://youtu.be/xyz", cfg, segments=[(10, 20)], downloader=fake_downloader)
        assert src.path == sample_video
        assert src.is_temporary is True
        download_opts = seen[-1]
        # ffmpeg cannot use SOCKS5, so downloads go through the local HTTP bridge
        # that tunnels to it; the SOCKS address itself is no longer passed on.
        assert download_opts["proxy"].startswith("http://127.0.0.1:")
        # Cookies — запасной вариант: первым идёт анонимный запрос.
        assert "cookiefile" not in download_opts
        assert any(o.get("cookiefile") == str(cookies) for o in seen) is False, (
            "пока анонимный заход отвечает, файл cookies не нужен"
        )
        assert "480" in download_opts["format"]
        # 10 s out of 600 s coverage → only sections are fetched
        assert "download_ranges" in download_opts

    def test_section_download_asks_for_a_small_progressive_stream(self, tmp_path, sample_video, monkeypatch):
        """Участок не должен тянуть 1080p: 18 минут на 447 с вместо секунд (замер 12.12.2026)."""
        import video_clipper.source as source_module

        def boom(*args, **kwargs):
            raise RuntimeError("окно не в этом тесте")

        monkeypatch.setattr(source_module, "download_window", boom)
        cfg, _ = self._cfg_with_cookies(tmp_path)
        seen: list[dict] = []

        def fake_downloader(url, opts):
            seen.append(opts)
            if opts.get("skip_download"):
                return {"duration": 600, "title": "Sample"}
            return {"title": "Sample", "requested_downloads": [{"filepath": str(sample_video)}]}

        prepare_source("https://youtu.be/xyz", cfg, segments=[(10, 20)], downloader=fake_downloader)
        section = [o for o in seen if o.get("download_ranges")][0]
        assert section["format"].startswith("b[height<=360]"), section["format"]
        assert "merge_output_format" not in section
        # У visionos нет прогрессивного потока: на участке он приводит к «любому» 1080p.
        clients = [
            ((o.get("extractor_args") or {}).get("youtube") or {}).get("player_client")
            for o in seen if o.get("download_ranges")
        ]
        assert clients and all(c and c[0] in ("android_vr", "mweb", "web_embedded")
                               for c in clients), clients

    def test_cookies_are_tried_when_anonymous_is_challenged(self, tmp_path, sample_video):
        cfg, cookies = self._cfg_with_cookies(tmp_path)
        seen: list[dict] = []

        def fake_downloader(url, opts):
            seen.append(opts)
            if "cookiefile" not in opts:
                raise RuntimeError("ERROR: [youtube] xyz: Sign in to confirm you're not a bot")
            if opts.get("skip_download"):
                return {"duration": 600, "title": "Sample"}
            return {"title": "Sample", "requested_downloads": [{"filepath": str(sample_video)}]}

        src = prepare_source("https://youtu.be/xyz", cfg, segments=[(10, 20)], downloader=fake_downloader)
        assert src.path == sample_video
        assert any(o.get("cookiefile") == str(cookies) for o in seen), (
            "после бот-чека запрос должен повториться с cookies"
        )

    def test_sections_used_for_small_coverage(self, sample_video, tmp_path):
        """A 10 s piece of a 600 s video is fetched as a section, not whole."""
        seen: list[dict] = []

        def fake_downloader(url, opts):
            seen.append(opts)
            if opts.get("skip_download"):
                return {"duration": 600}
            return {"requested_downloads": [{"filepath": str(sample_video)}]}

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        prepare_source("https://youtu.be/x", cfg, segments=[(10, 20)], downloader=fake_downloader)
        assert "download_ranges" in seen[-1]

    def test_full_download_when_coverage_is_large(self, sample_video, tmp_path):
        def fake_downloader(url, opts):
            if opts.get("skip_download"):
                return {"duration": 30}
            return {"requested_downloads": [{"filepath": str(sample_video)}]}

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        src = prepare_source("https://youtu.be/x", cfg, segments=[(0, 28)], downloader=fake_downloader)
        assert src.path == sample_video

    def test_unknown_duration_does_not_start_a_full_download(self, sample_video, tmp_path):
        """Метаданные молчат → длительность неизвестна. Полную загрузку «наугад» не начинаем."""
        attempts = []

        def downloader(url, opts):
            attempts.append(dict(opts))
            if opts.get("skip_download"):
                raise RuntimeError("ERROR: [youtube] X: Sign in to confirm you're not a bot")
            if opts.get("download_ranges"):
                raise RuntimeError("ERROR: ffmpeg exited with code 1")
            return {"requested_downloads": [{"filepath": str(sample_video)}]}

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache", use_sections=True)
        with pytest.raises(SourceError) as err:
            prepare_source("https://youtu.be/unknown", cfg, segments=[(0, 30)],
                           downloader=downloader)
        assert "длительность ролика неизвестна" in str(err.value)
        assert not any(not o.get("skip_download") and not o.get("download_ranges")
                       for o in attempts), "полной загрузки быть не должно"

    def test_two_parallel_requests_download_once(self, sample_video, tmp_path):
        """Два «Нарезать» подряд не должны качать один ролик дважды."""
        import threading
        import time as _time

        calls = []

        def downloader(url, opts):
            calls.append(dict(opts))
            if opts.get("skip_download"):
                return {"duration": 30}
            _time.sleep(0.25)
            return {"requested_downloads": [{"filepath": str(sample_video)}]}

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        results, errors = [], []

        def run():
            try:
                results.append(prepare_source("https://youtu.be/same", cfg,
                                              segments=[(0, 28)], keep_source=True,
                                              downloader=downloader))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors
        assert len(results) == 2
        downloads = [o for o in calls if not o.get("skip_download")]
        assert len(downloads) == 1, "вторая заявка должна дождаться первой загрузки"

    def test_section_auth_error_does_not_fall_back_to_full_download(self, sample_video, tmp_path, monkeypatch):
        """A bot-check on the section must not start a multi-hundred-MB download."""
        import video_clipper.source as source_module

        def boom(*args, **kwargs):
            raise RuntimeError("сеть в юнит-тесте не нужна")

        monkeypatch.setattr(source_module, "download_window", boom)
        attempts = []

        def downloader(url, opts):
            attempts.append(opts)
            if opts.get("skip_download"):
                return {"duration": 152 * 60}
            raise RuntimeError("Sign in to confirm you're not a bot")

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        with pytest.raises(SourceError, match="Полную загрузку не начинаю"):
            prepare_source("https://youtu.be/x", cfg, segments=[(0, 20)], downloader=downloader)
        downloads = [opts for opts in attempts if not opts.get("skip_download")]
        assert downloads, "секционная попытка должна была состояться"
        assert all("download_ranges" in opts for opts in downloads), "полной загрузки быть не должно"
        # на клиента два захода (с форматом и без), плюс один заход по умолчанию;
        # участок перебирает SECTION_CLIENTS, у них есть прогрессивный поток
        assert len(downloads) == len(SECTION_CLIENTS) * 2 + 1, "каждый клиент пробуется по разу"

    def test_section_refusal_is_retried(self, tmp_path, sample_video, monkeypatch):
        """Волновой отказ выдачи: повторные раунды через паузу, а не отказ сразу."""
        import video_clipper.source as source_module

        def no_window(*args, **kwargs):
            raise RuntimeError("окно не в этом тесте")

        monkeypatch.setattr(source_module, "download_window", no_window)
        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache", use_sections=True)
        calls = {"n": 0, "ranges": 0}
        limit = 2 * len(SECTION_CLIENTS)

        def downloader(url, opts):
            if opts.get("skip_download"):
                return {"duration": 600}
            calls["n"] += 1
            if opts.get("download_ranges"):
                calls["ranges"] += 1
            if calls["ranges"] < limit * (1 + SECTION_RETRY_ATTEMPTS):
                raise RuntimeError("ERROR: [youtube] X: Requested format is not available")
            return {"requested_downloads": [{"filepath": str(sample_video)}]}

        src = prepare_source("https://youtu.be/x", cfg, segments=[(0, 10)], downloader=downloader)
        assert calls["ranges"] == limit * (1 + SECTION_RETRY_ATTEMPTS), "все повторы израсходованы"
        assert src.path == sample_video

    def test_section_refusal_after_retries_names_reason(self, tmp_path, monkeypatch):
        """Все раунды отказали: ошибка называет причину, а не падает на `again`."""
        import video_clipper.source as source_module

        def no_window(*args, **kwargs):
            raise RuntimeError("окно не в этом тесте")

        monkeypatch.setattr(source_module, "download_window", no_window)
        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache", use_sections=True)
        calls = {"ranges": 0}

        def downloader(url, opts):
            if opts.get("skip_download"):
                return {"duration": 600}
            if opts.get("download_ranges"):
                calls["ranges"] += 1
            raise RuntimeError("ERROR: [youtube] X: Requested format is not available")

        with pytest.raises(SourceError, match="YouTube временно не отдал участок"):
            prepare_source("https://youtu.be/x", cfg, segments=[(0, 10)], downloader=downloader)
        assert calls["ranges"] == 2 * len(SECTION_CLIENTS) * (1 + SECTION_RETRY_ATTEMPTS)

    def test_ffmpeg_403_moves_to_the_next_client(self):
        """403 на CDN — отказ выдачи, а не повод оборвать перебор клиентов."""
        def extractor(url, opts):
            client = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
            if client == ["android_vr"]:
                raise RuntimeError("ERROR: ffmpeg exited with code 1")
            raise RuntimeError("ERROR: [youtube] X: Requested format is not available")

        with pytest.raises(SectionRefused) as err:
            _extract_with_clients("https://youtu.be/x", {}, extractor)
        text = str(err.value)
        assert "android_vr — CDN не отдал файл" in text, text
        assert "mweb — формат недоступен" in text, text

    def test_refusal_reasons_name_the_clients(self):
        """Причина должна называть клиентов, а не заканчиваться «ffmpeg exited with code 1»."""
        def extractor(url, opts):
            raise RuntimeError("ERROR: [youtube] X: Requested format is not available")

        with pytest.raises(SectionRefused) as err:
            _extract_with_clients("https://youtu.be/x", {}, extractor)
        text = str(err.value)
        assert "mweb" in text and "формат недоступен" in text, text
        assert "ffmpeg" not in text

    def test_short_section_is_an_error_not_a_clip(self, tmp_path, sample_video, monkeypatch):
        """Обрыв на CDN: 167 с из 447 — это ошибка, а не готовый клип."""
        import shutil

        import video_clipper.source as source_module

        def no_window(*args, **kwargs):
            raise RuntimeError("окно не в этом тесте")

        monkeypatch.setattr(source_module, "download_window", no_window)
        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache", use_sections=True)
        short = tmp_path / "short.mp4"
        shutil.copy(sample_video, short)  # 10 с при запросе 25 с

        def downloader(url, opts):
            if opts.get("skip_download"):
                return {"duration": 600}
            return {"requested_downloads": [{"filepath": str(short)}]}

        with pytest.raises(SourceError, match="не полностью") as err:
            prepare_source("https://youtu.be/x", cfg, segments=[(0, 25)], downloader=downloader)
        assert "10" in str(err.value) and "25" in str(err.value), str(err.value)
        assert not short.exists(), "обрезанный файл не должен оставаться в кэше"

    def test_section_validation_names_the_shortfall(self, sample_video):
        """Сообщение про длительность видео не должно называть ею длину фрагмента."""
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
        """6:30 на ролике 6:29.721 — конец поджимается, отрезок проходит проверку."""
        src = Source(
            path=sample_video, title="x", is_temporary=True,
            info=MediaInfo(duration=389.721, has_video=True, has_audio=True),
            offset=0.0, kind="full",
        )
        out = fit_segments_to_source([Segment(285.0, 390.0)], src)
        assert out[0].end == 389.721
        validate_against_source(out, src)

    def test_fit_uses_absolute_duration_for_a_section(self, sample_video):
        """Участок со смещением: конец ролика — offset + длина куска."""
        src = Source(
            path=sample_video, title="x", is_temporary=True,
            info=MediaInfo(duration=105.0, has_video=True, has_audio=True),
            offset=285.0, kind="section",
        )
        out = fit_segments_to_source([Segment(285.0, 390.0)], src)
        assert out[0].end == 390.0  # секцию не трогаем, её проверит validate_against_source
        with pytest.raises(ValueError, match="короче запроса"):
            validate_against_source([Segment(0.0, 106.0)], src)

    def test_download_reports_progress(self, sample_video, tmp_path):
        events: list[tuple[str, float | None, str]] = []

        def downloader(url, opts):
            if opts.get("skip_download"):
                return {"duration": 60.0, "title": "ролик"}
            for hook in opts.get("progress_hooks", []):
                hook({"status": "downloading", "downloaded_bytes": 5_000_000,
                      "total_bytes": 10_000_000})
                hook({"status": "finished"})
            return {"requested_downloads": [{"filepath": str(sample_video)}]}

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        prepare_source(
            "https://youtu.be/x",
            cfg,
            segments=[(0, 10)],
            downloader=downloader,
            progress=lambda stage, fraction, detail: events.append((stage, fraction, detail)),
        )
        assert events[0][0] == "download"
        assert events[0][1] == 0.5
        assert "МБ" in events[0][2]
        assert events[-1][1] == 1.0

    def test_range_past_the_end_never_starts_a_download(self, tmp_path):
        calls = []

        def downloader(url, opts):
            calls.append(bool(opts.get("skip_download")))
            if opts.get("skip_download"):
                return {"duration": 10.0, "title": "короткий"}
            raise AssertionError("скачивание не должно было начаться")

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        with pytest.raises(SourceError, match="выходит за конец ролика"):
            prepare_source("https://youtu.be/x", cfg, segments=[(0, 20)], downloader=downloader)
        assert calls == [True], "был только запрос метаданных"

    def test_download_failure_is_reported(self):
        def broken(url, opts):
            raise RuntimeError("boom")

        with pytest.raises(SourceError, match="Не удалось скачать"):
            prepare_source("https://youtu.be/x", _clean_config(), downloader=broken)

    def test_missing_filepath_is_reported(self):
        def no_path(url, opts):
            if opts.get("skip_download"):
                return {}
            return {"title": "x"}

        with pytest.raises(SourceError, match="путь к файлу"):
            prepare_source("https://youtu.be/x", _clean_config(), downloader=no_path)

    def test_keep_source_flag(self, sample_video, tmp_path):
        def fake_downloader(url, opts):
            if opts.get("skip_download"):
                return {"duration": 10}
            return {"requested_downloads": [{"filepath": str(sample_video)}]}

        cfg = _clean_config().with_overrides(cache_dir=tmp_path / "cache")
        src = prepare_source("https://youtu.be/x", cfg, keep_source=True, downloader=fake_downloader)
        assert src.is_temporary is False
        src.cleanup()  # must not delete anything
        assert sample_video.exists()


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
        from video_clipper.probe import MediaInfo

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
