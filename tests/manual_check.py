"""HTTP-level walkthrough used for the delivery check.

Runs the Flask app in-process against a throwaway SQLite file and drives it
with the test client (same WSGI path a browser uses).  Prints the two
requested scenarios step by step so the result can be copied into the
delivery notes.

    /tmp/venv2/bin/python tests/manual_check.py
"""
from __future__ import annotations

import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, database as db

PANEL = """\
A | 朱红 | D | 靛蓝
B | 明黄 | |
C | 草绿 | D | 玫红
D | 月白 | E |
E | 墨黑 | F | 靛蓝
F | 杏黄 | |
G | 绛紫 | A C |
"""

FLASH_RE = re.compile(r'<div class="flash (\w+)">(.*?)</div>')


def flashes(html: str):
    return FLASH_RE.findall(html)


def show(label: str, html: str) -> None:
    print(f"\n### {label}")
    for kind, text in flashes(html):
        print(f"  [{kind}] {text}")
    m = re.search(r'<dt>余下步骤</dt><dd>(\d+)（拆 (\d+) / 补 (\d+)）', html)
    if m:
        print(f"  steps-left: {m.group(1)} (拆 {m.group(2)} / 补 {m.group(3)})")
    else:
        print("  steps-left: n/a")


def available_buttons(html: str):
    return re.findall(r'<button type="submit" class="btn [^"]*">(拆|补) (\w+)</button>', html)


def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    path = os.path.join(tmp.name, "manual.db")
    app = create_app(path, seed=False)
    app.config.update(TESTING=True)
    conn = db.connect(path)
    count, errors, _ = db.replace_panel(conn, PANEL)
    assert (count, errors) == (7, []), (count, errors)
    conn.close()

    client = app.test_client()
    html = client.get("/").get_data(as_text=True)
    show("1. 导入共用上层线片后的初始页面", html)
    print("  可点按钮:", available_buttons(html))
    print("  节点:", re.findall(r'<span class="ncode">(\w+)</span>\s*<span class="ncolor">(.*?)</span>', html))

    html = client.post("/unstitch", data={"code": "A"}, follow_redirects=True).get_data(as_text=True)
    show("2. 试拆被 G 压住的 A（应拒绝）", html)
    assert "先拆上层" in html
    html = client.post("/unstitch", data={"code": "G"}, follow_redirects=True).get_data(as_text=True)
    show("3. 拆共用上层 G（一次）", html)
    assert "已拆 G" in html
    html = client.post("/unstitch", data={"code": "G"}, follow_redirects=True).get_data(as_text=True)
    show("4. 再拆 G（应拒绝，每段最多一次）", html)
    assert "已经拆下" in html
    print("  可点按钮:", available_buttons(html))

    for code in ("A", "C", "D", "E"):
        html = client.post("/unstitch", data={"code": code}, follow_redirects=True).get_data(as_text=True)
        show(f"5.{code} 拆 {code}", html)
    print("  可点按钮:", available_buttons(html))

    html = client.post("/restore", data={"code": "G"}, follow_redirects=True).get_data(as_text=True)
    show("6. 在下层错线未返工时补 G（应拒绝）", html)
    assert "尚未补回" in html
    for code in ("E", "D", "A", "C", "G"):
        html = client.post("/restore", data={"code": code}, follow_redirects=True).get_data(as_text=True)
        show(f"7.{code} 补 {code}", html)
    show("8. 全部返工完成后的页面", html)
    print("  可点按钮:", available_buttons(html))
    print("  节点:", re.findall(r'<span class="ncode">(\w+)</span>\s*<span class="ncolor">(.*?)</span>', html))

    # 误拆场景：新库
    path2 = os.path.join(tmp.name, "acc.db")
    app2 = create_app(path2, seed=False)
    client2 = app2.test_client()
    conn2 = db.connect(path2)
    db.replace_panel(conn2, PANEL)
    conn2.close()
    html = client2.get("/").get_data(as_text=True)
    show("9. 误拆场景初始页", html)
    html = client2.post("/record-accidental", data={"code": "B"}, follow_redirects=True).get_data(as_text=True)
    show("10. 补记误拆 B（明黄）", html)
    assert "已记为误拆" in html
    html = client2.get("/").get_data(as_text=True)
    show("11. 补记后刷新页面", html)
    print("  台账中 B:", re.findall(r'<td class="mono">B</td>.*?</tr>', html, re.S)[0][:300])
    html = client2.post("/restore", data={"code": "B"}, follow_redirects=True).get_data(as_text=True)
    show("12. 按原色补回 B", html)
    assert "已补回 B（明黄）" in html
    html = client2.get("/").get_data(as_text=True)
    print("  B 现状色:", re.search(r'<td class="mono">B</td>\s*<td>明黄.*?</td>\s*<td>(.*?)</td>', html, re.S).group(1))

    tmp.cleanup()
    print("\nALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
