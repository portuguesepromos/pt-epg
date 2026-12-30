#!/usr/bin/env python3
"""
Merge the per-site guides produced by iptv-org/epg into ONE guide.

For every channel (e.g. "RTP1.pt") it looks at every source that has it
(meo.pt, nostv.pt, vodafone.pt ...) and keeps the source with the best
coverage from "now" onwards. So if MEO breaks for a channel, NOS or
Vodafone takes over automatically.

It then also writes the same programmes under every alias ID listed in
aliases.json, so the tvg-id values already in your playlist keep working.

Usage:
  python3 scripts/merge.py --input guides --aliases aliases.json --output public/epg.xml
Only the Python standard library is used.
"""
import argparse
import glob
import gzip
import json
import math
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape, quoteattr

# Lower index = preferred when two sources are equally good
PRIORITY = ["meo.pt", "nostv.pt", "vodafone.pt", "rtp.pt", "sporttv.pt",
            "tvi.iol.pt", "opto.sic.pt", "meuguia.tv", "chaines-tv.orange.fr"]


def parse_time(s):
    # XMLTV format: "20261024133000 +0000"
    s = s.strip()
    fmt = "%Y%m%d%H%M%S %z" if " " in s else "%Y%m%d%H%M%S"
    dt = datetime.strptime(s, fmt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def base_id(xmltv_id):
    # build_channels.py already gives every channel one clean id
    return xmltv_id.strip()


# During the grab every source gets its own id ("HBO.us~src3" = 4th source of HBO.us in
# channels.xml). Otherwise the grabber files all feeds of one site under the same id and
# e.g. HBO East + HBO West programmes end up mixed in one channel.
SEP = "~src"
OTHER_FEED = re.compile(r"\b(west|pacific|mountain|central)\b", re.I)


def split_id(cid):
    if SEP in cid:
        real, _, n = cid.rpartition(SEP)
        if n.isdigit():
            return real, int(n)
    return cid, None


def read_channels(path):
    """[(xmltv_id, site, name, n-th source of that id)] in file order"""
    out, count = [], {}
    if path and os.path.exists(path):
        for el in ET.parse(path).getroot().iter("channel"):
            cid = el.get("xmltv_id", "")
            n = count.get(cid, 0)
            count[cid] = n + 1
            out.append((cid, el.get("site"), (el.text or "").strip(), n))
    return out


def prepare(channels, out_path):
    """Write a copy of channels.xml where every source has its own xmltv_id."""
    text = open(channels, encoding="utf-8").read()
    count = {}

    def sub(m):
        cid = m.group(1)
        n = count.get(cid, 0)
        count[cid] = n + 1
        return f'xmltv_id="{cid}{SEP}{n}"' if cid else m.group(0)

    text = re.sub(r'xmltv_id="([^"]*)"', sub, text)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"{sum(count.values())} sources of {len(count)} channels -> {out_path}")


def load_guide(path):
    site = os.path.basename(path).replace(".xml", "")
    channels, programmes = {}, {}
    for _, el in ET.iterparse(path, events=("end",)):
        if el.tag == "channel":
            cid = split_id(base_id(el.get("id", "")))[0]
            if cid:
                channels.setdefault(cid, {"names": [], "icon": None, "url": None})
                for dn in el.findall("display-name"):
                    if dn.text and dn.text not in channels[cid]["names"]:
                        channels[cid]["names"].append(dn.text)
                icon = el.find("icon")
                if icon is not None and not channels[cid]["icon"]:
                    channels[cid]["icon"] = icon.get("src")
            el.clear()
        elif el.tag == "programme":
            key = base_id(el.get("channel", ""))
            cid = split_id(key)[0]
            el.set("channel", cid)
            # Programme pictures: players read <icon src>. Some sites (tvpassport.com ...)
            # only send the newer <image> tag, so its picture becomes the <icon>.
            imgs = el.findall("image")
            if el.find("icon") is None:
                url = next((i.text.strip() for i in imgs if usable_image(i.text)), None)
                if url:
                    set_icon(el, url)
            for img in imgs:
                el.remove(img)
            for ic in el.findall("icon"):
                if not usable_image(ic.get("src")):
                    el.remove(ic)
            # keyed by the grab id (may carry ~srcN); start/stop kept for scoring
            programmes.setdefault(key, []).append(
                (el.get("start"), el.get("stop"), ET.tostring(el, encoding="unicode").strip()))
            el.clear()
    return site, channels, programmes


# XMLTV element order inside <programme>; <icon> goes before the first of these
AFTER_ICON = ("url", "country", "episode-num", "video", "audio", "previously-shown", "premiere",
              "last-chance", "new", "subtitles", "rating", "star-rating", "review", "image")


def usable_image(url):
    """real picture URL? (tvpassport.com sends its bare image folder when a show has no picture)"""
    url = (url or "").strip()
    return url.startswith(("http://", "https://")) and not url.endswith("/")


def set_icon(el, url):
    icon = ET.Element("icon", {"src": url})
    idx = next((i for i, ch in enumerate(list(el)) if ch.tag in AFTER_ICON), len(el))
    el.insert(idx, icon)


TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)
ICON_RE = re.compile(r'<icon src="([^"]+)"')


def title_key(xml):
    m = TITLE_RE.search(xml)
    t = m.group(1) if m else ""
    t = t.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&apos;", "'").replace("&quot;", '"')
    t = re.sub(r"\(\d{4}\)\s*$", "", t)                 # "Pitch Perfect 3 (2017)" == "Pitch Perfect 3"
    return re.sub(r"[^a-z0-9]", "", t.lower())


def borrow_images(progs, others, tolerance_min=15):
    """Programmes without a picture take one from another source of the same channel:
    same title, starting within +-tolerance minutes."""
    pool = {}
    for _, plist in others:
        for st, _, xml in plist:
            m = ICON_RE.search(xml)
            if not m:
                continue
            try:
                t = parse_time(st)
            except Exception:
                continue
            k = title_key(xml)
            if k:
                pool.setdefault(k, []).append((t, m.group(1)))
    if not pool:
        return progs, 0
    out, n = [], 0
    for st, sp, xml in progs:
        if "<icon " not in xml:
            k = title_key(xml)
            cands = pool.get(k)
            if not cands:   # titles that differ a bit: "SportsCenter" vs "SportsCenter with SVP"
                cands = [c for pk, v in pool.items() if len(pk) >= 6 and len(k) >= 6
                         and (pk.startswith(k) or k.startswith(pk)) for c in v]
            try:
                t = parse_time(st)
            except Exception:
                t = None
            if t and cands:
                best = min(cands, key=lambda c: abs((c[0] - t).total_seconds()))
                if abs((best[0] - t).total_seconds()) <= tolerance_min * 60:
                    el = ET.fromstring(xml)
                    set_icon(el, best[1].replace("&amp;", "&"))
                    xml = ET.tostring(el, encoding="unicode").strip()
                    n += 1
        out.append((st, sp, xml))
    return out, n


def coverage_hours(progs, now, max_len_h=12, horizon_h=None):
    """Hours of guide from now on, counting overlaps only once and ignoring
    the bogus multi-day "programmes" some sources emit."""
    spans = []
    for start, stop, _ in progs:
        try:
            a, b = parse_time(start), parse_time(stop)
        except Exception:
            continue
        a = max(a, now)
        if horizon_h is not None:
            b = min(b, now + timedelta(hours=horizon_h))
        if b <= a:
            continue
        spans.append((a.timestamp(), min(b.timestamp(), a.timestamp() + max_len_h * 3600)))
    total, cur_a, cur_b = 0.0, None, None
    for a, b in sorted(spans):
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                total += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        total += cur_b - cur_a
    return total / 3600


def logo_key(cid):
    """'RTP.1.HD.pt' / 'RTP1.pt' / 'rtp1.pt' -> 'rtp1.pt'"""
    base, _, cc = (cid or "").split("@")[0].rpartition(".")
    base = re.sub(r"(\.|^)(HD|FHD|UHD|SD|4K)(?=\.|$)", ".", base, flags=re.I)
    return re.sub(r"[^a-z0-9]", "", base.lower()) + "." + cc.lower()


def load_logo_db(path):
    """iptv-org logos.json (downloaded by the grabber's npm install) -> {key: url}"""
    if not path or not os.path.exists(path):
        return {}
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        print(f"warning: could not read {path}: {e}")
        return {}
    rank_fmt = {"PNG": 0, "SVG": 1, "JPEG": 2, "WebP": 3}
    best = {}
    for l in data:
        cid, url = l.get("channel"), l.get("url")
        if not cid or not url:
            continue
        rank = (l.get("feed") is not None, not l.get("in_use", True), rank_fmt.get(l.get("format"), 9))
        keys = ([cid + "@" + l["feed"]] if l.get("feed") else []) + [cid, cid.lower(), logo_key(cid)]
        for k in keys:
            if k not in best or rank < best[k][0]:
                best[k] = (rank, url)
    return {k: v[1] for k, v in best.items()}


def source_ids(channels_xml, sites_dir):
    """{my xmltv_id: [iptv-org ids of its sources]} - read from the grabber's sites/*/*.channels.xml"""
    wanted = {}
    for el in ET.parse(channels_xml).getroot().iter("channel"):
        wanted.setdefault(el.get("site"), {}).setdefault(el.get("site_id"), set()).add(el.get("xmltv_id", ""))
    out = {}
    for site, ids in wanted.items():
        for f in glob.glob(os.path.join(sites_dir, site, "*.channels.xml")):
            try:
                root = ET.parse(f).getroot()
            except Exception:
                continue
            for el in root.iter("channel"):
                orig = el.get("xmltv_id")
                for mine in ids.get(el.get("site_id"), ()):
                    if orig and orig not in out.setdefault(mine, []):
                        out[mine].append(orig)
    return out


def db_logo(db, ids):
    for i in ids:
        for k in (i, i.split("@")[0], i.lower(), logo_key(i)):
            if k in db:
                return db[k]
    return None


def fill_gaps(primary, others, max_len_h=12):
    """Add programmes from other sources only where the primary source has nothing."""
    spans = []
    for st, sp, _ in primary:
        try:
            spans.append((parse_time(st), parse_time(sp)))
        except Exception:
            pass
    out, added = list(primary), {}
    for site, progs in others:
        for p in progs:
            try:
                a, b = parse_time(p[0]), parse_time(p[1])
            except Exception:
                continue
            if b <= a or (b - a).total_seconds() > max_len_h * 3600:
                continue
            if any(a < e and b > s for s, e in spans):
                continue
            spans.append((a, b))
            out.append(p)
            added[site] = added.get(site, 0) + 1
    return out, added


def dedupe(progs):
    """Sort by start time and drop programmes that start at the same time as the previous one."""
    out, seen = [], set()
    for p in sorted(progs, key=lambda p: parse_time(p[0])):
        if p[0] in seen:
            continue
        seen.add(p[0])
        out.append(p)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="guides")
    ap.add_argument("--aliases", default="aliases.json")
    ap.add_argument("--output", default="public/epg.xml")
    ap.add_argument("--channels", default="channels.xml",
                    help="channels.xml - the order of sources per channel there = preference order")
    ap.add_argument("--only-aliased", action="store_true",
                    help="only output channels that appear in aliases.json")
    ap.add_argument("--prepare", metavar="OUT",
                    help="only write a copy of --channels with one id per source (for the grabber) and exit")
    ap.add_argument("--compare-hours", type=float, default=24,
                    help="sources are compared on how much of the next N hours they cover (default 24)")
    ap.add_argument("--keep-feed-order", action="store_true",
                    help="don't move West/Pacific/Mountain/Central feeds behind the other sources")
    ap.add_argument("--past-hours", type=float, default=-1,
                    help="drop programmes that ended more than this many hours ago (-1 = keep all)")
    ap.add_argument("--min-channels", type=int, default=0,
                    help="fail (exit 1) if fewer channels than this have data, so a broken run "
                         "never replaces a good guide")
    ap.add_argument("--logos", default=os.path.join("grabber", "temp", "data", "logos.json"),
                    help="iptv-org logos.json, used for channels that got no <icon> from their source")
    ap.add_argument("--min-percent", type=float, default=60,
                    help="...but never ask for more than this %% of the channels in channels.xml, "
                         "so a short hand-picked list doesn't trip the check (default 60)")
    args = ap.parse_args()

    if args.prepare:
        prepare(args.channels, args.prepare)
        return

    now = datetime.now(timezone.utc)
    files = sorted(glob.glob(os.path.join(args.input, "*.xml")))
    if not files:
        sys.exit(f"No guides found in {args.input}/")

    sources = [load_guide(f) for f in files]
    sources.sort(key=lambda s: PRIORITY.index(s[0]) if s[0] in PRIORITY else 99)

    aliases = {}
    if os.path.exists(args.aliases):
        with open(args.aliases, encoding="utf-8") as fh:
            aliases = {k: v for k, v in json.load(fh).items() if not k.startswith("_")}

    chan_rows = read_channels(args.channels)
    pref, chosen_logo, src_info = {}, {}, {}
    for cid, site, name, n in chan_rows:
        pref.setdefault(cid, []).append(site)
        src_info[(cid, n)] = (site, name)
    if os.path.exists(args.channels):
        for el in ET.parse(args.channels).getroot().iter("channel"):
            if el.get("logo"):
                chosen_logo.setdefault(el.get("xmltv_id", ""), el.get("logo"))

    # candidates per real channel id: (rank, site, label, programmes)
    cands, all_ids = {}, []
    for site, chans, progs in sources:
        for key in list(chans) + list(progs):
            real = split_id(key)[0]
            if real not in all_ids:
                all_ids.append(real)
        for key, p in progs.items():
            real, n = split_id(key)
            if n is not None:
                s_site, name = src_info.get((real, n), (site, ""))
                rank = n
            else:  # guide grabbed from a plain channels.xml: rank by site order
                order = pref.get(real, [])
                name = ""
                rank = order.index(site) if site in order else 50 + (PRIORITY.index(site) if site in PRIORITY else 49)
            if not args.keep_feed_order and OTHER_FEED.search(name):
                rank += 1000   # e.g. "HBO (West)" - only used when there is no East/main feed
            label = site + (f"#{n + 1}" if n is not None else "")
            cands.setdefault(real, []).append((rank, site, label, p, name))
    if args.only_aliased:
        all_ids = [c for c in all_ids if c in aliases]

    logo_db = load_logo_db(args.logos)
    src_ids = {}
    if logo_db and os.path.exists(args.channels):
        sites_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(args.logos))), "sites")
        src_ids = source_ids(args.channels, sites_dir)

    chosen, report = {}, []
    for cid in all_ids:
        cl = sorted(cands.get(cid, []), key=lambda c: c[0])
        scored = [(c, coverage_hours(c[3], now, horizon_h=args.compare_hours)) for c in cl]
        scored = [(c, h) for c, h in scored if h > 0]
        if not scored:
            report.append(f"{cid:40s} {'-- NO DATA --':12s}")
            continue
        top = max(h for _, h in scored)
        # the preferred source wins unless another one covers >1h more of the next hours
        best, hours = next((c, h) for c, h in scored if h >= top - 1)
        main_feeds = [c for c, _ in scored if c[0] < 1000]
        # gaps are filled from the other sources (never from a West feed when an East one exists)
        others = [(c[2], c[3]) for c, _ in scored
                  if c is not best and (c[0] < 1000 or not main_feeds)]
        progs, added = fill_gaps(dedupe(best[3]), others)
        # pictures from any other source of this channel (also West feeds: same shows)
        progs, borrowed = borrow_images(progs, [(c[2], c[3]) for c, _ in scored if c is not best])
        n_img = sum(1 for p in progs if "<icon " in p[2])
        total = coverage_hours(progs, now)
        chosen[cid] = (best[2], total, progs)
        extra = ("  +" + ", ".join(f"{n} from {s}" for s, n in added.items())) if added else ""
        extra += f"  img {n_img}/{len(progs)}" + (f" ({borrowed} borrowed)" if borrowed else "")
        report.append(f"{cid:40s} {best[2]:16s} {total:6.1f}h{extra}")
    # The safety minimum scales with the size of your channel list:
    # min(MIN_CHANNELS, min-percent of the channels you picked)
    wanted = sorted(c for c in set(pref) if c) if pref else all_ids
    need = args.min_channels
    if need and wanted:
        need = min(need, math.ceil(len(wanted) * args.min_percent / 100))
    missing = [c for c in wanted if c not in chosen]
    if len(chosen) < need:
        print("\n".join(report))
        print(f"\n{len(missing)} of {len(wanted)} channels in channels.xml got NO data:")
        print("  " + ", ".join(missing[:200]))
        sites = {}
        for site, chans, progs in sources:
            sites[site] = sum(1 for c in progs if progs[c])
        print("Channels with programmes per site: " + ", ".join(f"{k}={v}" for k, v in sites.items()))
        sys.exit(f"Only {len(chosen)} channels have data (need {need} = min({args.min_channels}, "
                 f"{args.min_percent:g}% of {len(wanted)})) - NOT publishing.")
    if missing:
        print(f"Note: {len(missing)} of {len(wanted)} picked channels got no data: " + ", ".join(missing[:50]))

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    n_prog = n_icons = 0
    with open(args.output, "w", encoding="utf-8") as out:
        out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        out.write(f'<tv generator-info-name="my-pt-epg" date="{now.strftime("%Y%m%d%H%M%S +0000")}">\n')

        # ---- channels
        for cid in all_ids:
            if cid not in chosen:
                continue
            names, icon = [], None
            for _, chans, _ in sources:
                c = chans.get(cid)
                if c:
                    names += [n for n in c["names"] if n not in names]
                    icon = icon or c["icon"]
            alias = aliases.get(cid, {})
            names += [n for n in alias.get("names", []) if n not in names]
            # logo: the one picked in channels.xml > the source's own > iptv-org database
            icon = chosen_logo.get(cid) or icon or db_logo(logo_db, [cid] + alias.get("ids", []) + src_ids.get(cid, []))
            n_icons += bool(icon)
            for out_id in [cid] + [a for a in alias.get("ids", []) if a != cid]:
                out.write(f"  <channel id={quoteattr(out_id)}>\n")
                for n in names:
                    out.write(f'    <display-name lang="pt">{escape(n)}</display-name>\n')
                if icon:
                    out.write(f"    <icon src={quoteattr(icon)} />\n")
                out.write("  </channel>\n")

        # ---- programmes
        for cid in all_ids:
            if cid not in chosen:
                continue
            progs = dedupe(chosen[cid][2])
            if args.past_hours >= 0:
                cutoff = now - timedelta(hours=args.past_hours)
                kept = []
                for p in progs:
                    try:
                        if parse_time(p[1]) < cutoff:
                            continue
                    except Exception:
                        pass
                    kept.append(p)
                progs = kept
            out_ids = [cid] + [a for a in aliases.get(cid, {}).get("ids", []) if a != cid]
            old_attr = f"channel={quoteattr(cid)}"
            for _, _, xml in progs:
                for out_id in out_ids:
                    out.write("  " + xml.replace(old_attr, f"channel={quoteattr(out_id)}", 1) + "\n")
                    n_prog += 1
        out.write("</tv>\n")

    with open(args.output, "rb") as src, gzip.open(args.output + ".gz", "wb", compresslevel=9) as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)

    rep_path = os.path.join(os.path.dirname(args.output) or ".", "report.txt")
    with open(rep_path, "w", encoding="utf-8") as fh:
        fh.write(f"Generated {now.isoformat()}\n\n" + "\n".join(report) + "\n")

    print(f"{len(chosen)}/{len(all_ids)} channels with data, {n_prog} programmes written -> {args.output}(.gz)")
    print(f"{n_icons}/{len(chosen)} channels have a logo" + ("" if logo_db else f"  (no logo database at {args.logos})"))


if __name__ == "__main__":
    main()
