"""FCP7 XML (xmeml v4) export so editors can re-open a plan in Premiere Pro.

The XML references the ORIGINAL clips (library_root / rel_path), not the light clones.

Timeline convention (source: Apple "Final Cut Pro XML Interchange Format" reference,
clipitem / transitionitem; this is also what Premiere writes on export):
  * Clipitems on a track are butted: clip k ends on the frame clip k+1 starts.
  * A transitionitem sits between the two clipitems, centred on that cut
    (alignment "center"): start = cut - D/2, end = cut + D/2 frames. The editing
    application draws the transition handles from the media beyond each clipitem's
    in/out, so clipitem start/end are NOT stretched (the -1 "unknown" placeholder
    for start/end next to a transition is not used).
  * The render overlaps neighbours by D seconds (item k starts at sum_{j<k}(len_j - D)),
    so the cut is the midpoint of the overlap. To keep the same pictures, interior
    sides of clipitems are trimmed by D/2 (in += D/2, out -= D/2): the dissolve then
    reveals exactly the D/2 handles the render blends. First clip's in and last clip's
    out are unchanged. The last clipitem's end == round(total_s * fps).
The import into Premiere itself is a manual check (no Premiere available in CI).
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path, PureWindowsPath
from urllib.parse import quote

from .music import MusicPlan
from .planner import Plan
from .spec import DISSOLVE_S, MUSIC_XFADE_S, OUT_HEIGHT, OUT_WIDTH, TRIM_TAIL_S

_AUDIO_RATE = 48000


def _q(seg: str) -> str:
    return quote(seg, safe="-._~")


def pathurl_for(path: Path) -> str:
    """UNC -> file://host/share/..., drive -> file://localhost/D:/... (UTF-8 %-encoded)."""
    s = str(path)
    pw = PureWindowsPath(s)
    if s.startswith("\\\\") or s.startswith("//"):
        host, _, share = pw.parts[0].strip("\\/").partition("\\")
        segs = ([share] if share else []) + list(pw.parts[1:])
        return f"file://{host}/" + "/".join(_q(p) for p in segs)
    if pw.drive:
        return f"file://localhost/{pw.drive}/" + "/".join(_q(p) for p in pw.parts[1:])
    return "file://localhost/" + "/".join(_q(p) for p in pw.parts)


def _rate_el(parent: ET.Element, fps: Fraction) -> None:
    r = ET.SubElement(parent, "rate")
    ET.SubElement(r, "timebase").text = str(round(float(fps)))
    ET.SubElement(r, "ntsc").text = "TRUE" if fps.denominator == 1001 else "FALSE"


def _t(parent: ET.Element, tag: str, text) -> ET.Element:
    e = ET.SubElement(parent, tag)
    e.text = str(text)
    return e


def _frames(seconds: float, fps: Fraction) -> int:
    return round(seconds * fps)


def _transition(cut: int, dur_s: float, fps: Fraction, audio: bool) -> ET.Element:
    total = _frames(dur_s, fps)  # whole transition length; odd remainder goes after the cut
    ti = ET.Element("transitionitem")
    _t(ti, "start", cut - total // 2)
    _t(ti, "end", cut - total // 2 + total)
    _t(ti, "alignment", "center")
    _rate_el(ti, fps)
    eff = ET.SubElement(ti, "effect")
    if audio:
        _t(eff, "name", "Cross Fade (+3dB)")
        _t(eff, "effectid", "KGAudioTransCrossFade3dB")
        _t(eff, "effectcategory", "Crossfades")
    else:
        _t(eff, "name", "Cross Dissolve")
        _t(eff, "effectid", "Cross Dissolve")
        _t(eff, "effectcategory", "Dissolve")
    _t(eff, "effecttype", "transition")
    _t(eff, "mediatype", "audio" if audio else "video")
    return ti


def _layout(lengths: list[float], overlap: float, end_s: float, fps: Fraction):
    """Per item (start_f, end_f, lead_s, tail_s): butted cuts at overlap midpoints.

    The last item ends at end_s (programme end, or its natural end if shorter).
    Raises ValueError if any item would have start >= end (callers drop such items first).
    """
    starts, acc = [], 0.0
    for ln in lengths:
        starts.append(acc)
        acc += ln - overlap
    n = len(lengths)
    out = []
    for k in range(n):
        first, last = k == 0, k == n - 1
        s = 0 if first else _frames(starts[k] + overlap / 2, fps)
        e = _frames(end_s, fps) if last else _frames(starts[k + 1] + overlap / 2, fps)
        if s >= e:
            raise ValueError(f"zero/negative-length clipitem {k}: start={s} end={e}")
        out.append((s, e, 0.0 if first else overlap / 2, 0.0 if last else overlap / 2))
    return out


def _fill_track(track: ET.Element, clips: list[ET.Element], cuts: list[int],
                dur_s: float, fps: Fraction, audio: bool) -> None:
    for k, ci in enumerate(clips):
        if k:
            track.append(_transition(cuts[k], dur_s, fps, audio))
        track.append(ci)


def _video_track(parent: ET.Element, plan: Plan, library_root: Path) -> None:
    fps = plan.fps
    track = ET.SubElement(parent, "track")
    lay = _layout([it.src_out - it.src_in for it in plan.items], DISSOLVE_S, plan.total_s, fps)
    seen: dict[str, str] = {}
    clips: list[ET.Element] = []
    for k, (it, (s, e, lead, tail)) in enumerate(zip(plan.items, lay)):
        sf = it.src_fps
        rel = Path(it.rel_path.replace("\\", "/"))
        full = round(it.src_out * sf) + round(TRIM_TAIL_S * sf)
        ci = ET.Element("clipitem", id=f"clipitem-v{k + 1}")
        _t(ci, "name", rel.name)
        _t(ci, "enabled", "TRUE")
        _t(ci, "duration", full)
        _rate_el(ci, sf)
        _t(ci, "start", s)
        _t(ci, "end", e)
        in_f = round((it.src_in + lead) * sf)
        # same rate: source length must equal timeline length (else FCP7 reads a speed change)
        out_f = in_f + (e - s) if sf == fps else round((it.src_out - tail) * sf)
        _t(ci, "in", in_f)
        _t(ci, "out", out_f)
        fid = seen.get(it.rel_path)
        if fid:
            ET.SubElement(ci, "file", id=fid)
        else:
            fid = seen[it.rel_path] = f"file-{len(seen) + 1}"
            f = ET.SubElement(ci, "file", id=fid)
            _t(f, "name", rel.name)
            _t(f, "pathurl", pathurl_for(library_root / rel))
            _rate_el(f, sf)
            _t(f, "duration", full)
            sc = ET.SubElement(ET.SubElement(ET.SubElement(f, "media"), "video"),
                               "samplecharacteristics")
            _t(sc, "width", OUT_WIDTH)
            _t(sc, "height", OUT_HEIGHT)
        clips.append(ci)
    _fill_track(track, clips, [x[0] for x in lay], DISSOLVE_S, fps, audio=False)


def _audio_track(parent: ET.Element, plan: Plan, music: MusicPlan) -> None:
    fps = plan.fps
    track = ET.SubElement(parent, "track")
    keep, acc = [], 0.0  # drop tracks that would start after the programme ends
    for t in music.tracks:
        if keep and acc + MUSIC_XFADE_S / 2 >= plan.total_s:
            break
        keep.append(t)
        acc += t.duration - MUSIC_XFADE_S
    natural_end = sum(t.duration - MUSIC_XFADE_S for t in keep[:-1]) + keep[-1].duration
    lay = _layout([t.duration for t in keep], MUSIC_XFADE_S,
                  min(plan.total_s, natural_end), fps)  # shortfall: music ends early
    clips: list[ET.Element] = []
    for k, (t, (s, e, lead, tail)) in enumerate(zip(keep, lay)):
        full = _frames(t.duration, fps)
        in_f = _frames(lead, fps)
        ci = ET.Element("clipitem", id=f"clipitem-a{k + 1}")
        _t(ci, "name", t.path.name)
        _t(ci, "enabled", "TRUE")
        _t(ci, "duration", full)
        _rate_el(ci, fps)
        _t(ci, "start", s)
        _t(ci, "end", e)
        _t(ci, "in", in_f)
        # file rate == sequence rate: no speed change; never past the media end
        _t(ci, "out", min(full, in_f + (e - s)))
        f = ET.SubElement(ci, "file", id=f"file-a{k + 1}")
        _t(f, "name", t.path.name)
        _t(f, "pathurl", pathurl_for(t.path))
        _rate_el(f, fps)
        _t(f, "duration", full)
        sc = ET.SubElement(ET.SubElement(ET.SubElement(f, "media"), "audio"),
                           "samplecharacteristics")
        _t(sc, "depth", 16)
        _t(sc, "samplerate", _AUDIO_RATE)
        st = ET.SubElement(ci, "sourcetrack")
        _t(st, "mediatype", "audio")
        _t(st, "trackindex", 1)
        clips.append(ci)
    _fill_track(track, clips, [x[0] for x in lay], MUSIC_XFADE_S, fps, audio=True)


def export_xmeml(plan: Plan, music: MusicPlan, library_root: Path, out: Path) -> None:
    fps = plan.fps
    root = ET.Element("xmeml", version="4")
    seq = ET.SubElement(root, "sequence", id="sequence-1")
    _t(seq, "name", plan.request.name)
    lut = plan.request.lut
    _t(seq, "description", f"LUT: {PureWindowsPath(lut).name}" if lut else "LUT: none")
    _t(seq, "duration", _frames(plan.total_s, fps))
    _rate_el(seq, fps)
    media = ET.SubElement(seq, "media")
    video = ET.SubElement(media, "video")
    fmt = ET.SubElement(ET.SubElement(video, "format"), "samplecharacteristics")
    _rate_el(fmt, fps)
    _t(fmt, "width", OUT_WIDTH)
    _t(fmt, "height", OUT_HEIGHT)
    _t(fmt, "pixelaspectratio", "square")
    if plan.items:
        _video_track(video, plan, library_root)
    audio = ET.SubElement(media, "audio")
    sc = ET.SubElement(ET.SubElement(audio, "format"), "samplecharacteristics")
    _t(sc, "depth", 16)
    _t(sc, "samplerate", _AUDIO_RATE)
    if music.tracks:
        _audio_track(audio, plan, music)
    ET.indent(root)
    body = ET.tostring(root, encoding="unicode")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + body + "\n",
                   encoding="utf-8")
