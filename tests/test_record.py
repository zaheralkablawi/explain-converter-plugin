"""The recording windows without a Mac: osascript is replaced by a script that presses the given buttons.
EC_FFMPEG=$(which ffmpeg) python3 tests/test_record.py <a test lesson.explain>      (the microphone itself is only proven on a Mac)"""
import json
import os
import stat
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="ectest_")
FAKE = os.path.join(TMP, "osascript")
with open(FAKE, "w") as fh:
    fh.write(f"""#!{sys.executable}
import json, shutil, sys
q = json.load(open({TMP + '/keys'!r}))
k = q.pop(0)
json.dump(q, open({TMP + '/keys'!r}, "w"))
open({TMP + '/log'!r}, "a").write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\\n")
if "-l" in sys.argv:
    if k in ("loud", "silent"):
        shutil.copy({TMP!r} + "/" + k + ".wav", sys.argv[4]); k = "ok"
print(k)
""")
os.chmod(FAKE, os.stat(FAKE).st_mode | stat.S_IXUSR)
os.environ.update(EC_OSASCRIPT=FAKE, EC_AFPLAY="/none", EC_PLUGIN_DIR=os.path.join(TMP, "plug"))
sys.path[:0] = [os.path.join(ROOT, "plugins", "explain-converter", "server"), os.path.join(ROOT, "tests")]
import ec_mcp as M  # noqa: E402
from test_edit import tone  # noqa: E402

M.find_ffmpeg = lambda: os.environ["EC_FFMPEG"]


def main(lesson):
    tone(TMP + "/loud.wav", 2)
    tone(TMP + "/silent.wav", 0, 1)

    def flow(*keys):
        with open(TMP + "/keys", "w") as fh:
            json.dump(keys, fh, ensure_ascii=False)
        out = json.loads(M.t_record({"project": lesson, "slide": 1, "from": 10, "to": 13})[0]["text"])
        with open(TMP + "/keys") as fh:
            assert json.load(fh) == [], "windows left over"
        return out

    r = flow(M.B_WRONG, M.B_REC, "loud", M.B_HEAR, M.B_AGAIN, "loud", M.B_USE)
    assert r["state"] == "accepted" and os.path.isfile(r["clip"]), r
    out = os.path.join(TMP, "out.explain")
    note = M.ec_edit.edit(lesson, [{"type": "audio", "slide": 1, "clip": r["clip"], "from": r["from"], "to": r["to"],
                                    "snap": False}], out)[0]
    assert 1.9 < note["recording_seconds"] < 2.4, note
    assert flow(M.B_CANCEL)["state"] == "cancelled"
    assert flow(M.B_REC, "cancel", M.B_CANCEL)["state"] == "cancelled"
    assert flow(M.B_REC, "denied")["state"] == "microphone_blocked"
    assert flow(M.B_REC, "failed")["state"] == "failed"
    assert flow(M.B_REC, "silent", M.B_REC, "silent")["state"] == "no_sound"
    assert json.loads(M.t_recent({"folder": TMP})[0]["text"])["newest_first"][0]["path"].endswith(".wav")
    print(open(TMP + "/log").readline().strip()[-160:])
    print("all recording checks passed")


if __name__ == "__main__":
    main(sys.argv[1])
