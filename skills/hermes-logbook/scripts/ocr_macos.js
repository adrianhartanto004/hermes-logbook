// Read text from images with Apple's built-in Vision framework (offline, no network).
// Part of hermes-logbook. Called by logbook_ocr.py; reads only the images given as arguments.
// Usage: osascript -l JavaScript ocr_macos.js <image> [<image> ...]
// Prints JSON: {"<path>": "<text>" | null}
ObjC.import('Foundation');
ObjC.import('Vision');

function ocrOne(path) {
  const url = $.NSURL.fileURLWithPath(path);
  const handler = $.VNImageRequestHandler.alloc.initWithURLOptions(url, $.NSDictionary.dictionary);
  const req = $.VNRecognizeTextRequest.alloc.init;
  req.setRecognitionLevel(0);            // 0 = accurate
  req.setUsesLanguageCorrection(true);
  if (req.respondsToSelector('setAutomaticallyDetectsLanguage:')) req.setAutomaticallyDetectsLanguage(true);
  const err = $();
  if (!handler.performRequestsError($.NSArray.arrayWithObject(req), err)) return null;
  const results = req.results;
  const lines = [];
  for (let i = 0; i < results.count; i++) {
    const obs = results.objectAtIndex(i);
    const cand = obs.topCandidates(1);
    if (cand.count < 1) continue;
    let y = 0, x = 0;
    try { const b = obs.boundingBox; y = b.origin.y + b.size.height; x = b.origin.x; } catch (e) {}
    lines.push({ y: y, x: x, t: ObjC.unwrap(cand.objectAtIndex(0).string) });
  }
  // Vision's origin is bottom-left: sort top-to-bottom, then left-to-right
  lines.sort((a, b) => (Math.abs(b.y - a.y) > 0.01 ? b.y - a.y : a.x - b.x));
  return lines.map(l => l.t).join('\n');
}

function run(argv) {
  const out = {};
  for (const p of argv) {
    try { out[p] = ocrOne(p); } catch (e) { out[p] = null; }
  }
  return JSON.stringify(out);
}
