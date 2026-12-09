"""End-to-end conform tests: synthetic Avid-style files, plus real samples."""

import hashlib
import json
from fractions import Fraction
from pathlib import Path

import aaf2
import pytest

from aafconform import aafread, synthetic
from aafconform.cli import main
from aafconform.conform import ConformError, conform
from aafconform.model import Kind, Mode, Mutes, Status
from aafconform.synthetic import ADR_PAN

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
MASTER = SAMPLES / "CONFORM EXAMPLE MASTER LAYOUT.aaf"
NEEDS_FIXING = SAMPLES / "CONFORM EXAMPLE EDIT THAT NEEDS FIXING.aaf"
EDGE = SAMPLES / "CONFORM EXAMPLE EDIT THAT NEEDS FIXING - EDGE CASES.aaf"
RESULT = SAMPLES / "CONFORM EXAMPLE EDIT RESULT.aaf"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def group_files(tmp_path_factory):
    d = tmp_path_factory.mktemp("group")
    ref, cut = d / "ref.aaf", d / "cut.aaf"
    synthetic.build_avid_group(str(ref), str(cut))
    return ref, cut


@pytest.fixture(scope="module")
def conformed(group_files, tmp_path_factory):
    ref, cut = group_files
    before = (_sha(ref), _sha(cut))
    out = tmp_path_factory.mktemp("out") / "EP101 v3 FIXED.aaf"
    result = conform(ref, cut, out)
    assert (_sha(ref), _sha(cut)) == before, "inputs must never be modified"
    return result, out


@pytest.fixture(scope="module")
def conformed_layout_mutes(group_files, tmp_path_factory):
    ref, cut = group_files
    out = tmp_path_factory.mktemp("out") / "EP101 v3 LAYOUT MUTES.aaf"
    return conform(ref, cut, out, mutes=Mutes.LAYOUT), out


def _written(path: Path):
    with aaf2.open(str(path), "r") as f:
        comp = aafread.pick_sequence(f)
        return comp.name, aafread.read_cut(comp), [s.slot_id for s in comp.slots]


def test_plan_on_synthetic_group(conformed):
    result, _ = conformed
    p = result.plan
    assert [(t.name, t.mode) for t in p.tracks] == [
        ("MIX L", Mode.REPAIR),
        ("MIX R", Mode.REPAIR),
        ("ISO 1", Mode.BUILD),
        ("ISO 2", Mode.BUILD),
        ("BOOM", Mode.REPAIR),  # empty in the layout: the cut's boom, now the group's
        ("", Mode.EXTRA),
    ]
    assert [i.status for i in p.tracks[0].items] == [
        Status.KEPT,
        Status.KEPT,
        Status.TRANSITION,
        Status.CORRECTED,
        Status.CORRECTED,
        Status.KEPT_OTHER,
        Status.CORRECTED,  # the ISO_2 file: the group's ISO_2 channel, as the editor chose
        Status.KEPT_OTHER,  # the 1-frame ADR clip
        Status.FILLER,
    ]
    mix_r = p.tracks[1].items
    # The cut mutes MIX R's first event and the layout doesn't: it stays muted.
    assert [(i.status, i.muted) for i in mix_r] == [
        (Status.KEPT, True),
        (Status.CORRECTED, False),
        (Status.FILLER, False),
    ]
    boom = p.tracks[4]
    assert boom.inferred
    assert [(i.status, i.channel, i.src_start, i.muted) for i in boom.items] == [
        (Status.CORRECTED, 7, 100, True),
        (Status.FILLER, None, None, False),
    ]
    assert p.dropped == (3,)


def test_layout_mutes_unmute_what_the_layout_plays(conformed_layout_mutes):
    result, out = conformed_layout_mutes
    mix_r = result.plan.tracks[1].items
    assert [i.status for i in mix_r] == [Status.CORRECTED, Status.CORRECTED, Status.FILLER]
    assert mix_r[0].note == "unmuted, as in the layout"
    # A track the layout leaves empty has no mutes of its own: the cut's stay.
    assert result.plan.tracks[4].items[0].muted
    _, cut, _ = _written(out)
    assert [i.muted for i in cut.tracks[1].items[:2]] == [False, False]


def _pan(slot) -> list:
    """Per non-filler event of a track: its pan keyframes' values."""
    pan = slot.segment
    assert aafread.cls(pan) == "OperationGroup" and pan.operation.name == "Audio Pan"
    (curve,) = list(pan.parameters)
    points = [
        (Fraction(pt["Time"].value) * pan.length, float(pt["Value"].value))
        for pt in curve["PointList"].value
    ]
    times = [t for t, _ in points]
    # A 1-frame clip has both its keys on the same frame, as Avid writes it.
    assert times == sorted(times), "keyframes in time order"
    keys = dict(points)
    clips = [
        (c, start)
        for _, c, start in aafread.components(pan.segments[0])
        if aafread.cls(c) != "Transition"
    ]
    out = []
    for n, (c, start) in enumerate(clips):
        end = start + c.length
        if n + 1 < len(clips):  # under a dissolve the keys stop where the next clip starts
            end = min(end, clips[n + 1][1])
        if aafread.cls(c) != "Filler":
            out.append((keys.get(start), keys.get(end - 1)))
    assert len(points) == 2 * len(out), "a pair of keyframes per event, nothing else"
    return out


def test_written_tracks_and_events(conformed):
    _, out = conformed
    name, cut, slot_ids = _written(out)
    assert name == "EP101 v3 FIXED"  # named after the file: it's what Avid's bin shows
    # Numbered in order like Media Composer does; V1 and the empty V2 above it
    # are one NestedScope slot that takes an id for each track.
    assert slot_ids == [1, 2, 4, 5, 6, 7, 8, 9]
    assert [t.name for t in cut.tracks] == ["MIX L", "MIX R", "ISO 1", "ISO 2", "BOOM", ""]
    assert all(t.length == 240 for t in cut.tracks)

    mix = cut.tracks[0].items
    # kept, kept under its gain, dissolve, corrected x2, ADR, ISO_2 (from the
    # group now, on its own channel), 1-frame ADR, filler
    assert [i.kind for i in mix] == [
        Kind.GROUP,
        Kind.GROUP,
        Kind.TRANSITION,
        Kind.GROUP,
        Kind.GROUP,
        Kind.OTHER,
        Kind.GROUP,
        Kind.OTHER,
        Kind.FILLER,
    ]
    assert mix[1].effects == ("Audio Gain",)
    assert [i.selected for i in mix if i.kind is Kind.GROUP] == [2, 2, 2, 2, 5]
    assert [i.src_start for i in mix if i.kind is Kind.GROUP] == [100, 200, 300, 400, 500]

    iso2 = cut.tracks[3].items
    assert [(i.kind, i.record_start, i.length, i.src_start, i.muted) for i in iso2] == [
        (Kind.GROUP, 0, 50, 100, False),
        (Kind.GROUP, 50, 40, 200, False),
        (Kind.TRANSITION, 80, 10, None, False),
        # Split where the layout mutes ISO 2 (group frame 320)
        (Kind.GROUP, 80, 20, 300, False),
        (Kind.GROUP, 100, 40, 320, True),
        (Kind.GROUP, 140, 30, 400, True),
        (Kind.FILLER, 170, 30, None, False),
        (Kind.GROUP, 200, 20, 500, True),
        (Kind.FILLER, 220, 1, None, False),  # the pin has the 1-frame ADR clip here
        (Kind.FILLER, 221, 19, None, False),
    ]
    assert {i.selected for i in iso2 if i.kind is Kind.GROUP} == {5}
    assert all(i.effects == () for i in iso2), "gain must not be copied to built tracks"
    assert cut.tracks[5].items[0].label == "clip 'MUSIC'"

    mix_r = cut.tracks[1].items
    assert [(i.kind, i.selected, i.src_start, i.muted) for i in mix_r[:2]] == [
        (Kind.GROUP, 3, 100, True),
        (Kind.GROUP, 3, 200, False),
    ]

    # The boom, muted with gain inside the mute, is now the group's boom
    # channel: still muted, gain kept.
    boom = cut.tracks[4].items[0]
    assert (boom.kind, boom.selected, boom.src_start, boom.muted, boom.effects) == (
        Kind.GROUP,
        7,
        100,
        True,
        ("Audio Gain",),
    )


def test_a_channel_the_layouts_group_clips_dont_list_is_added_in_order(conformed):
    _, out = conformed
    with aaf2.open(str(out), "r") as f:
        boom, _ = aafread.track_sequence(aafread.sound_slots(aafread.pick_sequence(f))[4])
        mute = boom.components[0]
        assert aafread.attributes(mute, "ComponentAttributeList") == {
            "_DISABLE_CLIP_FLAG": 1,
            "_AAF_SELECTED": 0,
        }
        (gain,) = mute["Alternates"].value
        assert gain.operation.name == "Audio Gain"  # mute outermost, as Avid nests it
        sel = gain.segments[0]
        # The layout's group clip offers 2, 4 and 5; 7 joins them in order.
        assert sel["Selected"].value.slot_id == 7
        assert [a.slot_id for a in sel["Alternates"].value] == [2, 4, 5]
        assert aafread.attributes(sel, "ComponentAttributeList") == {"_AAF_SELECTED": 3}


def test_pan_follows_the_layout_and_kept_clips_keep_theirs(conformed):
    _, out = conformed
    with aaf2.open(str(out), "r") as f:
        slots = aafread.sound_slots(aafread.pick_sequence(f))
        # MIX L: the layout's hard left for its events; the ADR keeps its own
        # pan and so does the flagged clip left as it was.
        # The ISO_2 event sits on MIX L in the layout, so it takes MIX L's pan.
        assert _pan(slots[0]) == [(0.0, 0.0)] * 4 + [(ADR_PAN, ADR_PAN), (0.0, 0.0)] + [
            (ADR_PAN, ADR_PAN)  # the 1-frame ADR clip: two keys on one frame
        ]
        assert _pan(slots[1]) == [(1.0, 1.0)] * 2
        assert _pan(slots[2]) == [(0.25, 0.25)] * 5
        assert _pan(slots[3]) == [(0.75, 0.75)] * 6
        # The layout has no pan on the track it leaves empty: the cut's stays.
        assert _pan(slots[4]) == [(0.5, 0.5)]
        assert aafread.cls(slots[5].segment) == "Sequence"  # music: no pan before, none now


def test_picture_master_clip_corrected_with_effect_kept(conformed):
    result, out = conformed
    v1 = result.plan.picture[0]
    assert [i.status for i in v1.items] == [
        Status.KEPT,
        Status.CORRECTED,
        Status.FLAGGED,  # CAM frames 300-320, at group 300 and 800, nothing in sync
        Status.FILLER,
    ]
    assert "2 places" in v1.items[2].note
    # CAM frames 200-240 sit at group 200 and 700; only 200 is in sync.
    assert (v1.items[1].src_start, v1.items[1].channel) == (200, 1)
    assert "in sync" in v1.items[1].note
    _, cut, _ = _written(out)
    assert [t.is_empty for t in cut.picture] == [False, True]
    got = cut.picture[0].items
    assert [(i.kind, i.record_start, i.length) for i in got] == [
        (Kind.GROUP, 0, 50),
        (Kind.GROUP, 50, 40),
        (Kind.OTHER, 90, 20),
        (Kind.FILLER, 110, 130),
    ]
    assert got[1].effects == ("PaintResize_v2",)
    assert got[1].src_start == 200
    with aaf2.open(str(out), "r") as f:
        tracks = aafread.picture_tracks(aafread.pick_sequence(f))
        v = aafread.picture_segment(*tracks[0]).components[1]
        assert v.operation.name == "PaintResize_v2"
        sel = v.segments[0].components[0]
        assert aafread.cls(sel) == "Selector"
        # The camera the cut showed (CAM, channel 1), though the layout plays
        # CAM2: the other angle stays switchable.
        spatial = sel["Selected"].value
        assert spatial.operation.name == "SpatialAdapter" and spatial.length == 40
        clip = aafread.selector_clip(spatial)
        assert (clip.slot_id, clip.start, clip.length) == (1, 200, 40)
        alternates = [aafread.selector_clip(a).slot_id for a in sel["Alternates"].value]
        assert alternates == [6]
        assert aafread.attributes(sel, "ComponentAttributeList") == {"_AAF_SELECTED": 0}


def test_built_selectors_carry_layout_alternates(conformed):
    _, out = conformed
    with aaf2.open(str(out), "r") as f:
        comp = aafread.pick_sequence(f)
        iso2, _ = aafread.track_sequence(aafread.sound_slots(comp)[3])
        sel = iso2.components[0]
        assert sel["Selected"].value.slot_id == 5
        assert [a.slot_id for a in sel["Alternates"].value] == [2, 4]
        attrs = aafread.attributes(sel, "ComponentAttributeList")
        assert attrs == {"_AAF_SELECTED": 2}
        # Muted after the scene change, the way Avid writes a muted clip.
        muted = iso2.components[4]
        assert aafread.attributes(muted, "ComponentAttributeList") == {
            "_DISABLE_CLIP_FLAG": 1,
            "_AAF_SELECTED": 0,
        }
        assert aafread.cls(muted["Selected"].value) == "Filler"
        assert muted["Selected"].value.length == 40


def test_output_must_be_new(group_files, tmp_path):
    ref, cut = group_files
    with pytest.raises(ConformError):
        conform(ref, cut, cut)
    existing = tmp_path / "x.aaf"
    existing.write_bytes(b"keep me")
    with pytest.raises(ConformError):
        conform(ref, cut, existing)
    assert existing.read_bytes() == b"keep me"
    assert not (tmp_path / "x.aaf.partial").exists()


def test_cli_conform_writes_reports(group_files, tmp_path, capsys):
    ref, cut = group_files
    out, csv_path, json_path = tmp_path / "o.aaf", tmp_path / "r.csv", tmp_path / "r.json"
    args = [str(ref), str(cut), "-o", str(out), "--csv", str(csv_path), "--json", str(json_path)]
    assert main(["conform", *args]) == 0
    text = capsys.readouterr().out
    assert "Needs attention (1)" in text and "clip 'CAM'" in text
    assert csv_path.read_text().startswith("track,name,mode,status")
    data = json.loads(json_path.read_text())
    assert data["flagged"] == 1 and data["events"]
    assert main(["conform", *args]) == 1, "refuses to overwrite without --force"


# --- real Media Composer exports (git-ignored; skipped when absent) -----------

needs_samples = pytest.mark.skipif(
    not all(p.exists() for p in (MASTER, NEEDS_FIXING, RESULT, EDGE)),
    reason="real sample AAFs not present in samples/",
)


def _layout(path: Path, name: str | None = None):
    """Per track: name and per-event (length, selected, start, alternates, attrs)."""
    with aaf2.open(str(path), "r") as f:
        comp = aafread.pick_sequence(f, name)
        out = []
        for slot in comp.slots:
            events = []
            seg, _ = aafread.track_sequence(slot)
            for _, c, _ in aafread.components(seg) if aafread.cls(seg) == "Sequence" else []:
                inner = aafread.unwrap(c)[0]
                if aafread.cls(inner) == "Selector":
                    sel = aafread.unwrap(inner["Selected"].value)[0]
                    events.append(
                        (
                            c.length,
                            sel.slot_id,
                            sel.start,
                            tuple(a.slot_id for a in inner["Alternates"].value or []),
                            tuple(sorted(aafread.attributes(inner, "ComponentAttributeList"))),
                        )
                    )
                else:
                    events.append((c.length, aafread.cls(c)))
            out.append((slot.slot_id, slot.name, slot.media_kind, tuple(events)))
        return out


@needs_samples
def test_real_conform_matches_avids_own_fix(tmp_path):
    out = tmp_path / "out.aaf"
    before = _sha(NEEDS_FIXING), _sha(MASTER)
    r = conform(MASTER, NEEDS_FIXING, out)
    assert (_sha(NEEDS_FIXING), _sha(MASTER)) == before
    assert _layout(out, r.output_name) == _layout(RESULT)


# What the wrong source looks like in the report (clip names come from the
# private sample files and are deliberately not written here).
EDGE2 = {
    "NOT MULTI": "was clip '",
    "WRONG MULTI": "was group clip '",
}


@needs_samples
@pytest.mark.parametrize("variant", sorted(EDGE2))
def test_real_same_audio_from_the_wrong_source_is_corrected(variant, tmp_path):
    """The middle event sounds identical but is not from the layout's multigroup:
    a master clip cut in directly, or a different group clip."""
    cut = SAMPLES / f"CONFORM EXAMPLE EDIT THAT NEEDS FIXING EDGE CASES 2 - {variant}.aaf"
    if not cut.exists():
        pytest.skip(f"{cut.name} not present")
    before = _sha(cut)
    out = tmp_path / "out.aaf"
    r = conform(MASTER, cut, out)
    assert _sha(cut) == before
    assert not r.plan.flagged
    for t in r.plan.tracks[:2]:
        assert [i.status for i in t.items] == [Status.KEPT, Status.CORRECTED, Status.KEPT]
        assert t.items[1].note.startswith(EDGE2[variant])
    # Event for event the same as Avid's own fix. NOT MULTI also keeps the
    # track-level pan on the mix tracks, which _layout looks through.
    assert _layout(out, r.output_name) == _layout(RESULT)


@needs_samples
def test_real_video_master_clip_under_effect_is_corrected(tmp_path):
    cut = (
        SAMPLES
        / "CONFORM EXAMPLE EDIT THAT NEEDS FIXING EDGE CASES 3 - VIDEO NO MULTI AND EFFECT.aaf"
    )
    if not cut.exists():
        pytest.skip(f"{cut.name} not present")
    before = _sha(cut)
    out = tmp_path / "out.aaf"
    r = conform(MASTER, cut, out)
    assert _sha(cut) == before
    assert not r.plan.flagged
    v1 = r.plan.picture[0]
    assert [i.status for i in v1.items] == [Status.KEPT, Status.CORRECTED, Status.KEPT]
    # The camera clip repeats inside the group (1181, 3495, 5809): sync picks 1181.
    assert v1.items[1].src_start == 1181
    written = _written(out)[1].picture[0].items
    assert [i.effects for i in written] == [(), ("PaintResize_v2",), ("PaintResize_v2",)]
    assert [(i.kind, i.src_start) for i in written] == [
        (Kind.GROUP, 277),
        (Kind.GROUP, 1181),
        (Kind.GROUP, 1634),
    ]


@needs_samples
def test_real_edge_cases(tmp_path):
    out = tmp_path / "out.aaf"
    r = conform(MASTER, EDGE, out)
    p = r.plan
    assert not p.flagged
    # The layout's eight tracks in its order, then the cut's two music tracks.
    # Names are read from the private sample, not written here.
    with aaf2.open(str(MASTER), "r") as f:
        layout = [s.name for s in aafread.sound_slots(aafread.pick_sequence(f))]
    assert len(layout) == 8
    assert [t.name for t in p.tracks] == [*layout, "", ""]
    assert p.dropped == (2, 3, 4, 5, 6, 7)
    mix_l = p.tracks[0]
    assert [i.status for i in mix_l.items] == [
        Status.KEPT,
        Status.KEPT,
        Status.TRANSITION,
        Status.KEPT,
        Status.KEPT_OTHER,
    ]
    # Iso tracks follow MIX L's audio edits (not V1's), dissolve included.
    for t in p.tracks[2:8]:
        assert [(i.status, i.record_start, i.length, i.src_start) for i in t.items] == [
            (Status.BUILT, 0, 101, 277),
            (Status.BUILT, 101, 192, 1181),
            (Status.TRANSITION, 281, 12, None),
            (Status.BUILT, 281, 130, 1628),
            (Status.FILLER, 411, 90, None),
        ]
    layout = _layout(out, r.output_name)
    # V1 untouched: its edit points differ from the audio (split edits).
    assert [e[0] for e in layout[1][3]] == [80, 207, 124, 90]


# A production cut (episode scene) and the editor's own manual conform of it,
# done in Media Composer. Its iso tracks are muted per scene in the master
# layout, its clips panned per track, and it has ten video tracks.
ISSUES = SAMPLES / "Issues_31-11-2026"
_SKIP = {"MobID", "LastModified", "CreationTime"}


def _tree(value):
    """An AAF object as plain nested data, definitions included, ids left out."""
    if hasattr(value, "classdef"):
        props = sorted((k, _tree(value[k].value)) for k in value.keys() if k not in _SKIP)
        return (aafread.cls(value), tuple(props))
    if isinstance(value, list | tuple):
        return tuple(_tree(v) for v in value)
    return repr(value)


def _angles_in_order(sel):
    """A group Selector's channels in Avid's order, whichever one it plays."""
    choices = [sel["Selected"].value, *sel["Alternates"].value]
    order = choices[1:]
    order.insert(aafread.attributes(sel, "ComponentAttributeList")["_AAF_SELECTED"], choices[0])
    rest = {k: _tree(sel[k].value) for k in sel.keys() if k not in ("Selected", "Alternates")}
    rest.pop("ComponentAttributeList")
    return [_tree(c) for c in order], rest


@pytest.mark.skipif(not (ISSUES / "CUT2.aaf").exists(), reason="production samples not present")
def test_real_production_cut_matches_the_editors_manual_conform(tmp_path):
    out = tmp_path / "CUT CONFORMED.aaf"
    # The editor took the master's mutes there.
    r = conform(ISSUES / "MASTER.aaf", ISSUES / "CUT.aaf", out, mutes=Mutes.LAYOUT)
    assert not r.plan.flagged
    with aaf2.open(str(out), "r") as f, aaf2.open(str(ISSUES / "CUT2.aaf"), "r") as g:
        got, want = aafread.pick_sequence(f), aafread.pick_sequence(g)
        assert [s.slot_id for s in got.slots] == [s.slot_id for s in want.slots]
        for k in got.keys():
            if k not in ("Slots", "MobID", "Name", "LastModified", "CreationTime"):
                assert _tree(got[k].value) == _tree(want[k].value), k
        for a, b in zip(got.slots, want.slots, strict=True):
            if a.media_kind != "Picture":
                # Every audio event, mute and pan keyframe as the editor made them.
                assert _tree(a) == _tree(b), f"slot {a.slot_id} {a.name}"
                continue
            # V1: the editor's manual conform switched to the layout's camera;
            # the app keeps the camera the cut showed (as agreed), so the angle
            # played differs and everything else is the same.
            (got_v1, scope), (want_v1, _) = (
                aafread.picture_tracks(got)[0],
                aafread.picture_tracks(want)[0],
            )
            got_seq, want_seq = (
                aafread.picture_segment(got_v1, scope),
                aafread.picture_segment(want_v1, 0),
            )
            assert len(got_seq.components) == len(want_seq.components)
            for x, y in zip(got_seq.components, want_seq.components, strict=True):
                assert _angles_in_order(x) == _angles_in_order(y)
                assert aafread.selector_clip(x["Selected"].value).slot_id == 1  # the cut's camera
