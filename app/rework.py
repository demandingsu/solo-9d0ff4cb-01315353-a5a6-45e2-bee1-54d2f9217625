"""Pure rework-planning logic for an embroidered panel (no Flask / SQLite).

Layer convention
----------------
A segment's ``covers`` list holds the segments it *directly presses on top of*
(its immediate lower layer).  "Upper" therefore means a segment whose covers
transitively contain the segment in question.

Rules implemented here
----------------------
* A wrong-colour segment has to be taken out and put back in its target colour.
* A good segment is only taken out when it (transitively) sits above a wrong
  segment that still needs rework -- it blocks access.
* Every segment may be taken out at most once in total (planned or accidental).
* Nothing may be taken out or put back while any upper segment is still in
  place.
* Putting a segment back requires all of its original lower segments to be in
  place, and none of the wrong ones below it to be still awaiting rework.
* A good segment that was cut by mistake can be registered; it is put back in
  its original colour.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

STATE_PRESENT = "present"
STATE_REMOVED = "removed"


class RecordError(Exception):
    """Raised when segment records do not describe a valid panel."""


class TransitionError(Exception):
    """Raised when a state transition violates the rework rules.

    The persistence layer maps this to its user-facing action error; the
    correction replay uses it to judge whether a historical record still
    holds after an earlier record has been voided.
    """


@dataclass
class Segment:
    id: int
    code: str
    color: str
    covers: List[int] = field(default_factory=list)
    wrong: bool = False
    new_color: Optional[str] = None
    present: bool = True
    unstitch_count: int = 0
    reworked: bool = False
    current_color: Optional[str] = None
    removed_reason: Optional[str] = None

    def __post_init__(self) -> None:
        if self.current_color is None:
            self.current_color = self.color

    @property
    def state(self) -> str:
        return STATE_PRESENT if self.present else STATE_REMOVED

    @property
    def target_color(self) -> str:
        """Colour used when this segment is put back."""
        if self.wrong:
            return self.new_color or ""
        return self.color


def _split_codes(raw: str) -> List[str]:
    """Split a user supplied 'directly covers' field."""
    raw = raw.replace("，", ",").replace("；", ";").replace("、", ",")
    for sep in (";", ",", "\n", "\t"):
        raw = raw.replace(sep, " ")
    return [part for part in raw.split() if part]


@dataclass
class RawSegment:
    """User input before codes have been resolved to ids."""

    code: str
    color: str
    covers_codes: List[str]
    wrong: bool = False
    new_color: Optional[str] = None
    id: Optional[int] = None
    present: bool = True
    unstitch_count: int = 0
    reworked: bool = False
    current_color: Optional[str] = None
    removed_reason: Optional[str] = None


def parse_import(text: str) -> Tuple[List[RawSegment], List[str]]:
    """Parse the bulk import text.

    One segment per line: ``编号 | 原色 | 直接压住的线 | 换色(错线才填)``.
    Blank lines and lines starting with ``#`` or ``//`` are ignored.
    """
    rows: List[RawSegment] = []
    errors: List[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        line = line.replace("｜", "|")
        parts = [p.strip() for p in line.split("|")]
        if len(parts) == 3:
            parts.append("")
        if len(parts) != 4:
            errors.append(f"第 {lineno} 行：应为 4 个以 | 分隔的字段，实际 {len(parts)} 个")
            continue
        code, color, covers_raw, new_color = parts
        if not code:
            errors.append(f"第 {lineno} 行：编号为空")
            continue
        if not color:
            errors.append(f"第 {lineno} 行：原色为空")
            continue
        rows.append(
            RawSegment(
                code=code,
                color=color,
                covers_codes=_split_codes(covers_raw),
                wrong=bool(new_color),
                new_color=new_color or None,
            )
        )
    return rows, errors


def build_analysis(records: Sequence[RawSegment]) -> Tuple["Analysis", List[str]]:
    """Validate raw records and resolve cover codes to ids.

    Returns ``(analysis, errors)``.  ``analysis`` is only meaningful when
    ``errors`` is empty.
    """
    errors: List[str] = []
    by_code: Dict[str, RawSegment] = {}
    ids: Dict[str, int] = {}
    for idx, rec in enumerate(records):
        if not rec.code:
            errors.append("存在空编号")
            continue
        if rec.code in by_code:
            errors.append(f"编号重复：{rec.code}")
        by_code[rec.code] = rec
        if not rec.color:
            errors.append(f"{rec.code}：原色为空")
        if rec.wrong and not rec.new_color:
            errors.append(f"{rec.code}：标为错线但没有填写换色")
        if rec.new_color and not rec.wrong:
            errors.append(f"{rec.code}：填写了换色但没有标为错线")
        ids[rec.code] = rec.id if rec.id is not None else idx + 1

    for code, rec in by_code.items():
        for cover in rec.covers_codes:
            if cover == code:
                errors.append(f"{code}：不能压住自己")
            elif cover not in by_code:
                errors.append(f"{code}：直接压住的线 {cover} 未录入")

    segments: Dict[int, Segment] = {}
    if not errors:
        for code, rec in by_code.items():
            seg_id = ids[code]
            if seg_id in segments:
                errors.append(f"内部编号冲突：{seg_id}")
                continue
            segments[seg_id] = Segment(
                id=seg_id,
                code=code,
                color=rec.color,
                covers=[ids[c] for c in rec.covers_codes],
                wrong=rec.wrong,
                new_color=rec.new_color,
                present=rec.present,
                unstitch_count=rec.unstitch_count,
                reworked=rec.reworked,
                current_color=rec.current_color,
                removed_reason=rec.removed_reason,
            )

    if not errors:
        try:
            analysis = Analysis(segments)
        except RecordError as exc:
            errors.append(str(exc))
            analysis = None  # type: ignore[assignment]
        else:
            return analysis, []
    return None, errors  # type: ignore[return-value]


@dataclass
class Step:
    """One remaining action, with the reason it is or is not doable now."""

    kind: str  # "unstitch" | "restore"
    seg: Segment
    order: int
    available: bool
    reason: str  # "wrong" | "blocking" | "rework" | "restore" | "accidental"
    blockers: List[str] = field(default_factory=list)
    missing_lowers: List[str] = field(default_factory=list)
    pending_wrong_below: List[str] = field(default_factory=list)
    detail: str = ""

    @property
    def color_label(self) -> str:
        if self.kind == "unstitch":
            return self.seg.color
        return self.seg.target_color


class Analysis:
    """Derived plan and doability for one panel."""

    def __init__(self, segments: Dict[int, Segment]):
        self.segments = segments
        self.by_code = {s.code: s for s in segments.values()}
        self.direct_upper: Dict[int, Set[int]] = {sid: set() for sid in segments}
        for seg in segments.values():
            for lower in seg.covers:
                if lower not in segments:
                    raise RecordError(f"{seg.code} 压住了未录入的线")
                self.direct_upper.setdefault(lower, set()).add(seg.id)
        self._check_cycles()
        self.down: Dict[int, Set[int]] = {sid: self._closure(sid, downward=True) for sid in segments}
        self.up: Dict[int, Set[int]] = {sid: self._closure(sid, downward=False) for sid in segments}

    # ------------------------------------------------------------------ graph
    def _closure(self, start: int, downward: bool) -> Set[int]:
        seen: Set[int] = set()
        stack = [start]
        while stack:
            current = stack.pop()
            nxt = (
                self.segments[current].covers
                if downward
                else list(self.direct_upper.get(current, ()))
            )
            for node in nxt:
                if node not in seen:
                    seen.add(node)
                    stack.append(node)
        seen.discard(start)
        return seen

    def _check_cycles(self) -> None:
        visiting: Set[int] = set()
        done: Set[int] = set()

        def visit(sid: int, path: List[int]) -> None:
            if sid in done:
                return
            if sid in visiting:
                cycle = path[path.index(sid):] + [sid]
                names = " → ".join(self.segments[n].code for n in cycle)
                raise RecordError(f"压线关系存在环：{names}")
            visiting.add(sid)
            path.append(sid)
            for lower in self.segments[sid].covers:
                visit(lower, path)
            path.pop()
            visiting.remove(sid)
            done.add(sid)

        for sid in self.segments:
            visit(sid, [])

    # -------------------------------------------------------------- predicates
    def present_uppers(self, sid: int) -> List[Segment]:
        return [self.segments[u] for u in self.up[sid] if self.segments[u].present]

    def pending_wrong_below(self, sid: int) -> List[Segment]:
        return [
            self.segments[d]
            for d in self.down[sid]
            if self.segments[d].wrong and not self.segments[d].reworked
        ]

    def is_wrong_pending(self, seg: Segment) -> bool:
        return seg.wrong and not seg.reworked

    def blocks_pending_wrong(self, seg: Segment) -> bool:
        return bool(self.pending_wrong_below(seg.id))

    def needs_unstitch(self, seg: Segment) -> bool:
        if not seg.present or seg.unstitch_count > 0:
            return False
        if seg.wrong:
            return self.is_wrong_pending(seg)
        return self.blocks_pending_wrong(seg)

    def unstitch_available(self, seg: Segment) -> bool:
        return self.needs_unstitch(seg) and not self.present_uppers(seg.id)

    def restore_missing_lowers(self, seg: Segment) -> List[Segment]:
        return [self.segments[d] for d in self.down[seg.id] if not self.segments[d].present]

    def restore_available(self, seg: Segment) -> bool:
        if seg.present or seg.unstitch_count == 0:
            return False
        if self.present_uppers(seg.id):
            return False
        if self.restore_missing_lowers(seg):
            return False
        if self.pending_wrong_below(seg.id):
            return False
        return True

    def exposed_good(self) -> List[Segment]:
        """Good, untouched, currently uncovered, non-blocking segments --
        candidates for a mistakenly-cut registration.  A blocking good line is
        a necessary cut, not an accident, so it is not offered here."""
        return [
            s
            for s in self.segments.values()
            if s.present
            and not s.wrong
            and s.unstitch_count == 0
            and not self.needs_unstitch(s)
            and not self.present_uppers(s.id)
        ]

    # -------------------------------------------------------------- step lists
    def _topo(self, nodes: Iterable[int], upper_first: bool) -> List[int]:
        """Order ``nodes`` along the direct cover edges.

        ``upper_first=True`` gives top-down (an upper segment before anything it
        presses on); False gives bottom-up.
        """
        nodes = set(nodes)
        indegree = {n: 0 for n in nodes}
        for n in nodes:
            for lower in self.segments[n].covers:
                if lower in nodes:
                    indegree[lower] += 1
        ready = sorted(n for n in nodes if indegree[n] == 0)
        order: List[int] = []
        while ready:
            current = ready.pop(0)
            order.append(current)
            for lower in self.segments[current].covers:
                if lower in nodes:
                    indegree[lower] -= 1
                    if indegree[lower] == 0:
                        ready.append(lower)
                        ready.sort()
        if len(order) != len(nodes):  # pragma: no cover - cycles rejected above
            raise RecordError("无法排序拆补步骤（压线关系异常）")
        return order if upper_first else list(reversed(order))

    def _unstitch_step(self, seg: Segment, order: int) -> Step:
        blockers = self.present_uppers(seg.id)
        available = not blockers
        if seg.wrong:
            reason = "wrong"
            detail = f"错线：{seg.color} → {seg.new_color}"
        else:
            reason = "blocking"
            detail = "好线：压住待返工的错线，需先拆开"
        return Step(
            kind="unstitch",
            seg=seg,
            order=order,
            available=available,
            reason=reason,
            blockers=[s.code for s in blockers],
            detail=detail,
        )

    def _restore_step(self, seg: Segment, order: int) -> Step:
        blockers = self.present_uppers(seg.id)
        missing = self.restore_missing_lowers(seg)
        pending = self.pending_wrong_below(seg.id)
        available = not blockers and not missing and not pending
        if seg.removed_reason == "accidental":
            reason = "accidental"
            detail = f"误拆好线，按原色 {seg.color} 补回"
        elif seg.wrong:
            reason = "rework"
            detail = f"错线返工，补回颜色 {seg.target_color}"
        else:
            reason = "restore"
            detail = f"好线归位，按原色 {seg.color} 补回"
        return Step(
            kind="restore",
            seg=seg,
            order=order,
            available=available,
            reason=reason,
            blockers=[s.code for s in blockers],
            missing_lowers=[s.code for s in missing],
            pending_wrong_below=[s.code for s in pending],
            detail=detail,
        )

    def unstitch_steps(self) -> List[Step]:
        nodes = [s.id for s in self.segments.values() if self.needs_unstitch(s)]
        ordered = self._topo(nodes, upper_first=True)
        return [self._unstitch_step(self.segments[n], i + 1) for i, n in enumerate(ordered)]

    def restore_steps(self) -> List[Step]:
        nodes = [s.id for s in self.segments.values() if not s.present]
        ordered = self._topo(nodes, upper_first=False)
        return [self._restore_step(self.segments[n], i + 1) for i, n in enumerate(ordered)]

    def remaining_steps(self) -> List[Step]:
        return self.unstitch_steps() + self.restore_steps()

    def available_steps(self) -> List[Step]:
        return [s for s in self.remaining_steps() if s.available]

    # --------------------------------------------------------------- reporting
    def progress(self) -> Dict[str, int]:
        wrong = [s for s in self.segments.values() if s.wrong]
        return {
            "segments": len(self.segments),
            "wrong": len(wrong),
            "wrong_done": sum(1 for s in wrong if s.reworked),
            "removed": sum(1 for s in self.segments.values() if not s.present),
            "unstitch_left": len(self.unstitch_steps()),
            "restore_left": len(self.restore_steps()),
            "steps_left": len(self.unstitch_steps()) + len(self.restore_steps()),
            "blocking_good": sum(
                1
                for s in self.segments.values()
                if not s.wrong and self.needs_unstitch(s)
            ),
        }

    def inventory(self) -> List[Dict[str, object]]:
        """Ready-to-render rows describing every segment."""
        rows: List[Dict[str, object]] = []
        for seg in sorted(self.segments.values(), key=lambda s: s.code):
            needs = self.needs_unstitch(seg)
            if seg.present:
                if seg.wrong and seg.reworked:
                    status = f"已返工（{seg.new_color}）"
                    tone = "done"
                elif seg.wrong:
                    status = "错线待拆" if needs else "错线待返工"
                    tone = "wrong"
                elif needs:
                    status = "好线挡路待拆" if self.unstitch_available(seg) else "好线挡路（上层未拆）"
                    tone = "blocking"
                elif seg.unstitch_count > 0:
                    status = "好线已补回"
                    tone = "done"
                else:
                    status = "保持原样"
                    tone = "neutral"
            else:
                if seg.removed_reason == "accidental":
                    status = "误拆待补回"
                    tone = "accidental"
                elif seg.wrong:
                    status = "错线已拆待换色"
                    tone = "wrong"
                else:
                    status = "好线已拆待补回"
                    tone = "blocking"
            rows.append(
                {
                    "seg": seg,
                    "status": status,
                    "tone": tone,
                    "upper": sorted(
                        (self.segments[u].code for u in self.up[seg.id]),
                        key=str,
                    ),
                    "covers": sorted(
                        (self.segments[c].code for c in seg.covers),
                        key=str,
                    ),
                }
            )
        return rows

    def layers(self) -> List[List[Segment]]:
        """Segments grouped by number of segments below them (deepest first)."""
        depths: List[List[Segment]] = []
        for seg in sorted(self.segments.values(), key=lambda s: s.code):
            depth = len(self.down[seg.id])
            while len(depths) <= depth:
                depths.append([])
            depths[depth].append(seg)
        return depths


# ---------------------------------------------------------------------------
# State transitions (shared by the live routes and the correction replay).
#
# Each function validates against the given analysis and mutates the involved
# Segment objects in place, exactly as the SQLite-backed action used to do.
# Keeping one rule implementation means a replayed historical stream reaches
# the same ledger the live actions would have produced.
# ---------------------------------------------------------------------------

def unstitch_segment(analysis: "Analysis", code: str, accidental: bool = False) -> str:
    """Validate and apply one unstitch (planned or registered accidental)."""
    seg = analysis.by_code.get(code)
    if seg is None:
        raise TransitionError(f"没有编号为 {code} 的线")
    if not seg.present:
        raise TransitionError(f"{code} 已经拆下，等待补回")
    if seg.unstitch_count > 0:
        raise TransitionError(f"{code} 已经拆过一次，每段线最多拆一次")
    uppers = analysis.present_uppers(seg.id)
    if uppers:
        names = "、".join(s.code for s in uppers)
        raise TransitionError(f"{code} 上面还压着 {names}，先拆上层")
    if accidental:
        if seg.wrong:
            raise TransitionError(f"{code} 是错线，请按返工步骤拆，不能记为误拆好线")
        if analysis.blocks_pending_wrong(seg):
            raise TransitionError(f"{code} 正挡着待返工错线，属于必要拆线，按步骤拆即可")
    else:
        if seg.wrong:
            if not analysis.is_wrong_pending(seg):
                raise TransitionError(f"{code} 的错线已经返工，无需再拆")
        elif not analysis.blocks_pending_wrong(seg):
            raise TransitionError(f"{code} 是好线且没有挡住返工，不应拆；若已误拆请用“补记误拆”")
    seg.present = False
    seg.unstitch_count += 1
    seg.removed_reason = "accidental" if accidental else ("wrong" if seg.wrong else "blocking")
    return f"已拆 {code}（{seg.color}）"


def restore_segment(analysis: "Analysis", code: str) -> str:
    """Validate and apply one restore (in target / original colour)."""
    seg = analysis.by_code.get(code)
    if seg is None:
        raise TransitionError(f"没有编号为 {code} 的线")
    if seg.present:
        raise TransitionError(f"{code} 还在位，无需补回")
    if seg.unstitch_count == 0:
        raise TransitionError(f"{code} 没有拆线记录，不能凭空补线")
    uppers = analysis.present_uppers(seg.id)
    if uppers:
        names = "、".join(s.code for s in uppers)
        raise TransitionError(f"{code} 上面还压着 {names}，上层在位不能补下层")
    missing = analysis.restore_missing_lowers(seg)
    if missing:
        names = "、".join(s.code for s in missing)
        raise TransitionError(f"补 {code} 前需先确认原来的下层线已在位：{names} 尚未补回")
    pending = analysis.pending_wrong_below(seg.id)
    if pending:
        names = "、".join(s.code for s in pending)
        raise TransitionError(f"{code} 下面压着的 {names} 还是错色，需先返工下层")
    target = seg.target_color
    seg.present = True
    seg.current_color = target
    seg.reworked = int(bool(seg.wrong))
    seg.removed_reason = None
    return f"已补回 {code}（{target}）"
