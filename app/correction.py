"""Correction workflow for a mistaken operation record.

The master may select one operation-record entry that never really happened
(a mistaken 拆线 / 补线 / 误拆补记, e.g. an accidental press of the 拆补
button while the physical piece is untouched).  The correction review then:

1. lists the selected record (always voided) and every later record that loses
   its premise;
2. re-checks the later records **in original order** by replaying the whole
   current-panel event stream from the panel's immutable definition;
3. classifies each record as ``target`` / ``invalid`` (this correction also
   voids it) / ``valid`` (registration kept) / ``voided`` (already voided by an
   earlier correction) / ``meta`` (import or correction bookkeeping);
4. on confirm, recomputes under ``BEGIN IMMEDIATE`` and compares a fingerprint
   of the void list.  A changed list makes the route show the new list without
   touching the ledger; an unchanged list is applied together with any newly
   added still-valid registrations.

The original event rows are never deleted: they are flagged ``voided`` and
linked to a ``corrections`` row, and the segment ledger is rebuilt from the
replayed surviving stream so presence / current colour / unstitch count /
remaining steps all move together.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .database import ActionError, analysis_for, now_iso, transaction
from .rework import (
    Analysis,
    RawSegment,
    TransitionError,
    build_analysis,
    restore_segment,
    unstitch_segment,
)

VERDICT_TARGET = "target"
VERDICT_VALID = "valid"
VERDICT_INVALID = "invalid"
VERDICT_VOIDED = "voided"
VERDICT_META = "meta"

ACTION_LABELS: Dict[str, str] = {
    "unstitch": "拆线",
    "restore": "补线",
    "record-accidental": "误拆补记",
    "correct": "更正",
    "import": "录入",
}

CORRECTABLE_ACTIONS = ("unstitch", "restore")


@dataclass
class ReviewItem:
    """One record shown in the ordered correction checklist."""

    event_id: int
    ts: str
    action: str
    code: str
    detail: str
    mode: Optional[str]
    verdict: str
    reason: str = ""


@dataclass
class LedgerDiff:
    """One segment whose mutable ledger fields change under the correction."""

    code: str
    color: str
    before: Dict[str, object]
    after: Dict[str, object]


@dataclass
class CorrectionPlan:
    target_id: int
    target: Optional[Dict[str, object]] = None
    blocked: bool = False
    block_reason: str = ""
    items: List[ReviewItem] = field(default_factory=list)
    void_ids: List[int] = field(default_factory=list)
    fingerprint: str = ""
    result: Optional[Analysis] = None
    live: Optional[Analysis] = None
    diffs: List[LedgerDiff] = field(default_factory=list)
    counts: Dict[str, int] = field(
        default_factory=lambda: {
            VERDICT_TARGET: 0,
            VERDICT_VALID: 0,
            VERDICT_INVALID: 0,
            VERDICT_VOIDED: 0,
            VERDICT_META: 0,
        }
    )

    @property
    def cascade_count(self) -> int:
        return max(0, len(self.void_ids) - 1)


def load_definition_records(conn: sqlite3.Connection) -> List[RawSegment]:
    """Load the immutable panel definition (codes/colours/cover edges).

    Mutable progress columns are deliberately reset to the fresh-import
    defaults: a panel replacement always writes brand-new rows, so the current
    panel's starting ledger is always "everything in place, never cut".
    """
    rows = conn.execute(
        "SELECT id, code, color, new_color, wrong FROM segments ORDER BY id"
    ).fetchall()
    cover_rows = conn.execute("SELECT seg_id, lower_id FROM covers").fetchall()
    code_by_id = {row["id"]: row["code"] for row in rows}
    covers_by_seg: Dict[int, List[str]] = {row["id"]: [] for row in rows}
    for cover in cover_rows:
        covers_by_seg.setdefault(cover["seg_id"], []).append(
            code_by_id[cover["lower_id"]]
        )
    return [
        RawSegment(
            code=row["code"],
            color=row["color"],
            covers_codes=covers_by_seg.get(row["id"], []),
            wrong=bool(row["wrong"]),
            new_color=row["new_color"],
            id=row["id"],
        )
        for row in rows
    ]


def event_mode(event: sqlite3.Row) -> str:
    """Return the replay mode, backfilling rows written before ``mode`` existed."""
    keys = event.keys()
    if "mode" in keys and event["mode"]:
        return str(event["mode"])
    if event["action"] == "restore":
        return "restore"
    if event["action"] == "unstitch":
        return "accidental" if (event["detail"] or "").startswith("误拆：") else "planned"
    return "meta"


def void_fingerprint(void_ids: List[int]) -> str:
    """Signature of exactly the list of records this correction will void.

    Newly added *still-valid* registrations are not part of the list and must
    not change the fingerprint, so an unchanged list still confirms and keeps
    them; a newly added record that loses its premise joins the list and trips
    the mismatch path.
    """
    raw = "v1:" + ",".join(str(eid) for eid in void_ids)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def plan_correction(conn: sqlite3.Connection, target_id: int) -> CorrectionPlan:
    """Compute the review plan for ``target_id`` against the latest records.

    Pure read-only planning (apart from the caller's transaction context).
    """
    plan = CorrectionPlan(target_id=target_id)
    target = conn.execute("SELECT * FROM events WHERE id = ?", (target_id,)).fetchone()
    if target is None:
        plan.blocked = True
        plan.block_reason = f"操作记录 #{target_id} 不存在，无法更正。"
        return plan
    plan.target = dict(target)

    # Panel generation: an import replaces the whole piece and appends an
    # 'import' event.  Records at or before the latest import belong to a
    # previous panel ("已换片").
    last_import = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM events WHERE action = 'import'"
    ).fetchone()[0]

    if target["action"] == "import" or target["id"] <= last_import:
        plan.blocked = True
        plan.block_reason = (
            "所选记录属于重新录入前的旧绣片（之后已换片），不能在当前绣片上更正；"
            "请在当前绣片的操作记录中选择一笔拆线、补线或误拆补记。"
        )
        return plan

    if target["voided"]:
        cid = target["correction_id"]
        if cid:
            plan.block_reason = (
                f"记录 #{target_id}（{ACTION_LABELS.get(target['action'], target['action'])}"
                f" {target['code']}）已在更正单 #{cid} 中作废并留查，不能重复更正。"
            )
        else:
            plan.block_reason = f"记录 #{target_id} 已作废，不能重复更正。"
        plan.blocked = True
        return plan

    if target["action"] not in CORRECTABLE_ACTIONS:
        plan.blocked = True
        plan.block_reason = (
            f"只有实际未做的拆线、补线或误拆补记可以更正；这笔是"
            f"“{ACTION_LABELS.get(target['action'], target['action'])}”记录。"
        )
        return plan

    definitions = load_definition_records(conn)
    replay, errors = build_analysis(definitions)
    if errors:
        plan.blocked = True
        plan.block_reason = "当前线片数据异常，无法按顺序核对：" + "；".join(errors)
        return plan

    events = conn.execute("SELECT * FROM events ORDER BY id ASC").fetchall()
    for event in events:
        if event["id"] <= last_import:
            continue  # previous panel's stream

        verdict: Optional[str] = None
        reason = ""

        if event["voided"]:
            verdict = VERDICT_VOIDED
        elif event["action"] in ("import", "correct"):
            verdict = VERDICT_META
        elif event["id"] == target_id:
            # The selected record is voided by this correction: skip it in the
            # replay so the ledger is reconstructed without its effect.
            verdict = VERDICT_TARGET
            plan.void_ids.append(event["id"])
        else:
            mode = event_mode(event)
            try:
                if event["action"] == "unstitch":
                    unstitch_segment(
                        replay, event["code"], accidental=(mode == "accidental")
                    )
                elif event["action"] == "restore":
                    restore_segment(replay, event["code"])
                else:
                    verdict = VERDICT_META
            except TransitionError as exc:
                reason = str(exc)
                if event["id"] < target_id:
                    # A pre-target basis record no longer replays: the stream
                    # itself is inconsistent; refuse rather than rebuild.
                    plan.blocked = True
                    plan.block_reason = (
                        f"目标记录之前的 #{event['id']}（{event['action']} "
                        f"{event['code']}）按原顺序核对不成立：{reason}。"
                        "请先核对更早的更正。"
                    )
                    return plan
                verdict = VERDICT_INVALID
                plan.void_ids.append(event["id"])
            else:
                if verdict is None:
                    verdict = VERDICT_VALID

        if event["id"] >= target_id:
            plan.items.append(
                ReviewItem(
                    event_id=event["id"],
                    ts=event["ts"],
                    action=event["action"],
                    code=event["code"],
                    detail=event["detail"],
                    mode=event_mode(event),
                    verdict=verdict or VERDICT_META,
                    reason=reason,
                )
            )
            plan.counts[verdict or VERDICT_META] += 1

    plan.result = replay
    plan.fingerprint = void_fingerprint(plan.void_ids)

    # Before/after ledger differences for the preview table.  The live analysis
    # reads the current (not yet corrected) ledger.
    live, live_errors = analysis_for(conn)
    if not live_errors:
        plan.live = live
        for code, after in replay.by_code.items():
            before_seg = live.by_code.get(code)
            before: Dict[str, object] = {
                "present": before_seg.present if before_seg else True,
                "count": before_seg.unstitch_count if before_seg else 0,
                "color": before_seg.current_color if before_seg else after.color,
                "reason": before_seg.removed_reason if before_seg else None,
            }
            after_state: Dict[str, object] = {
                "present": after.present,
                "count": after.unstitch_count,
                "color": after.current_color,
                "reason": after.removed_reason,
            }
            if before != after_state:
                plan.diffs.append(
                    LedgerDiff(code=code, color=after.color, before=before, after=after_state)
                )
    return plan


def correction_summary(plan: CorrectionPlan) -> str:
    target = plan.target or {}
    tlabel = ACTION_LABELS.get(str(target.get("action", "")), str(target.get("action", "")))
    void_desc = "、".join(f"#{eid}" for eid in plan.void_ids)
    return (
        f"更正作废记录 {void_desc}（选定 #{plan.target_id} {tlabel} "
        f"{target.get('code', '-')}，实物未做）；原记录留查标作废，"
        "线段在位/颜色/拆线次数/余下步骤已按剩余登记重建"
    )


def _rebuild_segments(conn: sqlite3.Connection, analysis: Analysis) -> None:
    """Write the replayed ledger back to the mutable segment columns."""
    for seg in analysis.segments.values():
        conn.execute(
            "UPDATE segments SET present = ?, unstitch_count = ?, reworked = ?,"
            " current_color = ?, removed_reason = ? WHERE id = ?",
            (
                int(seg.present),
                seg.unstitch_count,
                int(seg.reworked),
                seg.current_color,
                seg.removed_reason,
                seg.id,
            ),
        )


def apply_correction(
    conn: sqlite3.Connection, target_id: int, submitted_fingerprint: str
) -> Tuple[str, CorrectionPlan, Optional[str]]:
    """Confirm a correction.

    Runs in one ``BEGIN IMMEDIATE`` transaction so the latest records are
    re-read under the write lock.  Returns ``("changed", plan, None)`` when
    the latest void list differs from the preview fingerprint (nothing is
    written), or ``("applied", plan, summary)`` after the correction is durable.
    Any error rolls the whole transaction back and leaves the original ledger.
    """
    with transaction(conn):
        plan = plan_correction(conn, target_id)
        if plan.blocked:
            raise ActionError(plan.block_reason)
        if not submitted_fingerprint or plan.fingerprint != submitted_fingerprint:
            return ("changed", plan, None)

        ts = now_iso()
        summary = correction_summary(plan)
        cursor = conn.execute(
            "INSERT INTO corrections"
            " (created_at, target_event_id, fingerprint, voided_event_ids, summary)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                ts,
                target_id,
                plan.fingerprint,
                json.dumps(plan.void_ids),
                summary,
            ),
        )
        correction_id = cursor.lastrowid
        for event_id in plan.void_ids:
            conn.execute(
                "UPDATE events SET voided = 1, voided_at = ?, correction_id = ?"
                " WHERE id = ?",
                (ts, correction_id, event_id),
            )
        target = plan.target or {}
        conn.execute(
            "INSERT INTO events (ts, action, code, detail, mode)"
            " VALUES (?, 'correct', ?, ?, 'correct')",
            (ts, str(target.get("code", "-")), summary),
        )
        _rebuild_segments(conn, plan.result)  # type: ignore[arg-type]
        return ("applied", plan, summary)
