"""Read Avid AAF sequences into the plain model used by the matcher."""

from __future__ import annotations

from fractions import Fraction

from .model import (
    Cut,
    CutItem,
    CutTrack,
    GroupChannelRange,
    Kind,
    Mapping,
    Material,
    Reference,
    RefSegment,
    RefTrack,
)

# Source mobs that stand for physical media rather than essence files.
_PHYSICAL_DESCRIPTORS = {"TapeDescriptor", "ImportDescriptor", "FilmDescriptor"}
_MAX_DEPTH = 40


class ReadError(Exception):
    pass


def cls(obj) -> str:
    return obj.classdef.class_name


def attributes(obj, key: str) -> dict:
    """Avid attribute list (MobAttributeList, ComponentAttributeList) as a dict."""
    if key not in obj.keys():
        return {}
    return {t.name: t.value for t in obj[key].value}


def pick_sequence(f, name: str | None = None):
    """The top-level sequence to work on: the only one, or the one named."""
    tops = list(f.content.toplevel())
    if name is not None:
        tops = [m for m in tops if m.name == name]
        if not tops:
            raise ReadError(f"no top-level sequence named '{name}'")
    if not tops:
        raise ReadError("no top-level sequence in this AAF")
    if len(tops) > 1:
        names = ", ".join(repr(m.name) for m in tops)
        raise ReadError(f"several top-level sequences ({names}); choose one by name")
    return tops[0]


# Avid wraps every picture clip in a SpatialAdapter (its framing/reformat
# settings). It is part of the clip, not an effect the editor added.
CLIP_WRAPPERS = {"SpatialAdapter"}


def sound_slots(comp) -> list:
    return [s for s in comp.slots if s.media_kind == "Sound"]


def picture_slots(comp) -> list:
    return [s for s in comp.slots if s.media_kind == "Picture"]


def picture_tracks(comp) -> list[tuple[object, int | None]]:
    """Video tracks in order, as (slot, scope index or None).

    With more than one video track, Media Composer exports them all as one
    slot holding a NestedScope: one scope per track, V1 first. An empty track
    is a ScopeReference (it shows the track below).
    """
    out = []
    for s in picture_slots(comp):
        if cls(s.segment) == "NestedScope":
            out.extend((s, n) for n in range(len(s.segment["Slots"].value)))
        else:
            out.append((s, None))
    return out


def picture_segment(slot, scope: int | None):
    """The segment of one video track (see picture_tracks)."""
    if scope is None:
        return track_sequence(slot)[0]
    return slot.segment["Slots"].value[scope]


def edit_rate(comp) -> Fraction:
    rates = {Fraction(s.edit_rate) for s in comp.slots if s.media_kind in ("Sound", "Picture")}
    if len(rates) != 1:
        raise ReadError(f"sequence '{comp.name}' has mixed edit rates {sorted(rates)}")
    return rates.pop()


def timecode_start(comp) -> tuple[int, int, bool]:
    """(start frame, fps, drop) of the sequence's timecode track."""
    for s in comp.slots:
        seg = s.segment
        if cls(seg) == "Sequence" and len(seg.components) == 1:
            seg = seg.components[0]
        if cls(seg) == "Timecode":
            return seg.start, seg.fps, bool(seg.drop)
    return 0, 25, False


def components(seq):
    """Yield (index, component, record_start) with Avid's transition overlap."""
    pos = 0
    for i, c in enumerate(seq.components):
        if cls(c) == "Transition":
            pos -= c.length
            yield i, c, pos
            continue
        yield i, c, pos
        pos += c.length


DISABLED = "_DISABLE_CLIP_FLAG"


def muted_clip(node):
    """The clip under an Avid clip mute, or None when `node` is not muted.

    Media Composer exports a muted (disabled) clip as a Selector flagged
    _DISABLE_CLIP_FLAG that plays filler, with the real clip, or the real
    group Selector, as its only alternate.
    """
    if cls(node) != "Selector" or not attributes(node, "ComponentAttributeList").get(DISABLED):
        return None
    if cls(node["Selected"].value) != "Filler":
        return None
    alternates = list(node["Alternates"].value or []) if "Alternates" in node.keys() else []
    return alternates[0] if len(alternates) == 1 else None


def keyframed(comp) -> bool:
    """Whether an effect wrapped around the clip has keyframes (VaryingValue)."""
    while True:
        kind = cls(comp)
        if muted_clip(comp) is not None:
            comp = muted_clip(comp)
        elif kind == "OperationGroup":
            op = comp.operation
            if op is None or op.name not in CLIP_WRAPPERS:
                if any(cls(p) == "VaryingValue" for p in comp.parameters):
                    return True
            inputs = list(comp.segments)
            if len(inputs) != 1:
                return False
            comp = inputs[0]
        elif kind == "Sequence" and len(comp.components) == 1:
            comp = comp.components[0]
        else:
            return False


def unwrap(comp):
    """Strip effect wrappers. Returns (inner, effect names, timing_change, muted).

    Avid's clip mute (see muted_clip) is a wrapper too. Media Composer puts it
    outside the clip's effects (mute, then Audio Gain, then the clip).
    """
    effects = []
    timing = False
    muted = False
    while True:
        kind = cls(comp)
        if muted_clip(comp) is not None:
            muted = True
            comp = muted_clip(comp)
        elif kind == "OperationGroup":
            op = comp.operation
            name = op.name if op is not None else "unknown effect"
            if name not in CLIP_WRAPPERS:
                effects.append(name)
            if op is not None and "IsTimeWarp" in op.keys() and op["IsTimeWarp"].value:
                timing = True
            inputs = list(comp.segments)
            if len(inputs) != 1:
                return comp, tuple(effects), True, muted
            if inputs[0].length != comp.length:
                timing = True
            comp = inputs[0]
        elif kind == "Sequence" and len(comp.components) == 1:
            comp = comp.components[0]
        else:
            return comp, tuple(effects), timing, muted


def track_sequence(slot):
    """A slot's segment under any track-level effects. Returns (segment, effects).

    Avid wraps a whole track in an effect (for example Audio Pan) when it is
    applied to the track rather than a clip. Only wrappers that keep timing are
    looked through.
    """
    seg = slot.segment
    effects = []
    while cls(seg) == "OperationGroup":
        op = seg.operation
        inputs = list(seg.segments)
        if len(inputs) != 1 or inputs[0].length != seg.length:
            break
        if op is not None and "IsTimeWarp" in op.keys() and op["IsTimeWarp"].value:
            break
        effects.append(op.name if op is not None else "unknown effect")
        seg = inputs[0]
    return seg, tuple(effects)


def _clip_target(clip):
    """The mob a SourceClip points at, or None at the end of a chain."""
    mob_id = clip.mob_id
    if mob_id is None or mob_id.int == 0:
        return None
    return clip.root.content.mobs.get(mob_id, None)


def selector_clip(node):
    """The SourceClip inside a Selector choice, looking through SpatialAdapter."""
    for _ in range(_MAX_DEPTH):
        kind = cls(node)
        if kind == "SourceClip":
            return node
        if kind == "OperationGroup" and len(node.segments) == 1:
            node = node.segments[0]
        elif kind == "Sequence" and len(node.components) == 1:
            node = node.components[0]
        else:
            return None
    return None


def selector_info(sel):
    """(group, src_start, mapping) for a Selector into a group, else None.

    A muted group event (see muted_clip) has the same mapping, marked muted.
    """
    muted = muted_clip(sel)
    if muted is not None:
        if cls(muted) != "Selector":
            return None
        info = selector_info(muted)
        if info is None or info[2].muted:
            return None
        group, src, mapping = info
        return group, src, Mapping(mapping.selected, mapping.alternates, True)
    selected = sel["Selected"].value
    alternates = list(sel["Alternates"].value or []) if "Alternates" in sel.keys() else []
    clips = [selector_clip(c) for c in (selected, *alternates)]
    if any(c is None for c in clips):
        return None
    selected, alternates = clips[0], clips[1:]
    targets = {str(c.mob_id) for c in clips}
    starts = {c.start for c in clips}
    if len(targets) != 1 or len(starts) != 1:
        return None
    mob = _clip_target(selected)
    if mob is None or cls(mob) != "CompositionMob":
        return None
    mapping = Mapping(selected.slot_id, tuple(c.slot_id for c in alternates))
    return str(selected.mob_id), selected.start, mapping


def segment_at(seg, pos):
    """Descend a segment to the SourceClip playing at `pos`: (clip, offset)."""
    for _ in range(_MAX_DEPTH):
        kind = cls(seg)
        if kind == "Sequence":
            hit = None
            for _, c, start in components(seg):
                if cls(c) != "Transition" and start <= pos < start + c.length:
                    hit = (c, pos - start)
            if hit is None:
                return None, 0
            seg, pos = hit
        elif kind == "Selector":
            muted = muted_clip(seg)
            seg = seg["Selected"].value if muted is None else muted
        elif kind == "OperationGroup":
            inputs = list(seg.segments)
            if not inputs or inputs[0].length != seg.length:
                return None, 0
            seg = inputs[0]
        elif kind == "NestedScope":
            seg = list(seg["Slots"].value)[-1]
        elif kind == "SourceClip":
            return seg, pos
        else:
            return None, 0
    return None, 0


def resolve_material(clip, offset: int = 0, rate: Fraction | None = None) -> Material | None:
    """Follow a SourceClip down to the essence file mob it plays."""
    for _ in range(_MAX_DEPTH):
        mob = _clip_target(clip)
        if mob is None:
            return None
        try:
            slot = mob.slot_at(clip.slot_id)
        except IndexError:
            return None
        # StartTime is in the edit units of the slot containing the clip.
        pos = clip.start + offset
        slot_rate = Fraction(slot.edit_rate)
        if rate is not None and rate != slot_rate:
            pos = int(Fraction(pos) * slot_rate / rate)
        if cls(mob) == "SourceMob":
            desc = mob.descriptor
            if desc is not None and cls(desc) not in _PHYSICAL_DESCRIPTORS:
                return Material(str(mob.mob_id), slot.slot_id, pos)
        clip, offset = segment_at(slot.segment, pos)
        if clip is None:
            return None
        rate = slot_rate
    return None


def _group_label(group: str, names: dict[str, str]) -> str:
    name = names.get(group)
    return f"group clip '{name}'" if name else f"group clip {group[-8:]}"


def _item(index, comp, start, rate, names) -> CutItem:
    kind = cls(comp)
    if kind == "Transition":
        return CutItem(
            index, Kind.TRANSITION, start, comp.length, label="dissolve", cutpoint=comp.cutpoint
        )
    if kind in ("Filler", "ScopeReference"):  # nothing, or the video track below
        return CutItem(index, Kind.FILLER, start, comp.length)
    inner, effects, timing, muted = unwrap(comp)
    common = dict(effects=effects, timing_change=timing, keyframed=keyframed(comp), muted=muted)
    if cls(inner) == "Selector":
        info = selector_info(inner)
        if info is not None:
            group, src, mapping = info
            mat = resolve_material(selector_clip(inner["Selected"].value), 0, rate)
            return CutItem(
                index,
                Kind.GROUP,
                start,
                comp.length,
                label=_group_label(group, names),
                group=group,
                src_start=src,
                selected=mapping.selected,
                material=mat,
                **common,
            )
        inner = unwrap(inner["Selected"].value)[0]
    if cls(inner) == "SourceClip":
        mob = _clip_target(inner)
        name = mob.name if mob is not None else "end of chain"
        return CutItem(
            index,
            Kind.OTHER,
            start,
            comp.length,
            label=f"clip '{name}'",
            material=resolve_material(inner, 0, rate),
            **common,
        )
    return CutItem(index, Kind.OTHER, start, comp.length, label=cls(inner), **common)


def _items(seg, rate, names) -> tuple[CutItem, ...]:
    if cls(seg) != "Sequence":
        return (_item(0, seg, 0, rate, names),)
    return tuple(_item(i, c, start, rate, names) for i, c, start in components(seg))


def read_cut(comp) -> Cut:
    rate = edit_rate(comp)
    names = group_names(comp.root)
    sound = []
    for n, slot in enumerate(sound_slots(comp)):
        seg, effects = track_sequence(slot)
        items = _items(seg, rate, names)
        sound.append(CutTrack(n, slot.name or "", items, slot.segment.length, effects))
    picture = []
    for n, (slot, scope) in enumerate(picture_tracks(comp)):
        seg = picture_segment(slot, scope)
        effects = track_sequence(slot)[1] if scope is None else ()
        name = (slot.name or "") if scope is None else ""
        items = _items(seg, rate, names)
        picture.append(CutTrack(n, name, items, seg.length, effects, kind="picture"))
    return Cut(tuple(sound), picture=tuple(picture))


def group_names(f) -> dict[str, str]:
    """Inner group composition MobID -> the group clip's bin name.

    Multigroups (_MLT_GRP) take precedence over plain group clips that share
    the same inner composition.
    """
    names: dict[str, str] = {}
    mobs = [m for m in f.content.mobs if cls(m) == "CompositionMob"]
    mobs.sort(key=lambda m: not attributes(m, "MobAttributeList").get("_MLT_GRP"))
    for mob in mobs:
        for slot in mob.slots:
            seg = slot.segment
            if cls(seg) == "Selector":
                info = selector_info(seg)
                if info and mob.name:
                    names.setdefault(info[0], mob.name)
    return names


def _channel_ranges(f, groups, channels, rate) -> list[GroupChannelRange]:
    out = []
    for group in groups:
        mob = next((m for m in f.content.mobs if str(m.mob_id) == group), None)
        if mob is None:
            continue
        for slot in mob.slots:
            # Every sound channel, also those no layout track plays (a mix the
            # layout leaves empty); picture only where the layout's clips have it.
            sound = (slot.segment.media_kind or "").lower() == "sound"
            if not sound and slot.slot_id not in channels.get(group, ()):
                continue
            seg = slot.segment
            items = components(seg) if cls(seg) == "Sequence" else [(0, seg, 0)]
            for _, c, start in items:
                if cls(c) in ("Transition", "Filler"):
                    continue
                clip, off = segment_at(c, 0)
                if clip is None:
                    continue
                mat = resolve_material(clip, off, Fraction(slot.edit_rate))
                if mat is not None:
                    out.append(GroupChannelRange(group, slot.slot_id, start, c.length, mat))
    return out


def read_reference(f, comp) -> tuple[Reference, dict[int, object]]:
    """The layout plus a key -> Selector map for the writer to copy from."""
    rate = edit_rate(comp)
    selectors: dict[int, object] = {}
    channels: dict[str, set[int]] = {}
    sound = _ref_tracks(
        [(s.name, track_sequence(s)[0]) for s in sound_slots(comp)], selectors, channels
    )
    picture = _ref_tracks(
        [(s.name if n is None else "", picture_segment(s, n)) for s, n in picture_tracks(comp)],
        selectors,
        channels,
    )
    groups = {s.group for t in (*sound, *picture) for s in t.segments}
    ranges = _channel_ranges(f, groups, channels, rate)
    names = group_names(f)
    return Reference(sound, tuple(ranges), names, picture=picture), selectors


def _ref_tracks(tracks_in, selectors, channels) -> tuple[RefTrack, ...]:
    """`tracks_in`: (name, segment) per track."""
    tracks = []
    for n, (name, seg) in enumerate(tracks_in):
        segs = []
        items = components(seg) if cls(seg) == "Sequence" else [(0, seg, 0)]
        for _, c, start in items:
            if cls(c) in ("Transition", "Filler"):
                continue
            inner, _, timing, muted = unwrap(c)
            if timing or cls(inner) != "Selector":
                continue
            info = selector_info(inner)
            if info is None:
                continue
            group, src, mapping = info
            mapping = Mapping(mapping.selected, mapping.alternates, muted)
            key = len(selectors)
            selectors[key] = inner  # the group clip itself: the writer mutes per event
            segs.append(RefSegment(key, start, c.length, group, src, mapping))
            channels.setdefault(group, set()).update((mapping.selected, *mapping.alternates))
        tracks.append(RefTrack(n, name or "", tuple(segs)))
    return tuple(tracks)
