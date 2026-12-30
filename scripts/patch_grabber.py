#!/usr/bin/env python3
"""
Small fixes applied to the iptv-org/epg grabber after it is cloned or updated.

  tvguide.com   The site's API sends programme pictures (showcards/posters), but the
                grabber's tvguide.com config doesn't copy them into the guide. This adds
                them as <icon>, using the details it already downloads (no extra requests).

Each patch is skipped with a note if upstream changed the file, so this script never
breaks a run. It is safe to run more than once.

  python3 scripts/patch_grabber.py grabber
"""
import os
import re
import sys

MARK = "/* pt-epg patch: programme images */"

TVGUIDE_HELPER = r"""

""" + MARK + r"""
function __ptEpgImage(images) {
  if (!Array.isArray(images)) return null
  const score = i => {
    const type = (i.imageType && i.imageType.typeName) || ''
    const w = Number(i.width) || 0
    // landscape "showcard" first, avoid the huge 4K files (2 MB+) when something smaller exists
    return (type === 'showcard' ? 0 : 1e6) + (w > 1920 ? 2e6 : 0) + Math.abs(w - 1280)
  }
  const best = images.filter(i => i && i.bucketPath).sort((a, b) => score(a) - score(b))[0]
  return best ? 'https://www.tvguide.com/a/img/catalog' + best.bucketPath : null
}
"""


def patch_tvguide(grabber):
    path = os.path.join(grabber, "sites", "tvguide.com", "tvguide.com.config.js")
    if not os.path.exists(path):
        return "tvguide.com: config not found - skipped"
    src = open(path, encoding="utf-8").read()
    if MARK in src:
        return "tvguide.com: already patched"
    pat = re.compile(r"(stop:\s*dayjs\.unix\(\s*item\.endTime\s*\|\|\s*queue\.i\.endTime\s*\))")
    if not pat.search(src) or "item.images" in src:
        return "tvguide.com: config changed upstream - skipped (images may already be included)"
    src = pat.sub(r"\1,\n          icon: __ptEpgImage(item.images)", src, count=1)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src.rstrip() + "\n" + TVGUIDE_HELPER)
    return "tvguide.com: programme images enabled"


def main():
    grabber = sys.argv[1] if len(sys.argv) > 1 else "grabber"
    for fn in (patch_tvguide,):
        try:
            print("patch_grabber:", fn(grabber))
        except Exception as e:  # never fail the build because of a patch
            print(f"patch_grabber: {fn.__name__} failed ({e}) - skipped")


if __name__ == "__main__":
    main()
