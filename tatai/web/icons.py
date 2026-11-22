"""Host app icons for the session list: read from the person's installed apps, cached per app version."""
import os
from pathlib import Path
import plistlib
import subprocess

from tatai import identity, paths

HOST_ICON_DIRS = (Path('/Applications'), Path.home() / 'Applications')
HOST_ICON_APPS = {'/api/host-icons/codex.png': (('ChatGPT.app', 'Codex.app'), 'codex'),
                  '/api/host-icons/claude.png': (('Claude.app',), 'claude'),
                  '/api/host-icons/antigravity.png': (('Antigravity.app', 'Google Antigravity.app', 'Gemini.app'), 'antigravity')}
ANTIGRAVITY_LOGO_JXA = """ObjC.import("AppKit");
function run(argv) {
  var bundle = $.NSBundle.bundleWithPath($(argv[0]));
  if (!bundle) throw new Error("bundle");
  var logo = bundle.imageForResource($("logo_antigravity_color"));
  if (!logo) throw new Error("logo");
  var rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, 64, 64, 8, 4, true, false, $.NSCalibratedRGBColorSpace, 0, 0);
  $.NSGraphicsContext.saveGraphicsState;
  var ctx = $.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep);
  $.NSGraphicsContext.setCurrentContext(ctx);
  ctx.setImageInterpolation($.NSImageInterpolationHigh);
  var bg = $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius($.NSMakeRect(4, 4, 56, 56), 13, 13);
  $.NSColor.whiteColor.setFill;
  bg.fill;
  $.NSColor.colorWithCalibratedWhiteAlpha(0.82, 1.0).setStroke;
  bg.setLineWidth(1.2);
  bg.stroke;
  logo.drawInRectFromRectOperationFraction($.NSMakeRect(12, 12, 40, 40), $.NSZeroRect, $.NSCompositeSourceOver, 1.0);
  $.NSGraphicsContext.restoreGraphicsState;
  var png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
  if (!png || !png.writeToFileAtomically($(argv[1]), true)) throw new Error("write");
  return "ok";
}"""


def _extract_antigravity_logo(car, target):
    """Render `logo_antigravity_color` from AntigravityLogo.bundle/Assets.car onto a 64x64 badge."""
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        bundle_dir = Path(td) / 'AntigravityLogo.bundle'
        bundle_dir.mkdir(mode=0o700)
        shutil.copyfile(car, bundle_dir / 'Assets.car')
        with (bundle_dir / 'Info.plist').open('wb') as stream:
            plistlib.dump({'CFBundleIdentifier': identity.LOGO_BUNDLE_ID}, stream)
        subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-e', ANTIGRAVITY_LOGO_JXA,
                        str(bundle_dir), str(target)],
                       check=True, capture_output=True, timeout=20)
    if not target.is_file():
        raise OSError('antigravity logo output missing')


def host_app_icon(bundles, name):
    """The installed desktop app's own icon as a small PNG, cached per app version.

    Brand artwork is read from the user's installed app, never shipped with
    this project. Returns None when the app is not installed.
    """
    for bundle in bundles:
        app = next((root / bundle for root in HOST_ICON_DIRS if (root / bundle).is_dir()), None)
        if app is None:
            continue
        if name == 'antigravity':
            car = app / 'Contents' / 'Resources' / 'AntigravityLogo.bundle' / 'Assets.car'
            if car.is_file():
                try:
                    stamp = int(car.stat().st_mtime)
                    cache = paths.DATA_DIR / 'host-icons' / f'antigravity-logo-{stamp}.png'
                    if not cache.is_file():
                        cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        temporary = cache.with_suffix('.tmp.png')
                        _extract_antigravity_logo(car, temporary)
                        os.replace(temporary, cache)
                    return cache.read_bytes()
                except (OSError, ValueError, subprocess.SubprocessError):
                    if bundle == 'Gemini.app':
                        continue
            elif bundle == 'Gemini.app':
                # Plain Gemini.app without AntigravityLogo.bundle would expose Gemini's 4-point star.
                continue
        try:
            with (app / 'Contents' / 'Info.plist').open('rb') as stream:
                info = plistlib.load(stream)
            icon_name = info.get('CFBundleIconFile') or ''
            source = app / 'Contents' / 'Resources' / (icon_name if icon_name.endswith('.icns') else icon_name + '.icns')
            stamp = int(source.stat().st_mtime)
            cache = paths.DATA_DIR / 'host-icons' / f'{name}-{stamp}.png'
            if not cache.is_file():
                cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                temporary = cache.with_suffix('.tmp.png')
                subprocess.run(['/usr/bin/sips', '-s', 'format', 'png', '-z', '64', '64', str(source), '--out', str(temporary)],
                               check=True, capture_output=True, timeout=20)
                os.replace(temporary, cache)
            return cache.read_bytes()
        except (OSError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError):
            continue
    return None
