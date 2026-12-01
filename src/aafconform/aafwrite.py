"""Apply a Plan to a copy of the cut AAF, opened read-write.

Everything Media Composer wrote is kept as it was, except the top-level
sequence: it gets a new MobID and name (so it can't collide with the original
cut on import), its audio tracks are rebuilt per the plan, and picture events
are corrected where the plan says so. Track (slot) ids stay as the cut had
them: Media Composer reserves ids for video tracks inside a NestedScope, and
renumbering made it crash on import.
"""

from __future__ import annotations

from fractions import Fraction

from aaf2.mobid import MobID
from aaf2.rational import AAFRational

from .aafread import (
    CLIP_WRAPPERS,
    cls,
    components,
    muted_clip,
    picture_segment,
    picture_tracks,
    selector_clip,
    selector_info,
    sound_slots,
    track_sequence,
)
from .model import Mode, OutItem, OutTrack, Plan, Status


class WriteError(Exception):
    pass


_TIMED = {"Selector", "OperationGroup", "Sequence", "SourceClip", "Filler"}
PAN = "Audio Pan"


def _selector(f, ref_sel, src_start: int, length: int, channel: int | None = None):
    """A copy of the reference Selector, retimed to this event, playing `channel`.

    Picture Selectors hold SpatialAdapter -> Sequence -> SourceClip chains, and
    a muted event is a Selector playing filler around the group Selector, so
    every timed object inside is retimed, not only the direct clips.
    """
    sel = ref_sel.copy(root=f)
    if channel is not None:
        _select(sel, channel)
    for obj, _ in sel.walk_references():
        kind = cls(obj)
        if kind not in _TIMED:
            continue
        if kind == "Sequence" and len(obj.components) != 1:
            raise WriteError("unexpected multi-clip sequence inside a reference group clip")
        obj.length = length
        if kind == "SourceClip":
            obj.start = src_start
    return sel


SELECTED = "_AAF_SELECTED"


def _copy_without(obj, name: str, root=None):
    """`obj.copy()` leaving out property `name`, to be set afresh.

    A slot or a track-level effect holds the whole track; copying it only to
    replace that is most of the time a conform takes.
    """
    entries = obj.property_entries
    saved = list(entries.items())
    entries.clear()
    entries.update((pid, prop) for pid, prop in saved if prop.name != name)
    try:
        return obj.copy(root=root or obj.root)
    finally:
        entries.clear()
        entries.update(saved)


def _select(sel, channel: int) -> None:
    """Make a group Selector play another of its channels (camera angle).

    Avid keeps the group's channels in one order: `_AAF_SELECTED` is the
    index of the played one, `Selected` is that channel and `Alternates` the
    rest in order.
    """
    live = muted_clip(sel)
    live = sel if live is None else live
    choices = [live["Selected"].value, *list(live["Alternates"].value or [])]
    slots = [getattr(selector_clip(c), "slot_id", None) for c in choices]
    if slots[0] == channel:
        return
    tag = (
        next((t for t in live["ComponentAttributeList"].value if t.name == SELECTED), None)
        if "ComponentAttributeList" in live.keys()
        else None
    )
    if tag is None or channel not in slots:
        raise WriteError(f"can't switch the group clip to channel {channel}")
    order = choices[1:]
    order.insert(int(tag.value), choices[0])
    k = [getattr(selector_clip(c), "slot_id", None) for c in order].index(channel)
    picked = order[k].copy()
    others = [c.copy() for n, c in enumerate(order) if n != k]
    live["Selected"].value = picked
    live["Alternates"].value = others
    tag.encode_value(k, tag.value_typedef.auid)


def _ensure_mob(f, ref_f, mob_id, seen: set) -> None:
    """Copy a mob and everything it references from the reference, if missing."""
    key = str(mob_id)
    if mob_id.int == 0 or key in seen or f.content.mobs.get(mob_id) is not None:
        return
    seen.add(key)
    src = ref_f.content.mobs.get(mob_id)
    if src is None:
        raise WriteError(f"mob {key} is in neither the cut nor the reference")
    f.content.mobs.append(src.copy(root=f))
    for obj, _ in src.walk_references():
        if cls(obj) == "SourceClip" and obj.mob_id is not None:
            _ensure_mob(f, ref_f, obj.mob_id, seen)


def _ensure_groups(f, ref_f, groups: set[str]) -> None:
    """Make sure each group composition and its multigroup mob are in `f`."""
    seen: set = set()
    by_id = {str(m.mob_id): m for m in ref_f.content.mobs}
    for g in sorted(groups):
        if g not in by_id:
            raise WriteError(f"group {g} not found in the reference")
        _ensure_mob(f, ref_f, by_id[g].mob_id, seen)
        # The bin's multigroup clip that wraps this group composition.
        for m in ref_f.content.mobs:
            if cls(m) != "CompositionMob":
                continue
            for slot in m.slots:
                seg = slot.segment
                if cls(seg) == "Selector" and (selector_info(seg) or (None,))[0] == g:
                    _ensure_mob(f, ref_f, m.mob_id, seen)
                    break


def _rewrap(comp, new, length: int):
    """A copy of cut component `comp` with its clip or Selector swapped for `new`.

    The effects around it (Audio Gain, Resize ...) stay, retimed to `length`.
    The clip's own framing (SpatialAdapter) goes with the clip.
    """
    top = comp.copy()
    chain = []  # wrappers from the top down
    holder = None
    node = top
    while True:
        kind = cls(node)
        if kind == "OperationGroup" and node.operation is not None:
            if node.operation.name in CLIP_WRAPPERS:
                break
        if kind == "OperationGroup" and len(node.segments) == 1:
            chain.append(node)
            holder, node = node["InputSegments"], node.segments[0]
        elif kind == "Sequence" and len(node.components) == 1:
            chain.append(node)
            holder, node = node["Components"], node.components[0]
        else:
            break
    if holder is None:
        return new
    holder.pop(0)
    holder.insert(0, new)
    for w in chain:
        w.length = length
    return top


def _whole(item: OutItem, starts: dict, comps: list) -> bool:
    """Whether `item` is exactly its cut component (not a split piece)."""
    c = comps[item.cut_index]
    return starts[item.cut_index] == item.record_start and c.length == item.length


def _events(f, src_seq, track: OutTrack, ref_selectors, effects: bool):
    """A new Sequence with one component per planned item.

    `src_seq` is the cut track the items' cut_index refers to (the paired
    track, or the pin for a built track). With `effects`, events made from the
    layout keep the cut event's effects around them.
    """
    comps = list(src_seq.components)
    starts = {i: start for i, _, start in components(src_seq)}
    seq = _copy_without(src_seq, "Components")
    seq["Components"].value = []
    kind = src_seq.media_kind.lower()
    for item in track.items:
        from_layout = item.ref_key is not None and item.status in (
            Status.BUILT,
            Status.CORRECTED,
            Status.KEPT,
        )
        if from_layout and not (item.status is Status.KEPT and _whole(item, starts, comps)):
            sel = ref_selectors[item.ref_key]
            new = _selector(f, sel, item.src_start, item.length, item.channel)
            if effects and item.cut_index is not None:
                new = _rewrap(comps[item.cut_index], new, item.length)
        elif item.cut_index is not None:
            new = comps[item.cut_index].copy()
        else:
            new = f.create.Filler(kind, item.length)
        seq.components.append(new)
    seq.length = track.length
    return seq


# --- pan ------------------------------------------------------------------------
#
# Media Composer exports clip pan as one "Audio Pan" effect over the whole
# track, each parameter a curve with a pair of keyframes per clip (its first
# and last frame), times as a fraction of the track's length. So pan belongs to
# the events: it is rebuilt from wherever each event comes from.


def _pan_of(slot):
    """The slot's track-level Audio Pan OperationGroup, or None."""
    seg = slot.segment
    while cls(seg) == "OperationGroup":
        if seg.operation is not None and seg.operation.name == PAN:
            return seg
        inputs = list(seg.segments)
        if len(inputs) != 1:
            return None
        seg = inputs[0]
    return None


def _curves(pan) -> dict:
    """Parameter definition id -> [(frame, point)] for each keyframed parameter."""
    out = {}
    length = pan.length
    for p in pan.parameters:
        if cls(p) != "VaryingValue":
            continue
        pts = [(Fraction(pt["Time"].value) * length, pt) for pt in p["PointList"].value]
        out[str(p["Definition"].value)] = sorted(pts, key=lambda x: x[0])
    return out


def _value_at(pts, frame):
    """(raw value, the point it is taken from or interpolated after)."""
    if frame <= pts[0][0]:
        return pts[0][1]["Value"].value, pts[0][1]
    for (t0, p0), (t1, p1) in zip(pts, pts[1:], strict=False):
        if t0 <= frame <= t1:
            v0, v1 = p0["Value"].value, p1["Value"].value
            if frame == t0 or v0 == v1:
                return v0, p0
            if frame == t1:
                return v1, p1
            v = Fraction(v0) + (Fraction(v1) - Fraction(v0)) * (frame - t0) / (t1 - t0)
            return AAFRational(v.limit_denominator(2**31 - 1)), p0  # stored as int32s
    return pts[-1][1]["Value"].value, pts[-1][1]


def _slice(pts, start: int, length: int) -> list:
    """The curve over [start, start + length - 1]: [(offset, raw value, point)].

    Keyframes inside are kept; the ends get one interpolated if there is none.
    """
    last = start + length - 1
    out = [(t - start, pt["Value"].value, pt) for t, pt in pts if start <= t <= last]
    if not out or out[0][0] != 0:
        out.insert(0, (0, *_value_at(pts, start)))
    if length > 1 and out[-1][0] != length - 1:
        out.append((length - 1, *_value_at(pts, last)))
    return out


def _pan_sources(t: OutTrack, ref_pan, cut_pan) -> list:
    """Per item: (curves, start frame on the source) for its pan, or None.

    Events from the layout take the layout's pan there; events kept from the
    cut (ADR and so on) keep their own. Where the layout track has no pan
    (Avid's default) but the track still needs one for kept events, events from
    the layout keep the cut's pan rather than get an invented value.
    """
    ref_curves = _curves(ref_pan) if ref_pan is not None else None
    cut_curves = _curves(cut_pan) if cut_pan is not None and t.mode is Mode.REPAIR else None
    out = []
    unset = []  # events from the layout, which has no pan
    for n, item in enumerate(t.items):
        if item.status in (Status.FILLER, Status.TRANSITION):
            out.append(None)
        elif item.ref_key is not None and item.ref_record is not None:
            out.append((ref_curves, item.ref_record) if ref_curves else None)
            if not ref_curves:
                unset.append(n)
        elif item.cut_index is not None and cut_curves:
            out.append((cut_curves, item.record_start))
        else:
            out.append(None)
    if cut_curves and any(s is not None for s in out):
        for n in unset:
            out[n] = (cut_curves, t.items[n].record_start)
    return out


def _key_spans(t: OutTrack) -> list[int]:
    """How many frames of each item its pan keys cover.

    Under a dissolve two clips overlap, but a track has one pan curve: each
    clip's keys stop where the next clip begins, so keyframes stay in order.
    """
    spans = []
    for n, item in enumerate(t.items):
        end = item.record_start + item.length
        nxt = next((i for i in t.items[n + 1 :] if i.status is not Status.TRANSITION), None)
        if nxt is not None:
            end = min(end, nxt.record_start)
        spans.append(max(1, end - item.record_start))
    return spans


def _pan(f, template, seq, t: OutTrack, sources):
    """A copy of `template` (an Audio Pan) over `seq`, keyed per event."""
    pan = _copy_without(template, "InputSegments", root=f)
    pan["InputSegments"].value = [seq]
    pan.length = seq.length
    total = seq.length
    spans = _key_spans(t)
    for p in pan.parameters:
        if cls(p) != "VaryingValue":
            continue
        key = str(p["Definition"].value)
        points = []
        last = -1
        for item, src, span in zip(t.items, sources, spans, strict=True):
            if src is None or key not in src[0]:
                continue
            for offset, value, like in _slice(src[0][key], src[1], span):
                frame = item.record_start + offset
                if frame <= last:
                    raise WriteError(f"pan keyframes out of order on track '{t.name}'")
                last = frame
                pt = like.copy(root=f) if like.root is not f else like.copy()
                pt["Time"].value = AAFRational(frame, total)
                pt["Value"].value = value
                points.append(pt)
        if not points:  # no event has this parameter: hold the template's value
            first = p["PointList"].value[0]
            for frame in sorted({0, total - 1}):
                pt = first.copy()
                pt["Time"].value = AAFRational(frame, total)
                points.append(pt)
        p["PointList"].value = points
    return pan


def _with_track_effects(cut_slot, segment):
    """`segment` inside the cut slot's track-level effects other than pan."""
    wrappers = []
    seg = cut_slot.segment
    while cls(seg) == "OperationGroup":
        inputs = list(seg.segments)
        if len(inputs) != 1 or inputs[0].length != seg.length:
            break
        if seg.operation is None or seg.operation.name != PAN:
            wrappers.append(seg)
        seg = inputs[0]
    for w in reversed(wrappers):
        copy = _copy_without(w, "InputSegments")
        copy["InputSegments"].value = [segment]
        segment = copy
    return segment


# --- tracks -----------------------------------------------------------------------


def _sound_slot(f, t: OutTrack, cut_sound, pin_slot, ref_sound, ref_selectors):
    if t.mode in (Mode.KEEP, Mode.EXTRA):
        if t.cut_track is not None:
            return cut_sound[t.cut_track].copy()
        slot = _copy_without(pin_slot, "Segment")  # a layout track the cut doesn't have
        seq = f.create.Sequence("sound")
        seq.components.append(f.create.Filler("sound", t.length))
        seq.length = t.length
        slot.segment = seq
        return slot
    source = cut_sound[t.cut_track] if t.mode is Mode.REPAIR else pin_slot
    src_seq, _ = track_sequence(source)
    if cls(src_seq) != "Sequence":
        raise WriteError(f"cut track for '{t.name}' is not a sequence of events")
    seq = _events(f, src_seq, t, ref_selectors, effects=t.mode is Mode.REPAIR)
    ref_pan = _pan_of(ref_sound[t.ref_track]) if t.ref_track is not None else None
    cut_pan = _pan_of(source) if t.mode is Mode.REPAIR else None
    template = ref_pan if ref_pan is not None else cut_pan
    segment = seq
    if template is not None:
        sources = _pan_sources(t, ref_pan, cut_pan)
        if any(s is not None for s in sources):
            segment = _pan(f, template, seq, t, sources)
    slot = _copy_without(source, "Segment")
    slot.segment = _with_track_effects(source, segment) if t.mode is Mode.REPAIR else segment
    return slot


def _picture(f, comp, plan: Plan, ref_selectors) -> dict:
    """slot id -> rebuilt picture slot, for slots with corrected events."""
    tracks = picture_tracks(comp)
    out = {}
    for t in plan.picture:
        if not any(i.status is Status.CORRECTED for i in t.items):
            continue
        slot, scope = tracks[t.cut_track]
        if slot.slot_id not in out:
            out[slot.slot_id] = slot.copy()
        copy = out[slot.slot_id]
        src_seq = picture_segment(slot, scope)
        if cls(src_seq) != "Sequence":
            raise WriteError(f"video track V{t.cut_track + 1} is not a sequence of events")
        seq = _events(f, src_seq, t, ref_selectors, effects=True)
        if scope is not None:
            scopes = copy.segment["Slots"]
            scopes.pop(scope)
            scopes.insert(scope, seq)
        else:
            _set_track_sequence(copy, seq)
    return out


def _set_track_sequence(slot, seq) -> None:
    """Replace the sequence under a slot's track-level effects."""
    seg = slot.segment
    if cls(seg) != "OperationGroup":
        slot.segment = seq
        return
    while True:
        inner = seg.segments[0]
        if cls(inner) != "OperationGroup":
            seg["InputSegments"].value = [seq]
            return
        seg = inner


def write(f, comp, plan: Plan, rcomp, ref_selectors, name: str) -> object:
    """Rebuild `comp` in file `f` (opened 'rw') per the plan, as a new sequence
    called `name`. `rcomp` is the reference sequence. Returns the new one."""
    groups = {
        i.group
        for t in (*plan.tracks, *plan.picture)
        for i in t.items
        if i.ref_key is not None and i.status in (Status.BUILT, Status.CORRECTED, Status.KEPT)
    }
    _ensure_groups(f, rcomp.root, groups)

    picture = _picture(f, comp, plan, ref_selectors)
    cut_sound = sound_slots(comp)
    ref_sound = sound_slots(rcomp)
    pin_slot = cut_sound[plan.pin]
    new_sound = [
        (t, _sound_slot(f, t, cut_sound, pin_slot, ref_sound, ref_selectors)) for t in plan.tracks
    ]

    for n, (t, slot) in enumerate(new_sound, start=1):
        slot["PhysicalTrackNumber"].value = n
        if t.mode is not Mode.EXTRA:
            slot.name = t.name
    ordered = []  # (cut slot id or None, slot)
    placed = False
    for s in comp.slots:
        if s.media_kind == "Sound":
            if not placed:
                ordered.extend((_source_id(t, cut_sound), slot) for t, slot in new_sound)
                placed = True
            continue
        ordered.append((s.slot_id, picture[s.slot_id] if s.slot_id in picture else s.copy()))
    if not placed:
        ordered.extend((_source_id(t, cut_sound), slot) for t, slot in new_sound)

    # Slot ids in order, as Media Composer numbers them: a NestedScope of video
    # tracks takes one id per track (V2... have ids of their own).
    id_map = {}  # cut slot id -> new slot id, for markers
    next_id = 1
    for old_id, slot in ordered:
        seg = slot.segment
        ids = max(1, len(seg["Slots"].value)) if cls(seg) == "NestedScope" else 1
        slot.slot_id = next_id
        if old_id is not None:
            for k in range(ids):  # V2... inside a NestedScope have ids too
                id_map[old_id + k] = next_id + k
        next_id += ids
    _remap_described_slots([slot for _, slot in ordered], id_map)

    new = _copy_without(comp, "Slots")
    new["Slots"].value = []
    for _, slot in ordered:
        new.slots.append(slot)
    new.mob_id = MobID.new()
    new.name = name
    f.content.mobs.pop(comp.mob_id)
    f.content.mobs.append(new)
    return new


def _source_id(t: OutTrack, cut_sound) -> int | None:
    """The cut slot an output track is (a version of), for markers on it."""
    if t.cut_track is None or t.mode is Mode.BUILD:
        return None
    return cut_sound[t.cut_track].slot_id


def _remap_described_slots(ordered, id_map) -> None:
    """Markers name the tracks they sit on by slot id: keep them pointing right."""
    for slot in ordered:
        for obj, _ in slot.walk_references():
            if "DescribedSlots" in obj.keys():
                ids = [id_map[i] for i in obj["DescribedSlots"].value if i in id_map]
                obj["DescribedSlots"].value = ids
