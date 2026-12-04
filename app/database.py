"""SQLite persistence for the rework panel.

Every mutation runs inside an IMMEDIATE transaction: the current panel is
re-read, validated by :mod:`app.rework`, then written back together with an
event row.  This keeps the web page and the SQLite file consistent even if
several workers act on it at once.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from typing import List, Sequence, Tuple

from .rework import Analysis, RawSegment, RecordError, build_analysis, parse_import

SCHEMA = """
CREATE TABLE IF NOT EXISTS segments (
    id             INTEGER PRIMARY KEY,
    code           TEXT NOT NULL UNIQUE,
    color          TEXT NOT NULL,
    new_color      TEXT,
    wrong          INTEGER NOT NULL DEFAULT 0,
    present        INTEGER NOT NULL DEFAULT 1,
    unstitch_count INTEGER NOT NULL DEFAULT 0,
    reworked       INTEGER NOT NULL DEFAULT 0,
    current_color  TEXT,
    removed_reason TEXT
);
CREATE TABLE IF NOT EXISTS covers (
    seg_id   INTEGER NOT NULL REFERENCES segments(id),
    lower_id INTEGER NOT NULL REFERENCES segments(id),
    PRIMARY KEY (seg_id, lower_id)
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    action  TEXT NOT NULL,
    code    TEXT NOT NULL,
    detail  TEXT NOT NULL
);
"""

DEMO_PANEL = """\
# 编号 | 原色 | 直接压住的线 | 换色（仅错线填）
A | 朱红 | D | 靛蓝
B | 明黄 | |
C | 草绿 | D | 玫红
D | 月白 | E |
E | 墨黑 | F | 靛蓝
F | 杏黄 | |
G | 绛紫 | A C |
"""

DEFAULT_DB = os.environ.get("REWORK_DB", "/data/rework.db")


class ActionError(Exception):
    """User-visible refusal of an action."""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db(path: str, seed: bool = True) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        if seed and conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 0:
            records, errors = parse_import(DEMO_PANEL)
            if errors:
                raise RuntimeError("示例数据无法解析：" + "；".join(errors))
            with transaction(conn):
                _write_records(conn, records)
    finally:
        conn.close()


class transaction:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False


def _write_records(conn: sqlite3.Connection, records: Sequence[RawSegment]) -> None:
    """Replace the whole panel with ``records`` (fresh progress)."""
    conn.execute("DELETE FROM covers")
    conn.execute("DELETE FROM segments")
    for idx, rec in enumerate(records, start=1):
        conn.execute(
            "INSERT INTO segments (id, code, color, new_color, wrong, present,"
            " unstitch_count, reworked, current_color, removed_reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                idx,
                rec.code,
                rec.color,
                rec.new_color,
                int(rec.wrong),
                int(rec.present),
                rec.unstitch_count,
                int(rec.reworked),
                rec.current_color or rec.color,
                rec.removed_reason,
            ),
        )
    ids = {rec.code: idx for idx, rec in enumerate(records, start=1)}
    for rec in records:
        for cover in rec.covers_codes:
            conn.execute(
                "INSERT INTO covers (seg_id, lower_id) VALUES (?, ?)",
                (ids[rec.code], ids[cover]),
            )


def replace_panel(conn: sqlite3.Connection, text: str) -> Tuple[int, List[str], List[str]]:
    """Parse and store an imported panel. Returns (count, errors, warnings)."""
    records, errors = parse_import(text)
    if errors:
        return 0, errors, []
    if not records:
        return 0, ["没有可导入的线片"], []
    analysis, errors = build_analysis(records)
    if errors:
        return 0, errors, []
    warnings: List[str] = []
    if conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]:
        warnings.append("已用新录入替换原有线片，所有返工进度已清零")
    with transaction(conn):
        _write_records(conn, records)
        conn.execute(
            "INSERT INTO events (ts, action, code, detail) VALUES (?, ?, ?, ?)",
            (now_iso(), "import", "-", f"导入 {len(records)} 段线"),
        )
    return len(records), [], warnings


def load_records(conn: sqlite3.Connection) -> List[RawSegment]:
    rows = conn.execute("SELECT * FROM segments ORDER BY id").fetchall()
    cover_rows = conn.execute("SELECT seg_id, lower_id FROM covers").fetchall()
    covers_by_seg = {row["id"]: [] for row in rows}
    code_by_id = {row["id"]: row["code"] for row in rows}
    for cover in cover_rows:
        covers_by_seg.setdefault(cover["seg_id"], []).append(code_by_id[cover["lower_id"]])
    records: List[RawSegment] = []
    for row in rows:
        records.append(
            RawSegment(
                code=row["code"],
                color=row["color"],
                covers_codes=covers_by_seg.get(row["id"], []),
                wrong=bool(row["wrong"]),
                new_color=row["new_color"],
                id=row["id"],
                present=bool(row["present"]),
                unstitch_count=row["unstitch_count"],
                reworked=bool(row["reworked"]),
                current_color=row["current_color"],
                removed_reason=row["removed_reason"],
            )
        )
    return records


def analysis_for(conn: sqlite3.Connection) -> Tuple[Analysis, List[str]]:
    return build_analysis(load_records(conn))


def _event(conn: sqlite3.Connection, action: str, code: str, detail: str) -> None:
    conn.execute(
        "INSERT INTO events (ts, action, code, detail) VALUES (?, ?, ?, ?)",
        (now_iso(), action, code, detail),
    )


def unstitch(conn: sqlite3.Connection, code: str, accidental: bool = False) -> str:
    """Cut one segment out. Planned cuts must be needed; accidental cuts are
    allowed on any exposed, untouched good segment and are restored as such."""
    with transaction(conn):
        analysis, errors = analysis_for(conn)
        if errors:
            raise ActionError("线片数据异常：" + "；".join(errors))
        seg = analysis.by_code.get(code)
        if seg is None:
            raise ActionError(f"没有编号为 {code} 的线")
        if not seg.present:
            raise ActionError(f"{code} 已经拆下，等待补回")
        if seg.unstitch_count > 0:
            raise ActionError(f"{code} 已经拆过一次，每段线最多拆一次")
        if analysis.present_uppers(seg.id):
            names = "、".join(s.code for s in analysis.present_uppers(seg.id))
            raise ActionError(f"{code} 上面还压着 {names}，先拆上层")
        if accidental:
            if seg.wrong:
                raise ActionError(f"{code} 是错线，请按返工步骤拆，不能记为误拆好线")
            if analysis.blocks_pending_wrong(seg):
                raise ActionError(f"{code} 正挡着待返工错线，属于必要拆线，按步骤拆即可")
        else:
            if seg.wrong:
                if not analysis.is_wrong_pending(seg):
                    raise ActionError(f"{code} 的错线已经返工，无需再拆")
            elif not analysis.blocks_pending_wrong(seg):
                raise ActionError(f"{code} 是好线且没有挡住返工，不应拆；若已误拆请用“补记误拆”")
        conn.execute(
            "UPDATE segments SET present = 0, unstitch_count = unstitch_count + 1,"
            " removed_reason = ? WHERE id = ?",
            ("accidental" if accidental else ("wrong" if seg.wrong else "blocking"), seg.id),
        )
        reason = "误拆" if accidental else "拆线"
        _event(conn, "unstitch", code, f"{reason}：{seg.color}")
        return f"已拆 {code}（{seg.color}）"


def restore(conn: sqlite3.Connection, code: str) -> str:
    """Put a removed segment back in its target colour."""
    with transaction(conn):
        analysis, errors = analysis_for(conn)
        if errors:
            raise ActionError("线片数据异常：" + "；".join(errors))
        seg = analysis.by_code.get(code)
        if seg is None:
            raise ActionError(f"没有编号为 {code} 的线")
        if seg.present:
            raise ActionError(f"{code} 还在位，无需补回")
        if seg.unstitch_count == 0:
            raise ActionError(f"{code} 没有拆线记录，不能凭空补线")
        uppers = analysis.present_uppers(seg.id)
        if uppers:
            names = "、".join(s.code for s in uppers)
            raise ActionError(f"{code} 上面还压着 {names}，上层在位不能补下层")
        missing = analysis.restore_missing_lowers(seg)
        if missing:
            names = "、".join(s.code for s in missing)
            raise ActionError(f"补 {code} 前需先确认原来的下层线已在位：{names} 尚未补回")
        pending = analysis.pending_wrong_below(seg.id)
        if pending:
            names = "、".join(s.code for s in pending)
            raise ActionError(f"{code} 下面压着的 {names} 还是错色，需先返工下层")
        target = seg.target_color
        conn.execute(
            "UPDATE segments SET present = 1, current_color = ?, reworked = ?,"
            " removed_reason = NULL WHERE id = ?",
            (target, int(bool(seg.wrong)), seg.id),
        )
        if seg.wrong:
            detail = f"补回错线 {code}：{seg.color} → {target}"
        elif seg.removed_reason == "accidental":
            detail = f"误拆好线补回：{target}"
        else:
            detail = f"好线补回：{target}"
        _event(conn, "restore", code, detail)
        return f"已补回 {code}（{target}）"


def events(conn: sqlite3.Connection, limit: int = 30) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
