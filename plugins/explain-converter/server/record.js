// Records the Mac's microphone to a .wav while a small window is open (macOS only, nothing to install).
// osascript -l JavaScript record.js <out.wav> <window text> <stop button> <cancel button>
// Prints: ok | cancel | denied | failed
ObjC.import("AVFoundation");
ObjC.import("Foundation");

function wait(seconds) {
  $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(seconds));
}

function access() {                       // 0 not asked yet, 1 restricted, 2 denied, 3 allowed
  return Number($.AVCaptureDevice.authorizationStatusForMediaType($("soun")));
}

function recorder(path) {
  const settings = $({ AVFormatIDKey: 1819304813, AVSampleRateKey: 44100.0, AVNumberOfChannelsKey: 1,
                       AVLinearPCMBitDepthKey: 16, AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false });
  const r = $.AVAudioRecorder.alloc.initWithURLSettingsError($.NSURL.fileURLWithPath(path), settings, $());
  return r.isNil() ? null : r;
}

function run(argv) {
  const app = Application.currentApplication();
  app.includeStandardAdditions = true;
  let r = recorder(argv[0]);
  if (!r) return "failed";
  if (access() === 0) {                   // the first time: recording makes macOS ask; what comes before the answer is thrown away
    r.record;
    for (let i = 0; i < 300 && access() === 0; i++) wait(0.2);
    r.stop;
    r = recorder(argv[0]);
  }
  if (access() !== 3) return "denied";
  if (!r || !r.record) return "failed";
  try {
    app.activate();
    const d = app.displayDialog(argv[1], { withTitle: "Explain Converter", buttons: [argv[3], argv[2]],
                                           defaultButton: 2, cancelButton: 1, givingUpAfter: 180 });
    wait(0.15);
    r.stop;
    return "ok";
  } catch (e) {
    r.stop;
    return e.errorNumber === -128 ? "cancel" : "failed";
  }
}
