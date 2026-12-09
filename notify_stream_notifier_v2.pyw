# -*- coding: utf-8 -*-
"""
Stream Notifier v2

Локальный Windows notifier:
- слушает OBS WebSocket;
- при старте стрима отправляет уведомление в Telegram и Discord;
- опционально получает title/game с Twitch API;
- умеет стартовать с Windows;
- умеет сворачиваться в системный трей;
- автоматически переподключается к OBS;
- может запускать OBS вместе с notifier через ключ --launch-obs.
"""

import base64
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

try:
    import websocket
except ImportError:
    websocket = None

try:
    import pystray
    from PIL import Image, ImageDraw
except ImportError:
    pystray = None
    Image = None
    ImageDraw = None

try:
    import winreg
except ImportError:
    winreg = None


APP_NAME = "NotifyStreamNotifier"
APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
OUTPUT_EVENTS_SUBSCRIPTION = 64  # OBS_WEBSOCKET_OUTPUTS


DEFAULT_CONFIG = {
    "obs_host": "127.0.0.1",
    "obs_port": "4455",
    "obs_password": "",
    "auto_monitor": True,

    "start_with_windows": False,
    "start_in_tray": False,
    "close_to_tray": True,

    "obs_exe_path": "",

    "telegram_enabled": True,
    "telegram_bot_token": "",
    "telegram_chat_id": "",

    "discord_enabled": True,
    "discord_webhook_url": "",

    "twitch_enabled": False,
    "twitch_username": "",
    "twitch_client_id": "",
    "twitch_client_secret": "",

    "twitch_url": "",
    "vk_url": "",

    "message": (
        " Трансляция началась!\n\n"
        "✨ {title}\n"
        "🎮 {game}\n\n"
        "💜 Twitch: {twitch_url}\n"
        "🩵 VK: {vk_url}"
    )
}


def load_config():
    cfg = DEFAULT_CONFIG.copy()
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception:
            pass
    return cfg


def save_config_file(cfg):
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


def obs_auth(password, salt, challenge):
    secret = base64.b64encode(
        hashlib.sha256((password + salt).encode("utf-8")).digest()
    ).decode("utf-8")
    return base64.b64encode(
        hashlib.sha256((secret + challenge).encode("utf-8")).digest()
    ).decode("utf-8")


def request_json(url, method="GET", data=None, headers=None, timeout=12):
    headers = headers or {}
    body = None

    if data is not None:
        if isinstance(data, dict):
            body = urllib.parse.urlencode(data).encode("utf-8")
            headers = {**headers, "Content-Type": "application/x-www-form-urlencoded"}
        else:
            body = data

    req = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method=method
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        if not (200 <= resp.status < 300):
            raise RuntimeError(f"HTTP {resp.status}: {raw}")
        return json.loads(raw) if raw else {}


def http_post(url, payload, json_body=False, timeout=12):
    if json_body:
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
    else:
        data = urllib.parse.urlencode(payload).encode("utf-8")
        headers = {"Content-Type": "application/x-www-form-urlencoded"}

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        if not (200 <= resp.status < 300):
            raise RuntimeError(f"HTTP {resp.status}: {raw}")
        return raw


def send_telegram(token, chat_id, text):
    token = token.strip()
    chat_id = chat_id.strip()

    if not token:
        raise ValueError("Не указан Telegram Bot Token.")
    if not chat_id:
        raise ValueError("Не указан Telegram Chat ID / @channel.")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    return http_post(url, {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": "false"
    })


def send_discord(webhook_url, text):
    webhook_url = webhook_url.strip()
    if not webhook_url:
        raise ValueError("Не указан Discord Webhook URL.")
    return http_post(webhook_url, {"content": text}, json_body=True)


def twitch_app_token(client_id, client_secret):
    result = request_json(
        "https://id.twitch.tv/oauth2/token",
        method="POST",
        data={
            "client_id": client_id.strip(),
            "client_secret": client_secret.strip(),
            "grant_type": "client_credentials"
        }
    )
    token = result.get("access_token")
    if not token:
        raise RuntimeError("Twitch не вернул access_token.")
    return token


def twitch_get_channel_info(username, client_id, client_secret):
    username = username.strip().lower()
    client_id = client_id.strip()
    client_secret = client_secret.strip()

    if not username:
        raise ValueError("Не указан Twitch username.")
    if not client_id or not client_secret:
        raise ValueError("Не указаны Twitch Client ID / Client Secret.")

    token = twitch_app_token(client_id, client_secret)
    headers = {
        "Authorization": f"Bearer {token}",
        "Client-Id": client_id
    }

    users = request_json(
        "https://api.twitch.tv/helix/users?login=" + urllib.parse.quote(username),
        headers=headers
    )
    user_data = users.get("data") or []
    if not user_data:
        raise RuntimeError(f"Twitch-канал @{username} не найден.")

    broadcaster_id = user_data[0]["id"]

    channels = request_json(
        "https://api.twitch.tv/helix/channels?broadcaster_id=" +
        urllib.parse.quote(str(broadcaster_id)),
        headers=headers
    )
    channel_data = channels.get("data") or []
    if not channel_data:
        raise RuntimeError("Twitch не вернул данные канала.")

    ch = channel_data[0]
    return {
        "title": (ch.get("title") or "").strip(),
        "game": (ch.get("game_name") or "").strip(),
        "broadcaster_name": (ch.get("broadcaster_name") or username).strip(),
        "twitch_url": f"https://twitch.tv/{username}"
    }


def render_message(template, cfg, twitch_info=None):
    twitch_info = twitch_info or {}

    values = {
        "title": twitch_info.get("title") or "Стрим начался!",
        "game": twitch_info.get("game") or "Сейчас в эфире",
        "twitch_url": cfg.get("twitch_url", "").strip()
                      or twitch_info.get("twitch_url", "")
                      or f"https://twitch.tv/{cfg.get('twitch_username', '').strip()}",
        "vk_url": cfg.get("vk_url", "").strip(),
        "channel": twitch_info.get("broadcaster_name")
                   or cfg.get("twitch_username", "").strip(),
    }

    try:
        text = template.format(**values)
    except KeyError as e:
        raise ValueError(f"Неизвестный плейсхолдер: {{{e.args[0]}}}")

    # Убираем хвостовые пробелы и слишком много пустых строк.
    lines = [line.rstrip() for line in text.splitlines()]
    cleaned = []
    empty_count = 0
    for line in lines:
        if not line.strip():
            empty_count += 1
            if empty_count <= 1:
                cleaned.append("")
        else:
            empty_count = 0
            cleaned.append(line)

    return "\n".join(cleaned).strip()


def get_pythonw():
    exe = Path(sys.executable)
    if os.name == "nt":
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


def set_windows_startup(enabled):
    if os.name != "nt" or winreg is None:
        if enabled:
            raise RuntimeError("Автозапуск через реестр доступен только в Windows.")
        return

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        key_path,
        0,
        winreg.KEY_SET_VALUE
    ) as key:
        if enabled:
            command = f'"{get_pythonw()}" "{Path(__file__).resolve()}"'
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def find_obs_executable(configured=""):
    candidates = []

    if configured:
        candidates.append(Path(configured))

    if os.name == "nt":
        for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env_name)
            if base:
                candidates.append(
                    Path(base) / "obs-studio" / "bin" / "64bit" / "obs64.exe"
                )

    for p in candidates:
        if p.exists():
            return p
    return None


def launch_obs(configured=""):
    obs = find_obs_executable(configured)
    if not obs:
        raise FileNotFoundError(
            "Не нашла obs64.exe. Укажи путь к OBS в настройках."
        )

    subprocess.Popen(
        [str(obs)],
        cwd=str(obs.parent),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )


class OBSMonitor(threading.Thread):
    def __init__(self, cfg, event_queue, stop_event):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.event_queue = event_queue
        self.stop_event = stop_event
        self.ws = None

    def log(self, text):
        self.event_queue.put(("status", text))

    def run(self):
        if websocket is None:
            self.event_queue.put((
                "error",
                "Не установлен websocket-client. Запусти setup_and_run.bat."
            ))
            return

        while not self.stop_event.is_set():
            try:
                self._connect_and_listen()
            except Exception as e:
                if self.stop_event.is_set():
                    return

                self.log(
                    f"OBS пока не найден ({e}). "
                    "Программа продолжает ждать."
                )
                for _ in range(30):
                    if self.stop_event.is_set():
                        return
                    time.sleep(0.1)

    def _connect_and_listen(self):
        host = self.cfg.get("obs_host", "").strip() or "127.0.0.1"
        port = int(self.cfg.get("obs_port", "4455"))
        password = self.cfg.get("obs_password", "")

        self.log("Ищу OBS…")
        self.ws = websocket.create_connection(
            f"ws://{host}:{port}",
            timeout=7
        )

        hello = json.loads(self.ws.recv())
        if hello.get("op") != 0:
            raise RuntimeError("неожиданный ответ WebSocket")

        hello_data = hello.get("d", {})
        identify = {
            "rpcVersion": 1,
            "eventSubscriptions": OUTPUT_EVENTS_SUBSCRIPTION
        }

        auth_data = hello_data.get("authentication")
        if auth_data:
            if not password:
                raise RuntimeError("в OBS включён пароль WebSocket")
            identify["authentication"] = obs_auth(
                password,
                auth_data["salt"],
                auth_data["challenge"]
            )

        self.ws.send(json.dumps({"op": 1, "d": identify}))

        identified = json.loads(self.ws.recv())
        if identified.get("op") != 2:
            raise RuntimeError("не удалось авторизоваться")

        self.log("✓ OBS подключён. Жду начала трансляции.")

        while not self.stop_event.is_set():
            raw = self.ws.recv()
            if not raw:
                raise RuntimeError("OBS закрыл соединение")

            msg = json.loads(raw)
            if msg.get("op") != 5:
                continue

            data = msg.get("d", {})
            if data.get("eventType") != "StreamStateChanged":
                continue

            event_data = data.get("eventData", {})
            active = bool(event_data.get("outputActive"))
            state = str(event_data.get("outputState", "")).upper()

            if active and "STARTED" in state:
                self.event_queue.put(("stream_started", None))
            elif not active and ("STOPPED" in state or "STOPPING" in state):
                self.event_queue.put(("stream_stopped", None))

    def close(self):
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()

        self.events = queue.Queue()
        self.stop_event = threading.Event()
        self.monitor = None
        self.monitoring = False
        self.notification_sent_for_current_stream = False
        self.real_exit_requested = False
        self.tray_icon = None
        self.tray_thread = None

        self.root.title("Stream Notifier v2 ")
        self.root.geometry("780x840")
        self.root.minsize(700, 680)

        self.vars = {
            key: tk.StringVar(value=str(self.cfg.get(key, "")))
            for key in (
                "obs_host", "obs_port", "obs_password", "obs_exe_path",
                "telegram_bot_token", "telegram_chat_id",
                "discord_webhook_url",
                "twitch_username", "twitch_client_id", "twitch_client_secret",
                "twitch_url", "vk_url"
            )
        }

        for key in (
            "auto_monitor", "start_with_windows", "start_in_tray",
            "close_to_tray", "telegram_enabled", "discord_enabled",
            "twitch_enabled"
        ):
            self.vars[key] = tk.BooleanVar(value=bool(self.cfg.get(key)))

        self.build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_window_close)
        self.root.bind("<Unmap>", self.on_unmap)

        self.root.after(150, self.process_events)

        if "--launch-obs" in sys.argv:
            self.root.after(500, self.launch_obs_clicked)

        if self.cfg.get("auto_monitor", True):
            self.root.after(700, self.start_monitoring)

        if self.cfg.get("start_in_tray", False):
            self.root.after(900, self.hide_to_tray)

    def build_ui(self):
        canvas = tk.Canvas(self.root, highlightthickness=0)
        scrollbar = ttk.Scrollbar(self.root, orient="vertical", command=canvas.yview)
        outer = ttk.Frame(canvas, padding=16)

        outer.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )

        canvas.create_window((0, 0), window=outer, anchor="nw", tags="outer")
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        def resize_outer(event):
            canvas.itemconfigure("outer", width=event.width)
        canvas.bind("<Configure>", resize_outer)

        ttk.Label(
            outer,
            text=" Stream Notifier v2",
            font=("Segoe UI", 19, "bold")
        ).pack(anchor="w")
        ttk.Label(
            outer,
            text="OBS → Telegram + Discord • Twitch title/game • tray • autostart",
            font=("Segoe UI", 10)
        ).pack(anchor="w", pady=(0, 12))

        general = ttk.LabelFrame(outer, text="Поведение", padding=10)
        general.pack(fill="x", pady=5)

        ttk.Checkbutton(
            general,
            text="Автоматически начинать слежение при запуске программы",
            variable=self.vars["auto_monitor"]
        ).pack(anchor="w")
        ttk.Checkbutton(
            general,
            text="Запускать notifier вместе с Windows",
            variable=self.vars["start_with_windows"]
        ).pack(anchor="w")
        ttk.Checkbutton(
            general,
            text="При запуске сразу прятать в системный трей",
            variable=self.vars["start_in_tray"]
        ).pack(anchor="w")
        ttk.Checkbutton(
            general,
            text="Закрытие окна = свернуть в трей, а не выключить",
            variable=self.vars["close_to_tray"]
        ).pack(anchor="w")

        obs = ttk.LabelFrame(outer, text="OBS", padding=10)
        obs.pack(fill="x", pady=5)

        r = ttk.Frame(obs)
        r.pack(fill="x")
        ttk.Label(r, text="Host").pack(side="left")
        ttk.Entry(
            r, textvariable=self.vars["obs_host"], width=17
        ).pack(side="left", padx=(6, 18))
        ttk.Label(r, text="Port").pack(side="left")
        ttk.Entry(
            r, textvariable=self.vars["obs_port"], width=8
        ).pack(side="left", padx=6)

        ttk.Label(obs, text="Пароль OBS WebSocket").pack(anchor="w", pady=(7, 2))
        ttk.Entry(
            obs,
            textvariable=self.vars["obs_password"],
            show="•"
        ).pack(fill="x")

        ttk.Label(obs, text="Путь к obs64.exe (необязательно)").pack(anchor="w", pady=(7, 2))
        obs_path_row = ttk.Frame(obs)
        obs_path_row.pack(fill="x")
        ttk.Entry(
            obs_path_row,
            textvariable=self.vars["obs_exe_path"]
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(
            obs_path_row,
            text="Выбрать…",
            command=self.browse_obs
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            obs,
            text="Запустить OBS",
            command=self.launch_obs_clicked
        ).pack(anchor="w", pady=(7, 0))

        tg = ttk.LabelFrame(outer, text="Telegram", padding=10)
        tg.pack(fill="x", pady=5)
        ttk.Checkbutton(
            tg,
            text="Отправлять в Telegram",
            variable=self.vars["telegram_enabled"]
        ).pack(anchor="w")
        ttk.Label(tg, text="Bot Token").pack(anchor="w", pady=(6, 2))
        ttk.Entry(
            tg,
            textvariable=self.vars["telegram_bot_token"],
            show="•"
        ).pack(fill="x")
        ttk.Label(tg, text="Chat ID или @имя_канала").pack(anchor="w", pady=(6, 2))
        ttk.Entry(
            tg,
            textvariable=self.vars["telegram_chat_id"]
        ).pack(fill="x")

        dc = ttk.LabelFrame(outer, text="Discord", padding=10)
        dc.pack(fill="x", pady=5)
        ttk.Checkbutton(
            dc,
            text="Отправлять в Discord",
            variable=self.vars["discord_enabled"]
        ).pack(anchor="w")
        ttk.Label(dc, text="Webhook URL").pack(anchor="w", pady=(6, 2))
        ttk.Entry(
            dc,
            textvariable=self.vars["discord_webhook_url"],
            show="•"
        ).pack(fill="x")

        twitch = ttk.LabelFrame(
            outer,
            text="Twitch — автоматические название и игра (необязательно)",
            padding=10
        )
        twitch.pack(fill="x", pady=5)

        ttk.Checkbutton(
            twitch,
            text="Получать title/game через Twitch API",
            variable=self.vars["twitch_enabled"]
        ).pack(anchor="w")

        ttk.Label(twitch, text="Twitch username").pack(anchor="w", pady=(6, 2))
        ttk.Entry(
            twitch,
            textvariable=self.vars["twitch_username"]
        ).pack(fill="x")

        ttk.Label(twitch, text="Client ID").pack(anchor="w", pady=(6, 2))
        ttk.Entry(
            twitch,
            textvariable=self.vars["twitch_client_id"]
        ).pack(fill="x")

        ttk.Label(twitch, text="Client Secret").pack(anchor="w", pady=(6, 2))
        ttk.Entry(
            twitch,
            textvariable=self.vars["twitch_client_secret"],
            show="•"
        ).pack(fill="x")

        urls = ttk.LabelFrame(outer, text="Ссылки", padding=10)
        urls.pack(fill="x", pady=5)
        ttk.Label(urls, text="Twitch URL").pack(anchor="w")
        ttk.Entry(
            urls,
            textvariable=self.vars["twitch_url"]
        ).pack(fill="x")
        ttk.Label(urls, text="VK URL").pack(anchor="w", pady=(6, 0))
        ttk.Entry(
            urls,
            textvariable=self.vars["vk_url"]
        ).pack(fill="x")

        msg = ttk.LabelFrame(outer, text="Текст уведомления", padding=10)
        msg.pack(fill="both", expand=True, pady=5)

        ttk.Label(
            msg,
            text="Плейсхолдеры: {title}  {game}  {twitch_url}  {vk_url}  {channel}"
        ).pack(anchor="w", pady=(0, 5))

        self.message_text = tk.Text(msg, height=9, wrap="word")
        self.message_text.pack(fill="both", expand=True)
        self.message_text.insert("1.0", self.cfg.get("message", ""))

        btns1 = ttk.Frame(outer)
        btns1.pack(fill="x", pady=(10, 4))

        ttk.Button(
            btns1, text="Сохранить", command=self.save
        ).pack(side="left")
        ttk.Button(
            btns1, text="Тест Telegram",
            command=lambda: self.test_notification("telegram")
        ).pack(side="left", padx=5)
        ttk.Button(
            btns1, text="Тест Discord",
            command=lambda: self.test_notification("discord")
        ).pack(side="left")
        ttk.Button(
            btns1, text="Проверить Twitch",
            command=self.test_twitch
        ).pack(side="left", padx=5)

        btns2 = ttk.Frame(outer)
        btns2.pack(fill="x", pady=(4, 5))

        self.monitor_btn = ttk.Button(
            btns2,
            text="▶ Включить слежение",
            command=self.toggle_monitoring
        )
        self.monitor_btn.pack(side="left")

        ttk.Button(
            btns2,
            text="Свернуть в трей",
            command=self.hide_to_tray
        ).pack(side="left", padx=5)

        ttk.Button(
            btns2,
            text="Полностью выйти",
            command=self.real_exit
        ).pack(side="right")

        self.status = ttk.Label(
            outer,
            text="Готово.",
            relief="sunken",
            anchor="w",
            padding=8
        )
        self.status.pack(fill="x", pady=(5, 0))

    def browse_obs(self):
        path = filedialog.askopenfilename(
            title="Выбери obs64.exe",
            filetypes=[("OBS Studio", "obs64.exe"), ("EXE", "*.exe"), ("Все файлы", "*.*")]
        )
        if path:
            self.vars["obs_exe_path"].set(path)

    def launch_obs_clicked(self):
        cfg = self.current_config()
        try:
            launch_obs(cfg.get("obs_exe_path", ""))
            self.set_status("✓ OBS запущен.")
        except Exception as e:
            self.set_status(f"⚠ {e}")

    def current_config(self):
        cfg = {
            "obs_host": self.vars["obs_host"].get().strip(),
            "obs_port": self.vars["obs_port"].get().strip(),
            "obs_password": self.vars["obs_password"].get(),
            "auto_monitor": bool(self.vars["auto_monitor"].get()),
            "start_with_windows": bool(self.vars["start_with_windows"].get()),
            "start_in_tray": bool(self.vars["start_in_tray"].get()),
            "close_to_tray": bool(self.vars["close_to_tray"].get()),
            "obs_exe_path": self.vars["obs_exe_path"].get().strip(),

            "telegram_enabled": bool(self.vars["telegram_enabled"].get()),
            "telegram_bot_token": self.vars["telegram_bot_token"].get().strip(),
            "telegram_chat_id": self.vars["telegram_chat_id"].get().strip(),

            "discord_enabled": bool(self.vars["discord_enabled"].get()),
            "discord_webhook_url": self.vars["discord_webhook_url"].get().strip(),

            "twitch_enabled": bool(self.vars["twitch_enabled"].get()),
            "twitch_username": self.vars["twitch_username"].get().strip(),
            "twitch_client_id": self.vars["twitch_client_id"].get().strip(),
            "twitch_client_secret": self.vars["twitch_client_secret"].get().strip(),

            "twitch_url": self.vars["twitch_url"].get().strip(),
            "vk_url": self.vars["vk_url"].get().strip(),

            "message": self.message_text.get("1.0", "end").strip()
        }
        return cfg

    def save(self, quiet=False):
        try:
            cfg = self.current_config()
            int(cfg["obs_port"])
            set_windows_startup(cfg["start_with_windows"])
            save_config_file(cfg)
            self.cfg = cfg
            if not quiet:
                self.set_status("✓ Настройки сохранены.")
        except Exception as e:
            if quiet:
                self.set_status(f"⚠ Не удалось сохранить: {e}")
            else:
                messagebox.showerror("Ошибка", str(e))

    def set_status(self, text):
        self.status.config(text=text)

    def get_twitch_info_from_cfg(self, cfg):
        if not cfg.get("twitch_enabled"):
            return {}
        return twitch_get_channel_info(
            cfg.get("twitch_username", ""),
            cfg.get("twitch_client_id", ""),
            cfg.get("twitch_client_secret", "")
        )

    def test_twitch(self):
        self.save(quiet=True)
        cfg = self.current_config()

        def worker():
            try:
                info = self.get_twitch_info_from_cfg(cfg)
                if not cfg.get("twitch_enabled"):
                    raise ValueError("Сначала включи Twitch API галочкой.")
                self.events.put((
                    "status",
                    f"✓ Twitch: {info.get('title') or 'без title'} | "
                    f"{info.get('game') or 'без категории'}"
                ))
            except Exception as e:
                self.events.put(("error", f"Twitch: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def test_notification(self, target):
        self.save(quiet=True)
        cfg = self.current_config()

        def worker():
            try:
                twitch_info = {}
                twitch_error = None
                if cfg.get("twitch_enabled"):
                    try:
                        twitch_info = self.get_twitch_info_from_cfg(cfg)
                    except Exception as e:
                        twitch_error = str(e)

                text = "🧪 ТЕСТ\n\n" + render_message(
                    cfg.get("message", ""),
                    cfg,
                    twitch_info
                )

                if target == "telegram":
                    send_telegram(
                        cfg.get("telegram_bot_token", ""),
                        cfg.get("telegram_chat_id", ""),
                        text
                    )
                else:
                    send_discord(
                        cfg.get("discord_webhook_url", ""),
                        text
                    )

                suffix = f" Twitch fallback: {twitch_error}" if twitch_error else ""
                self.events.put((
                    "status",
                    f"✓ Тест {target} отправлен.{suffix}"
                ))
            except Exception as e:
                self.events.put(("error", f"{target}: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def toggle_monitoring(self):
        if self.monitoring:
            self.stop_monitoring()
        else:
            self.start_monitoring()

    def start_monitoring(self):
        if self.monitoring:
            return

        if websocket is None:
            messagebox.showerror(
                "Не хватает библиотеки",
                "Запусти setup_and_run.bat."
            )
            return

        self.save(quiet=True)
        self.stop_event = threading.Event()
        self.notification_sent_for_current_stream = False
        self.monitor = OBSMonitor(
            self.current_config(),
            self.events,
            self.stop_event
        )
        self.monitor.start()
        self.monitoring = True
        self.monitor_btn.config(text="■ Выключить слежение")
        self.set_status("Ищу OBS…")

    def stop_monitoring(self):
        if not self.monitoring:
            return
        self.stop_event.set()
        if self.monitor:
            self.monitor.close()
        self.monitoring = False
        self.monitor_btn.config(text="▶ Включить слежение")
        self.set_status("Слежение выключено.")

    def notify_stream_start(self):
        if self.notification_sent_for_current_stream:
            return

        self.notification_sent_for_current_stream = True
        cfg = self.current_config()
        self.set_status("🔴 Стрим начался. Готовлю уведомление…")

        def worker():
            twitch_info = {}
            notes = []

            if cfg.get("twitch_enabled"):
                try:
                    twitch_info = self.get_twitch_info_from_cfg(cfg)
                except Exception as e:
                    notes.append(f"Twitch API: {e}")

            try:
                text = render_message(
                    cfg.get("message", ""),
                    cfg,
                    twitch_info
                )
            except Exception as e:
                self.events.put(("error", f"Шаблон сообщения: {e}"))
                return

            sent = []
            errors = []

            if cfg.get("telegram_enabled"):
                try:
                    send_telegram(
                        cfg.get("telegram_bot_token", ""),
                        cfg.get("telegram_chat_id", ""),
                        text
                    )
                    sent.append("Telegram")
                except Exception as e:
                    errors.append(f"Telegram: {e}")

            if cfg.get("discord_enabled"):
                try:
                    send_discord(
                        cfg.get("discord_webhook_url", ""),
                        text
                    )
                    sent.append("Discord")
                except Exception as e:
                    errors.append(f"Discord: {e}")

            parts = []
            if sent:
                parts.append("✓ Отправлено: " + ", ".join(sent))
            if notes:
                parts.append(" | ".join(notes))
            if errors:
                parts.append(" | ".join(errors))
            if not parts:
                parts.append("Стрим начался, но каналы уведомлений выключены.")

            if errors and not sent:
                self.events.put(("error", " • ".join(parts)))
            else:
                self.events.put(("status", " • ".join(parts)))

        threading.Thread(target=worker, daemon=True).start()

    def make_tray_image(self):
        if Image is None or ImageDraw is None:
            return None

        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        # Neutral notification icon.
        draw.rounded_rectangle((6, 6, 58, 58), radius=12, fill=(43, 74, 112, 255))
        draw.polygon([(25, 18), (25, 46), (46, 32)], fill=(255, 255, 255, 255))

        return img

    def ensure_tray(self):
        if self.tray_icon is not None:
            return True

        if pystray is None:
            self.set_status("⚠ Для трея запусти setup_and_run.bat.")
            return False

        image = self.make_tray_image()
        menu = pystray.Menu(
            pystray.MenuItem(
                "Открыть Stream Notifier",
                lambda icon, item: self.root.after(0, self.show_window)
            ),
            pystray.MenuItem(
                "Запустить OBS",
                lambda icon, item: self.root.after(0, self.launch_obs_clicked)
            ),
            pystray.MenuItem(
                "Выйти",
                lambda icon, item: self.root.after(0, self.real_exit)
            )
        )

        self.tray_icon = pystray.Icon(
            "notify_stream_notifier",
            image,
            "Stream Notifier",
            menu
        )

        self.tray_thread = threading.Thread(
            target=self.tray_icon.run,
            daemon=True
        )
        self.tray_thread.start()
        return True

    def hide_to_tray(self):
        if self.ensure_tray():
            self.root.withdraw()

    def show_window(self):
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass

    def on_unmap(self, event):
        # Если пользователь обычной кнопкой минимизировал окно —
        # оставляем стандартное поведение; в трей уходим только явно/при закрытии.
        pass

    def on_window_close(self):
        self.save(quiet=True)
        if self.current_config().get("close_to_tray", True):
            self.hide_to_tray()
        else:
            self.real_exit()

    def process_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()

                if kind == "status":
                    self.set_status(payload)

                elif kind == "error":
                    self.set_status("⚠ " + payload)

                elif kind == "stream_started":
                    self.notify_stream_start()

                elif kind == "stream_stopped":
                    self.notification_sent_for_current_stream = False
                    self.set_status(
                        "Стрим остановлен. Жду следующего запуска."
                    )
        except queue.Empty:
            pass

        if not self.real_exit_requested:
            self.root.after(150, self.process_events)

    def real_exit(self):
        if self.real_exit_requested:
            return

        self.real_exit_requested = True
        try:
            self.save(quiet=True)
        except Exception:
            pass

        try:
            self.stop_event.set()
            if self.monitor:
                self.monitor.close()
        except Exception:
            pass

        try:
            if self.tray_icon is not None:
                self.tray_icon.stop()
        except Exception:
            pass

        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    try:
        root.call("tk", "scaling", 1.12)
    except Exception:
        pass

    App(root)
    root.mainloop()
