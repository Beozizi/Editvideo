"""FCP7 XML (xmeml v4) export so editors can re-open a plan in Premiere Pro.

The XML references the ORIGINAL clips (library_root / rel_path).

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
  * Every clipitem is timed in the SEQUENCE frame rate (its <rate>, <in>, <out> and
    <duration>), whatever the frame rate of its media; only <file> carries the media's own
    rate. out - in always equals end - start, so no clip reads as a speed change.
  * Music: one stereo clip per track, written the way Premiere does it, as a linked pair
    of clipitems on two audio tracks (left / right). Each join has its own crossfade
    length; the cuts at both ends of a track become the clip's in / out.

The import into Premiere itself is a manual check (no Premiere available in CI).
First real import (2026-12-06, 25 fps sequence, clips of 24/25/30/60 fps): pictures linked,
but the timeline came out longer than the plan and the music did not appear. That export
timed clipitems in each media's own frame rate and wrote the music as one bare audio
track without channel information; both are changed above and need a new manual import.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Callable
from fractions import Fraction
from pathlib import Path, PureWindowsPath
from urllib.parse import quote

from . import music as music_mod
from .music import MusicPlan
from .planner import Plan
from .spec import OUT_HEIGHT, OUT_WIDTH, TRIM_TAIL_S

_AUDIO_RATE = 48000
_MIN_XFADE_S = 0.05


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


def _layout(lengths: list[float], overlaps: list[float], end_s: float, fps: Fraction,
            *, video: bool = False):
    """Per item (start_f, end_f, lead_s, tail_s): butted cuts at overlap midpoints.

    overlaps[k] is the overlap between item k and item k + 1. The last item ends at end_s
    (programme end, or its natural end if shorter). Raises ValueError if any item would
    have start >= end (callers drop such items first).
    """
    starts, acc = [], 0.0
    for k, ln in enumerate(lengths):
        starts.append(acc)
        if k < len(overlaps):
            acc += ln - overlaps[k]
    def cut(k: int) -> int:
        if video:
            # Match the render's rounded xfade offset and Premiere's whole-frame
            # lead. Rounding the midpoint instead can move odd transitions a frame.
            return _frames(starts[k], fps) + _frames(overlaps[k - 1], fps) // 2
        return _frames(starts[k] + overlaps[k - 1] / 2, fps)

    n = len(lengths)
    out = []
    for k in range(n):
        first, last = k == 0, k == n - 1
        lead = 0.0 if first else overlaps[k - 1] / 2
        tail = 0.0 if last else overlaps[k] / 2
        s = 0 if first else cut(k)
        e = _frames(end_s, fps) if last else cut(k + 1)
        if s >= e:
            raise ValueError(f"zero/negative-length clipitem {k}: start={s} end={e}")
        out.append((s, e, lead, tail))
    return out


def _fill_track(track: ET.Element, clips: list[ET.Element], cuts: list[int],
                durs: list[float], fps: Fraction, audio: bool) -> None:
    """durs[k]: length of the transition into clip k (0 = a plain cut)."""
    for k, ci in enumerate(clips):
        if k and durs[k] >= _MIN_XFADE_S and _frames(durs[k], fps) >= 2:
            track.append(_transition(cuts[k], durs[k], fps, audio))
        track.append(ci)
    _t(track, "enabled", "TRUE")
    _t(track, "locked", "FALSE")


def _video_track(parent: ET.Element, plan: Plan, library_root: Path, path_of=None) -> None:
    fps = plan.fps
    track = ET.SubElement(parent, "track")
    n = len(plan.items)
    dissolve_s = plan.request.dissolve_s
    lead_f = _frames(dissolve_s, fps) // 2
    lay = _layout([it.src_out - it.src_in for it in plan.items], [dissolve_s] * (n - 1),
                  plan.total_s, fps, video=True)
    seen: dict[str, str] = {}
    clips: list[ET.Element] = []
    for k, (it, (s, e, _lead, _tail)) in enumerate(zip(plan.items, lay)):
        sf = it.src_fps
        rel = Path(it.rel_path.replace("\\", "/"))
        media_s = it.src_out + TRIM_TAIL_S  # the source file is at least this long
        ci = ET.Element("clipitem", id=f"clipitem-v{k + 1}")
        _t(ci, "name", rel.name)
        _t(ci, "enabled", "TRUE")
        _t(ci, "duration", _frames(media_s, fps))
        _rate_el(ci, fps)
        _t(ci, "start", s)
        _t(ci, "end", e)
        # Align entered clips to their first source frame and add the exact same
        # number of handle frames the importer will remove.
        in_f = int(it.src_in * fps + 0.5) + lead_f if k else _frames(it.src_in, fps)
        _t(ci, "in", in_f)
        _t(ci, "out", in_f + (e - s))
        fid = seen.get(it.rel_path)
        if fid:
            ET.SubElement(ci, "file", id=fid)
        else:
            fid = seen[it.rel_path] = f"file-{len(seen) + 1}"
            f = ET.SubElement(ci, "file", id=fid)
            _t(f, "name", rel.name)
            _t(f, "pathurl", pathurl_for(path_of(it.rel_path) if path_of else library_root / rel))
            _rate_el(f, sf)
            _t(f, "duration", _frames(media_s, sf))
            sc = ET.SubElement(ET.SubElement(ET.SubElement(f, "media"), "video"),
                               "samplecharacteristics")
            _rate_el(sc, sf)
            _t(sc, "width", OUT_WIDTH)
            _t(sc, "height", OUT_HEIGHT)
        clips.append(ci)
    _fill_track(track, clips, [x[0] for x in lay], [dissolve_s] * n, fps, audio=False)


def _music_layout(plan: Plan, music: MusicPlan):
    """Tracks that are heard, their layout and the crossfade into each."""
    tracks = music.tracks
    starts = music_mod.track_starts(tracks)
    keep = [t for t, st in zip(tracks, starts) if st < plan.total_s - 1e-6][: len(tracks)]
    if not keep:
        keep = tracks[:1]
    while len(keep) > 1:  # a last track that would only start inside its own crossfade
        x = music_mod.join_xfade(keep[-2], keep[-1])
        if music_mod.track_starts(keep)[-1] + x / 2 < plan.total_s - 1e-6:
            break
        keep = keep[:-1]
    overlaps = [music_mod.join_xfade(a, b) for a, b in zip(keep, keep[1:])]
    end = min(plan.total_s, music_mod.bed_length(keep))  # shortfall: music ends early
    lay = _layout([music_mod.effective(t) for t in keep], overlaps, end, plan.fps)
    return keep, lay, [0.0, *overlaps]


def _audio_tracks(parent: ET.Element, plan: Plan, music: MusicPlan) -> None:
    fps = plan.fps
    keep, lay, durs = _music_layout(plan, music)
    for ch in (1, 2):  # a stereo clip is a linked pair of clipitems on two tracks
        track = ET.SubElement(parent, "track", {
            "currentExplodedTrackIndex": str(ch - 1), "totalExplodedTrackCount": "2",
            "premiereTrackType": "Stereo"})
        clips: list[ET.Element] = []
        for k, (t, (s, e, lead, _tail)) in enumerate(zip(keep, lay)):
            full = _frames(t.duration, fps)
            in_f = _frames(t.cut_head + lead, fps)
            ci = ET.Element("clipitem", {"id": f"clipitem-a{k + 1}-{ch}",
                                         "premiereChannelType": "stereo"})
            _t(ci, "name", t.path.name)
            _t(ci, "enabled", "TRUE")
            _t(ci, "duration", full)
            _rate_el(ci, fps)
            _t(ci, "start", s)
            _t(ci, "end", e)
            _t(ci, "in", in_f)
            # file rate == sequence rate: no speed change; never past the media end
            _t(ci, "out", min(full, in_f + (e - s)))
            fid = f"file-a{k + 1}"
            if ch == 2:
                ET.SubElement(ci, "file", id=fid)
            else:
                f = ET.SubElement(ci, "file", id=fid)
                _t(f, "name", t.path.name)
                _t(f, "pathurl", pathurl_for(t.path))
                _rate_el(f, fps)
                _t(f, "duration", full)
                au = ET.SubElement(ET.SubElement(f, "media"), "audio")
                sc = ET.SubElement(au, "samplecharacteristics")
                _t(sc, "depth", 16)
                _t(sc, "samplerate", _AUDIO_RATE)
                _t(au, "channelcount", 2)
            st = ET.SubElement(ci, "sourcetrack")
            _t(st, "mediatype", "audio")
            _t(st, "trackindex", ch)
            for other in (1, 2):
                ln = ET.SubElement(ci, "link")
                _t(ln, "linkclipref", f"clipitem-a{k + 1}-{other}")
                _t(ln, "mediatype", "audio")
                _t(ln, "trackindex", other)
                _t(ln, "clipindex", k + 1)
                _t(ln, "groupindex", 1)
            clips.append(ci)
        _fill_track(track, clips, [x[0] for x in lay], durs, fps, audio=True)
        _t(track, "outputchannelindex", ch)


def export_xmeml(plan: Plan, music: MusicPlan, library_root: Path, out: Path,
                 path_of: Callable[[str], Path] | None = None) -> None:
    """path_of (optional): rel_path -> the original as this machine reads it; without it
    the clips are taken below library_root."""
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
        _video_track(video, plan, library_root, path_of)
    audio = ET.SubElement(media, "audio")
    _t(audio, "numOutputChannels", 2)
    sc = ET.SubElement(ET.SubElement(audio, "format"), "samplecharacteristics")
    _t(sc, "depth", 16)
    _t(sc, "samplerate", _AUDIO_RATE)
    if music.tracks:
        _audio_tracks(audio, plan, music)
    ET.indent(root)
    body = ET.tostring(root, encoding="unicode")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + body + "\n",
                   encoding="utf-8")
