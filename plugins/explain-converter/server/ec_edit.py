"""Edits recorded lessons (.explain): voice, typed text, handwriting, pictures.

The original file is only ever read. Every edit is made on data in memory and written to a NEW file, which is read
back and compared before it gets its final name. Python standard library only; sound and pictures go through FFmpeg.

A .explain file is a ZIP: project.json (slide order), metadata.json (lengths), assets.json, Scenes/<slide>.json
(everything on a slide) and Tracks/<id>.track (how one property changes, frame by frame, during the recording).
"""
from __future__ import annotations

import array
import bisect
import copy
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
import zlib

RATE = 44100
PLAYING = 4
EDIT_TAG = "معدّل"
FFMPEG = None                       # set by the server (the app's own FFmpeg)


class EditError(ValueError):
    pass


# ------------------------------------------------------------------ .track files
def _codec(fmt, one=False):
    n = struct.calcsize(fmt)

    def rd(d, p):
        v = struct.unpack_from(fmt, d, p)
        return (v[0] if one else v), p + n
    return rd, (lambda v: struct.pack(fmt, v) if one else struct.pack(fmt, *v))


def _rd_text(d, p):
    a, b, n = struct.unpack_from("<III", d, p)
    p += 12
    return (a, b, d[p:p + n].decode("utf-8")), p + n + 1


def _wr_text(v):
    s = v[2].encode("utf-8")
    return struct.pack("<III", v[0], v[1], len(s)) + s + b"\0"


def _rd_hier(d, p):
    k, = struct.unpack_from("<I", d, p)
    p += 4
    out = []
    for _ in range(k):
        layer, (n,) = d[p:p + 16], struct.unpack_from("<I", d, p + 16)
        p += 20
        out.append((layer, tuple(d[p + 16 * i:p + 16 * i + 16] for i in range(n))))
        p += 16 * n
    return tuple(out), p


def _wr_hier(v):
    return struct.pack("<I", len(v)) + b"".join(la + struct.pack("<I", len(x)) + b"".join(x) for la, x in v)


CODECS = {0x01: _codec("<i", True), 0x64: _codec("<d", True), 0x66: _codec("<2d"), 0x67: _codec("<4d"),
          0x68: _codec("<6d"), 0xC8: _codec("<4I"), 0xC9: (_rd_text, _wr_text), 0xCA: _codec("<dII"),
          0xCB: (_rd_hier, _wr_hier)}


class Track:
    """One property over time: runs of (first frame, [value per frame])."""

    def __init__(self, data: bytes):
        self.head = data[:32]
        kind, = struct.unpack_from("<Q", data, 16)
        if kind not in CODECS:
            raise EditError(f"unknown track type 0x{kind:x}")
        rd, self._wr = CODECS[kind]
        self.initial, p = rd(data, 32)
        count, = struct.unpack_from("<I", data, p)
        p += 4
        self.runs = []
        for _ in range(count):
            st, n = struct.unpack_from("<II", data, p)
            p += 8
            vals = []
            for _ in range(n):
                v, p = rd(data, p)
                vals.append(v)
            self.runs.append((st, vals))
        if self.dump() != data:
            raise EditError("a track cannot be rewritten exactly; the file is left alone")

    def dump(self) -> bytes:
        out = [self.head, self._wr(self.initial), struct.pack("<I", len(self.runs))]
        for st, vals in self.runs:
            out.append(struct.pack("<II", st, len(vals)))
            out.extend(self._wr(v) for v in vals)
        return b"".join(out)

    def at(self, f: int, default=None):
        """Value at a frame. A track without keys says nothing: the slide's own JSON value counts."""
        runs = [r for r in self.runs if r[1]]
        if not runs:
            return default if default is not None else self.initial
        i = bisect.bisect_right([r[0] for r in runs], f) - 1
        if i < 0:
            return self.initial
        st, vals = runs[i]
        return vals[min(len(vals) - 1, f - st)]

    def hold(self, b: int, d: int):
        """Insert d frames before frame b: the value there is held, everything from b on comes d later."""
        out = []
        for st, vals in self.runs:
            if st >= b:
                out.append((st + d, vals))
            elif st + len(vals) <= b:
                out.append((st, vals))
            else:
                out += [(st, vals[:b - st]), (b + d, vals[b - st:])]
        self.runs = out


# ------------------------------------------------------------------ geometry (x' = x*M11 + y*M21 + Tx, ...)
def xf_of(o) -> tuple:
    t = o.get("Transform")
    return (t["M11"], t["M12"], t["M21"], t["M22"], t["Tx"], t["Ty"]) if t else (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def xf(t, x, y):
    return t[0] * x + t[2] * y + t[4], t[1] * x + t[3] * y + t[5]


def xf_inv(t):
    det = t[0] * t[3] - t[1] * t[2]
    if abs(det) < 1e-12:
        raise EditError("this writing has no size on the slide")
    a, b, c, d = t[3] / det, -t[1] / det, -t[2] / det, t[0] / det
    return (a, b, c, d, -(a * t[4] + c * t[5]), -(b * t[4] + d * t[5]))


def bbox(pts):
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


# ------------------------------------------------------------------ FFmpeg
def _flags():
    return dict(creationflags=0x08000000) if sys.platform.startswith("win") else {}


def ffmpeg(args, data=None, what="FFmpeg"):
    if not FFMPEG:
        raise EditError("FFmpeg was not found inside the Explain Converter app")
    kw = dict(input=data) if data is not None else dict(stdin=subprocess.DEVNULL)
    p = subprocess.run([FFMPEG, "-hide_banner", "-nostats"] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       **kw, **_flags())
    err = p.stderr.decode("utf-8", "replace")
    if p.returncode:
        raise EditError(f"{what} failed: " + " | ".join(err.strip().splitlines()[-3:]))
    return p.stdout, err


def pcm_args(ch):
    return ["-f", "s16le", "-ar", str(RATE), "-ac", str(ch)]


def encode_voice(pcm, ch):
    """AAC in an .m4a. Apple's encoder when the app's FFmpeg has it (fast on long slides), else FFmpeg's own; the
    result is decoded and compared, because a shift of even a few milliseconds would put voice and drawing out of step."""
    have = ffmpeg(["-v", "error", "-encoders"])[0].decode("utf-8", "replace")
    tries = ([["-c:a", "aac_at"]] if " aac_at " in have else []) + [["-c:a", "aac", "-aac_coder", "fast"]]
    for enc in tries:
        with tempfile.TemporaryDirectory(prefix="ecedit_") as tmp:
            f = os.path.join(tmp, "voice.m4a")
            try:
                ffmpeg(["-v", "error", "-y"] + pcm_args(ch) + ["-i", "-", *enc, "-b:a", "192k" if ch == 1 else "256k",
                                                               "-movflags", "+faststart", f], pcm, "saving the sound")
                if same_sound(pcm, decode(f, ch), ch):
                    with open(f, "rb") as fh:
                        return fh.read()
            except EditError:
                if enc is tries[-1]:
                    raise
    raise EditError("the new sound did not pass its check")


def same_sound(a, b, ch):
    size = 2 * ch
    if abs(len(a) - len(b)) > size * RATE // 5:
        return False
    x, y = array.array("h", a[:len(a) // size * size]), array.array("h", b[:len(b) // size * size])
    n, best, at = min(len(x), len(y)), 0, 0
    for i in range(0, max(1, n - 4096), max(4096, n // 200)):    # the loudest of 200 places
        e = sum(v * v for v in x[i:i + 512])
        if e > best:
            best, at = e, i
    if not best:
        return True
    d = sum((p - q) ** 2 for p, q in zip(x[at:at + 4096], y[at:at + 4096]))
    return d < 0.1 * sum(p * p for p in x[at:at + 4096])


def decode(path, ch, volume=1.0):
    af = ["-af", f"volume={volume}"] if volume != 1.0 else []
    return ffmpeg(["-v", "error", "-i", path, "-vn"] + af + pcm_args(ch) + ["-"], what="reading the sound")[0]


def channels_of(path):
    err = subprocess.run([FFMPEG, "-hide_banner", "-i", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL, **_flags()).stderr.decode("utf-8", "replace")
    m = re.search(r"Audio:.*?Hz, ([^,\s]+)", err)
    if not m:
        raise EditError(f"no sound in {os.path.basename(path)}")
    return 1 if m.group(1) in ("mono", "1") else 2


def loudness(pcm, ch):
    """(integrated LUFS or None, peak dB)"""
    err = ffmpeg(pcm_args(ch) + ["-i", "-", "-af", "ebur128,volumedetect", "-f", "null", "-"], pcm)[1]
    i = re.findall(r"I:\s+(-?[\d.]+) LUFS", err)
    pk = re.search(r"max_volume: (-?[\d.]+) dB", err)
    lufs = float(i[-1]) if i else -70.0
    return (lufs if lufs > -55 else None), (float(pk.group(1)) if pk else 0.0)


def pauses(pcm, ch, shortest=0.2, lufs=False):
    """[(from, to)] seconds without speech."""
    total = len(pcm) / (2 * ch * RATE)
    if not total:
        return []
    if lufs is False:
        lufs, _ = loudness(pcm, ch)
    if lufs is None:
        return [(0.0, total)]
    noise = max(-55.0, min(-30.0, lufs - 18))
    err = ffmpeg(pcm_args(ch) + ["-i", "-", "-af", f"silencedetect=noise={noise}dB:d={shortest}", "-f", "null", "-"],
                 pcm)[1]
    out = []
    for m in re.finditer(r"silence_(start|end): (-?[\d.]+)", err):
        if m.group(1) == "start":
            out.append([max(0.0, float(m.group(2))), total])
        elif out:
            out[-1][1] = float(m.group(2))
    return [tuple(x) for x in out]


def load_clip(path, ch, lufs=None):
    """A new recording: silence at both ends cut off, and as loud as the slide (lufs) when that is given."""
    f = os.path.expanduser(path)
    if not os.path.isfile(f):
        raise EditError(f"recording not found: {f}")
    channels_of(f)
    clip = decode(f, ch)
    quiet = pauses(clip, ch, 0.1)
    size, s0, s1 = 2 * ch, 0, len(clip) // (2 * ch)
    if quiet and quiet[0][0] <= 0.02:
        s0 = int(max(0, quiet[0][1] - 0.06) * RATE)
    if quiet and quiet[-1][1] >= s1 / RATE - 0.02:
        s1 = min(s1, int((quiet[-1][0] + 0.12) * RATE))
    if s1 - s0 < RATE // 20:
        raise EditError("the recording has no speech in it")
    clip = clip[s0 * size:s1 * size]
    cl, peak = loudness(clip, ch)
    if cl is not None and lufs is not None:
        gain = max(-15.0, min(15.0, lufs - cl, -0.5 - peak))
        clip = ffmpeg(["-v", "error"] + pcm_args(ch) + ["-i", "-", "-af", f"volume={gain:.2f}dB"]
                      + pcm_args(ch) + ["-"], clip)[0]
    return clip


def in_place(pcm, ch, a, b, clip_path, around=2.0):
    """How a recording will sound in its place: a little before, the recording, a little after."""
    lufs, _ = loudness(pcm, ch)
    size = 2 * ch
    cut = lambda x, y: pcm[int(max(0, x) * RATE) * size:int(max(0, y) * RATE) * size]
    return cut(a - around, a) + load_clip(clip_path, ch, lufs) + cut(b, b + around)


def fade(buf: bytearray, start: int, n: int, ch: int, rising: bool):
    """Short linear fade on samples [start, start+n) so that a cut does not click."""
    start, n = max(0, start), min(n, len(buf) // (2 * ch) - max(0, start))
    if n <= 0:
        return
    a = array.array("h", bytes(buf[start * 2 * ch:(start + n) * 2 * ch]))
    for i in range(len(a)):
        k = (i // ch) / n
        a[i] = int(a[i] * (k if rising else 1 - k))
    buf[start * 2 * ch:(start + n) * 2 * ch] = a.tobytes()


# ------------------------------------------------------------------ typed text (Cocoa RTF)
_RTF = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(\r?\n)|\\(.)|([{}])|(\r?\n)|([^\\{}\r\n]+)")
_IGNORED = {"fonttbl", "colortbl", "expandedcolortbl", "info", "stylesheet", "pict", "listtable",
            "listoverridetable", "generator"}


def rtf_chars(rtf: str) -> list:
    """[(character, start, end)]: every visible character and the piece of RTF that makes it."""
    out, stack, skip, uc, pending = [], [], False, 1, 0
    for m in _RTF.finditer(rtf):
        word, num, hexc, nl_esc, sym, brace, nl, txt = m.groups()
        if brace == "{":
            stack.append((skip, uc))
            continue
        if brace == "}":
            skip, uc = stack.pop() if stack else (skip, uc)
            pending = 0
            continue
        if nl or skip:
            continue
        got = None
        if word:
            if word in _IGNORED:
                skip = True
            elif word == "uc":
                uc = int(num or 0)
            elif word == "u":
                n = int(num or 0)
                got, pending_next = chr(n + 65536 if n < 0 else n), uc
            elif word in ("par", "line"):
                got, pending_next = "\n", 0
            elif word == "tab":
                got, pending_next = "\t", 0
        elif hexc:
            got, pending_next = bytes([int(hexc, 16)]).decode("cp1252", "replace"), 0
        elif nl_esc:
            got, pending_next = "\n", 0
        elif sym == "*":
            skip = True
        elif sym:
            got, pending_next = ("\u00a0" if sym == "~" else sym), 0
        if txt:
            for i, c in enumerate(txt):
                if pending:                                  # fallback characters after \uN
                    pending -= 1
                    if out:
                        out[-1] = (out[-1][0], out[-1][1], m.start() + i + 1)
                else:
                    out.append((c, m.start() + i, m.start() + i + 1))
        elif got is not None:
            if pending and not (word == "u"):
                pending -= 1
                if out:
                    out[-1] = (out[-1][0], out[-1][1], m.end())
                continue
            out.append((got, m.start(), m.end()))
            pending = pending_next
    return out


def rtf_plain(rtf: str) -> str:
    s = "".join(c for c, _, _ in rtf_chars(rtf))
    return s.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def rtf_escape(s: str) -> str:
    out = []
    for c in s:
        if c == "\n":
            out.append("\\par ")
        elif c in "\\{}":
            out.append("\\" + c)
        elif ord(c) < 128:
            out.append(c)
        else:
            b = c.encode("utf-16-le")
            out += ["\\u%d " % struct.unpack_from("<h", b, i)[0] for i in range(0, len(b), 2)]
    return "{\\uc0 " + "".join(out) + "}" if out else ""


def rtf_set(rtf: str, new: str) -> str:
    """Change only the characters that differ, so fonts, sizes and colours around them stay."""
    ch = rtf_chars(rtf)
    if not ch:
        raise EditError("this text box is empty; its style cannot be reused")
    units = lambda s: [x for c in s for x in ([c] if ord(c) < 65536 else
                       [chr(v) for v in struct.unpack("<2H", c.encode("utf-16-le"))])]
    old, want = [c for c, _, _ in ch], units(new)
    a = 0
    while a < min(len(old), len(want)) and old[a] == want[a]:
        a += 1
    z = 0
    while z < min(len(old), len(want)) - a and old[-1 - z] == want[-1 - z]:
        z += 1
    mid = "".join(want[a:len(want) - z]).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    gone = ch[a:len(old) - z]
    if gone:                                   # remove the old characters one by one: style commands between them stay
        at = gone[0][1]
        for _, s, e in reversed(gone):
            rtf = rtf[:s] + rtf[e:]
    elif a:
        at = ch[a - 1][2]                      # insertion: same style as the character before
    else:
        at = ch[0][1]
    rtf = rtf[:at] + rtf_escape(mid) + rtf[at:]
    if rtf_plain(rtf) != new:
        raise EditError("the text style of this box is not supported yet")
    return rtf


# ------------------------------------------------------------------ the lesson
class Lesson:
    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self.hash = file_hash(self.path)
        self.zip = zipfile.ZipFile(self.path)
        self.names = [i.filename for i in self.zip.infolist()]
        self.changed = {}                                   # member -> bytes (new or replaced)
        self.project, self.meta, self.assets = (self._json(n) for n in ("project.json", "metadata.json", "assets.json"))
        if (self.meta.get("ModelVersion") or {}).get("Major") != 2:
            raise EditError("this Explain Everything file version is not supported for editing")
        self.fps = float(self.meta.get("FPS", 30.0))
        self.ids = self.project["Scenes"]
        self.scenes = {}
        self.tracks = {}                                    # track id -> Track
        self.touched = set()                                # track ids to write back
        self.asset = {a["UniqueID"]: a for lst in self.assets.values() for a in lst or []}
        self.mix = {}                                       # slide -> (pcm, channels)

    def close(self):
        self.zip.close()

    def _json(self, name):
        try:
            return json.loads(self.zip.read(name).decode("utf-8"))
        except KeyError:
            raise EditError(f"{name} is missing in this file")

    # ---- reading
    def count(self):
        return len(self.ids)

    def slide(self, n: int) -> dict:
        if not isinstance(n, int) or not 1 <= n <= self.count():
            raise EditError(f"slide {n} does not exist (the lesson has {self.count()} slides)")
        if n not in self.scenes:
            self.scenes[n] = self._json(f"Scenes/{self.ids[n - 1]}.json")
        return self.scenes[n]

    def slide_meta(self, n):
        return next(x for x in self.meta["ScenesMetadata"] if x["UniqueId"] == self.ids[n - 1])

    def frames(self, n) -> int:
        return int(self.slide_meta(n).get("RecordingDuration", 0))

    def start_seconds(self, n) -> float:
        return sum(self.frames(k) for k in range(1, n)) / self.fps

    def objects(self, n) -> list:
        """Every object of a slide, bottom to top as stored."""
        out, stack = [], [self.slide(n)]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                if isinstance(o.get("Type"), str) and "UniqueID" in o:
                    out.append(o)
                stack.extend(reversed(list(o.values())))
            elif isinstance(o, list):
                stack.extend(reversed(o))
        return out

    def track(self, o, change) -> Track:
        for t in (o.get("Recording") or {}).get("Tracks") or []:
            if t["ChangeType"] == change:
                return self.track_id(t["Track"])
        return None

    def track_id(self, tid) -> Track:
        if tid not in self.tracks:
            name = f"Tracks/{tid}.track"
            if name not in self.names:
                return None
            self.tracks[tid] = Track(self.zip.read(name))
            self.tracks[tid].tid = tid
        return self.tracks[tid]

    def touch(self, t: Track):
        self.touched.add(t.tid)

    def value(self, o, change, f, default=None):
        t = self.track(o, change)
        return default if t is None else t.at(f, default)

    def member(self, aid):
        a = self.asset.get(aid)
        if not a:
            return None
        end = f"/{aid}.{a.get('Extension', '')}"
        return next((n for n in list(self.changed) + self.names if n.endswith(end)), None)

    def member_bytes(self, name):
        return self.changed[name] if name in self.changed else self.zip.read(name)

    def add_asset(self, kind, folder, data, ext, **fields):
        aid = str(uuid.uuid4())
        a = dict(Type=fields.pop("Type"), UniqueID=aid, Name=str(uuid.uuid4()), Extension=ext,
                 MD5=hashlib.md5(data).hexdigest(), **fields)
        self.assets.setdefault(kind, []).append(a)
        self.asset[aid] = a
        self.changed[f"Assets/{folder}/{aid}.{ext}"] = data
        return aid

    def find(self, n, ident, typ, what):
        hits = [o for o in self.objects(n) if o["Type"] == typ and o["UniqueID"].startswith(str(ident or "?"))]
        if len(hits) != 1:
            raise EditError(f"no {what} with id {ident} on slide {n}")
        return hits[0]

    def shown_from(self, o, n):
        """Seconds at which an element first shows on its slide (None = never)."""
        hidden = 0.0 if o.get("IsHidden") else 1.0
        t = self.track(o, "Visibility")
        if t is None or not any(v for _, v in t.runs):
            return None if hidden == 0.0 else 0.0
        if t.at(0) >= 0.5:
            return 0.0
        for st, vals in t.runs:
            for i, v in enumerate(vals):
                if v >= 0.5:
                    return round((st + i) / self.fps, 2)
        return None

    # ---- voice
    def voice(self, n):
        return [m for o in self.objects(n) if o["Type"] == "MCSoundtrack" for m in o.get("Members") or []
                if m.get("Type") == "MCAudioPuppet" and self.track(m, "Multimedia") is not None]

    def voice_pcm(self, n):
        """The slide's recorded voice as one piece of sound, exactly as it plays (16-bit)."""
        if n in self.mix:
            return self.mix[n]
        spf = RATE / self.fps
        parts, total = [], int(round(self.frames(n) * spf))
        for o in self.voice(n):
            vol = self.track(o, "Volume")
            jv = float(o.get("Volume", 1.0))
            for st, vals in self.track(o, "Multimedia").runs:
                i = 0
                while i < len(vals):
                    if vals[i][1] != PLAYING:
                        i += 1
                        continue
                    v = vol.at(st + i, jv) if vol else jv
                    j = i + 1
                    while j < len(vals) and vals[j][1] == PLAYING and (vol.at(st + j, jv) if vol else jv) == v:
                        j += 1
                    parts.append((st + i, j - i, vals[i][0], float(v), o.get("AudioAsset")))
                    i = j
        with tempfile.TemporaryDirectory(prefix="ecedit_") as tmp:
            files = {}
            for aid in {p[4] for p in parts}:
                m = self.member(aid)
                if m:
                    files[aid] = os.path.join(tmp, os.path.basename(m))
                    with open(files[aid], "wb") as fh:
                        fh.write(self.member_bytes(m))
            ch = max([channels_of(f) for f in files.values()] or [1])
            buf, cache, used = bytearray(total * 2 * ch), {}, []
            for fr, nf, mt, v, aid in sorted(parts, key=lambda p: p[0]):
                if v <= 0 or aid not in files:
                    continue
                if (aid, v) not in cache:
                    cache[aid, v] = decode(files[aid], ch, v)
                s0, d0 = int(round(mt * RATE)), int(round(fr * spf))
                ln = min(int(round(nf * spf)), total - d0)
                piece = cache[aid, v][s0 * 2 * ch:(s0 + ln) * 2 * ch]
                end = d0 + len(piece) // (2 * ch)
                over = max([min(end, u1) for u0, u1 in used if u0 < end and u1 > d0] or [d0])
                k = (over - d0) * 2 * ch                    # only sound recorded over sound has to be added up
                if k > 0:
                    a, b = array.array("h", piece[:k]), array.array("h", bytes(buf[d0 * 2 * ch:d0 * 2 * ch + k]))
                    for i in range(len(a)):
                        a[i] = max(-32768, min(32767, a[i] + b[i]))
                    piece = a.tobytes() + piece[k:]
                buf[d0 * 2 * ch:d0 * 2 * ch + len(piece)] = piece
                used.append((d0, end))
        self.mix[n] = (bytes(buf), ch)
        return self.mix[n]

    def spoken_words(self, n):
        """What Explain Everything itself recognised, when it is real text."""
        out = []
        for o in self.voice(n):
            runs = self.track(o, "Multimedia").runs
            off = runs[0][0] / self.fps - runs[0][1][0][0] if runs and runs[0][1] else 0
            for tr in (self.asset.get(o.get("AudioAsset")) or {}).get("Transcripts") or []:
                for s in tr.get("Segments") or []:
                    if re.search(r"\w", s.get("t", "")):
                        out.append(dict(at=round(s["s"] + off, 2), to=round(s["e"] + off, 2), text=s["t"].strip()))
        return out

    def edit_voice(self, n, edits):
        """All voice edits of one slide at once, so the sound is encoded one time only."""
        if not self.voice(n):
            raise EditError(f"slide {n} has no recorded voice")
        pcm, ch = self.voice_pcm(n)
        spf, total = RATE / self.fps, self.frames(n)
        lufs, _ = loudness(pcm, ch)
        gaps = pauses(pcm, ch, lufs=lufs)
        plan = []
        for e in edits:
            a, b = float(e["from"]), float(e["to"])
            if not 0 <= a < b or a * self.fps >= total:
                raise EditError(f"slide {n} lasts {total / self.fps:.1f} s; {a}-{b} is not a part of it")
            if e.get("snap", True):
                a, b = snap(a, gaps, True), snap(b, gaps, False)
            fa, fb = max(0, int(round(a * self.fps))), min(total, int(round(b * self.fps)))
            if fb <= fa:
                raise EditError("the part is too short")
            clip = b""
            if e.get("clip"):
                clip = load_clip(e["clip"], ch, lufs if e.get("match_volume", True) else None)
            plan.append((fa, fb, clip))
        plan.sort(key=lambda p: p[0])
        if any(p[1] > q[0] for p, q in zip(plan, plan[1:])):
            raise EditError("two voice edits overlap")
        size, tick, notes, grown = 2 * ch, int(RATE * 0.008), [], 0
        out, pos = bytearray(), 0
        for fa, fb, clip in plan:
            sa, sb = int(round(fa * spf)), int(round(fb * spf))
            need = int(math.ceil(len(clip) / size / spf - 1e-9))
            d = max(0, need - (fb - fa))
            piece = bytearray(clip)
            fade(piece, 0, tick, ch, True)
            fade(piece, len(piece) // size - tick, tick, ch, False)
            piece += bytes(int(round((fb - fa + d) * spf)) * size - len(piece))
            keep = bytearray(pcm[pos * size:sa * size])
            if pos:
                fade(keep, 0, tick, ch, True)
            fade(keep, len(keep) // size - tick, tick, ch, False)
            out += keep + piece
            pos = sb
            grown += d
            notes.append(dict(slide=n, edit="audio", used_from=round(fa / self.fps, 2), used_to=round(fb / self.fps, 2),
                              recording_seconds=round(len(clip) / size / RATE, 2),
                              picture_waits_seconds=round(d / self.fps, 2),
                              silence_left_seconds=round((fb - fa + d) / self.fps - len(clip) / size / RATE, 2)))
        rest = bytearray(pcm[pos * size:])
        fade(rest, 0, tick, ch, True)
        out += rest
        speakers = self.voice(n)
        for fa, fb, clip in reversed(plan):                 # last first, so the earlier times stay true
            d = max(0, int(math.ceil(len(clip) / size / spf - 1e-9)) - (fb - fa))
            if d:
                for o in self.objects(n):
                    for ref in (o.get("Recording") or {}).get("Tracks") or []:
                        t = self.track_id(ref["Track"])
                        if t is not None and t.runs:
                            t.hold(fb, d)
                            self.touch(t)
        data = encode_voice(bytes(out), ch)
        length = total + grown
        aid = self.add_asset("AudioAssets", "Audio", data, "m4a", Type="MCAudioAsset", Duration=len(out) / size / RATE)
        for k, o in enumerate(speakers):                    # the first recording carries the whole slide, others rest
            mm, vol = self.track(o, "Multimedia"), self.track(o, "Volume")
            mm.runs = [(0, [(f / self.fps, PLAYING, 0) for f in range(max(1, length - 1))])] if k == 0 else []
            self.touch(mm)
            o["Volume"] = 1.0 if k == 0 else 0.0
            if vol is not None:
                vol.initial, vol.runs = o["Volume"], []
                self.touch(vol)
            if k == 0:
                o["AudioAsset"], o["CurrentTime"] = aid, (length - 1) / self.fps
        self.slide_meta(n)["RecordingDuration"] = length
        tm = self.slide(n)["Time"]
        tm["TimeRange"]["Duration"], tm["CurrentTime"] = length, min(length - 1, tm.get("CurrentTime", 0) + grown)
        self.mix.pop(n, None)
        return notes

    # ---- typed text
    def texts(self, n):
        return [dict(id=o["UniqueID"][:8], text=rtf_plain(o["RTFText"]) if o.get("RTFText") else o.get("Text", ""),
                     shows_at=self.shown_from(o, n)) for o in self.objects(n) if o["Type"] == "MCTextPuppet"]

    def edit_text(self, n, e):
        o = self.find(n, e.get("id"), "MCTextPuppet", "text")
        rtf = o.get("RTFText") or ""
        if not rtf.startswith("{\\rtf"):
            raise EditError("this text box has an unknown style")
        old = rtf_plain(rtf)
        if e.get("find"):
            if e["find"] not in old:
                raise EditError(f"«{e['find']}» is not in «{old}»")
            new = old.replace(e["find"], e.get("replace", ""))
        elif e.get("text"):
            new = e["text"].replace("\r\n", "\n")
        else:
            raise EditError("give the new text, or find and replace")
        rtf = rtf_set(rtf, new)
        o["Text"], o["RTFText"] = new, rtf
        note = dict(slide=n, edit="text", before=old, after=new)
        for change, s in (("Text", new), ("AttributedText", rtf)):
            t = self.track(o, change)
            if t is None:
                continue
            same = (len(s.encode("utf-16-le")) // 2, 0, "")             # "nothing changes" at the end of the text
            if any(v[2] or v[1] for _, vals in t.runs for v in vals):   # it was typed while recording
                note["note"] = "this text was typed during the recording; it now appears complete"
                t.runs = [(t.runs[0][0], [same])]
            else:
                t.runs = [(st, [same] * len(vals)) for st, vals in t.runs]
            t.initial = (0, 0, s)
            self.touch(t)
        return note

    # ---- handwriting
    def lines_timing(self, o, n):
        """[(first frame, [points visible, frame by frame])] for every line, or None when it cannot be rebuilt."""
        lines = (o.get("Drawing") or {}).get("Lines") or []
        t = self.track(o, "Drawing")
        if t is None or not any(v for _, v in t.runs):
            return [(0, [len(x["Points"])]) for x in lines]
        got, last = [None] * len(lines), 0
        init = t.initial
        if init[1]:
            for k in range(min(init[1], len(lines))):
                got[k] = (0, [len(lines[k]["Points"])])
            last = init[1]
        for st, vals in t.runs:
            for i, (l0, nl, p0, np_) in enumerate(vals):
                if l0 or p0 or nl < last or nl > len(lines):
                    return None
                for k in range(last, nl - 1):
                    if got[k] is None:
                        got[k] = (st + i, [len(lines[k]["Points"])])
                if nl:
                    if got[nl - 1] is None or (nl == last and got[nl - 1][0] == 0 and st + i == 0):
                        got[nl - 1] = (st + i, [])
                    f0, seq = got[nl - 1]
                    if nl >= last and (not seq or seq[-1] != np_ or st + i == f0 + len(seq)):
                        seq += [seq[-1] if seq else np_] * (st + i - f0 - len(seq)) + [np_]
                last = nl
        return [g or (0, [0]) for g in got]

    def strokes(self, n):
        """Handwriting of a slide in the order it was written, numbered from 1."""
        order = [o for o in self.objects(n) if o["Type"] == "MCDrawingPuppet"]
        out = []
        end = max(0, self.frames(n) - 1)
        for oi, o in enumerate(order):
            lines = (o.get("Drawing") or {}).get("Lines") or []
            timing = self.lines_timing(o, n)
            seen = self.shown_from(o, n)
            for k, ln in enumerate(lines):
                if not ln.get("Points"):
                    continue
                start = max(timing[k][0] if timing else 0, int((seen or 0) * self.fps))
                T = self.value(o, "Transform", end, xf_of(o))
                pts = [xf(T, p["X"], p["Y"]) for p in ln["Points"]]
                c = ln.get("Color") or {}
                out.append(dict(obj=o, line=k, frame=start, key=(start, oi, k), pts=pts, T=T,
                                eraser=ln.get("Options") == 2, highlighter=ln.get("Type") == 3,
                                rgba=tuple(float(c.get(x, d)) for x, d in zip("RGBA", (0, 0, 0, 1))),
                                visible=(self.value(o, "Visibility", end, 0.0 if o.get("IsHidden") else 1.0) or 0) >= .5))
        out.sort(key=lambda s: s["key"])
        for i, s in enumerate(out):
            s["number"] = i + 1
        return out

    def pick(self, strokes, nums, what):
        nums = [int(x) for x in ([nums] if isinstance(nums, (int, str)) else nums or [])]
        if not nums:
            raise EditError(f"give the stroke numbers ({what})")
        bad = [x for x in nums if not 1 <= x <= len(strokes)]
        if bad:
            raise EditError(f"stroke {bad[0]} does not exist on this slide (1-{len(strokes)})")
        return [strokes[x - 1] for x in sorted(set(nums))]

    def rebuild(self, o, plan):
        """Give a drawing new lines. plan: [(line dict, first frame, [points visible per frame])] in writing order."""
        lines, runs, free = [], [], 0
        for ln, st, seq in plan:
            st = max(st, free)
            i = len(lines)
            ln["Index"] = i
            if "UniqueId" in ln:
                ln["ParentIndex"] = i - 1
                ln.pop("ParentUniqueId", None)
                if i:
                    ln["ParentUniqueId"] = lines[-1]["UniqueId"]
            lines.append(ln)
            runs.append((st, [(0, i + 1, 0, p) for p in seq]))
            free = st + len(seq)
        d = o["Drawing"]
        d["Lines"] = lines
        d["VisibleLinesRange"] = dict(Location=0, Length=len(lines))
        d["VisiblePointsRange"] = dict(Location=0, Length=len(lines[-1]["Points"]))
        t = self.track(o, "Drawing")
        if t is None:
            return
        keep = t.initial if t.initial[1] == 0 else (0, 1, 0, len(lines[0]["Points"]))
        t.initial, t.runs = keep, runs
        self.touch(t)

    def edit_ink(self, n, e, strokes):
        """strokes: the numbered list taken before any edit, so all numbers in one request mean the same thing."""
        kind = e["type"]
        if kind == "ink_color":
            rgb = parse_color(e.get("color"))
            sel = self.pick(strokes, e.get("strokes"), "strokes")
            for s in sel:
                ln = s["ref"]
                ln["Color"] = dict(R=rgb[0], G=rgb[1], B=rgb[2], A=(ln.get("Color") or {}).get("A", 1.0))
            return dict(slide=n, edit=kind, strokes=len(sel))
        if kind == "ink_move":
            sel = self.pick(strokes, e.get("strokes"), "strokes")
            dx, dy = float(e.get("dx", 0)), float(e.get("dy", 0))
            for s in sel:
                inv = xf_inv(s["T"])
                for p in s["ref"]["Points"]:
                    x, y = xf(s["T"], p["X"], p["Y"])
                    p["X"], p["Y"] = xf(inv, x + dx, y + dy)
            return dict(slide=n, edit=kind, strokes=len(sel))
        old = self.pick(strokes, e.get("strokes"), "strokes")
        fresh = []
        if kind == "ink_replace":
            src_n = int(e.get("from_slide") or n)
            src = strokes if src_n == n else self.numbered(src_n)
            fresh = self.pick(src, e.get("with_strokes"), "with_strokes")
            if any(s["eraser"] for s in fresh):
                raise EditError("an eraser stroke cannot be copied")
            if all(s["eraser"] for s in old):
                raise EditError("these are eraser strokes; choose the writing itself")
        host = next((s for s in old if not s["eraser"]), old[0])
        gone = {}
        for s in old:
            gone.setdefault(s["obj"]["UniqueID"], (s["obj"], []))[1].append(s["ref"])
        for oid, (o, refs) in gone.items():
            timing = self.lines_timing(o, n)
            new_here = fresh if oid == host["obj"]["UniqueID"] else []
            lines = o["Drawing"]["Lines"]
            idx = [i for i, ln in enumerate(lines) if any(ln is r for r in refs)]
            if len(idx) != len(refs):
                raise EditError("the same stroke is deleted or replaced twice")
            if timing is None:
                if new_here:
                    raise EditError("this writing was undone and redone while recording; it cannot be replaced")
                for i in idx:
                    lines[i]["Color"] = dict(lines[i].get("Color") or dict(R=0, G=0, B=0), A=0.0)
                continue
            plan = [(ln, timing[i][0], timing[i][1]) for i, ln in enumerate(lines)]
            made = self._copy_strokes(o, host, old, new_here, src_n if fresh else n, n, e) if new_here else []
            first = plan[idx[0]][1]
            if made:
                after = next((p[1] for i, p in enumerate(plan) if i > idx[0] and i not in idx), None)
                room = (after - first) if after is not None else max(self.frames(n) - first, 1)
                made = squeeze(made, first, room)
            rest = [p for i, p in enumerate(plan) if i not in idx]
            cut = sum(1 for i in range(idx[0]) if i not in idx)
            plan = rest[:cut] + made + rest[cut:]
            if plan:
                self.rebuild(o, plan)
            else:                                            # nothing left: one invisible line keeps the element valid
                lines[idx[0]]["Color"] = dict(lines[idx[0]].get("Color") or dict(R=0, G=0, B=0), A=0.0)
                self.rebuild(o, [(lines[idx[0]], timing[idx[0]][0], timing[idx[0]][1])])
        return dict(slide=n, edit=kind, removed=len(old), written=len(fresh))

    def _copy_strokes(self, o, host, old, fresh, src_n, n, e):
        """Copies of his own strokes, placed over the old ones, with the speed they were written with."""
        bo = bbox([p for s in old for p in s["pts"]])
        bn = bbox([p for s in fresh for p in s["pts"]])
        k = float(e.get("scale") or 1.0)
        cx, cy = (bo[0] + bo[2]) / 2 + float(e.get("dx", 0)), (bo[1] + bo[3]) / 2 + float(e.get("dy", 0))
        sx, sy = (bn[0] + bn[2]) / 2, (bn[1] + bn[3]) / 2
        inv = xf_inv(host["T"])
        color = parse_color(e["color"]) if e.get("color") else None
        out, prev_end, clock = [], None, 0
        for s in fresh:
            src = s["ref"]
            timing = self.lines_timing(s["obj"], src_n)
            seq = list(timing[s["line"]][1]) if timing else []
            st = s["frame"]
            if not seq or seq[-1] != len(src["Points"]):
                seq = seq + [len(src["Points"])]
            ln = copy.deepcopy(src)
            if "UniqueId" in ln:
                ln["UniqueId"] = str(uuid.uuid4()).upper()
            for p in ln["Points"]:
                x, y = xf(s["T"], p["X"], p["Y"])
                p["X"], p["Y"] = xf(inv, cx + (x - sx) * k, cy + (y - sy) * k)
            for key in ("Type", "Thickness", "Options"):     # the same pen as the writing it replaces
                if key in host["ref"]:
                    ln[key] = host["ref"][key]
            base = host["ref"].get("Color") or ln.get("Color") or dict(R=0, G=0, B=0, A=1.0)
            ln["Color"] = dict(R=color[0], G=color[1], B=color[2], A=base.get("A", 1.0)) if color else dict(base)
            clock += 0 if prev_end is None else min(max(0, st - prev_end), int(self.fps * 0.3))
            out.append((ln, clock, seq))
            clock += len(seq)
            prev_end = st + len(seq)
        return out

    def numbered(self, n):
        st = self.strokes(n)
        for s in st:
            s["ref"] = s["obj"]["Drawing"]["Lines"][s["line"]]
        return st

    # ---- pictures
    def pictures(self, n):
        out = []
        for o in self.objects(n):
            if o["Type"] == "MCImagePuppet":
                T = self.value(o, "Transform", max(0, self.frames(n) - 1), xf_of(o))
                w, h = o["Size"]["Width"], o["Size"]["Height"]
                box = bbox([xf(T, x, y) for x, y in ((0, 0), (w, 0), (0, h), (w, h))])
                px = (self.asset.get(o.get("ImageAsset")) or {}).get("Size") or {}
                out.append(dict(id=o["UniqueID"][:8], shows_at=self.shown_from(o, n), box=[round(v) for v in box],
                                pixels=[int(px.get("Width", 0)), int(px.get("Height", 0))], asset=o.get("ImageAsset")))
        return out

    def picture_file(self, n, ident):
        o = self.find(n, ident, "MCImagePuppet", "picture")
        m = self.member(o.get("ImageAsset"))
        if not m:
            raise EditError("this picture's file is missing in the lesson")
        return self.member_bytes(m), m.rsplit(".", 1)[-1].lower()

    def edit_picture(self, n, e):
        o = self.find(n, e.get("id"), "MCImagePuppet", "picture")
        f = os.path.expanduser(e.get("file") or "")
        if not os.path.isfile(f):
            raise EditError(f"picture not found: {f or '(no file given)'}")
        ratio = o["Size"]["Width"] / o["Size"]["Height"]
        with tempfile.TemporaryDirectory(prefix="ecedit_") as tmp:
            src = f
            if f.lower().endswith((".heic", ".heif")) and os.path.exists("/usr/bin/sips"):
                src = os.path.join(tmp, "in.png")
                subprocess.run(["/usr/bin/sips", "-s", "format", "png", f, "--out", src], check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            out = os.path.join(tmp, "out.png")
            # whole picture inside the old frame: transparent margins when the shape differs, never stretched
            pad = (f"format=rgba,scale='min(4096,iw)':'min(4096,ih)':force_original_aspect_ratio=decrease,"
                   f"pad='ceil(max(iw,ih*{ratio:.8f}))':'ceil(max(ih,iw/{ratio:.8f}))':(ow-iw)/2:(oh-ih)/2:color=black@0")
            ffmpeg(["-v", "error", "-y", "-i", src, "-frames:v", "1", "-vf", pad, "-pix_fmt", "rgba", out],
                   what="reading the picture")
            with open(out, "rb") as fh:
                data = fh.read()
        w, h = struct.unpack(">II", data[16:24])
        o["ImageAsset"] = self.add_asset("ImageAssets", "Images", data, "png", Type="MCImageAsset",
                                         Size=dict(Width=float(w), Height=float(h)), Orientation=1)
        return dict(slide=n, edit="picture", id=o["UniqueID"][:8], pixels=[w, h])

    # ---- saving
    def save(self, out: str) -> str:
        now, offset = int(time.time()), 0
        for i, sid in enumerate(self.ids):
            n = i + 1
            if self.slide(n)["Time"]["TimeRange"].get("Offset") != offset or n in self.edited:
                self.slide(n)["Time"]["TimeRange"]["Offset"] = offset
                self.edited.add(n)
            offset += self.frames(n)
        self.meta["RecordingDuration"] = offset
        self.project["Time"]["TimeRange"]["Duration"] = offset
        self.meta["ModificationDate"] = self.project["ModificationDate"] = now
        js = {"project.json": self.project, "metadata.json": self.meta, "assets.json": self.assets}
        js.update({f"Scenes/{self.ids[n - 1]}.json": self.slide(n) for n in self.edited})
        for name, obj in js.items():
            self.changed[name] = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        for tid in self.touched:
            self.changed[f"Tracks/{tid}.track"] = self.tracks[tid].dump()
        tmp = out + ".part"
        try:
            with zipfile.ZipFile(tmp, "w") as z:
                stamp = time.localtime()[:6]
                for info in self.zip.infolist():
                    new = zipfile.ZipInfo(info.filename, stamp if info.filename in self.changed else info.date_time)
                    new.compress_type, new.external_attr = info.compress_type, info.external_attr
                    z.writestr(new, self.member_bytes(info.filename),
                               compresslevel=1 if info.filename.startswith("Assets/") else None)
                for name in self.changed:
                    if name not in self.names:
                        new = zipfile.ZipInfo(name, stamp)
                        new.compress_type, new.external_attr = zipfile.ZIP_DEFLATED, 0o644 << 16
                        z.writestr(new, self.changed[name], compresslevel=1)
            with zipfile.ZipFile(tmp) as z:                  # read everything back before the file gets its name
                for name in set(self.names) | set(self.changed):
                    if z.read(name) != self.member_bytes(name):
                        raise EditError(f"check failed after saving ({name})")
            if file_hash(self.path) != self.hash:
                raise EditError("the original file changed while it was being read (still syncing?); try again")
            if os.path.exists(out):
                raise EditError(f"already exists: {out}")
            os.replace(tmp, out)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        return out


# ------------------------------------------------------------------ small helpers
def file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def snap(t, gaps, starting):
    """Move a cut into the nearest pause (at most 0.4 s away), close to the speech that is replaced."""
    best = None
    for a, b in gaps:
        inside = min(max(t, a), b)
        if abs(inside - t) <= 0.4 and (best is None or abs(inside - t) < abs(best[0] - t)):
            best = (inside, a, b)
    if not best:
        return t
    _, a, b = best
    edge = min(0.1, (b - a) / 2)
    return b - edge if starting else a + edge


def squeeze(made, first, room):
    """Fit the new strokes in the time before the next one: written a little faster when needed, never later."""
    total = made[-1][1] + len(made[-1][2])
    k = min(1.0, room / total)
    out, free = [], first
    for i, (ln, st, seq) in enumerate(made):
        a = max(free, first + int(st * k))
        count = max(1, int(len(seq) * k))
        pick = [seq[min(len(seq) - 1, int((j + 1) * len(seq) / count) - 1)] for j in range(count)]
        pick[-1] = len(ln["Points"])
        out.append((ln, a, pick))
        free = a + count
    return out


def parse_color(c):
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(c or ""))
    if not m:
        raise EditError("colour must look like #FF3333")
    return tuple(int(m.group(1)[i:i + 2], 16) / 255 for i in (0, 2, 4))


INK = ("ink_delete", "ink_color", "ink_move", "ink_replace")


def edit(path, edits, out) -> list:
    """Apply all edits, or none. Returns one note per edit."""
    if not edits:
        raise EditError("no edits given")
    les = Lesson(path)
    try:
        les.edited, notes, voice, ink = set(), [], {}, {}
        for e in edits:
            n, kind = e.get("slide"), e.get("type")
            les.slide(n)
            les.edited.add(n)
            if kind == "audio":
                voice.setdefault(n, []).append(e)
            elif kind == "text":
                notes.append(les.edit_text(n, e))
            elif kind == "picture":
                notes.append(les.edit_picture(n, e))
            elif kind in INK:
                if n not in ink:
                    ink[n] = les.numbered(n)
                notes.append(les.edit_ink(n, e, ink[n]))
            else:
                raise EditError(f"unknown edit type: {kind}")
        for n, es in voice.items():                          # after the rest: it may move everything in time
            notes += les.edit_voice(n, es)
        les.save(out)
        return notes
    finally:
        les.close()


# ------------------------------------------------------------------ picture of the handwriting with numbers
_GLYPH = {"0": (7, 5, 5, 5, 7), "1": (2, 6, 2, 2, 7), "2": (7, 1, 7, 4, 7), "3": (7, 1, 7, 1, 7), "4": (5, 5, 7, 1, 1),
          "5": (7, 4, 7, 1, 7), "6": (7, 4, 7, 5, 7), "7": (7, 1, 1, 2, 2), "8": (7, 5, 7, 5, 7), "9": (7, 5, 7, 1, 7)}


def ink_map(strokes, width=1400):
    """PNG of the given strokes, zoomed to fit, each with its number beside its first point."""
    x0, y0, x1, y1 = bbox([p for s in strokes for p in s["pts"]])
    m = 30
    x0, y0, x1, y1 = x0 - m, y0 - m, x1 + m, y1 + m
    k = min(width / (x1 - x0), 900 / (y1 - y0), 3.0)
    W, H = max(80, int((x1 - x0) * k)), max(60, int((y1 - y0) * k))
    px = bytearray(b"\x16\x18\x20" * (W * H))

    def box(ax, ay, bx, by, c):
        ax, bx = max(0, int(ax)), min(W, int(bx))
        if bx > ax:
            row = bytes(c) * (bx - ax)
            for y in range(max(0, int(ay)), min(H, int(by))):
                px[(y * W + ax) * 3:(y * W + bx) * 3] = row

    for s in strokes:
        c = [int(255 * v) for v in s["rgba"][:3]]
        if s["eraser"]:
            c = [150, 60, 60]
        elif sum(c) < 200:
            c = [150, 155, 170]                              # dark ink would vanish on the dark map
        pts = [((x - x0) * k, (y - y0) * k) for x, y in s["pts"]]
        for (ax, ay), (bx, by) in zip(pts, pts[1:] or pts):
            steps = int(max(abs(bx - ax), abs(by - ay)) / 1.5) + 1
            for i in range(steps + 1):
                x, y = ax + (bx - ax) * i / steps, ay + (by - ay) * i / steps
                box(x - 1.5, y - 1.5, x + 1.5, y + 1.5, c)
    taken = []
    for s in strokes:
        t, z = str(s["number"]), 3
        w, h = len(t) * 4 * z + z, 7 * z
        bx, by = (s["pts"][0][0] - x0) * k + 4, (s["pts"][0][1] - y0) * k - h - 2
        for _ in range(12):
            if not any(abs(bx - a) < (w + c) / 2 + 2 and abs(by - b) < h for a, b, c in taken):
                break
            by -= h
            if by < 0:
                by, bx = by + 6 * h, bx + w
        bx, by = min(max(0, bx), W - w), min(max(0, by), H - h)
        taken.append((bx, by, w))
        box(bx, by, bx + w, by + h, (255, 214, 0))
        for i, d in enumerate(t):
            for r, bits in enumerate(_GLYPH[d]):
                for q in range(3):
                    if bits & (4 >> q):
                        box(bx + z + (i * 4 + q) * z, by + (r + 1) * z, bx + z + (i * 4 + q + 1) * z, by + (r + 2) * z, (0, 0, 0))
    raw = b"".join(b"\0" + bytes(px[y * W * 3:(y + 1) * W * 3]) for y in range(H))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")
