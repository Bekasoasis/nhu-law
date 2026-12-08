#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
南華大學法規全文庫 — 更新流程（2026-12 重建版）

新通過的法規放進「收件匣/<批次>/」，先產生清單、確認後再更新：

    python 更新.py --inbox 收件匣/1151208 --清單        # 第一步：產生 清單.csv 草稿
    （打開 收件匣/1151208/清單.csv，確認單位、通過日期、對應現有法規ID）
    python 更新.py --inbox 收件匣/1151208               # 第二步：匯入並產生網頁

它會依序做完：備份 → 匯入（舊版自動存成歷史版本）→ 與上一版比對 → 產生
index.html → 更新 sw.js 快取版本 → 寫 更新報告.md、追加 建置紀錄.csv。

regs.db 不存在時，會先從 index.html 內嵌的資料還原（含歷史版本）。

輸出
    regs.db              最新資料庫
    備份/regs_<時間>.db  每次更新前的備份
    index.html           查詢頁（直接上傳 GitHub Pages）
    更新報告.md          這次的變更摘要
    變更清單.csv         逐筆變更
    建置紀錄.csv / .md   每次建置一筆流水帳
"""
import argparse
import csv
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def run(*args: str) -> None:
    r = subprocess.run([PY, "-I", str(HERE / "nhu_regs.py"), *args], cwd=HERE)
    if r.returncode != 0:
        raise SystemExit(f"！nhu_regs.py {args[0]} 執行失敗，流程中止")


def snapshot(db: Path) -> dict:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    out = {}
    for r in con.execute("SELECT r.id, r.code, r.name, r.unit, r.approved, r.status, r.file_hash, "
                         "(SELECT COUNT(*) FROM articles a WHERE a.reg_id=r.id) AS n, "
                         "(SELECT COUNT(*) FROM versions v WHERE v.reg_id=r.id AND v.cur=0) AS hist "
                         "FROM regulations r"):
        out[r["id"]] = dict(r)
    con.close()
    return out


def diff(prev: dict, curr: dict) -> dict:
    key = lambda r: (r["unit"], r["name"])
    added = sorted((curr[k] for k in curr.keys() - prev.keys()), key=key)
    removed = sorted((prev[k] for k in prev.keys() - curr.keys()), key=key)
    amended, silent, renamed = [], [], []
    for k in prev.keys() & curr.keys():
        a, b = prev[k], curr[k]
        if a["name"] != b["name"]:
            renamed.append((a, b))
        if a["approved"] != b["approved"]:
            amended.append((a, b))
        elif a["file_hash"] != b["file_hash"] or a["n"] != b["n"]:
            silent.append((a, b))
    return {"added": added, "removed": removed,
            "amended": sorted(amended, key=lambda p: key(p[1])),
            "silent": sorted(silent, key=lambda p: key(p[1])),
            "renamed": sorted(renamed, key=lambda p: key(p[1]))}


def write_changes_csv(path: Path, d: dict) -> int:
    rows = []
    for r in d["added"]:
        rows.append(["新增", r["unit"], r["name"], "", r["approved"] or "", r["n"]])
    for r in d["removed"]:
        rows.append(["已移除", r["unit"], r["name"], r["approved"] or "", "", r["n"]])
    for a, b in d["amended"]:
        rows.append(["修正", b["unit"], b["name"], a["approved"] or "無日期", b["approved"] or "無日期",
                     f'{a["n"]}→{b["n"]}'])
    for a, b in d["silent"]:
        rows.append(["內容變動但日期未變", b["unit"], b["name"], f'{a["n"]} 條', f'{b["n"]} 條', ""])
    for a, b in d["renamed"]:
        rows.append(["更名", b["unit"], b["name"], a["name"], b["name"], ""])
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["變更", "單位", "法規", "原值", "新值", "條文數"])
        w.writerows(rows)
    return len(rows)


def write_report(path: Path, d: dict, batch: str, imports: list, total: int, generated: str) -> None:
    L = [f"# 法規查詢頁更新報告（{generated}）", "",
         f"- 批次：收件匣/{batch}",
         f"- 法規總數：{total} 部",
         f"- 新增 {len(d['added'])}、修正 {len(d['amended'])}、更名 {len(d['renamed'])}、"
         f"內容變動但日期未變 {len(d['silent'])}、移除 {len(d['removed'])}", ""]

    def table(title, header, rows):
        if not rows:
            return
        L.extend([f"## {title}（{len(rows)}）", "", "| " + " | ".join(header) + " |",
                  "|" + "---|" * len(header)])
        L.extend("| " + " | ".join(str(c) for c in r) + " |" for r in rows)
        L.append("")

    table("新增", ["單位", "法規", "通過日期", "條文數"],
          [(r["unit"], r["name"], r["approved"], r["n"]) for r in d["added"]])
    table("修正（舊版已存入歷史版本）", ["單位", "法規", "原版", "新版", "條文數"],
          [(b["unit"], b["name"], a["approved"] or "無日期", b["approved"], f'{a["n"]}→{b["n"]}')
           for a, b in d["amended"]])
    table("更名", ["單位", "原名稱", "新名稱"], [(b["unit"], a["name"], b["name"]) for a, b in d["renamed"]])
    table("內容變動但通過日期未變（請人工確認）", ["單位", "法規", "條文數"],
          [(b["unit"], b["name"], f'{a["n"]}→{b["n"]}') for a, b in d["silent"]])
    table("已移除", ["單位", "法規"], [(r["unit"], r["name"]) for r in d["removed"]])
    skipped = [r for r in imports if r["action"].startswith("略過")]
    table("未匯入（資料庫已是同版或較新）", ["單位", "法規", "檔名", "原因"],
          [(r["unit"], r["name"], r["file"], r["action"]) for r in skipped])
    warned = [r for r in imports if r["note"]]
    table("解析提醒", ["法規", "提醒"], [(r["name"], r["note"]) for r in warned])
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def append_build_log(d: dict, batch: str, total: int, hist: int, generated: str) -> None:
    csvp = HERE / "建置紀錄.csv"
    new = not csvp.exists()
    with csvp.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["建置時間", "批次", "法規數", "歷史版本數", "新增", "修正", "更名", "日期未變", "移除"])
        w.writerow([generated, batch, total, hist, len(d["added"]), len(d["amended"]),
                    len(d["renamed"]), len(d["silent"]), len(d["removed"])])
    mdp = HERE / "建置紀錄.md"
    if not mdp.exists():
        mdp.write_text("# 建置紀錄\n\n| 建置時間 | 批次 | 法規數 | 歷史版本 | 新增 | 修正 | 更名 |\n"
                       "|---|---|---|---|---|---|---|\n", encoding="utf-8")
    with mdp.open("a", encoding="utf-8") as f:
        f.write(f"| {generated} | {batch} | {total} | {hist} | {len(d['added'])} | "
                f"{len(d['amended'])} | {len(d['renamed'])} |\n")


def bump_sw(stamp: str) -> None:
    sw = HERE / "sw.js"
    if sw.exists():
        t = sw.read_bytes().decode("utf-8")
        t = re.sub(r"const CACHE = 'nhu-law-[^']*';", f"const CACHE = 'nhu-law-{stamp}';", t)
        sw.write_bytes(t.encode("utf-8"))


def main():
    ap = argparse.ArgumentParser(description="法規全文庫更新流程")
    ap.add_argument("--inbox", required=True, help="收件匣批次資料夾，例如 收件匣/1151208")
    ap.add_argument("--清單", dest="make_manifest", action="store_true", help="只產生 清單.csv 草稿")
    ap.add_argument("--db", default="regs.db")
    a = ap.parse_args()

    db = HERE / a.db
    inbox = Path(a.inbox)
    batch = inbox.name
    if not db.exists():
        print("找不到 regs.db，先從 index.html 還原……")
        run("restore", "--html", "index.html", "--db", a.db)
    if not (HERE / "template.html").exists():
        run("template", "--html", "index.html", "--out", "template.html")
    if a.make_manifest:
        run("manifest", "--inbox", str(inbox), "--db", a.db)
        return

    now = datetime.now()
    generated = now.strftime("%Y-%m-%d %H:%M")
    bdir = HERE / "備份"
    bdir.mkdir(exist_ok=True)
    backup = bdir / f"regs_{now:%Y%m%d_%H%M%S}.db"
    shutil.copy2(db, backup)
    print(f"已備份 → {backup.relative_to(HERE)}")

    before = snapshot(db)
    run("ingest", "--inbox", str(inbox), "--db", a.db, "--batch", batch)
    after = snapshot(db)
    d = diff(before, after)

    run("build-site", "--db", a.db, "--template", "template.html", "--out", "index.html",
        "--generated", generated)
    bump_sw(now.strftime("%Y%m%d-%H%M"))

    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    imports = [dict(r) for r in con.execute("SELECT * FROM imports WHERE batch=?", (batch,))]
    hist = con.execute("SELECT COUNT(*) FROM versions WHERE cur=0").fetchone()[0]
    con.close()
    n = write_changes_csv(HERE / "變更清單.csv", d)
    write_report(HERE / "更新報告.md", d, batch, imports, len(after), generated)
    append_build_log(d, batch, len(after), hist, generated)
    print(f"完成：{len(after)} 部法規，{n} 筆變更，歷史版本 {hist} 個。請看 更新報告.md")


if __name__ == "__main__":
    main()
