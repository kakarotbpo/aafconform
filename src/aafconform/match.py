"""Decide what every output track and event should be. Pure: no pyaaf2.

Rules (agreed with the editor):

- The reference (master layout) defines the output audio tracks: their order,
  names and which group channel each one plays.
- A cut track that already carries one of those tracks (matched by the channel
  its group events play) is kept as is: edits, gain, dissolves, ADR and all.
  Only events that are not provably from the correct multigroup and channel are
  corrected, and only when the same material is found in a reference group.
- Reference tracks the cut lacks are built on the pin track's edit points, so
  split edits stay split. Audio dissolves are copied; gain is not.
- What a group event plays comes from the layout where it sits: the channel
  and its pan. Where the layout's channel changes inside an event (a new
  scene), the event is split there.
- Mutes: by default an event the cut already has keeps the cut's mute; with
  Mutes.LAYOUT it is muted as in the layout (master layouts mute the isos of
  contributors who aren't in a scene), split where that changes too. Events
  built from the layout are muted as in the layout.
- Layout tracks without multigroup audio (music, SFX, effects) are the cut's
  track of the same name, as it is. When that track plays multigroup audio (a
  mix the layout leaves empty), its events are switched to the multigroup on
  the channel they play, mutes and pan their own. Cut tracks the layout
  doesn't have are kept after the layout's tracks. Empty cut tracks are
  dropped.
- Audio cut in from outside the multigroup (linked audio, a master clip) is
  swapped for the multigroup when it is provably the same material, on the
  channel it plays: the editor chose that audio, even where the layout plays
  another channel on this track.
- Picture tracks are repaired in place: multigroup events are kept whatever
  camera angle they play (that is an editorial choice), and footage used
  outside the multigroup is swapped for the multigroup when it is provably the
  same picture. Effects and the clip's mute (disabled) on the event stay.
- Group clips from a multigroup the master layout doesn't use, with material
  not found in it, are left as they are: not the conform's business.
- When the same material sits in more than one place in the reference, the
  only place in sync with the cut's multigroup events at that time wins.
- Anything that can't be conformed safely is flagged, never guessed.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace

from .model import (
    Cut,
    CutItem,
    CutTrack,
    Kind,
    Mapping,
    Mode,
    Mutes,
    OutItem,
    OutTrack,
    Plan,
    Reference,
    RefSegment,
    RefTrack,
    Status,
)


class MatchError(Exception):
    pass


@dataclass(frozen=True)
class Piece:
    """The stretch of an event that one reference segment covers."""

    seg: RefSegment  # whose mapping (and Selector) applies
    group: str
    src_start: int
    length: int
    offset: int  # from the start of the event
    channel: int  # the channel the event's material is on in its group
    note: str = ""

    @property
    def ref_record(self) -> int:
        """Where this stretch sits on the reference track."""
        return self.seg.record_start + self.src_start - self.seg.src_start


def group_name(ref: Reference, group: str) -> str:
    return ref.group_names.get(group) or f"group {group[-8:]}"


def cover(
    track: RefTrack, group: str, src_start: int, length: int, ref: Reference | None = None
) -> tuple[list[tuple[RefSegment, int, int]] | None, str]:
    """The reference segments under a stretch of a group on one track.

    Returns ([(segment, src_start, length), ...], note) splitting the stretch
    where the layout's segments change, or (None, reason) when there is no
    single safe answer.
    """
    name = group_name(ref, group) if ref else group
    same = [s for s in track.segments if s.group == group]
    if not same:
        return None, f"{name} is not on reference track '{track.name}'"
    end = src_start + length
    overlapping = sorted(
        (s for s in same if s.src_start < end and s.src_end > src_start),
        key=lambda s: (s.src_start, s.record_start),
    )
    pieces = []
    pos = src_start
    while pos < end:
        seg = next((s for s in overlapping if s.src_start <= pos < s.src_end), None)
        if seg is None:
            break
        stop = min(seg.src_end, end)
        pieces.append((seg, pos, stop - pos))
        pos = stop
    if pos >= end:
        return pieces, ""
    if len({s.mapping for s in same}) == 1:
        seg = overlapping[0] if overlapping else same[0]
        return [(seg, src_start, length)], (
            f"extends outside the reference's range of {name}; used its only mapping"
        )
    return None, f"outside the reference's range of {name}, which has several mappings here"


def _pieces(found, channel: int, note: str = "") -> list[Piece]:
    out = []
    first = found[0][1]
    for seg, src, length in found:
        out.append(Piece(seg, seg.group, src, length, src - first, channel, note))
    return out


def locate_material(ref: Reference, item: CutItem) -> list[tuple[str, int, int]]:
    """Where the item's material sits inside reference groups: (group, channel, pos)."""
    m = item.material
    if m is None:
        return []
    hits = []
    for r in ref.channel_ranges:
        if r.material.file_mob != m.file_mob or r.material.slot != m.slot:
            continue
        off = m.position - r.material.position
        if 0 <= off and off + item.length <= r.length:
            hits.append((r.group, r.channel, r.group_start + off))
    return sorted(set(hits))


NOT_GROUP = "not multigroup material"
NOT_IN_REFERENCE = "a multigroup the master layout doesn't use"
LEFT_ALONE = (NOT_GROUP, NOT_IN_REFERENCE)  # left as they are, not flagged

# (group, src_start - record_start) of the cut's own multigroup events.
Sync = frozenset[tuple[str, int]]
SyncIndex = tuple[tuple[int, int, str, int], ...]


def sync_index(ref: Reference, cut: Cut) -> SyncIndex:
    """Where the cut's correct multigroup events sit: (rec in, rec out, group, offset)."""
    out = []
    for t in (*cut.tracks, *cut.picture):
        for i in t.items:
            if i.kind is Kind.GROUP and i.group in ref.groups and not i.timing_change:
                end = i.record_start + i.length
                out.append((i.record_start, end, i.group, i.src_start - i.record_start))
    return tuple(out)


def sync_at(index: SyncIndex, item: CutItem) -> Sync:
    """Group offsets of the cut's multigroup events overlapping `item`."""
    start, end = item.record_start, item.record_start + item.length
    return frozenset((g, off) for s, e, g, off in index if s < end and e > start)


def target_for(
    ref: Reference, track: RefTrack, item: CutItem, sync: Sync = frozenset()
) -> list[Piece] | str:
    """Where `item` sits in the correct multigroup, for reference `track`.

    Group events from a reference group are looked up directly. Anything else
    (another group, a master clip used directly) is matched by its resolved
    material. Returns the pieces (split where the layout changes), or a reason
    string when there is no single safe answer.

    `sync` breaks ties when the material is in more than one place: only a
    place in sync with the cut's multigroup events around the item is taken.
    """
    if item.kind is Kind.GROUP and item.group in ref.groups:
        found, note = cover(track, item.group, item.src_start, item.length, ref)
        if found is None:
            return note
        return _pieces(found, item.selected, note)

    hits = locate_material(ref, item)
    if not hits:
        return NOT_IN_REFERENCE if item.kind is Kind.GROUP else NOT_GROUP
    options = []
    reasons = []
    for g, ch, pos in hits:
        found, note = cover(track, g, pos, item.length, ref)
        if found is None:
            reasons.append(note)
        else:
            options.append(_pieces(found, ch, _join("matched by material", note)))
    if not options:
        return reasons[0]
    # Prefer hits on the channel this track plays.
    pool = [o for o in options if all(p.channel == p.seg.mapping.selected for p in o)] or options
    places = {(o[0].group, o[0].src_start) for o in pool}
    if len(places) > 1 and sync:
        synced = [o for o in pool if (o[0].group, o[0].src_start - item.record_start) in sync]
        if len({(o[0].group, o[0].src_start) for o in synced}) == 1:
            note = "the only match in sync with the multigroup here"
            return [replace(p, note=f"{p.note}; {note}") for p in synced[0]]
    if len(places) > 1:
        names = ", ".join(sorted({group_name(ref, o[0].group) for o in pool}))
        return (
            f"material appears in {len(places)} places in the reference ({names}) "
            "and none is uniquely in sync with the multigroup here"
        )
    return pool[0]


def _channels_at(ref: Reference, track: RefTrack, group: str, src: int, length: int) -> set:
    found, _ = cover(track, group, src, length, ref)
    return {seg.mapping.selected for seg, _, _ in found} if found else set()


def score(ref: Reference, rtrack: RefTrack, ctrack: CutTrack) -> int:
    """How many of the cut track's events play the channel `rtrack` plays there.

    Whether the event is muted doesn't count: that is state, not the mapping.
    """
    n = 0
    for it in ctrack.items:
        if it.kind is Kind.GROUP and it.group in ref.groups:
            if _channels_at(ref, rtrack, it.group, it.src_start, it.length) == {it.selected}:
                n += 1
        elif it.kind in (Kind.GROUP, Kind.OTHER):
            for g, ch, pos in locate_material(ref, it):
                if _channels_at(ref, rtrack, g, pos, it.length) == {ch}:
                    n += 1
                    break
    return n


def pair_tracks(ref: Reference, cut: Cut) -> dict[int, int]:
    """Pair reference track index -> cut track index by what they play."""
    candidates = []
    for r in ref.tracks:
        for c in cut.tracks:
            s = score(ref, r, c)
            if s:
                candidates.append((-s, abs(r.index - c.index), r.index, c.index))
    pairs: dict[int, int] = {}
    used: set[int] = set()
    for _, _, r, c in sorted(candidates):
        if r not in pairs and c not in used:
            pairs[r] = c
            used.add(c)
    return pairs


def choose_pin(ref: Reference, cut: Cut, pairs: dict[int, int], pin: int | None) -> int:
    if pin is not None:
        if not 0 <= pin < len(cut.tracks):
            raise MatchError(f"pin track A{pin + 1} does not exist in the cut")
        return pin
    for r in ref.tracks:
        if r.index in pairs:
            return pairs[r.index]
    for c in cut.tracks:
        if any(i.kind is Kind.GROUP for i in c.items):
            return c.index
    raise MatchError("the cut has no multigroup audio to take edit points from")


def repair(
    ref: Reference,
    rtrack: RefTrack,
    ctrack: CutTrack,
    sync: SyncIndex = (),
    editorial: bool = False,
    mutes: Mutes = Mutes.CUT,
) -> OutTrack:
    """Keep a cut track, making its multigroup events play what the layout plays.

    With `editorial` (picture), the channel a multigroup event plays is the
    editor's choice of camera and is never changed. An inferred layout track
    has no mutes of its own, so the cut's always stay.
    """
    # Disabling a picture clip is an edit; a layout track left empty has no
    # mutes of its own.
    keep_mute = mutes is Mutes.CUT or rtrack.inferred or editorial
    out = []
    for it in ctrack.items:
        base = dict(record_start=it.record_start, length=it.length, cut_index=it.index)
        if it.kind is Kind.FILLER:
            out.append(OutItem(Status.FILLER, **base))
            continue
        if it.kind is Kind.TRANSITION:
            out.append(OutItem(Status.TRANSITION, **base))
            continue
        as_is = dict(base, muted=it.muted)  # left as it is, mute and all
        if it.timing_change:
            note = "speed change or timewarp: left as is"
            out.append(OutItem(Status.FLAGGED, note=note, **as_is))
            continue
        direct = it.kind is Kind.GROUP and it.group in ref.groups
        if direct and editorial:
            out.append(
                OutItem(
                    Status.KEPT,
                    group=it.group,
                    src_start=it.src_start,
                    channel=it.selected,
                    muted=it.muted,
                    **base,
                )
            )
            continue
        # A foreign group or a plain clip is only corrected when it is provably
        # the same material as what this track plays in a reference group.
        t = target_for(ref, rtrack, it, sync_at(sync, it))
        if isinstance(t, str):
            if t in LEFT_ALONE:
                note = it.label if t == NOT_GROUP else f"{it.label}: {t}"
                out.append(OutItem(Status.KEPT_OTHER, note=note, **as_is))
            elif direct:
                out.append(OutItem(Status.FLAGGED, note=f"{t}: left as is", **as_is))
            else:
                out.append(OutItem(Status.FLAGGED, note=f"{it.label}: {t}: left as is", **as_is))
            continue
        # Picture keeps the camera the cut showed, switchable now that it is
        # the multigroup; it can only be one the layout's group clip has (an
        # angle comes with its framing). A sound channel can always be added.
        wrong = [
            p for p in t if p.channel not in (p.seg.mapping.selected, *p.seg.mapping.alternates)
        ]
        if not direct and editorial and wrong:
            note = _no_angle(ref, it, wrong[0])
            out.append(OutItem(Status.FLAGGED, note=note, **as_is))
            continue
        if keep_mute:
            t = _join_mute_only(t)
        t = _unsplit_if_needed(t, it, ctrack.items)
        if isinstance(t, str):
            out.append(OutItem(Status.FLAGGED, note=f"{t}: left as is", **as_is))
            continue
        out.extend(_repaired(it, p, direct, editorial, keep_mute) for p in t)
    name = ctrack.name if editorial else rtrack.name
    return OutTrack(
        name,
        Mode.REPAIR,
        ctrack.index,
        rtrack.index,
        tuple(out),
        ctrack.length,
        ctrack.kind,
        inferred=rtrack.inferred,
    )


def _join_mute_only(t: list[Piece]) -> list[Piece]:
    """Join pieces split only where the layout's mute changes.

    When the cut's mute is kept, a split there would be a through-edit for
    nothing. Pieces join only where the layout runs on unbroken, so the pan
    taken from it stays continuous.
    """
    out = [t[0]]
    for p in t[1:]:
        q = out[-1]
        a, b = q.seg.mapping, p.seg.mapping
        same = (a.selected, a.alternates) == (b.selected, b.alternates)
        if same and p.ref_record == q.ref_record + q.length:
            out[-1] = replace(q, length=q.length + p.length)
        else:
            out.append(p)
    return out


def _unsplit_if_needed(t: list[Piece], it: CutItem, items) -> list[Piece] | str:
    """Keep an event whole where splitting it would break something.

    Splitting cuts an effect's keyframes in two, and a piece shorter than the
    dissolve next to it is not a valid sequence. Then the event stays whole
    when the layout plays the same either side; otherwise there is no safe
    answer (returned as a reason).
    """
    if len(t) < 2:
        return t
    k = items.index(it)
    before = items[k - 1] if k > 0 and items[k - 1].kind is Kind.TRANSITION else None
    after = items[k + 1] if k + 1 < len(items) and items[k + 1].kind is Kind.TRANSITION else None
    if it.keyframed:
        why = "its effects have keyframes"
    elif (before and t[0].length < before.length) or (after and t[-1].length < after.length):
        why = "the scene change is under a dissolve"
    else:
        return t
    if len({p.seg.mapping for p in t}) > 1:
        return f"the layout changes inside this event and {why}"
    note = f"the layout changes inside this event; not split: {why}"
    return [replace(t[0], length=it.length, note=_join(t[0].note, note))]


def _join(*notes: str) -> str:
    return "; ".join(n for n in notes if n)


def _no_angle(ref: Reference, it: CutItem, p: Piece) -> str:
    return (
        f"{it.label}: same picture as channel {p.channel} of {group_name(ref, p.group)}, "
        "which the layout's group clip has no angle for: left as is"
    )


def _repaired(
    it: CutItem, p: Piece, direct: bool, editorial: bool = False, keep_mute: bool = False
) -> OutItem:
    m = p.seg.mapping
    muted = it.muted if keep_mute else m.muted
    kw = dict(
        record_start=it.record_start + p.offset,
        length=p.length,
        cut_index=it.index,
        ref_key=p.seg.key,
        group=p.group,
        src_start=p.src_start,
        # What the cut played stays, from the multigroup now; a multigroup
        # event on the wrong channel plays the layout's.
        channel=m.selected if direct else p.channel,
        muted=muted,
        ref_record=p.ref_record,
    )
    if not direct:
        what = "picture" if editorial else "material"
        same = ""
        if p.channel != m.selected:
            same = (
                f"; on the same camera (channel {p.channel}; the layout has {m.selected})"
                if editorial
                else f"; on the same channel ({p.channel}; the layout plays {m.selected} here)"
            )
        note = f"was {it.label}, same {what}; now from the multigroup{same} ({p.note})"
        return OutItem(Status.CORRECTED, note=note, **kw)
    changes = []
    if m.selected != it.selected:
        was = f"was playing channel {it.selected}"
        changes.append(f"{was}, the layout plays channel {m.selected} here")
    if muted != it.muted:
        changes.append("muted, as in the layout" if muted else "unmuted, as in the layout")
    status = Status.CORRECTED if changes else Status.KEPT
    return OutItem(status, note=_join(*changes, p.note), **kw)


def build(ref: Reference, rtrack: RefTrack, pin: CutTrack, sync: SyncIndex = ()) -> OutTrack:
    out = []
    for it in pin.items:
        if it.kind is Kind.FILLER:
            out.append(OutItem(Status.FILLER, it.record_start, it.length))
            continue
        if it.kind is Kind.TRANSITION:
            out.append(OutItem(Status.TRANSITION, it.record_start, it.length, cut_index=it.index))
            continue
        if it.timing_change:
            out.append(
                OutItem(
                    Status.FLAGGED,
                    it.record_start,
                    it.length,
                    note="speed change or timewarp on the pin track: filler here",
                )
            )
            continue
        t = target_for(ref, rtrack, it, sync_at(sync, it))
        if isinstance(t, list):
            t = _unsplit_if_needed(t, it, pin.items)
        if isinstance(t, list):
            for p in t:
                m = p.seg.mapping
                out.append(
                    OutItem(
                        Status.BUILT,
                        it.record_start + p.offset,
                        p.length,
                        ref_key=p.seg.key,
                        group=p.group,
                        src_start=p.src_start,
                        channel=m.selected,
                        muted=m.muted,
                        ref_record=p.ref_record,
                        note=p.note,
                    )
                )
        elif t in LEFT_ALONE:
            out.append(
                OutItem(Status.FILLER, it.record_start, it.length, note=f"pin has {it.label}")
            )
        else:
            out.append(
                OutItem(Status.FLAGGED, it.record_start, it.length, note=f"{t}: filler here")
            )
    items = _tidy(out)
    return OutTrack(rtrack.name, Mode.BUILD, pin.index, rtrack.index, items, pin.length)


def _is_gap(i: OutItem) -> bool:
    """Built-track items that are written as filler."""
    return i.status in (Status.FILLER, Status.FLAGGED)


def _tidy(items: list[OutItem]) -> tuple[OutItem, ...]:
    """Drop transitions between two gaps and merge neighbouring plain fillers."""
    out: list[OutItem] = []
    for k, i in enumerate(items):
        if i.status is Status.TRANSITION:
            prev = out[-1] if out else None
            nxt = items[k + 1] if k + 1 < len(items) else None
            if prev is None or nxt is None or (_is_gap(prev) and _is_gap(nxt)):
                # Overlap disappears with the transition: shorten what follows.
                if nxt is not None:
                    items[k + 1] = _replace(nxt, length=nxt.length - i.length)
                continue
        out.append(i)
    merged: list[OutItem] = []
    for i in out:
        if (
            merged
            and i.status is Status.FILLER
            and merged[-1].status is Status.FILLER
            and not i.note
            and not merged[-1].note
        ):
            p = merged.pop()
            i = _replace(p, length=p.length + i.length)
        merged.append(i)
    return tuple(merged)


def _replace(i: OutItem, **kw) -> OutItem:
    return replace(i, **kw)


def _as_is(ref: Reference, ctrack: CutTrack, why: str) -> tuple[OutItem, ...]:
    out = []
    for it in ctrack.items:
        base = dict(
            record_start=it.record_start, length=it.length, cut_index=it.index, muted=it.muted
        )
        if it.kind is Kind.FILLER:
            out.append(OutItem(Status.FILLER, **base))
        elif it.kind is Kind.TRANSITION:
            out.append(OutItem(Status.TRANSITION, **base))
        elif (it.kind is Kind.GROUP and it.group in ref.groups) or locate_material(ref, it):
            out.append(OutItem(Status.FLAGGED, note=f"{it.label}: multigroup audio {why}", **base))
        else:
            out.append(OutItem(Status.KEPT_OTHER, note=it.label, **base))
    return tuple(out)


def extra(ref: Reference, ctrack: CutTrack) -> OutTrack:
    items = _as_is(ref, ctrack, "on a track the layout doesn't have")
    return OutTrack(ctrack.name, Mode.EXTRA, ctrack.index, None, items, ctrack.length)


def keep(ref: Reference, rtrack: RefTrack, ctrack: CutTrack) -> OutTrack:
    """A layout track without multigroup audio: the cut's track of that name."""
    items = _as_is(ref, ctrack, "on a track the layout has no multigroup audio on")
    return OutTrack(rtrack.name, Mode.KEEP, ctrack.index, rtrack.index, items, ctrack.length)


def infer_track(ref: Reference, rtrack: RefTrack, ctrack: CutTrack) -> RefTrack | None:
    """A layout track without multigroup audio, as the cut's track `ctrack` plays it.

    A master layout can leave a track empty that the cut fills with group
    audio, a mix say. Then the track plays, in each group, the channel that
    most of the cut's events there are on (None when it plays no group
    audio). Its segments are the layout's own group clips (those of its first
    track with the group), set to play that channel.
    """
    votes: dict[str, Counter] = {}
    for it in ctrack.items:
        if it.kind is Kind.GROUP and it.group in ref.groups:
            hits = {(it.group, it.selected)}
        elif it.kind in (Kind.GROUP, Kind.OTHER):
            hits = {(g, ch) for g, ch, _ in locate_material(ref, it)}
        else:
            continue
        for g, ch in hits:
            votes.setdefault(g, Counter())[ch] += 1
    segments = []
    for g, counts in sorted(votes.items()):
        (ch, n), *rest = counts.most_common()
        if rest and rest[0][1] == n:
            continue  # no one channel: the events there are flagged
        template = next((t for t in ref.tracks if any(s.group == g for s in t.segments)), None)
        if template is None:
            continue
        for s in template.segments:
            if s.group == g:
                others = {s.mapping.selected, *s.mapping.alternates} - {ch}
                segments.append(replace(s, mapping=Mapping(ch, tuple(sorted(others)))))
    if not segments:
        return None
    segments.sort(key=lambda s: (s.record_start, s.group))
    return RefTrack(rtrack.index, rtrack.name, tuple(segments), inferred=True)


def pair_by_name(ref: Reference, cut: Cut, used: set[int]) -> dict[int, int]:
    """Layout tracks without multigroup audio -> unused cut tracks of the same name.

    Names repeat (several SFX or MUSIC tracks), so they pair up in order.
    """
    pairs: dict[int, int] = {}
    taken = set(used)
    for r in ref.tracks:
        if r.segments:
            continue
        c = next((c for c in cut.tracks if c.index not in taken and c.name == r.name), None)
        if c is not None:
            pairs[r.index] = c.index
            taken.add(c.index)
    return pairs


def plan(ref: Reference, cut: Cut, pin: int | None = None, mutes: Mutes = Mutes.CUT) -> Plan:
    if not ref.tracks:
        raise MatchError("the reference has no audio tracks")
    if not any(t.segments for t in ref.tracks):
        raise MatchError("the reference has no multigroup audio")
    pairs = pair_tracks(ref, cut)
    pin_index = choose_pin(ref, cut, pairs, pin)
    pin_track = cut.tracks[pin_index]
    sync = sync_index(ref, cut)
    named = pair_by_name(ref, cut, set(pairs.values()))
    tracks = []
    warnings = []
    for r in ref.tracks:
        if r.index in pairs:
            tracks.append(repair(ref, r, cut.tracks[pairs[r.index]], sync, mutes=mutes))
        elif r.segments:
            tracks.append(build(ref, r, pin_track, sync))
        elif r.index in named:
            ctrack = cut.tracks[named[r.index]]
            inferred = infer_track(ref, r, ctrack)
            if inferred is None:
                tracks.append(keep(ref, r, ctrack))
            else:
                tracks.append(repair(ref, inferred, ctrack, sync, mutes=mutes))
        else:
            filler = OutItem(Status.FILLER, 0, pin_track.length)
            tracks.append(OutTrack(r.name, Mode.KEEP, None, r.index, (filler,), pin_track.length))
            warnings.append(
                f"layout track A{r.index + 1} '{r.name}' has no multigroup audio and the cut "
                "has no track of that name: left empty"
            )
    picture = []
    if ref.picture:
        playing = [r for r in ref.picture if r.segments] or [ref.picture[0]]
        for c in cut.picture:
            same = ref.picture[c.index] if c.index < len(ref.picture) else None
            r = same if same is not None and same.segments else playing[0]
            picture.append(repair(ref, r, c, sync, editorial=True, mutes=mutes))
    used = set(pairs.values()) | set(named.values())
    dropped = []
    for c in cut.tracks:
        if c.index in used:
            continue
        if c.is_empty:
            dropped.append(c.index)
        else:
            tracks.append(extra(ref, c))
    if pin_index not in used:
        warnings.append(
            f"pin track {pin_track.label} doesn't match any layout track; "
            "edit points still taken from it"
        )
    if cut.picture and not ref.picture:
        warnings.append("the reference has no picture track: picture left as it is")
    return Plan(
        tuple(tracks), pin_index, tuple(dropped), tuple(warnings), tuple(picture), mutes=mutes
    )
