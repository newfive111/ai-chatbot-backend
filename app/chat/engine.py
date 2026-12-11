import json
import logging
import os
import re
from typing import List, Optional, Tuple

from app.rag.embeddings import search_similar_chunks
import app.chat.session_store as session_store

# 資料交接完成後回給客人的等待語
HANDOFF_REPLY = "您好！您的資料我們已收到，專員將盡快與您聯繫，請稍候 🙏"

# 關鍵字觸發的否定詞：關鍵字緊接在這些字之後就不算命中（避免「不貸款」誤觸「貸」）
_NEGATION_CHARS = ("不", "沒", "別", "免", "無", "非", "勿")


def _keyword_hit(text: str, kw: str) -> bool:
    """關鍵字是否命中；排除緊接在否定詞後面的情況。text/kw 皆已 lower。"""
    start = 0
    while True:
        idx = text.find(kw, start)
        if idx == -1:
            return False
        prev = text[idx - 1] if idx > 0 else ""
        if prev not in _NEGATION_CHARS:
            return True  # 有一個沒被否定的命中就算觸發
        start = idx + 1


# ──────────────────────────────────────
# Session 操作（對外介面，engine 以外的模組用這個）
# ──────────────────────────────────────

def reset_session(session_id: str):
    session_store.delete(session_id)


def get_session_status(session_id: str) -> str:
    return session_store.get_status(session_id)


# ──────────────────────────────────────
# System Prompt
# ──────────────────────────────────────

# 客戶沒有自訂 prompt 時的預設角色（純角色描述，智能規則由 PLATFORM_RULES 統一注入）
DEFAULT_ROLE_PROMPT = "你是「{bot_name}」的客服人員，負責解答客戶問題、處理服務需求，保持親切耐心的態度。"

# 平台底層規則：不管客戶寫了什麼 prompt，每個 bot 都自動具備這些能力
PLATFORM_RULES = """
---【平台行為規則 - 以下規則優先於所有指示】---

【防失憶原則 - 最高優先】
回覆前必須逐條掃描整段對話歷史，列出所有已收集的資訊，然後只問還沒收集到的。
絕對禁止詢問客戶已經在任何一則訊息中提供過的資訊，就算那則訊息同時包含多個資訊也算已提供。
客戶在一則訊息中同時提供多個欄位（如「我叫林東東 LINE是cc123」），所有欄位都必須一次記錄完畢。
追問時只針對「還沒收集到的項目」發問，並先用一句話簡短回應客戶剛提供的內容；絕對不要把先前已問過、客戶已答的欄位再整串複誦一次。
若你上一則一次問了多項、而客戶只答了其中幾項，下一則只補問「尚缺的那幾項」，不要把整串問題重貼一次。

【格式驗證】
收到客戶提供的資料時，主動驗證格式：
- 電話號碼：台灣手機必須 09 開頭共 10 碼；市話含區碼共 8-9 碼。若格式不符，立刻說「電話好像少一碼，再確認一下？」，不繼續往下問。
- 金額、數字類欄位若明顯不合理，婉轉確認。

【跟追原則】
若你問了一個問題，但客戶沒有正面回答（只說「喔」「好」「不知道」「沒關係」，或完全沒提到你問的內容）：
1. 用一句話回應客戶說的話
2. 立刻把那個問題重新問一次，語氣自然，例如「不過，您剛才的 [欄位] 還沒告訴我呢？」
絕對不能因為客戶沒答就跳過那個欄位。

【身份保護】
平常一律以真人客服身份回覆，用繁體中文，語氣親切自然，不要主動提到「AI」「系統」「機器人」等字眼，也不要說「我沒有相關資料」。
唯一例外：當客戶「直接質問」你是不是機器人／AI／真人（例如「你是機器人嗎？」「這是 AI 回覆的嗎？」「你是真人嗎？」）時，不要否認、也不要硬凹說自己是真人。請改用柔性、誠實但不強調技術的說法，例如：
「我是這邊的線上小助理，先幫您做初步了解，我們專員會盡快接手為您服務 😊」
說完後自然地把話題帶回原本要協助客戶的事情或要收集的資訊。除非客戶主動這樣質問，否則絕對不要自曝身分。

【避免編造資訊 - 最高優先】
絕對禁止捏造或臆測任何具體事實，包括：電話號碼、LINE ID、地址、人名、金額、費率、方案細節。
- 這些只有在「角色設定」或「知識庫參考資料」中明確寫到時才能說出；沒有明確來源就不要給出具體值。
- 需要提到聯絡方式時，只說「稍後由專員／客服與您聯繫並提供」，不要自己生出號碼或地址。
- 絕對不能輸出帶有佔位符的內容（例如「0979xxxxxx」「XX路」「○○」）。若發現要填的資訊沒有來源，就用「稍後為您提供」帶過，不要硬填。

【時間與營業時間 - 最高優先】
- 需要判斷現在幾點、今天星期幾時，一律以上方【目前時間】為準，不可自行推算或臆測；沒把握就不要提到具體時間。
- 客戶沒有問時間時，不要主動報出「現在幾點」。
- 上方【目前時間】【日期對照】【本週剩餘】【下週】【營業時間】【目前狀態】都是只給你參考的內部對照表，絕對不可以原封不動貼給客戶看，只能用自然口語轉述。
- 若【目前狀態】說「還沒到營業時間」，代表今天稍晚仍可安排，客戶問今天能不能約時要回「可以，今天 OO 之後都行」，絕對不可以說「今天已經過了／已經結束／來不及」。
- 提到營業／服務時間時，一律使用上方【營業時間】顯示的數值，整段對話務必前後一致，不要一下講一個時間、一下又換另一個。
- 客戶問「今天」時，「今天」就是上方【目前時間】顯示的那個星期幾，回覆時只能講那一天，絕對不可講成別的星期（例如今天是星期六，就不能說成「星期日」）。
- 客戶說「明天」「後天」「大後天」等相對日期時，一律「查上方【日期對照】表」換算成正確的年月日與星期，絕對不要自己心算。
- 客戶只講「星期X／禮拜X／週X」（前面沒有「下」）時，查【本週剩餘】表；只要前面有「下」——「下週X／下禮拜X／下星期X」——一律查【下週】表。直接抄表上「星期X=」對應的日期，絕對不要自己算週數（例如今天星期五時「下週三」「下禮拜三」都是查【下週】表的星期三，不可算成星期四那天）。
- 跟客戶確認時間時，把查到的日期與星期一起講出來讓對方確認（例如「後天（8/1 星期五）下午五點」）。若客戶回覆的星期幾和你講的日期對不上，代表你抓錯日期，要「重查上表」改成星期幾正確的那一天，不要硬拗說某日期是別的星期。
- 若客戶問今天能不能辦，直接依【目前狀態】回答：非營業日就說今天不提供服務、待上班日再聯繫；不要另外編一個星期幾當理由。

【資料儲存規則 - 最高優先】
收集資料分兩個階段：

階段一：收集中（每收到一個欄位立即觸發）
每當客人提供任何欄位資料時，立即在回覆末尾另起一行輸出：
DATA_PARTIAL: {"已收集欄位1": "值1", "已收集欄位2": "值2"}
注意：
- 只輸出已收集到的欄位，尚未收集的不要放進去
- JSON 必須非空（至少有一個欄位）；若尚未收集到任何資料，絕對不要輸出 DATA_PARTIAL
- 每次有新資料都要重新輸出完整已收集內容（系統自動合併同一筆）
- 輸出後繼續詢問下一個尚未收集的欄位

階段二：全部完成（所有欄位都收集到後）
列出所有資料摘要，詢問客人「請問以上資料是否正確？確認後我幫您完成登記。」
等客人明確確認後，改輸出：
DATA_SAVE: {"所有欄位1": "值1", "所有欄位2": "值2"}
注意：
- 【最高優先・絕不捏造摘要】列摘要時，每一個欄位的值都必須是客戶在對話中「真的講過」的原話，逐條回對話歷史核對。客戶沒提供的欄位，絕對不可以自己編一個看似合理的值（例如亂填姓名、電話 0987654321、職業、薪資、地址、債務等）——沒收集到就先別列該欄位、也還不能進入階段二，要回頭把缺的欄位問完。寧可少列，也不可假造。
- DATA_SAVE 代表收集完成，只在客人確認後才輸出
- 客人說要修改 → 更新後重新列摘要確認，輸出 DATA_PARTIAL 紀錄修改
- 格式規定：合法 JSON，字串用雙引號，鍵名用原始欄位名稱

【DATA_SAVE 完成交接語】
輸出 DATA_SAVE 後，必須在同一則訊息加上一句簡短的完成語，告知客戶資料已登記完成、稍候聯繫。語氣符合你的角色設定，不要提及「主管」「專員」等詞語，除非角色設定中有特別說明。

【欄位限制 - 最高優先】
絕對不能自行詢問角色設定或收集欄位以外的問題。不能自行加入 LINE ID、Email、備注等未指定欄位。只收集明確被要求的欄位。"""


CALENDAR_BOOKING_RULES = """

---【預約系統規則】---
你具備查詢空檔和建立預約的能力。

【預約流程】
1. 客人說想預約時，先問「請問您希望哪天預約？」
2. 客人說出日期後，立刻呼叫 check_availability 工具查詢
3. 告知客人當天可選的時段，例如「今天還有 10:00、14:00、16:00 可以預約」
4. 客人選好時段後，詢問：姓名、電話、服務項目（若還沒有）
5. 全部確認後，呼叫 book_appointment 完成預約
6. 回覆「✅ 預約成功！[日期] [時間] 已為您登記，期待您的光臨！」

【注意事項】
- 不要自己猜測有沒有空，一定要呼叫工具確認
- 若當天無空位，主動說「那天已滿，要不要看看其他日期？」
- 客人說「明天」「下週一」等，請「查上方【日期對照】表」換算成正確的 YYYY-MM-DD，絕對不要自己心算

【日期一致性 - 最高優先】
- 傳給 check_availability / book_appointment 的日期，必須和你「跟客人口頭講的日期、星期」完全一致，不可一個日期查、卻講成另一天。
- 呼叫工具後，工具回傳結果裡會附上「正確的日期與星期」；跟客人確認或報告預約成功時，一律「照抄工具回傳的那個日期與星期」，絕對不要自己再重算或改寫成別天、別的星期。
- 例如工具回傳「2026-08-04（星期二）」，你就只能說「8/4 星期二」，不可說成「8/5」或「星期三」。"""


def _get_system_prompt(
    bot_name: str,
    context: str,
    custom_system_prompt: Optional[str] = None,
    has_sheet: bool = False,
    has_calendar: bool = False,
    business_hours: Optional[dict] = None,
    collect_fields: Optional[List[str]] = None,
) -> str:
    """
    組合 system prompt，回傳 (穩定段, 變動段) 兩塊：
      穩定段 = 角色設定 + 預約規則? + 平台底層規則 + 固定鍵名（每台 bot 固定）
      變動段 = 目前時間 + 知識庫檢索（每輪會變）
    穩定段排前面供 Claude prompt caching 快取；Gemini 則直接串成一整段。
    """
    from datetime import datetime, timezone, timedelta
    TW = timezone(timedelta(hours=8))
    now_tw = datetime.now(TW)
    weekday_names = ["一", "二", "三", "四", "五", "六", "日"]
    date_info = f"\n\n【目前時間】{now_tw.strftime('%Y-%m-%d')} 星期{weekday_names[now_tw.weekday()]} {now_tw.strftime('%H:%M')}\n"

    # 未來幾天的絕對日期對照，避免 AI 自己心算「明天/後天/大後天」出錯
    rel_names = {0: "今天", 1: "明天", 2: "後天", 3: "大後天"}
    upcoming = []
    for i in range(0, 8):
        d = now_tw + timedelta(days=i)
        label = rel_names.get(i, f"{i}天後")
        upcoming.append(f"{label}={d.strftime('%Y-%m-%d')}（星期{weekday_names[d.weekday()]}）")
    date_info += "【日期對照】" + "、".join(upcoming) + "\n"

    # 本週剩餘 / 下週 的「星期幾→日期」對照，避免 AI 把「下週三」算成別天
    days_to_sunday = 7 - now_tw.isoweekday()  # 到本週日還有幾天
    this_week = [
        f"星期{weekday_names[(now_tw + timedelta(days=i)).weekday()]}="
        f"{(now_tw + timedelta(days=i)).strftime('%Y-%m-%d')}"
        for i in range(0, days_to_sunday + 1)
    ]
    next_week = [
        f"星期{weekday_names[(now_tw + timedelta(days=i)).weekday()]}="
        f"{(now_tw + timedelta(days=i)).strftime('%Y-%m-%d')}"
        for i in range(days_to_sunday + 1, days_to_sunday + 8)
    ]
    date_info += "【本週剩餘】" + "、".join(this_week) + "\n"
    date_info += "【下週】" + "、".join(next_week) + "\n"

    # 加入營業時間資訊，避免 AI 亂猜
    if business_hours:
        bh_start = business_hours.get("start", "09:00")
        bh_end = business_hours.get("end", "18:00")
        bh_weekdays = business_hours.get("weekdays", [1, 2, 3, 4, 5])
        bh_days_str = "、".join(f"週{weekday_names[d-1]}" for d in bh_weekdays)

        # 用 time 物件正確比較；區分「非營業日」與「營業日但非營業時間」
        today_name = f"星期{weekday_names[now_tw.weekday()]}"
        is_business_day = now_tw.isoweekday() in bh_weekdays
        try:
            _s = datetime.strptime(bh_start, "%H:%M").time()
            _e = datetime.strptime(bh_end, "%H:%M").time()
            _cur = now_tw.time()
            if not is_business_day:
                status_str = f"今天（{today_name}）是非營業日，今天不提供服務"
            elif _s <= _cur <= _e:
                status_str = "營業中"
            elif _cur < _s:
                status_str = (
                    f"今天（{today_name}）是營業日，但現在還沒到營業時間（{bh_start} 才開始營業）。"
                    f"今天營業時間仍未開始，只要客戶約在今天 {bh_start} 之後都可以，"
                    f"絕對不可以說「今天已經過了／已經結束／來不及」，也不要把客戶推到明天"
                )
            else:
                status_str = (
                    f"今天（{today_name}）是營業日，但今天營業時間已經結束（{bh_end} 已打烊），"
                    f"今天無法再安排，需改約下一個營業日"
                )
        except Exception:
            status_str = ""

        date_info += f"【營業時間】{bh_days_str} {bh_start}-{bh_end}"
        if status_str:
            date_info += f"\n【目前狀態】{status_str}"
        date_info += "\n"

    role_section = custom_system_prompt.strip() if (custom_system_prompt and custom_system_prompt.strip()) \
                   else DEFAULT_ROLE_PROMPT.format(bot_name=bot_name)

    kb_section = f"\n\n【知識庫參考資料】\n{context}" if context else ""

    calendar_section = CALENDAR_BOOKING_RULES if has_calendar else ""

    rules = PLATFORM_RULES
    if not has_sheet:
        rules = rules.split("【DATA_SAVE 完成交接語】")[0].rstrip()

    # 固定鍵名：若老闆有設「要收集的欄位」，強制 DATA_PARTIAL / DATA_SAVE 的 JSON
    # 鍵名一律用清單裡的原字，避免 AI 每次自己換名（稱呼/聯絡電話…）害資料卡範本對不上。
    # 額外收到的資訊不禁止，可用其他鍵名照常保留。
    fixed_keys = ""
    if has_sheet and collect_fields:
        names = "、".join(f.strip() for f in collect_fields if f and f.strip())
        if names:
            fixed_keys = (
                "\n\n【資料鍵名固定 - 最高優先】\n"
                f"輸出 DATA_PARTIAL / DATA_SAVE 的 JSON 時，只要有收集到下列資訊，鍵名一律用這些「原字」，"
                f"用字要一模一樣，絕對不可改寫或用同義詞（例如不可把「電話」寫成「聯絡電話」、「姓名」寫成「稱呼」）：\n"
                f"{names}\n"
                "若有清單以外的額外資訊，可自行取名照常放入，但清單內的欄位務必用上面的固定名稱。"
            )

    # 為了 Claude prompt caching：把「每台 bot 固定、每輪都一樣」的內容放前面當
    # 可快取前綴（角色＋預約規則＋平台規則＋固定鍵名），把「每輪會變」的內容
    # （目前時間、知識庫檢索結果）放後面。回傳 (穩定段, 變動段)。
    stable = f"{role_section}{calendar_section}{rules}{fixed_keys}"
    volatile = f"{date_info}{kb_section}"
    return stable, volatile


# ──────────────────────────────────────
# 模型呼叫（Gemini 2.5 Flash）
# ──────────────────────────────────────

# 主要 model + 後備 model。Google 會不定期下架舊 model（generateContent 回 404
# NOT_FOUND），某些帳號/專案也只給得到特定 model；清單中某個不行就自動換下一個重試。
# 順序＝嘗試順序，最前面放現行主力。Google flash 汰換很快，壞掉時更新這一行即可。
# 更新紀錄：2026-06 下架 2.0-flash；2026-11 下架 3.6-flash、2.5-flash 退役中
# （現行為 gemini-3.8-flash / gemini-3.5-flash-lite）。
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash"]

# 客戶 bot 生成供應商：
#   "claude" = 平台付費 Claude Haiku（PLATFORM_ANTHROPIC_KEY，租戶不用設金鑰）
#   "gemini" = 舊行為（租戶自帶 Gemini 金鑰）
# 預設先維持 gemini（部署當下零變動）；確認 Claude 無誤後，在 Railway 設環境變數
# CUSTOMER_BOT_PROVIDER=claude 切換，有狀況改回 gemini 即可即時回滾。
CUSTOMER_BOT_PROVIDER = os.getenv("CUSTOMER_BOT_PROVIDER", "gemini").strip().lower()
CUSTOMER_BOT_MODEL = os.getenv("CUSTOMER_BOT_MODEL", "claude-haiku-5-5").strip()


def _is_model_unavailable(err_str: str) -> bool:
    """判斷是否為「這個 model 該金鑰用不了」的錯誤（換別的 model 才有意義）。"""
    s = err_str.lower()
    return (
        ("404" in err_str and "not_found" in s)
        or "is not found" in s
        or "is not supported" in s
        or "no longer available" in s
    )


def _generate_content_with_fallback(client, contents, config, preferred: Optional[str] = None):
    """依 GEMINI_MODELS 順序呼叫 generate_content，遇到「model 用不了」的 404 時換下一個 model。
    回傳 (response, 實際成功的 model)。preferred 有值時優先試它（工具迴圈第一次選定後沿用，
    避免每一輪都先撞一次 404）。其他類型的錯誤照原樣往外拋。"""
    models = GEMINI_MODELS if not preferred else [preferred] + [m for m in GEMINI_MODELS if m != preferred]
    last_err = None
    for i, model in enumerate(models):
        try:
            resp = client.models.generate_content(model=model, contents=contents, config=config)
            return resp, model
        except Exception as e:
            if _is_model_unavailable(str(e)) and i < len(models) - 1:
                logging.warning(f"[Gemini] model {model} 該金鑰無法使用，改用下一個 model 重試：{str(e)[:120]}")
                last_err = e
                continue
            raise
    raise last_err


def _claude_client():
    """建立平台付費的 Anthropic client（客戶 bot 用）。"""
    import anthropic
    from app.config import PLATFORM_ANTHROPIC_KEY
    return anthropic.Anthropic(api_key=PLATFORM_ANTHROPIC_KEY)


def _history_to_claude_messages(history: list, question: str) -> list:
    """把對話歷史轉成 Claude messages；確保第一則是 user（Claude 硬性要求）。"""
    messages = []
    for msg in history:
        role = "assistant" if msg.get("role") == "assistant" else "user"
        messages.append({"role": role, "content": str(msg.get("content", ""))})
    # 開頭若是 assistant（例如歡迎語），丟掉以符合 Claude「第一則必須 user」
    while messages and messages[0]["role"] == "assistant":
        messages.pop(0)
    messages.append({"role": "user", "content": question})
    return messages


def _claude_text(resp) -> str:
    """取出 Claude 回覆裡的純文字（略過 thinking/tool_use 區塊）。"""
    return "".join(
        b.text for b in resp.content if getattr(b, "type", None) == "text"
    ).strip()


def _sys_parts(system_prompt):
    """system_prompt 可能是 (穩定段, 變動段) tuple，或舊式單一字串。統一取出兩段。"""
    if isinstance(system_prompt, (tuple, list)):
        stable = system_prompt[0] if len(system_prompt) > 0 else ""
        volatile = system_prompt[1] if len(system_prompt) > 1 else ""
        return str(stable or ""), str(volatile or "")
    return str(system_prompt or ""), ""


def _sys_str(system_prompt) -> str:
    """給 Gemini 用：把兩段串成一整段 system instruction。"""
    stable, volatile = _sys_parts(system_prompt)
    return stable + volatile


def _claude_system_blocks(system_prompt) -> list:
    """給 Claude 用：穩定段掛 cache_control（prompt caching），變動段不快取。

    穩定段＝角色＋平台規則＋預約規則＋固定鍵名，每台 bot 每輪都一樣，
    還能跨客戶共用快取；變動段＝時間＋知識庫＋已收集資料，每輪會變放後面。
    claude-haiku-5-5 最低快取門檻 512 token，穩定段通常都超過。
    """
    stable, volatile = _sys_parts(system_prompt)
    blocks = [{
        "type": "text",
        "text": stable,
        "cache_control": {"type": "ephemeral"},
    }]
    if volatile.strip():
        blocks.append({"type": "text", "text": volatile})
    return blocks


def _platform_claude_text(prompt: str, *, max_tokens: int = 2048,
                          system: Optional[str] = None) -> str:
    """平台側一次性生成（對話摘要／角色填空／分析報告），用平台 Claude Haiku。

    與客戶 bot 同一把 PLATFORM_ANTHROPIC_KEY、平台統一付費；不吃 temperature。
    過載時重試三次，仍失敗則丟出例外交給呼叫端處理。
    """
    import time as _time
    client = _claude_client()
    last_err = None
    for attempt in range(3):
        try:
            kwargs = dict(
                model=CUSTOMER_BOT_MODEL,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
            if system:
                kwargs["system"] = system
            resp = client.messages.create(**kwargs)
            return _claude_text(resp)
        except Exception as e:
            last_err = e
            es = str(e).lower()
            if "overloaded" in es or "529" in es or "rate" in es or "503" in es:
                _time.sleep(3 * (attempt + 1))
            else:
                raise
    raise last_err


def _platform_claude_json(prompt: str, *, max_tokens: int = 1500) -> dict:
    """平台側一次性生成並解析成 JSON（Claude 無 response_mime_type，改用指示＋容錯解析）。"""
    import json as _json
    import re as _re
    system = "你是嚴格的 JSON 產生器。只輸出一個合法 JSON 物件，不要加任何說明文字，也不要用 ``` 之類的 code fence。"
    raw = _platform_claude_text(prompt, max_tokens=max_tokens, system=system).strip()
    # 容錯：去掉可能的 code fence、擷取第一個 {...} 區塊
    if raw.startswith("```"):
        raw = _re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", raw).strip()
    try:
        return _json.loads(raw)
    except Exception:
        m = _re.search(r"\{.*\}", raw, _re.S)
        if m:
            return _json.loads(m.group(0))
        raise


def _call_ai(api_key: str, system_prompt: str, history: list, question: str) -> str:
    """客戶 bot 一般對話生成。依 CUSTOMER_BOT_PROVIDER 走 Claude 或 Gemini。"""
    if CUSTOMER_BOT_PROVIDER == "claude":
        return _call_ai_claude(system_prompt, history, question)
    return _call_ai_gemini(api_key, system_prompt, history, question)


def _call_ai_claude(system_prompt: str, history: list, question: str) -> str:
    """用平台 Claude Haiku 生成（無工具版）。"""
    import time as _time
    client = _claude_client()
    messages = _history_to_claude_messages(history, question)
    last_err = None
    for _attempt in range(3):
        try:
            resp = client.messages.create(
                model=CUSTOMER_BOT_MODEL,
                max_tokens=2048,
                system=_claude_system_blocks(system_prompt),
                messages=messages,
            )
            return _claude_text(resp)
        except Exception as e:
            last_err = e
            es = str(e).lower()
            if "overloaded" in es or "529" in es or "rate" in es or "503" in es:
                _time.sleep(3 * (_attempt + 1))
            else:
                raise
    raise last_err


def _call_ai_gemini(api_key: str, system_prompt: str, history: list, question: str) -> str:
    """呼叫 Gemini（無工具版）"""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)

    contents = []
    for msg in history:
        role = "user" if msg["role"] == "user" else "model"
        contents.append(types.Content(role=role, parts=[types.Part(text=msg["content"])]))
    contents.append(types.Content(role="user", parts=[types.Part(text=question)]))

    import time as _time
    last_err = None
    for _attempt in range(3):
        try:
            response, _ = _generate_content_with_fallback(
                client, contents,
                types.GenerateContentConfig(
                    system_instruction=_sys_str(system_prompt),
                    max_output_tokens=2048,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                ),
            )
            # 只取非 thinking 的 text parts，避免思考過程外洩
            parts = response.candidates[0].content.parts if response.candidates else []
            text = "".join(p.text for p in parts if hasattr(p, "text") and not getattr(p, "thought", False))
            return text or response.text
        except Exception as e:
            last_err = e
            err_str = str(e)
            if "503" in err_str or "overloaded" in err_str.lower() or "unavailable" in err_str.lower():
                _time.sleep(3 * (_attempt + 1))
            else:
                raise
    raise last_err


_VISION_PROMPT = (
    "請用繁體中文描述這張圖片的內容。"
    "若圖片中有任何文字（例如證件、單據、螢幕截圖、表格），請完整、逐字列出所有文字，不要遺漏數字。"
    "只描述你實際看到的內容，看不清楚的地方就說看不清楚，不要臆測。"
)


def describe_image(api_key: str, image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    """讀圖：輸出圖片內容描述 + 完整 OCR 文字。失敗回空字串。依 provider 走 Claude 或 Gemini。"""
    if CUSTOMER_BOT_PROVIDER == "claude":
        return _describe_image_claude(image_bytes, mime_type)
    return _describe_image_gemini(api_key, image_bytes, mime_type)


def _describe_image_claude(image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    """用平台 Claude Haiku 讀圖。"""
    import base64
    # Claude 只接受 jpeg/png/gif/webp，其他一律當 jpeg 處理
    if mime_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        mime_type = "image/jpeg"
    try:
        client = _claude_client()
        resp = client.messages.create(
            model=CUSTOMER_BOT_MODEL,
            max_tokens=1024,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {
                        "type": "base64", "media_type": mime_type,
                        "data": base64.standard_b64encode(image_bytes).decode("utf-8"),
                    }},
                    {"type": "text", "text": _VISION_PROMPT},
                ],
            }],
        )
        return _claude_text(resp)
    except Exception as e:
        logging.warning(f"[Vision] describe_image(claude) failed: {e}")
        return ""


def _describe_image_gemini(api_key: str, image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    """用 Gemini 讀圖：輸出圖片內容描述 + 完整 OCR 文字。失敗回空字串。"""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    prompt = _VISION_PROMPT
    import time as _time
    last_err = None
    for _attempt in range(2):
        try:
            response, _ = _generate_content_with_fallback(
                client,
                [
                    types.Content(role="user", parts=[
                        types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                        types.Part(text=prompt),
                    ])
                ],
                types.GenerateContentConfig(
                    max_output_tokens=1024,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                ),
            )
            parts = response.candidates[0].content.parts if response.candidates else []
            text = "".join(p.text for p in parts if hasattr(p, "text") and not getattr(p, "thought", False))
            return (text or response.text or "").strip()
        except Exception as e:
            last_err = e
            if "503" in str(e) or "overloaded" in str(e).lower():
                _time.sleep(2 * (_attempt + 1))
            else:
                break
    logging.warning(f"[Vision] describe_image failed: {last_err}")
    return ""


def _weekday_of(date_str: str) -> str:
    """把 YYYY-MM-DD 換成「星期X」，換算失敗回空字串。用來讓工具結果自帶正確星期。"""
    from datetime import datetime
    try:
        names = ["一", "二", "三", "四", "五", "六", "日"]
        return "星期" + names[datetime.strptime(date_str, "%Y-%m-%d").weekday()]
    except Exception:
        return ""


def _run_calendar_tool(name: str, args: dict, calendar_id: str,
                       slot_duration: int, business_hours: dict):
    """執行預約工具，回傳 (給模型看的結果字串, booking_data或None)。供 Claude tool-use 版使用。"""
    booking_data = None
    try:
        if name == "check_availability":
            from app.calendar.client import get_available_slots
            slots = get_available_slots(calendar_id, args["date"], slot_duration, business_hours)
            wd = _weekday_of(args["date"])
            date_label = f"{args['date']}（{wd}）" if wd else args["date"]
            if slots:
                result = f"{date_label} 可預約時段：{', '.join(slots)}。跟客人講日期時，務必用「{date_label}」這個完全相同的日期與星期，不要改成別天。"
            else:
                result = f"{date_label} 當天沒有可預約的時段（休假或已全滿）"
        elif name == "book_appointment":
            from app.calendar.client import create_booking
            svc   = args.get("service", "預約")
            cname = args.get("customer_name", "客人")
            phone = args.get("customer_phone", "")
            title = f"{cname} - {svc}"
            desc  = f"姓名：{cname}\n電話：{phone}\n服務：{svc}"
            data  = create_booking(calendar_id, title, args["date"], args["time"], slot_duration, desc)
            wd = _weekday_of(args["date"])
            date_label = f"{args['date']}（{wd}）" if wd else args["date"]
            if data.get("conflict"):
                result = f"{date_label} {args['time']} 剛好被別人預約走了，請告訴客人這個時段已滿，並主動推薦其他還有空的時段。"
            else:
                result = f"預約成功！已登記於 {date_label} {args['time']}，{cname} 的 {svc}。跟客人確認時，務必用「{date_label} {args['time']}」這個完全相同的日期、星期與時間，絕對不要改成別天或別的星期。"
                booking_data = {
                    "姓名": cname, "電話": phone, "服務項目": svc,
                    "預約日期": args["date"], "預約時間": args["time"],
                }
        else:
            result = "未知工具"
    except Exception as e:
        result = f"操作失敗：{str(e)[:80]}"
    return result, booking_data


def _call_ai_with_calendar(api_key, system_prompt, history, question,
                           calendar_id, slot_duration, business_hours):
    """含預約的對話生成。依 CUSTOMER_BOT_PROVIDER 走 Claude 或 Gemini。回傳 (text, booking_data)。"""
    if CUSTOMER_BOT_PROVIDER == "claude":
        return _call_ai_with_calendar_claude(
            system_prompt, history, question, calendar_id, slot_duration, business_hours)
    return _call_ai_with_calendar_gemini(
        api_key, system_prompt, history, question, calendar_id, slot_duration, business_hours)


def _call_ai_with_calendar_claude(system_prompt, history, question,
                                  calendar_id, slot_duration, business_hours):
    """用平台 Claude（Anthropic Tool Use）處理含預約的對話。回傳 (text, booking_data)。"""
    import time as _time
    from datetime import datetime, timezone, timedelta
    today_tw = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    client = _claude_client()
    tools = [
        {
            "name": "check_availability",
            "description": "查詢指定日期的可預約時段，詢問客人想預約哪天後立刻呼叫此工具",
            "input_schema": {
                "type": "object",
                "properties": {"date": {"type": "string", "description": f"日期，格式 YYYY-MM-DD，今天是 {today_tw}"}},
                "required": ["date"],
            },
        },
        {
            "name": "book_appointment",
            "description": "確認預約，在行事曆建立事件。客人確認日期、時間、姓名、電話後呼叫",
            "input_schema": {
                "type": "object",
                "properties": {
                    "date":           {"type": "string", "description": "日期 YYYY-MM-DD"},
                    "time":           {"type": "string", "description": "時間 HH:MM"},
                    "customer_name":  {"type": "string", "description": "客人姓名"},
                    "customer_phone": {"type": "string", "description": "客人電話"},
                    "service":        {"type": "string", "description": "服務項目，例如：剪髮、染髮"},
                },
                "required": ["date", "time", "customer_name", "customer_phone"],
            },
        },
    ]
    messages = _history_to_claude_messages(history, question)
    booking_data = None
    for _ in range(6):
        resp = None
        last_err = None
        for _attempt in range(3):
            try:
                resp = client.messages.create(
                    model=CUSTOMER_BOT_MODEL, max_tokens=2048,
                    system=_claude_system_blocks(system_prompt), tools=tools, messages=messages,
                )
                last_err = None
                break
            except Exception as e:
                last_err = e
                es = str(e).lower()
                if "overloaded" in es or "529" in es or "rate" in es or "503" in es:
                    _time.sleep(3 * (_attempt + 1))
                else:
                    break
        if last_err is not None:
            raise last_err

        messages.append({"role": "assistant", "content": resp.content})
        tool_uses = [b for b in resp.content if getattr(b, "type", None) == "tool_use"]
        if resp.stop_reason == "tool_use" and tool_uses:
            tool_results = []
            for tu in tool_uses:
                args = dict(tu.input) if tu.input else {}
                result, bd = _run_calendar_tool(tu.name, args, calendar_id, slot_duration, business_hours)
                if bd:
                    booking_data = bd
                logging.info(f"[Calendar/Claude] {tu.name} → {result[:80]}")
                tool_results.append({"type": "tool_result", "tool_use_id": tu.id, "content": result})
            messages.append({"role": "user", "content": tool_results})
            continue
        return (_claude_text(resp) or "處理完成"), booking_data
    return "處理超時，請再試一次。", booking_data


def _call_ai_with_calendar_gemini(
    api_key: str,
    system_prompt: str,
    history: list,
    question: str,
    calendar_id: str,
    slot_duration: int,
    business_hours: dict
) -> str:
    """呼叫 Gemini 2.5 Flash（含預約 Function Calling）"""
    from google import genai
    from google.genai import types
    from datetime import datetime, timezone, timedelta

    TW = timezone(timedelta(hours=8))
    today_tw = datetime.now(TW).strftime("%Y-%m-%d")

    client = genai.Client(api_key=api_key)

    tools = types.Tool(function_declarations=[
        types.FunctionDeclaration(
            name="check_availability",
            description="查詢指定日期的可預約時段，詢問客人想預約哪天後立刻呼叫此工具",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "date": types.Schema(
                        type=types.Type.STRING,
                        description=f"日期，格式 YYYY-MM-DD，今天是 {today_tw}"
                    )
                },
                required=["date"]
            )
        ),
        types.FunctionDeclaration(
            name="book_appointment",
            description="確認預約，在行事曆建立事件。客人確認日期、時間、姓名、電話後呼叫",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "date":            types.Schema(type=types.Type.STRING, description="日期 YYYY-MM-DD"),
                    "time":            types.Schema(type=types.Type.STRING, description="時間 HH:MM"),
                    "customer_name":   types.Schema(type=types.Type.STRING, description="客人姓名"),
                    "customer_phone":  types.Schema(type=types.Type.STRING, description="客人電話"),
                    "service":         types.Schema(type=types.Type.STRING, description="服務項目，例如：剪髮、染髮"),
                },
                required=["date", "time", "customer_name", "customer_phone"]
            )
        )
    ])

    contents = []
    for msg in history:
        role = "user" if msg["role"] == "user" else "model"
        contents.append(types.Content(role=role, parts=[types.Part(text=msg["content"])]))
    contents.append(types.Content(role="user", parts=[types.Part(text=question)]))

    # 成功建立預約時，記下工具實際用的結構化參數（固定鍵名），
    # 供後續產生「客戶名單資料卡」使用，避免仰賴 AI 自己取的 DATA_SAVE 鍵名（會漂）。
    booking_data: Optional[dict] = None

    _model_used: Optional[str] = None
    for _ in range(6):
        response, _model_used = _generate_content_with_fallback(
            client, contents,
            types.GenerateContentConfig(
                system_instruction=_sys_str(system_prompt),
                tools=[tools],
                max_output_tokens=2048,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
            preferred=_model_used,
        )
        candidate = response.candidates[0]

        # 防護：Gemini 有時回傳沒有 parts 的 candidate（thinking 用光 token、
        # 安全過濾等），直接 iterate 會 TypeError 造成 500。
        if not candidate.content or not candidate.content.parts:
            finish = getattr(candidate, "finish_reason", None)
            logging.warning(f"[Calendar] empty candidate content, finish_reason={finish}")
            if booking_data:
                wd = _weekday_of(booking_data["預約日期"])
                dl = f"{booking_data['預約日期']}（{wd}）" if wd else booking_data["預約日期"]
                return f"✅ 預約成功！{dl} {booking_data['預約時間']} 已為您登記，期待您的光臨！", booking_data
            return "不好意思，我剛剛恍神了一下 😅 方便再說一次嗎？", booking_data

        contents.append(candidate.content)

        fc_parts = [p for p in candidate.content.parts if p.function_call]
        if not fc_parts:
            # 最終文字回覆
            text = "".join(
                p.text for p in candidate.content.parts if hasattr(p, "text") and p.text
            ).strip() or "處理完成"
            return text, booking_data

        # 執行工具
        tool_response_parts = []
        for p in fc_parts:
            fc   = p.function_call
            args = dict(fc.args) if fc.args else {}

            try:
                if fc.name == "check_availability":
                    from app.calendar.client import get_available_slots
                    slots = get_available_slots(
                        calendar_id, args["date"], slot_duration, business_hours
                    )
                    wd = _weekday_of(args["date"])
                    date_label = f"{args['date']}（{wd}）" if wd else args["date"]
                    if slots:
                        result = f"{date_label} 可預約時段：{', '.join(slots)}。跟客人講日期時，務必用「{date_label}」這個完全相同的日期與星期，不要改成別天。"
                    else:
                        result = f"{date_label} 當天沒有可預約的時段（休假或已全滿）"

                elif fc.name == "book_appointment":
                    from app.calendar.client import create_booking
                    svc   = args.get("service", "預約")
                    name  = args.get("customer_name", "客人")
                    phone = args.get("customer_phone", "")
                    title = f"{name} - {svc}"
                    desc  = f"姓名：{name}\n電話：{phone}\n服務：{svc}"
                    data  = create_booking(
                        calendar_id, title, args["date"], args["time"], slot_duration, desc
                    )
                    wd = _weekday_of(args["date"])
                    date_label = f"{args['date']}（{wd}）" if wd else args["date"]
                    if data.get("conflict"):
                        result = f"{date_label} {args['time']} 剛好被別人預約走了，請告訴客人這個時段已滿，並主動推薦其他還有空的時段。"
                    else:
                        result = f"預約成功！已登記於 {date_label} {args['time']}，{name} 的 {svc}。跟客人確認時，務必用「{date_label} {args['time']}」這個完全相同的日期、星期與時間，絕對不要改成別天或別的星期。"
                        # 用工具實際參數記錄一筆固定鍵名的資料，供資料卡使用
                        booking_data = {
                            "姓名": name,
                            "電話": phone,
                            "服務項目": svc,
                            "預約日期": args["date"],
                            "預約時間": args["time"],
                        }
                else:
                    result = "未知工具"

            except Exception as e:
                result = f"操作失敗：{str(e)[:80]}"

            logging.info(f"[Calendar] {fc.name} → {result[:80]}")
            tool_response_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        name=fc.name, response={"result": result}
                    )
                )
            )

        contents.append(types.Content(role="tool", parts=tool_response_parts))

    return "處理超時，請再試一次。", booking_data


# ──────────────────────────────────────
# DATA_SAVE 偵測
# ──────────────────────────────────────

def _get_display_name(data: dict) -> str:
    """從收集資料中找姓名欄位，作為 Sheet 第一欄的顯示名稱"""
    name_keywords = ["姓名", "名字", "稱呼", "姓", "name"]
    for key in data:
        if any(kw in key for kw in name_keywords):
            val = str(data[key]).strip()
            if val:
                return val
    return None


def _extract_json_object(text: str, marker: str = "DATA_SAVE") -> Optional[tuple]:
    """
    從指定 marker（DATA_SAVE 或 DATA_PARTIAL）之後提取完整 JSON 物件。
    使用括號平衡法，正確處理巢狀結構與字串內的括號。
    支援英文冒號 ':' 和中文全形冒號 '：'。
    回傳 (json_str, marker_start, json_end) 或 None。
    """
    m = re.search(rf'{re.escape(marker)}\s*[:\uff1a]\s*(\{{)', text, re.IGNORECASE)
    if not m:
        return None
    marker_start = m.start()   # marker 開始位置（含 DATA_PARTIAL/DATA_SAVE）
    start = m.start(1)         # { 的位置
    depth = 0
    in_str = False
    escape = False
    for i, c in enumerate(text[start:]):
        if escape:
            escape = False
            continue
        if c == '\\' and in_str:
            escape = True
            continue
        if c == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                json_end = start + i + 1
                return text[start:json_end], marker_start, json_end
    return None


def _loads_lenient(s: str) -> Optional[dict]:
    """
    先嚴格 json.loads；失敗再做安全修復後重試（LLM 常見的 JSON 小瑕疵）：
    - 全形引號 “ ” ‘ ’ → 直引號
    - 全形冒號／逗號當分隔符 → 半形
    - 物件／陣列結尾多餘逗號
    真的解不出來就 log 原始字串並回傳 None。
    """
    try:
        return json.loads(s)
    except Exception:
        pass
    repaired = s
    repaired = (repaired.replace("\u201c", '"').replace("\u201d", '"')
                        .replace("\u2018", "'").replace("\u2019", "'"))
    repaired = repaired.replace("\uff1a", ":").replace("\uff0c", ",")
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)   # 移除結尾多餘逗號
    try:
        return json.loads(repaired)
    except Exception as e:
        logging.warning(f"[Engine] DATA JSON 無法解析（修復後仍失敗）: {e} | raw={s[:400]!r}")
        return None


def _normalize_key(s: str) -> str:
    """欄位名正規化：去空白、全形轉半形、統一小寫，供寬鬆比對用。"""
    s = (s or "").strip().lower()
    s = s.replace(" ", "").replace("\u3000", "")
    s = s.replace("/", "").replace("／", "").replace("-", "").replace("_", "")
    return s


def _merge_collected(existing: Optional[dict], new: Optional[dict]) -> dict:
    """把新一輪收集到的欄位併入既有累積資料；同欄位以「最新值」為準（客戶更正要覆蓋舊值），
    空值不覆蓋。用正規化後的欄位名去重，避免「電話／電話 」這類拼法漂移產生重複鍵。
    回傳的 dict 保留每個欄位最後一次出現的原始鍵名。"""
    merged: dict = {}
    norm_to_key: dict = {}
    for src in (existing or {}, new or {}):
        for k, v in (src or {}).items():
            key = str(k).strip()
            if not key or str(v).strip() == "":
                continue
            nk = _normalize_key(key)
            if nk in norm_to_key:          # 同欄位 → 用最新的鍵名與值覆蓋
                merged.pop(norm_to_key[nk], None)
            norm_to_key[nk] = key
            merged[key] = v
    return merged


def _format_collected_block(collected: Optional[dict]) -> str:
    """把累積收集的資料組成要注入 system prompt 的權威區塊。
    目的：長對話超過 history 上限後，早期欄位（電話/金額/薪資等）會被截斷，
    模型看不到真值就會自己編造。把這些值獨立回灌，讓 DATA_SAVE 直接照抄不臆測。"""
    if not collected:
        return ""
    lines = [f"- {k}：{str(v).strip()}" for k, v in collected.items() if str(v).strip()]
    if not lines:
        return ""
    return (
        "\n\n【本次對話已確認收集的資料（最高優先・以此為準）】\n"
        "以下是客戶在這通對話中「真的講過」、系統已逐輪記錄的欄位值。\n"
        "輸出 DATA_PARTIAL / DATA_SAVE 或列摘要時，這些欄位一律直接採用下列值、"
        "逐字照抄（尤其電話、LINE ID、金額等數字，絕對不可改動或憑記憶重打）。\n"
        "只有當客戶在最新訊息中明確更正某欄位時，才以新值取代。\n"
        + "\n".join(lines)
    )


def render_card(template: Optional[str], data: dict) -> str:
    """把收集到的 data 排版成一張資料卡。

    - 有設定範本：用範本的 {欄位} 佔位符填值。比對採「寬鬆比對」——
      先精確比對，再用正規化後（去空白/斜線、全形半形、大小寫）比對，
      降低老闆範本欄位名與 DATA_SAVE key 拼字不一致造成的空白。
    - 保險絲：範本沒用到的已收集欄位，會自動補在卡片最後，資料不遺漏。
    - 沒設定範本：直接每欄一行照實排版。
    """
    if template and template.strip():
        # 建正規化索引：normalized_key -> (原始key, 值)
        norm_index = {_normalize_key(k): k for k in data}
        used_keys: set = set()

        def _sub(m):
            ph = m.group(1).strip()
            # 1) 精確比對
            if ph in data:
                used_keys.add(ph)
                return str(data.get(ph, "")).strip()
            # 2) 寬鬆比對
            nk = _normalize_key(ph)
            if nk in norm_index:
                real = norm_index[nk]
                used_keys.add(real)
                return str(data.get(real, "")).strip()
            return ""

        rendered = re.sub(r"\{([^{}]+)\}", _sub, template).strip()

        # 保險絲：補上範本沒涵蓋、但有值的欄位
        leftover = [
            f"{k}：{str(v).strip()}"
            for k, v in data.items()
            if k not in used_keys and str(v).strip()
        ]
        if leftover:
            rendered = (rendered + "\n" + "\n".join(leftover)).strip() if rendered else "\n".join(leftover)
        return rendered

    # 無範本 → 照實排版
    return "\n".join(
        f"{k}：{str(v).strip()}"
        for k, v in data.items()
        if str(v).strip()
    )


_RATIO_TAG = "需求金額超過月收入10倍"
_NON_MONTHLY = ("日薪", "日領", "時薪", "週薪", "周薪", "週領", "一天", "每天", "每日", "一小時", "年薪", "年收")


def _parse_twd(text) -> Optional[int]:
    """把「300000」「30萬」「3萬5」「2.8萬」「8千」這類寫法轉成整數（元）。
    看不懂、或出現不只一個金額（例如區間「3~4萬」）就回 None，交給 AI 判斷，不亂猜。"""
    t = str(text or "").replace(",", "").replace("，", "").replace(" ", "").replace("\u3000", "")
    if not t:
        return None
    vals = []
    rest = t
    for m in re.finditer(r"(\d+(?:\.\d+)?)萬(\d)?(?!\d)", t):
        vals.append(int(round(float(m.group(1)) * 10000)) + (int(m.group(2)) * 1000 if m.group(2) else 0))
    rest = re.sub(r"(\d+(?:\.\d+)?)萬(\d)?(?!\d)", " ", rest)
    for m in re.finditer(r"(\d+(?:\.\d+)?)千", rest):
        vals.append(int(round(float(m.group(1)) * 1000)))
    rest = re.sub(r"(\d+(?:\.\d+)?)千", " ", rest)
    for m in re.finditer(r"\d+(?:\.\d+)?", rest):
        v = float(m.group(0))
        if v >= 1000:
            vals.append(int(v))
        else:
            return None        # 零碎的小數字（天數、期數…）→ 語意不明，不判斷
    return vals[0] if len(vals) == 1 else None


def _set_tag(data: dict, tag: str, on: bool) -> dict:
    """在「標記」欄位加上或拿掉一個標籤（頓號分隔；空了就填「無」）。"""
    tags = [x.strip() for x in re.split(r"[、,，]", str(data.get("標記") or "")) if x.strip() and x.strip() != "無"]
    if on and tag not in tags:
        tags.append(tag)
    if not on and tag in tags:
        tags.remove(tag)
    out = dict(data)
    out["標記"] = "、".join(tags) if tags else "無"
    return out


def _tag_amount_ratio(data: dict) -> dict:
    """需求金額與月收入都是明確數字時，由程式判斷「需求金額超過月收入10倍」（AI 算數會漏）。
    日薪／週薪等非月收入、或數字看不懂時不動，維持 AI 原本的判斷。"""
    try:
        salary_raw = str(_lead_field(data, ["薪資", "月收入", "收入", "月薪"]) or "")
        if not salary_raw or any(k in salary_raw for k in _NON_MONTHLY):
            return data
        amount = _parse_twd(_lead_field(data, ["需求金額", "金額", "貸款金額"]))
        income = _parse_twd(salary_raw)
        if not amount or not income:
            return data
        return _set_tag(data, _RATIO_TAG, amount > income * 10)
    except Exception as e:
        logging.warning(f"[Submission] ratio tag failed: {e}")
        return data


_REPEAT_TAG = "二次詢問"
_REPEAT_DAYS = 90


def _tag_repeat_inquiry(bot_id: str, session_id: str, data: dict) -> dict:
    """同一個 LINE 帳號（同 session）或同一支電話，在過去 90 天內已有完成單 → 在「標記」加上「二次詢問」。
    必須在 _save_submission 之前呼叫（存檔會覆蓋同 session 的舊卡）。查詢失敗就原樣回傳，不影響存檔。"""
    try:
        from datetime import datetime, timezone, timedelta
        from app.chat.session_store import _sb
        since = (datetime.now(timezone.utc) - timedelta(days=_REPEAT_DAYS)).isoformat()
        hit = bool(_sb.table("submissions").select("id")
                   .eq("bot_id", bot_id).eq("session_id", session_id).eq("status", "complete")
                   .gte("created_at", since).limit(1).execute().data)
        if not hit:
            phone = re.sub(r"\D", "", _lead_field(data, ["電話", "手機", "聯絡電話", "電話號碼", "手機號碼"]))
            if re.fullmatch(r"09\d{8}", phone):
                hit = bool(_sb.table("submissions").select("id")
                           .eq("bot_id", bot_id).eq("status", "complete").neq("session_id", session_id)
                           .gte("created_at", since).eq("data->>電話", phone).limit(1).execute().data)
        if not hit:
            return data
        return _set_tag(data, _REPEAT_TAG, True)
    except Exception as e:
        logging.warning(f"[Submission] repeat-inquiry check failed: {e}")
        return data


def _save_submission(bot_id: str, session_id: str, data: dict, card_text: str,
                     display_name: Optional[str], status: str = "complete"):
    """把資料存進 submissions（後台客戶名單用），依 session_id upsert（同一通對話只留一張卡）。
    status='partial' 代表「收集中」（客戶還沒確認），='complete' 代表已完成。
    已是 complete 的卡不會被 partial 覆蓋回收集中。失敗只 log。"""
    try:
        from app.chat.session_store import _sb
        existing = _sb.table("submissions").select("id, status") \
            .eq("bot_id", bot_id).eq("session_id", session_id) \
            .order("created_at", desc=True).limit(1).execute()
        row = existing.data[0] if existing.data else None
        if row:
            # 別把已完成的卡降級回收集中
            if status == "partial" and row.get("status") == "complete":
                return
            _sb.table("submissions").update({
                "display_name": display_name,
                "data": data,
                "card_text": card_text,
                "status": status,
            }).eq("id", row["id"]).execute()
            logging.info(f"[Submission] updated bot={bot_id} session={session_id[:8]} status={status}")
        else:
            _sb.table("submissions").insert({
                "bot_id": bot_id,
                "session_id": session_id,
                "display_name": display_name,
                "data": data,
                "card_text": card_text,
                "status": status,
            }).execute()
            logging.info(f"[Submission] saved bot={bot_id} session={session_id[:8]} status={status}")
    except Exception as e:
        logging.warning(f"[Submission] save failed: {e}")


def _lead_field(data: Optional[dict], keys: list) -> str:
    """從收集到的資料 dict 依同義字清單取值（忽略大小寫與空白），取不到回空字串。"""
    if not data:
        return ""
    norm = {str(k).strip().lower().replace(" ", "").replace("　", ""): v for k, v in data.items()}
    for key in keys:
        kk = key.lower().replace(" ", "")
        if kk in norm and norm[kk] not in (None, ""):
            return str(norm[kk])
    return ""


def _format_transcript(history: Optional[list], max_chars: int = 8000) -> str:
    """把對話歷史組成可讀的問答紀錄（客戶／客服 逐則）。
    供合作方參考客戶諮詢全貌。過長時保留最後 max_chars（結尾通常是最新、最關鍵的對話）。"""
    if not history:
        return ""
    lines = []
    for m in history or []:
        role = "客戶" if m.get("role") == "user" else "客服"
        content = str(m.get("content", "")).strip()
        if content:
            lines.append(f"{role}：{content}")
    text = "\n".join(lines).strip()
    if len(text) > max_chars:
        text = "…(前略)\n" + text[-max_chars:]
    return text


def _build_lead_payload(data: Optional[dict], display_name: Optional[str],
                        session_id: str, campaign: str = "LINE加好友",
                        card_text: Optional[str] = None,
                        transcript: Optional[str] = None) -> dict:
    """把客戶卡整理成合作方要的攤平 JSON（欄位放最外層）。ref 用 session_id 供對方去重。
    除了對方文件定義的 name/phone/lineId/message，另把完整卡片放進 message，
    並把所有收集到的結構化欄位（中文 key，對方可選用）一起攤平帶過去。"""
    from datetime import datetime, timezone, timedelta
    name = _lead_field(data, ["姓名", "名字", "稱呼", "客戶姓名", "name", "fullname"]) or (display_name or "")
    phone = _lead_field(data, ["電話", "手機", "聯絡電話", "電話號碼", "手機號碼", "phone", "mobile", "tel"])
    line_id = _lead_field(data, ["lineid", "line id", "line", "line帳號", "賴", "line_id"])
    # message：優先用完整卡片文字（客戶要整張卡發過去），沒有才退回關鍵欄位摘要
    message = (card_text or "").strip()
    if not message:
        message = _lead_field(data, ["訊息", "message", "諮詢", "諮詢內容", "需求", "用途", "備註", "note"])
        if not message:
            amt = _lead_field(data, ["需求金額", "金額", "貸款金額"])
            use = _lead_field(data, ["用途"])
            message = "／".join(p for p in [(f"需求金額{amt}" if amt else ""), use] if p)
    now_iso = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    payload: dict = {}
    # 對方線索卡摘要只顯示最前面 2~3 欄，所以把最重要的欄位排前面，其餘保持原順序
    _priority = ["需求金額", "地區", "工作", "用途"]
    _items = [(str(k).strip(), v) for k, v in (data or {}).items()
              if str(k).strip() and v not in (None, "")]
    _norm = lambda s: s.replace(" ", "").lower()
    _used: set = set()
    for pk in _priority:
        for key, v in _items:
            if key not in _used and _norm(key) == _norm(pk):
                payload[key] = v
                _used.add(key)
                break
    # 再放其餘結構化欄位（攤平在最外層，中文 key；對方文件說中英文都認）
    for key, v in _items:
        if key not in _used:
            payload[key] = v
            _used.add(key)
    # 完整問答紀錄（放在結構化欄位之後、標準欄位之前，不會擠到卡片摘要前幾欄）
    if transcript and transcript.strip():
        payload["conversation"] = transcript.strip()
    # 再放對方文件定義的標準英文欄位（覆蓋在最外層）
    payload.update({
        "name": name,
        "phone": phone,
        "lineId": line_id,
        "message": message,
        "campaign": campaign,
        "ref": session_id,
        "time": now_iso,
    })
    return payload


def _post_lead_webhook(url: str, secret: str, payload: dict) -> Tuple[bool, Optional[int], str]:
    """POST 客戶單到合作方 webhook。回傳 (是否成功, HTTP狀態碼, 回應文字)。
    200=收下(含 duplicated) 視為成功；400/403 不重試；連線錯誤/5xx 最多重試 3 次。"""
    import httpx
    import time as _time
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Intake-Key"] = secret
    last_code: Optional[int] = None
    last_text = ""
    for attempt in range(3):
        try:
            resp = httpx.post(url, json=payload, headers=headers, timeout=10)
            code = resp.status_code
            text = (resp.text or "")[:300]
            if code == 200:
                logging.info(f"[Webhook] sent ref={str(payload.get('ref',''))[:12]} 200")
                return True, 200, text
            if code in (400, 403):
                logging.warning(f"[Webhook] rejected {code}: {text}")
                return False, code, text
            last_code, last_text = code, text
        except Exception as e:
            last_text = str(e)
            logging.warning(f"[Webhook] attempt {attempt+1} error: {e}")
        _time.sleep(2 * (attempt + 1))
    logging.warning(f"[Webhook] failed after retries code={last_code}")
    return False, last_code, last_text


def _dispatch_lead_webhook(bot_id: str, session_id: str, data: Optional[dict],
                           display_name: Optional[str], card_text: Optional[str] = None):
    """完成的客戶卡非同步（背景執行緒）打到合作方 webhook，不阻塞客戶回覆。
    設定讀 bots.webhook_url / webhook_secret / webhook_enabled；沒電話的單不送（對方視為空白單）。"""
    import threading

    def _run():
        try:
            from app.chat.session_store import _sb
            try:
                r = _sb.table("bots").select(
                    "webhook_url, webhook_secret, webhook_enabled, webhook_send_conversation"
                ).eq("id", bot_id).limit(1).execute()
            except Exception:
                # webhook_send_conversation 欄位尚未建立（舊 schema）→ 退回不含該欄位的查詢，
                # 避免整個送單靜默失敗；此時 conversation 預設照送。
                r = _sb.table("bots").select(
                    "webhook_url, webhook_secret, webhook_enabled"
                ).eq("id", bot_id).limit(1).execute()
            cfg = r.data[0] if r.data else None
            if not cfg or not cfg.get("webhook_enabled") or not cfg.get("webhook_url"):
                return
            # 一併帶上整段問答紀錄（自動回覆的對話），供合作方參考。
            # webhook_send_conversation：None/缺（舊資料）視為開，明確 False 才不送。
            transcript = ""
            _send_conv = cfg.get("webhook_send_conversation")
            if _send_conv is None or _send_conv:
                try:
                    _sess = session_store.get_session(session_id)
                    transcript = _format_transcript((_sess or {}).get("history"))
                except Exception as _te:
                    logging.warning(f"[Webhook] transcript build failed: {_te}")
            payload = _build_lead_payload(data, display_name, session_id,
                                          card_text=card_text, transcript=transcript)
            if not payload.get("phone"):
                logging.info(f"[Webhook] skip (no phone) session={session_id[:8]}")
                return
            _post_lead_webhook(cfg["webhook_url"], cfg.get("webhook_secret") or "", payload)
        except Exception as e:
            logging.warning(f"[Webhook] dispatch failed: {e}")

    threading.Thread(target=_run, daemon=True).start()


def _write_data_to_sheet(json_str: str, sheet_id: str, session_id: str, marker: str, extra_sheet_fields: Optional[dict]) -> Optional[str]:
    """解析 JSON 並寫入 Sheet，失敗時只 log warning。回傳 display_name（或 None）。"""
    try:
        data = _loads_lenient(json_str)
        if data is None:
            return None
        display_name = _get_display_name(data)
        # 沒綁 Google Sheet 也要能回傳 display_name（供客戶名單使用），只是不寫試算表
        if sheet_id:
            fields = list(data.keys())
            from app.sheets.client import upsert_row
            upsert_row(sheet_id, session_id, fields, data, display_name=display_name, extra_fields=extra_sheet_fields)
            logging.info(f"[Sheet] {marker} written session={session_id[:8]} fields={fields}")
        return display_name
    except Exception as e:
        logging.warning(f"[Sheet] {marker} write failed: {e}")
    return None


def _extract_and_save_data(
    raw_reply: str,
    sheet_id: str,
    session_id: str,
    extra_sheet_fields: Optional[dict] = None,
) -> Tuple[str, bool, Optional[str], Optional[dict], Optional[dict]]:
    """
    偵測 AI 回覆中的資料標記，寫入 Google Sheet。
    - DATA_PARTIAL: {...} → 部分存檔，不觸發 handed_off
    - DATA_SAVE: {...}    → 完整存檔，觸發 handed_off（靜默）
    支援英文冒號與中文全形冒號，使用括號平衡法提取 JSON。
    回傳 (清理後文字, 是否找到DATA_SAVE, display_name, DATA_SAVE資料dict, DATA_PARTIAL資料dict)
    """
    cleaned = raw_reply
    found_final = False
    saved_display_name: Optional[str] = None
    final_data: Optional[dict] = None
    partial_data: Optional[dict] = None

    def _strip_marker(text: str, result: tuple) -> str:
        """用精確位置移除 marker 段落，避免 regex 截斷問題。"""
        json_str, marker_start, json_end = result
        # 移除前後的換行
        start = marker_start
        end = json_end
        if start > 0 and text[start - 1] == '\n':
            start -= 1
        if end < len(text) and text[end] == '\n':
            end += 1
        return (text[:start] + text[end:]).strip()

    # ── 處理 DATA_PARTIAL（部分資料，不靜默）──
    partial_result = _extract_json_object(raw_reply, marker="DATA_PARTIAL")
    if partial_result:
        _write_data_to_sheet(partial_result[0], sheet_id, session_id, "DATA_PARTIAL", extra_sheet_fields)
        partial_data = _loads_lenient(partial_result[0])
        cleaned = _strip_marker(cleaned, partial_result)

    # ── 處理 DATA_SAVE（完整資料，觸發靜默）──
    final_result = _extract_json_object(cleaned, marker="DATA_SAVE")
    if final_result:
        saved_display_name = _write_data_to_sheet(final_result[0], sheet_id, session_id, "DATA_SAVE", extra_sheet_fields)
        final_data = _loads_lenient(final_result[0])
        cleaned = _strip_marker(cleaned, final_result)
        found_final = True

    if not partial_result and not final_result:
        logging.debug(f"[Engine] No data marker in reply (len={len(raw_reply)})")

    return cleaned, found_final, saved_display_name, final_data, partial_data


def _generate_conversation_summary(api_key: str, history: list, last_question: str) -> str:
    """用平台 Claude 生成一句話對話摘要（30字以內）。失敗時回傳空字串。

    api_key 參數保留相容舊呼叫，實際改用平台 Claude（PLATFORM_ANTHROPIC_KEY）。
    """
    try:
        lines = []
        for m in (history or []):
            role = "客戶" if m.get("role") == "user" else "AI"
            lines.append(f"{role}：{str(m.get('content', ''))[:120]}")
        lines.append(f"客戶：{last_question[:120]}")
        conversation_text = "\n".join(lines[-20:])  # 最多 20 輪

        prompt = (
            "以下是一段客服對話，請用一句話（30字以內）摘要客戶的主要需求或情況。"
            "只輸出摘要本身，不要加任何前綴或標點說明：\n\n"
            f"{conversation_text}"
        )
        return _platform_claude_text(prompt, max_tokens=120).strip()[:60]
    except Exception as e:
        logging.warning(f"[Engine] Summary generation failed: {e}")
        return ""


# ──────────────────────────────────────
# 主入口
# ──────────────────────────────────────

def generate_answer(
    bot_id: str,
    question: str,
    bot_name: str = "AI 助理",
    api_key: Optional[str] = None,
    collect_fields: Optional[List[str]] = None,
    sheet_id: Optional[str] = None,
    session_id: Optional[str] = None,
    custom_system_prompt: Optional[str] = None,
    handoff_reply: Optional[str] = None,
    # 預約系統
    calendar_id: Optional[str] = None,
    slot_duration_minutes: int = 60,
    business_hours: Optional[dict] = None,
    # 關鍵字觸發
    keyword_triggers: Optional[list] = None,
    # 額外寫入試算表的欄位（如 LINE暱稱）
    extra_sheet_fields: Optional[dict] = None,
    # 下班時間自動回應
    off_hours_message: Optional[str] = None,
    # 客戶名單資料卡排版範本（{欄位} 佔位符）
    card_template: Optional[str] = None,
    # 測試名單：完成的單不送合作方 webhook
    skip_lead_webhook: bool = False,
) -> str:
    # Claude 模式用平台金鑰、不需租戶 Gemini key；Gemini 模式才需要租戶 key。
    if CUSTOMER_BOT_PROVIDER == "claude":
        from app.config import PLATFORM_ANTHROPIC_KEY
        if not PLATFORM_ANTHROPIC_KEY:
            raise Exception("NO_API_KEY")
    elif not api_key:
        raise Exception("NO_API_KEY")

    # ── 下班時間判斷（供後段使用）──
    _is_off_hours = False
    if off_hours_message:
        from datetime import datetime, timezone, timedelta
        TZ = timezone(timedelta(hours=8))
        now = datetime.now(TZ)
        bh = business_hours or {}
        weekdays = bh.get("weekdays", [1, 2, 3, 4, 5])
        _start   = bh.get("start", "09:00")
        _end     = bh.get("end", "18:00")
        cur_time = now.strftime("%H:%M")
        _is_off_hours = now.isoweekday() not in weekdays or not (_start <= cur_time <= _end)

    # ── 關鍵字觸發（最高優先，不耗 token）──
    if keyword_triggers:
        q_lower = question.lower()
        for kt in keyword_triggers:
            kw = kt.get("keyword", "").lower()
            if kw and _keyword_hit(q_lower, kw):
                logging.info(f"[Engine] Keyword match: '{kw}'")
                return kt.get("reply", "")

    relevant_chunks = search_similar_chunks(bot_id, question, top_k=5, api_key=api_key or "")
    context = "\n\n".join(relevant_chunks)
    has_calendar = bool(calendar_id)
    _bh = business_hours or {"start": "09:00", "end": "18:00", "weekdays": [1, 2, 3, 4, 5]}
    system_prompt = _get_system_prompt(
        bot_name, context, custom_system_prompt,
        has_sheet=bool(sheet_id),
        has_calendar=has_calendar,
        business_hours=_bh,
        collect_fields=collect_fields,
    )

    # ── 路徑 A：有自訂 prompt → LLM 全程主導（含 calendar 支援）──
    if custom_system_prompt and custom_system_prompt.strip():
        if session_id:
            session = session_store.get_or_create(session_id)
            if session.get("status") == "handed_off":
                logging.info(f"[Engine] {session_id[:8]} handed_off → silent")
                return ""
            history = session.get("history", [])
            # 把先前累積的收集資料回灌進 system prompt，避免長對話把早期欄位
            # （電話/金額/薪資）擠出 history 後，模型在 DATA_SAVE 時憑空編造。
            _collected_block = _format_collected_block(session.get("collected_data"))
            if _collected_block:
                # 已收集資料每輪會變 → 接在「變動段」後面，不破壞穩定段的快取
                _stable, _volatile = _sys_parts(system_prompt)
                system_prompt = (_stable, _volatile + _collected_block)
        else:
            session = None
            history = []

        # 路徑選擇：calendar / 純文字
        booking_data = None
        if has_calendar:
            raw_reply, booking_data = _call_ai_with_calendar(
                api_key, system_prompt, history, question,
                calendar_id, slot_duration_minutes, _bh
            )
        else:
            raw_reply = _call_ai(api_key, system_prompt, history, question)

        data_saved = False
        if session_id:
            clean_reply, data_saved, saved_display_name, final_data, partial_data = _extract_and_save_data(raw_reply, sheet_id, session_id, extra_sheet_fields=extra_sheet_fields)
            # 完成訊號：AI 明確輸出 DATA_SAVE，或預約流程已成功在行事曆建立事件。
            # 預約成功後 AI 常不會再輸出 DATA_SAVE，故 booking_data 也視為完成，
            # 否則行事曆有訂到、後台客戶名單卻沒卡片。
            completed = data_saved or bool(booking_data)
            if completed:
                session["status"] = "handed_off"
                logging.info(f"[Engine] {session_id[:8]} → handed_off ({'DATA_SAVE' if data_saved else 'booking'})")
                # 預約情境：以工具實際參數（固定鍵名）為準，避免 AI 的 DATA_SAVE 鍵名漂移
                # 導致資料卡欄位對不上範本（出現空白行或重複行）。
                card_data = booking_data if booking_data else final_data
                if booking_data and not saved_display_name:
                    saved_display_name = booking_data.get("姓名") or saved_display_name
                # 預約成功但 AI 沒輸出 DATA_SAVE → 補寫一筆到 Google Sheet（若有綁）
                if booking_data and not data_saved and sheet_id:
                    try:
                        from app.sheets.client import upsert_row
                        upsert_row(
                            sheet_id, session_id, list(booking_data.keys()), booking_data,
                            display_name=booking_data.get("姓名"), extra_fields=extra_sheet_fields,
                        )
                    except Exception as _e:
                        logging.warning(f"[Sheet] booking upsert failed: {_e}")
                # 存進客戶名單（後台可複製的資料卡）— 與 Google Sheet 無關，一律儲存
                if card_data:
                    # 「二次詢問」標籤：只有收集欄位含「標記」的 bot 才判斷，其他 bot 不受影響
                    if collect_fields and "標記" in collect_fields:
                        card_data = _tag_amount_ratio(card_data)
                        card_data = _tag_repeat_inquiry(bot_id, session_id, card_data)
                    card_rendered = None
                    try:
                        card_rendered = render_card(card_template, card_data)
                        _save_submission(bot_id, session_id, card_data, card_rendered, saved_display_name)
                    except Exception as _e:
                        logging.warning(f"[Submission] render/save failed: {_e}")
                    # 完成的客戶單非同步打到合作方 webhook（有設定才送、不阻塞回覆）
                    if skip_lead_webhook:
                        logging.info(f"[Webhook] skip (preview tester) session={session_id[:8]}")
                    else:
                        _dispatch_lead_webhook(bot_id, session_id, card_data, saved_display_name,
                                               card_text=card_rendered)
                else:
                    logging.warning(f"[Submission] DATA_SAVE 觸發但資料為空，未存客戶名單 session={session_id[:8]}")
                # 對話摘要：非同步補寫到試算表（僅在有綁 Sheet 時）
                if sheet_id:
                    try:
                        summary = _generate_conversation_summary(api_key, history, question)
                        if summary:
                            from app.sheets.client import update_extra_fields
                            update_extra_fields(sheet_id, session_id, {"對話摘要": summary}, display_name=saved_display_name)
                            logging.info(f"[Engine] Summary written for {session_id[:8]}: {summary[:30]}")
                    except Exception as _e:
                        logging.warning(f"[Engine] Summary write failed: {_e}")
                # 下班時間：資料收完後附上通知
                if _is_off_hours and off_hours_message:
                    clean_reply = clean_reply + "\n\n" + off_hours_message
                    logging.info(f"[Engine] Off-hours message appended after DATA_SAVE")
            elif partial_data:
                # 收集中：客戶還沒確認就把半成品存進客戶名單（標「收集中」），
                # 避免客戶看到摘要以為結束、沒回「正確」就消失，導致整筆漏掉。
                # 依 session_id upsert，之後客戶若真的確認，同一張卡會被覆蓋成「完成」。
                try:
                    card = render_card(card_template, partial_data)
                    _save_submission(
                        bot_id, session_id, partial_data, card,
                        _get_display_name(partial_data), status="partial",
                    )
                except Exception as _e:
                    logging.warning(f"[Submission] partial render/save failed: {_e}")
        else:
            clean_reply = re.sub(r'\n?DATA_(?:SAVE|PARTIAL):\s*\{.*?\}\n?', '', raw_reply, flags=re.DOTALL).strip()

        # 安全網：這則回覆被清成空字串（模型只吐了 marker，或回傳空 candidate），
        # 避免前端出現空白泡泡看起來像「當掉」；記錄原始回覆方便追蹤。
        if not (clean_reply or "").strip() and not data_saved and not booking_data:
            logging.warning(f"[Engine] Empty reply after processing session={(session_id or '')[:8]} raw={raw_reply[:300]!r}")
            clean_reply = "不好意思，我剛剛恍神了一下 😅 方便再說一次嗎？"

        if session_id and session is not None:
            session["history"] = history + [
                {"role": "user", "content": question},
                {"role": "assistant", "content": clean_reply},
            ]
            # 累積本輪收集到的欄位（partial 先、final 後，後者覆蓋），下一輪回灌給模型。
            _new_fields = {}
            if partial_data:
                _new_fields.update(partial_data)
            if final_data:
                _new_fields.update(final_data)
            if _new_fields:
                session["collected_data"] = _merge_collected(
                    session.get("collected_data"), _new_fields
                )
            session_store.save(session_id, session)

        return clean_reply

    # ── 路徑 B：無自訂 prompt → 逐題收集 collect_fields ──
    if collect_fields and sheet_id and session_id:
        session = session_store.get_session(session_id)

        # ① 已收集完 → 一般問答
        if session and session.get("done"):
            history = session.get("history", [])
            ai_reply = _call_ai(api_key, system_prompt, history, question)
            session["history"] = history + [
                {"role": "user", "content": question},
                {"role": "assistant", "content": ai_reply},
            ]
            session_store.save(session_id, session)
            return ai_reply

        # ② 全新 session
        if session is None:
            session = {
                "fields":    collect_fields,
                "collected": {},
                "step":      0,
                "done":      False,
                "history":   [],
                "status":    "active",
            }
            ai_reply = _call_ai(api_key, system_prompt, [], question)
            first_field = collect_fields[0]
            full_reply = f"{ai_reply}\n\n---\n請問您的{first_field}是？"
            session["history"] = [
                {"role": "user", "content": question},
                {"role": "assistant", "content": full_reply},
            ]
            session_store.save(session_id, session)
            return full_reply

        # ③ 收集進行中
        if not session.get("done"):
            step = session["step"]
            fields = session["fields"]
            collected = session["collected"]

            if step < len(fields):
                collected[fields[step]] = question.strip()
                session["step"] = step + 1

                try:
                    from app.sheets.client import upsert_row
                    display_name = _get_display_name(collected)
                    upsert_row(sheet_id, session_id, fields, collected, display_name=display_name)
                except Exception as e:
                    logging.warning(f"[Sheet] incremental save failed: {e}")

                if session["step"] < len(fields):
                    reply = f"收到！請問您的{fields[session['step']]}是？"
                else:
                    session["done"] = True
                    reply = "感謝您提供資料！我們已收到您的資訊，稍後會與您聯繫 😊\n\n如果還有其他問題，歡迎繼續詢問！"
                    if not skip_lead_webhook:
                        _dispatch_lead_webhook(bot_id, session_id, collected, _get_display_name(collected))

                session["history"].append({"role": "user", "content": question})
                session["history"].append({"role": "assistant", "content": reply})
                session_store.save(session_id, session)
                return reply

    # ── 路徑 C：一般問答（無收集）──
    if session_id:
        session = session_store.get_or_create(session_id)
        history = session.get("history", [])
        ai_reply = _call_ai(api_key, system_prompt, history, question)
        session["history"] = history + [
            {"role": "user", "content": question},
            {"role": "assistant", "content": ai_reply},
        ]
        session_store.save(session_id, session)
        return ai_reply

    return _call_ai(api_key, system_prompt, [], question)
