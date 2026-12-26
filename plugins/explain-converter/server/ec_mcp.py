#!/usr/bin/env python3
"""Explain Converter — local MCP server (stdio) for Claude.

It runs the engine that is INSIDE the installed Explain Converter app, with the same command line the app uses
(ecgui/core/engine.py: convert_args / inspect_args). Nothing in the app or the engine is changed, so a video made
here is the same video the app makes, at the same speed.

Python standard library only (3.8+). One conversion at a time, like the app.
Environment (optional): EC_APP_PATH (the .app or the Windows install folder), EC_ENGINE_CMD (JSON list, development),
EC_FONTS_DIR (development), EC_PLUGIN_DIR (logs/state folder).
"""
from __future__ import annotations

import base64
import collections
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ec_edit  # noqa: E402

SERVER_VERSION = "1.2.0"
EVENT_PREFIX = "@@EC "
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
RESOLUTIONS = ["1080p", "720p", "480p", "360p", "1440p", "2160p", "original"]
QUALITIES = ["balanced", "high", "maximum", "small"]
TEMPLATE = "{project} — {video}"          # the engine's name template (explain_converter/outputs.py)


# ------------------------------------------------------------------ where things are
def plugin_dir() -> str:
    d = os.environ.get("EC_PLUGIN_DIR")
    if not d:
        if IS_MAC:
            d = os.path.expanduser("~/Library/Application Support/ExplainConverter/claude-plugin")
        elif IS_WIN:
            d = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "ExplainConverter", "claude-plugin")
        else:
            d = os.path.join(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")),
                             "ExplainConverter", "claude-plugin")
    os.makedirs(os.path.join(d, "logs"), exist_ok=True)
    return d


def app_settings() -> dict:
    """The app's own saved settings (so a video made here uses what was chosen in the app)."""
    if IS_MAC:
        p = os.path.expanduser("~/Library/Application Support/ExplainConverter/gui/state.json")
    else:
        p = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "ExplainConverter", "gui", "state.json")
    out = dict(resolution="1080p", quality="balanced", speed="balanced", encoder="x264", custom_quality=False,
               crf=20, preset="veryfast", extra_fonts=None)
    try:
        with open(p, encoding="utf-8") as fh:
            s = (json.load(fh) or {}).get("settings") or {}
        out.update({k: s[k] for k in out if k in s})
    except (OSError, ValueError, AttributeError):
        pass
    if out["resolution"] not in RESOLUTIONS:
        out["resolution"] = "1080p"
    if out["quality"] not in QUALITIES:
        out["quality"] = "balanced"
    return out


def find_app() -> dict:
    """{ok, engine: [cmd...], fonts: dir|None, app: path, version} for the installed app."""
    dev = os.environ.get("EC_ENGINE_CMD")
    if dev:
        return dict(ok=True, engine=json.loads(dev), fonts=os.environ.get("EC_FONTS_DIR"), app="(development)",
                    version="dev")
    cands = []
    if os.environ.get("EC_APP_PATH"):
        cands.append(os.environ["EC_APP_PATH"])
    if IS_MAC:
        cands += ["/Applications/Explain Converter.app", os.path.expanduser("~/Applications/Explain Converter.app")]
        for app in cands:
            exe_name = "ExplainConverter"
            version = None
            try:
                with open(os.path.join(app, "Contents", "Info.plist"), "rb") as fh:
                    pl = plistlib.load(fh)
                exe_name = pl.get("CFBundleExecutable") or exe_name
                version = pl.get("CFBundleShortVersionString")
            except (OSError, ValueError, plistlib.InvalidFileException):
                pass
            exe = os.path.join(app, "Contents", "MacOS", exe_name)
            if os.path.isfile(exe):
                fonts = next((d for d in (os.path.join(app, "Contents", "Resources", "fonts"),
                                          os.path.join(app, "Contents", "Frameworks", "fonts")) if os.path.isdir(d)), None)
                return dict(ok=True, engine=[exe, "-m", "explain_converter"], fonts=fonts, app=app, version=version)
    elif IS_WIN:
        cands.append(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Explain Converter"))
        for app in cands:
            exe = os.path.join(app, "ExplainConverterEngine.exe")
            if os.path.isfile(exe):
                fonts = next((d for d in (os.path.join(app, "_internal", "fonts"), os.path.join(app, "fonts"))
                              if os.path.isdir(d)), None)
                return dict(ok=True, engine=[exe, "-m", "explain_converter"], fonts=fonts, app=app, version=None)
    return dict(ok=False, error="Explain Converter is not installed (looked in: " + "; ".join(cands) + ")")


def font_args(app: dict, settings: dict) -> list:
    out = []
    for d in (app.get("fonts"), settings.get("extra_fonts")):
        if d and os.path.isdir(d):
            out += ["--fonts-dir", d]
    return out


# ------------------------------------------------------------------ names (same rules as the engine and the app)
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def sanitize_filename(name: str) -> str:
    n = unicodedata.normalize("NFC", name or "").strip()
    n = _INVALID.sub("-", n)
    n = re.sub(r"\s+", " ", n).rstrip(". ").lstrip(" ")
    stem, ext = os.path.splitext(n)
    stem = stem.rstrip(". ")
    if stem.split(".")[0].strip().upper() in _RESERVED:
        stem = "_" + stem
    b = stem.encode("utf-8")
    if len(b) > 200:
        stem = b[:200].decode("utf-8", "ignore").rstrip(". ")
    return (stem or "video") + ext


def describe_selection(slides: str) -> str:
    s = (slides or "").replace(" ", "")
    if not s or s.lower() in ("all", "*"):
        return "كامل"
    return f"شريحة {s}" if s.isdigit() else f"شرائح {s}"


def free_name(path: str, taken) -> str:
    if not os.path.exists(path) and path not in taken:
        return path
    base, ext = os.path.splitext(path)
    k = 2
    while os.path.exists(f"{base} ({k}){ext}") or f"{base} ({k}){ext}" in taken:
        k += 1
    return f"{base} ({k}){ext}"


def parse_slides(spec, count: int) -> list:
    """'1,3-5' -> [1,3,4,5] (order kept, no repeats); None/'all' -> all."""
    if spec is None or str(spec).strip().lower() in ("", "all", "*"):
        return list(range(1, count + 1))
    out = []
    for part in str(spec).replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a, b = int(a), int(b)
            rng = range(a, b + 1) if a <= b else range(a, b - 1, -1)
        else:
            rng = [int(part)]
        for n in rng:
            if not 1 <= n <= count:
                raise ValueError(f"slide {n} does not exist (the project has {count} slides)")
            if n not in out:
                out.append(n)
    return out


def slides_spec(nums: list) -> str:
    """[1,2,3,5] -> '1-3,5' (order kept)."""
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ",".join(out)


# ------------------------------------------------------------------ engine runs
def run_inspect(path: str, thumbs: bool = False, width: int = 320, timeout: float = 600) -> dict:
    app = find_app()
    if not app["ok"]:
        raise RuntimeError(app["error"])
    args = app["engine"] + ["inspect", path, "--json", "--quick"] + font_args(app, app_settings())
    if thumbs:
        args += ["--thumbs", "", "--thumb-width", str(int(width))]
    if IS_MAC and os.path.exists("/usr/bin/nice"):          # like the app: analysis runs below normal priority
        args = ["/usr/bin/nice", "-n", "10"] + args
    p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                       stdin=subprocess.DEVNULL, **_win_flags())
    info, shots = None, {}
    for ln in p.stdout.decode("utf-8", "replace").splitlines():
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if e.get("type") == "info":
            info = e
        elif e.get("type") == "thumbnail":
            shots[int(e.get("slide"))] = e
    if info is None:
        tail = p.stderr.decode("utf-8", "replace").strip().splitlines()[-8:]
        raise RuntimeError("could not read the project: " + " | ".join(tail))
    info["thumbnails"] = shots
    return info


def _win_flags() -> dict:
    return dict(creationflags=0x08000000) if IS_WIN else {}     # CREATE_NO_WINDOW


def classify(rc: int, rep: dict, tail: str):
    if rc == 130:
        return "cancelled", "cancelled"
    if rc == 0 and rep.get("published"):
        warns = []
        exported = set(rep.get("slides") or [])
        for d in rep.get("diagnostics") or []:
            if d.get("slide") and exported and d["slide"] not in exported:
                continue
            if d.get("level") in ("warning", "error") and d.get("code") in (
                    "GLYPH_UNSUPPORTED", "FONT_MISSING", "FONT_STYLE_SUBSTITUTED", "ASSET_MISSING"):
                warns.append(f"{d.get('code')} (slide {d.get('slide')})" if d.get("slide") else d.get("code"))
        return ("warning", "; ".join(sorted(set(warns)))) if warns else ("done", "")
    if rc == 4 or "TEXT_SHAPING" in tail:
        return "failed", "Arabic text shaping is not available"
    if "No space" in tail or "DISK_SPACE" in tail:
        return "failed", "not enough disk space"
    if "PROJECT_UNREADABLE" in tail or "BadZipFile" in tail:
        return "failed", "the project file cannot be read"
    if rc == 2:
        failed = [k for k, c in ((rep.get("validation") or {}).get("checks") or {}).items()
                  if isinstance(c, dict) and c.get("ok") is False]
        return "failed", "the finished video failed its check: " + ", ".join(failed or ["validation"])
    if "Permission denied" in tail or "PermissionError" in tail:
        return "failed", "no permission to write in the output folder"
    return "failed", "engine error (see log)"


class Job:
    def __init__(self, project, output, slides, label):
        self.id = uuid.uuid4().hex[:8]
        self.project, self.output, self.slides, self.label = project, output, slides, label
        self.state, self.message = "waiting", ""
        self.stage, self.fraction = "", 0.0
        self.started = self.finished = None
        self.seconds = self.size = None
        self.log = self.report = None
        self.proc = None
        self.cancel = False

    def view(self) -> dict:
        d = dict(id=self.id, state=self.state, label=self.label, project=self.project, output=self.output,
                 slides=self.slides or "all")
        if self.state == "running":
            d.update(stage=self.stage, percent=round(100 * self.fraction),
                     elapsed_s=round(time.time() - self.started))
        if self.message:
            d["message"] = self.message
        if self.finished and self.started:
            d["took_s"] = round(self.finished - self.started, 1)
        if self.seconds:
            d["video_seconds"] = self.seconds
        if self.size:
            d["size_mb"] = round(self.size / 2 ** 20, 1)
        if self.log and self.state in ("failed", "warning"):
            d["log"] = self.log
        return d


def progress_fraction(stage, done=0, total=0):
    if stage == "rendering":
        return 0.9 * (done / total) if total else 0.0
    return {"encoding": 0.93, "validating": 0.97}.get(stage, 0.0)


class Runner:
    """One conversion at a time, in order (like the app's list)."""

    def __init__(self):
        self.jobs = collections.OrderedDict()
        self.lock = threading.Lock()
        self.wake = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def add(self, jobs):
        with self.lock:
            for j in jobs:
                self.jobs[j.id] = j
        self.wake.set()

    def planned(self):
        with self.lock:
            return {j.output for j in self.jobs.values() if j.state in ("waiting", "running")}

    def _next(self):
        with self.lock:
            return next((j for j in self.jobs.values() if j.state == "waiting"), None)

    def _loop(self):
        while True:
            j = self._next()
            if j is None:
                self.wake.wait(); self.wake.clear(); continue
            try:
                self._run(j)
            except Exception as e:                      # never let one job stop the list
                j.state, j.message, j.finished = "failed", f"{type(e).__name__}: {e}", time.time()

    def _run(self, j: Job):
        app, s = find_app(), app_settings()
        if not app["ok"]:
            j.state, j.message = "failed", app["error"]; return
        os.makedirs(os.path.dirname(j.output), exist_ok=True)
        args = app["engine"] + ["convert", j.project, "-o", j.output, "-r", j.resolution, "--events",
                                "--mode", s.get("speed", "balanced"), "--encoder", s.get("encoder", "x264")]
        if s.get("custom_quality") and not j.quality_given:
            args += ["--quality", "custom", "--crf", str(int(s.get("crf", 20))), "--preset", s.get("preset", "veryfast")]
        else:
            args += ["--quality", j.quality]
        if j.slides:
            args += ["-s", j.slides]
        args += font_args(app, s)
        j.log = os.path.join(plugin_dir(), "logs", f"{time.strftime('%Y%m%d-%H%M%S')}_{j.id}.log")
        j.state, j.started, j.stage = "running", time.time(), "preparing"
        tail = collections.deque(maxlen=200)
        with open(j.log, "w", encoding="utf-8") as logf:
            logf.write(" ".join(args) + "\n\n"); logf.flush()
            j.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                      **(dict(creationflags=0x00000200 | 0x08000000) if IS_WIN else {}))
            if j.cancel:
                self._stop(j)
            for raw in j.proc.stdout:
                ln = raw.decode("utf-8", "replace").rstrip("\n")
                if ln.startswith(EVENT_PREFIX):
                    try:
                        e = json.loads(ln[len(EVENT_PREFIX):])
                    except ValueError:
                        continue
                    if e.get("type") == "stage":
                        j.stage = e.get("stage", "")
                        j.fraction = max(j.fraction, progress_fraction(j.stage))
                    elif e.get("type") == "progress":
                        j.fraction = max(j.fraction, progress_fraction("rendering", e.get("frames_done", 0),
                                                                         e.get("frames_total", 0)))
                    continue
                tail.append(ln); logf.write(ln + "\n")
            rc = j.proc.wait()
        rep_path, rep = j.output + ".report.json", {}
        try:
            with open(rep_path, encoding="utf-8") as fh:
                rep = json.load(fh)
            j.report = os.path.join(plugin_dir(), "logs", os.path.basename(j.log)[:-4] + ".report.json")
            shutil.move(rep_path, j.report)                 # only the video stays next to the videos (as in the app)
        except (OSError, ValueError):
            pass
        j.state, j.message = classify(rc, rep, "\n".join(tail))
        if j.cancel and j.state != "done":
            j.state, j.message = "cancelled", "cancelled"
        j.seconds, j.size = rep.get("duration_s"), rep.get("size_bytes")
        j.finished, j.proc = time.time(), None

    def _stop(self, j: Job):
        p = j.proc
        if p is None or p.poll() is not None:
            return
        try:
            if IS_WIN:
                p.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                p.terminate()                            # the engine's own clean stop (SIGTERM), as in the app
        except OSError:
            pass

        def later():
            time.sleep(20)
            if p.poll() is None:
                p.kill()
        threading.Thread(target=later, daemon=True).start()

    def cancel(self, ids=None):
        out = []
        with self.lock:
            for j in self.jobs.values():
                if ids and j.id not in ids:
                    continue
                if j.state == "waiting":
                    j.state, j.message = "cancelled", "cancelled"; out.append(j.id)
                elif j.state == "running":
                    j.cancel = True; self._stop(j); out.append(j.id)
        return out


RUNNER = None


def runner() -> Runner:
    global RUNNER
    if RUNNER is None:
        RUNNER = Runner()
    return RUNNER


# ------------------------------------------------------------------ tools
def t_info(_a):
    app, s = find_app(), app_settings()
    out = dict(server=SERVER_VERSION, platform=sys.platform, app=app.get("app"), app_found=app["ok"],
               app_version=app.get("version"), fonts=app.get("fonts"), error=app.get("error"),
               defaults_from_app=dict(resolution=s["resolution"], quality=("custom crf %s" % s["crf"])
                                      if s["custom_quality"] else s["quality"], speed=s["speed"], encoder=s["encoder"]),
               logs=os.path.join(plugin_dir(), "logs"))
    return [text(out)]


def t_find(a):
    folder = os.path.expanduser(a.get("folder") or "")
    q = (a.get("query") or "").strip().lower()
    hits = []
    if folder:
        if not os.path.isdir(folder):
            raise ValueError(f"folder not found: {folder}")
        depth0 = folder.rstrip(os.sep).count(os.sep)
        for dp, dn, fn in os.walk(folder):
            if dp.count(os.sep) - depth0 >= int(a.get("depth", 4)):
                dn[:] = []
            dn[:] = [d for d in dn if not d.startswith(".")]
            hits += [os.path.join(dp, f) for f in fn if f.lower().endswith(".explain") and q in f.lower()]
    elif q and IS_MAC and shutil.which("mdfind"):
        p = subprocess.run(["mdfind", "-name", q], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
        hits = [x for x in p.stdout.decode("utf-8", "replace").splitlines() if x.lower().endswith(".explain")]
    else:
        raise ValueError("give a folder, or a name to search for")
    hits = sorted(set(hits))[:200]
    return [text(dict(count=len(hits), projects=[dict(path=h, name=os.path.splitext(os.path.basename(h))[0],
                                                       size_mb=round(os.path.getsize(h) / 2 ** 20, 1)) for h in hits]))]


def t_inspect(a):
    path = os.path.expanduser(a["project"])
    if not os.path.isfile(path):
        raise ValueError(f"file not found: {path}")
    want = a.get("show_slides")
    info = run_inspect(path, thumbs=bool(want))
    slides = [dict(number=s["number"], seconds=s["seconds"], recorded=bool(s.get("has_recording")),
                   empty=not s.get("frames")) for s in info.get("slides", [])]
    out = dict(project=path, name=os.path.splitext(os.path.basename(path))[0], slide_count=info.get("slide_count"),
               total_seconds=info.get("total_seconds"), size=f"{info.get('width')}x{info.get('height')}",
               ok=info.get("ok"), slides=slides)
    for k in ("problems", "unsupported_elements"):
        if info.get(k):
            out[k] = info[k]
    missing = [f["name"] for f in info.get("fonts", []) if f.get("status") == "missing"]
    subst = [f"{f['name']} -> {f.get('resolved')}" for f in info.get("fonts", []) if f.get("status") == "substituted"]
    if missing:
        out["fonts_missing"] = missing
    if subst:
        out["fonts_substituted"] = subst
    content = [text(out)]
    if want:
        nums = parse_slides(want if want is not True else None, info.get("slide_count") or 0)[:12]
        for n in nums:
            t = info["thumbnails"].get(n) or {}
            p = t.get("path")
            if p and os.path.isfile(p):
                with open(p, "rb") as fh:
                    content.append(dict(type="text", text=f"slide {n}:"))
                    content.append(dict(type="image", data=base64.b64encode(fh.read()).decode(), mimeType="image/png"))
    return content


def t_convert(a):
    path = os.path.expanduser(a["project"])
    if not os.path.isfile(path):
        raise ValueError(f"file not found: {path}")
    s = app_settings()
    res = a.get("resolution") or s["resolution"]
    if res not in RESOLUTIONS:
        raise ValueError(f"resolution must be one of {RESOLUTIONS}")
    qual = a.get("quality") or s["quality"]
    if qual not in QUALITIES:
        raise ValueError(f"quality must be one of {QUALITIES}")
    mode = a.get("mode") or "whole"
    info = run_inspect(path)
    count = info.get("slide_count") or 0
    empty = {s_["number"] for s_ in info.get("slides", []) if not s_.get("frames")}
    project = os.path.splitext(os.path.basename(path))[0]
    chosen = (a.get("name") or "").strip()
    base = chosen or project
    if a.get("output_dir"):
        folder = os.path.expanduser(a["output_dir"])
    elif mode == "whole":
        folder = os.path.dirname(os.path.abspath(path))          # Zaher: the video directly in the project's folder
    else:
        folder = os.path.join(os.path.dirname(os.path.abspath(path)), sanitize_filename(base))   # one subfolder
    plan = []                                    # (slides list, file base name, label)
    if mode == "whole":
        nums = parse_slides(a.get("slides"), count)
        whole = a.get("slides") in (None, "", "all")
        if chosen:
            fname = chosen
        else:
            fname = project if whole else TEMPLATE.format(project=project, video=describe_selection(slides_spec(nums)))
        plan.append((nums, fname, "whole" if whole else f"slides {slides_spec(nums)}"))
    elif mode == "each":
        names = {int(k): v for k, v in (a.get("slide_names") or {}).items()}
        for n in parse_slides(a.get("slides"), count):
            plan.append(([n], (names.get(n) or "").strip() or f"{base} — شريحة {n}", f"slide {n}"))
    elif mode == "parts":
        parts = a.get("parts") or []
        if not parts:
            raise ValueError("mode 'parts' needs parts: [{slides, name}]")
        for p in parts:
            nums = parse_slides(p.get("slides"), count)
            nm = (p.get("name") or "").strip() or TEMPLATE.format(project=base, video=describe_selection(slides_spec(nums)))
            plan.append((nums, nm, f"part {slides_spec(nums)}"))
    else:
        raise ValueError("mode must be whole, each or parts")
    conflict = a.get("if_exists") or "rename"
    taken, jobs, skipped = runner().planned(), [], []
    for nums, fname, label in plan:
        eng = [n for n in nums if n not in empty]          # empty slides are never sent to the engine (as in the app)
        out = os.path.join(folder, sanitize_filename(fname + ".mp4"))
        if not eng:
            skipped.append(dict(label=label, reason="no recording in these slides")); continue
        if os.path.exists(out) or out in taken:
            if conflict == "skip":
                skipped.append(dict(label=label, reason="file exists", output=out)); continue
            if conflict == "rename" or out in taken:
                out = free_name(out, taken)
        j = Job(path, out, None if eng == list(range(1, count + 1)) else slides_spec(eng), label)
        j.resolution, j.quality, j.quality_given = res, qual, bool(a.get("quality"))
        taken.add(out); jobs.append(j)
    runner().add(jobs)
    return [text(dict(queued=[j.view() for j in jobs], skipped=skipped, resolution=res,
                      quality=qual if (a.get("quality") or not s["custom_quality"]) else f"custom crf {s['crf']}",
                      note="conversions run one at a time in the background; check with conversion_status"))]


def t_status(a):
    ids = a.get("ids")
    with runner().lock:
        js = [j.view() for j in runner().jobs.values() if not ids or j.id in ids]
    summary = collections.Counter(j["state"] for j in js)
    return [text(dict(summary=dict(summary), jobs=js))]


def t_cancel(a):
    return [text(dict(cancelled=runner().cancel(a.get("ids"))))]


def t_reveal(a):
    p = os.path.expanduser(a["path"])
    if not os.path.exists(p):
        raise ValueError(f"not found: {p}")
    if IS_MAC:
        subprocess.Popen(["/usr/bin/open", "-R", p])
    elif IS_WIN:
        subprocess.Popen(["explorer.exe", "/select,", p])
    return [text(dict(shown=p))]


# ------------------------------------------------------------------ editing lessons (ec_edit.py; never the original)
def find_ffmpeg() -> str:
    """The FFmpeg inside the installed app."""
    if os.environ.get("EC_FFMPEG"):
        return os.environ["EC_FFMPEG"]
    app = find_app()
    if not app["ok"]:
        raise RuntimeError(app["error"])
    for d in (("Contents", "Frameworks"), ("Contents", "Resources"), ("_internal",), ()):
        for name in ("ffmpeg", "ffmpeg.exe"):
            p = os.path.join(app["app"], *d, "bin", name)
            if os.path.isfile(p):
                return p
    raise RuntimeError("FFmpeg was not found inside the Explain Converter app")


def open_lesson(a):
    path = os.path.expanduser(a["project"])
    if not os.path.isfile(path):
        raise ValueError(f"file not found: {path}")
    ec_edit.FFMPEG = find_ffmpeg()
    return path


def image(data: bytes, mime="image/png") -> dict:
    return dict(type="image", data=base64.b64encode(data).decode(), mimeType=mime)


def slide_pictures(path, nums) -> list:
    """Finished look of slides, drawn by the app's own engine."""
    out, shots = [], run_inspect(path, thumbs=True, width=640)["thumbnails"]
    for n in nums[:6]:
        p = (shots.get(n) or {}).get("path")
        if p and os.path.isfile(p):
            with open(p, "rb") as fh:
                out += [text(f"slide {n}:"), image(fh.read())]
    return out


def t_contents(a):
    path = open_lesson(a)
    les = ec_edit.Lesson(path)
    try:
        if a.get("slide") is None:
            rows = [dict(number=n, starts_at=round(les.start_seconds(n), 2), seconds=round(les.frames(n) / les.fps, 2),
                         texts=[t["text"] for t in les.texts(n)], pictures=len(les.pictures(n)),
                         strokes=len(les.strokes(n))) for n in range(1, les.count() + 1)]
            return [text(dict(project=path, slides=rows))]
        n = int(a["slide"])
        t0, t1 = float(a.get("from") or 0), float(a.get("to") or 1e9)
        out = dict(project=path, slide=n, starts_at_in_whole_video=round(les.start_seconds(n), 2),
                   seconds=round(les.frames(n) / les.fps, 2), texts=les.texts(n))
        pics = les.pictures(n)
        folder = a.get("export_pictures_to")
        for p in pics:
            aid = p.pop("asset")
            if folder and les.member(aid):
                folder = os.path.expanduser(folder)
                os.makedirs(folder, exist_ok=True)
                data, ext = les.picture_file(n, p["id"])
                f = free_name(os.path.join(folder, f"slide {n} - {p['id']}.{ext}"), set())
                with open(f, "xb") as fh:
                    fh.write(data)
                p["saved_as"] = f
        out["pictures"] = pics
        if les.voice(n):
            pcm, ch = les.voice_pcm(n)
            total = len(pcm) / (2 * ch * ec_edit.RATE)
            speech, pos = [], 0.0
            for g0, g1 in ec_edit.pauses(pcm, ch) + [(total, total)]:
                if g0 - pos > 0.05 and g0 >= t0 and pos <= t1:
                    speech.append([round(pos, 2), round(g0, 2)])
                pos = g1
            out["speech_between_pauses"] = speech
            words = [w for w in les.spoken_words(n) if w["to"] >= t0 and w["at"] <= t1]
            if words:
                out["recognised_words"] = words
        strokes = [s for s in les.strokes(n) if t0 <= s["frame"] / les.fps <= t1]
        shown = strokes[:150]
        out["strokes"] = [dict(n=s["number"], at=round(s["frame"] / les.fps, 2),
                               box=[round(v) for v in ec_edit.bbox(s["pts"])],
                               color="#%02X%02X%02X" % tuple(round(255 * v) for v in s["rgba"][:3]),
                               **({"eraser": True} if s["eraser"] else {}),
                               **({} if s["visible"] else {"hidden_at_end": True})) for s in shown]
        if len(strokes) > len(shown):
            out["more_strokes"] = f"{len(strokes) - len(shown)} more: ask again with from/to"
        content = [text(json.dumps(out, ensure_ascii=False))]
        if shown:
            content += [text("handwriting map (stroke numbers, zoomed):"), image(ec_edit.ink_map(shown))]
    finally:
        les.close()
    return content + slide_pictures(path, [n])


def t_play(a):
    path = open_lesson(a)
    les = ec_edit.Lesson(path)
    try:
        pcm, ch = les.voice_pcm(int(a["slide"]))
    finally:
        les.close()
    f0, f1 = float(a.get("from") or 0), float(a.get("to") or 0)
    size = 2 * ch
    part = pcm[int(f0 * ec_edit.RATE) * size:(int(f1 * ec_edit.RATE) * size) if f1 else None]
    return [text(dict(playing=IS_MAC or IS_WIN, seconds=play(part, ch)))]


PLAYER = None


def play(pcm, ch) -> float:
    """Play up to 60 s aloud, in the background. A new sound stops the one before it."""
    global PLAYER
    size = 2 * ch
    pcm = pcm[:60 * ec_edit.RATE * size]
    if not pcm:
        raise ValueError("there is no sound in this part")
    hush()
    out = os.path.join(plugin_dir(), "listen.wav")
    with wave.open(out, "wb") as w:
        w.setnchannels(ch); w.setsampwidth(2); w.setframerate(ec_edit.RATE); w.writeframes(pcm)
    if IS_WIN:
        import winsound
        winsound.PlaySound(out, winsound.SND_FILENAME | winsound.SND_ASYNC)
    elif os.path.exists(AFPLAY):
        PLAYER = subprocess.Popen([AFPLAY, out], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
    return round(len(pcm) / size / ec_edit.RATE, 2)


def hush():
    if PLAYER and PLAYER.poll() is None:
        PLAYER.terminate()
        PLAYER.wait()


# ---- recording the replacement with the Mac's microphone, in three small windows
OSASCRIPT = os.environ.get("EC_OSASCRIPT", "/usr/bin/osascript")          # replaced in tests
AFPLAY = os.environ.get("EC_AFPLAY", "/usr/bin/afplay")
AUDIO_EXT = (".m4a", ".wav", ".mp3", ".aac", ".aiff", ".aif", ".caf", ".mp4", ".mov", ".ogg", ".opus", ".flac", ".qta")
B_CANCEL, B_WRONG, B_REC = "إلغاء", "▶ الجزء الخطأ", "● سجّل"
B_STOP, B_AGAIN, B_HEAR, B_USE = "■ تم", "↻ إعادة", "▶ سماع", "✓ اعتماد"
DIALOG = """on run argv
  tell me to activate
  try
    set r to display dialog (item 1 of argv) with title "Explain Converter" buttons {item 2 of argv, item 3 of argv, item 4 of argv} default button 3 giving up after 600
    if gave up of r then return "timeout"
    return button returned of r
  on error number -128
    return "timeout"
  end try
end run"""
RECORDINGS = {}


def ask(label, *buttons) -> str:
    p = subprocess.run([OSASCRIPT, "-e", DIALOG, label, *buttons], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError("the recording window could not open: " + p.stderr.decode("utf-8", "replace").strip()[-300:])
    return p.stdout.decode("utf-8", "replace").strip()


def record_flow(label, pcm, ch, f0, f1):
    size, folder = 2 * ch, os.path.join(plugin_dir(), "recordings")
    os.makedirs(folder, exist_ok=True)
    for f in os.listdir(folder):                              # our own old recordings only
        p = os.path.join(folder, f)
        if re.fullmatch(r"voice [0-9-]+\.wav", f) and time.time() - os.path.getmtime(p) > 30 * 86400:
            os.remove(p)
    again, quiet = False, 0
    while True:
        b = B_REC if again else ask(label, B_CANCEL, B_WRONG, B_REC)
        again = False
        hush()
        if b == B_WRONG:
            play(pcm[int(f0 * ec_edit.RATE) * size:int(f1 * ec_edit.RATE) * size], ch)
            continue
        if b != B_REC:
            return dict(state="cancelled")
        clip = os.path.join(folder, time.strftime("voice %Y-%m-%d-%H%M%S") + f"-{uuid.uuid4().int % 1000:03d}.wav")
        p = subprocess.run([OSASCRIPT, "-l", "JavaScript", os.path.join(os.path.dirname(os.path.abspath(__file__)), "record.js"),
                            clip, "● " + label, B_STOP, B_CANCEL], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        r = p.stdout.decode("utf-8", "replace").strip()
        if r == "cancel":
            continue
        if r == "denied":
            if IS_MAC:
                subprocess.Popen(["/usr/bin/open",
                                  "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"])
            return dict(state="microphone_blocked", help="Claude has no microphone permission. The settings page is open: "
                        "switch Claude on under Privacy & Security > Microphone, restart Claude, try again. Until then "
                        "use recent_recordings.")
        if r != "ok" or not os.path.isfile(clip):
            return dict(state="failed", error=(r + " " + p.stderr.decode("utf-8", "replace")).strip()[-300:],
                        help="use recent_recordings instead")
        try:
            heard = ec_edit.in_place(pcm, ch, f0, f1, clip)
        except ec_edit.EditError as e:                          # nothing was said, or the microphone is silent
            quiet += 1
            if quiet >= 2:
                return dict(state="no_sound", error=str(e), help="check the Mac's sound input, or use recent_recordings")
            continue
        while True:
            play(heard, ch)
            b = ask(label, B_AGAIN, B_HEAR, B_USE)
            hush()
            if b != B_HEAR:
                break
        if b == B_USE:
            return dict(state="accepted", clip=clip, **{"from": f0, "to": f1},
                        next="call edit_lesson with this clip, from and to, and snap false")
        if b != B_AGAIN:
            return dict(state="cancelled")
        again = True


def t_record(a):
    if a.get("id"):
        job = RECORDINGS.get(a["id"])
        if not job:
            raise ValueError("no such recording")
    else:
        if not IS_MAC and not os.environ.get("EC_OSASCRIPT"):
            raise ValueError("recording works on the Mac only; use recent_recordings")
        if any(not j["done"].is_set() for j in RECORDINGS.values()):
            raise ValueError("a recording window is already open")
        path = open_lesson(a)
        n = int(a["slide"])
        les = ec_edit.Lesson(path)
        try:
            pcm, ch = les.voice_pcm(n)
            total = les.frames(n) / les.fps
        finally:
            les.close()
        f0, f1 = float(a["from"]), float(a["to"])
        if not 0 <= f0 < f1 or f0 >= total:
            raise ValueError(f"slide {n} lasts {total:.1f} s; {f0}-{f1} is not a part of it")
        if a.get("snap", True):
            gaps = ec_edit.pauses(pcm, ch)
            f0, f1 = ec_edit.snap(f0, gaps, True), ec_edit.snap(f1, gaps, False)
        f0, f1 = round(f0, 3), round(min(f1, total), 3)
        clock = lambda s: f"{int(s) // 60}:{int(s) % 60:02d}"
        label = f"الشريحة {n}   \u2066{clock(f0)} – {clock(f1)}\u2069"
        job = dict(id=uuid.uuid4().hex[:8], done=threading.Event(), result=None)
        RECORDINGS[job["id"]] = job

        def work():
            try:
                job["result"] = record_flow(label, pcm, ch, f0, f1)
            except Exception as e:
                job["result"] = dict(state="failed", error=f"{type(e).__name__}: {e}", help="use recent_recordings instead")
            finally:
                job["done"].set()
        threading.Thread(target=work, daemon=True).start()
    if not job["done"].wait(40):                                # short answers: a call must not wait for minutes
        return [text(dict(state="open", id=job["id"], next="the window is open; call record_voice again with this id"))]
    return [text(dict(id=job["id"], **job["result"]))]


def t_recent(a):
    folders = [a["folder"]] if a.get("folder") else ["~/Downloads", "~/Desktop"]
    hits, closed = [], []
    for d in map(os.path.expanduser, folders):
        try:
            hits += [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(AUDIO_EXT) and not f.startswith(".")]
        except OSError as e:
            closed.append(f"{d}: {e.strerror}")
    hits = sorted((h for h in hits if os.path.isfile(h)), key=os.path.getmtime, reverse=True)[:8]
    out = dict(newest_first=[dict(path=h, minutes_ago=round((time.time() - os.path.getmtime(h)) / 60)) for h in hits])
    if closed:
        out["could_not_look_in"] = closed
    return [text(out)]


def t_edit(a):
    path = open_lesson(a)
    edits = a.get("edits") or []
    base = os.path.splitext(path)[0]
    out = free_name(f"{base} ({ec_edit.EDIT_TAG}).explain", set())
    notes = ec_edit.edit(path, edits, out)
    try:
        nums = sorted({e["slide"] for e in edits})
        look = slide_pictures(out, nums)
    except Exception as e:                             # the engine must be able to read what was written
        os.remove(out)
        raise RuntimeError(f"the edited lesson did not pass the engine's check, nothing was kept: {e}")
    return [text(dict(edited_lesson=out, original_untouched=path, edits=notes))] + look


def text(obj) -> dict:
    return dict(type="text", text=obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1))


SLIDES_DESC = "Slide numbers like '1,3-5' (order kept). Omit for all slides."
TOOLS = [
    dict(name="converter_info", fn=t_info,
         description="Is Explain Converter installed on this computer, which version, and the app's current default "
                     "settings (resolution, quality) that conversions use.",
         inputSchema=dict(type="object", properties={})),
    dict(name="find_projects", fn=t_find,
         description="Find Explain Everything projects (.explain) on this computer: in a folder (with an optional name "
                     "filter), or by name anywhere (Spotlight, Mac).",
         inputSchema=dict(type="object", properties=dict(
             folder=dict(type="string", description="Folder to search, ~ allowed"),
             query=dict(type="string", description="Part of the file name"),
             depth=dict(type="integer", description="Folder depth (default 4)")))),
    dict(name="inspect_project", fn=t_inspect,
         description="Read a .explain project: slide count, each slide's length, empty slides, problems. With "
                     "show_slides it also returns pictures of those slides (up to 12) so you can see what each holds.",
         inputSchema=dict(type="object", required=["project"], properties=dict(
             project=dict(type="string", description="Full path of the .explain file"),
             show_slides=dict(type="string", description="Slides to show as pictures, e.g. '1-6' or 'all'")))),
    dict(name="convert", fn=t_convert,
         description="Convert a .explain project to MP4 with the installed app's own engine (same quality and speed as "
                     "the app). Starts in the background and returns at once; follow with conversion_status. "
                     "Default place: a whole video goes directly in the project's folder; per-slide videos and parts "
                     "go in one subfolder (named after the video) inside the project's folder.",
         inputSchema=dict(type="object", required=["project"], properties=dict(
             project=dict(type="string", description="Full path of the .explain file"),
             mode=dict(type="string", enum=["whole", "each", "parts"],
                       description="whole = one video (default); each = one video per slide; parts = given parts"),
             slides=dict(type="string", description=SLIDES_DESC + " For mode whole/each."),
             parts=dict(type="array", description="For mode parts",
                        items=dict(type="object", required=["slides"], properties=dict(
                            slides=dict(type="string"), name=dict(type="string", description="File name of this part"))))
             , name=dict(type="string", description="Video name (default: the project's name)"),
             slide_names=dict(type="object", description="mode each: {\"3\": \"file name for slide 3\"}",
                              additionalProperties=dict(type="string")),
             output_dir=dict(type="string", description="Save all videos in this folder instead of the default place"),
             resolution=dict(type="string", enum=RESOLUTIONS, description="Default: the app's setting"),
             quality=dict(type="string", enum=QUALITIES, description="Default: the app's setting"),
             if_exists=dict(type="string", enum=["rename", "overwrite", "skip"],
                            description="When the video file already exists (default rename: 'name (2).mp4')")))),
    dict(name="conversion_status", fn=t_status,
         description="Progress and results of conversions started in this session (state, percent, output file, "
                     "warnings or errors).",
         inputSchema=dict(type="object", properties=dict(ids=dict(type="array", items=dict(type="string"))))),
    dict(name="cancel_conversion", fn=t_cancel,
         description="Cancel conversions (the given ids, or all waiting and running ones).",
         inputSchema=dict(type="object", properties=dict(ids=dict(type="array", items=dict(type="string"))))),
    dict(name="reveal_in_folder", fn=t_reveal,
         description="Show a file (a finished video) in Finder / File Explorer.",
         inputSchema=dict(type="object", required=["path"], properties=dict(path=dict(type="string")))),
    dict(name="lesson_contents", fn=t_contents,
         description="Look inside a lesson before editing it. Without slide: every slide's start time, texts, and how "
                     "many pictures and pen strokes it has. With slide: typed texts and pictures with their ids, where "
                     "speech and pauses are (seconds from the start of the slide), numbered pen strokes, a map picture "
                     "of the strokes with their numbers, and how the slide looks. from/to (seconds) limits speech and "
                     "strokes to that time and zooms the map in.",
         inputSchema=dict(type="object", required=["project"], properties=dict(
             project=dict(type="string", description="Full path of the .explain file"),
             slide=dict(type="integer"), **{"from": dict(type="number"), "to": dict(type="number")},
             export_pictures_to=dict(type="string", description="Also save the slide's original pictures in this folder")))),
    dict(name="play_sound", fn=t_play,
         description="Play a part of a slide's recorded voice aloud on this computer (up to 60 s), so the person can "
                     "confirm which part is wrong, or hear the result in the edited lesson.",
         inputSchema=dict(type="object", required=["project", "slide"], properties=dict(
             project=dict(type="string"), slide=dict(type="integer"),
             **{"from": dict(type="number", description="Seconds from the start of the slide"), "to": dict(type="number")}))),
    dict(name="record_voice", fn=t_record,
         description="Record the replacement for a wrong part of the voice with this Mac's microphone. A small window "
                     "opens on the Mac: the person can hear the wrong part, records, stops, hears the recording in its "
                     "place, then accepts or records again. Returns the clip for edit_lesson. While the window is still "
                     "open the state is 'open': call again with the id until it changes.",
         inputSchema=dict(type="object", properties=dict(
             project=dict(type="string"), slide=dict(type="integer"),
             **{"from": dict(type="number", description="Seconds from the start of the slide"), "to": dict(type="number")},
             snap=dict(type="boolean", description="Move the edges into the nearest pause within 0.4 s (default true)"),
             id=dict(type="string", description="Continue waiting for this recording; nothing else is needed")))),
    dict(name="recent_recordings", fn=t_recent,
         description="The newest sound files in Downloads and on the Desktop (or in a folder), so the person never has "
                     "to type a file name, e.g. a Voice Memo sent from the iPhone with AirDrop.",
         inputSchema=dict(type="object", properties=dict(folder=dict(type="string")))),
    dict(name="edit_lesson", fn=t_edit,
         description="Make a corrected COPY of a lesson next to the original: 'name (معدّل).explain'. The original is "
                     "never changed. Give all edits of one request together; all are applied or none. Stroke numbers "
                     "and times always refer to the file given in project, before the edits. Returns pictures of the "
                     "edited slides. Then use convert on the new file.",
         inputSchema=dict(type="object", required=["project", "edits"], properties=dict(
             project=dict(type="string", description="Full path of the .explain file"),
             edits=dict(type="array", items=dict(type="object", required=["type", "slide"], properties={
                 "type": dict(type="string", enum=["audio", "text", "picture", *ec_edit.INK],
                              description="audio: replace the voice from..to with the recording in clip (without clip: "
                                          "silence). Longer recording: the picture waits and everything after moves "
                                          "later in sync; shorter: silence fills the rest. text: id + text, or find + "
                                          "replace. picture: id + file, shown whole in the old place and size. "
                                          "ink_delete / ink_color / ink_move: strokes. ink_replace: strokes are "
                                          "replaced by a copy of the person's own with_strokes (same or another slide)."),
                 "slide": dict(type="integer"),
                 "from": dict(type="number", description="audio: seconds from the start of the slide"),
                 "to": dict(type="number"),
                 "clip": dict(type="string", description="audio: full path of the new recording (any format)"),
                 "snap": dict(type="boolean", description="audio: move the cut into the nearest pause within 0.4 s (default true)"),
                 "match_volume": dict(type="boolean", description="audio: same loudness as the slide (default true)"),
                 "id": dict(type="string", description="text / picture: id from lesson_contents"),
                 "text": dict(type="string", description="text: the complete new text"),
                 "find": dict(type="string"), "replace": dict(type="string"),
                 "file": dict(type="string", description="picture: full path of the new picture"),
                 "strokes": dict(type="array", items=dict(type="integer"), description="ink_*: stroke numbers"),
                 "with_strokes": dict(type="array", items=dict(type="integer"), description="ink_replace: strokes to copy"),
                 "from_slide": dict(type="integer", description="ink_replace: slide of with_strokes (default the same)"),
                 "scale": dict(type="number", description="ink_replace: size of the copy (default 1)"),
                 "color": dict(type="string", description="ink_color / ink_replace: #RRGGBB"),
                 "dx": dict(type="number", description="ink_move / ink_replace: shift right, in slide units (slide is 1920x1080)"),
                 "dy": dict(type="number", description="shift down")}))))),
]
BY_NAME = {t["name"]: t for t in TOOLS}


# ------------------------------------------------------------------ MCP over stdio (JSON-RPC, one message per line)
OUT_LOCK = threading.Lock()


def send(msg: dict):
    data = json.dumps(msg, ensure_ascii=False) + "\n"
    with OUT_LOCK:
        sys.stdout.buffer.write(data.encode("utf-8")); sys.stdout.buffer.flush()


def handle(msg: dict):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return                                          # notifications need no answer
    if method == "initialize":
        result = dict(protocolVersion=params.get("protocolVersion") or "2025-06-18",
                      capabilities=dict(tools=dict(listChanged=False)),
                      serverInfo=dict(name="explain-converter", version=SERVER_VERSION))
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = dict(tools=[{k: v for k, v in t.items() if k != "fn"} for t in TOOLS])
    elif method == "tools/call":
        t = BY_NAME.get(params.get("name"))
        if not t:
            return send(dict(jsonrpc="2.0", id=mid, error=dict(code=-32602, message="unknown tool")))
        try:
            result = dict(content=t["fn"](params.get("arguments") or {}), isError=False)
        except Exception as e:
            result = dict(content=[text(f"{type(e).__name__}: {e}")], isError=True)
    else:
        return send(dict(jsonrpc="2.0", id=mid, error=dict(code=-32601, message=f"method not found: {method}")))
    send(dict(jsonrpc="2.0", id=mid, result=result))


def main():
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send(dict(jsonrpc="2.0", id=None, error=dict(code=-32700, message="parse error")))
            continue
        # long calls (inspect with pictures) run in their own thread so ping and status stay answered
        threading.Thread(target=handle, args=(msg,), daemon=True).start()
    # Claude closed: stop what is running (the engine would otherwise keep going with nobody to follow it)
    if RUNNER:
        RUNNER.cancel()
        time.sleep(1)


if __name__ == "__main__":
    main()
