"""Telegram bot front-end: link + timecodes in, video clips back, nothing kept.

Runs as a systemd user unit (`video-clipper-bot`). No third-party dependency: the
Bot API is called over HTTPS with urllib, including the multipart upload.

Requests look like::

    https://vm.tiktok.com/ZSpFs5jXJ/ 0:10-0:20
    /cut https://youtu.be/ID 0:05 0:12 fast
    <link>
    0:10-0:20
    1:00-1:15

Commands: /start, /help, /id, /status, /clean.
Files live only for `retention_minutes` (30 by default): the downloaded source is
kept while the session continues so a second cut of the same link does not
re-download it, and everything is swept once the conversation goes quiet.
"""

from __future__ import annotations

import html as html_lib
import http.client
import json
import logging
import mimetypes
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import Config, apply_retention_override, load_config
from .segments import (
    Segment,
    has_open_ends,
    is_open_end,
    params_summary,
    parse_range_spec,
    resolve_open_ends,
)
from .source import (
    ChallengeCooldown,
    challenge_until,
    fetch_metadata,
    is_bot_check,
    is_url,
    resolve_open_ends_after_download,
)
from .storage import describe, sweep
from .timecode import floor_ms, format_retention, human_duration, human_timecode

log = logging.getLogger("video_clipper")

API_BASE = "https://api.telegram.org"
URL_RE = re.compile(r"https?://\S+")
# Characters a timecode may consist of: digits and any of the component
# separators the parser understands (":12" is a valid 0:12).
_TC_CHARS_RE = re.compile(r"^[\d:\\/.,]+$")
INFO_TEMPLATE = """<b>video-clipper</b> — нарезка по таймкодам
Ссылка и таймкоды в одном сообщении:

<pre>https://youtu.be/ID 0:10-0:20</pre>

<b>ТАЙМКОД</b>
<pre>45        0:00:45   секунды
:12       0:00:12   можно без ведущего нуля
34:43     0:34:43   минуты:секунды
1:02:03   1:02:03   часы:минуты:секунды
1:12.500  72.5 с    миллисекунды</pre>
Вместо «:» подойдёт , / \\ — «1/12» это 1 мин 12 с.

<b>ОТРЕЗОК</b>
<pre>0:10-0:20            с 10-й по 20-ю
0:20-*               до конца ролика
1:00=0:30            с 1:00 ровно 30 с
0:10-0:20; 2:00=45   несколько через ;</pre>
«=» это длительность, а не конец. Два таймкода подряд тоже работают: 0:10 0:20.

<b>РЕЖИМ</b> — словом в том же сообщении
<pre>fast              без перекодирования
вертикально       9:16, бока обрезаны
вертикально фон   9:16 на размытой подложке
сместить 30       окно 9:16: 0 лево · 50 центр · 100 право</pre>

<b>ПРИМЕРЫ</b>
<pre>https://youtu.be/ID 0:10-0:20
https://youtu.be/ID 0:10-0:20 fast
https://youtu.be/ID 0:10-0:20 вертикально
https://youtu.be/ID 0:10-0:20 вертикально фон
https://youtu.be/ID 11-* вертикально сместить 30
https://youtu.be/ID 1:00=30 вертикально окно 70%
https://youtu.be/ID 0:10-0:20; 2:00=45 fast</pre>

<b>КОМАНДЫ</b>
<pre>/info      эта памятка
/status    файлы, время удаления, диск
/time      срок хранения: /time 1:30
/stop      прервать
/resume    повторить
/new       забыть запрос и очистить
/clean     только файлы
/id        chat_id</pre>

<b>ЕЩЁ</b>
Видео файлом — до 20 МБ, таймкоды в подписи.
Веб: {gui}
Пароль: {gui_password}
Хранение: {retention} тишины, меняется /time."""




COMMANDS = [
    {"command": "info", "description": "Памятка: ссылка, таймкоды, флаги"},
    {"command": "status", "description": "Файлы, сроки удаления, диск"},
    {"command": "time", "description": "Срок хранения файлов: /time 1:30"},
    {"command": "stop", "description": "Прервать текущую нарезку"},
    {"command": "resume", "description": "Повторить последний запрос"},
    {"command": "new", "description": "Забыть запрос и очистить"},
    {"command": "clean", "description": "Удалить только файлы"},
    {"command": "id", "description": "Показать chat_id"},
]
SHORT_DESCRIPTION = "Нарезка видео по таймкодам: ссылка + отрезок → готовый клип."
DESCRIPTION = (
    "Пришлите ссылку на видео и отрезок (0:10-0:20), можно с флагами fast, "
    "вертикально, субтитры — верну готовый клип. Идущую нарезку можно поставить на "
    "паузу, продолжить или отменить кнопками под прогрессом."
)


def setup_menu(bot) -> None:
    """Меню команд, кнопка «Меню» и описание бота — один раз при старте."""
    try:
        bot.call("setMyCommands", {"commands": COMMANDS})
        bot.call("setChatMenuButton", {"menu_button": {"type": "commands"}})
        bot.call("setMyDescription", {"description": DESCRIPTION})
        bot.call("setMyShortDescription", {"short_description": SHORT_DESCRIPTION})
    except Exception as exc:  # noqa: BLE001 - меню не должно мешать старту
        log.warning("меню команд не обновилось: %s", exc)


def lan_ip() -> str:
    """Адрес машины в домашней сети (для ссылки на GUI)."""
    import socket as _socket

    probe = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return probe.getsockname()[0]
    except OSError:
        return ""
    finally:
        probe.close()


def gui_url(cfg: Config) -> str:
    host = (cfg.gui_host or "127.0.0.1").strip()
    if host in ("0.0.0.0", "::", "*", ""):
        host = lan_ip() or "127.0.0.1"
    return f"http://{host}:{cfg.gui_port}/"


def _moment(deadline: float) -> str:
    """«в 04:51» для сегодняшнего срока, иначе с датой — без повторов в каждой строке."""
    stamp = time.strftime("%d.%m в %H:%M", time.localtime(deadline))
    today = time.strftime("%d.%m", time.localtime())
    return "в " + stamp.split(" в ")[1] if stamp.startswith(today) else stamp


def _short_name(name: str, limit: int = 30) -> str:
    return name if len(name) <= limit else name[: limit - 1] + "…"


def build_status(cfg: Config, chat_id: int) -> str:
    """Короткая сводка для чата: что лежит, когда исчезнет, сколько места."""
    from .storage import free_mb, total_mb
    from .timecode import format_retention, human_duration

    now = time.time()
    lines: list[str] = []
    overdue = 0
    for label, folder in (
        ("оригиналы", Path(cfg.cache_dir)),
        ("клипы", Path(cfg.output_dir).expanduser()),
    ):
        items = describe(folder, cfg.retention_minutes)
        if not items:
            lines.append(f"{label}: пусто")
            continue
        size = sum(float(str(item["size"])) for item in items) / 1048576
        files = _plural(len(items), "файл", "файла", "файлов")
        lines.append(f"{label}: {len(items)} {files} · {size:.1f} МБ")
        for item in items[:5]:
            name = _short_name(str(item["name"]))
            deadline = float(str(item.get("delete_at") or 0))
            if deadline and deadline <= now:
                overdue += 1
                lines.append(f"· {name} — срок вышел")
                continue
            left = max(0.0, deadline - now)
            lines.append(f"· {name} — удалится {_moment(deadline)} (через {human_duration(left)})")
        if len(items) > 5:
            lines.append(f"…и ещё {len(items) - 5}")

    from .source import cookies_path

    cookies = cookies_path(cfg)
    if cookies and cookies.is_file():
        age = (time.time() - cookies.stat().st_mtime) / 86400
        lines.append(f"cookies: обновлены {age:.0f} дн. назад" if age >= 1 else "cookies: обновлены сегодня")
    else:
        lines.append("cookies: файла нет — YouTube может требовать авторизацию")

    if overdue:
        lines.append(f"просрочено: {overdue} {_plural(overdue, 'файл', 'файла', 'файлов')} — /clean удалит всё")

    if chat_id in RETRY_AT:
        when = time.strftime("%H:%M", time.localtime(RETRY_AT[chat_id]))
        lines.append(f"повтор запроса отложен до {when} (бот-чек YouTube)")

    out_dir = Path(cfg.output_dir).expanduser()
    free, total = free_mb(out_dir), total_mb(out_dir)
    used = round(100 - free / total * 100) if total else 0
    lines.append(f"диск: {free / 1024:.1f} ГБ свободно из {total / 1024:.1f} ГБ ({used}% занято)")
    lines.append(f"хранение: {format_retention(cfg.retention_minutes)} тишины · меняется /time")
    return "\n".join(lines)


def build_info(cfg: Config) -> str:
    password = cfg.gui_password_file
    if password and Path(str(password)).expanduser().is_file():
        where = str(Path(str(password)).expanduser())
    elif password:
        where = f"{password} (файла пока нет)"
    else:
        where = "не задан — GUI работает только с localhost"
    from .timecode import format_retention

    return INFO_TEMPLATE.format(
        gui=html_lib.escape(gui_url(cfg)),
        gui_password=html_lib.escape(where),
        retention=html_lib.escape(format_retention(cfg.retention_minutes)),
    )


_TAG_RE = re.compile(r"<[^>]+>")


def info_plain(cfg: Config) -> str:
    """Та же памятка без разметки — на случай, если Telegram не принял HTML."""
    return html_lib.unescape(_TAG_RE.sub("", build_info(cfg)))


HELP = (
    "Пришли ссылку и таймкоды — вырежу и отправлю ролик.\n\n"
    "Примеры:\n"
    "  https://vm.tiktok.com/XXXX/ 0:10-0:20\n"
    "  https://youtu.be/ID 0:05 0:12\n"
    "  <ссылка> и на следующей строке 1:00-1:15\n"
    "  <ссылка> 0:10-0:20 вертикально фон — 9:16 с размытым фоном\n"
    "  <ссылка> 11-* вертикально сместить 30 — с 11-й до конца, окно левее\n\n"
    "Начало=длительность: 1:00=0:30 — с 1:00 тридцать секунд. Несколько отрезков — через ;\n"
    "Вместо двоеточия подойдёт , \\ / — «1/12» это 1 мин 12 с. Подробности — /info\n"
    "Слово «fast» отключает перекодирование (быстро, но границы по ключевому кадру).\n"
    "У готового ролика есть кнопки: «⚡ Без перекодирования» — тот же отрезок за секунды\n"
    "из уже скачанного файла, и «📱 Вертикально 9:16» — кадр под смартфон (можно с размытым фоном).\n"
    "Словом тоже можно: «вертикально», «9:16», «шортс», а «размытый фон» — фон вместо обрезки.\n"
    "Пришли только ссылку без таймкодов — отдам ролик целиком (большие файлы сожму до 45 МБ).\n\n"
    "/stop — остановить текущую нарезку, /resume — повторить последний запрос.\n"
    "Видео можно прислать файлом (до 20 МБ) — таймкоды пиши в подписи.\n"
    "/new — начать с чистого листа, /clean — только удалить файлы, /status — что на машине.\n"
    "/time 1:30 — сколько хранить файлы (по умолчанию 30 мин).\n"
    "Файлы удаляются автоматически через {minutes} мин тишины."
)


@dataclass
class Request:
    source: str
    segments: list[Segment] = field(default_factory=list)
    fast: bool = False
    vertical: bool = False
    layout: str = "crop"
    # где стоит окно 9:16: 0 — влево, 0.5 — центр, 1 — вправо
    horizontal: float = 0.5


class TelegramError(RuntimeError):
    pass


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that dials through a SOCKS proxy.

    The proxy is applied per connection instead of replacing ``socket.socket``
    globally: a global patch silently breaks yt-dlp's own networking (it showed
    up as "Unable to download API page: 2 bytes missing").
    """

    def __init__(self, *args, proxy: tuple[str, int] | None = None, **kwargs):
        self._proxy = proxy
        super().__init__(*args, **kwargs)

    def connect(self) -> None:  # noqa: D102
        import socks

        if self._proxy is None:
            return super().connect()
        sock = socks.socksocket()
        sock.set_proxy(socks.SOCKS5, self._proxy[0], self._proxy[1], rdns=True)
        sock.settimeout(self.timeout)
        sock.connect((self.host, self.port))
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _SocksHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy: tuple[str, int]):
        super().__init__()
        self._proxy = proxy

    def https_open(self, req):  # noqa: D102
        return self.do_open(
            lambda *a, **kw: _SocksHTTPSConnection(*a, proxy=self._proxy, **kw), req
        )


def build_opener(proxy_url: str | None) -> urllib.request.OpenerDirector:
    """Opener that talks to the Bot API directly or through SOCKS5."""
    if not proxy_url:
        return urllib.request.build_opener()
    from urllib.parse import urlparse

    parsed = urlparse(proxy_url)
    if parsed.scheme not in {"socks5", "socks5h"} or not parsed.hostname:
        log.warning("Прокси %s не SOCKS5 — обращаюсь к Telegram напрямую", proxy_url)
        return urllib.request.build_opener()
    return urllib.request.build_opener(_SocksHTTPSHandler((parsed.hostname, parsed.port or 1080)))


class Telegram:
    """Minimal Bot API client."""

    def __init__(self, token: str, timeout: int = 60, proxy_url: str | None = None):
        self.token = token
        self.timeout = timeout
        self.proxy_url = proxy_url
        self._opener = build_opener(proxy_url)

    def _url(self, method: str) -> str:
        return f"{API_BASE}/bot{self.token}/{method}"

    def call(self, method: str, payload: dict | None = None, timeout: int | None = None) -> dict:
        data = json.dumps(payload or {}).encode()
        # Туннель до Telegram через SOCKS рвётся молча: прокси закрывает соединение
        # посреди ответа (RemoteDisconnected, IncompleteRead, SSL EOF), иногда
        # приходит обрезанный JSON. Одиночный обрыв раньше съедал ответ бота
        # человеку целиком («прислал ссылку — ничего не происходит»), поэтому
        # отправку повторяем. getUpdates не повторяем: у него свой цикл в run_bot.
        attempts = 1 if method == "getUpdates" else 3
        body: dict = {}
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(
                self._url(method), data=data, headers={"Content-Type": "application/json"}
            )
            try:
                with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                    body = json.loads(resp.read() or b"{}")
                break
            except urllib.error.HTTPError as exc:
                raise TelegramError(f"{method}: HTTP {exc.code} {exc.read()[:200]!r}") from exc
            except (urllib.error.URLError, TimeoutError, OSError,
                    http.client.HTTPException, ValueError) as exc:
                if attempt >= attempts:
                    raise TelegramError(f"{method}: {exc}") from exc
                log.warning("%s: обрыв связи (%s) — повтор %d/%d", method, exc, attempt, attempts - 1)
                time.sleep(0.7 * attempt)
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description')}")
        return body.get("result", {})

    def get_updates(self, offset: int | None, long_poll: int = 50) -> list[dict]:
        payload: dict = {"timeout": long_poll, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=long_poll + 20)

    def send_message(self, chat_id: int, text: str, parse_mode: str | None = None,
                     reply_markup: dict | None = None) -> dict:
        payload: dict = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def edit_message_text(self, chat_id: int, message_id: int, text: str,
                          reply_markup: dict | None = None) -> None:
        """Rewrite the status message; cosmetic failures must not break the job."""
        payload: dict = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            self.call("editMessageText", payload, timeout=20)
        except TelegramError:
            pass

    def get_file(self, file_id: str) -> dict:
        return self.call("getFile", {"file_id": file_id})

    def download_file(self, file_path: str, dest: Path, progress=None) -> Path:
        """Download a file the user sent to the bot (Bot API caps this at 20 MB)."""
        url = f"{API_BASE}/file/bot{self.token}/{file_path}"
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._opener.open(url, timeout=300) as resp, dest.open("wb") as out:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if progress is not None and total:
                        progress(done / total, done)
        except (urllib.error.URLError, TimeoutError) as exc:
            dest.unlink(missing_ok=True)
            raise TelegramError(f"скачивание не удалось: {exc}") from exc
        return dest

    def send_chat_action(self, chat_id: int, action: str = "upload_video") -> None:
        try:
            self.call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=15)
        except TelegramError:  # cosmetic
            pass

    def send_video(
        self,
        chat_id: int,
        path: Path | str,
        caption: str = "",
        reply_markup: dict | None = None,
    ) -> dict:
        path = Path(path)
        boundary = uuid.uuid4().hex
        mime = mimetypes.guess_type(path.name)[0] or "video/mp4"
        fields = {"chat_id": str(chat_id), "caption": caption[:1024],
                  "supports_streaming": "true", "parse_mode": "HTML"}
        if reply_markup:
            fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        chunks: list[bytes] = []
        for key, value in fields.items():
            chunks.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
            )
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="video"; filename="{path.name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode()
        )
        chunks.append(path.read_bytes())
        chunks.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(chunks)
        req = urllib.request.Request(
            self._url("sendVideo"),
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with self._opener.open(req, timeout=300) as resp:
                payload = json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            raise TelegramError(f"sendVideo: HTTP {exc.code} {exc.read()[:200]!r}") from exc
        if not payload.get("ok"):
            raise TelegramError(f"sendVideo: {payload.get('description')}")
        return payload.get("result", {})


# job key -> what is needed to re-cut without touching the network again
JOBS: dict[str, dict] = {}

# chat_id -> last request, so /resume can repeat it
LAST_REQUESTS: dict[int, "Request"] = {}

# /stop raises this; ffmpeg children of the bot are killed, downloads abort via
# yt-dlp progress hooks
STOP_REQUESTED = threading.Event()

# Пауза: ffmpeg-детям шлём SIGSTOP/SIGCONT, скачивание ждёт в прогресс-хуке.
PAUSE_REQUESTED = threading.Event()

# Текущая нарезка: id (для кнопок), чат и ProgressReporter (показать паузу).
CURRENT_RUN: dict = {"id": None, "chat": None, "reporter": None}

CLEAR_MARKUP = {"inline_keyboard": []}


def _bar(percent: float, width: int = 10) -> str:
    pct = max(0.0, min(100.0, float(percent or 0.0)))
    filled = int(round(pct / 100.0 * width))
    return "▰" * filled + "▱" * (width - filled)


def control_keyboard(run_id: str) -> dict:
    """Кнопки паузы/продолжения/отмены под сообщением прогресса."""
    return {
        "inline_keyboard": [
            [
                {"text": "⏸ Остановить", "callback_data": f"ctl|{run_id}|pause"},
                {"text": "▶️ Продолжить", "callback_data": f"ctl|{run_id}|resume"},
            ],
            [{"text": "✖️ Отменить", "callback_data": f"ctl|{run_id}|cancel"}],
        ]
    }


def _signal_ffmpeg(sig: str) -> int:
    """Послать сигнал ffmpeg-детям бота: STOP/CONT/TERM."""
    try:
        result = subprocess.run(
            ["pkill", f"-{sig}", "-P", str(os.getpid()), "-f", "ffmpeg"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        return 0 if result.returncode != 0 else 1
    except (OSError, subprocess.SubprocessError):
        return 0


class JobCancelled(RuntimeError):
    """Raised when the user asked to stop the running job."""

# Telegram polling must never wait for ffmpeg: one heavy job at a time runs in a
# background thread, so buttons and messages keep being accepted meanwhile.
# Задания встают в очередь (а не висят молча на семафоре): человек сразу видит,
# что бот занят и каким по счёту будет его запрос.
JOB_QUEUE: "queue.Queue[tuple]" = queue.Queue()
JOB_ACTIVE = threading.Event()
_WORKER_LOCK = threading.Lock()
_WORKER_STARTED = False
FFMPEG_TIMEOUT = 1800


def send_video_smart(
    bot,
    chat_id: int,
    path: Path,
    caption: str,
    has_audio: bool = True,
    reply_markup: dict | None = None,
    policy: str = "split",
    ffmpeg_path: str = "ffmpeg",
    ffprobe_path: str = "ffprobe",
) -> None:
    """Send a video that may exceed the Telegram limit.

    ``policy="split"`` cuts the clip into copy-split parts, so a 1080p clip stays
    1080p; ``policy="compress"`` keeps the old behaviour and crushes it into the
    limit. Compression stays as the fallback when splitting is impossible.
    """
    from .cut import TELEGRAM_LIMIT_BYTES, shrink_to_fit, split_for_telegram

    path = Path(path)
    size = path.stat().st_size
    if size <= TELEGRAM_LIMIT_BYTES:
        bot.send_video(chat_id, path, caption, reply_markup=reply_markup)
        return

    if policy != "compress":
        try:
            parts = split_for_telegram(
                path,
                path.parent,
                ffmpeg_path=ffmpeg_path,
                ffprobe_path=ffprobe_path,
                timeout=FFMPEG_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001 — splitting is an optimisation
            log.warning("Разрезать без пересжатия не вышло (%s) — сжимаю", exc)
            parts = [path]
        if len(parts) > 1:
            bot.send_message(
                chat_id,
                f"Клип {size / 1048576:.0f} МБ — больше лимита Telegram. Отправляю "
                f"{len(parts)} частями без пересжатия, качество не теряется.",
            )
            for index, part in enumerate(parts, 1):
                bot.send_video(
                    chat_id,
                    part,
                    f"{caption} · часть {index}/{len(parts)}",
                    reply_markup=reply_markup if index == len(parts) else None,
                )
            return

    bot.send_message(
        chat_id,
        f"Файл {size / 1048576:.0f} МБ — больше лимита Telegram, сжимаю до 45 МБ...",
    )
    shrunk = shrink_to_fit(
        path,
        path.with_name(path.stem + "_small.mp4"),
        limit_bytes=TELEGRAM_LIMIT_BYTES,
        has_audio=has_audio,
        ffmpeg_path=ffmpeg_path,
        timeout=FFMPEG_TIMEOUT,
    )
    bot.send_video(chat_id, shrunk, caption + " · сжато под лимит", reply_markup=reply_markup)


def _worker_loop() -> None:
    while True:
        fn, args = JOB_QUEUE.get()
        JOB_ACTIVE.set()
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 — a failed job must not kill the thread
            log.exception("Сбой фонового задания")
        finally:
            JOB_ACTIVE.clear()
            JOB_QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER_STARTED
    with _WORKER_LOCK:
        if not _WORKER_STARTED:
            threading.Thread(target=_worker_loop, name="clipper-worker", daemon=True).start()
            _WORKER_STARTED = True


def _busy_target(args: tuple) -> tuple[object, int] | None:
    """(bot, chat_id) из аргументов handle_message/handle_callback, если это запрос из чата."""
    if len(args) < 3:
        return None
    bot, item = args[0], args[2]
    if not isinstance(item, dict):
        return None
    chat = (item.get("chat") or {}).get("id")
    if not chat and isinstance(item.get("message"), dict):
        chat = (item["message"].get("chat") or {}).get("id")
    if not chat or not hasattr(bot, "send_message"):
        return None
    return bot, int(chat)


def run_in_worker(fn, *args) -> None:
    """Задание в общую очередь: одна нарезка за раз, следующие ждут и знают своё место."""
    ahead = JOB_QUEUE.qsize() + (1 if JOB_ACTIVE.is_set() else 0)
    _ensure_worker()
    JOB_QUEUE.put((fn, args))
    if ahead:
        target = _busy_target(args)
        if target is not None:
            bot, chat_id = target
            try:
                bot.send_message(
                    chat_id,
                    f"⏳ Сейчас идёт другой ролик, твой запрос в очереди — {ahead + 1}-й. "
                    "Начну его сам, как освобожусь.",
                )
            except Exception:  # noqa: BLE001 — уведомление не должно ронять приём
                log.warning("Не смог сообщить об очереди", exc_info=True)


def recut_keyboard(
    job_key: str,
    vertical: bool = False,
    layout: str = "crop",
    allow_recut: bool = True,
) -> dict:
    """Buttons under the clip: other useful variants of the same fragment."""
    row: list[dict] = []
    if vertical:
        # Already vertical: offer the other framing, nothing else.
        if layout == "blur":
            row.append({"text": "📱 9:16 без размытия", "callback_data": f"vert:{job_key}"})
        else:
            row.append({"text": "📱 9:16 + размытый фон", "callback_data": f"vertblur:{job_key}"})
    else:
        if allow_recut:
            row.append(
                {"text": "⚡ Без перекодирования (быстро)", "callback_data": f"recut:{job_key}"}
            )
        row.append({"text": "📱 Вертикально 9:16", "callback_data": f"vert:{job_key}"})
        row.append(
            {"text": "📱 Вертикально + размытый фон", "callback_data": f"vertblur:{job_key}"}
        )
    return {"inline_keyboard": [row]}


def clip_for_bot(
    source: str,
    segments: list[Segment],
    fast: bool,
    cfg: Config,
    vertical: bool = False,
    layout: str = "crop",
    progress: "Callable[[str, float | None, str], None] | None" = None,
    horizontal: float = 0.5,
    pause_event=None,
) -> tuple[list, dict]:
    """Cut for the bot and keep the source file so a re-cut is instant.

    The CLI removes the download after cutting; the bot must not, otherwise the
    "без перекодирования" button would have to download everything again.
    """
    from .cut import cut_segment, pick_vertical_size, vertical_name
    from .segments import clip_filename
    from .source import (
        fit_segments_to_source,
        prepare_source,
        shift_segments,
        validate_against_source,
    )

    src = prepare_source(
        source,
        cfg,
        segments=[(s.start, s.end) for s in segments],
        keep_source=True,
        cancel_event=STOP_REQUESTED,
        progress=progress,
        pause_event=pause_event,
    )
    segments = resolve_open_ends_after_download(segments, src)
    whole = not segments
    if whole:
        if src.info.duration <= 0:
            raise ValueError("не удалось определить длительность ролика")
        segments = [Segment(0.0, floor_ms(src.info.duration))]
    segments = fit_segments_to_source(segments, src)
    shifted = shift_segments(segments, src.offset)
    validate_against_source(shifted, src)

    out_dir = Path(cfg.output_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    if whole and not vertical:
        # Whole video, no re-encoding needed: remux, seconds even for long files.
        from .cut import copy_whole

        result = copy_whole(
            str(src.path),
            out_dir
            / clip_filename(src.title, source, segments[0], span="весь ролик"),
            ffmpeg_path=cfg.ffmpeg_path,
            timeout=FFMPEG_TIMEOUT,
        )
        result.segment = segments[0]
        return [result], {
            "height": src.info.height,
            "vertical": False,
            "layout": "crop",
            "path": str(src.path),
            "segments": [{"start": 0.0, "end": segments[0].end}],
            "shown": [{"start": 0.0, "end": segments[0].end}],
            "has_audio": src.info.has_audio,
            "source": source,
            "title": src.title,
            "whole": True,
        }

    results = []
    total = len(shifted)
    for i, seg in enumerate(shifted):
        if STOP_REQUESTED.is_set():
            raise JobCancelled("остановлено пользователем")
        shown = segments[i] if i < len(segments) else seg

        def clip_progress(
            stage: str, fraction: float | None, detail: str, _i: int = i, _total: int = total
        ) -> None:
            if progress is not None:
                progress(stage, fraction, f"клип {_i + 1}/{_total}")

        result = cut_segment(
            str(src.path),
            out_dir
            / vertical_name(
                clip_filename(src.title, source, shown), vertical, layout, horizontal
            ),
            seg,
            fast=fast,
            ffmpeg_path=cfg.ffmpeg_path,
            has_audio=src.info.has_audio,
            vertical=vertical,
            layout=layout,
            vertical_size=pick_vertical_size(
                src.info.height, cfg.vertical_width, cfg.vertical_height
            ),
            timeout=FFMPEG_TIMEOUT,
            progress=clip_progress,
            horizontal=horizontal,
        )
        result.segment = shown
        results.append(result)
    job = {
        "whole": whole,
        "height": src.info.height,
        "vertical": vertical,
        "layout": layout,
        "horizontal": horizontal,
        "path": str(src.path),
        "segments": [{"start": s.start, "end": s.end} for s in shifted],
        "shown": [{"start": s.start, "end": s.end} for s in segments],
        "has_audio": src.info.has_audio,
        "source": source,
        "title": src.title,
    }
    return results, job


def parse_request(text: str) -> Request | None:
    r"""Extract the link, its timecode ranges and the mode flags from a message.

    Ranges are written as ``НАЧАЛО-КОНЕЦ`` or ``НАЧАЛО=ДЛИТЕЛЬНОСТЬ`` and chained
    with ``;``. Inside a timecode any of ``: , . \ /`` may separate the parts, and
    a bare pair of timecodes (``0:10 0:20``) still means start and end.
    """
    if not text:
        return None
    raw = text.strip()
    url_match = URL_RE.search(raw)
    if not url_match:
        return None
    source = url_match.group(0).rstrip(".,)")
    rest = raw.replace(url_match.group(0), " ")

    segments, fast, vertical, layout = parse_flags_and_segments(rest)
    return Request(
        source=source,
        segments=segments,
        fast=fast,
        vertical=vertical,
        layout=layout,
        horizontal=parse_horizontal(rest),
    )


def parse_horizontal(text: str) -> float:
    """«сместить 30», «окно 70%», «кроп 25» — положение окна 9:16 в процентах."""
    match = re.search(r"(?:сместить|смести|окно|кроп)\s*(\d{1,3})\s*%?", text, re.IGNORECASE)
    if not match:
        return 0.5
    value = min(100, max(0, int(match.group(1))))
    return value / 100


def parse_flags_and_segments(rest: str) -> tuple[list[Segment], bool, bool, str]:
    """Timecodes and mode words from message text, with the link already removed."""
    fast = bool(re.search(r"\b(fast|быстро|быстрый)\b", rest, re.IGNORECASE))
    vertical = bool(
        re.search(r"\b(vertical|вертикаль\w*|9\s*[:xх]\s*16|шортс\w*|reels?)\b", rest, re.IGNORECASE)
    )
    layout = "blur" if re.search(r"\b(blur|размыт\w*|фон)\b", rest, re.IGNORECASE) else "crop"

    # Drop the flag words so "1:12 fast" cannot turn into a timecode pair.
    body = re.sub(
        r"\b(fast|быстро|быстрый|vertical|вертикаль\w*|blur|размыт\w*|фон|шортс\w*|reels?)\b|9\s*[:xх]\s*16",
        " ",
        rest,
        flags=re.IGNORECASE,
    )
    return segments_from_text(body), fast, vertical, layout


def _plural(count: int, one: str, few: str, many: str) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def source_link_html(source: str, start: float | None = None) -> str:
    """Ссылка «#источник» в подписи: на ролик, с таймкодом отрезка, если он есть."""
    url = str(source or "").strip()
    href = url
    if start is not None:
        try:
            sec = int(float(start))
        except (TypeError, ValueError):
            sec = 0
        if sec > 0:
            low = url.lower()
            if "youtu.be/" in low or "youtube.com/" in low:
                href = f"{url}&t={sec}" if "?" in url else f"{url}?t={sec}"
            else:
                href = f"{url}#t={sec}"
    return f'<a href="{html_lib.escape(href, quote=True)}">#источник</a>'


def clip_caption(title: str, source: str, segment: Segment, duration: float) -> str:
    """HTML-подпись: «Название - #источник - <00:00:00–00:00:12> - 12.08 с»."""
    name = (title or "").strip() or "видео"
    if len(name) > 70:
        name = name[:69].rstrip() + "…"
    label = html_lib.escape(str(segment.label))
    return (f"{html_lib.escape(name)} - {source_link_html(source, segment.start)} - "
            f"&lt;{label}&gt; - {duration:.2f} с")


# Rough speed model, calibrated on the real runs of this bot (720p, SOCKS proxy):
# an accurate cut costs ~0.65 s of CPU per second of video plus ~0.45 s of
# download, a copy cut ~0.26 s. The answer is a range, never a promise.
ENCODE_RATE = {"accurate": 0.65, "fast": 0.26}
DOWNLOAD_RATE = 0.45
ESTIMATE_OVERHEAD = 15.0


def estimate_seconds(request: "Request") -> tuple[float, float] | None:
    """Low and high estimate for the whole job, or None when it is unknowable."""
    if has_open_ends(request.segments):
        return None  # конец «до конца ролика» узнается только после загрузки
    total = sum(seg.duration for seg in request.segments)
    if total <= 0:
        return None
    per_second = ENCODE_RATE["fast" if request.fast else "accurate"] + DOWNLOAD_RATE
    if request.vertical:
        per_second *= 1.25
    if request.layout == "blur":
        per_second *= 1.15
    work = ESTIMATE_OVERHEAD + total * per_second
    return work * 0.65, work * 1.8


def describe_request(
    request: "Request", limit: int = 8, duration: float = 0.0, title: str = ""
) -> str:
    """Repeat the parsed request back, so a misread timecode is visible at once."""
    from .timecode import human_duration, human_timecode

    modes = [
        name
        for name, enabled in (
            ("без перекодирования", request.fast),
            ("вертикально 9:16", request.vertical),
            ("размытый фон", request.vertical and request.layout == "blur"),
        )
        if enabled
    ]
    if request.vertical and abs(request.horizontal - 0.5) > 0.01:
        modes.append(f"окно {request.horizontal * 100:.0f}%")
    mode_text = f", режим: {', '.join(modes)}" if modes else ", режим: точный"
    if not request.segments:
        return (
            f"Таймкодов нет — беру ролик целиком{mode_text}.\n"
            f"Качаю, это может занять пару минут..."
        )
    count = len(request.segments)
    lines = [f"Понял так — {count} {_plural(count, 'отрезок', 'отрезка', 'отрезков')}{mode_text}:"]
    if duration > 0:
        name = f"«{title.strip()}»" if title.strip() else "ролик"
        lines.append(f"{name} длится {human_duration(duration)}")
    for index, seg in enumerate(request.segments[:limit], 1):
        number = f"{index}. " if count > 1 else ""
        if is_open_end(seg):
            lines.append(f"{number}{human_timecode(seg.start)} – до конца ролика")
            continue
        lines.append(
            f"{number}{human_timecode(seg.start)}–{human_timecode(seg.end)} "
            f"({seg.duration:g} с)"
        )
    if count > limit:
        lines.append(f"...и ещё {count - limit}")
    estimate = estimate_seconds(request)
    if estimate is not None:
        low, high = estimate
        lines.append(
            f"Ожидаю примерно {human_duration(low)} – {human_duration(high)} "
            f"(оценка по прошлым запускам)"
        )
    lines.append("Режу...")
    return "\n".join(lines)


# Bots may download at most 20 MB through the Bot API; keep a margin.
MAX_BOT_DOWNLOAD = 19 * 1024 * 1024
ATTACHMENT_KEYS = ("video", "video_note", "animation", "document", "audio")


def attachment_item(message: dict) -> dict | None:
    """The media the user attached to this message, if any."""
    for key in ATTACHMENT_KEYS:
        item = message.get(key)
        if isinstance(item, dict) and item.get("file_id"):
            return item
    return None


def attachment_name(item: dict, fallback: str = "video") -> str:
    name = str(item.get("file_name") or "").strip()
    if name:
        return Path(name).name
    mime = str(item.get("mime_type") or "")
    ext = ".mp4"
    if "quicktime" in mime:
        ext = ".mov"
    elif "webm" in mime:
        ext = ".webm"
    elif "matroska" in mime:
        ext = ".mkv"
    elif "audio" in mime:
        ext = ".m4a"
    unique = str(item.get("file_unique_id") or uuid.uuid4().hex)[:8]
    return f"{fallback}-{unique}{ext}"


def request_from_attachment(bot, cfg: Config, chat_id: int, item: dict, caption: str):
    """Download a video the user sent and turn it into a request."""
    size = int(item.get("file_size") or 0)
    if size > MAX_BOT_DOWNLOAD:
        bot.send_message(
            chat_id,
            f"Файл {size / 1048576:.0f} МБ — Telegram не отдаёт ботам файлы больше 20 МБ, "
            f"поэтому скачать его я не могу.\n"
            f"Загрузи этот файл в веб-интерфейсе — там лимит 4 ГБ: {gui_url(cfg)}",
        )
        return None

    name = attachment_name(item)
    bot.send_message(chat_id, f"Скачиваю «{name}» ({size / 1048576:.1f} МБ)...")
    try:
        info = bot.get_file(item["file_id"])
        file_path = info.get("file_path")
        if not file_path:
            raise TelegramError("Telegram не вернул путь к файлу")
        target = Path(cfg.cache_dir).expanduser() / f"upload-{uuid.uuid4().hex[:8]}-{name}"
        bot.download_file(file_path, target)
    except Exception as exc:  # noqa: BLE001 — the chat is the error channel
        log.exception("Не удалось скачать вложение")
        bot.send_message(chat_id, f"Не смог скачать файл: {exc}")
        return None

    segments, fast, vertical, layout = parse_flags_and_segments(caption or "")
    return Request(
        source=str(target), segments=segments, fast=fast, vertical=vertical, layout=layout
    )


RETRY_DELAY_MINUTES = 15.0
RETRY_AT: dict[int, float] = {}
_RETRY_TIMERS: dict[int, threading.Timer] = {}


def schedule_retry(
    bot, cfg: Config, chat_id: int, text: str, delay_minutes: float = RETRY_DELAY_MINUTES
) -> float:
    """Repeat the same request later: a YouTube bot-check usually clears by itself."""
    return schedule_retry_at(bot, cfg, chat_id, text, time.time() + delay_minutes * 60)


def schedule_retry_at(bot, cfg: Config, chat_id: int, text: str, due: float) -> float:
    """Same as :func:`schedule_retry`, but at an explicit timestamp."""
    cancel_retry(chat_id)
    RETRY_AT[chat_id] = due

    def _fire() -> None:
        RETRY_AT.pop(chat_id, None)
        _RETRY_TIMERS.pop(chat_id, None)
        run_in_worker(handle_message, bot, cfg, {"chat": {"id": chat_id}, "text": text})

    timer = threading.Timer(max(1.0, due - time.time()), _fire)
    timer.daemon = True
    _RETRY_TIMERS[chat_id] = timer
    timer.start()
    return due


def cancel_retry(chat_id: int) -> bool:
    """Drop a pending retry (used by /stop and /new)."""
    RETRY_AT.pop(chat_id, None)
    timer = _RETRY_TIMERS.pop(chat_id, None)
    if timer is not None:
        timer.cancel()
        return True
    return False


PROGRESS_MIN_INTERVAL = 8.0
PROGRESS_HEARTBEAT = 10.0


class ProgressReporter:
    """One chat message that is edited as the job advances.

    Two sources feed it: real progress from yt-dlp/ffmpeg, and a heartbeat
    thread. The heartbeat is not a luxury: a section download is executed by
    yt-dlp through ffmpeg, which reports nothing, so without it the chat stays
    silent for minutes while the job is happily working.
    """

    def __init__(
        self,
        bot,
        chat_id: int,
        min_interval: float | None = None,
        heartbeat: float | None = None,
        run_id: str | None = None,
    ):
        self.bot = bot
        self.chat_id = chat_id
        self.run_id = run_id
        self.paused = False
        self.min_interval = PROGRESS_MIN_INTERVAL if min_interval is None else min_interval
        self.heartbeat = PROGRESS_HEARTBEAT if heartbeat is None else heartbeat
        self.message_id: int | None = None
        self._last_at = 0.0
        self._last_text = ""
        self._last_fraction: float | None = None
        self._stage = ""
        self._fraction: float | None = None
        self._detail = ""
        self._started_at = time.monotonic()
        self._stage_started = time.monotonic()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def render(stage: str, fraction: float | None, detail: str, paused: bool = False) -> str:
        icon = {"download": "📥", "encode": "🎬", "wait": "⏳"}.get(stage, "⏳")
        head = {"download": "Скачиваю", "encode": "Кодирую", "wait": "Жду"}.get(
            stage, stage or "Работаю"
        )
        parts = [f"{icon} {head}"]
        if fraction is not None:
            parts.append(f"{_bar(fraction * 100)} {fraction * 100:.0f}%")
        if detail:
            parts.append(detail)
        text = " · ".join(parts)
        if paused:
            text += "\n⏸ Пауза"
        return text

    def _markup(self) -> dict | None:
        return control_keyboard(self.run_id) if self.run_id else None

    def _text(self) -> str:
        text = self.render(self._stage, self._fraction, self._detail, paused=self.paused)
        elapsed = time.monotonic() - self._started_at
        if elapsed >= self.heartbeat:
            text += f" · уже {human_duration(elapsed)}"
        # сколько ещё ждать: по доле и времени, прошедшему с начала этапа
        fraction = self._fraction
        if fraction is not None and 0.02 <= fraction < 0.98:
            stage_elapsed = time.monotonic() - self._stage_started
            if stage_elapsed >= 3:
                left = stage_elapsed * (1 - fraction) / fraction
                text += (" · осталось меньше минуты" if left < 60
                         else f" · осталось ≈ {human_duration(left)}")
        return text

    def _send(self, text: str) -> bool:
        try:
            result = self.bot.send_message(self.chat_id, text, reply_markup=self._markup())
        except Exception:  # noqa: BLE001 — status must never break the job
            return False
        self.message_id = result.get("message_id") if isinstance(result, dict) else None
        self._last_at, self._last_text = time.monotonic(), text
        return True

    def start(self, stage: str = "", detail: str = "") -> None:
        """Post the first status message and keep it ticking."""
        self._stage, self._detail = stage, detail
        self._send(self._text())
        self._thread = threading.Thread(target=self._beat, daemon=True, name="progress")
        self._thread.start()

    def _beat(self) -> None:
        while not self._stop.wait(self.heartbeat):
            self._edit(force=True)

    def _edit(self, force: bool) -> None:
        if self.message_id is None or self._stop.is_set():
            return
        text = self._text()
        if text == self._last_text:
            return
        if not force and time.monotonic() - self._last_at < self.min_interval:
            return
        self._last_at, self._last_text = time.monotonic(), text
        try:
            self.bot.edit_message_text(self.chat_id, self.message_id, text, reply_markup=self._markup())
        except Exception:  # noqa: BLE001
            pass

    def update(self, stage: str, fraction: float | None = None, detail: str = "") -> None:
        if stage != self._stage:
            self._stage_started = time.monotonic()
        self._stage, self._fraction, self._detail = stage, fraction, detail
        if self._stop.is_set():
            return
        if self.message_id is None:
            self._send(self._text())
            self._last_fraction = fraction
            return
        # Первый процент показываем сразу, дальше — не чаще min_interval,
        # иначе Telegram отвечает «message is not modified».
        first_fraction = self._last_fraction is None and fraction is not None
        self._edit(force=first_fraction or (fraction is not None and fraction >= 0.999))
        self._last_fraction = fraction

    def finish(self, text: str = "✅ Готово") -> None:
        self._stop.set()
        self.paused = False
        PAUSE_REQUESTED.clear()
        if self.run_id and CURRENT_RUN.get("id") == self.run_id:
            CURRENT_RUN.update({"id": None, "reporter": None})
        if self.message_id is None:
            self._send(text)
        elif text != self._last_text:
            self._last_text = text
            try:
                self.bot.edit_message_text(self.chat_id, self.message_id, text, reply_markup=CLEAR_MARKUP)
            except Exception:  # noqa: BLE001
                pass


def segments_from_text(body: str) -> list[Segment]:
    """Pull ranges out of free text without ever guessing at a number."""

    def _timecode(token: str) -> float | None:
        if not token or not _TC_CHARS_RE.match(token) or not any(c.isdigit() for c in token):
            return None
        try:
            return _num(token)
        except ValueError:
            return None

    segments: list[Segment] = []
    pending: list[float] = []
    for token in re.split(r"[\s;]+", body):
        token = token.strip().strip("()[]{}")
        if not token:
            continue
        if "=" in token or "-" in token:
            try:
                segments.append(parse_range_spec(token))
            except ValueError:
                continue
            continue
        value = _timecode(token)
        if value is None:
            continue
        pending.append(value)
        if len(pending) == 2:
            segments.append(Segment(pending[0], pending[1]))
            pending = []
    return segments


def _num(token: str) -> float:
    from .timecode import parse_timecode

    return parse_timecode(token)


def split_long(text: str, limit: int = 3800) -> list[str]:
    """Telegram caps a message at 4096 characters."""
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > 0 else limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


def stop_current_job(bot, chat_id: int) -> None:
    """Kill the running encoder / abort the download and report it."""
    STOP_REQUESTED.set()
    killed = 0
    try:
        # ffmpeg is a child of this process; yt-dlp aborts itself via the
        # progress hook that watches STOP_REQUESTED.
        result = subprocess.run(
            ["pkill", "-P", str(os.getpid()), "-f", "ffmpeg"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        killed = 0 if result.returncode != 0 else 1
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - env specific
        pass
    log.info("Остановка задания по /stop (ffmpeg: %s)", "убит" if killed else "не запущен")
    bot.send_message(
        chat_id,
        "Останавливаю: кодирование прервано, загрузка оборвётся на ближайшем шаге. "
        "Повторить потом — /resume.",
    )


def handle_message(bot, cfg: Config, message: dict, clipper=None) -> None:
    """One incoming message → reply, clips, cleanup."""
    chat_id = int(message.get("chat", {}).get("id", 0))
    text = (message.get("text") or "").strip()
    caption = (message.get("caption") or "").strip()
    media = attachment_item(message)
    if not chat_id or (not text and not caption and media is None):
        return

    if cfg.telegram_chat_ids and chat_id not in cfg.telegram_chat_ids:
        log.warning("Отклонено сообщение от чужого chat_id: %s", chat_id)
        return

    apply_retention_override(cfg)
    command = text.split()[0].lower() if text.startswith("/") else ""
    if command in {"/start", "/help"}:
        bot.send_message(chat_id, HELP.format(minutes=cfg.retention_minutes))
        return
    if command in ("/info", "/форматы"):
        memo = build_info(cfg)
        try:
            bot.send_message(chat_id, memo, parse_mode="HTML")
        except TelegramError as exc:
            # разметка не прошла (старый клиент, битый тег) — не оставляем человека без памятки
            log.warning("HTML-памятка не отправилась (%s), отправляю текстом", exc)
            for chunk in split_long(info_plain(cfg)):
                bot.send_message(chat_id, chunk)
        return
    if command == "/id":
        bot.send_message(chat_id, f"chat_id: {chat_id}")
        return
    if command == "/status":
        bot.send_message(chat_id, build_status(cfg, chat_id))
        return
    if command == "/time":
        from .timecode import parse_retention

        argument = text[len(text.split()[0]) :].strip()
        if not argument:
            bot.send_message(
                chat_id,
                f"Храню файлы {format_retention(cfg.retention_minutes)} после последнего "
                f"использования.\n"
                f"Изменить: /time 45, /time 1:30, /time 2ч. Максимум 168 ч.",
            )
            return
        try:
            minutes = parse_retention(argument)
        except ValueError as exc:
            bot.send_message(
                chat_id,
                f"{exc}.\nПримеры: /time 45 — минут, /time 1:30 — час тридцать, /time 2ч.",
            )
            return
        was = cfg.retention_minutes
        try:
            cfg.set_retention(minutes)
        except OSError:
            pass
        bot.send_message(
            chat_id,
            f"Принял: храню файлы {format_retention(minutes)} после последнего "
            f"использования (было {format_retention(was)}).\n"
            f"Действует и для бота, и для веб-интерфейса.",
        )
        return
    if command == "/stop":
        stop_current_job(bot, chat_id)
        if cancel_retry(chat_id):
            bot.send_message(chat_id, "Отложенный повтор отменил.")
        return
    if command == "/resume":
        request = LAST_REQUESTS.get(chat_id)
        if request is None:
            bot.send_message(chat_id, "Нечего повторять — пришли ссылку и таймкоды.")
            return
        bot.send_message(chat_id, "Повторяю последний запрос...")
        STOP_REQUESTED.clear()
        tail = " ".join(f"{s.start:.0f}-{s.end:.0f}" for s in request.segments)
        flags = " ".join(
            flag
            for flag, enabled in (
                ("fast", request.fast),
                ("вертикально", request.vertical),
                ("размытый фон", request.layout == "blur"),
            )
            if enabled
        )
        text = " ".join(part for part in (request.source, tail, flags) if part)
        run_in_worker(handle_message, bot, cfg, {"chat": {"id": chat_id}, "text": text})
        return
    if command == "/new":
        LAST_REQUESTS.pop(chat_id, None)
        JOBS.clear()
        STOP_REQUESTED.clear()
        cancel_retry(chat_id)
        result = sweep([cfg.cache_dir, Path(cfg.output_dir)], minutes=0)
        bot.send_message(
            chat_id,
            f"Начали с чистого листа: забыл последний запрос, удалил {result.count} файл(ов) "
            f"({result.freed_bytes / 1048576:.1f} МБ).",
        )
        return
    if command == "/clean":
        JOBS.clear()
        result = sweep([cfg.cache_dir, Path(cfg.output_dir)], minutes=0)
        bot.send_message(
            chat_id, f"Удалено {result.count} файл(ов), {result.freed_bytes / 1048576:.1f} МБ"
        )
        return

    if media is not None:
        request = request_from_attachment(bot, cfg, chat_id, media, caption or text)
        if request is None:
            return
    else:
        request = parse_request(text)
        if request is None:
            bot.send_message(
                chat_id,
                "Не вижу ссылки. Пришли ссылку и таймкоды, например:\n"
                "https://youtu.be/ID 0:10-0:20\n\n"
                "Или отправь видео файлом (до 20 МБ) — таймкоды можно написать в подписи.",
            )
            return
    if not request.segments:
        bot.send_message(chat_id, "Таймкодов нет — пришлю ролик целиком.")
    else:
        # отклик сразу: сбор метаданных через прокси иногда думает несколько секунд
        bot.send_message(chat_id, "📥 Принял, смотрю ссылку…")

    # Metadata before the download: a wrong end time on a long video used to cost
    # minutes of transfer before the error appeared.
    meta: dict = {}
    if request.segments and is_url(request.source):
        meta = fetch_metadata(request.source, cfg)
    duration = float(meta.get("duration") or 0.0)
    title = str(meta.get("title") or "")
    if request.segments and has_open_ends(request.segments):
        # «20-*»: конец — конец ролика; для файла длительность даёт ffprobe
        try:
            if duration <= 0 and not is_url(request.source):
                from .probe import probe_media

                duration = probe_media(request.source, cfg.ffprobe_path).duration
            request.segments = resolve_open_ends(request.segments, duration)
        except (ValueError, OSError) as exc:
            # Метаданные не всегда отдают длительность (Shorts, бот-чек) — ничего
            # страшного: конец подставится по уже скачанному файлу.
            log.info("Длительность заранее неизвестна (%s), конец определю после загрузки", exc)
    if duration and request.segments:
        over = [
            seg for seg in request.segments if not is_open_end(seg) and seg.end > duration + 0.5
        ]
        if over:
            seg = over[0]

            name = f"«{title.strip()}»" if title.strip() else "ролик"
            bot.send_message(
                chat_id,
                f"Не режу: отрезок {human_timecode(seg.start)}–{human_timecode(seg.end)} "
                f"выходит за конец ролика.\n{name} длится {human_duration(duration)}. "
                f"Поправь таймкод и пришли снова.",
            )
            return

    LAST_REQUESTS[chat_id] = request
    STOP_REQUESTED.clear()
    PAUSE_REQUESTED.clear()
    bot.send_message(chat_id, describe_request(request, duration=duration, title=title))
    bot.send_chat_action(chat_id, "record_video")
    run_id = uuid.uuid4().hex[:8]
    CURRENT_RUN.update({"id": run_id, "chat": chat_id, "reporter": None})
    reporter = ProgressReporter(bot, chat_id, run_id=run_id)
    CURRENT_RUN["reporter"] = reporter
    reporter.start("download", "готовлю источник")

    job: dict | None = None
    try:
        if clipper is not None:
            try:
                results = clipper(
                    request.source,
                    request.segments,
                    request.fast,
                    cfg,
                    progress=reporter.update,
                    vertical=request.vertical,
                    layout=request.layout,
                    horizontal=request.horizontal,
                )
            except TypeError:  # a clipper that does not know these arguments
                try:
                    results = clipper(
                        request.source,
                        request.segments,
                        request.fast,
                        cfg,
                        progress=reporter.update,
                        vertical=request.vertical,
                        layout=request.layout,
                    )
                except TypeError:
                    results = clipper(
                        request.source,
                        request.segments,
                        request.fast,
                        cfg,
                        progress=reporter.update,
                    )
        else:
            results, job = clip_for_bot(
                request.source,
                request.segments,
                request.fast,
                cfg,
                vertical=request.vertical,
                layout=request.layout,
                progress=reporter.update,
                horizontal=request.horizontal,
                pause_event=PAUSE_REQUESTED,
            )
    except JobCancelled:
        reporter.finish("⛔️ Остановлено")
        bot.send_message(chat_id, "Остановлено. Повторить — /resume.")
        return
    except Exception as exc:  # noqa: BLE001 — the chat is the error channel
        if STOP_REQUESTED.is_set():
            reporter.finish("⛔️ Остановлено")
            bot.send_message(chat_id, "Остановлено. Повторить — /resume.")
            return
        log.exception("Ошибка нарезки")
        if isinstance(exc, ChallengeCooldown):
            reporter.finish("⏸ Пауза из-за бот-чека")
            due = schedule_retry_at(bot, cfg, chat_id, text, exc.until)
            bot.send_message(
                chat_id,
                f"{params_summary(request.source, request.segments, request.fast, request.vertical, request.layout)}"
                f"\n\n{exc}\nПовторю сам в {time.strftime('%H:%M', time.localtime(due))}. "
                f"Отменить — /stop.",
            )
            return
        if is_bot_check(exc):
            due = schedule_retry_at(
                bot, cfg, chat_id, text, max(challenge_until(), time.time() + RETRY_DELAY_MINUTES * 60)
            )
            reporter.finish("⏳ YouTube просит подтверждение")
            bot.send_message(
                chat_id,
                f"{params_summary(request.source, request.segments, request.fast, request.vertical, request.layout)}"
                f"\n\nYouTube потребовал подтверждения, что клиент не бот. Это ограничение "
                f"этого IP, а не cookies.\n"
                f"Повторю тот же запрос сам в {time.strftime('%H:%M', time.localtime(due))} — "
                f"обычно к этому времени проходит. Отменить — /stop.",
            )
            return
        reporter.finish("⚠️ Ошибка")
        bot.send_message(
            chat_id,
            f"{params_summary(request.source, request.segments, request.fast, request.vertical, request.layout)}"
            f"\n\nОшибка: {exc}",
        )
        return
    reporter.finish("✅ Готово, отправляю...")
    if request.vertical:
        # запомним позицию окна для этого источника — её подхватит GUI и /resume
        from .storage import save_position

        save_position(cfg.vertical_map_path(), request.source, request.horizontal)

    job_key = ""
    if job is not None:
        job_key = uuid.uuid4().hex[:8]
        job["created"] = time.time()
        JOBS[job_key] = job

    for index, result in enumerate(results):
        caption = clip_caption(
            (job or {}).get("title", ""),
            (job or {}).get("source", request.source),
            result.segment,
            result.duration,
        )
        is_last = index == len(results) - 1
        markup = (
            recut_keyboard(
                job_key,
                vertical=request.vertical,
                layout=request.layout,
                allow_recut=not request.fast and not (job or {}).get("whole"),
            )
            if job_key and is_last
            else None
        )
        try:
            send_video_smart(
                bot,
                chat_id,
                Path(result.output_path),
                caption,
                has_audio=bool(job.get("has_audio", True)) if job else True,
                reply_markup=markup,
                policy=cfg.telegram_policy,
                ffmpeg_path=cfg.ffmpeg_path,
                ffprobe_path=cfg.ffprobe_path,
            )
        except TelegramError as exc:
            bot.send_message(chat_id, f"Не смог отправить видео: {exc}")

    bot.send_message(
        chat_id,
        f"Готово: {len(results)}. Файлы удалю через {cfg.retention_minutes} мин тишины "
        f"(или сразу — /clean).",
    )


def handle_control(bot, cfg: Config, callback: dict) -> None:
    """Кнопки ⏸/▶️/✖️ под прогрессом текущей нарезки.

    Вызывается синхронно из поллера, а не через очередь: иначе кнопка ждала бы
    конца той самой задачи, которую надо поставить на паузу.
    """
    data = str(callback.get("data") or "")
    parts = data.split("|")
    message = callback.get("message") or {}
    chat_id = int((message.get("chat") or {}).get("id") or 0)
    message_id = int(message.get("message_id") or 0)
    try:
        bot.call("answerCallbackQuery", {"callback_query_id": callback.get("id")})
    except TelegramError:
        pass
    if len(parts) != 3 or parts[0] != "ctl" or not chat_id:
        return
    if cfg.telegram_chat_ids and chat_id not in cfg.telegram_chat_ids:
        return
    run_id, action = parts[1], parts[2]
    if CURRENT_RUN.get("id") != run_id:
        if message_id:
            bot.edit_message_text(chat_id, message_id, "Эта задача уже завершилась.", reply_markup=CLEAR_MARKUP)
        return
    reporter: ProgressReporter | None = CURRENT_RUN.get("reporter")
    if action == "pause":
        PAUSE_REQUESTED.set()
        _signal_ffmpeg("STOP")
        if reporter is not None:
            reporter.paused = True
        if message_id:
            bot.edit_message_text(
                chat_id, message_id, "⏸ Пауза — «▶️ Продолжить» или «✖️ Отменить»",
                reply_markup=control_keyboard(run_id),
            )
    elif action == "resume":
        PAUSE_REQUESTED.clear()
        _signal_ffmpeg("CONT")
        if reporter is not None:
            reporter.paused = False
            reporter.update(reporter._stage, reporter._fraction, reporter._detail)
        if message_id:
            bot.edit_message_text(chat_id, message_id, "▶️ Продолжаю…",
                                  reply_markup=control_keyboard(run_id))
    elif action == "cancel":
        PAUSE_REQUESTED.clear()
        if reporter is not None:
            reporter.paused = False
        STOP_REQUESTED.set()
        _signal_ffmpeg("CONT")
        _signal_ffmpeg("TERM")
        if message_id:
            bot.edit_message_text(chat_id, message_id, "⛔ Останавливаю…", reply_markup=CLEAR_MARKUP)


def handle_callback(bot, cfg: Config, callback: dict) -> None:
    """Re-cut the same fragment with -c copy (the ⚡ button)."""
    from .cut import CutCancelled, cut_segment

    data = str(callback.get("data") or "")
    message = callback.get("message") or {}
    chat_id = int((message.get("chat") or {}).get("id") or 0)
    callback_id = callback.get("id")

    def answer(text: str) -> None:
        try:
            bot.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]})
        except TelegramError:
            pass

    if not chat_id or (cfg.telegram_chat_ids and chat_id not in cfg.telegram_chat_ids):
        return

    kind, _, key = data.partition(":")
    if kind not in {"recut", "vert", "vertblur"}:
        answer("Не понимаю команду")
        return
    fast = kind == "recut"
    vertical = kind in {"vert", "vertblur"}
    layout = "blur" if kind == "vertblur" else "crop"

    job = JOBS.get(key)
    if not job:
        answer("Это задание уже устарело — пришли ссылку заново")
        return
    source_path = Path(job["path"])
    if not source_path.is_file():
        answer("Исходник уже удалён — пришли ссылку заново")
        return

    total = sum(item["end"] - item["start"] for item in job["segments"])
    reporter: ProgressReporter | None = None
    if vertical:
        answer("Режу вертикально...")
        # Кодирование 9:16 идёт десятки секунд — показываем процент и «уже N с»,
        # иначе в чате висит одно обещание и непонятно, живой ли процесс.
        reporter = ProgressReporter(bot, chat_id)
        reporter.start("encode", f"{total:.0f} с видео")
    else:
        answer("Режу без перекодирования...")
        bot.send_message(chat_id, f"Режу без перекодирования: {total:.0f} с, это быстро.")
    bot.send_chat_action(chat_id, "record_video")

    from .cut import pick_vertical_size, vertical_name
    from .segments import Segment, clip_filename

    out_dir = Path(cfg.output_dir).expanduser()
    sent = 0
    total_clips = len(job["segments"])
    for i, raw in enumerate(job["segments"]):
        seg = Segment(raw["start"], raw["end"])
        shown_raw = job["shown"][i] if i < len(job["shown"]) else raw
        shown = Segment(shown_raw["start"], shown_raw["end"])
        def clip_progress(
            stage: str, fraction: float | None, detail: str, _index: int = i
        ) -> None:
            if reporter is not None:
                reporter.update(
                    "encode",
                    fraction,
                    f"клип {_index + 1}/{total_clips}" if total_clips > 1 else "",
                )

        try:
            result = cut_segment(
                str(source_path),
                out_dir
                / vertical_name(
                    clip_filename(
                        job.get("title"), job["source"], shown, suffix="" if vertical else "-fast"
                    ),
                    vertical,
                    layout,
                    float(job.get("horizontal", 0.5)),
                ),
                seg,
                fast=fast,
                ffmpeg_path=cfg.ffmpeg_path,
                has_audio=bool(job.get("has_audio", True)),
                vertical=vertical,
                layout=layout,
                vertical_size=pick_vertical_size(
                    job.get("height"), cfg.vertical_width, cfg.vertical_height
                ),
                timeout=FFMPEG_TIMEOUT,
                progress=clip_progress if reporter is not None else None,
                cancel=STOP_REQUESTED if reporter is not None else None,
                horizontal=float(job.get("horizontal", 0.5)),
            )
        except (JobCancelled, CutCancelled):
            if reporter is not None:
                reporter.finish("⛔️ Остановлено")
            return
        except Exception as exc:  # noqa: BLE001
            if reporter is not None:
                reporter.finish("⚠️ Ошибка")
                reporter = None
            bot.send_message(chat_id, f"Не смог перерезать: {exc}")
            continue
        try:
            send_video_smart(
                bot,
                chat_id,
                Path(result.output_path),
                clip_caption(job.get("title", ""), job.get("source", ""), shown, result.duration),
                has_audio=bool(job.get("has_audio", True)),
                policy=cfg.telegram_policy,
                ffmpeg_path=cfg.ffmpeg_path,
                ffprobe_path=cfg.ffprobe_path,
            )
            sent += 1
        except TelegramError as exc:
            bot.send_message(chat_id, f"Не смог отправить видео: {exc}")
    if reporter is not None:
        reporter.finish("✅ Готово" if sent else "⚠️ Не получилось")
    if sent:
        note = (
            "Готово без перекодирования. Границы могли сместиться к ключевому кадру; "
            "точный вариант остался в чате выше."
            if fast
            else "Готово: вертикальный кадр 1080x1920."
        )
        bot.send_message(chat_id, note)


def read_token(token_file: Path) -> str | None:
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def run_bot(config_path: str | None = None, token_file: Path | None = None) -> int:
    import os

    cfg = load_config(config_path)
    from .cli import setup_logging

    setup_logging(cfg.log_file)

    token = os.environ.get("VC_TELEGRAM_TOKEN") or read_token(token_file or cfg.telegram_token_file)
    if not token:
        log.error(
            "Нет токена бота. Положи его в %s (chmod 600) или задай VC_TELEGRAM_TOKEN.",
            cfg.telegram_token_file,
        )
        return 2

    bot = Telegram(token, proxy_url=cfg.proxy)
    me = bot.call("getMe")
    log.info("Бот @%s запущен, хранение %d мин", me.get("username"), cfg.retention_minutes)
    setup_menu(bot)
    print(f"video-clipper-bot: @{me.get('username')}, retention {cfg.retention_minutes} мин")

    offset: int | None = None
    last_sweep = 0.0
    while True:
        try:
            updates = bot.get_updates(offset)
        except TelegramError as exc:
            log.warning("Ошибка getUpdates: %s — пауза 5 с", exc)
            time.sleep(5)
            continue
        for update in updates:
            offset = int(update["update_id"]) + 1
            try:
                if update.get("callback_query"):
                    cb = update["callback_query"]
                    if str(cb.get("data") or "").startswith("ctl|"):
                        handle_control(bot, cfg, cb)
                    else:
                        run_in_worker(handle_callback, bot, cfg, cb)
                else:
                    msg = update.get("message") or {}
                    text = (msg.get("text") or "").strip()
                    if text.lower().split("@")[0] == "/stop":
                        # остановку выполняем сразу: в очереди она ждала бы ту самую задачу
                        handle_message(bot, cfg, msg)
                    else:
                        run_in_worker(handle_message, bot, cfg, msg)
            except Exception:  # noqa: BLE001 — one bad update must not kill the loop
                log.exception("Сбой обработки обновления")
        if time.time() - last_sweep > 60:
            sweep([cfg.cache_dir, Path(cfg.output_dir)], cfg.retention_minutes)
            cutoff = time.time() - cfg.retention_minutes * 60
            for key in [k for k, v in JOBS.items() if v.get("created", 0) < cutoff]:
                JOBS.pop(key, None)
            last_sweep = time.time()


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="video-clipper-bot",
        description="Telegram-бот video-clipper: ссылка + таймкоды → готовый ролик.",
    )
    parser.add_argument("--config", help="путь к config.json")
    parser.add_argument("--token-file", help="файл с токеном BotFather")
    args = parser.parse_args()
    try:
        return run_bot(config_path=args.config, token_file=Path(args.token_file) if args.token_file else None)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
