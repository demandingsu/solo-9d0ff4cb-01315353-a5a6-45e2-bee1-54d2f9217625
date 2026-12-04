"""Tests for the mistaken-record correction (void + ordered replay rebuild)."""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, correction as corr
from app import database as db

PANEL = """\
A | 朱红 | D | 靛蓝
B | 明黄 | |
C | 草绿 | D | 玫红
D | 月白 | E |
E | 墨黑 | F | 靛蓝
F | 杏黄 | |
G | 绛紫 | A C |
"""


class CorrectionServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "correction.db")
        db.init_db(self.path, seed=False)
        self.conn = db.connect(self.path)
        count, errors, _ = db.replace_panel(self.conn, PANEL)
        self.assertEqual((count, errors), (7, []))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def event_id(self, code, action="unstitch", detail_prefix=None):
        sql = "SELECT id FROM events WHERE code = ? AND action = ?"
        params = [code, action]
        if detail_prefix:
            sql += " AND detail LIKE ?"
            params.append(detail_prefix + "%")
        row = self.conn.execute(sql, params).fetchone()
        self.assertIsNotNone(row, f"event {action} {code} not found")
        return row["id"]

    def seg(self, code):
        return self.conn.execute(
            "SELECT * FROM segments WHERE code = ?", (code,)
        ).fetchone()

    def apply(self, target_id, fp=None):
        plan = corr.plan_correction(self.conn, target_id)
        self.assertFalse(plan.blocked, plan.block_reason)
        if fp is None:
            fp = plan.fingerprint
        return corr.apply_correction(self.conn, target_id, fp), plan

    # ------------------------------------------------------------- core cases
    def test_void_mistaken_upper_unstitch_restores_ledger(self):
        # The master accidentally pressed the top-layer 拆 G button; nothing
        # physically moved.  That single record is the whole correction.
        msg = db.unstitch(self.conn, "G")
        self.assertIn("已拆 G", msg)
        gid = self.event_id("G")
        self.assertEqual(self.seg("G")["present"], 0)
        self.assertEqual(self.seg("G")["unstitch_count"], 1)

        outcome, plan = self.apply(gid)
        self.assertEqual(outcome[0], "applied")
        self.assertEqual(plan.void_ids, [gid])
        self.assertEqual(plan.cascade_count, 0)

        g = self.seg("G")
        self.assertEqual(g["present"], 1)
        self.assertEqual(g["unstitch_count"], 0)
        self.assertEqual(g["current_color"], "绛紫")
        self.assertIsNone(g["removed_reason"])

        ev = self.conn.execute("SELECT * FROM events WHERE id = ?", (gid,)).fetchone()
        self.assertEqual(ev["voided"], 1)
        self.assertIsNotNone(ev["voided_at"])
        self.assertIsNotNone(ev["correction_id"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0], 1
        )
        correct = self.conn.execute(
            "SELECT * FROM events WHERE action = 'correct' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertIn(f"#{gid}", correct["detail"])

        analysis, errors = db.analysis_for(self.conn)
        self.assertEqual(errors, [])
        progress = analysis.progress()
        self.assertEqual(progress["steps_left"], 5)
        self.assertEqual(progress["unstitch_left"], 5)
        self.assertEqual(progress["restore_left"], 0)

    def test_cascade_voids_later_records_that_lose_their_premise(self):
        # After the fake G cut the workflow proceeded on the false premise and
        # A was cut too.  Voiding G makes A's cut invalid in ordered replay.
        db.unstitch(self.conn, "G")
        db.unstitch(self.conn, "A")
        gid = self.event_id("G")
        aid = self.event_id("A")

        plan = corr.plan_correction(self.conn, gid)
        self.assertEqual(plan.void_ids, [gid, aid])
        verdicts = {it.event_id: it.verdict for it in plan.items}
        self.assertEqual(verdicts[gid], corr.VERDICT_TARGET)
        self.assertEqual(verdicts[aid], corr.VERDICT_INVALID)
        a_item = next(it for it in plan.items if it.event_id == aid)
        self.assertIn("G", a_item.reason)

        outcome, _ = self.apply(gid, plan.fingerprint)
        self.assertEqual(outcome[0], "applied")
        for code in ("G", "A"):
            row = self.seg(code)
            self.assertEqual(row["present"], 1, code)
            self.assertEqual(row["unstitch_count"], 0, code)
        self.assertEqual(self.seg("A")["current_color"], "朱红")
        # The original rows are retained and both flagged.
        for eid in (gid, aid):
            self.assertEqual(
                self.conn.execute(
                    "SELECT voided FROM events WHERE id = ?", (eid,)
                ).fetchone()["voided"],
                1,
            )

    def test_independent_interleaved_registrations_are_kept(self):
        # Review preview is open; another page registers a real accidental cut
        # of exposed B and then really restores it.  The void list stays the
        # same, so confirmation proceeds and both B registrations survive.
        db.unstitch(self.conn, "G")
        gid = self.event_id("G")
        plan1 = corr.plan_correction(self.conn, gid)
        self.assertEqual(plan1.void_ids, [gid])
        fp1 = plan1.fingerprint

        db.unstitch(self.conn, "B", accidental=True)
        bid_cut = self.event_id("B", detail_prefix="误拆")
        db.restore(self.conn, "B")
        bid_restore = self.event_id("B", action="restore")

        plan2 = corr.plan_correction(self.conn, gid)
        self.assertEqual(plan2.void_ids, [gid])
        self.assertEqual(plan2.fingerprint, fp1)
        verdicts = {it.event_id: it.verdict for it in plan2.items}
        self.assertEqual(verdicts[bid_cut], corr.VERDICT_VALID)
        self.assertEqual(verdicts[bid_restore], corr.VERDICT_VALID)

        outcome, _ = self.apply(gid, fp1)
        self.assertEqual(outcome[0], "applied")
        self.assertEqual(self.seg("G")["present"], 1)
        self.assertEqual(self.seg("G")["unstitch_count"], 0)
        b = self.seg("B")
        self.assertEqual(b["present"], 1)
        self.assertEqual(b["current_color"], "明黄")
        # The accidental cut really happened and was restored: count stays 1.
        self.assertEqual(b["unstitch_count"], 1)
        self.assertIsNone(b["removed_reason"])
        for eid in (bid_cut, bid_restore):
            self.assertEqual(
                self.conn.execute(
                    "SELECT voided FROM events WHERE id = ?", (eid,)
                ).fetchone()["voided"],
                0,
            )

    def test_stale_fingerprint_returns_changed_without_writing(self):
        db.unstitch(self.conn, "G")
        gid = self.event_id("G")
        fp1 = corr.plan_correction(self.conn, gid).fingerprint

        # Page B adds a dependent A cut after the preview was rendered.
        db.unstitch(self.conn, "A")
        aid = self.event_id("A")

        outcome = corr.apply_correction(self.conn, gid, fp1)
        self.assertEqual(outcome[0], "changed")
        changed_plan = outcome[1]
        self.assertEqual(changed_plan.void_ids, [gid, aid])

        # Nothing was written: no correction, no void flags, old ledger intact.
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0], 0
        )
        self.assertEqual(
            self.conn.execute("SELECT voided FROM events WHERE id = ?", (gid,)).fetchone()["voided"],
            0,
        )
        g = self.seg("G")
        self.assertEqual((g["present"], g["unstitch_count"]), (0, 1))

        # Re-check with the new fingerprint: the new list is confirmed.
        fp2 = changed_plan.fingerprint
        outcome2, _plan2, _summary2 = corr.apply_correction(self.conn, gid, fp2)
        self.assertEqual(outcome2, "applied")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0], 1
        )
        self.assertEqual(self.seg("G")["present"], 1)
        self.assertEqual(self.seg("A")["present"], 1)

    def test_already_voided_target_is_refused(self):
        db.unstitch(self.conn, "G")
        gid = self.event_id("G")
        self.apply(gid)

        plan = corr.plan_correction(self.conn, gid)
        self.assertTrue(plan.blocked)
        self.assertIn("已在更正单 #1 中作废", plan.block_reason)
        with self.assertRaises(db.ActionError):
            corr.apply_correction(self.conn, gid, "anything")

    def test_panel_replaced_after_record_is_refused(self):
        db.unstitch(self.conn, "G")
        gid = self.event_id("G")
        count, errors, _ = db.replace_panel(
            self.conn, "X | 红 | |\nY | 蓝 | X | 绿\n"
        )
        self.assertEqual((count, errors), (2, []))

        plan = corr.plan_correction(self.conn, gid)
        self.assertTrue(plan.blocked)
        self.assertIn("旧绣片", plan.block_reason)
        with self.assertRaises(db.ActionError):
            corr.apply_correction(self.conn, gid, plan.fingerprint)

    def test_correcting_a_restore_record_rolls_that_restore_back(self):
        # Run the whole planned flow, then correct the final “补 G” record as
        # a restore that was actually not done.
        for code in ("G", "A", "C", "D", "E"):
            db.unstitch(self.conn, code)
        for code in ("E", "D", "A", "C", "G"):
            db.restore(self.conn, code)
        gid_restore = self.event_id("G", action="restore")

        plan = corr.plan_correction(self.conn, gid_restore)
        self.assertEqual(plan.void_ids, [gid_restore])
        self.assertEqual(plan.items[0].verdict, corr.VERDICT_TARGET)
        # The preview diff shows G going from in-place back to removed.
        diff = next(d for d in plan.diffs if d.code == "G")
        self.assertTrue(diff.before["present"])
        self.assertFalse(diff.after["present"])
        self.assertEqual(diff.after["reason"], "blocking")

        outcome, _ = self.apply(gid_restore)
        self.assertEqual(outcome[0], "applied")
        g = self.seg("G")
        self.assertEqual(g["present"], 0)
        self.assertEqual(g["unstitch_count"], 1)
        self.assertEqual(
            db.analysis_for(self.conn)[0].progress()["restore_left"], 1
        )

    def test_correcting_accidental_registration_cascades_to_its_restore(self):
        db.unstitch(self.conn, "B", accidental=True)
        cut_id = self.event_id("B", detail_prefix="误拆")
        db.restore(self.conn, "B")
        restore_id = self.event_id("B", action="restore")

        plan = corr.plan_correction(self.conn, cut_id)
        # The accidental registration is the target; its later restore no
        # longer has a cut to undo and is judged invalid.
        self.assertEqual(plan.void_ids, [cut_id, restore_id])
        outcome, _ = self.apply(cut_id, plan.fingerprint)
        self.assertEqual(outcome[0], "applied")
        b = self.seg("B")
        self.assertEqual((b["present"], b["unstitch_count"]), (1, 0))
        self.assertEqual(b["current_color"], "明黄")

    def test_write_failure_rolls_back_original_accounts(self):
        db.unstitch(self.conn, "G")
        gid = self.event_id("G")
        fp = corr.plan_correction(self.conn, gid).fingerprint
        with mock.patch.object(
            corr, "_rebuild_segments", side_effect=RuntimeError("simulated disk failure")
        ):
            with self.assertRaises(RuntimeError):
                corr.apply_correction(self.conn, gid, fp)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0], 0
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT voided FROM events WHERE id = ?", (gid,)
            ).fetchone()["voided"],
            0,
        )
        g = self.seg("G")
        self.assertEqual((g["present"], g["unstitch_count"]), (0, 1))

    def test_history_view_marks_current_panel_records_correctable(self):
        db.unstitch(self.conn, "G")
        db.unstitch(self.conn, "B", accidental=True)
        view = db.history_view(self.conn)
        g_row = next(i for i in view if i["code"] == "G" and i["action"] == "unstitch")
        b_row = next(i for i in view if i["code"] == "B")
        self.assertTrue(g_row["correctable"])
        self.assertTrue(b_row["correctable"])
        # Import rows and correction rows are never offered as correction targets.
        count, _, _ = db.replace_panel(self.conn, "Z | 白 | |\n")
        self.assertEqual(count, 1)
        view2 = db.history_view(self.conn)
        imp = next(i for i in view2 if i["action"] == "import")
        self.assertFalse(imp["correctable"])
        old_rows = [i for i in view2 if i["code"] in ("G", "B")]
        self.assertTrue(old_rows)
        self.assertTrue(all(not i["correctable"] for i in old_rows))  # before import
        # The fresh panel has no action records yet, so nothing new is offered.
        self.assertFalse(any(i["correctable"] for i in view2 if i["id"] > imp["id"]))


class LegacyDatabaseMigrationTests(unittest.TestCase):
    """A database created by the first release (no void columns) must migrate
    and its existing current-panel records stay correctable."""

    def test_old_schema_migrates_and_correction_works(self):
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "legacy.db")
        legacy = sqlite3.connect(path)
        legacy.executescript(
            """
            CREATE TABLE segments (
                id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, color TEXT NOT NULL,
                new_color TEXT, wrong INTEGER NOT NULL DEFAULT 0, present INTEGER NOT NULL DEFAULT 1,
                unstitch_count INTEGER NOT NULL DEFAULT 0, reworked INTEGER NOT NULL DEFAULT 0,
                current_color TEXT, removed_reason TEXT
            );
            CREATE TABLE covers (
                seg_id INTEGER NOT NULL REFERENCES segments(id),
                lower_id INTEGER NOT NULL REFERENCES segments(id),
                PRIMARY KEY (seg_id, lower_id)
            );
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
                action TEXT NOT NULL, code TEXT NOT NULL, detail TEXT NOT NULL
            );
            """
        )
        records, errors = db.parse_import(PANEL)
        self.assertEqual(errors, [])
        db._write_records(legacy, records)
        legacy.execute(
            "INSERT INTO events (ts, action, code, detail) VALUES"
            " ('2026-01-01T00:00:00Z', 'unstitch', 'G', '拆线：绛紫')"
        )
        legacy.execute(
            "INSERT INTO events (ts, action, code, detail) VALUES"
            " ('2026-01-01T00:01:00Z', 'unstitch', 'B', '误拆：明黄')"
        )
        legacy.commit()
        legacy.close()

        db.init_db(path, seed=False)  # runs the migration
        conn = db.connect(path)
        try:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
            self.assertIn("voided", cols)
            self.assertIn("correction_id", cols)
            self.assertIn("mode", cols)
            modes = {
                r["code"]: r["mode"]
                for r in conn.execute("SELECT code, mode FROM events ORDER BY id")
            }
            self.assertEqual(modes["G"], "planned")
            self.assertEqual(modes["B"], "accidental")
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='corrections'"
                ).fetchone()
            )

            gid = conn.execute(
                "SELECT id FROM events WHERE code='G' AND action='unstitch'"
            ).fetchone()["id"]
            plan = corr.plan_correction(conn, gid)
            self.assertFalse(plan.blocked, plan.block_reason)
            outcome, _plan, _summary = corr.apply_correction(conn, gid, plan.fingerprint)
            self.assertEqual(outcome, "applied")
            g = conn.execute("SELECT * FROM segments WHERE code='G'").fetchone()
            self.assertEqual((g["present"], g["unstitch_count"], g["current_color"]), (1, 0, "绛紫"))
        finally:
            conn.close()
            tmp.cleanup()


class CorrectionRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "route.db")
        db.init_db(self.path, seed=False)
        self.conn = db.connect(self.path)
        db.replace_panel(self.conn, PANEL)
        self.conn.close()
        self.app = create_app(self.path, seed=False)
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()
        self.conn = db.connect(self.path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def gid(self):
        db.unstitch(self.conn, "G")
        return self.conn.execute(
            "SELECT id FROM events WHERE code='G' AND action='unstitch'"
        ).fetchone()["id"]

    def test_review_page_lists_plan_and_index_links(self):
        gid = self.gid()
        home = self.client.get("/").get_data(as_text=True)
        self.assertIn(f'href="/corrections/{gid}"', home)
        self.assertIn("更正此笔", home)

        page = self.client.get(f"/corrections/{gid}").get_data(as_text=True)
        self.assertIn("更正一笔实际没做的记录", page)
        self.assertIn("选定作废", page)
        self.assertIn('name="fingerprint"', page)
        self.assertIn("更正后账面预览", page)
        self.assertIn("将作废", page)

    def test_confirm_route_applies_and_marks_history(self):
        gid = self.gid()
        page = self.client.get(f"/corrections/{gid}").get_data(as_text=True)
        import re

        fp = re.search(r'name="fingerprint" value="([0-9a-f]+)"', page).group(1)
        resp = self.client.post(
            f"/corrections/{gid}/confirm", data={"fingerprint": fp}, follow_redirects=True
        )
        body = resp.get_data(as_text=True)
        self.assertIn("更正成功", body)
        self.assertIn("已作废", body)
        row = self.conn.execute("SELECT voided FROM events WHERE id=?", (gid,)).fetchone()
        self.assertEqual(row["voided"], 1)
        g = self.conn.execute("SELECT * FROM segments WHERE code='G'").fetchone()
        self.assertEqual((g["present"], g["unstitch_count"]), (1, 0))

    def test_stale_confirm_shows_new_list_then_confirms(self):
        gid = self.gid()
        fp1 = self.client.get(f"/corrections/{gid}").get_data(as_text=True)
        import re

        fp1 = re.search(r'name="fingerprint" value="([0-9a-f]+)"', fp1).group(1)
        # Another page cuts A while the review is open.
        db.unstitch(self.conn, "A")
        aid = self.conn.execute(
            "SELECT id FROM events WHERE code='A' AND action='unstitch'"
        ).fetchone()["id"]

        resp = self.client.post(
            f"/corrections/{gid}/confirm", data={"fingerprint": fp1}, follow_redirects=True
        )
        body = resp.get_data(as_text=True)
        self.assertIn("名单已按最新记录重新核对", body)
        self.assertIn(f"#{aid}</span>", body)  # the new cascade record is listed
        self.assertIn("失去前提", body)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0], 0
        )

        page2 = self.client.get(f"/corrections/{gid}").get_data(as_text=True)
        fp2 = re.search(r'name="fingerprint" value="([0-9a-f]+)"', page2).group(1)
        self.assertNotEqual(fp1, fp2)
        resp2 = self.client.post(
            f"/corrections/{gid}/confirm", data={"fingerprint": fp2}, follow_redirects=True
        )
        self.assertIn("更正成功", resp2.get_data(as_text=True))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0], 1
        )

    def test_review_already_voided_redirects_with_reason(self):
        gid = self.gid()
        page = self.client.get(f"/corrections/{gid}").get_data(as_text=True)
        import re

        fp = re.search(r'name="fingerprint" value="([0-9a-f]+)"', page).group(1)
        self.client.post(f"/corrections/{gid}/confirm", data={"fingerprint": fp})
        resp = self.client.get(f"/corrections/{gid}", follow_redirects=True)
        self.assertIn("已在更正单 #1 中作废", resp.get_data(as_text=True))

    def test_review_after_panel_switch_redirects_with_reason(self):
        gid = self.gid()
        resp = self.client.post(
            "/import", data={"panel": "Z | 白 | |\n"}, follow_redirects=False
        )
        self.assertEqual(resp.status_code, 302)
        page = self.client.get(f"/corrections/{gid}", follow_redirects=True)
        self.assertIn("旧绣片", page.get_data(as_text=True))

    def test_other_pages_keep_registering_during_review(self):
        # The review GET must not block normal POSTs on other tabs.
        gid = self.gid()
        review = self.client.get(f"/corrections/{gid}")
        self.assertEqual(review.status_code, 200)
        resp = self.client.post(
            "/record-accidental", data={"code": "B"}, follow_redirects=True
        )
        self.assertIn("已记为误拆", resp.get_data(as_text=True))
        # The preview plan recomputed later includes the new valid record.
        plan = corr.plan_correction(self.conn, gid)
        b_items = [it for it in plan.items if it.code == "B"]
        self.assertEqual(len(b_items), 1)
        self.assertEqual(b_items[0].verdict, corr.VERDICT_VALID)


if __name__ == "__main__":
    unittest.main()
