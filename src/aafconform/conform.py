"""End-to-end conform: read both AAFs, plan, write a new AAF, verify it."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import aaf2

from . import aafread, aafwrite, match
from .model import Cut, Kind, Mode, Mutes, Plan, Reference, Status


class ConformError(Exception):
    pass


@dataclass
class Result:
    plan: Plan
    reference: Reference
    cut: Cut
    reference_name: str
    cut_name: str
    output_name: str
    tc_start: int
    fps: int
    drop: bool


def _plan(rf, f, pin, reference_seq, cut_seq, mutes=Mutes.CUT):
    """Read both open files and plan. Returns (Result without output, selectors, comp, rcomp)."""
    rcomp = aafread.pick_sequence(rf, reference_seq)
    comp = aafread.pick_sequence(f, cut_seq)
    if aafread.edit_rate(rcomp) != aafread.edit_rate(comp):
        raise ConformError(
            f"edit rates differ: reference {aafread.edit_rate(rcomp)}, "
            f"cut {aafread.edit_rate(comp)}"
        )
    ref, selectors = aafread.read_reference(rf, rcomp)
    cut_model = aafread.read_cut(comp)
    plan = match.plan(ref, cut_model, pin, Mutes(mutes))
    tc_start, fps, drop = aafread.timecode_start(comp)
    result = Result(plan, ref, cut_model, rcomp.name, comp.name, "", tc_start, fps, drop)
    return result, selectors, comp, rcomp


def preview(
    reference: Path,
    cut: Path,
    pin: int | None = None,
    reference_seq: str | None = None,
    cut_seq: str | None = None,
    mutes: Mutes | str = Mutes.CUT,
) -> Result:
    """What a conform would do, without writing anything."""
    reference, cut = Path(reference), Path(cut)
    for p in (reference, cut):
        if not p.is_file():
            raise ConformError(f"not found: {p}")
    with aaf2.open(str(reference), "r") as rf, aaf2.open(str(cut), "r") as f:
        result, *_ = _plan(rf, f, pin, reference_seq, cut_seq, mutes)
    return result


def _check_paths(reference: Path, cut: Path, output: Path, force: bool) -> None:
    for p in (reference, cut):
        if not p.is_file():
            raise ConformError(f"not found: {p}")
    out = output.resolve()
    if out in (reference.resolve(), cut.resolve()):
        raise ConformError("the output must be a new file, not one of the inputs")
    if output.exists() and not force:
        raise ConformError(f"{output} already exists (use --force to replace it)")


def conform(
    reference: Path,
    cut: Path,
    output: Path,
    pin: int | None = None,
    reference_seq: str | None = None,
    cut_seq: str | None = None,
    force: bool = False,
    mutes: Mutes | str = Mutes.CUT,
) -> Result:
    reference, cut, output = Path(reference), Path(cut), Path(output)
    _check_paths(reference, cut, output, force)
    partial = output.with_name(output.name + ".partial")
    shutil.copyfile(cut, partial)
    try:
        with aaf2.open(str(reference), "r") as rf, aaf2.open(str(partial), "rw") as f:
            result, selectors, comp, rcomp = _plan(rf, f, pin, reference_seq, cut_seq, mutes)
            # Media Composer shows the sequence's own name, not the file's:
            # name it after the file so the bin matches what the editor chose.
            new = aafwrite.write(f, comp, result.plan, rcomp, selectors, output.stem)
            result.output_name = new.name
        _verify(partial, result.output_name, result.plan, result.cut)
        os.replace(partial, output)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return result


def _verify(path: Path, name: str, plan: Plan, cut: Cut) -> None:
    """Re-read the written file and check it is what the plan says, event for event."""
    with aaf2.open(str(path), "r") as f:
        comp = aafread.pick_sequence(f, name)
        _verify_structure(comp)
        written = aafread.read_cut(comp)
    if len(written.tracks) != len(plan.tracks):
        raise ConformError("verification failed: wrong number of audio tracks written")
    if len(written.picture) != len(cut.picture):
        raise ConformError("verification failed: wrong number of video tracks written")
    for w, t in zip(written.tracks, plan.tracks, strict=True):
        source = cut.tracks[t.cut_track] if t.cut_track is not None else None
        _verify_track(w, t, source)
    for n, w in enumerate(written.picture):
        if n < len(plan.picture):
            _verify_track(w, plan.picture[n], cut.picture[n])
        elif _events(w.items) != _events(cut.picture[n].items):
            raise ConformError(f"verification failed: video track V{n + 1} changed")


def _verify_structure(comp) -> None:
    """What Media Composer needs of any sequence, whatever the plan said."""
    ids = [s.slot_id for s in comp.slots]
    if len(set(ids)) != len(ids):
        raise ConformError("verification failed: two tracks share a slot id")
    segments = [aafread.track_sequence(s)[0] for s in aafread.sound_slots(comp)]
    segments += [aafread.picture_segment(s, n) for s, n in aafread.picture_tracks(comp)]
    for seg in segments:
        if aafread.cls(seg) != "Sequence":
            continue
        comps = list(seg.components)
        for k, c in enumerate(comps):
            if aafread.cls(c) != "Transition":
                continue
            if k in (0, len(comps) - 1) or min(comps[k - 1].length, comps[k + 1].length) < c.length:
                raise ConformError("verification failed: a dissolve is longer than its clips")
    for slot in aafread.sound_slots(comp):
        seg = slot.segment
        while aafread.cls(seg) == "OperationGroup":
            for param in seg.parameters:
                if aafread.cls(param) != "VaryingValue":
                    continue
                times = [Fraction(pt["Time"].value) for pt in param["PointList"].value]
                # a 1-frame clip has two keys at the same time, as Avid writes it
                if any(not 0 <= t < 1 for t in times) or times != sorted(times):
                    raise ConformError(
                        f"verification failed: track '{slot.name}' has keyframes out of order"
                    )
            inputs = list(seg.segments)
            if len(inputs) != 1:
                break
            seg = inputs[0]


def _events(items) -> list:
    return [
        (i.kind, i.record_start, i.length, i.group, i.src_start, i.selected, i.muted, i.effects)
        for i in items
    ]


_FROM_LAYOUT = (Status.BUILT, Status.CORRECTED, Status.KEPT)


def _verify_track(w, t, source) -> None:
    label = f"track '{t.name}'" if t.name else f"track {t.kind} {t.cut_track}"

    def fail(what: str):
        raise ConformError(f"verification failed: {label} {what}")

    if w.length != t.length:
        fail("has the wrong length")
    if t.kind == "sound" and t.mode is not Mode.EXTRA and w.name != t.name:
        fail(f"written as '{w.name}'")
    if t.mode in (Mode.KEEP, Mode.EXTRA) and source is not None:
        if _events(w.items) != _events(source.items):
            fail("changed")
        return
    if len(w.items) != len(t.items):
        fail(f"has {len(w.items)} events, planned {len(t.items)}")
    for got, want in zip(w.items, t.items, strict=True):
        where = f"at {want.record_start}"
        if (got.record_start, got.length) != (want.record_start, want.length):
            fail(f"event {where} is misplaced")
        was = source.items[want.cut_index] if source and want.cut_index is not None else None
        if want.status is Status.TRANSITION:
            if got.kind is not Kind.TRANSITION:
                fail(f"lost the dissolve {where}")
        elif want.status in _FROM_LAYOUT and want.group is not None:
            state = (got.kind, got.group, got.src_start, got.selected, got.muted)
            if state != (Kind.GROUP, want.group, want.src_start, want.channel, want.muted):
                fail(f"event {where} plays the wrong group, channel or mute")
            effects = was.effects if was is not None and t.mode is Mode.REPAIR else ()
            if got.effects != effects:
                fail(f"event {where} lost or gained effects")
        elif want.status is Status.FILLER and want.cut_index is None:
            if got.kind is not Kind.FILLER:
                fail(f"event {where} should be filler")
        elif was is not None and t.mode is Mode.REPAIR:
            if _events([got]) != _events([was]):
                fail(f"event {where} changed")
        elif got.kind is not Kind.FILLER:
            fail(f"event {where} should be filler")
