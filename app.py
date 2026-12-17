import array
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import uuid

import webview

APP_NAME = "WaveCutStudio"
NUM_PEAK_BUCKETS = 4000
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
RF64_THRESHOLD_BYTES = int(3.8 * 1024 * 1024 * 1024)

MIME_MAP = {
    ".wav": "audio/wav",
    ".wave": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".webm": "audio/webm",
    ".wma": "audio/x-ms-wma",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".mkv": "video/x-matroska",
}

AUDIO_EXT_FILTER = (
    "Audio Files (*.wav;*.mp3;*.m4a;*.flac;*.ogg;*.opus;*.aac;*.wma;*.aiff;*.aif;*.webm;*.mp4;*.mkv)",
    "All Files (*.*)",
)

PCM_GUID = b"\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
FLOAT_GUID = b"\x03\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"


def resource_path(rel_path: str) -> str:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, rel_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), rel_path)


def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def config_file_path() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, APP_NAME)
    try:
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, "config.json")
    except OSError:
        return os.path.join(os.path.expanduser("~"), ".wavecut_studio.json")


def load_config() -> dict:
    path = config_file_path()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_config(cfg: dict) -> None:
    path = config_file_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def dialog_kind(name: str):
    fd = getattr(webview, "FileDialog", None)
    if fd is not None and hasattr(fd, name):
        return getattr(fd, name)
    return getattr(webview, f"{name}_DIALOG")


def first_dialog_path(result) -> str:
    if not result:
        return ""
    if isinstance(result, (list, tuple)):
        return str(result[0]) if result else ""
    return str(result)


def popen_kwargs() -> dict:
    kw = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    return kw


def drain_lines(pipe, store: deque) -> None:
    try:
        for line in pipe:
            store.append(line.rstrip("\r\n"))
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def run_capture(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **popen_kwargs(),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)


def binary_names(stem: str) -> list[str]:
    return [f"{stem}.exe", stem] if os.name == "nt" else [stem]


def find_binary(stem: str, saved_path: str = "") -> str:
    names = binary_names(stem)
    # 1. Next to WaveCutStudio.exe (or app.py) and its bin subfolder
    base = app_dir()
    for candidate_dir in (base, os.path.join(base, "bin")):
        for n in names:
            p = os.path.join(candidate_dir, n)
            if os.path.isfile(p):
                return os.path.abspath(p)
    # 2. User-saved path
    if saved_path and os.path.isfile(saved_path):
        return os.path.abspath(saved_path)
    # 3. PATH
    found = shutil.which(stem)
    if found:
        return os.path.abspath(found)
    # 4. Common Windows install folders
    common_dirs = [
        r"C:\ffmpeg\bin",
        r"C:\ffmpeg",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links"),
        os.path.join(os.environ.get("ProgramFiles", ""), "ffmpeg", "bin"),
    ]
    for d in common_dirs:
        if not d:
            continue
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p):
                return os.path.abspath(p)
    return ""


def probe_ffmpeg_info(ffmpeg_path: str) -> tuple[str, dict]:
    encoders = {
        "pcm_s16le": False,
        "pcm_s24le": False,
        "libmp3lame": False,
        "aac": False,
        "flac": False,
    }
    if not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        return "", encoders

    rc, out, err = run_capture([ffmpeg_path, "-version"], timeout=10.0)
    version_line = ""
    if rc == 0 and out:
        version_line = out.splitlines()[0].strip()
    elif err:
        version_line = err.splitlines()[0].strip()

    rc_e, out_e, err_e = run_capture([ffmpeg_path, "-hide_banner", "-encoders"], timeout=10.0)
    if rc_e != 0:
        rc_e, out_e, err_e = run_capture([ffmpeg_path, "-encoders"], timeout=10.0)
    text = out_e if out_e else err_e
    found = set()
    for line in text.splitlines():
        m = re.match(r"^\s*A[A-Za-z\.]{5}\s+([a-zA-Z0-9_]+)\s+", line)
        if m:
            found.add(m.group(1).lower())
    for key in list(encoders.keys()):
        encoders[key] = key in found
    return version_line, encoders


def parse_hms(text: str) -> float:
    m = re.match(r"(\d+):(\d+):(\d+(?:\.\d+)?)", text.strip())
    if not m:
        return 0.0
    return int(m.group(1)) * 3600.0 + int(m.group(2)) * 60.0 + float(m.group(3))


def parse_wav_header(path: str) -> dict | None:
    """Fast pure-Python RIFF/RF64 WAV metadata parser (no full-file load)."""
    try:
        file_size = os.path.getsize(path)
        with open(path, "rb") as f:
            header = f.read(12)
            if len(header) < 12:
                return None
            riff_id, _, wave_id = header[:4], header[4:8], header[8:12]
            if riff_id not in (b"RIFF", b"RF64") or wave_id != b"WAVE":
                return None
            pos = 12
            rf64_data_size = None
            fmt = None
            data_offset = None
            data_size = 0
            while pos + 8 <= file_size:
                f.seek(pos)
                ch = f.read(8)
                if len(ch) < 8:
                    break
                cid, csize = ch[:4], struct.unpack("<I", ch[4:8])[0]
                payload_pos = pos + 8
                if cid == b"ds64" and csize >= 24:
                    ds = f.read(24)
                    _, rf64_data_size, _ = struct.unpack("<QQQ", ds)
                elif cid == b"fmt " and csize >= 16:
                    raw = f.read(min(csize, 64))
                    wformat, channels, sample_rate, _, block_align, bps = struct.unpack("<HHIIHH", raw[:16])
                    is_float = False
                    if wformat == 3:
                        is_float = True
                    elif wformat == 0xFFFE and len(raw) >= 40:
                        guid = raw[24:40]
                        if guid == FLOAT_GUID:
                            is_float = True
                        elif guid != PCM_GUID:
                            return None
                    elif wformat != 1:
                        return None
                    fmt = {
                        "channels": channels,
                        "sample_rate": sample_rate,
                        "block_align": block_align,
                        "bps": bps,
                        "is_float": is_float,
                    }
                elif cid == b"data":
                    data_offset = payload_pos
                    if csize == 0xFFFFFFFF and rf64_data_size is not None:
                        data_size = rf64_data_size
                    else:
                        data_size = csize
                    if data_offset + data_size > file_size:
                        data_size = max(0, file_size - data_offset)
                    break
                pos = payload_pos + csize + (csize & 1)
            if not fmt or data_offset is None or fmt["block_align"] <= 0 or fmt["sample_rate"] <= 0:
                return None
            total_frames = data_size // fmt["block_align"]
            duration = total_frames / float(fmt["sample_rate"])
            fmt.update(
                {
                    "data_offset": data_offset,
                    "data_size": data_size,
                    "total_frames": total_frames,
                    "duration": duration,
                }
            )
            return fmt
    except OSError:
        return None


def probe_media(path: str, ffprobe_path: str, ffmpeg_path: str) -> dict:
    size = os.path.getsize(path)
    ext = os.path.splitext(path)[1].lower()
    info = {
        "path": os.path.abspath(path),
        "name": os.path.basename(path),
        "ext": ext,
        "size": size,
        "duration": 0.0,
        "sample_rate": 44100,
        "channels": 2,
        "codec": ext.lstrip(".") or "unknown",
        "bit_rate": 0,
        "probe_source": "none",
    }

    if ffprobe_path and os.path.isfile(ffprobe_path):
        rc, out, _ = run_capture(
            [
                ffprobe_path,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                "-select_streams",
                "a:0",
                path,
            ],
            timeout=20.0,
        )
        if rc == 0 and out:
            try:
                data = json.loads(out)
                fmt = data.get("format") or {}
                streams = data.get("streams") or []
                st = streams[0] if streams else {}
                dur = fmt.get("duration") or st.get("duration")
                if dur and dur != "N/A":
                    info["duration"] = max(0.0, float(dur))
                if st.get("sample_rate"):
                    info["sample_rate"] = int(st["sample_rate"])
                if st.get("channels"):
                    info["channels"] = int(st["channels"])
                if st.get("codec_name"):
                    info["codec"] = str(st["codec_name"])
                br = fmt.get("bit_rate") or st.get("bit_rate")
                if br and str(br).isdigit():
                    info["bit_rate"] = int(br)
                if info["duration"] > 0:
                    info["probe_source"] = "ffprobe"
                    return info
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

    if ffmpeg_path and os.path.isfile(ffmpeg_path):
        _, _, err = run_capture([ffmpeg_path, "-hide_banner", "-nostdin", "-i", path], timeout=20.0)
        m_dur = re.search(r"Duration:\s*(\d+:\d+:\d+(?:\.\d+)?)", err)
        if m_dur:
            info["duration"] = parse_hms(m_dur.group(1))
        m_aud = re.search(r"Stream #.*Audio:\s*([a-zA-Z0-9_]+).*?(\d+)\s*Hz,\s*([^,\r\n]+)", err)
        if m_aud:
            info["codec"] = m_aud.group(1)
            info["sample_rate"] = int(m_aud.group(2))
            layout = m_aud.group(3).strip().lower()
            if "mono" in layout:
                info["channels"] = 1
            elif "stereo" in layout:
                info["channels"] = 2
            else:
                info["channels"] = 2
        if info["duration"] > 0:
            info["probe_source"] = "ffmpeg"
            return info

    wav = parse_wav_header(path)
    if wav:
        info["duration"] = wav["duration"]
        info["sample_rate"] = wav["sample_rate"]
        info["channels"] = wav["channels"]
        info["codec"] = f"wav ({wav['bps']}-bit {'float' if wav['is_float'] else 'pcm'})"
        info["probe_source"] = "wav-header"
    return info


def build_atempo_chain(speed: float) -> list[str]:
    speed = max(0.25, min(4.0, float(speed)))
    filters = []
    while speed > 2.0 + 1e-6:
        filters.append("atempo=2.0")
        speed /= 2.0
    while speed < 0.5 - 1e-6:
        filters.append("atempo=0.5")
        speed /= 0.5
    if abs(speed - 1.0) > 1e-4:
        filters.append(f"atempo={speed:.5f}")
    return filters


def build_clip_filters(clip: dict) -> list[str]:
    src_start = float(clip.get("srcStart", 0.0))
    src_end = float(clip.get("srcEnd", 0.0))
    src_dur = max(0.001, src_end - src_start)
    speed = max(0.25, min(4.0, float(clip.get("speed", 1.0))))
    post_dur = src_dur / speed

    filters = build_atempo_chain(speed)
    if clip.get("reverse"):
        filters.append("areverse")

    fade_in = min(max(0.0, float(clip.get("fadeIn", 0.0))), post_dur)
    fade_out = min(max(0.0, float(clip.get("fadeOut", 0.0))), max(0.0, post_dur - fade_in))
    if fade_in > 0.005:
        filters.append(f"afade=t=in:st=0:d={fade_in:.4f}")
    if fade_out > 0.005:
        st = max(0.0, post_dur - fade_out)
        filters.append(f"afade=t=out:st={st:.4f}:d={fade_out:.4f}")

    gain_db = max(-30.0, min(30.0, float(clip.get("gainDb", 0.0))))
    if abs(gain_db) > 0.05:
        filters.append(f"volume={gain_db:.2f}dB")
    return filters


def build_eq_filters(eq: dict | None) -> list[str]:
    if not eq:
        return []
    out = []
    for key, freq, q in (("low", 120, 0.8), ("mid", 1000, 1.0), ("high", 8000, 0.8)):
        try:
            g = max(-18.0, min(18.0, float(eq.get(key, 0.0))))
        except (TypeError, ValueError):
            g = 0.0
        if abs(g) > 0.05:
            out.append(f"equalizer=f={freq}:t=q:w={q}:g={g:.2f}")
    return out


def parse_range_header(header: str, file_size: int) -> tuple[int, int] | None:
    if not header or not header.startswith("bytes="):
        return None
    spec = header[6:].split(",")[0].strip()
    if "-" not in spec:
        return None
    s_part, e_part = spec.split("-", 1)
    try:
        if s_part == "":
            suffix = int(e_part)
            if suffix <= 0:
                return None
            start = max(0, file_size - suffix)
            return start, file_size - 1
        start = int(s_part)
        end = int(e_part) if e_part != "" else file_size - 1
        if start < 0 or start >= file_size or end < start:
            return None
        return start, min(end, file_size - 1)
    except ValueError:
        return None


class LocalStreamServer:
    """Loopback-only HTTP server serving UI and byte-range local audio streams."""

    def __init__(self, ui_html_path: str):
        self.token = uuid.uuid4().hex
        self.ui_html_path = ui_html_path
        self.media_map: dict[str, str] = {}
        self.lock = threading.Lock()
        self.httpd = self._build_server()
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def register_media(self, path: str) -> str:
        media_id = uuid.uuid4().hex[:16]
        with self.lock:
            self.media_map[media_id] = os.path.abspath(path)
        return f"http://127.0.0.1:{self.port}/audio/{self.token}/{media_id}"

    def ui_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/ui/{self.token}/index.html"

    def shutdown(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass

    def _build_server(self) -> ThreadingHTTPServer:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_HEAD(self):
                self._dispatch(head_only=True)

            def do_GET(self):
                self._dispatch(head_only=False)

            def _dispatch(self, head_only: bool):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                if path == f"/ui/{parent.token}/index.html":
                    self._serve_ui(head_only)
                    return

                prefix = f"/audio/{parent.token}/"
                if path.startswith(prefix):
                    media_id = path[len(prefix):]
                    with parent.lock:
                        file_path = parent.media_map.get(media_id)
                    if file_path and os.path.isfile(file_path):
                        self._serve_audio(file_path, head_only)
                        return

                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _serve_ui(self, head_only: bool):
                try:
                    with open(parent.ui_html_path, "rb") as f:
                        body = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(body)
                except OSError:
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def _serve_audio(self, file_path: str, head_only: bool):
                try:
                    file_size = os.path.getsize(file_path)
                    ext = os.path.splitext(file_path)[1].lower()
                    ctype = MIME_MAP.get(ext) or mimetypes.guess_type(file_path)[0] or "application/octet-stream"
                    rng_header = self.headers.get("Range")
                    if rng_header:
                        rng = parse_range_header(rng_header, file_size)
                        if rng is None:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{file_size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        start, end = rng
                        length = end - start + 1
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    else:
                        start, end = 0, max(0, file_size - 1)
                        length = file_size
                        self.send_response(200)

                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()

                    if head_only or length == 0:
                        return

                    chunk_size = 256 * 1024
                    remaining = length
                    with open(file_path, "rb") as f:
                        f.seek(start)
                        while remaining > 0:
                            buf = f.read(min(chunk_size, remaining))
                            if not buf:
                                break
                            self.wfile.write(buf)
                            remaining -= len(buf)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

        class ReusableServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        return ReusableServer(("127.0.0.1", 0), Handler)


class WaveCutApi:
    """Exposed to JavaScript via window.pywebview.api (private attrs start with _)."""

    def __init__(self, server: LocalStreamServer):
        self._server = server
        self._window = None
        self._cfg = load_config()
        self._ffmpeg = ""
        self._ffprobe = ""
        self._ffmpeg_version = ""
        self._encoders: dict[str, bool] = {}
        self._current_media: dict | None = None
        self._peak_jobs: dict[str, dict] = {}
        self._active_peak_job = ""
        self._export_jobs: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._refresh_tools()

    def _attach_window(self, window) -> None:
        self._window = window

    def _refresh_tools(self) -> None:
        self._ffmpeg = find_binary("ffmpeg", self._cfg.get("ffmpeg_path", ""))
        self._ffprobe = find_binary("ffprobe", self._cfg.get("ffprobe_path", ""))
        self._ffmpeg_version, self._encoders = probe_ffmpeg_info(self._ffmpeg)

    def _status_payload(self, message: str = "") -> dict:
        return {
            "ffmpeg": self._ffmpeg,
            "ffprobe": self._ffprobe,
            "ffmpeg_version": self._ffmpeg_version,
            "encoders": dict(self._encoders),
            "config_path": config_file_path(),
            "exe_dir": app_dir(),
            "media": self._current_media,
            "message": message,
        }

    def get_status(self) -> dict:
        return self._status_payload()

    def rescan_ffmpeg(self) -> dict:
        self._refresh_tools()
        if self._ffmpeg and self._ffprobe:
            msg = "Found both ffmpeg and ffprobe."
        elif self._ffmpeg:
            msg = "Found ffmpeg (ffprobe missing; metadata falls back to ffmpeg -i)."
        elif self._ffprobe:
            msg = "Found ffprobe only. Locate ffmpeg.exe to enable full editing/export."
        else:
            msg = "Neither ffmpeg nor ffprobe found yet."
        return self._status_payload(msg)

    def reset_ffmpeg_paths(self) -> dict:
        self._cfg.pop("ffmpeg_path", None)
        self._cfg.pop("ffprobe_path", None)
        save_config(self._cfg)
        return self.rescan_ffmpeg()

    def locate_ffmpeg_folder(self) -> dict:
        res = self._window.create_file_dialog(dialog_kind("FOLDER"), directory=app_dir())
        folder = first_dialog_path(res)
        if not folder or not os.path.isdir(folder):
            return {"cancelled": True, **self._status_payload()}

        found_ff = ""
        found_fp = ""
        for sub in (folder, os.path.join(folder, "bin")):
            if not found_ff:
                for n in binary_names("ffmpeg"):
                    cand = os.path.join(sub, n)
                    if os.path.isfile(cand):
                        found_ff = os.path.abspath(cand)
                        break
            if not found_fp:
                for n in binary_names("ffprobe"):
                    cand = os.path.join(sub, n)
                    if os.path.isfile(cand):
                        found_fp = os.path.abspath(cand)
                        break

        if found_ff:
            self._cfg["ffmpeg_path"] = found_ff
        if found_fp:
            self._cfg["ffprobe_path"] = found_fp
        save_config(self._cfg)
        self._refresh_tools()

        if found_ff and found_fp:
            msg = "Saved ffmpeg and ffprobe from selected folder."
        elif found_ff:
            msg = "Saved ffmpeg (ffprobe wasn't in that folder; editing still works)."
        elif found_fp:
            msg = "Found ffprobe only — ffmpeg.exe wasn't in that folder."
        else:
            msg = "No ffmpeg.exe or ffprobe.exe found in that folder (or its bin subfolder)."
        return {"cancelled": False, **self._status_payload(msg)}

    def locate_binary(self, kind: str) -> dict:
        if kind not in ("ffmpeg", "ffprobe"):
            return self._status_payload("Unknown binary type.")
        label = f"{kind}.exe" if os.name == "nt" else kind
        res = self._window.create_file_dialog(
            dialog_kind("OPEN"),
            directory=app_dir(),
            file_types=(f"{label} ({label};*.exe)", "All Files (*.*)"),
        )
        chosen = first_dialog_path(res)
        if not chosen or not os.path.isfile(chosen):
            return {"cancelled": True, **self._status_payload()}
        self._cfg[f"{kind}_path"] = os.path.abspath(chosen)
        save_config(self._cfg)
        self._refresh_tools()
        return {"cancelled": False, **self._status_payload(f"Saved {label} path.")}

    def _load_media_path(self, path: str) -> dict:
        if not path or not os.path.isfile(path):
            return {"ok": False, "error": "File does not exist."}
        info = probe_media(path, self._ffprobe, self._ffmpeg)
        info["stream_url"] = self._server.register_media(path)
        self._current_media = info
        peak_job_id = self._start_peak_scan(info)
        return {"ok": True, "cancelled": False, "media": info, "peak_job_id": peak_job_id}

    def open_audio_dialog(self) -> dict:
        start_dir = os.path.dirname(self._current_media["path"]) if self._current_media else ""
        res = self._window.create_file_dialog(
            dialog_kind("OPEN"),
            directory=start_dir,
            file_types=AUDIO_EXT_FILTER,
        )
        chosen = first_dialog_path(res)
        if not chosen:
            return {"ok": False, "cancelled": True}
        return self._load_media_path(chosen)

    def _start_peak_scan(self, media: dict) -> str:
        # Cancel any prior peak scan
        with self._lock:
            prev = self._peak_jobs.get(self._active_peak_job)
            if prev and prev.get("status") == "running":
                prev["cancelled"] = True
                proc = prev.get("proc")
                if proc and proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            job_id = uuid.uuid4().hex[:12]
            job = {
                "status": "running",
                "progress": 0.0,
                "message": "Scanning waveform...",
                "peaks": [],
                "cancelled": False,
                "proc": None,
            }
            self._peak_jobs[job_id] = job
            self._active_peak_job = job_id

        t = threading.Thread(target=self._run_peak_scan, args=(job, media), daemon=True)
        t.start()
        return job_id

    def _run_peak_scan(self, job: dict, media: dict) -> None:
        path = media["path"]
        duration = float(media.get("duration") or 0.0)
        try:
            if self._ffmpeg and os.path.isfile(self._ffmpeg) and duration > 0:
                self._scan_peaks_ffmpeg(job, path, duration)
            else:
                wav = parse_wav_header(path)
                if wav:
                    self._scan_peaks_wav(job, path, wav)
                else:
                    job["status"] = "error"
                    job["message"] = "Locate ffmpeg.exe to draw waveforms for compressed audio formats."
        except Exception as exc:
            if not job["cancelled"]:
                job["status"] = "error"
                job["message"] = str(exc)

    def _scan_peaks_ffmpeg(self, job: dict, path: str, duration: float) -> None:
        if duration <= 1800:
            scan_sr = 1000
        elif duration <= 7200:
            scan_sr = 500
        else:
            scan_sr = 250

        est_samples = max(NUM_PEAK_BUCKETS, int(duration * scan_sr))
        mins = [32767] * NUM_PEAK_BUCKETS
        maxs = [-32768] * NUM_PEAK_BUCKETS
        has_val = [False] * NUM_PEAK_BUCKETS

        cmd = [
            self._ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-i",
            path,
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(scan_sr),
            "-f",
            "s16le",
            "pipe:1",
        ]
        stderr_buf: deque = deque(maxlen=25)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_kwargs(),
        )
        job["proc"] = proc
        err_thread = threading.Thread(target=drain_lines, args=(proc.stderr, stderr_buf), daemon=True)
        err_thread.start()

        sample_idx = 0
        leftover = b""
        while not job["cancelled"]:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            data = leftover + chunk
            usable = len(data) - (len(data) % 2)
            leftover = data[usable:]
            if usable == 0:
                continue

            arr = array.array("h")
            arr.frombytes(data[:usable])
            if sys.byteorder != "little":
                arr.byteswap()
            n = len(arr)

            # Group directly into buckets without per-sample Python loops
            pos = 0
            while pos < n:
                b = int((sample_idx + pos) * NUM_PEAK_BUCKETS / est_samples)
                if b >= NUM_PEAK_BUCKETS:
                    b = NUM_PEAK_BUCKETS - 1
                    end_pos = n
                else:
                    next_sample = int(((b + 1) * est_samples + NUM_PEAK_BUCKETS - 1) / NUM_PEAK_BUCKETS)
                    end_pos = min(n, max(pos + 1, next_sample - sample_idx))
                seg = arr[pos:end_pos]
                lo = min(seg)
                hi = max(seg)
                if not has_val[b] or lo < mins[b]:
                    mins[b] = lo
                if not has_val[b] or hi > maxs[b]:
                    maxs[b] = hi
                has_val[b] = True
                pos = end_pos

            sample_idx += n
            job["progress"] = min(99.0, (sample_idx / float(est_samples)) * 100.0)

        try:
            proc.stdout.close()
        except Exception:
            pass
        rc = proc.wait()
        err_thread.join(timeout=1.0)

        if job["cancelled"]:
            return
        if rc != 0 and sample_idx == 0:
            job["status"] = "error"
            job["message"] = " | ".join(stderr_buf) or "FFmpeg failed while scanning waveform."
            return

        peaks = []
        scale = 1000.0 / 32768.0
        for i in range(NUM_PEAK_BUCKETS):
            if has_val[i]:
                peaks.append(int(round(mins[i] * scale)))
                peaks.append(int(round(maxs[i] * scale)))
            else:
                peaks.append(0)
                peaks.append(0)

        job["peaks"] = peaks
        job["progress"] = 100.0
        job["message"] = "Waveform ready."
        job["status"] = "done"

    def _scan_peaks_wav(self, job: dict, path: str, wav: dict) -> None:
        total_frames = max(1, wav["total_frames"])
        block_align = wav["block_align"]
        bps = wav["bps"]
        is_float = wav["is_float"]
        data_offset = wav["data_offset"]
        data_size = wav["data_size"]
        stride_frames = max(1, total_frames // (NUM_PEAK_BUCKETS * 24))

        mins = [1000] * NUM_PEAK_BUCKETS
        maxs = [-1000] * NUM_PEAK_BUCKETS
        has_val = [False] * NUM_PEAK_BUCKETS

        bytes_per_sample = bps // 8
        with open(path, "rb") as f:
            for b in range(NUM_PEAK_BUCKETS):
                if job["cancelled"]:
                    return
                f0 = int(b * total_frames / NUM_PEAK_BUCKETS)
                f1 = max(f0 + 1, int((b + 1) * total_frames / NUM_PEAK_BUCKETS))
                step = max(1, (f1 - f0) // 24)
                lo = 1.0
                hi = -1.0
                for fi in range(f0, f1, step):
                    off = data_offset + fi * block_align
                    if off + bytes_per_sample > data_offset + data_size:
                        break
                    f.seek(off)
                    raw = f.read(bytes_per_sample)
                    if len(raw) < bytes_per_sample:
                        break
                    if is_float and bps == 32:
                        val = max(-1.0, min(1.0, struct.unpack("<f", raw)[0]))
                    elif bps == 8:
                        val = (raw[0] - 128) / 128.0
                    elif bps == 16:
                        val = struct.unpack("<h", raw)[0] / 32768.0
                    elif bps == 24:
                        v = raw[0] | (raw[1] << 8) | (raw[2] << 16)
                        if v & 0x800000:
                            v -= 0x1000000
                        val = v / 8388608.0
                    elif bps == 32:
                        val = struct.unpack("<i", raw)[0] / 2147483648.0
                    else:
                        val = 0.0
                    if val < lo:
                        lo = val
                    if val > hi:
                        hi = val
                mins[b] = int(round(lo * 1000))
                maxs[b] = int(round(hi * 1000))
                has_val[b] = True
                if b % 40 == 0:
                    job["progress"] = (b / float(NUM_PEAK_BUCKETS)) * 100.0

        peaks = []
        for i in range(NUM_PEAK_BUCKETS):
            if has_val[i]:
                peaks.extend([mins[i], maxs[i]])
            else:
                peaks.extend([0, 0])
        job["peaks"] = peaks
        job["progress"] = 100.0
        job["message"] = "Waveform ready (WAV fast scan)."
        job["status"] = "done"

    def get_peak_status(self, job_id: str) -> dict:
        job = self._peak_jobs.get(job_id)
        if not job:
            return {"status": "error", "progress": 0, "message": "Unknown scan job."}
        out = {
            "status": job["status"],
            "progress": round(job["progress"], 1),
            "message": job["message"],
        }
        if job["status"] == "done":
            out["peaks"] = job["peaks"]
        return out

    def save_project(self, project_json: str) -> dict:
        default_name = "project.wcut.json"
        if self._current_media:
            stem = os.path.splitext(self._current_media["name"])[0]
            default_name = f"{stem}.wcut.json"
        res = self._window.create_file_dialog(
            dialog_kind("SAVE"),
            save_filename=default_name,
            file_types=("WaveCut Project (*.json)", "All Files (*.*)"),
        )
        out_path = first_dialog_path(res)
        if not out_path:
            return {"ok": False, "cancelled": True}
        if not out_path.lower().endswith(".json"):
            out_path += ".wcut.json"
        try:
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(project_json)
            return {"ok": True, "path": out_path}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    def load_project(self) -> dict:
        res = self._window.create_file_dialog(
            dialog_kind("OPEN"),
            file_types=("WaveCut Project (*.json)", "All Files (*.*)"),
        )
        in_path = first_dialog_path(res)
        if not in_path:
            return {"ok": False, "cancelled": True}
        try:
            with open(in_path, "r", encoding="utf-8") as f:
                proj = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": f"Failed to read project: {exc}"}

        src = proj.get("filePath", "")
        if not src or not os.path.isfile(src):
            return {"ok": False, "error": f"Original audio file not found:\n{src}"}
        loaded = self._load_media_path(src)
        if not loaded.get("ok"):
            return loaded
        loaded["project"] = proj
        return loaded

    def start_export(self, payload: dict) -> dict:
        if not self._ffmpeg or not os.path.isfile(self._ffmpeg):
            return {"ok": False, "error": "ffmpeg.exe is not configured yet. Click the FFmpeg pill to locate it."}
        if not self._current_media:
            return {"ok": False, "error": "Load an audio file first."}

        mode = payload.get("mode", "single")  # single | batch | lossless
        fmt = payload.get("format", "wav16")
        bitrate = str(payload.get("bitrate", "192k"))
        eq = payload.get("eq") or {}
        clips = [
            c
            for c in (payload.get("clips") or [])
            if not c.get("muted") and float(c.get("srcEnd", 0)) - float(c.get("srcStart", 0)) > 0.005
        ]
        if not clips:
            return {"ok": False, "error": "No unmuted clips to export."}

        src_path = self._current_media["path"]
        stem = os.path.splitext(self._current_media["name"])[0]
        src_ext = self._current_media["ext"] or ".wav"

        fmt_ext_map = {
            "wav16": ".wav",
            "wav24": ".wav",
            "mp3": ".mp3",
            "m4a": ".m4a",
            "flac": ".flac",
            "copy": src_ext,
        }
        ext = fmt_ext_map.get(fmt, ".wav")
        if mode == "lossless":
            ext = src_ext

        if mode == "batch":
            res = self._window.create_file_dialog(
                dialog_kind("FOLDER"),
                directory=os.path.dirname(src_path),
            )
            target = first_dialog_path(res)
            if not target or not os.path.isdir(target):
                return {"ok": False, "cancelled": True}
        else:
            suffix = "_cut" if mode == "lossless" else "_edited"
            res = self._window.create_file_dialog(
                dialog_kind("SAVE"),
                directory=os.path.dirname(src_path),
                save_filename=f"{stem}{suffix}{ext}",
                file_types=(f"{ext.upper().lstrip('.')} File (*{ext})", "All Files (*.*)"),
            )
            target = first_dialog_path(res)
            if not target:
                return {"ok": False, "cancelled": True}
            if not target.lower().endswith(ext.lower()):
                target += ext

        job_id = uuid.uuid4().hex[:12]
        job = {
            "status": "running",
            "progress": 0.0,
            "stage": "Preparing export...",
            "message": "",
            "output": target,
            "cancelled": False,
            "proc": None,
        }
        self._export_jobs[job_id] = job
        t = threading.Thread(
            target=self._run_export,
            args=(job, self._current_media, clips, eq, mode, fmt, bitrate, target, ext),
            daemon=True,
        )
        t.start()
        return {"ok": True, "cancelled": False, "job_id": job_id, "target": target}

    def _encoder_args(self, fmt: str, bitrate: str, est_wav_bytes: int = 0) -> list[str]:
        if fmt == "wav16":
            args = ["-c:a", "pcm_s16le"]
            if est_wav_bytes >= RF64_THRESHOLD_BYTES:
                args += ["-rf64", "auto"]
            return args
        if fmt == "wav24":
            args = ["-c:a", "pcm_s24le"]
            if est_wav_bytes >= RF64_THRESHOLD_BYTES:
                args += ["-rf64", "auto"]
            return args
        if fmt == "mp3":
            return ["-c:a", "libmp3lame", "-b:a", bitrate]
        if fmt == "m4a":
            return ["-c:a", "aac", "-b:a", bitrate, "-movflags", "+faststart"]
        if fmt == "flac":
            return ["-c:a", "flac"]
        return ["-c", "copy"]

    def _run_ffmpeg_with_progress(
        self,
        job: dict,
        cmd: list[str],
        expected_dur: float,
        p_start: float,
        p_span: float,
    ) -> tuple[bool, str]:
        stderr_buf: deque = deque(maxlen=40)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs(),
        )
        job["proc"] = proc
        err_thread = threading.Thread(target=drain_lines, args=(proc.stderr, stderr_buf), daemon=True)
        err_thread.start()

        expected_dur = max(0.05, expected_dur)
        try:
            for line in proc.stdout:
                if job["cancelled"]:
                    break
                line = line.strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    val = line.split("=", 1)[1].strip()
                    if val.lstrip("-").isdigit():
                        sec = max(0.0, int(val) / 1_000_000.0)
                        frac = min(1.0, sec / expected_dur)
                        job["progress"] = p_start + frac * p_span
                elif line == "progress=end":
                    job["progress"] = p_start + p_span
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

        if job["cancelled"] and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            err_thread.join(timeout=1.0)
            return False, "Cancelled."

        rc = proc.wait()
        err_thread.join(timeout=1.0)
        job["proc"] = None
        if job["cancelled"]:
            return False, "Cancelled."
        if rc != 0:
            tail = " | ".join(list(stderr_buf)[-6:])
            return False, tail or f"FFmpeg exited with code {rc}."
        return True, ""

    def _run_export(
        self,
        job: dict,
        media: dict,
        clips: list[dict],
        eq: dict,
        mode: str,
        fmt: str,
        bitrate: str,
        target: str,
        ext: str,
    ) -> None:
        src_path = media["path"]
        stem = os.path.splitext(media["name"])[0]
        src_sr = int(media.get("sample_rate") or 44100)
        out_sr = src_sr if 8000 <= src_sr <= 192000 else 44100
        out_ch = max(1, min(2, int(media.get("channels") or 2)))
        eq_filters = build_eq_filters(eq)

        clip_post_durs = [
            max(0.001, (float(c["srcEnd"]) - float(c["srcStart"])) / max(0.25, min(4.0, float(c.get("speed", 1.0)))))
            for c in clips
        ]
        total_post_dur = sum(clip_post_durs)

        try:
            # 1) Batch export: each clip straight to folder
            if mode == "batch":
                pad = max(3, len(str(len(clips))))
                done_dur = 0.0
                for idx, (clip, post_dur) in enumerate(zip(clips, clip_post_durs), start=1):
                    if job["cancelled"]:
                        break
                    out_file = os.path.join(target, f"{stem}_{idx:0{pad}d}{ext}")
                    job["stage"] = f"Exporting clip {idx} of {len(clips)}..."
                    src_start = float(clip["srcStart"])
                    src_dur = float(clip["srcEnd"]) - src_start
                    filters = build_clip_filters(clip) + eq_filters
                    bps = 3 if fmt == "wav24" else 2
                    est_bytes = int(post_dur * out_sr * out_ch * bps)
                    cmd = [
                        self._ffmpeg, "-y", "-nostdin",
                        "-ss", f"{src_start:.6f}", "-t", f"{src_dur:.6f}",
                        "-i", src_path, "-vn",
                        "-ac", str(out_ch), "-ar", str(out_sr),
                    ]
                    if filters:
                        cmd += ["-af", ",".join(filters)]
                    cmd += self._encoder_args(fmt, bitrate, est_bytes)
                    cmd += ["-progress", "pipe:1", "-nostats", out_file]
                    span = (post_dur / max(0.001, total_post_dur)) * 100.0
                    ok, msg = self._run_ffmpeg_with_progress(job, cmd, post_dur, (done_dur / max(0.001, total_post_dur)) * 100.0, span)
                    if not ok:
                        job["status"] = "cancelled" if job["cancelled"] else "error"
                        job["message"] = msg
                        return
                    done_dur += post_dur
                job["status"] = "done"
                job["progress"] = 100.0
                job["stage"] = "Complete"
                job["message"] = f"Exported {len(clips)} clips to {target}"
                return

            # 2) Lossless cut (-c copy)
            if mode == "lossless":
                if len(clips) == 1:
                    c = clips[0]
                    src_start = float(c["srcStart"])
                    src_dur = float(c["srcEnd"]) - src_start
                    job["stage"] = "Lossless cutting..."
                    cmd = [
                        self._ffmpeg, "-y", "-nostdin",
                        "-ss", f"{src_start:.6f}", "-t", f"{src_dur:.6f}",
                        "-i", src_path, "-vn", "-c", "copy",
                        "-progress", "pipe:1", "-nostats", target,
                    ]
                    ok, msg = self._run_ffmpeg_with_progress(job, cmd, src_dur, 0.0, 100.0)
                    if not ok:
                        self._cleanup_partial(target, job["cancelled"])
                        job["status"] = "cancelled" if job["cancelled"] else "error"
                        job["message"] = msg
                        return
                else:
                    with tempfile.TemporaryDirectory(prefix="wavecut_") as tmpdir:
                        seg_names = []
                        done_dur = 0.0
                        total_src = sum(float(c["srcEnd"]) - float(c["srcStart"]) for c in clips)
                        for idx, c in enumerate(clips, start=1):
                            if job["cancelled"]:
                                break
                            seg_name = f"seg_{idx:05d}{ext}"
                            seg_path = os.path.join(tmpdir, seg_name)
                            seg_names.append(seg_name)
                            src_start = float(c["srcStart"])
                            src_dur = float(c["srcEnd"]) - src_start
                            job["stage"] = f"Cutting segment {idx} of {len(clips)}..."
                            cmd = [
                                self._ffmpeg, "-y", "-nostdin",
                                "-ss", f"{src_start:.6f}", "-t", f"{src_dur:.6f}",
                                "-i", src_path, "-vn", "-c", "copy",
                                "-progress", "pipe:1", "-nostats", seg_path,
                            ]
                            span = (src_dur / max(0.001, total_src)) * 75.0
                            ok, msg = self._run_ffmpeg_with_progress(job, cmd, src_dur, (done_dur / max(0.001, total_src)) * 75.0, span)
                            if not ok:
                                job["status"] = "cancelled" if job["cancelled"] else "error"
                                job["message"] = msg
                                return
                            done_dur += src_dur
                        concat_txt = os.path.join(tmpdir, "concat.txt")
                        with open(concat_txt, "w", encoding="utf-8") as cf:
                            for sn in seg_names:
                                cf.write(f"file '{sn}'\n")
                        job["stage"] = "Joining segments losslessly..."
                        cmd = [
                            self._ffmpeg, "-y", "-nostdin",
                            "-f", "concat", "-safe", "0", "-i", concat_txt,
                            "-c", "copy", "-progress", "pipe:1", "-nostats", target,
                        ]
                        ok, msg = self._run_ffmpeg_with_progress(job, cmd, total_src, 75.0, 25.0)
                        if not ok:
                            self._cleanup_partial(target, job["cancelled"])
                            job["status"] = "cancelled" if job["cancelled"] else "error"
                            job["message"] = msg
                            return
                job["status"] = "done"
                job["progress"] = 100.0
                job["stage"] = "Complete"
                job["message"] = f"Saved lossless cut: {os.path.basename(target)}"
                return

            # 3) Full edited render (single clip direct, multi-clip two-stage pipeline)
            bps = 3 if fmt in ("wav24", "flac") else 2
            est_wav_bytes = int(total_post_dur * out_sr * out_ch * bps)
            if len(clips) == 1:
                c = clips[0]
                src_start = float(c["srcStart"])
                src_dur = float(c["srcEnd"]) - src_start
                filters = build_clip_filters(c) + eq_filters
                job["stage"] = "Rendering audio..."
                cmd = [
                    self._ffmpeg, "-y", "-nostdin",
                    "-ss", f"{src_start:.6f}", "-t", f"{src_dur:.6f}",
                    "-i", src_path, "-vn",
                    "-ac", str(out_ch), "-ar", str(out_sr),
                ]
                if filters:
                    cmd += ["-af", ",".join(filters)]
                cmd += self._encoder_args(fmt, bitrate, est_wav_bytes)
                cmd += ["-progress", "pipe:1", "-nostats", target]
                ok, msg = self._run_ffmpeg_with_progress(job, cmd, clip_post_durs[0], 0.0, 100.0)
                if not ok:
                    self._cleanup_partial(target, job["cancelled"])
                    job["status"] = "cancelled" if job["cancelled"] else "error"
                    job["message"] = msg
                    return
            else:
                tmp_codec = "pcm_s24le" if fmt in ("wav24", "flac") else "pcm_s16le"
                with tempfile.TemporaryDirectory(prefix="wavecut_") as tmpdir:
                    seg_names = []
                    done_dur = 0.0
                    for idx, (c, post_dur) in enumerate(zip(clips, clip_post_durs), start=1):
                        if job["cancelled"]:
                            break
                        seg_name = f"seg_{idx:05d}.wav"
                        seg_path = os.path.join(tmpdir, seg_name)
                        seg_names.append(seg_name)
                        src_start = float(c["srcStart"])
                        src_dur = float(c["srcEnd"]) - src_start
                        filters = build_clip_filters(c)
                        seg_bytes = int(post_dur * out_sr * out_ch * bps)
                        job["stage"] = f"Rendering clip {idx} of {len(clips)}..."
                        cmd = [
                            self._ffmpeg, "-y", "-nostdin",
                            "-ss", f"{src_start:.6f}", "-t", f"{src_dur:.6f}",
                            "-i", src_path, "-vn",
                            "-ac", str(out_ch), "-ar", str(out_sr),
                        ]
                        if filters:
                            cmd += ["-af", ",".join(filters)]
                        cmd += ["-c:a", tmp_codec]
                        if seg_bytes >= RF64_THRESHOLD_BYTES:
                            cmd += ["-rf64", "auto"]
                        cmd += ["-progress", "pipe:1", "-nostats", seg_path]
                        span = (post_dur / max(0.001, total_post_dur)) * 75.0
                        ok, msg = self._run_ffmpeg_with_progress(job, cmd, post_dur, (done_dur / max(0.001, total_post_dur)) * 75.0, span)
                        if not ok:
                            job["status"] = "cancelled" if job["cancelled"] else "error"
                            job["message"] = msg
                            return
                        done_dur += post_dur

                    concat_txt = os.path.join(tmpdir, "concat.txt")
                    with open(concat_txt, "w", encoding="utf-8") as cf:
                        for sn in seg_names:
                            cf.write(f"file '{sn}'\n")
                    job["stage"] = "Joining clips & encoding..."
                    cmd = [
                        self._ffmpeg, "-y", "-nostdin",
                        "-f", "concat", "-safe", "0", "-i", concat_txt,
                    ]
                    if eq_filters:
                        cmd += ["-af", ",".join(eq_filters)]
                    cmd += self._encoder_args(fmt, bitrate, est_wav_bytes)
                    cmd += ["-progress", "pipe:1", "-nostats", target]
                    ok, msg = self._run_ffmpeg_with_progress(job, cmd, total_post_dur, 75.0, 25.0)
                    if not ok:
                        self._cleanup_partial(target, job["cancelled"])
                        job["status"] = "cancelled" if job["cancelled"] else "error"
                        job["message"] = msg
                        return

            job["status"] = "done"
            job["progress"] = 100.0
            job["stage"] = "Complete"
            job["message"] = f"Saved: {os.path.basename(target)}"
        except Exception as exc:
            job["status"] = "error"
            job["message"] = str(exc)

    def _cleanup_partial(self, path: str, cancelled: bool) -> None:
        if cancelled and path and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def get_export_status(self, job_id: str) -> dict:
        job = self._export_jobs.get(job_id)
        if not job:
            return {"status": "error", "progress": 0, "stage": "", "message": "Unknown export job."}
        return {
            "status": job["status"],
            "progress": round(job["progress"], 1),
            "stage": job["stage"],
            "message": job["message"],
            "output": job["output"],
        }

    def cancel_export(self, job_id: str) -> dict:
        job = self._export_jobs.get(job_id)
        if not job:
            return {"ok": False}
        job["cancelled"] = True
        proc = job.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        return {"ok": True}

    def open_in_explorer(self, path: str) -> dict:
        if not path:
            return {"ok": False}
        norm = os.path.normpath(path)
        try:
            if os.name == "nt":
                if os.path.isdir(norm):
                    subprocess.Popen(["explorer", norm])
                else:
                    subprocess.Popen(["explorer", f"/select,{norm}"])
            return {"ok": True}
        except OSError:
            return {"ok": False}

    def _terminate_all(self) -> None:
        for pool in (self._peak_jobs, self._export_jobs):
            for job in pool.values():
                job["cancelled"] = True
                proc = job.get("proc")
                if proc and proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass


def main() -> None:
    ui_html = resource_path(os.path.join("ui", "index.html"))
    server = LocalStreamServer(ui_html)
    api = WaveCutApi(server)
    window = webview.create_window(
        "WaveCut Studio",
        url=server.ui_url(),
        js_api=api,
        width=1280,
        height=780,
        min_size=(940, 620),
        background_color="#0f1117",
    )
    api._attach_window(window)

    def on_closing():
        api._terminate_all()
        server.shutdown()

    window.events.closing += on_closing
    webview.start(debug=False)


if __name__ == "__main__":
    main()