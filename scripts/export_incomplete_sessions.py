"""
匯出「有對話但沒有完成登記」的 LINE 對話（唯讀，不寫任何資料）。

用法（需正式環境 SUPABASE_URL / SUPABASE_KEY，例如 railway run）：
    railway run .venv/bin/python scripts/export_incomplete_sessions.py --name 697 --since 2026-09-01

參數：
    --bot <id>     指定 bot_id
    --name <字>    用 bot 名稱關鍵字找（例如 697）；--bot 優先
    --since <日期> 從哪一天起（台灣時間，預設 2026-09-01）
    --out <路徑>   CSV 輸出位置（預設 exports/未完成對話_<bot>_<since>.csv）

輸出欄位：session_id、開始時間、最後互動時間、開始時段、已收集欄位、缺少欄位、
          停在哪一題、AI 最後問的那一題、客戶最後一句
姓名、電話、LINE ID 一律遮蔽（只輸出欄位「名稱」，不輸出欄位值）。
"""
import os
import re
import sys
import csv
import argparse
from collections import Counter
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import SUPABASE_URL, SUPABASE_KEY  # noqa: E402
from supabase import create_client  # noqa: E402

sb = create_client(SUPABASE_URL, SUPABASE_KEY)
TW = timezone(timedelta(hours=8))

# 「資料收齊」應有的欄位（債務資訊視同債務）
EXPECTED = ["姓名", "電話", "地區", "需求金額", "工作", "薪資", "用途", "債務"]
ALIASES = {"債務資訊": "債務", "負債": "債務", "收入": "薪資", "月收入": "薪資", "手機": "電話"}
SENSITIVE = ["姓名", "電話", "LINE ID"]

# 依序比對：AI 最後一個問句在問什麼
TOPICS = [
    ("確認摘要", ["是否正確", "資料正確", "以上資料", "確認一下以上", "有沒有需要修改"]),
    ("姓名", ["大名", "本名", "姓名", "全名", "真實姓名"]),
    ("電話", ["電話", "手機"]),
    ("LINE ID", ["LINE ID", "Line ID", "line id", "賴的ID", "LINE的ID"]),
    ("約訪／對保", ["約", "對保", "碰面", "見面", "幾點"]),
    ("債務", ["貸款或卡費", "負債", "債務", "遲繳", "呆帳", "協商", "其他貸款"]),
    ("用途", ["用途", "用在哪", "用在什麼"]),
    ("薪資", ["收入", "薪", "營業額", "月領", "發薪"]),
    ("工作", ["工作", "職業", "行業", "年資"]),
    ("需求金額", ["金額", "需要多少", "想借多少", "資金需求", "多少資金"]),
    ("地區", ["地區", "縣市", "哪個區", "住哪", "哪裡"]),
]

_PHONE_RE = re.compile(r"(?:\+?886[-\s]?9|09)\d{2}[-\s]?\d{3}[-\s]?\d{3}")
_SPLIT_RE = re.compile(r"(?<=[。！？!?\n])")


def _all(table, cols, build):
    out, i = [], 0
    while True:
        rows = build(sb.table(table).select(cols)).range(i, i + 999).execute().data or []
        out += rows
        if len(rows) < 1000:
            return out
        i += 1000


def _tw(iso):
    return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(TW)


def _mask(text, secrets):
    t = str(text or "")
    for s in secrets:
        if s and len(s) >= 2:
            t = t.replace(s, "***")
    return _PHONE_RE.sub("09********", t).replace("\n", " ").strip()


def _last_question(answer):
    """取 AI 回覆中最後一個問句；沒有問號就取最後一句。"""
    parts = [p.strip() for p in _SPLIT_RE.split(str(answer or "")) if p.strip()]
    qs = [p for p in parts if p.endswith(("？", "?"))]
    return (qs[-1] if qs else (parts[-1] if parts else ""))


def _topic(q):
    if not q:
        return "（AI 沒有回覆）"
    for name, kws in TOPICS:
        if any(k in q for k in kws):
            return name
    return "其他" if q.endswith(("？", "?")) else "（AI 最後不是問句）"


def _slot(dt, bh):
    days = bh.get("weekdays", [1, 2, 3, 4, 5])
    if dt.isoweekday() not in days:
        return "週末／非上班日"
    hm = dt.strftime("%H:%M")
    return "上班時間" if bh.get("start", "09:00") <= hm <= bh.get("end", "18:00") else "平日非上班時間"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bot")
    ap.add_argument("--name")
    ap.add_argument("--since", default="2026-09-01")
    ap.add_argument("--out")
    a = ap.parse_args()

    bots = sb.table("bots").select("id, name, business_hours").execute().data or []
    if a.bot:
        cands = [b for b in bots if b["id"] == a.bot]
    else:
        cands = [b for b in bots if a.name and a.name.lower() in str(b.get("name") or "").lower()]
    if len(cands) != 1:
        print("找不到或不只一個 bot，請用 --bot <id> 指定：")
        for b in cands:
            print(f"  {b['id']}  {b.get('name')}")
        return
    bot = cands[0]
    bid, bh = bot["id"], (bot.get("business_hours") or {})
    since_utc = datetime.strptime(a.since, "%Y-%m-%d").replace(tzinfo=TW).astimezone(timezone.utc).isoformat()

    convs = _all("conversations", "question, answer, session_id, created_at",
                 lambda q: q.eq("bot_id", bid).gte("created_at", since_utc).order("created_at"))
    subs = _all("submissions", "session_id, status, data, display_name",
                lambda q: q.eq("bot_id", bid))
    complete = {s["session_id"] for s in subs if s.get("status") == "complete"}
    partial = {s["session_id"]: s for s in subs if s.get("status") != "complete"}

    by = {}
    for c in convs:
        sid = str(c.get("session_id") or "")
        if sid.startswith(f"line_{bid}_"):
            by.setdefault(sid, []).append(c)

    rows, stop = [], Counter()
    n_none = n_some = 0
    for sid, msgs in by.items():
        if sid in complete:
            continue
        sub = partial.get(sid) or {}
        data = {str(k).strip(): v for k, v in (sub.get("data") or {}).items() if str(v).strip()}
        have = []
        for k in data:
            k2 = ALIASES.get(k, k)
            if k2 not in have:
                have.append(k2)
        missing = [f for f in EXPECTED if f not in have]
        secrets = [str(data.get(k, "")).strip() for k in data
                   if ALIASES.get(k, k) in SENSITIVE or k in SENSITIVE]
        secrets.append(str(sub.get("display_name") or "").strip())

        answered = [m for m in msgs if str(m.get("answer") or "").strip()]
        last_ai = _last_question(answered[-1]["answer"]) if answered else ""
        topic = _topic(last_ai)
        # 客戶最後一句；若是在回答姓名／電話／LINE ID，整句遮蔽
        last_cust = str(msgs[-1].get("question") or "")
        prev_ai = ""
        if len(answered) >= 2 and msgs[-1] is answered[-1]:
            prev_ai = _last_question(answered[-2]["answer"])
        elif answered and msgs[-1] is not answered[-1]:
            prev_ai = last_ai
        if last_cust.startswith("（系統事件"):
            last_cust = "（貼圖）"
        elif _topic(prev_ai) in SENSITIVE:
            last_cust = f"（已遮蔽：回答{_topic(prev_ai)}）"
        else:
            last_cust = _mask(last_cust, secrets)

        start, end = _tw(msgs[0]["created_at"]), _tw(msgs[-1]["created_at"])
        stop[topic] += 1
        if have:
            n_some += 1
        else:
            n_none += 1
        rows.append({
            "session_id": sid,
            "開始時間": start.strftime("%Y-%m-%d %H:%M"),
            "最後互動時間": end.strftime("%Y-%m-%d %H:%M"),
            "開始時段": _slot(start, bh),
            "已收集欄位": "、".join(have) or "（無）",
            "缺少欄位": "、".join(missing) or "（無）",
            "停在哪一題": topic,
            "AI最後問的那一題": _mask(last_ai, secrets)[:200],
            "客戶最後一句": last_cust[:200],
        })

    rows.sort(key=lambda r: r["開始時間"])
    out = a.out or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "exports", f"未完成對話_{bot.get('name')}_{a.since}起.csv")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["session_id"])
        w.writeheader()
        w.writerows(rows)

    total = len(rows)
    print(f"Bot：{bot.get('name')}（{bid}）　期間：{a.since} 起")
    print(f"期間內有對話的 LINE 客戶：{len(by)}　已完成：{len(by) - total}　未完成：{total}")
    print(f"  完全沒留資料就離開：{n_none}　有留部分資料：{n_some}")
    slots = Counter(r["開始時段"] for r in rows)
    print("  開始時段：" + "、".join(f"{k} {v}" for k, v in slots.most_common()))
    print("最常停在哪一題（前 5）：")
    for k, v in stop.most_common(5):
        print(f"  {k}：{v} 筆（{v * 100 // max(total, 1)}%）")
    print(f"CSV：{out}")


if __name__ == "__main__":
    main()
