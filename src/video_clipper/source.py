"""Source preparation: a local file or a download through yt-dlp."""

from __future__ import annotations

import logging
import math
import os
import re
import subprocess
import threading
import time
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import Config
from .probe import MediaInfo, probe_media
from .segments import Segment
from .timecode import floor_ms, format_timecode
from .storage import find_cached_source, video_id_from_url

log = logging.getLogger("video_clipper")

URL_PREFIXES = ("http://", "https://")


class SourceError(RuntimeError):
    """Raised when the source cannot be used (missing file, failed download)."""


class SectionRefused(SourceError):
    """No client could deliver the requested section; reasons are in the text."""

    def __init__(self, reasons: list[tuple[str, str]], last: BaseException | None = None):
        self.reasons = reasons
        self.last = last
        grouped: dict[str, list[str]] = {}
        for client, reason in reasons:
            bucket = grouped.setdefault(client or "клиент по умолчанию", [])
            if reason not in bucket:
                bucket.append(reason)
        summary = "; ".join(
            f"{client} — {', '.join(items)}" for client, items in grouped.items()
        )
        super().__init__(summary or "клиент не отдал участок")


class ChallengeCooldown(SourceError):
    """The site is blocking this IP right now; the request was not even attempted."""

    def __init__(self, until: float):
        self.until = until
        when = time.strftime("%H:%M", time.localtime(until))
        super().__init__(
            f"YouTube требует подтверждение для этого IP, скачивание не начинал. "
            f"Следующая попытка — после {when}."
        )


@dataclass
class Source:
    path: Path
    title: str
    is_temporary: bool
    info: MediaInfo
    url: str | None = None
    # Section downloads start at 0, so segment times must be shifted by this.
    offset: float = 0.0
    kind: str = "full"

    @property
    def absolute_duration(self) -> float:
        """Length of the whole video, even when only a section was downloaded.

        ``info.duration`` of a section download is the *section* length; «до конца»
        must resolve to the end of the original video, not of the fragment.
        """
        return floor_ms(self.offset + self.info.duration)

    def cleanup(self) -> None:
        """Remove the downloaded file and an empty cache directory."""
        if not self.is_temporary:
            return
        try:
            self.path.unlink(missing_ok=True)
            parent = self.path.parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:  # pragma: no cover - best effort
            log.warning("Не удалось удалить временный файл %s", self.path)


def is_url(value: str) -> bool:
    return value.strip().lower().startswith(URL_PREFIXES)


def _coverage(segments: Iterable[tuple[float, float]], duration: float) -> float:
    """Fraction of the video covered by the requested segments."""
    if duration <= 0:
        return 1.0
    total = sum(max(0.0, end - start) for start, end in segments)
    return min(1.0, total / duration)


# Metadata is fetched twice per request in the worst case — once to validate the
# timecodes before downloading, once inside the download. A short cache makes the
# second one free.
_META_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
META_TTL = 300.0


def _base_opts(
    cfg: Config,
    height: int | None = None,
    cancel_event: Any = None,
    progress: Callable[[str, float | None, str], None] | None = None,
) -> dict[str, Any]:
    height = height or cfg.default_resolution
    opts: dict[str, Any] = {
        "format": f"bv*[height<={height}]+ba/b[height<={height}]/b",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "merge_output_format": "mp4",
        "restrictfilenames": False,
        "noplaylist": True,
        "retries": 3,
        "socket_timeout": 30,
        # n/sig-задачу YouTube решает JS-решатель yt-dlp; встроенный устаревает
        # вместе с плеером и падает («addOnDisposeCallback is not a function»),
        # после чего web/mweb молча остаются без форматов. Свежий решатель
        # тянется с GitHub один раз и кэшируется рядом с yt-dlp.
        "remote_components": ["ejs:github"],
    }
    if cfg.proxy:
        opts["proxy"] = cfg.proxy
    if cfg.cookies:
        cookies = Path(cfg.cookies).expanduser()
        if cookies.is_file():
            opts["cookiefile"] = str(cookies)
    hooks = []
    if cancel_event is not None:
        # yt-dlp calls the hook while downloading: raising aborts the transfer.
        def _cancel_hook(_progress: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise RuntimeError("остановлено пользователем")

        hooks.append(_cancel_hook)
    if progress is not None:
        def _progress_hook(status: dict[str, Any]) -> None:
            state = status.get("status")
            if state == "downloading":
                done = float(status.get("downloaded_bytes") or 0)
                total = float(status.get("total_bytes") or status.get("total_bytes_estimate") or 0)
                fraction = done / total if total else None
                detail = f"{done / 1048576:.1f} МБ"
                if total:
                    detail += f" из {total / 1048576:.1f} МБ"
                progress("download", fraction, detail)
            elif state == "finished":
                progress("download", 1.0, "")

        hooks.append(_progress_hook)
    if hooks:
        opts["progress_hooks"] = hooks
    return opts


def fetch_metadata(
    source: str,
    cfg: Config,
    downloader: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ttl: float = META_TTL,
) -> dict[str, Any]:
    """Title and duration without downloading media. Returns {} on failure.

    Used to check the timecodes before a download starts: on a two-hour video a
    wrong end time used to cost minutes of transfer before the error surfaced.
    """
    if not is_url(source):
        return {}
    if time.time() < challenge_until():
        return {}
    cached = _META_CACHE.get(source)
    if cached and time.time() - cached[0] < ttl:
        return cached[1]
    try:
        if downloader is None:
            meta = _metadata_mf(source, cfg, ttl)
        else:
            extract = downloader
            opts = {**_base_opts(cfg), "skip_download": True}
            if _is_youtube(source):
                # метаданные тоже зависят от клиента: default/web получают
                # «page needs to be reloaded», mweb отдаёт длительность
                meta, _ = _extract_with_clients(source, opts, extract)
            else:
                meta = extract(source, opts) or {}
    except Exception as exc:  # metadata is best-effort, never fatal here
        log.info("Метаданные недоступны (%s): %s", source, exc)
        return {}
    if meta.get("duration"):
        _META_CACHE[source] = (time.time(), meta)
    return meta


# Прямое скачивание участка: yt-dlp с --download-sections тянет его через ffmpeg
# с накладными расходами, а на медленном прокси это минуты. ffmpeg по прямой
# ссылке CDN берёт только нужные байты (HTTP Range) — на живом ролике 30 с
# скачались за 5 с вместо 170.
WINDOW_PAD = 6.0        # запас перед началом: первый кадр должен быть ключевым
WINDOW_TAIL = 2.0
MAX_WINDOW_SECONDS = 30 * 60
SECTION_TIMEOUT = 600.0  # потолок на один участок: 10 минут канала с запасом


def _window_is_compact(segments: list[tuple[float, float]]) -> bool:
    """Отрезки идут подряд — можно взять одно окно вместо нескольких загрузок."""
    if not segments:
        return False
    start = min(s for s, _ in segments)
    end = max(e for _, e in segments)
    if end - start > MAX_WINDOW_SECONDS:
        return False
    covered = sum(max(0.0, e - s) for s, e in segments)
    return end - start <= covered + 5.0


def _file_duration(path: Path, ffprobe_path: str | None = None) -> float | None:
    cmd = [ffprobe_path or "ffprobe", "-v", "error", "-show_entries", "format=duration",
           "-of", "csv=p=0", str(path)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return float(out.stdout.strip().split(",")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _first_time(path: Path, ffprobe_path: str | None = None) -> float | None:
    """С какого момента начинается файл: ffmpeg с -copyts сохраняет метки."""
    cmd = [
        ffprobe_path or "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=start_time", "-of", "csv=p=0", str(path),
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return float(out.stdout.strip().split(",")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def download_window(
    url: str, cfg: Config, start: float, end: float, out_dir: Path
) -> tuple[Path, float, dict[str, Any]]:
    """Скачать один участок прямо из потока: ffmpeg + Range, без yt-dlp-секций."""
    from .httpproxy import HttpBridge
    from .preview import stream_info

    stream_url, meta = stream_info(url, cfg)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"window-{int(start)}-{int(end)}-{os.getpid()}.mp4"
    begin = max(0.0, start - WINDOW_PAD)
    stop = end + WINDOW_TAIL
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-copyts"]
    if meta.get("user_agent"):
        cmd += ["-user_agent", meta["user_agent"]]
    cmd += ["-ss", f"{begin:.3f}", "-i", stream_url, "-to", f"{stop:.3f}",
            "-c", "copy", str(out)]

    bridge = None
    saved = {k: os.environ.get(k) for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")}
    try:
        if cfg.proxy:
            bridge = HttpBridge(cfg.proxy)
            bridge_url = bridge.start()
            for key in saved:
                os.environ[key] = bridge_url
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=SECTION_TIMEOUT)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if bridge is not None:
            bridge.stop()

    if result.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError((result.stderr or "ffmpeg не отдал файл").strip()[:200])
    offset = _first_time(out, cfg.ffprobe_path)
    if offset is None:
        offset = begin

    # Файл сохранён с -copyts: его метки начинаются с offset (ключевой кадр до
    # запрошенного начала). Пересобирать его не нужно — ffmpeg с -ss считает время
    # от start_time, поэтому сдвиг «начало − offset» попадает точно
    # (проверено сравнением кадров: SSIM 0.95).
    return out, float(offset), meta


def prepare_source(
    source: str,
    cfg: Config,
    segments: list[tuple[float, float]] | None = None,
    keep_source: bool = False,
    downloader: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    cancel_event: Any = None,
    progress: Callable[[str, float | None, str], None] | None = None,
) -> Source:
    """Return a usable local file for ``source``.

    Local paths are validated with ffprobe. URLs are downloaded with yt-dlp using
    the config's resolution, proxy and cookies file; when the requested fragments
    cover less than ``SECTION_COVERAGE`` of the video, only those sections are
    fetched (``--download-sections`` equivalent).
    """
    if not is_url(source):
        path = Path(source).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Файл не найден: {path}")
        return Source(path=path, title=path.stem, is_temporary=False,
                      info=probe_media(str(path), cfg.ffprobe_path))

    # Same link again inside the retention window: reuse the download instead of
    # fetching it twice (the bot session relies on this).
    cached = find_cached_source(cfg.cache_dir, source, cfg.retention_minutes)
    if cached is not None:
        return Source(
            path=cached,
            title=cached.stem,
            is_temporary=False,
            info=probe_media(str(cached), cfg.ffprobe_path),
            url=source,
        )

    # Три нажатия «Нарезать» подряд не должны запускать три загрузки одного ролика:
    # они душат друг друга на прокси, и каждая падает по таймауту.
    with _download_lock(source):
        cached = find_cached_source(cfg.cache_dir, source, cfg.retention_minutes)
        if cached is not None:
            return Source(
                path=cached,
                title=cached.stem,
                is_temporary=False,
                info=probe_media(str(cached), cfg.ffprobe_path),
                url=source,
            )
        done = _DOWNLOADED.get(source)
        if done is not None and done.is_file():
            return Source(
                path=done,
                title=done.stem,
                is_temporary=False,
                info=probe_media(str(done), cfg.ffprobe_path),
                url=source,
            )
        built = _download(
            source, cfg, segments or [], keep_source, downloader, cancel_event, progress
        )
        if not built.is_temporary:
            _DOWNLOADED[source] = built.path
        return built


SECTION_COVERAGE = 0.4
# Потолок высоты для секционной загрузки: участок нужен для клипа, а не для архива.
SECTION_MAX_HEIGHT = 360
# Насколько участок может быть короче запроса, прежде чем это обрыв загрузки.
SECTION_SHORTFALL = 1.5
# Участок режется из одного прогрессивного файла, поэтому клиенты с адаптивными
# форматами (visionos) тут бесполезны: у них нет itag 18, и запрос «b[height<=360]»
# падает, а «любой» тянет 1080p. Замер 12.12.2026: android_vr и mweb отдают только
# прогрессив 360p, web_embedded — полный набор, включая 360p.
# android_vr стоит последним: без GVS PO Token его CDN отвечает 403 «access denied»
# и ffmpeg падает с «exited with code 1» — проверено 12.12.2026 на живом ролике.
SECTION_CLIENTS = ("mweb", "web_embedded", "android_vr")

_DOWNLOAD_LOCKS: dict[str, threading.Lock] = {}
_DOWNLOAD_LOCKS_GUARD = threading.Lock()
# Что уже скачано в этом процессе: второй запрос того же ролика ждёт первый
# и забирает тот же файл, вместо второй загрузки через прокси.
_DOWNLOADED: dict[str, Path] = {}


def _download_lock(source: str) -> threading.Lock:
    """Замок на источник: одна загрузка за раз, остальные ждут её результата."""
    with _DOWNLOAD_LOCKS_GUARD:
        lock = _DOWNLOAD_LOCKS.get(source)
        if lock is None:
            lock = _DOWNLOAD_LOCKS[source] = threading.Lock()
        return lock


def cached_metadata(url: str) -> dict[str, Any]:
    """Уже известные метаданные без обращения к сети (пусто, если их нет)."""
    entry = _META_CACHE.get(url)
    if not entry:
        return {}
    stamp, meta = entry
    if time.time() - stamp > META_TTL:
        return {}
    return dict(meta)


def download_section(
    url: str,
    cfg: Config,
    start: float,
    end: float,
    out_dir: Path,
    progress: Callable[[str, float | None, str], None] | None = None,
) -> tuple[Path, float]:
    """Скачать один участок в отдельный каталог — для предпросмотра кадров.

    Отдельный каталог принципиален: файл участка не должен попасть в общий кэш,
    иначе следующая нарезка примет его за полное видео.
    """
    preview_cfg = cfg.with_overrides(cache_dir=out_dir)
    src = _download(
        url,
        preview_cfg,
        [(float(start), float(end))],
        keep_source=True,
        downloader=None,
        progress=progress,
    )
    return src.path, float(start)


def resolve_open_ends_after_download(
    segments: list[Segment], src: "Source"
) -> list[Segment]:
    """Fill ``START-*`` ends from the downloaded source.

    Uses the *absolute* duration: a section download only knows the length of the
    fragment, and resolving to it silently cut clips short.
    """
    from .segments import has_open_ends, resolve_open_ends

    if not has_open_ends(segments):
        return segments
    b = src.absolute_duration
    return resolve_open_ends(segments, b or src.info.duration)


def resolve_open_ends_for_source(
    segments: list[Segment], source: str, cfg: Config
) -> list[Segment]:
    """Turn ``20-*`` into ``20-<duration>`` using metadata (URL) or ffprobe (file)."""
    from .segments import has_open_ends, resolve_open_ends

    if not has_open_ends(segments):
        return segments
    if is_url(source):
        meta = fetch_metadata(source, cfg)
        duration = float(meta.get("duration") or 0)
    else:
        duration = probe_media(str(Path(source).expanduser()), cfg.ffprobe_path).duration
    return resolve_open_ends(segments, duration)


def fit_segments_to_source(segments: list[Segment], src: "Source") -> list[Segment]:
    """Вписать отрезки в ролик до проверки: округлённый до секунды конец — не ошибка.

    Для секционной загрузки не трогаем: её ``info.duration`` — длина куска, а не
    ролика, и тихое укорачивание спрятало бы недогрузку (её и должен назвать
    ``validate_against_source``).
    """
    from .segments import clamp_ends_to_duration

    if getattr(src, "kind", "full") == "section":
        return segments
    return clamp_ends_to_duration(segments, src.absolute_duration)


def validate_against_source(segments: list[Segment], src: "Source") -> None:
    """Проверить отрезки по скачанному источнику — с причиной, которая не врёт.

    Для секции ``src.info.duration`` — длина фрагмента, а не видео, и старое
    сообщение «выходит за длительность видео (00:02:47)» называло длиной ролика
    кусок, которого не хватило. Такую ошибку надо читать как обрыв загрузки.
    """
    from .segments import format_timecode, validate_segments

    try:
        validate_segments(segments, duration=src.info.duration or None)
    except ValueError as exc:
        if getattr(src, "kind", "") == "section":
            raise ValueError(
                f"Скачанный участок короче запроса ({format_timecode(src.info.duration)}) — "
                f"повтори запрос"
            ) from exc
        raise


def shift_segments(segments: list[Segment], offset: float) -> list[Segment]:
    """Map requested times onto a section file that starts at 0."""
    if not offset:
        return segments
    return [Segment(s.start - offset, s.end - offset, s.name) for s in segments]


def _build_download_ranges(segments: list[tuple[float, float]]):
    def ranges(info: dict[str, Any], ydl: Any) -> list[dict[str, float]]:  # noqa: ARG001
        return [{"start_time": s, "end_time": e} for s, e in segments]

    return ranges


def _download(
    url: str,
    cfg: Config,
    segments: list[tuple[float, float]],
    keep_source: bool,
    downloader: Callable[[str, dict[str, Any]], dict[str, Any]] | None,
    cancel_event: Any = None,
    progress: Callable[[str, float | None, str], None] | None = None,
) -> Source:
    """Скачать источник: по умолчанию через общий mediafetch.

    Подставной ``downloader`` (тесты, нестандартный yt-dlp) ведёт старым путём —
    лестница клиентов клиппера и секции yt-dlp.
    """
    if downloader is not None:
        return _download_legacy(url, cfg, segments, keep_source, downloader, cancel_event, progress)
    return _download_mediafetch(url, cfg, segments, keep_source, cancel_event, progress)


def _mediafetch_config(cfg: Config):
    """Настройки mediafetch из конфига клиппера: прокси и cookies проекта главнее."""
    from mediafetch.config import load_config as mf_load_config

    mf_cfg = mf_load_config()
    cookies = Path(cfg.cookies).expanduser() if cfg.cookies else None
    if cookies is not None and not cookies.is_file():
        log.warning("Файл cookies не найден, продолжаю без него: %s", cfg.cookies)
        cookies = None
    return replace(
        mf_cfg,
        proxy=cfg.proxy or "",
        cookies_path=str(cookies) if cookies is not None else None,
    )


def _metadata_mf(url: str, cfg: Config, ttl: float = META_TTL) -> dict[str, Any]:
    """Метаданные через mediafetch; кладём в общий кэш клиппера (_META_CACHE)."""
    from mediafetch import fetch as mf_fetch

    meta = mf_fetch.metadata(url, _mediafetch_config(cfg), ttl=ttl) or {}
    if meta.get("duration"):
        _META_CACHE[url] = (time.time(), meta)
    return meta


def _safe_stem(text: str, limit: int) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", text or "").strip()[:limit] or "video"


def _place_full(media: Any, cache_dir: Path) -> Path:
    """Полный файл — в корень кэша под именем «название-id.ext».

    По этому имени его находит find_cached_source (повторная нарезка в сессии
    не качает ролик заново), поэтому mediafetch-каталог dl-* не остаётся.
    """
    title = _safe_stem(media.title or media.video_id or "video", 80)
    vid = _safe_stem(media.video_id or "video", 40)
    target = cache_dir / f"{title}-{vid}{media.path.suffix}"
    if media.path != target:
        if target.exists():
            target.unlink(missing_ok=True)
        shutil.move(str(media.path), target)
        try:
            media.path.parent.rmdir()
        except OSError:
            pass
    return target


def _mf_bot_check(exc: BaseException) -> bool:
    """Бот-чек в терминах mediafetch: и по тексту, и по причине отказа клиента."""
    from mediafetch.ladder import Refused, is_bot_check as mf_is_bot_check

    if mf_is_bot_check(exc):
        return True
    if isinstance(exc, Refused) and any(reason == "бот-чек" for _, reason in exc.reasons):
        return True
    return is_bot_check(str(exc))


def _map_fetch_error(
    url: str,
    cfg: Config,
    exc: Exception,
    *,
    sections: bool,
    duration: float,
) -> SourceError:
    """Отказ mediafetch → текст клиппера (те же формулировки, что и раньше)."""
    if sections:
        if _mf_bot_check(exc):
            return SourceError(
                f"Секционная загрузка отклонена сайтом. {explain_error(exc, cfg)}\n\n"
                f"Полную загрузку не начинаю — с этой блокировкой она тоже не пройдёт."
            )
        if duration <= 0:
            return SourceError(
                f"Не удалось взять только участки ({exc}), а длительность ролика "
                f"неизвестна.\n\nПолную загрузку наугад не начинаю: при таком "
                f"ограничении она тоже не пройдёт, а качать придётся десятки-сотни "
                f"мегабайт. Повтори запрос через 10–15 минут."
            )
        return SourceError(
            f"Не удалось взять только участки ({exc}).\n\n"
            f"Полную загрузку {duration / 60:.0f}-минутного ролика не начинаю: это "
            f"десятки-сотни мегабайт, а сбой участка обычно означает, что и она "
            f"не пройдёт. Повтори запрос через 10–15 минут."
        )
    return SourceError(f"Не удалось скачать {url}: {_with_cookie_hint(exc, cfg)}")


def _probe_section(path: Path, cfg: Config) -> tuple[MediaInfo, float]:
    """Паспорт участка и реальное начало файла (файл с -copyts хранит метки)."""
    probed = probe_media(str(path), cfg.ffprobe_path)
    start_time = _first_time(path, cfg.ffprobe_path) or 0.0
    if start_time > 0.5 and probed.duration:
        probed = replace(probed, duration=max(0.0, probed.duration - start_time))
    return probed, start_time


def _merge_sections(parts: list[Path], target: Path) -> Path:
    """Склеить участки в один файл (yt-dlp делал то же самое внутри download_ranges)."""
    listing = target.with_suffix(".concat.txt")
    listing.write_text(
        "".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8"
    )
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat",
        "-safe", "0", "-i", str(listing), "-c", "copy", str(target),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=SECTION_TIMEOUT)
    finally:
        listing.unlink(missing_ok=True)
    if result.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
        raise SourceError((result.stderr or "ffmpeg не склеил участки").strip()[:200])
    for part in parts:
        part.unlink(missing_ok=True)
        try:
            part.parent.rmdir()
        except OSError:
            pass
    return target


def _download_mediafetch(
    url: str,
    cfg: Config,
    segments: list[tuple[float, float]],
    keep_source: bool,
    cancel_event: Any = None,
    progress: Callable[[str, float | None, str], None] | None = None,
) -> Source:
    """Скачать через mediafetch: метаданные, участок или весь ролик, повторы на волне отказов."""
    from mediafetch import fetch as mf_fetch
    from mediafetch.ladder import FetchError

    if time.time() < _challenge_until:
        raise ChallengeCooldown(_challenge_until)

    cache_dir = cfg.cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)
    height = cfg.default_resolution
    mf_cfg = _mediafetch_config(cfg)

    def report(fraction: float | None, text: str = "") -> None:
        if cancel_event is not None and cancel_event.is_set():
            # mediafetch не знает про отмену — рвём загрузку из прогресс-хука yt-dlp
            raise RuntimeError("остановлено пользователем")
        if progress is not None:
            progress("download", fraction, text)

    try:
        meta = _metadata_mf(url, cfg)
    except Exception as exc:  # noqa: BLE001 - метаданные best-effort
        log.warning("Метаданные не получены: %s", exc)
        meta = {}
    duration = float(meta.get("duration") or 0.0)
    if segments and duration > 0:
        for start, end in segments:
            if math.isinf(end):
                continue  # «до конца» — конец и есть длительность
            if end > duration + 0.5:
                raise SourceError(
                    f"Отрезок {format_timecode(start)}–{format_timecode(end)} выходит за конец "
                    f"ролика ({format_timecode(duration)}). Скачивание не начинал — поправь таймкод."
                )
    sections = bool(segments) and (
        duration == 0 or _coverage(segments, duration) <= SECTION_COVERAGE
    )
    if sections and duration == 0:
        log.info("Длительность видео неизвестна — пробую скачать только участки")
    cookie_warning(cfg)
    log.info("Скачивание %s через mediafetch (макс. %sp)", url, height)

    try:
        if sections:
            source = _download_sections_mf(
                url, cfg, mf_cfg, segments, duration, report, cancel_event, progress
            )
            if source is not None:
                return source
            # короткий ролик: откат на полную загрузку (как и раньше)
            log.warning("Секционная загрузка не удалась — качаю видео целиком")
        media = mf_fetch.fetch(
            url,
            want="video",
            quality={"video": height, "audio": False},
            out_dir=cache_dir,
            progress=report,
            cfg=mf_cfg,
            keep=False,
        )
    except SourceError:
        raise
    except FetchError as exc:
        if _mf_bot_check(exc):
            note_challenge()
            log.warning(
                "YouTube отбил запрос — пауза до %s",
                time.strftime("%H:%M", time.localtime(_challenge_until)),
            )
        raise _map_fetch_error(url, cfg, exc, sections=sections, duration=duration) from exc
    except Exception as exc:  # noqa: BLE001 - ошибки yt-dlp/Python → SourceError
        if str(exc) == "остановлено пользователем":
            raise
        raise SourceError(f"Не удалось скачать {url}: {_with_cookie_hint(exc, cfg)}") from exc

    path = _place_full(media, cache_dir)
    probed = probe_media(str(path), cfg.ffprobe_path)
    return Source(
        path=path,
        title=str(media.title or path.stem),
        is_temporary=not keep_source,
        info=probed,
        url=url,
    )


def _download_sections_mf(
    url: str,
    cfg: Config,
    mf_cfg: Any,
    segments: list[tuple[float, float]],
    duration: float,
    report: Callable[[float | None, str], None],
    cancel_event: Any,
    progress: Callable[[str, float | None, str], None] | None,
) -> Source | None:
    """Участки через mediafetch: окно/секция, повторы на волне отказов, склейка.

    Возвращает None, если участок не дался не-отказом (короткий ролик — качать
    целиком). Отказы выдачи и бот-чек поднимают SourceError с текстом клиппера.
    """
    from mediafetch import fetch as mf_fetch
    from mediafetch.ladder import FetchError, Refused

    target_dir = cfg.cache_dir / "sections"
    parts: list[tuple[float, float, Path, float, str]] = []
    title = ""
    for start, end in segments:
        media = None
        refusal: Exception | None = None
        for attempt in range(1, SECTION_RETRY_ATTEMPTS + 1):
            try:
                media = mf_fetch.fetch(
                    url,
                    want="video",
                    quality={"video": cfg.default_resolution, "audio": False},
                    start=start,
                    end=end,
                    out_dir=target_dir,
                    progress=report,
                    cfg=mf_cfg,
                    keep=False,
                )
                break
            except FetchError as exc:
                if _mf_bot_check(exc):
                    raise _map_fetch_error(url, cfg, exc, sections=True, duration=duration) from exc
                if not isinstance(exc, Refused):
                    # не отказ выдачи: короткий ролик — качаем целиком
                    if "полностью" in str(exc).lower():
                        raise SourceError(str(exc)) from exc
                    if duration <= 0 or duration <= FULL_FALLBACK_MAX_SECONDS:
                        log.warning("Участок не скачался (%s) — будет полная загрузка", exc)
                        return None
                    raise _map_fetch_error(url, cfg, exc, sections=True, duration=duration) from exc
                refusal = exc
                if attempt < SECTION_RETRY_ATTEMPTS:
                    log.warning(
                        "Участок не получен (%s) — пауза %.0f с, попытка %d/%d",
                        exc, SECTION_RETRY_PAUSE, attempt, SECTION_RETRY_ATTEMPTS,
                    )
                    if progress is not None:
                        progress(
                            "wait", None,
                            f"YouTube пока не отдаёт видео — жду {SECTION_RETRY_PAUSE:.0f} с "
                            f"(попытка {attempt}/{SECTION_RETRY_ATTEMPTS})",
                        )
                    _sleep_or_cancel(cancel_event, SECTION_RETRY_PAUSE)
        if media is None:
            raise SourceError(
                f"YouTube временно не отдал участок ({refusal}).\n\n"
                f"Полную загрузку {duration / 60:.0f}-минутного ролика не начинаю — при "
                f"ограничении выдачи она тоже не пройдёт. Повтори через 10–15 минут."
            ) from refusal
        probed, start_time = _probe_section(media.path, cfg)
        offset = start_time if start_time > 0.5 else float(media.offset or start)
        title = title or str(media.title or "")
        parts.append((start, end, media.path, offset, str(media.title or "")))

    if len(parts) == 1:
        start, end, path, offset, _title = parts[0]
    else:
        sections_dir = target_dir / "merged"
        sections_dir.mkdir(parents=True, exist_ok=True)
        target = sections_dir / f"ranges-{int(parts[0][0])}-{int(parts[-1][1])}.mp4"
        path = _merge_sections([p[2] for p in parts], target)
        offset = parts[0][3]
        probed = probe_media(str(path), cfg.ffprobe_path)

    if len(segments) == 1:
        start, end = segments[0]
        if not math.isinf(end):
            expected = end - start
            if probed.duration > 0 and probed.duration < expected - SECTION_SHORTFALL:
                path.unlink(missing_ok=True)
                raise SourceError(
                    f"Участок скачался не полностью: {probed.duration:.0f} с из "
                    f"{expected:.0f} — повтори запрос"
                )
    return Source(
        path=path,
        title=title or path.stem,
        is_temporary=True,
        info=probed,
        url=url,
        offset=offset,
        kind="section",
    )


def _download_legacy(
    url: str,
    cfg: Config,
    segments: list[tuple[float, float]],
    keep_source: bool,
    downloader: Callable[[str, dict[str, Any]], dict[str, Any]] | None,
    cancel_event: Any = None,
    progress: Callable[[str, float | None, str], None] | None = None,
) -> Source:
    try:
        import yt_dlp  # noqa: F401  # imported lazily so CLI --help works without the dependency
    except ImportError as exc:  # pragma: no cover - dependency is required
        raise SourceError("Не установлен yt-dlp: uv pip install yt-dlp") from exc

    if time.time() < _challenge_until:
        raise ChallengeCooldown(_challenge_until)

    cache_dir = cfg.cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)
    height = cfg.default_resolution
    # Sections are derived artefacts: kept out of the reuse cache and deleted
    # right after cutting, so a later request for another part of the same video
    # never mistakes a section for the whole file.
    sections_dir = cache_dir / "sections"
    outtmpl = str(cache_dir / "%(title).80s-%(id)s.%(ext)s")

    opts: dict[str, Any] = _base_opts(cfg, height, cancel_event, progress)
    opts["outtmpl"] = outtmpl
    if cfg.cookies and not Path(cfg.cookies).expanduser().is_file():
        log.warning("Файл cookies не найден, продолжаю без него: %s", cfg.cookies)

    extract = downloader or _ytdlp_extract

    # Metadata first: it tells us whether fetching only the requested sections
    # saves bandwidth (skip_download keeps this cheap). Site throttling makes a
    # single attempt flaky, and losing the duration means an expensive full
    # download — so it is retried.
    cached_meta = _META_CACHE.get(url)
    meta: dict[str, Any] = {}
    if cached_meta and time.time() - cached_meta[0] < META_TTL:
        meta = cached_meta[1]
    for attempt in range(3):
        if meta.get("duration"):
            break
        try:
            meta_opts = {**opts, "skip_download": True}
            if _is_youtube(url):
                meta, _ = _extract_with_clients(url, meta_opts, extract)
            else:
                meta = extract(url, meta_opts) or {}
            if meta.get("duration"):
                _META_CACHE[url] = (time.time(), meta)
                break
        except Exception as exc:
            log.warning("Метаданные не получены (попытка %d/3): %s", attempt + 1, exc)
            if is_bot_check(exc):
                break  # тот же IP, тот же клиент: повтор ничего не изменит
            if attempt < 2:
                time.sleep(2 * (attempt + 1))

    duration = float(meta.get("duration") or 0.0)
    if segments and duration > 0:
        for start, end in segments:
            if math.isinf(end):
                continue  # «до конца» — конец и есть длительность
            if end > duration + 0.5:
                raise SourceError(
                    f"Отрезок {format_timecode(start)}–{format_timecode(end)} выходит за конец "
                    f"ролика ({format_timecode(duration)}). Скачивание не начинал — поправь таймкод."
                )
    opts = dict(opts)
    # Unknown duration: sections are still the cheaper bet for a short request,
    # and a failure falls back to the full download below.
    sections = bool(segments) and (
        duration == 0 or _coverage(segments, duration) <= SECTION_COVERAGE
    )
    if sections and duration == 0:
        log.info("Длительность видео неизвестна — пробую скачать только участки")

    # Section downloads are cut by ffmpeg, which cannot use SOCKS5; a local
    # HTTP→SOCKS bridge makes ffmpeg work. Everything falls back to a full
    # download if the bridged attempt fails.
    bridge = None
    saved_env: dict[str, str | None] = {}
    if sections and _window_is_compact(segments):
        # Быстрый путь: ffmpeg берёт участок прямо из потока по HTTP Range.
        # Ошибку не считаем фатальной — ниже остаётся обычная дорога через yt-dlp.
        try:
            started = time.monotonic()
            window_path, window_offset, window_meta = download_window(
                url, cfg, min(s for s, _ in segments), max(e for _, e in segments),
                cache_dir / "sections",
            )
            title = str(window_meta.get("title") or "").strip()
            if not title or title.startswith("window-"):
                try:
                    title = str(fetch_metadata(url, cfg).get("title") or "").strip()
                except Exception:  # noqa: BLE001 - имя не критично
                    title = ""
            try:
                info = probe_media(str(window_path), cfg.ffprobe_path)
            except Exception as exc:  # noqa: BLE001 - битый файл не должен ломать нарезку
                log.info("Паспорт участка не прочитался: %s", str(exc)[:120])
                info = MediaInfo(
                    duration=max(0.0, float(max(e for _, e in segments)) - window_offset),
                    has_video=True,
                    has_audio=True,
                )
            # У файла с -copyts длительность в контейнере включает start_time:
            # для остального кода нужна длина самого участка.
            if window_offset > 0 and info.duration:
                info = replace(info, duration=max(0.0, info.duration - window_offset))
            log.info(
                "Участок скачан из потока за %.1f с (%.1f с видео, начинается с %.2f)",
                time.monotonic() - started, info.duration, window_offset,
            )
            return Source(
                path=window_path,
                title=title or (video_id_from_url(url) or "видео"),
                is_temporary=True,
                info=info,
                url=url,
                offset=window_offset,
                kind="section",
            )
        except Exception as exc:  # noqa: BLE001 - откат на обычную загрузку
            log.warning("Прямое скачивание участка не удалось (%s) — иду через yt-dlp", exc)

    if sections:
        from .httpproxy import HttpBridge

        bridge = HttpBridge(cfg.proxy)
        bridge_url = bridge.start()
        for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            saved_env[key] = os.environ.get(key)
            os.environ[key] = bridge_url
        sections_dir.mkdir(parents=True, exist_ok=True)
        for stale in sections_dir.iterdir():
            if stale.is_file():
                stale.unlink(missing_ok=True)
        opts["outtmpl"] = str(sections_dir / "%(title).60s-%(id)s.%(ext)s")
        opts["proxy"] = bridge_url
        # Для участков yt-dlp режет один файл: склейка «видео+звук» тут невозможна,
        # иначе «Requested format is not available». Поэтому просим одиночный
        # прогрессивный поток, ближайший к нужной высоте.
        # Для участка 720p и выше — лишние минуты: замер 12.12.2026 дал 1080p VP9,
        # 93 кбит/с и 18 минут на 447 с, причём файл оборвался на 167 с. Прогрессивный
        # 360p читается на порядок быстрее и для нарезки/превью его достаточно; выше
        # поднимаемся только если 360 у клиента нет.
        section_height = min(height, SECTION_MAX_HEIGHT)
        opts["format"] = (
            f"b[height<={section_height}]/b[height<=480]/b[height<=720]"
        )
        opts.pop("merge_output_format", None)
        opts["download_ranges"] = _build_download_ranges(segments)
        opts["force_keyframes_at_cuts"] = True
        log.info(
            "Отрезки покрывают %.0f%% видео — качаю только нужные участки (через мост %s)",
            _coverage(segments, duration) * 100,
            bridge_url,
        )

    cookie_warning(cfg)
    log.info("Скачивание %s (макс. %sp)", url, height)
    try:
        try:
            info, opts = _extract_with_clients(
                url, opts, extract, clients=SECTION_CLIENTS if sections else None
            )
        except SectionRefused as exc:
            if not sections:
                raise
            if duration <= 0:
                raise SourceError(
                    f"Не удалось взять только участки ({exc}), а длительность ролика "
                    f"неизвестна.\n\nПолную загрузку наугад не начинаю: при таком "
                    f"ограничении она тоже не пройдёт, а качать придётся десятки-сотни "
                    f"мегабайт. Повтори запрос через 10–15 минут."
                ) from exc
            if _is_auth_error(exc):
                # A bot-check will fail the full download too, and a long video
                # means hundreds of megabytes before the error — stop right here.
                raise SourceError(
                    f"Секционная загрузка отклонена сайтом. {explain_error(exc, cfg)}\n\n"
                    f"Полную загрузку не начинаю — с этой блокировкой она тоже не пройдёт."
                ) from exc
            # Выдача YouTube волновая: 12.12.2026 в 03:49 и 04:06 все клиенты ответили
            # «формат недоступен»/403, а через 20 минут тот же участок скачался. При
            # трёх узлах прокси, один из которых может быть мёртв, шанс попасть на
            # рабочий за раунд — 2 из 3; два повтора поднимают его до 96 %.
            refusal: Exception | None = exc
            for attempt in range(1, SECTION_RETRY_ATTEMPTS + 1):
                log.warning(
                    "Участок не получен (%s) — пауза %.0f с, попытка %d/%d",
                    refusal, SECTION_RETRY_PAUSE, attempt, SECTION_RETRY_ATTEMPTS,
                )
                if progress is not None:
                    progress(
                        "wait", None,
                        f"YouTube пока не отдаёт видео — жду {SECTION_RETRY_PAUSE:.0f} с "
                        f"(попытка {attempt}/{SECTION_RETRY_ATTEMPTS})",
                    )
                _sleep_or_cancel(cancel_event, SECTION_RETRY_PAUSE)
                try:
                    info, opts = _extract_with_clients(
                        url, opts, extract, clients=SECTION_CLIENTS
                    )
                except SectionRefused as again:
                    refusal = again
                else:
                    refusal = None
                    break
            if refusal is not None:
                raise SourceError(
                    f"YouTube временно не отдал участок ({refusal}).\n\n"
                    f"Полную загрузку {duration / 60:.0f}-минутного ролика не начинаю — при "
                    f"ограничении выдачи она тоже не пройдёт. Повтори через 10–15 минут."
                ) from refusal
        except Exception as exc:
            if not sections:
                raise
            if _is_auth_error(exc):
                # A bot-check will fail the full download too, and a long video
                # means hundreds of megabytes before the error — stop right here.
                raise SourceError(
                    f"Секционная загрузка отклонена сайтом. {explain_error(exc, cfg)}\n\n"
                    f"Полную загрузку не начинаю — с этой блокировкой она тоже не пройдёт."
                ) from exc
            if duration <= 0:
                raise SourceError(
                    f"Не удалось взять только участки ({explain_error(exc, cfg)}), а "
                    f"длительность ролика неизвестна.\n\n"
                    f"Полную загрузку наугад не начинаю: при таком ограничении она "
                    f"тоже не пройдёт, а качать придётся десятки-сотни мегабайт. "
                    f"Повтори запрос через 10–15 минут."
                ) from exc
            if duration > FULL_FALLBACK_MAX_SECONDS:
                raise SourceError(
                    f"Не удалось взять только участки ({explain_error(exc, cfg)}).\n\n"
                    f"Полную загрузку {duration / 60:.0f}-минутного ролика не начинаю: это "
                    f"десятки-сотни мегабайт, а сбой участка обычно означает, что и она "
                    f"не пройдёт. Повтори запрос через 10–15 минут."
                ) from exc
            log.warning("Секционная загрузка не удалась (%s) — качаю видео целиком", exc)
            _clear_partials(cfg.cache_dir)
            opts.pop("download_ranges", None)
            opts.pop("force_keyframes_at_cuts", None)
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            if bridge is not None:
                bridge.stop()
                bridge = None
            opts["proxy"] = cfg.proxy
            info, opts = _extract_with_clients(url, opts, extract)
    except SourceError:
        raise
    except Exception as exc:  # yt-dlp raises its own DownloadError hierarchy
        if is_bot_check(exc):
            note_challenge()
            log.warning(
                "YouTube отбил запрос — пауза до %s",
                time.strftime("%H:%M", time.localtime(_challenge_until)),
            )
        raise SourceError(f"Не удалось скачать {url}: {_with_cookie_hint(exc, cfg)}") from exc
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if bridge is not None:
            bridge.stop()

    path = _downloaded_path(info)
    if not path or not path.is_file():
        raise SourceError(f"yt-dlp не вернул путь к файлу для {url}")

    offset = min((s for s, _ in segments), default=0.0) if sections else 0.0
    probed = probe_media(str(path), cfg.ffprobe_path)
    if sections and len(segments) == 1:
        # yt-dlp считает загрузку успешной, даже когда CDN оборвал поток: 12.12.2026
        # участок 0–447 с пришёл файлом на 167 с, и приложение выдало это за готовый
        # ролик, а пользователь получил «выходит за длительность видео (2:47)».
        # Файл без моvo/cues здесь не поймать — контейнер валиден, длина врёт.
        start, end = segments[0]
        if not math.isinf(end):
            expected = end - start
            if probed.duration > 0 and probed.duration < expected - SECTION_SHORTFALL:
                path.unlink(missing_ok=True)
                raise SourceError(
                    f"Участок скачался не полностью: {probed.duration:.0f} с из "
                    f"{expected:.0f} — повтори запрос"
                )
    return Source(
        path=path,
        title=str(info.get("title") or path.stem),
        is_temporary=True if sections else not keep_source,
        info=probed,
        url=url,
        offset=offset,
        kind="section" if sections else "full",
    )


# A bot-check is IP- and volume-driven: hammering it with more requests makes it
# last longer. After one full failure we wait before touching the site again.
CHALLENGE_COOLDOWN_SECONDS = 12 * 60
_challenge_until = 0.0


def challenge_until() -> float:
    """Timestamp until which the site is known to be blocking this IP."""
    return _challenge_until


def note_challenge(seconds: float = CHALLENGE_COOLDOWN_SECONDS) -> float:
    """Remember that the site challenged us, so the next attempt waits."""
    global _challenge_until
    _challenge_until = max(_challenge_until, time.time() + seconds)
    return _challenge_until


def clear_challenge() -> None:
    global _challenge_until
    _challenge_until = 0.0


def _is_youtube(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url


def _without_cookies(opts: dict[str, Any]) -> dict[str, Any]:
    """Copy of the options with the cookie file removed."""
    variant = dict(opts)
    variant.pop("cookiefile", None)
    return variant


def _extract_with_clients(
    url: str,
    opts: dict[str, Any],
    extract: Callable[[str, dict[str, Any]], dict[str, Any]],
    clients: tuple[str, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the request, then retry with other player clients when challenged.

    A bot-check depends on the client YouTube thinks we are, so the same request
    done as ``visionos`` or ``web_embedded`` often goes through where ``web`` does
    not. Only authentication errors are retried — anything else is a real error.
    """
    # Измерено 12.12.2026 на этой сети (yt-dlp 2026.12.06): visionos отвечает за 5 с и
    # отдаёт полный набор форматов, android_vr за 4 с даёт прогрессив 360p, mweb/web_embedded
    # медленнее и уже. Мёртвые имена отсекает supported_clients(), иначе попытка тратится
    # на клиента, которого в текущем yt-dlp нет, а лог называет его «попробованным».
    #
    # Cookies — последний аргумент, а не первый: с этим файлом YouTube отвечал
    # «Sign in to confirm you're not a bot» на всех клиентах, а без него те же
    # клиенты работали сразу. Поэтому сначала идёт анонимная лестница, и только
    # если она провалилась — та же лестница с cookies (нужны age-gate и приватным).
    ladders: list[tuple[dict[str, Any], str]] = []
    if _is_youtube(url):
        if opts.get("cookiefile"):
            ladders.append((_without_cookies(opts), "без cookies"))
        ladders.append((opts, "с cookies" if opts.get("cookiefile") else ""))
    else:
        ladders.append((opts, ""))

    ladder_clients = tuple(clients) if clients else (
        supported_clients() if _is_youtube(url) else ()
    )
    groups: list[tuple[str, list[tuple[dict[str, Any], str]]]] = []  # (метка, попытки)
    seen_variants: list[dict[str, Any]] = []
    for ladder, label in ladders:
        group: list[tuple[dict[str, Any], str]] = []
        if _is_youtube(url):
            for client in ladder_clients:
                # mweb отдаёт только прогрессивный 360p (itag 18): просить у него
                # «до 720p» бессмысленно — сначала заявленный формат, потом лучший из
                # доступных у этого же клиента
                for requested in (ladder.get("format"), None):
                    variant = dict(ladder)
                    if requested is None:
                        variant.pop("format", None)
                    args = dict(variant.get("extractor_args") or {})
                    args["youtube"] = {"player_client": [client]}
                    variant["extractor_args"] = args
                    if all(variant != seen for seen in seen_variants):
                        seen_variants.append(variant)
                        group.append((variant, client))
        else:
            group.append((ladder, ""))
            seen_variants.append(ladder)
        if group:
            groups.append((label, group))
    if not any(variant == opts for variant in seen_variants):
        groups.append(("по умолчанию", [(opts, "")]))

    last: Exception | None = None
    challenged = False
    reasons: list[tuple[str, str]] = []
    for index, (label, group) in enumerate(groups):
        # Заход с cookies — только после того, как анонимный упёрся именно в бот-чек.
        # Если все клиенты ответили «формат недоступен» или сеть отвалилась, файл
        # cookies ничего не исправит, а каждый заход — это ещё полминуты.
        if index and not challenged:
            log.info("Анонимный заход не дал результата (%s) — cookies не помогут", last)
            break
        challenged = False
        if label == "с cookies":
            log.info("Анонимно YouTube отбил запрос — пробую с cookies")
        for variant, client in group:
            try:
                return extract(url, variant), variant
            except Exception as exc:
                last = exc
                suffix = f", {label}" if label else ""
                if _is_format_error(exc):
                    log.info("Формат недоступен у клиента %s%s — прошу лучший доступный",
                             client or "по умолчанию", suffix)
                    _add_reason(reasons, client, "формат недоступен")
                    continue
                if not _is_auth_error(exc):
                    # 403 на CDN приходит как «ffmpeg exited with code 1». Это отказ
                    # выдачи, а не повод сдаваться: следующий клиент может отдать
                    # файл, а все причины нужно назвать в итоговом сообщении.
                    if _is_refusal(exc):
                        _add_reason(reasons, client, _short_reason(exc))
                        log.info("Клиент %s не отдал участок (%s) — пробую следующий",
                                 client or "по умолчанию", _short_reason(exc))
                        continue
                    raise
                challenged = True
                _add_reason(reasons, client, "бот-чек")
                log.info("Бот-чек (клиент %s%s) — пробую другой клиент",
                         client or "по умолчанию", suffix)
    assert last is not None
    if reasons and _is_youtube(url):
        raise SectionRefused(reasons, last) from last
    raise last


def _is_format_error(exc: BaseException) -> bool:
    return "requested format is not available" in str(exc).lower()


def _add_reason(reasons: list[tuple[str, str]], client: str, reason: str) -> None:
    """Не повторять одну причину для того же клиента дважды."""
    entry = (client or "по умолчанию", reason)
    if not reasons or reasons[-1] != entry:
        reasons.append(entry)


def _is_refusal(exc: BaseException) -> bool:
    """Отказ выдачи (403, обрыв), который имеет смысл повторить чуть позже."""
    text = str(exc).lower()
    return any(
        sign in text
        for sign in ("403", "forbidden", "access denied", "exited with code 1",
                     "timed out", "connection reset", "i/o error")
    )


def _short_reason(exc: BaseException) -> str:
    """Короткая причина для сообщения: клиент, а не хвост трассировки."""
    text = str(exc).lower()
    if "requested format is not available" in text:
        return "формат недоступен"
    if is_bot_check(text):
        return "бот-чек"
    if "403" in text or "forbidden" in text or "access denied" in text:
        return "403 на CDN"
    if "exited with code 1" in text:
        return "CDN не отдал файл (ffmpeg code 1)"
    return str(exc).splitlines()[-1][:60]


def _ytdlp_extract(url: str, opts: dict[str, Any]) -> dict[str, Any]:
    import yt_dlp

    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=True)


# YouTube's challenge, not a cookie problem: it is IP-based and comes and goes.
BOT_CHECK_SIGNS = (
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm you\u2019re not a bot",
    "not a bot",
    "this helps protect our community",
    "page needs to be reloaded",
)
# Genuine authentication problems where refreshing cookies is the fix.
AUTH_SIGNS = BOT_CHECK_SIGNS + ("login required", "private video", "members-only")
COOKIE_SIGNS = AUTH_SIGNS  # kept for callers that still use the old name


def is_bot_check(exc: BaseException | str) -> bool:
    """True when the site demanded a bot-check rather than rejecting credentials."""
    message = (exc if isinstance(exc, str) else str(exc)).lower()
    return any(sign in message for sign in BOT_CHECK_SIGNS)


# Clients that answered on this network; order matters — first one that works wins.
# Замер 12.12.2026 (yt-dlp 2026.12.06, прокси, анонимно): visionos — 5.3 с, 48 форматов,
# CDN 206; android_vr — 3.7 с, только прогрессив 360p; web_embedded — 16 с, 1080p;
# tv_samsung — 15 с, 1080p; mweb — 17 с, 360p. `tv_embedded` из этого списка убран:
# в 2026.12.06 такого клиента нет, yt-dlp писал «Skipping unsupported client», а лог
# приложения врал, будто клиент пытался.
# android_vr — последним: он отвечает быстро, но без GVS PO Token CDN отдаёт 403.
YT_CLIENTS = ("visionos", "web_embedded", "tv_samsung", "mweb", "android_vr")


def supported_clients() -> tuple[str, ...]:
    """Живые клиенты из YT_CLIENTS: yt-dlp переименовывает их между версиями.

    Проверка по INNERTUBE_CLIENTS не даёт тратить попытку на мёртвое имя и не
    позволяет логу назвать клиентом то, что даже не вызывалось.
    """
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
    except Exception:  # noqa: BLE001 - приватный модуль, раскладка может смениться
        return YT_CLIENTS
    alive = tuple(client for client in YT_CLIENTS if client in INNERTUBE_CLIENTS)
    dropped = [client for client in YT_CLIENTS if client not in INNERTUBE_CLIENTS]
    if dropped:
        log.warning("Клиенты yt-dlp больше не поддерживаются: %s", ", ".join(dropped))
    return alive or YT_CLIENTS


def cookies_path(cfg: Config) -> Path | None:
    return Path(cfg.cookies).expanduser() if cfg.cookies else None


def cookie_warning(cfg: Config) -> None:
    """Warn (once per run) when the cookies file looks stale."""
    path = cookies_path(cfg)
    if not path or not path.is_file():
        return
    age_days = (time.time() - path.stat().st_mtime) / 86400
    if age_days > 30:
        log.warning(
            "Файл cookies не менялся %.0f дн. — если YouTube просит авторизацию, обнови его: %s",
            age_days,
            path,
        )


COOKIE_STALE_DAYS = 30


def explain_error(exc: Exception, cfg: Config) -> str:
    """Name the real cause. A bot-check is not the same thing as stale cookies."""
    message = str(exc)
    path = cookies_path(cfg)
    age_days = None
    if path and path.is_file():
        age_days = (time.time() - path.stat().st_mtime) / 86400

    if not is_bot_check(exc):
        if any(sign in message.lower() for sign in ("login required", "members-only", "private video")):
            return f"{message}\n\nРолик требует входа в аккаунт: обнови cookies в {path}."
        return message

    if age_days is None:
        return (
            f"{message}\n\nYouTube просит подтвердить, что клиент не бот, а файла cookies нет "
            f"({path}). Экспортируй их из браузера расширением «Get cookies.txt LOCALLY»."
        )
    if age_days > COOKIE_STALE_DAYS:
        return (
            f"{message}\n\nФайл cookies не менялся {age_days:.0f} дн. — обнови его: {path} "
            f"(«Get cookies.txt LOCALLY»)."
        )
    return (
        f"{message}\n\nПробовал и без cookies, и с файлом — YouTube отказывает обоим. "
        f"Файл обновлён {age_days:.1f} дн. назад, но сессия могла быть отозвана: "
        f"перевыгрузи его («Get cookies.txt LOCALLY») или удали, чтобы работать анонимно. "
        f"Если не помогло — повтори через 10–15 минут: ограничение бывает привязано к IP."
    )


def _with_cookie_hint(exc: Exception, cfg: Config) -> str:
    """Backwards-compatible name for :func:`explain_error`."""
    return explain_error(exc, cfg)


LONG_VIDEO_SECONDS = 90 * 60
# Above this length a failed section attempt is not worth a full download.
FULL_FALLBACK_MAX_SECONDS = 30 * 60


def _is_auth_error(exc: Exception) -> bool:
    """Site asked for authentication / flagged the client as a bot."""
    if isinstance(exc, SectionRefused) and exc.last is not None:
        return _is_auth_error(exc.last)
    message = str(exc).lower()
    return any(sign in message for sign in COOKIE_SIGNS)


def _clear_partials(cache_dir: Path) -> None:
    """Drop .part/.ytdl leftovers so the fallback download starts clean."""
    for pattern in ("*.part", "*.ytdl", "*.temp"):
        for leftover in cache_dir.glob(pattern):
            try:
                leftover.unlink()
            except OSError:  # pragma: no cover
                pass


SECTION_RETRY_PAUSE = 60.0
# Сколько раз повторять секционный раунд после отказа выдачи. Волна отказа
# длится минуты (12.12.2026: 10:43–10:50 все клиенты не отдавали формат, а в
# 10:56 тот же запрос прошёл за 49 с), поэтому ждём до ~6 минут.
SECTION_RETRY_ATTEMPTS = 4


def _sleep_or_cancel(cancel_event: Any, seconds: float) -> None:
    """Пауза, которую умеет прервать «стоп» из бота."""
    if cancel_event is not None and hasattr(cancel_event, "wait"):
        if cancel_event.wait(seconds):
            raise RuntimeError("остановлено пользователем")
        return
    time.sleep(seconds)


def _downloaded_path(info: dict[str, Any]) -> Path | None:
    requested = info.get("requested_downloads") or []
    if requested:
        candidate = requested[0].get("filepath") or requested[0].get("_filename")
        if candidate:
            return Path(candidate)
    for key in ("filepath", "_filename"):
        if info.get(key):
            return Path(info[key])
    return None


def copy_source(src: Path, target_dir: Path) -> Path:
    """Copy a source file (used when a local file must survive cleanup)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / src.name
    shutil.copy2(src, target)
    return target
