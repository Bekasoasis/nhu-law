# -*- coding: utf-8 -*-
"""南華大學法規全文庫：資料庫與網頁建置工具（2026-12 重建版）

原本的 nhu_regs.py / template.html / regs.db 已遺失，這一版從線上 index.html
內嵌的資料還原資料庫，之後以「收件匣」批次匯入新通過的法規。

子指令
  restore      從 index.html 內嵌資料還原 regs.db（含歷史版本）
  template     從 index.html 抽出 template.html（資料換成佔位符）
  manifest     為收件匣資料夾產生 清單.csv 草稿（法規名稱、單位、會議、通過日期）
  ingest       依 清單.csv 匯入收件匣的法規檔，舊版自動移入歷史版本
  build-site   由 regs.db 產生 index.html
  search       命令列全文檢索

設計原則
  * 歷史版本只增不減：更新法規時，原本的現行條文會被存成一個歷史版本。
  * 通過日期以會議紀錄為準（清單.csv 的「通過日期」欄），不以檔案內文推算。
  * 新檔通過日期不比資料庫新者不覆蓋，只在報告中列出。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DATA_MARK = "const DATA = "
PLACEHOLDER = "/*__DATA__*/null"

# ---------------------------------------------------------------- 資料庫結構
SCHEMA = """
CREATE TABLE IF NOT EXISTS regulations (
  id TEXT PRIMARY KEY, code TEXT, status TEXT, sdate TEXT, snote TEXT,
  scope TEXT, name TEXT NOT NULL, unit TEXT NOT NULL, kind TEXT, type TEXT,
  meeting TEXT, approved TEXT, uploaded TEXT, ay TEXT, moe TEXT, layer TEXT,
  src TEXT, file_hash TEXT,
  revs TEXT,      -- JSON：沿革原文各行
  tl TEXT,        -- JSON：有日期的沿革 [{d, line}]
  cites TEXT,     -- JSON：本法規引用的其他法規
  cited_by TEXT   -- JSON：引用本法規的其他法規
);
CREATE TABLE IF NOT EXISTS articles (
  reg_id TEXT NOT NULL, seq INTEGER NOT NULL, label TEXT, text TEXT,
  PRIMARY KEY (reg_id, seq)
);
CREATE TABLE IF NOT EXISTS versions (
  reg_id TEXT NOT NULL, seq INTEGER NOT NULL,
  d TEXT, vfrom TEXT, vto TEXT, cur INTEGER, n INTEGER,
  file_hash TEXT, src TEXT, archived_at TEXT,
  PRIMARY KEY (reg_id, seq)
);
CREATE TABLE IF NOT EXISTS version_articles (
  reg_id TEXT NOT NULL, vseq INTEGER NOT NULL, seq INTEGER NOT NULL,
  label TEXT, text TEXT,
  PRIMARY KEY (reg_id, vseq, seq)
);
CREATE TABLE IF NOT EXISTS imports (
  batch TEXT, file TEXT, reg_id TEXT, name TEXT, unit TEXT, action TEXT,
  approved TEXT, file_hash TEXT, note TEXT, at TEXT
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def connect(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def rebuild_fts(con: sqlite3.Connection) -> None:
    con.execute("DROP TABLE IF EXISTS regs_fts")
    con.execute("CREATE VIRTUAL TABLE regs_fts USING fts5("
                "reg_id UNINDEXED, name, label, text, tokenize='trigram')")
    con.execute("INSERT INTO regs_fts SELECT a.reg_id, r.name, a.label, a.text "
                "FROM articles a JOIN regulations r ON r.id = a.reg_id")


def compact(con: sqlite3.Connection) -> None:
    """存檔前移除全文索引並壓縮：索引會讓 regs.db 從約 4 MB 變成 15 MB，search 時再臨時建立。"""
    con.execute("DROP TABLE IF EXISTS regs_fts")
    con.commit()
    con.execute("VACUUM")


def reg_id(unit: str, name: str) -> str:
    return hashlib.sha1(f"{unit}/{name}".encode("utf-8")).hexdigest()[:12]


def file_hash(p: Path) -> str:
    return hashlib.sha1(p.read_bytes()).hexdigest()


# ---------------------------------------------------------------- 還原
def load_data_from_html(html: Path) -> tuple[dict, str]:
    t = html.read_bytes().decode("utf-8")
    i = t.index(DATA_MARK) + len(DATA_MARK)
    data, end = json.JSONDecoder().raw_decode(t[i:])
    template = t[:i] + PLACEHOLDER + t[i + end:]
    return data, template


def cmd_restore(a):
    data, _ = load_data_from_html(Path(a.html))
    db = Path(a.db)
    if db.exists() and not a.force:
        sys.exit(f"{db} 已存在；確定要覆蓋請加 --force")
    if db.exists():
        db.unlink()
    con = connect(db)
    for r in data["regs"]:
        con.execute(
            "INSERT INTO regulations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["id"], r["code"], r["status"], r["sdate"], r["snote"], r["scope"],
             r["name"], r["unit"], r["kind"], r["type"], r["meeting"], r["approved"],
             r["uploaded"], r["ay"], r["moe"], r["layer"], r["src"], None,
             json.dumps(r["revs"], ensure_ascii=False), json.dumps(r["tl"], ensure_ascii=False),
             json.dumps(r["cites"], ensure_ascii=False), json.dumps(r["citedBy"], ensure_ascii=False)))
        for i, x in enumerate(r["arts"]):
            con.execute("INSERT INTO articles VALUES (?,?,?,?)", (r["id"], i, x["l"], x["t"]))
        for vi, v in enumerate(r["vers"]):
            con.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (r["id"], vi, v["d"], v["from"], v["to"], 1 if v["cur"] else 0,
                         v["n"], None, None, None))
            for i, x in enumerate(v["arts"]):
                con.execute("INSERT INTO version_articles VALUES (?,?,?,?,?)",
                            (r["id"], vi, i, x["l"], x["t"]))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('restored_from', ?)",
                (f"{a.html}（generated {data.get('generated')}）",))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('generated', ?)", (data.get("generated"),))
    compact(con)
    n = con.execute("SELECT COUNT(*) FROM regulations").fetchone()[0]
    nv = con.execute("SELECT COUNT(*) FROM versions WHERE cur = 0").fetchone()[0]
    print(f"已還原 {n} 部法規、{nv} 個歷史版本 → {db}")


def cmd_template(a):
    _, template = load_data_from_html(Path(a.html))
    Path(a.out).write_bytes(template.encode("utf-8"))
    print(f"已產生 {a.out}")


# ---------------------------------------------------------------- 解析工具
CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5,
            "六": 6, "七": 7, "八": 8, "九": 9}


def cn2int(s: str) -> int | None:
    s = s.strip()
    if not s or any(c not in CN_DIGIT and c not in "十百" for c in s):
        return None
    total, cur = 0, 0
    for c in s:
        if c == "百":
            total += (cur or 1) * 100; cur = 0
        elif c == "十":
            total += (cur or 1) * 10; cur = 0
        else:
            cur = CN_DIGIT[c]
    return total + cur


def int2cn(n: int) -> str:
    d = "零一二三四五六七八九"
    if n < 10:
        return d[n]
    if n < 20:
        return "十" + (d[n % 10] if n % 10 else "")
    if n < 100:
        return d[n // 10] + "十" + (d[n % 10] if n % 10 else "")
    h, r = divmod(n, 100)
    if r == 0:
        return d[h] + "百"
    if r < 10:
        return d[h] + "百零" + d[r]
    return d[h] + "百" + (int2cn(r) if r >= 20 else "一" + int2cn(r))


DATE_RE = re.compile(r"(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
REV_RE = re.compile(
    r"^\s*(民國|中華民國|教育部)?\s*(\d{2,3}\s*年|\d{2,3}\s*學年度).*"
    r"(通過|修正|修訂|核定|備查|訂定|核准|調整|議決|廢止|公布|發布)")
MOE_REV_RE = re.compile(r"^\s*教育部.*(核定|備查|核准)")
TIAO_RE = re.compile(r"^第\s*([一二三四五六七八九十百零〇]+)\s*條(\s*之\s*[一二三四五六七八九十]+)?")
DUN_RE = re.compile(r"^([一二三四五六七八九十]+)\s*、")
TITLE_NOISE = re.compile(r"[（(]\s*修正後條文\s*[)）]")


def roc_date(line: str) -> str | None:
    m = DATE_RE.search(line)
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    try:
        return date(y + 1911, mo, d).isoformat()
    except ValueError:
        return None


def squeeze(s: str) -> str:
    """沿革行去掉 PDF 抽字產生的空白（英文字之間的空白保留）。"""
    return re.sub(r"(?<![A-Za-z])\s+|\s+(?![A-Za-z])", "", s.strip())


def is_rev_line(line: str) -> bool:
    s = line.strip()
    if TIAO_RE.match(s) or DUN_RE.match(s):
        return False
    return bool(REV_RE.match(s) or MOE_REV_RE.match(s))


def docx_lines(p: Path) -> list[str]:
    """依文件順序取出段落與表格；Word 自動編號（第X條、一、）會補回文字。"""
    import docx
    from docx.oxml.ns import qn

    d = docx.Document(p)
    # 自動編號定義
    fmts: dict[tuple[str, int], tuple[str, str, int]] = {}
    try:
        numbering = d.part.numbering_part.element
        absmap = {}
        for an in numbering.findall(qn("w:abstractNum")):
            aid = an.get(qn("w:abstractNumId"))
            lv = {}
            for l in an.findall(qn("w:lvl")):
                il = int(l.get(qn("w:ilvl")))
                nf = l.find(qn("w:numFmt")); lt = l.find(qn("w:lvlText")); st = l.find(qn("w:start"))
                lv[il] = (nf.get(qn("w:val")) if nf is not None else "decimal",
                          lt.get(qn("w:val")) if lt is not None else "",
                          int(st.get(qn("w:val"))) if st is not None else 1)
            absmap[aid] = lv
        for num in numbering.findall(qn("w:num")):
            nid = num.get(qn("w:numId"))
            aid = num.find(qn("w:abstractNumId")).get(qn("w:val"))
            for il, v in absmap.get(aid, {}).items():
                fmts[(nid, il)] = v
    except Exception:
        pass

    counters: dict[tuple[str, int], int] = {}

    def fmt_num(nf: str, n: int) -> str:
        if nf in ("decimal", "decimalZero"):
            return str(n)
        if "Counting" in nf or "ideograph" in nf or "chinese" in nf.lower() or "taiwanese" in nf:
            return int2cn(n)
        return str(n)

    def para_label(par) -> str:
        ppr = par._p.pPr
        if ppr is None or ppr.numPr is None:
            # 樣式繼承的編號
            try:
                sp = par.style.element.pPr
                numpr = sp.numPr if sp is not None else None
            except Exception:
                numpr = None
        else:
            numpr = ppr.numPr
        if numpr is None or numpr.numId is None:
            return ""
        nid = str(numpr.numId.val)
        il = int(numpr.ilvl.val) if numpr.ilvl is not None else 0
        if nid == "0" or (nid, il) not in fmts:
            return ""
        nf, lt, st = fmts[(nid, il)]
        if nf == "bullet" or nf == "none":
            return ""
        key = (nid, il)
        counters[key] = counters.get(key, st - 1) + 1
        for k in list(counters):
            if k[0] == nid and k[1] > il:
                del counters[k]
        lab = lt
        for lvl in range(0, 9):
            tok = f"%{lvl + 1}"
            if tok in lab:
                n = counters.get((nid, lvl), fmts.get((nid, lvl), ("decimal", "", 1))[2])
                lab = lab.replace(tok, fmt_num(fmts.get((nid, lvl), (nf,))[0], n))
        return lab

    out: list[str] = []
    body = d.element.body
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            par = Paragraph(child, d)
            txt = par.text.replace("\t", " ").rstrip()
            lab = para_label(par) if txt.strip() else ""
            if lab:
                sep = "" if lab.endswith(("、", " ")) else " "
                txt = lab + sep + txt.lstrip()
            out.append(txt)
        elif child.tag == qn("w:tbl"):
            t = Table(child, d)
            cells = []
            for row in t.rows:
                seen = []
                for c in row.cells:
                    ct = c.text.strip().replace("\n", " ")
                    if not seen or seen[-1] != ct:
                        seen.append(ct)
                cells.append(" | ".join(seen))
            out.append("⟦TABLE⟧ " + " | ".join(cells) + " ⟦/TABLE⟧")
    return out


def pdf_lines(p: Path) -> tuple[list[str], str]:
    import pymupdf
    doc = pymupdf.open(p)
    lines: list[str] = []
    chars = 0
    for pg in doc:
        t = pg.get_text()
        chars += len(t.strip())
        lines.extend(t.splitlines())
    layer = "native" if chars > 50 * max(1, len(doc)) else "scanned"
    return lines, layer


def parse_file(p: Path) -> dict:
    if p.suffix.lower() == ".pdf":
        raw, layer = pdf_lines(p)
    elif p.suffix.lower() == ".docx":
        raw, layer = docx_lines(p), "native"
    else:
        raise ValueError(f"不支援的格式：{p.name}")
    # Word 常混入「相容表意字」（例如 U+F98E 的「年」），只把這一區正規化，其餘全形標點保留
    compat = re.compile(r"[豈-﫿]")
    lines = [compat.sub(lambda m: unicodedata.normalize("NFKC", m.group(0)), l).rstrip() for l in raw]
    # 去掉純頁碼行
    lines = [l for l in lines if not re.fullmatch(r"\s*[-－]?\s*\d{1,3}\s*[-－]?\s*", l)]

    # 標題：第一個非空行；若下一行是「(修正後條文)」併入
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    title = lines[i].strip() if i < len(lines) else ""
    i += 1
    while i < len(lines) and (not lines[i].strip() or TITLE_NOISE.fullmatch(lines[i].strip())):
        i += 1
    title = TITLE_NOISE.sub("", title).strip()

    # 沿革：標題後連續的沿革行（允許夾空行與「完整修訂歷程移列文末」說明）
    revs: list[str] = []
    while i < len(lines):
        s = lines[i].strip()
        if not s or "移列文末" in s:
            i += 1; continue
        if is_rev_line(s):
            revs.append(squeeze(s))
            i += 1; continue
        break
    body = lines[i:]

    # 文末沿革（例如學則把完整歷程移到最後）
    tail: list[str] = []
    while body and (not body[-1].strip() or is_rev_line(body[-1]) or "修訂歷程" in body[-1]):
        s = body.pop().strip()
        if s and is_rev_line(s):
            tail.append(squeeze(s))
    tail.reverse()
    if tail:
        known = set(revs)
        merged = [r for r in tail if r not in known]
        revs = merged + [r for r in revs]

    arts = split_articles(body)
    return {"title": title, "revs": revs, "arts": arts, "layer": layer}


def split_articles(body: list[str]) -> list[dict]:
    text_lines = [l for l in body]
    mode = "tiao" if any(TIAO_RE.match(l.strip()) for l in text_lines) else "dun"
    arts: list[dict] = []
    cur_label, cur_text = None, []
    last_n = 0

    def flush():
        t = re.sub(r"\n{3,}", "\n\n", "\n".join(cur_text)).strip()
        if cur_label is not None or t:
            arts.append({"l": cur_label, "t": t})

    for l in text_lines:
        s = l.strip()
        lab, rest = None, None
        if mode == "tiao":
            m = TIAO_RE.match(s)
            if m:
                lab = re.sub(r"\s+", "", m.group(0)); rest = s[m.end():]
        else:
            m = DUN_RE.match(s)
            if m:
                n = cn2int(m.group(1))
                if n is not None and n == last_n + 1:
                    lab = m.group(1) + "、"; rest = s[m.end():]; last_n = n
        if lab:
            if cur_label is not None or "".join(cur_text).strip():
                flush()
            cur_label, cur_text = lab, [rest.strip()] if rest and rest.strip() else []
        else:
            cur_text.append(s)
    flush()
    # 標籤前的前言若很短（空白）就丟掉；有內容則保留為無標籤段
    arts = [a for a in arts if a["t"] or a["l"]]
    # 第一條之前只有「第一篇 總則」「第一章 ...」這類標題時不另立一段
    if len(arts) > 1 and arts[0]["l"] is None and all(
            re.match(r"^第[一二三四五六七八九十]+[篇章編節]", x.strip()) for x in arts[0]["t"].splitlines() if x.strip()):
        arts = arts[1:]
    return arts


# ---------------------------------------------------------------- 清單與匯入
MANIFEST_COLS = ["檔名", "法規名稱", "單位", "會議", "通過日期", "對應現有法規ID", "備註"]


def guess_from_filename(fn: str) -> tuple[str, str, str]:
    stem = Path(fn).stem
    m = re.search(r"(\d{7})", stem)
    d = ""
    if m:
        s = m.group(1)
        try:
            d = date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7])).isoformat()
        except ValueError:
            d = ""
    meeting = ""
    for k, v in (("臨時行政會議", "行政會議"), ("行政會議", "行政會議"), ("校務會議", "校務會議"),
                 ("教務會議", "教務會議"), ("學生事務會議", "學生事務會議")):
        if k in stem:
            meeting = v; break
    name = stem
    i = name.find("南華大學")
    if i >= 0:
        name = name[i:]
    name = re.split(r"[-－(（]?(經)?\d{7}", name)[0]
    name = re.sub(r"\([A-Z]-\d{4}-\d{3}\)", "", name)
    name = re.sub(r"[-－(（\s]+$", "", name)
    name = name.replace("「", "").replace("」", "")
    return name, meeting, d


def norm(s: str) -> str:
    s = re.sub(r"[\s「」『』()（）]", "", s or "")
    return s.replace("南華大學", "")


def cmd_manifest(a):
    inbox = Path(a.inbox)
    con = connect(Path(a.db))
    regs = [dict(r) for r in con.execute("SELECT id, name, unit, approved FROM regulations")]
    by_norm: dict[str, list[dict]] = {}
    for r in regs:
        by_norm.setdefault(norm(r["name"]), []).append(r)
    out = inbox / "清單.csv"
    if out.exists() and not a.force:
        sys.exit(f"{out} 已存在；要重新產生請加 --force")
    rows = []
    for p in sorted(inbox.iterdir()):
        if p.suffix.lower() not in (".pdf", ".docx") or p.name.startswith("~$"):
            continue
        name, meeting, d = guess_from_filename(p.name)
        hit = by_norm.get(norm(name), [])
        unit = hit[0]["unit"] if len(hit) == 1 else ""
        rid = hit[0]["id"] if len(hit) == 1 else ""
        note = ""
        if len(hit) > 1:
            note = "多筆同名：" + "；".join(f"{h['unit']}:{h['id']}" for h in hit)
        elif not hit:
            note = "新法規，請填單位"
        else:
            note = f"現有版本 {hit[0]['approved'] or '無日期'}"
        rows.append({"檔名": p.name, "法規名稱": name, "單位": unit, "會議": meeting,
                     "通過日期": d, "對應現有法規ID": rid, "備註": note})
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=MANIFEST_COLS)
        w.writeheader(); w.writerows(rows)
    print(f"已產生 {out}（{len(rows)} 筆）。請確認「單位」「通過日期」「對應現有法規ID」後再執行 ingest。")


def reg_type(name: str) -> str:
    if name.endswith("辦法"):
        return "辦法"
    if name.endswith("要點"):
        return "作業要點"
    if name.endswith(("規程", "章程")):
        return "章程/規程"
    if name.endswith(("細則", "規則", "學則")):
        return "規則/細則"
    return "其它"


def make_tl(revs: list[str]) -> list[dict]:
    tl = [{"d": roc_date(r), "line": r} for r in revs]
    tl = [x for x in tl if x["d"]]
    tl.sort(key=lambda x: x["d"])
    return tl


def first_ay(revs: list[str]) -> str | None:
    for r in revs:
        m = re.match(r"^\s*(\d{2,3})\s*年.*?(\d{2,3})\s*學年度", r)
        if m:
            return m.group(2)
    return None


def first_moe(revs: list[str]) -> str | None:
    for r in revs:
        m = re.search(r"字第\s*(\d{6,})\s*號", r)
        if m:
            return m.group(1)
    return None


def find_citations(arts: list[dict], names: dict[str, tuple[str, str]], self_name: str) -> list[dict]:
    """names: 完整名稱 → (名稱, 單位)。回傳 [{name, unit, label}]"""
    found: dict[str, list[str]] = {}
    for x in arts:
        t = x["t"] or ""
        for q in re.findall(r"「([^」]{4,60})」", t):
            cands = [q, "南華大學" + q] if not q.startswith("南華大學") else [q]
            for c in cands:
                if c in names and c != self_name:
                    labs = found.setdefault(c, [])
                    if x["l"] and x["l"] not in labs:
                        labs.append(x["l"])
                    break
    return [{"name": n, "unit": names[n][1], "label": ",".join(l) or None}
            for n, l in found.items()]


def cmd_ingest(a):
    inbox = Path(a.inbox)
    manifest = Path(a.manifest) if a.manifest else inbox / "清單.csv"
    con = connect(Path(a.db))
    batch = a.batch or inbox.name
    today = date.today().isoformat()
    now = datetime.now().isoformat(timespec="seconds")
    rows = list(csv.DictReader(manifest.open(encoding="utf-8-sig")))
    problems = []
    for row in rows:
        for k in ("檔名", "法規名稱", "單位", "通過日期"):
            if not (row.get(k) or "").strip():
                problems.append(f"{row.get('檔名')}：缺「{k}」")
    if problems:
        sys.exit("清單.csv 未填完整：\n  " + "\n  ".join(problems))

    log = []
    changed_ids: list[str] = []
    new_names: list[str] = []
    renamed: dict[str, str] = {}
    for row in rows:
        p = inbox / row["檔名"].strip()
        name, unit = row["法規名稱"].strip(), row["單位"].strip()
        meeting = (row.get("會議") or "").strip() or None
        approved = row["通過日期"].strip()
        h = file_hash(p)
        parsed = parse_file(p)
        rid = (row.get("對應現有法規ID") or "").strip()
        cur = None
        if rid:
            cur = con.execute("SELECT * FROM regulations WHERE id=?", (rid,)).fetchone()
            if cur is None:
                sys.exit(f"{p.name}：找不到對應現有法規ID {rid}")
        else:
            cur = con.execute("SELECT * FROM regulations WHERE id=?", (reg_id(unit, name),)).fetchone()
        src = f"收件匣\\{batch}\\{p.name}"
        warn = []
        if not parsed["arts"] or all(x["l"] is None for x in parsed["arts"]):
            warn.append("未切出條文")
        if parsed["layer"] == "scanned":
            warn.append("疑似掃描檔")
        file_date = parsed["revs"] and make_tl(parsed["revs"])
        last_d = file_date[-1]["d"] if file_date else None
        if last_d and last_d != approved:
            warn.append(f"檔內最後沿革日期 {last_d} 與清單通過日期 {approved} 不同，以清單為準")
        arts = parsed["arts"]
        revs = parsed["revs"]

        if cur is None:
            rid = reg_id(unit, name)
            code = None
            m = re.search(r"([A-Z]-\d{4}-\d{3})", p.name)
            if m:
                code = m.group(1)
            con.execute(
                "INSERT INTO regulations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, code, "current", None, None, "校內", name, unit, "法規", reg_type(name),
                 meeting, approved, today, first_ay(revs), first_moe(revs), parsed["layer"], src, h,
                 json.dumps(revs, ensure_ascii=False), json.dumps(make_tl(revs), ensure_ascii=False),
                 "[]", "[]"))
            for i, x in enumerate(arts):
                con.execute("INSERT INTO articles VALUES (?,?,?,?)", (rid, i, x["l"], x["t"]))
            con.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (rid, 0, approved, approved, None, 1, len(arts), h, src, now))
            action = "新增"
            changed_ids.append(rid); new_names.append(name)
        else:
            rid = cur["id"]
            old_d = cur["approved"]
            if cur["file_hash"] == h:
                action = "略過（同一檔案已匯入）"
            elif old_d and approved <= old_d:
                action = f"略過（資料庫已是 {old_d} 版）"
            else:
                # 1) 現行條文存成歷史版本
                vrows = con.execute("SELECT * FROM versions WHERE reg_id=? ORDER BY seq", (rid,)).fetchall()
                old_arts = con.execute("SELECT label, text FROM articles WHERE reg_id=? ORDER BY seq",
                                       (rid,)).fetchall()
                to_d = (date.fromisoformat(approved) - timedelta(days=1)).isoformat()
                if vrows and vrows[-1]["cur"]:
                    vseq = vrows[-1]["seq"]
                    con.execute("UPDATE versions SET cur=0, vto=?, n=?, archived_at=? WHERE reg_id=? AND seq=?",
                                (to_d, len(old_arts), now, rid, vseq))
                else:
                    vseq = (vrows[-1]["seq"] + 1) if vrows else 0
                    con.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)",
                                (rid, vseq, old_d, old_d, to_d, 0, len(old_arts), cur["file_hash"],
                                 cur["src"], now))
                con.execute("DELETE FROM version_articles WHERE reg_id=? AND vseq=?", (rid, vseq))
                for i, x in enumerate(old_arts):
                    con.execute("INSERT INTO version_articles VALUES (?,?,?,?,?)",
                                (rid, vseq, i, x["label"], x["text"]))
                # 2) 新版成為現行
                con.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (rid, vseq + 1, approved, approved, None, 1, len(arts), h, src, now))
                con.execute("DELETE FROM articles WHERE reg_id=?", (rid,))
                for i, x in enumerate(arts):
                    con.execute("INSERT INTO articles VALUES (?,?,?,?)", (rid, i, x["l"], x["t"]))
                moe = cur["moe"] or first_moe(revs)
                con.execute("UPDATE regulations SET approved=?, meeting=?, uploaded=?, src=?, file_hash=?, "
                            "revs=?, tl=?, layer=?, moe=?, status='current' WHERE id=?",
                            (approved, meeting or cur["meeting"], today, src, h,
                             json.dumps(revs, ensure_ascii=False),
                             json.dumps(make_tl(revs), ensure_ascii=False), parsed["layer"], moe, rid))
                action = f"修正（{old_d or '無日期'} → {approved}）"
                if name != cur["name"]:
                    con.execute("UPDATE regulations SET name=?, type=? WHERE id=?",
                                (name, reg_type(name), rid))
                    renamed[rid] = cur["name"]
                    action += f"，更名（原「{cur['name']}」）"
                changed_ids.append(rid)
        note = "；".join(warn)
        con.execute("INSERT INTO imports VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (batch, p.name, rid, name, unit, action, approved, h, note, now))
        log.append((name, unit, action, note))

    update_citations(con, changed_ids, new_names, renamed)
    compact(con)
    w = max(len(x[0]) for x in log) if log else 10
    for name, unit, action, note in log:
        print(f"  {action:<24} {unit}｜{name}" + (f"　⚠ {note}" if note else ""))
    print(f"匯入完成：{len(rows)} 筆，其中變動 {len(changed_ids)} 筆。")


def update_citations(con, changed_ids: list[str], new_names: list[str],
                     renamed: dict[str, str] | None = None) -> None:
    renamed = renamed or {}
    regs = {r["id"]: dict(r) for r in con.execute("SELECT id, name, unit, cites, cited_by FROM regulations")}
    names = {r["name"]: (r["name"], r["unit"]) for r in regs.values()}
    by_name = {r["name"]: r["id"] for r in regs.values()}
    old2new = {old: regs[rid]["name"] for rid, old in renamed.items()}
    for r in regs.values():
        r["cites"] = json.loads(r["cites"] or "[]")
        r["cited_by"] = json.loads(r["cited_by"] or "[]")
        # 更名：其他法規裡指向舊名的引用改成新名
        for lst in (r["cites"], r["cited_by"]):
            for x in lst:
                if x["name"] in old2new:
                    x["name"] = old2new[x["name"]]

    def arts_of(rid):
        return [{"l": x["label"], "t": x["text"]} for x in
                con.execute("SELECT label, text FROM articles WHERE reg_id=? ORDER BY seq", (rid,))]

    # 1) 變動者的對外引用重算
    for rid in changed_ids:
        r = regs[rid]
        for c in r["cites"]:
            tid = by_name.get(c["name"])
            if tid:
                regs[tid]["cited_by"] = [x for x in regs[tid]["cited_by"] if x["name"] != r["name"]]
        r["cites"] = find_citations(arts_of(rid), names, r["name"])
        for c in r["cites"]:
            tid = by_name[c["name"]]
            regs[tid]["cited_by"].append({"name": r["name"], "unit": r["unit"], "label": c["label"]})
    # 2) 新法規：找既有法規中提到它的地方
    new_set = set(new_names)
    if new_set:
        for r in regs.values():
            if r["id"] in changed_ids:
                continue
            hits = [c for c in find_citations(arts_of(r["id"]), {n: names[n] for n in new_set}, r["name"])]
            for c in hits:
                r["cites"].append(c)
                regs[by_name[c["name"]]]["cited_by"].append(
                    {"name": r["name"], "unit": r["unit"], "label": c["label"]})
    for r in regs.values():
        r["cited_by"].sort(key=lambda x: (x["unit"], x["name"]))
        con.execute("UPDATE regulations SET cites=?, cited_by=? WHERE id=?",
                    (json.dumps(r["cites"], ensure_ascii=False),
                     json.dumps(r["cited_by"], ensure_ascii=False), r["id"]))


# ---------------------------------------------------------------- 產生網頁
def read_overrides(base: Path) -> tuple[dict, dict]:
    status, unit = {}, {}
    f = base / "狀態更正.csv"
    if f.exists():
        for r in csv.DictReader(f.open(encoding="utf-8-sig")):
            status[r["法規名稱"].strip()] = r
    f = base / "單位更正.csv"
    if f.exists():
        for r in csv.DictReader(f.open(encoding="utf-8-sig")):
            unit[r["法規名稱"].strip()] = r["新單位"].strip()
    return status, unit


def export_data(con, generated: str, base: Path) -> dict:
    status_ov, unit_ov = read_overrides(base)
    regs = []
    for r in con.execute("SELECT * FROM regulations"):
        rid = r["id"]
        arts = [{"l": x["label"], "t": x["text"]} for x in
                con.execute("SELECT label, text FROM articles WHERE reg_id=? ORDER BY seq", (rid,))]
        vers = []
        for v in con.execute("SELECT * FROM versions WHERE reg_id=? ORDER BY seq", (rid,)):
            va = [] if v["cur"] else [{"l": x["label"], "t": x["text"]} for x in con.execute(
                "SELECT label, text FROM version_articles WHERE reg_id=? AND vseq=? ORDER BY seq",
                (rid, v["seq"]))]
            vers.append({"d": v["d"], "from": v["vfrom"], "to": v["vto"], "cur": bool(v["cur"]),
                         "n": v["n"], "arts": va})
        o = {"id": rid, "code": r["code"], "status": r["status"], "sdate": r["sdate"],
             "snote": r["snote"], "scope": r["scope"], "name": r["name"], "unit": r["unit"],
             "kind": r["kind"], "type": r["type"], "meeting": r["meeting"], "approved": r["approved"],
             "uploaded": r["uploaded"], "ay": r["ay"], "moe": r["moe"], "layer": r["layer"],
             "src": r["src"], "arts": arts, "revs": json.loads(r["revs"] or "[]"),
             "cites": json.loads(r["cites"] or "[]"), "citedBy": json.loads(r["cited_by"] or "[]"),
             "vers": vers, "tl": json.loads(r["tl"] or "[]")}
        if o["name"] in status_ov:
            s = status_ov[o["name"]]
            o["status"] = s.get("狀態", o["status"]).strip() or o["status"]
            o["sdate"] = (s.get("日期") or "").strip() or o["sdate"]
            o["snote"] = (s.get("說明") or "").strip() or o["snote"]
        if o["name"] in unit_ov:
            o["unit"] = unit_ov[o["name"]]
        regs.append(o)
    regs.sort(key=lambda x: (x["unit"], x["name"]))
    return {"generated": generated, "regs": regs}


def cmd_build_site(a):
    con = connect(Path(a.db))
    generated = a.generated or datetime.now().strftime("%Y-%m-%d %H:%M")
    data = export_data(con, generated, Path(a.db).resolve().parent)
    tpl = Path(a.template).read_bytes().decode("utf-8")
    if PLACEHOLDER not in tpl:
        sys.exit(f"{a.template} 找不到資料佔位符 {PLACEHOLDER}")
    js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    Path(a.out).write_bytes(tpl.replace(PLACEHOLDER, js, 1).encode("utf-8"))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('generated', ?)", (generated,))
    con.commit()
    print(f"已產生 {a.out}：{len(data['regs'])} 部法規（{generated}）")


def cmd_search(a):
    disk = connect(Path(a.db))
    con = sqlite3.connect(":memory:")   # 全文索引在記憶體裡建，不把 regs.db 撐大
    disk.backup(con)
    rebuild_fts(con)
    q = a.query
    if len(q) < 3:
        rows = con.execute("SELECT r.name, a.label, a.text FROM articles a JOIN regulations r ON r.id=a.reg_id "
                           "WHERE a.text LIKE ? LIMIT ?", (f"%{q}%", a.limit)).fetchall()
    else:
        rows = con.execute("SELECT name, label, text FROM regs_fts WHERE regs_fts MATCH ? LIMIT ?",
                           (f'"{q}"', a.limit)).fetchall()
    for r in rows:
        t = (r[2] or "").replace("\n", "")
        i = t.find(q)
        print(f"{r[0]} {r[1] or ''}：…{t[max(0, i - 20): i + 40]}…")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("restore"); p.add_argument("--html", default="index.html")
    p.add_argument("--db", default="regs.db"); p.add_argument("--force", action="store_true")
    p.set_defaults(f=cmd_restore)
    p = sp.add_parser("template"); p.add_argument("--html", default="index.html")
    p.add_argument("--out", default="template.html"); p.set_defaults(f=cmd_template)
    p = sp.add_parser("manifest"); p.add_argument("--inbox", required=True)
    p.add_argument("--db", default="regs.db"); p.add_argument("--force", action="store_true")
    p.set_defaults(f=cmd_manifest)
    p = sp.add_parser("ingest"); p.add_argument("--inbox", required=True)
    p.add_argument("--manifest"); p.add_argument("--batch"); p.add_argument("--db", default="regs.db")
    p.set_defaults(f=cmd_ingest)
    p = sp.add_parser("build-site"); p.add_argument("--db", default="regs.db")
    p.add_argument("--template", default="template.html"); p.add_argument("--out", default="index.html")
    p.add_argument("--generated"); p.set_defaults(f=cmd_build_site)
    p = sp.add_parser("search"); p.add_argument("query"); p.add_argument("--db", default="regs.db")
    p.add_argument("--limit", type=int, default=20); p.set_defaults(f=cmd_search)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
