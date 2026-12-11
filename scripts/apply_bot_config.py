"""
把一份設定檔（JSON）寫回指定 bot —— 套用新設定、開關測試名單，或用備份檔還原。

預設只「預覽差異」不寫入。

用法（railway run .venv/bin/python scripts/apply_bot_config.py ...）：
    --bot <id> --file <設定檔.json>                       只看差異，不寫入
    --bot <id> --file <設定檔.json> --preview-for U1,U2   測試名單：只有這些 LINE 帳號套用新版，其他客戶照舊
    --bot <id> --preview-off                              關閉測試名單
    --bot <id> --file <設定檔.json> --apply               正式套用到所有客戶（同時關閉測試名單）
    --bot <id> --file <備份檔.json> --apply               還原

會動到的欄位：system_prompt、collect_fields、card_template、off_hours_message、
business_hours、welcome_message、quick_replies，以及 extra_settings（進階開關，需先建立該欄位）。
"""
import os
import sys
import json
import difflib
import argparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import SUPABASE_URL, SUPABASE_KEY  # noqa: E402
from supabase import create_client  # noqa: E402

FIELDS = ["system_prompt", "collect_fields", "card_template", "off_hours_message",
          "business_hours", "welcome_message", "quick_replies"]


def _txt(v):
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=1, sort_keys=True)


def _diff(name, old, new):
    print(f"\n===== {name}：有差異 =====")
    for line in difflib.unified_diff(_txt(old or "").splitlines(), _txt(new).splitlines(),
                                     "目前", "檔案", lineterm="", n=1):
        print(line)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bot", required=True)
    ap.add_argument("--file")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--preview-for", dest="preview_for")
    ap.add_argument("--preview-off", dest="preview_off", action="store_true")
    a = ap.parse_args()

    sb = create_client(SUPABASE_URL, SUPABASE_KEY)
    cur = sb.table("bots").select("id, name, " + ", ".join(FIELDS)).eq("id", a.bot).execute().data
    if not cur:
        print("找不到 bot")
        return
    cur = cur[0]
    try:
        extra = sb.table("bots").select("extra_settings").eq("id", a.bot).execute().data[0].get("extra_settings") or {}
        has_extra = True
    except Exception:
        extra, has_extra = {}, False

    if a.preview_off:
        if not has_extra:
            print("extra_settings 欄位不存在，沒有測試名單可關。")
            return
        extra.pop("preview", None)
        sb.table("bots").update({"extra_settings": extra}).eq("id", a.bot).execute()
        print(f"已關閉「{cur.get('name')}」的測試名單。")
        return

    if not a.file:
        print("請用 --file 指定設定檔。")
        return
    new = json.load(open(a.file, encoding="utf-8"))
    if new.get("id") and new["id"] != a.bot:
        print(f"設定檔是給 bot {new['id']} 的，和 --bot {a.bot} 不同，停止。")
        return

    if a.preview_for:
        if not has_extra:
            print("extra_settings 欄位尚未建立，請先在 Supabase 執行建立欄位的 SQL。")
            return
        ids = [x.strip() for x in a.preview_for.split(",") if x.strip()]
        overrides = {f: new[f] for f in FIELDS if f in new}
        if isinstance(new.get("extra_settings"), dict):
            overrides["extra_settings"] = new["extra_settings"]
        extra["preview"] = {"line_user_ids": ids, "skip_webhook": True, "overrides": overrides}
        sb.table("bots").update({"extra_settings": extra}).eq("id", a.bot).execute()
        print(f"已開啟「{cur.get('name')}」測試名單：{len(ids)} 個 LINE 帳號套用新版（{', '.join(overrides)}）。")
        print("其他客戶完全照舊；測試名單的單不送合作方。")
        return

    patch = {}
    for f in FIELDS:
        if f in new and new[f] != cur.get(f):
            patch[f] = new[f]
            _diff(f, cur.get(f), new[f])
    # extra_settings：設定檔有寫就以檔案為準（備份檔沒有這個鍵 → 還原時清成空，回到全部關閉）
    target_extra = dict(new["extra_settings"]) if isinstance(new.get("extra_settings"), dict) else {}
    cur_extra_no_pv = {k: v for k, v in extra.items() if k != "preview"}
    if has_extra and (target_extra != cur_extra_no_pv or "preview" in extra):
        patch["extra_settings"] = target_extra
        _diff("extra_settings（進階開關；套用時會同時關閉測試名單）", cur_extra_no_pv, target_extra)
    elif not has_extra and target_extra:
        print("\n（注意：extra_settings 欄位尚未建立，進階開關這次不會寫入）")
    if not patch:
        print(f"{cur.get('name')}：設定與檔案完全相同，不需要寫入。")
        return
    if not a.apply:
        print(f"\n以上是預覽，沒有寫入。要套用到「{cur.get('name')}」請加 --apply。")
        return
    sb.table("bots").update(patch).eq("id", a.bot).execute()
    print(f"\n已寫入「{cur.get('name')}」：{', '.join(patch)}")


if __name__ == "__main__":
    main()
