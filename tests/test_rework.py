import os
import tempfile
import unittest

import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app
from app import database as db
from app.rework import build_analysis, parse_import

# G presses on both wrong lines A and C, so it is the shared upper that must
# be cut exactly once.  E is a second wrong line deeper down; D is a good line
# that blocks E.  B is a good, exposed, non-blocking line.
SHARED_UPPER = """\
A | 朱红 | D | 靛蓝
B | 明黄 | |
C | 草绿 | D | 玫红
D | 月白 | E |
E | 墨黑 | F | 靛蓝
F | 杏黄 | |
G | 绛紫 | A C |
"""


def analysis_of(text):
    records, errors = parse_import(text)
    assert not errors, errors
    analysis, errors = build_analysis(records)
    assert not errors, errors
    return analysis


class GraphTests(unittest.TestCase):
    def test_wrong_and_blocking_set(self):
        a = analysis_of(SHARED_UPPER)
        needed = [s.seg.code for s in a.unstitch_steps()]
        self.assertEqual(sorted(needed), ["A", "C", "D", "E", "G"])
        self.assertNotIn("B", needed)
        self.assertNotIn("F", needed)

    def test_shared_upper_appears_once(self):
        a = analysis_of(SHARED_UPPER)
        g_steps = [s for s in a.unstitch_steps() if s.seg.code == "G"]
        self.assertEqual(len(g_steps), 1)
        self.assertTrue(g_steps[0].available)
        for code in ("A", "C"):
            step = next(s for s in a.unstitch_steps() if s.seg.code == code)
            self.assertFalse(step.available)
            self.assertEqual(step.blockers, ["G"])

    def test_restore_order_bottom_up(self):
        a = analysis_of(SHARED_UPPER)
        # Simulate everything cut: E must come back before D, D before A/C,
        # A/C before G.
        for code in ("G", "A", "C", "D", "E"):
            a.by_code[code].present = False
            a.by_code[code].unstitch_count = 1
        steps = a.restore_steps()
        self.assertEqual([s.seg.code for s in steps], ["E", "D", "C", "A", "G"])
        self.assertTrue(steps[0].available)  # E's lower F is in place
        d_step = next(s for s in steps if s.seg.code == "D")
        self.assertEqual(d_step.missing_lowers, ["E"])

    def test_cycle_rejected(self):
        records, errors = parse_import("A | 红 | B |\nB | 蓝 | A |\n")
        self.assertEqual(errors, [])
        a, errors = build_analysis(records)
        self.assertIsNone(a)
        self.assertTrue(any("环" in e for e in errors))

    def test_unknown_cover_rejected(self):
        records, errors = parse_import("A | 红 | B |\n")
        a, errors = build_analysis(records)
        self.assertIsNone(a)
        self.assertTrue(any("未录入" in e for e in errors))

    def test_fourth_field_marks_wrong(self):
        records, _ = parse_import("A | 红 | | 靛蓝\nB | 蓝 | A |\n")
        self.assertTrue(records[0].wrong)
        self.assertEqual(records[0].new_color, "靛蓝")
        self.assertFalse(records[1].wrong)

    def test_duplicate_code_rejected(self):
        records, errors = parse_import("A | 红 | |\nA | 蓝 | |\n")
        a, errors = build_analysis(records)
        self.assertIsNone(a)
        self.assertTrue(any("重复" in e for e in errors))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "test.db")
        db.init_db(self.path, seed=False)
        self.conn = db.connect(self.path)
        count, errors, _ = db.replace_panel(self.conn, SHARED_UPPER)
        self.assertEqual((count, errors), (7, []))
        self.app = create_app(self.path, seed=False)
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def codes_available(self, kind="restore"):
        a, errors = db.analysis_for(self.conn)
        self.assertEqual(errors, [])
        steps = a.unstitch_steps() if kind == "unstitch" else a.restore_steps()
        return [s.seg.code for s in steps if s.available]

    def test_shared_upper_full_flow(self):
        # G is the only immediately available cut; E is blocked by D.
        self.assertEqual(self.codes_available("unstitch"), ["G"])

        db.unstitch(self.conn, "G")
        with self.assertRaises(db.ActionError):
            db.unstitch(self.conn, "G")
        # G exposed A and C; D still blocks E.
        self.assertEqual(sorted(self.codes_available("unstitch")), ["A", "C"])
        with self.assertRaises(db.ActionError):
            db.unstitch(self.conn, "E")

        db.unstitch(self.conn, "A")
        db.unstitch(self.conn, "C")
        self.assertEqual(self.codes_available("unstitch"), ["D"])
        db.unstitch(self.conn, "D")
        self.assertEqual(self.codes_available("unstitch"), ["E"])
        db.unstitch(self.conn, "E")

        # Restore: E needs F (present), D needs E back, A/C need D back,
        # G needs A and C back.
        self.assertEqual(self.codes_available("restore"), ["E"])
        with self.assertRaises(db.ActionError) as ctx:
            db.restore(self.conn, "D")
        self.assertIn("E", str(ctx.exception))
        db.restore(self.conn, "E")
        self.assertEqual(self.codes_available("restore"), ["D"])
        db.restore(self.conn, "D")
        self.assertEqual(sorted(self.codes_available("restore")), ["A", "C"])
        db.restore(self.conn, "A")
        db.restore(self.conn, "C")
        self.assertEqual(self.codes_available("restore"), ["G"])

        # G's lower wrong lines are now reworked, but G was already cut once.
        with self.assertRaises(db.ActionError):
            db.unstitch(self.conn, "G")
        db.restore(self.conn, "G")

        a, errors = db.analysis_for(self.conn)
        self.assertEqual(errors, [])
        progress = a.progress()
        self.assertEqual(progress["steps_left"], 0)
        self.assertEqual(progress["wrong_done"], 3)
        self.assertEqual(progress["wrong"], 3)
        for seg in a.segments.values():
            self.assertTrue(seg.present)
        self.assertEqual(a.by_code["A"].current_color, "靛蓝")
        self.assertEqual(a.by_code["C"].current_color, "玫红")
        self.assertEqual(a.by_code["E"].current_color, "靛蓝")
        self.assertEqual(a.by_code["G"].current_color, "绛紫")

    def test_cannot_restore_while_lower_wrong_unreworked(self):
        # Restoring A now would only force a second cut later: E is still
        # wrong underneath the chain A > D > E, so A must stay out.
        db.unstitch(self.conn, "G")
        db.unstitch(self.conn, "A")
        with self.assertRaises(db.ActionError) as ctx:
            db.restore(self.conn, "A")
        self.assertIn("返工下层", str(ctx.exception))

        # "Upper still in place" is a safety net for states that legal actions
        # cannot reach; craft it directly to prove the guard works.
        db.unstitch(self.conn, "C")
        db.unstitch(self.conn, "D")
        db.unstitch(self.conn, "E")
        db.restore(self.conn, "E")
        db.restore(self.conn, "D")
        db.restore(self.conn, "A")
        db.restore(self.conn, "C")
        self.conn.execute(
            "UPDATE segments SET present = 1, unstitch_count = 1 WHERE code = 'G'"
        )
        with self.assertRaises(db.ActionError) as ctx:
            db.restore(self.conn, "G")
        self.assertIn("还在位", str(ctx.exception))

    def test_accidental_log_and_original_colour_restore(self):
        a, _ = db.analysis_for(self.conn)
        self.assertIn("B", [s.code for s in a.exposed_good()])
        # B is exposed but good, so a normal cut is refused.
        with self.assertRaises(db.ActionError):
            db.unstitch(self.conn, "B")
        # D is good but blocks E, so it is a necessary cut; logging it as
        # accidental is refused.  (It is also still pressed by A, C and G,
        # so first expose it.)
        with self.assertRaises(db.ActionError):
            db.unstitch(self.conn, "D", accidental=True)
        for code in ("G", "A", "C"):
            db.unstitch(self.conn, code)
        with self.assertRaises(db.ActionError) as ctx:
            db.unstitch(self.conn, "D", accidental=True)
        self.assertIn("必要拆线", str(ctx.exception))

        db.unstitch(self.conn, "B", accidental=True)
        row = self.conn.execute("SELECT * FROM segments WHERE code='B'").fetchone()
        self.assertEqual(row["present"], 0)
        self.assertEqual(row["removed_reason"], "accidental")
        self.assertEqual(row["unstitch_count"], 1)
        self.assertEqual(self.codes_available("unstitch").count("B"), 0)

        msg = db.restore(self.conn, "B")
        self.assertIn("明黄", msg)
        row = self.conn.execute("SELECT * FROM segments WHERE code='B'").fetchone()
        self.assertEqual(row["present"], 1)
        self.assertEqual(row["current_color"], "明黄")
        self.assertEqual(row["unstitch_count"], 1)
        with self.assertRaises(db.ActionError):
            db.unstitch(self.conn, "B", accidental=True)  # at most once

    def test_refresh_keeps_progress(self):
        db.unstitch(self.conn, "G")
        db.unstitch(self.conn, "A")
        self.conn.close()
        self.conn = db.connect(self.path)
        a, errors = db.analysis_for(self.conn)
        self.assertEqual(errors, [])
        self.assertFalse(a.by_code["G"].present)
        self.assertEqual(a.by_code["G"].unstitch_count, 1)
        self.assertEqual(a.by_code["A"].removed_reason, "wrong")
        self.assertEqual(sorted(self.codes_available("unstitch")), ["C"])

    def test_page_and_routes(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("余下步骤", page)
        self.assertIn('value="G"', page)
        self.assertNotIn("已拆 G", page)

        resp = self.client.post("/unstitch", data={"code": "A"}, follow_redirects=True)
        self.assertIn("先拆上层", resp.get_data(as_text=True))
        resp = self.client.post("/restore", data={"code": "G"}, follow_redirects=True)
        self.assertIn("还在位", resp.get_data(as_text=True))
        resp = self.client.post("/unstitch", data={"code": "G"}, follow_redirects=True)
        self.assertIn("已拆 G", resp.get_data(as_text=True))

        resp = self.client.post("/restore", data={"code": "G"}, follow_redirects=True)
        self.assertIn("未返工", resp.get_data(as_text=True))

        resp = self.client.post("/record-accidental", data={"code": "B"}, follow_redirects=True)
        self.assertIn("已记为误拆", resp.get_data(as_text=True))
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("误拆待补回", page)
        resp = self.client.post("/restore", data={"code": "B"}, follow_redirects=True)
        self.assertIn("明黄", resp.get_data(as_text=True))

    def test_invalid_import_keeps_previous_panel(self):
        db.unstitch(self.conn, "G")
        resp = self.client.post(
            "/import", data={"panel": "A | 红 | B |\n"}, follow_redirects=False
        )
        body = resp.get_data(as_text=True)
        self.assertIn("未录入", body)
        self.assertIn("未录入", body)  # textarea keeps the rejected text
        rows = self.conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]
        self.assertEqual(rows, 7)
        a, _ = db.analysis_for(self.conn)
        self.assertEqual(a.by_code["G"].unstitch_count, 1)

    def test_import_replaces_and_clears(self):
        db.unstitch(self.conn, "G")
        resp = self.client.post(
            "/import",
            data={"panel": "X | 红 | | \nY | 蓝 | X | 绿\n"},
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertIn("已导入 2 段线", body)
        self.assertIn("进度已清零", body)
        rows = self.conn.execute("SELECT code FROM segments").fetchall()
        self.assertEqual([r["code"] for r in rows], ["X", "Y"])


if __name__ == "__main__":
    unittest.main()
