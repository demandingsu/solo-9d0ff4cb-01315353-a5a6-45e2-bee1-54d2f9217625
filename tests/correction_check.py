"""Live HTTP walkthrough for the correction feature.

Drives a running server (the same gunicorn command the Docker image uses) over
real HTTP with two independent cookie jars = two browser tabs/pages:

  Page A: accidentally press “拆 G” (an upper-layer cut that never physically
          happened), then open the correction review.
  Page B: while the review is open, register interleaved rework — 补记误拆 B,
          拆 A (a dependent record on the false G premise), 补回 B.
  Page A: confirm with the stale fingerprint -> the list has changed, the new
          list is shown and the ledger is untouched; confirm the new list ->
          G and A are voided, the B registrations (still valid) are kept, and
          the ledger is rebuilt.  Re-selecting the already-voided record is
          refused with a reason.

Usage:
    python3 tests/correction_check.py [BASE_URL]
    # default BASE_URL=http://127.0.0.1:5050

Exit code 0 means every asserted step passed.
"""
from __future__ import annotations

import http.cookiejar
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

FLASH_RE = re.compile(r'<div class="flash (\w+)">(.*?)</div>', re.S)
STEPS_RE = re.compile(r"<dt>余下步骤</dt><dd>(\d+)（拆 (\d+) / 补 (\d+)）")
BUTTON_RE = re.compile(r'<button type="submit" class="btn [^"]*">(拆|补) (\w+)</button>')
FP_RE = re.compile(r'name="fingerprint" value="([0-9a-f]+)"')
CORR_LINK_RE = re.compile(r'href="/corrections/(\d+)"')
ITEM_RE = re.compile(r'<li class="review-item verdict-(\w+)">(.*?)</li>', re.S)


class Web:
    """Minimal cookie-enabled HTTP client; redirects are followed by urllib."""

    def __init__(self, base: str, name: str):
        self.base = base.rstrip("/")
        self.name = name
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )

    def request(self, method: str, path: str, data: dict | None = None) -> str:
        body = None
        headers = {}
        if data is not None:
            body = urllib.parse.urlencode(data, encoding="utf-8").encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
        req = urllib.request.Request(
            self.base + path, data=body, headers=headers, method=method
        )
        try:
            with self.opener.open(req, timeout=15) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:  # pragma: no cover - surfaced below
            return exc.read().decode("utf-8", errors="replace")

    def get(self, path: str) -> str:
        return self.request("GET", path)

    def post(self, path: str, data: dict) -> str:
        return self.request("POST", path, data)


def flashes(html: str):
    return FLASH_RE.findall(html)


def steps(html: str) -> str:
    m = STEPS_RE.search(html)
    return f"{m.group(1)}（拆 {m.group(2)} / 补 {m.group(3)}）" if m else "n/a"


def print_flashes(label: str, html: str) -> None:
    found = flashes(html)
    print(f"  [{label}] 提示:")
    if not found:
        print("    (无闪光提示)")
    for kind, text in found:
        text = re.sub(r"<[^>]+>", "", text).strip()
        print(f"    - {kind}: {text}")


def print_review_items(html: str) -> list[tuple[int, str, str, str]]:
    rows = []
    print("  核对名单:")
    for verdict, block in ITEM_RE.findall(html):
        eid = re.search(r'class="review-id">#(\d+)</span>', block)
        code = re.search(r"<strong>([^<]+)</strong>", block)
        tag = re.search(r'<span class="tag[^"]*">(.*?)</span>', block, re.S)
        reason = re.search(r'class="reason">(.*?)</div>', block, re.S)
        eid_s = eid.group(1) if eid else "?"
        code_s = code.group(1).strip() if code else "?"
        tag_s = re.sub(r"<[^>]+>", "", tag.group(1)).strip() if tag else verdict
        reason_s = re.sub(r"<[^>]+>", "", reason.group(1)).strip() if reason else ""
        rows.append((int(eid_s), verdict, code_s, reason_s))
        print(f"    #{eid_s:<3} {verdict:<8} {code_s:<4} -> {tag_s}" + (f"（{reason_s}）" if reason_s else ""))
    return rows


def ledger_row(html: str, code: str) -> str:
    # Anchor to the row's leading code cell; the “被谁压住” column also emits
    # <td class="mono">OTHER_CODE</td>, so a plain search would match a reference
    # inside an earlier segment's row (e.g. G referenced by A).
    m = re.search(
        rf'<tr>\s*<td class="mono">{re.escape(code)}</td>.*?</tr>', html, re.S
    )
    return (
        re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "|", m.group(0))).strip("| ")
        if m
        else "(未找到)"
    )


def check(cond: bool, label: str) -> None:
    print(f"  {'PASS' if cond else 'FAIL'}: {label}")
    if not cond:
        raise AssertionError(label)


def main() -> int:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5050"
    print(f"== correction live walkthrough against {base} ==")

    health = Web(base, "health")
    h = health.get("/healthz")
    check('"ok":true' in h or '"ok": true' in h, "healthz 正常")

    page_a = Web(base, "A")
    page_b = Web(base, "B")

    # --- 0. initial page -----------------------------------------------------
    home = page_a.get("/")
    print("\n### 1. 初始页面（示例绣片，无操作记录）")
    print("  余下步骤:", steps(home))
    print("  可点拆/补按钮:", BUTTON_RE.findall(home))
    check(steps(home) == "5（拆 5 / 补 0）", "初始余下步骤为 5（拆 5 / 补 0）")
    check(("拆", "G") in BUTTON_RE.findall(home), "初始只有上层 G 的拆线按钮可点")
    g_initial_row = ledger_row(home, "G")
    print("  初始 G 台账行:", g_initial_row)

    # --- 1. the mistaken upper-layer unstitch -------------------------------
    print("\n### 2. 页面 A：师傅误按“拆 G”（上层拆线误记，实物未动）")
    home = page_a.post("/unstitch", {"code": "G"})
    print_flashes("误按拆 G 后", home)
    check(any("已拆 G（绛紫）" in t for _, t in flashes(home)), "记录了拆线 G")
    print("  误按后余下步骤:", steps(home))

    home = page_a.get("/")
    links = CORR_LINK_RE.findall(home)
    check(bool(links), "操作记录里出现“更正此笔”入口")
    gid = int(links[0])
    print(f"  选定的误记记录: events.id = #{gid}（拆线 G）")

    # --- 2. open the review (preview) --------------------------------------
    print(f"\n### 3. 页面 A：打开 #{gid} 的更正核对页（只读预览）")
    review1 = page_a.get(f"/corrections/{gid}")
    check("更正一笔实际没做的记录" in review1, "核对页标题正确")
    check("选定作废" in review1, "目标记录标为“选定作废”")
    fp1 = FP_RE.search(review1)
    check(bool(fp1), "核对页带指纹")
    fp1 = fp1.group(1) if fp1 else ""
    items1 = print_review_items(review1)
    check(any(eid == gid and v == "target" for eid, v, _, _ in items1), "名单首笔为选定目标")
    check("更正后账面预览" in review1 and "绛紫" in review1, "给出更正后账面预览")

    # --- 3. two-page interleaving on page B --------------------------------
    print("\n### 4. 页面 B（另一标签页）：核对期间交错登记返工")
    home_b = page_b.get("/")
    print("  B 页当前可点按钮:", BUTTON_RE.findall(home_b))

    out = page_b.post("/record-accidental", {"code": "B"})
    print_flashes("B 补记误拆", out)
    check(any("已记为误拆" in t for _, t in flashes(out)), "B 误拆补记登记成功")

    out = page_b.post("/unstitch", {"code": "A"})
    print_flashes("B 拆 A（沿误记 G 的前提）", out)
    check(any("已拆 A（朱红）" in t for _, t in flashes(out)), "A 拆线登记成功（交错写入）")

    out = page_b.post("/restore", {"code": "B"})
    print_flashes("B 补回（按原色明黄）", out)
    check(any("已补回 B（明黄）" in t for _, t in flashes(out)), "B 补回登记成功")

    # --- 4. stale confirm -> list changed, new list shown, no write --------
    print("\n### 5. 页面 A：用旧名单指纹确认 -> 名单已变化，显示新名单（账面照旧）")
    review_changed = page_a.post(f"/corrections/{gid}/confirm", {"fingerprint": fp1})
    print_flashes("旧指纹确认", review_changed)
    check(any("名单已按最新记录重新核对" in t for _, t in flashes(review_changed)),
          "提示名单变化并重新核对")
    items2 = print_review_items(review_changed)
    verdict_by_code = {code: (eid, v, reason) for eid, v, code, reason in items2}
    check(verdict_by_code.get("A", (None, ""))[1] == "invalid", "新增的 A 拆线被判失去前提（invalid）")
    check(verdict_by_code.get("B", (None, ""))[1] == "valid", "B 的登记仍成立（valid，照留）")
    fp2 = FP_RE.search(review_changed)
    check(bool(fp2) and fp2.group(1) != fp1, "新名单产生新指纹")
    fp2 = fp2.group(1) if fp2 else ""
    print(f"  指纹: {fp1} -> {fp2}")

    # --- 5. confirm the new list -------------------------------------------
    print("\n### 6. 页面 A：按最新名单确认 -> 更正落账")
    done = page_a.post(f"/corrections/{gid}/confirm", {"fingerprint": fp2})
    print_flashes("新名单确认", done)
    check(any("更正成功" in t and f"#{gid}" in t for _, t in flashes(done)),
          "更正成功提示含目标记录号")
    print("  更正后余下步骤:", steps(done))
    check(steps(done) == "5（拆 5 / 补 0）", "账面重建后回到初始余下步骤 5（拆 5 / 补 0）")

    home_a = page_a.get("/")
    print("\n### 7. 更正后的网页台账与操作记录")
    print("  G 台账行:", ledger_row(home_a, "G"))
    print("  A 台账行:", ledger_row(home_a, "A"))
    print("  B 台账行:", ledger_row(home_a, "B"))
    g_row = ledger_row(home_a, "G")
    a_row = ledger_row(home_a, "A")
    b_row = ledger_row(home_a, "B")
    check("绛紫" in g_row and "好线挡路待拆" in g_row,
          "G 恢复在位、现状色绛紫，台账回到初始的“好线挡路待拆”")
    check(g_row == g_initial_row, "G 台账行与更正前初始页面完全一致")
    check("朱红" in a_row and "错线待拆" in a_row, "A 恢复在位、现状色回到朱红、仍为错线待拆")
    check("明黄" in b_row and "好线已补回" in b_row, "B 的误拆+补回登记照留，现状色明黄、好线已补回")
    void_tags = re.findall(r'<span class="void-tag">已作废[^<]*</span>', home_a)
    print(f"  页面上的“已作废”标记: {len(void_tags)} 个 -> {[re.sub(r'<[^>]+>', '', t) for t in void_tags]}")
    check(len(void_tags) >= 2, "G、A 两笔原记录均标出作废留查")
    check("更正" in home_a, "操作记录中出现更正单记录")

    # --- 6. re-selecting the voided record is refused -----------------------
    print("\n### 8. 再次选择已作废的 #{0} -> 提示原因并退回".format(gid))
    back = page_a.get(f"/corrections/{gid}")
    print_flashes("重复更正", back)
    check(any("已在更正单 #1 中作废" in t for _, t in flashes(back)),
          "已作废记录被拒绝并说明更正单号")

    print("\nCORRECTION CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
