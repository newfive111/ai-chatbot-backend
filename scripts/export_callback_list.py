"""
匯出「回撥名單」：收集中（未完成）、已有姓名和有效電話、且沒有任何完成單的客戶（唯讀）。

用法：
    railway run .venv/bin/python scripts/export_callback_list.py --name 697 --since 2026-10-15

注意：輸出含客戶姓名與電話（未遮蔽），僅供內部回撥使用，請勿外流。
"""
import os
import re
import sys
import csv
import argparse
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import SUPABASE_URL, SUPABASE_KEY  # noqa: E402
from supabase import create_client  # noqa: E402

sb = create_client(SUPABASE_URL, SUPABASE_KEY)
TW = timezone(timedelta(hours=8))
MAIN = ["姓名", "電話", "地區", "需求金額", "工作", "薪資"]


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


def _phone(v):
    d = re.sub(r"\D", "", str(v or ""))
    return d if re.fullmatch(r"09\d{8}", d) else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bot")
    ap.add_argument("--name")
    ap.add_argument("--since", default="2026-10-15")
    ap.add_argument("--out")
    a = ap.parse_args()

    bots = sb.table("bots").select("id, name").execute().data or []
    cands = [b for b in bots if (a.bot and b["id"] == a.bot) or
             (not a.bot and a.name and a.name.lower() in str(b.get("name") or "").lower())]
    if len(cands) != 1:
        print("找不到或不只一個 bot，請用 --bot <id> 指定。")
        return
    bot = cands[0]
    bid = bot["id"]
    since = datetime.strptime(a.since, "%Y-%m-%d").replace(tzinfo=TW)

    subs = _all("submissions", "session_id, status, data, created_at", lambda q: q.eq("bot_id", bid))
    done_sids = {s["session_id"] for s in subs if s.get("status") == "complete"}
    done_phones = {_phone((s.get("data") or {}).get("電話")) for s in subs if s.get("status") == "complete"} - {""}
    convs = _all("conversations", "question, session_id, created_at",
                 lambda q: q.eq("bot_id", bid).gte("created_at", since.astimezone(timezone.utc).isoformat())
                 .order("created_at"))
    by = {}
    for c in convs:
        by.setdefault(c.get("session_id"), []).append(c)

    rows, seen = [], set()
    skipped_done_phone = skipped_refused = 0
    for s in sorted(subs, key=lambda x: x.get("created_at") or ""):
        if s.get("status") == "complete" or s["session_id"] in done_sids:
            continue
        data = {str(k).strip(): str(v).strip() for k, v in (s.get("data") or {}).items() if str(v).strip()}
        name, phone = data.get("姓名", ""), _phone(data.get("電話"))
        msgs = by.get(s["session_id"]) or []
        if not name or not phone or not msgs:
            continue                      # 沒姓名／沒有效電話／這段期間沒有對話
        if "無工作婉拒" in data.get("標記", ""):
            skipped_refused += 1
            continue
        if phone in done_phones:
            skipped_done_phone += 1       # 同一支電話已在別的對話完成登記
            continue
        if phone in seen:
            continue
        seen.add(phone)
        last = next((str(m.get("question") or "") for m in reversed(msgs)
                     if not str(m.get("question") or "").startswith("（系統事件")), "")
        others = "；".join(f"{k}：{v}" for k, v in data.items() if k not in MAIN)
        rows.append({
            "開始時間": _tw(msgs[0]["created_at"]).strftime("%Y-%m-%d %H:%M"),
            "最後互動時間": _tw(msgs[-1]["created_at"]).strftime("%Y-%m-%d %H:%M"),
            "姓名": name,
            "電話": "'" + phone,           # 前置單引號：避免 Excel 把開頭的 0 吃掉
            "地區": data.get("地區", ""),
            "需求金額": data.get("需求金額", ""),
            "工作": data.get("工作", ""),
            "薪資": data.get("薪資", ""),
            "已收集的其他欄位": others,
            "客戶最後一句": last.replace("\n", " ")[:200],
        })

    rows.sort(key=lambda r: r["開始時間"], reverse=True)
    out = a.out or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "exports", f"回撥名單_{bot.get('name')}_{a.since}起.csv")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    cols = ["開始時間", "最後互動時間", "姓名", "電話", "地區", "需求金額", "工作", "薪資", "已收集的其他欄位", "客戶最後一句"]
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    print(f"Bot：{bot.get('name')}　期間：{a.since} 起")
    print(f"回撥名單：{len(rows)} 筆（另排除：同電話已在別處完成 {skipped_done_phone} 筆、無工作婉拒 {skipped_refused} 筆）")
    print(f"CSV：{out}")


if __name__ == "__main__":
    main()
