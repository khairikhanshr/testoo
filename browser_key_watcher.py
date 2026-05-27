import base64
from difflib import SequenceMatcher
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import unicodedata
from urllib.parse import urlparse, quote


# ============================================================
# ПАПКА ПРОГРАММЫ
# data.json должен лежать рядом с этим .py файлом
# ============================================================

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ============================================================
# НАСТРОЙКИ
# ============================================================

PORT = 9222
START_URL = "https://google.com"

SCAN_INTERVAL = 1

DATA_FILE = os.path.join(BASE_DIR, "data.json")
CHROME_PROFILE_DIR = os.path.join(BASE_DIR, "chrome_debug_profile")

MIN_KEY_LENGTH = 2
ONLY_FULL_MATCH = False
FUZZY_MATCH = True
QUESTION_MATCH_THRESHOLD = 0.70
ANSWER_MATCH_THRESHOLD = 0.78
MIN_FUZZY_TEXT_LENGTH = 8

MAX_MATCHES = 60
MAX_HIGHLIGHTS = 300
FUZZY_PREFILTER_RECALL = 0.30

_DB_CACHE_MTIME = None
_DB_CACHE_RECORDS = []

# Очень незаметная пометка:
# underline - тонкая линия снизу
# dot - маленькая точка после текста
# soft - почти незаметный фон
MARK_MODE = "underline"


# ============================================================
# БАЗА
# ============================================================

def ensure_files():
    os.makedirs(BASE_DIR, exist_ok=True)
    os.makedirs(CHROME_PROFILE_DIR, exist_ok=True)

    if not os.path.exists(DATA_FILE):
        data = {
            "87001234567": "Иванов Иван",
            "123456789012": "Петров Петр",
            "A001": "Заявка VIP"
        }

        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        print("Создан data.json:")
        print(DATA_FILE)


def load_database_legacy_old():
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)

        result = {}

        if isinstance(raw, dict):
            for key, value in raw.items():
                key = str(key).strip()
                value = str(value).strip()

                if len(key) >= MIN_KEY_LENGTH:
                    result[key] = value

        elif isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue

                key = str(item.get("key", "")).strip()
                value = str(item.get("value", "")).strip()

                if len(key) >= MIN_KEY_LENGTH:
                    result[key] = value

        return result

    except Exception as e:
        print("Ошибка чтения data.json:", repr(e))
        print("Путь к базе:", DATA_FILE)
        return {}


def clean_text(value):
    return " ".join(str(value or "").split()).strip()


def unique_texts(values):
    result = []
    seen = set()

    for value in values:
        text = clean_text(value)

        if not text:
            continue

        key = normalize(text)

        if key in seen:
            continue

        seen.add(key)
        result.append(text)

    return result


def make_record(key, values=None, mark_key=True):
    key = clean_text(key)

    if len(key) < MIN_KEY_LENGTH:
        return None

    values = unique_texts(values or [])
    key_normal = normalize(key)
    values_normal = [normalize(value) for value in values]

    return {
        "key": key,
        "value": " | ".join(values),
        "values": values,
        "key_normal": key_normal,
        "key_tokens": set(key_normal.split()),
        "values_normal": values_normal,
        "mark_key": bool(mark_key)
    }


def values_from_item(item):
    values = []

    for field in ("values", "answers", "answer", "correct_answers", "correctAnswersText", "value"):
        raw = item.get(field)

        if isinstance(raw, list):
            values.extend(raw)
        elif raw is not None:
            values.append(raw)

    options = item.get("options")
    indexes = item.get("correctAnswers") or item.get("correct_answers_indexes") or item.get("correctIndexes")

    if isinstance(options, list) and isinstance(indexes, list):
        for index in indexes:
            try:
                index = int(index)
            except Exception:
                continue

            if 0 <= index < len(options):
                values.append(options[index])
            elif 1 <= index <= len(options):
                values.append(options[index - 1])

    return values


def record_from_item(item):
    if not isinstance(item, dict):
        return None

    key = (
        item.get("key") or
        item.get("question") or
        item.get("prompt") or
        item.get("text")
    )

    values = values_from_item(item)
    mark_key = item.get("mark_key", item.get("markQuestion", True))

    return make_record(key, values, mark_key=mark_key)


def records_from_raw(raw):
    records = []

    if isinstance(raw, dict) and isinstance(raw.get("questions"), list):
        for item in raw["questions"]:
            record = record_from_item(item)

            if record:
                records.append(record)

    elif isinstance(raw, dict):
        for key, value in raw.items():
            record = make_record(key, [value])

            if record:
                records.append(record)

    elif isinstance(raw, list):
        for item in raw:
            record = record_from_item(item)

            if record:
                records.append(record)

    return records


def load_database():
    global _DB_CACHE_MTIME
    global _DB_CACHE_RECORDS

    try:
        mtime = os.path.getmtime(DATA_FILE)

        if _DB_CACHE_MTIME == mtime:
            return _DB_CACHE_RECORDS

        with open(DATA_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)

        _DB_CACHE_RECORDS = records_from_raw(raw)
        _DB_CACHE_MTIME = mtime

        return _DB_CACHE_RECORDS

    except Exception as e:
        print("РћС€РёР±РєР° С‡С‚РµРЅРёСЏ data.json:", repr(e))
        print("РџСѓС‚СЊ Рє Р±Р°Р·Рµ:", DATA_FILE)
        return []


# ============================================================
# CHROME
# ============================================================

def find_chrome():
    local = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("PROGRAMFILES", "")
    pfx86 = os.environ.get("PROGRAMFILES(X86)", "")

    paths = [
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pfx86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
    ]

    for path in paths:
        if path and os.path.exists(path):
            return path

    return None


def start_chrome_legacy():
    chrome = find_chrome()

    if not chrome:
        print("Chrome не найден.")
        return False

    args = [
        chrome,
        f"--remote-debugging-port={PORT}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={CHROME_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-popup-blocking",
        "--new-window",
        START_URL
    ]

    try:
        subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            close_fds=True
        )

        print("Chrome запущен с debug-mode.")
        return True

    except Exception as e:
        print("Не удалось запустить Chrome:", repr(e))
        return False


def http_json(url, timeout=3, method="GET"):
    req = urllib.request.Request(
        url,
        method=method,
        headers={
            "Connection": "close",
            "User-Agent": "PythonWatcher"
        }
    )

    with urllib.request.urlopen(req, timeout=timeout) as response:
        text = response.read().decode("utf-8", errors="replace")
        return json.loads(text)


def cdp_available():
    try:
        http_json(f"http://127.0.0.1:{PORT}/json/version", timeout=1)
        return True
    except Exception:
        return False


def wait_cdp(seconds=10):
    start = time.time()

    while time.time() - start < seconds:
        if cdp_available():
            return True

        time.sleep(0.3)

    return False


def cdp_available_on_port(port):
    try:
        http_json(f"http://127.0.0.1:{port}/json/version", timeout=1)
        return True
    except Exception:
        return False


def wait_cdp_on_port(port, seconds=10):
    start = time.time()

    while time.time() - start < seconds:
        if cdp_available_on_port(port):
            return True

        time.sleep(0.25)

    return False


def existing_paths(paths):
    result = []
    seen = set()

    for path in paths:
        if not path:
            continue

        path = os.path.abspath(path)
        key = path.casefold()

        if key in seen:
            continue

        if os.path.exists(path):
            seen.add(key)
            result.append(path)

    return result


def find_browser_candidates():
    local = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("PROGRAMFILES", "")
    pfx86 = os.environ.get("PROGRAMFILES(X86)", "")

    paths = [
        os.environ.get("CHROME_PATH", ""),
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pfx86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome SxS", "Application", "chrome.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pfx86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(pfx86, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(local, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(pf, "Chromium", "Application", "chrome.exe"),
        os.path.join(pfx86, "Chromium", "Application", "chrome.exe"),
        os.path.join(local, "Chromium", "Application", "chrome.exe"),
        os.path.join(local, "Yandex", "YandexBrowser", "Application", "browser.exe"),
    ]

    for command in ("chrome.exe", "chrome", "msedge.exe", "msedge", "brave.exe", "brave", "chromium.exe", "chromium"):
        found = shutil.which(command)

        if found:
            paths.append(found)

    candidates = []

    for path in existing_paths(paths):
        name = os.path.splitext(os.path.basename(path))[0]
        parent = os.path.basename(os.path.dirname(os.path.dirname(path)))
        candidates.append((parent or name, path))

    return candidates


def find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def debug_ports_to_try():
    ports = []

    for port in (PORT, 9223, 9224, 9333, 9515, find_free_port()):
        if port not in ports:
            ports.append(port)

    return ports


def profile_dir_for(browser_name, port, attempt):
    safe_name = re.sub(r"[^0-9a-zA-Z_-]+", "_", browser_name).strip("_") or "browser"
    path = os.path.join(BASE_DIR, f"chrome_debug_profile_{safe_name}_{port}_{attempt}")
    os.makedirs(path, exist_ok=True)
    return path


def launch_variants(port, profile_dir):
    common = [
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-popup-blocking",
        "--disable-extensions",
    ]

    return [
        common + ["--new-window", START_URL],
        common + [
            "--disable-component-extensions-with-background-pages",
            "--disable-background-networking",
            "--disable-sync",
            "--new-window",
            START_URL,
        ],
        common + [
            "--disable-web-security",
            "--disable-site-isolation-trials",
            "--disable-features=AutomationControlled",
            "--new-window",
            START_URL,
        ],
    ]


def start_chrome():
    global PORT
    global CHROME_PROFILE_DIR

    browsers = find_browser_candidates()

    if not browsers:
        print("Chrome/Edge/Chromium not found.")
        return False

    errors = []

    for browser_name, browser_path in browsers:
        for port in debug_ports_to_try():
            if cdp_available_on_port(port):
                PORT = port
                open_new_tab(START_URL)
                print(f"Debug-mode already available on port {PORT}.")
                return True

            for attempt in (1, 2, 3):
                profile_dir = profile_dir_for(browser_name, port, attempt)
                args = [browser_path] + launch_variants(port, profile_dir)[attempt - 1]

                try:
                    proc = subprocess.Popen(
                        args,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        stdin=subprocess.DEVNULL,
                        close_fds=True
                    )
                except Exception as e:
                    errors.append(f"{browser_name} {port} #{attempt}: {repr(e)}")
                    continue

                if wait_cdp_on_port(port, seconds=7):
                    PORT = port
                    CHROME_PROFILE_DIR = profile_dir
                    print(f"{browser_name} started with remote debugging on port {PORT}.")
                    return True

                try:
                    if proc.poll() is None:
                        proc.terminate()
                except Exception:
                    pass

                errors.append(f"{browser_name} {port} #{attempt}: debug-port did not answer")

    print("Could not start a Chromium browser with remote debugging.")

    for error in errors[-8:]:
        print(" -", error)

    return False


def open_new_tab(url):
    try:
        safe_url = quote(url, safe=":/?#[]@!$&'()*+,;=%")
        http_json(f"http://127.0.0.1:{PORT}/json/new?{safe_url}", method="PUT")
    except Exception:
        pass


def get_tabs():
    try:
        data = http_json(f"http://127.0.0.1:{PORT}/json", timeout=3)
    except Exception as e:
        print("Не удалось получить вкладки:", repr(e))
        return []

    tabs = []

    for item in data:
        if item.get("type") != "page":
            continue

        url = item.get("url", "")
        ws = item.get("webSocketDebuggerUrl")

        if not ws:
            continue

        if url.startswith("http://") or url.startswith("https://") or url.startswith("file://"):
            tabs.append(item)

    return tabs


# ============================================================
# WEBSOCKET БЕЗ БИБЛИОТЕК
# ============================================================

class WebSocket:
    def __init__(self, ws_url, timeout=10):
        self.ws_url = ws_url
        self.timeout = timeout
        self.sock = None
        self.connect()

    def connect(self):
        parsed = urlparse(self.ws_url)

        host = parsed.hostname
        port = parsed.port or 80
        path = parsed.path or "/"

        if parsed.query:
            path += "?" + parsed.query

        self.sock = socket.create_connection((host, port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)

        key = base64.b64encode(os.urandom(16)).decode("ascii")

        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )

        self.sock.sendall(request.encode("ascii"))

        response = b""

        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)

            if not chunk:
                break

            response += chunk

        if b"101" not in response.split(b"\r\n", 1)[0]:
            raise RuntimeError("WebSocket handshake failed")

    def recv_exact(self, n):
        data = b""

        while len(data) < n:
            chunk = self.sock.recv(n - len(data))

            if not chunk:
                raise ConnectionError("WebSocket closed")

            data += chunk

        return data

    def send_frame(self, payload, opcode=0x1):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")

        length = len(payload)
        header = bytearray()

        header.append(0x80 | opcode)

        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))

        mask = os.urandom(4)
        header.extend(mask)

        masked = bytearray()

        for i, b in enumerate(payload):
            masked.append(b ^ mask[i % 4])

        self.sock.sendall(bytes(header) + bytes(masked))

    def recv_frame(self):
        header = self.recv_exact(2)

        first = header[0]
        second = header[1]

        opcode = first & 0x0F
        length = second & 0x7F
        masked = bool(second & 0x80)

        if length == 126:
            length = struct.unpack("!H", self.recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self.recv_exact(8))[0]

        mask = b""

        if masked:
            mask = self.recv_exact(4)

        payload = self.recv_exact(length) if length else b""

        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

        return opcode, payload

    def recv_message(self):
        parts = []

        while True:
            opcode, payload = self.recv_frame()

            if opcode == 0x8:
                raise ConnectionError("WebSocket closed")

            if opcode == 0x9:
                self.send_frame(payload, opcode=0xA)
                continue

            if opcode in (0x1, 0x0):
                parts.append(payload)
                return b"".join(parts).decode("utf-8", errors="replace")

    def send_json(self, data):
        self.send_frame(json.dumps(data, ensure_ascii=False))

    def close(self):
        try:
            self.send_frame(b"", opcode=0x8)
        except Exception:
            pass

        try:
            self.sock.close()
        except Exception:
            pass


# ============================================================
# CDP
# ============================================================

class CDP:
    def __init__(self, ws_url):
        self.ws = WebSocket(ws_url)
        self.msg_id = 0

    def call(self, method, params=None, timeout=10):
        self.msg_id += 1
        current_id = self.msg_id

        self.ws.send_json({
            "id": current_id,
            "method": method,
            "params": params or {}
        })

        end = time.time() + timeout

        while time.time() < end:
            msg = self.ws.recv_message()
            data = json.loads(msg)

            if data.get("id") != current_id:
                continue

            if "error" in data:
                raise RuntimeError(str(data["error"]))

            return data.get("result")

        raise TimeoutError("CDP timeout")

    def eval(self, js, timeout=10):
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": js,
                "awaitPromise": True,
                "returnByValue": True,
                "userGesture": True
            },
            timeout=timeout
        )

        if result and "exceptionDetails" in result:
            raise RuntimeError(str(result["exceptionDetails"]))

        value = result.get("result", {}) if result else {}

        if "value" in value:
            return value["value"]

        return value.get("description")

    def close(self):
        self.ws.close()


def eval_js(ws_url, js, timeout=10):
    cdp = CDP(ws_url)

    try:
        return cdp.eval(js, timeout=timeout)
    finally:
        cdp.close()


# ============================================================
# JS: ПОЛУЧИТЬ ТЕКСТ СТРАНИЦЫ
# ============================================================

GET_TEXT_JS = r"""
(() => {
    const parts = [];

    function add(text) {
        if (!text) return;
        text = String(text).trim();
        if (text) parts.push(text);
    }

    const root = document.body || document.documentElement;

    if (!root) {
        return "";
    }

    const skip = new Set([
        "SCRIPT",
        "STYLE",
        "NOSCRIPT"
    ]);

    const walker = document.createTreeWalker(
        root,
        NodeFilter.SHOW_TEXT,
        {
            acceptNode(node) {
                const p = node.parentElement;

                if (!p) return NodeFilter.FILTER_REJECT;
                if (p.closest && p.closest("#py-key-watcher-panel")) return NodeFilter.FILTER_REJECT;
                if (skip.has(p.tagName)) return NodeFilter.FILTER_REJECT;

                const text = node.nodeValue;

                if (!text || !text.trim()) return NodeFilter.FILTER_REJECT;

                return NodeFilter.FILTER_ACCEPT;
            }
        }
    );

    while (walker.nextNode()) {
        add(walker.currentNode.nodeValue);
    }

    document.querySelectorAll("input, textarea, select").forEach(el => {
        add(el.value);
        add(el.innerText);
        add(el.textContent);
    });

    return parts.join("\n");
})()
"""


# ============================================================
# ПОИСК
# ============================================================

WORD_RE = re.compile(r"[0-9a-zа-яё]+", re.IGNORECASE)


def normalize(text):
    text = unicodedata.normalize("NFKD", str(text or "")).casefold()
    text = text.replace("ё", "е")
    return " ".join(WORD_RE.findall(text))


def get_text_candidates(text):
    candidates = []
    lines = [clean_text(line) for line in str(text or "").splitlines()]
    lines = [line for line in lines if line]

    for line in lines:
        candidates.append(line)

    for size in (2, 3):
        for index in range(0, max(0, len(lines) - size + 1)):
            combined = clean_text(" ".join(lines[index:index + size]))

            if combined:
                candidates.append(combined)

    return candidates


def make_page_context(page_text):
    page_text = page_text if isinstance(page_text, str) else ""
    page_normal = normalize(page_text)
    candidates = []

    for candidate in get_text_candidates(page_text):
        candidate_normal = normalize(candidate)

        if not candidate_normal:
            continue

        candidates.append({
            "text": candidate,
            "normal": candidate_normal,
            "tokens": set(candidate_normal.split())
        })

    return {
        "text": page_text,
        "normal": page_normal,
        "tokens": set(page_normal.split()),
        "candidates": candidates
    }


def token_recall(needle_normal, candidate_normal):
    needle_tokens = [token for token in needle_normal.split() if len(token) > 2]

    if not needle_tokens:
        needle_tokens = needle_normal.split()

    if not needle_tokens:
        return 0.0

    candidate_tokens = set(candidate_normal.split())

    if not candidate_tokens:
        return 0.0

    hits = sum(1 for token in needle_tokens if token in candidate_tokens)
    return hits / len(needle_tokens)


def candidate_similarity(needle_normal, candidate_normal):
    if not needle_normal or not candidate_normal:
        return 0.0

    sequence = SequenceMatcher(None, needle_normal, candidate_normal).ratio()
    tokens = token_recall(needle_normal, candidate_normal)
    needle_sorted = " ".join(sorted(set(needle_normal.split())))
    candidate_sorted = " ".join(sorted(set(candidate_normal.split())))
    sorted_sequence = SequenceMatcher(None, needle_sorted, candidate_sorted).ratio()
    return max(sequence, tokens, sorted_sequence)


def find_text_match(needle, haystack, threshold, min_length=MIN_KEY_LENGTH, context=None, needle_normal=None):
    needle = clean_text(needle)
    needle_normal = needle_normal or normalize(needle)
    haystack_normal = context["normal"] if context else normalize(haystack)

    if len(needle_normal) < min_length:
        return False, "", 0.0

    if f" {needle_normal} " in f" {haystack_normal} ":
        return True, needle, 1.0

    if not FUZZY_MATCH or len(needle_normal) < MIN_FUZZY_TEXT_LENGTH:
        return False, "", 0.0

    needle_tokens = set(needle_normal.split())

    if needle_tokens and context:
        page_recall = len(needle_tokens & context["tokens"]) / len(needle_tokens)

        if page_recall < FUZZY_PREFILTER_RECALL:
            return False, "", 0.0

    best_text = ""
    best_score = 0.0

    candidates = context["candidates"] if context else [
        {"text": candidate, "normal": normalize(candidate), "tokens": set(normalize(candidate).split())}
        for candidate in get_text_candidates(haystack)
    ]

    for candidate in candidates:
        candidate_normal = candidate["normal"]

        if not candidate_normal:
            continue

        if needle_tokens:
            candidate_recall = len(needle_tokens & candidate["tokens"]) / len(needle_tokens)

            if candidate_recall < FUZZY_PREFILTER_RECALL:
                continue

        score = candidate_similarity(needle_normal, candidate_normal)

        if score > best_score:
            best_score = score
            best_text = candidate["text"]

    if best_score >= threshold:
        return True, best_text or needle, best_score

    return False, "", 0.0


def find_matches(page_text, database):
    page_text = page_text if isinstance(page_text, str) else ""
    context = make_page_context(page_text)

    if isinstance(database, dict):
        records = [
            make_record(key, [value])
            for key, value in database.items()
        ]
    else:
        records = database

    seen_record_keys = set()
    best_matches = {}

    for record in records:
        if not record:
            continue

        key = clean_text(record.get("key"))
        values = unique_texts(record.get("values") or [record.get("value", "")])
        key_normal = record.get("key_normal") or normalize(key)
        values_normal = record.get("values_normal") or [normalize(value) for value in values]

        if len(key) < MIN_KEY_LENGTH:
            continue

        record_key = key_normal

        if record_key in seen_record_keys:
            continue

        seen_record_keys.add(record_key)

        key_found, matched_key, key_score = find_text_match(
            key,
            page_text,
            QUESTION_MATCH_THRESHOLD,
            context=context,
            needle_normal=record_key
        )

        if not key_found:
            continue

        matched_key_normal = normalize(matched_key or key)

        if matched_key_normal in best_matches:
            existing_score, _ = best_matches[matched_key_normal]
            if key_score <= existing_score:
                continue

        found_values = []

        for value, value_normal in zip(values, values_normal):
            value_found, matched_value, _ = find_text_match(
                value,
                page_text,
                ANSWER_MATCH_THRESHOLD,
                min_length=1,
                context=context,
                needle_normal=value_normal
            )

            if value_found:
                found_values.append(matched_value or value)

        value_found = bool(found_values)

        if ONLY_FULL_MATCH and values and not value_found:
            continue

        match_data = {
            "key": matched_key or key,
            "value": " | ".join(values),
            "values": found_values,
            "value_found": value_found,
            "mark_key": record.get("mark_key", True)
        }

        best_matches[matched_key_normal] = (key_score, match_data)

    matches = [data for score, data in sorted(best_matches.values(), key=lambda x: x[0], reverse=True)]
    return matches[:MAX_MATCHES]


# ============================================================
# JS: НЕЗАМЕТНАЯ ПОМЕТКА
# ============================================================

HIGHLIGHT_JS_TEMPLATE = r"""
(() => {
    const PAIRS = __PAIRS__;
    const MAX_HIGHLIGHTS = __MAX_HIGHLIGHTS__;
    const MARK_MODE = "__MARK_MODE__";
    const SIGNATURE = "__SIGNATURE__";

    const ATTR = "data-py-key-watcher";

    if (window.__pyKeyWatcherSignature === SIGNATURE) {
        return {
            ok: true,
            pairs: PAIRS.length,
            marked: 0,
            skipped: true
        };
    }

    function clean() {
        document.querySelectorAll("span[" + ATTR + "='1']").forEach(span => {
            const parent = span.parentNode;
            if (!parent) return;

            parent.replaceChild(document.createTextNode(span.textContent), span);
            parent.normalize();
        });

        document.querySelectorAll("[" + ATTR + "-input='1']").forEach(el => {
            el.style.outline = "";
            el.style.boxShadow = "";
            el.style.borderBottom = "";
            el.removeAttribute(ATTR + "-input");
        });

        document.querySelectorAll("[" + ATTR + "-container='1']").forEach(el => {
            el.style.borderBottom = "";
            el.style.textDecoration = "";
            el.removeAttribute(ATTR + "-container");
        });
    }

    function styleSpan(span, kind) {
        span.setAttribute(ATTR, "1");
        span.setAttribute(ATTR + "-kind", kind || "key");

        span.style.color = "inherit";
        span.style.fontWeight = "inherit";
        span.style.fontStyle = "inherit";
        span.style.fontSize = "inherit";

        if (kind === "answer") {
            span.style.background = "transparent";
            span.style.borderRadius = "0";
            span.style.padding = "0";
            span.style.boxShadow = "none";
            span.style.fontWeight = "inherit";
            span.style.textDecorationLine = "underline";
            span.style.textDecorationStyle = "dashed";
            span.style.textDecorationThickness = "1.2px";
            span.style.textDecorationColor = "rgba(90, 90, 90, 0.75)";
            span.style.textUnderlineOffset = "2px";
        } else if (MARK_MODE === "dot") {
            span.style.position = "relative";
            span.style.textDecoration = "none";
            span.style.background = "transparent";
            span.style.borderBottom = "none";
            span.style.boxShadow = "none";

            const original = span.textContent;
            span.textContent = original + "·";
            span.style.letterSpacing = "inherit";
            span.style.opacity = "1";
        } else if (MARK_MODE === "soft") {
            span.style.background = "rgba(160, 160, 160, 0.28)";
            span.style.borderRadius = "2px";
            span.style.padding = "0 2px";
            span.style.boxShadow = "none";
        } else {
            span.style.background = "transparent";
            span.style.textDecorationLine = "underline";
            span.style.textDecorationStyle = "dotted";
            span.style.textDecorationThickness = "1.2px";
            span.style.textDecorationColor = "rgba(130, 130, 130, 0.38)";
            span.style.textUnderlineOffset = "2px";
        }
    }

    function makeTerms() {
        const terms = [];
        const seen = new Set();

        function add(text, kind, choiceOnly) {
            if (!text) return;

            text = String(text).trim();

            if ((kind || "key") !== "answer" && text.length < 2) return;
            if ((kind || "key") === "answer" && text.length < 1) return;

            const lower = text.toLocaleLowerCase().replace(/[\s\u00a0]/g, " ");
            const dedupeKey = (kind || "key") + "\n" + (choiceOnly ? "1" : "0") + "\n" + lower;

            if (seen.has(dedupeKey)) return;

            seen.add(dedupeKey);

            terms.push({
                text,
                lower,
                kind: kind || "key",
                choiceOnly: Boolean(choiceOnly)
            });
        }

        PAIRS.forEach(pair => {
            if (pair.mark_key !== false) {
                add(pair.key, "key", false);
            }

            const values = Array.isArray(pair.values) ? pair.values : [pair.value];
            values.forEach(value => add(value, "answer", pair.mark_key === false));
        });

        terms.sort((a, b) => b.text.length - a.text.length);

        return terms;
    }

    function skipNode(node) {
        const p = node.parentElement;

        if (!p) return true;
        if (p.closest && p.closest("span[" + ATTR + "='1']")) return true;

        const skip = new Set([
            "SCRIPT",
            "STYLE",
            "NOSCRIPT"
        ]);

        if (skip.has(p.tagName)) return true;

        return false;
    }

    const WORD_CHAR_REGEXP = /[a-z0-9а-яё]/i;

    function isWordBoundary(text, index, length) {
        if (index > 0 && WORD_CHAR_REGEXP.test(text[index])) {
            const charBefore = text[index - 1];
            if (WORD_CHAR_REGEXP.test(charBefore)) {
                return false;
            }
        }
        if (index + length < text.length && WORD_CHAR_REGEXP.test(text[index + length - 1])) {
            const charAfter = text[index + length];
            if (WORD_CHAR_REGEXP.test(charAfter)) {
                return false;
            }
        }
        return true;
    }

    function findNext(textLower, start, terms) {
        let best = null;

        for (const term of terms) {
            let index = start;
            while (true) {
                index = textLower.indexOf(term.lower, index);
                if (index === -1) break;

                if (isWordBoundary(textLower, index, term.lower.length)) {
                    if (
                        !best ||
                        index < best.index ||
                        (index === best.index && term.text.length > best.term.text.length)
                    ) {
                        best = {
                            index,
                            term
                        };
                    }
                    break;
                }
                index += 1;
            }
        }

        return best;
    }

    function markTextNodes(terms) {
        const root = document.body || document.documentElement;

        if (!root) return 0;

        const generalTerms = terms.filter(term => !term.choiceOnly);
        const nodes = [];

        const walker = document.createTreeWalker(
            root,
            NodeFilter.SHOW_TEXT,
            {
                acceptNode(node) {
                    if (skipNode(node)) return NodeFilter.FILTER_REJECT;

                    const text = node.nodeValue;

                    if (!text || !text.trim()) return NodeFilter.FILTER_REJECT;

                    return NodeFilter.FILTER_ACCEPT;
                }
            }
        );

        while (walker.nextNode()) {
            nodes.push(walker.currentNode);
        }

        let count = 0;

        for (const node of nodes) {
            if (count >= MAX_HIGHLIGHTS) break;

            const text = node.nodeValue;
            const lower = text.toLocaleLowerCase().replace(/[\s\u00a0]/g, " ");
            const parent = node.parentElement;
            const inChoice = parent && parent.closest && parent.closest(".option, label, li, button, [role='option'], [role='radio'], [role='checkbox']");
            const usableTerms = inChoice ? terms : generalTerms;

            if (!usableTerms.length) continue;

            let pos = 0;
            let changed = false;

            const fragment = document.createDocumentFragment();

            while (pos < text.length && count < MAX_HIGHLIGHTS) {
                const next = findNext(lower, pos, usableTerms);

                if (!next) {
                    fragment.appendChild(document.createTextNode(text.slice(pos)));
                    break;
                }

                if (next.index > pos) {
                    fragment.appendChild(document.createTextNode(text.slice(pos, next.index)));
                }

                const found = text.slice(next.index, next.index + next.term.text.length);

                const span = document.createElement("span");
                span.textContent = found;

                styleSpan(span, next.term.kind);

                fragment.appendChild(span);

                pos = next.index + next.term.text.length;
                changed = true;
                count += 1;
            }

            if (changed && node.parentNode) {
                node.parentNode.replaceChild(fragment, node);
            }
        }

        return count;
    }

    function markInputs(terms) {
        let count = 0;

        document.querySelectorAll("input, textarea, select").forEach(el => {
            const value = String(el.value || el.innerText || el.textContent || "").toLocaleLowerCase();

            if (!value) return;

            for (const term of terms) {
                if (value.includes(term.lower)) {
                    el.setAttribute(ATTR + "-input", "1");
                    el.style.outline = "none";
                    el.style.boxShadow = "none";
                    el.style.borderBottom = "1px dotted rgba(120,120,120,.45)";
                    count += 1;
                    break;
                }
            }
        });

        return count;
    }

    function markContainers(terms) {
        let count = 0;
        const selectors = "label, li, button, [role='option'], [role='radio'], [role='checkbox'], .option, .variant, td";
        
        document.querySelectorAll(selectors).forEach(el => {
            if (el.querySelector("span[" + ATTR + "='1']")) return;

            const text = String(el.textContent || el.innerText || "").toLocaleLowerCase().replace(/[\s\u00a0]/g, " ").trim();
            if (!text) return;

            for (const term of terms) {
                if (term.kind === "answer") {
                    const index = text.indexOf(term.lower);
                    if (index !== -1 && isWordBoundary(text, index, term.lower.length)) {
                        if (el.getAttribute(ATTR + "-container") === "1") continue;

                        el.setAttribute(ATTR + "-container", "1");
                        el.style.borderBottom = "1.2px dashed rgba(90, 90, 90, 0.75)";
                        el.style.textDecoration = "none";
                        count += 1;
                        break;
                    }
                }
            }
        });

        return count;
    }

    clean();
    window.__pyKeyWatcherSignature = SIGNATURE;

    if (!PAIRS.length) {
        return {
            ok: true,
            pairs: 0,
            marked: 0
        };
    }

    const terms = makeTerms();

    let marked = 0;

    marked += markTextNodes(terms);
    marked += markInputs(terms);
    marked += markContainers(terms);

    return {
        ok: true,
        pairs: PAIRS.length,
        marked
    };
})()
"""


def build_highlight_js(matches):
    signature = hashlib.sha1(
        json.dumps(matches, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    return (
        HIGHLIGHT_JS_TEMPLATE
        .replace("__PAIRS__", json.dumps(matches, ensure_ascii=False))
        .replace("__MAX_HIGHLIGHTS__", str(MAX_HIGHLIGHTS))
        .replace("__MARK_MODE__", MARK_MODE)
        .replace("__SIGNATURE__", signature)
    )


# ============================================================
# MAIN
# ============================================================

def main():
    ensure_files()

    print()
    print("Smart Browser Watcher запущен.")
    print("Папка программы:")
    print(BASE_DIR)
    print("База:")
    print(DATA_FILE)
    print()

    if not cdp_available():
        print("Chrome debug-mode не найден. Запускаю Chrome...")

        if not start_chrome():
            return

        if not wait_cdp():
            print("Chrome запустился, но debug-port не появился.")
            return
    else:
        print("Chrome debug-mode уже запущен.")
        open_new_tab(START_URL)

    print("Подключение к Chrome успешно.")
    print("На странице будет только очень незаметная пометка найденных совпадений.")
    print()

    while True:
        database = load_database()

        if not database:
            print("База пустая.")
            time.sleep(SCAN_INTERVAL)
            continue

        tabs = get_tabs()

        for tab in tabs:
            title = tab.get("title", "")
            url = tab.get("url", "")
            ws = tab.get("webSocketDebuggerUrl")

            try:
                page_text = eval_js(ws, GET_TEXT_JS, timeout=10)
                matches = find_matches(page_text, database)
                result = eval_js(ws, build_highlight_js(matches), timeout=10)

                if matches:
                    marked = result.get("marked") if isinstance(result, dict) else "?"
                    print(f"Совпадения: {len(matches)} | Помечено: {marked} | {title}")

            except Exception as e:
                print("Ошибка вкладки:", title)
                print("URL:", url)
                print("Ошибка:", repr(e))

        time.sleep(SCAN_INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        print("Остановлено.")
