"""Editing checks, no engine needed:  EC_FFMPEG=$(which ffmpeg) python3 tests/test_edit.py <a test lesson.explain>
Works on copies in a temp folder. The lesson stays outside this public repository."""
import math
import os
import shutil
import struct
import sys
import tempfile
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "plugins", "explain-converter", "server"))
import ec_edit as E  # noqa: E402

E.FFMPEG = os.environ.get("EC_FFMPEG") or shutil.which("ffmpeg")
RTF = (r"{\rtf1\ansi{\fonttbl\f0 A;\f1 B;}{\colortbl;\red255\green0\blue0;}" "\n"
       r"\f0\fs80 \cf1 \uc0\u1587 \u178  + \cf2 5\cf1 \u1587  = 0\f1 end}")


def tone(path, seconds, lead=0.5):
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(E.RATE)
        n = int(lead * E.RATE)
        w.writeframes(b"\0\0" * n + b"".join(struct.pack("<h", int(6000 * math.sin(i * 0.1)))
                                              for i in range(int(seconds * E.RATE))) + b"\0\0" * n)


def refuses(fn):
    try:
        fn()
    except E.EditError:
        return True
    return False


def main(lesson):
    tmp = tempfile.mkdtemp(prefix="ectest_")
    src, clip, k = os.path.join(tmp, "in.explain"), os.path.join(tmp, "clip.wav"), [0]
    shutil.copy(lesson, src)
    before = E.file_hash(src)

    def run(*edits):
        k[0] += 1
        out = os.path.join(tmp, f"out{k[0]}.explain")
        return E.edit(src, list(edits), out), E.Lesson(out)

    assert E.rtf_plain(E.rtf_set(RTF, "س² + ٤س = 0end")) == "س² + ٤س = 0end"
    assert r"\cf2 {\uc0 \u1636 }\cf1" in E.rtf_set(RTF, "س² + ٤س = 0end")          # keeps the colour in place
    assert E.rtf_plain(E.rtf_set(RTF, "a{b}\\\nج")) == "a{b}\\\nج"
    tone(clip, 5)
    a = E.Lesson(src)
    assert refuses(lambda: a.slide(0)) and refuses(lambda: a.slide(a.count() + 1))
    n = next(i for i in range(1, a.count() + 1) if a.voice(i) and a.frames(i) > 300)
    late = [s["frame"] for s in a.strokes(n) if s["frame"] >= 180]
    notes, b = run(dict(type="audio", slide=n, clip=clip, snap=False, **{"from": 4, "to": 6}))
    grown = b.frames(n) - a.frames(n)
    assert 90 <= grown <= 100, grown                                              # 5 s in place of 2 s
    assert [s["frame"] - grown for s in b.strokes(n) if s["frame"] >= 180 + grown] == late
    assert all(b.start_seconds(i) > a.start_seconds(i) for i in range(n + 1, a.count() + 1))
    tone(clip, 0.5)
    notes, b = run(dict(type="audio", slide=n, clip=clip, snap=False, **{"from": 4, "to": 6}))
    assert b.frames(n) == a.frames(n) and [s["frame"] for s in b.strokes(n)] == [s["frame"] for s in a.strokes(n)]
    ink = [s for s in a.strokes(n) if not s["eraser"]]
    if len(ink) > 2:
        x, y = ink[-1]["number"], ink[-2]["number"]
        notes, b = run(dict(type="ink_replace", slide=n, strokes=[y], with_strokes=[x]))
        c0, c1 = E.bbox(ink[-2]["pts"]), E.bbox(b.strokes(n)[y - 1]["pts"])
        assert abs(sum(c0) - sum(c1)) < 0.01 and len(b.strokes(n)) == len(a.strokes(n))
    t = next((i, x) for i in range(1, a.count() + 1) for x in a.texts(i) if x["text"].strip())
    notes, b = run(dict(type="text", slide=t[0], id=t[1]["id"], text="نص ٥"))
    assert "نص ٥" in [x["text"] for x in b.texts(t[0])]
    out = os.path.join(tmp, "none.explain")
    assert refuses(lambda: E.edit(src, [dict(type="text", slide=t[0], id=t[1]["id"], text="x"),
                                        dict(type="picture", slide=1, id="zz", file=clip)], out))
    assert not os.path.exists(out) and not os.path.exists(out + ".part") and E.file_hash(src) == before
    shutil.rmtree(tmp)
    print("all editing checks passed")


if __name__ == "__main__":
    main(sys.argv[1])
