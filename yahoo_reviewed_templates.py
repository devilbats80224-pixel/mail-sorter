"""Domain-scoped templates reviewed from aggregate Yahoo header samples."""

import re

REVISION = "2026-11-28.2"

# Each rule requires both an exact sender domain and a purpose-specific subject.
SUBJECTS = {
    "daily.techbang.com": ((9, r"^(?:[^|｜/]{4,}[|｜/]\s*){2}[^|｜/]{4,}"),),
    "news.cph.com.tw": ((9, r"^(?:[^|｜/]{4,}[|｜/]\s*){2}[^|｜/]{4,}"),),
    "edm.techbang.com": ((10, r"限時下殺|早鳥下殺|早鳥優惠|好康抽獎"),),
    "email.apple.com": (
        (7, r"^(?:你的|您的)?\s*Apple\s*(?:開立發票通知|收據)$"),
        (8, r"^訂閱(?:項目已確認|確認)$"),
    ),
    "info.foodpanda.com.tw": ((10, r"優惠券|折扣碼|外帶自取.{0,15}折|免外送費|外送服務費|全站.{0,10}折"),),
    "citiesocial.com": ((10, r"本週熱銷|weekly top|今日限定.{0,25}免運|新品全面.{0,8}折"),),
    "pinkoi.com": ((10, r"本週精選|好設計推薦|新會員.{0,8}(優惠|折抵)"),),
    "rutenmail.com.tw": (
        (10, r"^(?:美國ebay|露天)送您限量折扣碼[!！]\s*現折"),
        (6, r"露露通有訊息[，,]\s*等待回覆"),
    ),
    "518.com.tw": ((9, r"筆職缺正等待你的主動應徵|職場力嚴選好文"),),
    "ms1.104.com.tw": ((9, r"職場力嚴選好文|學習精靈|證照中心.{0,15}熱搜"),),
    "marketing.businesstoday.com.tw": ((9, r"^【今周熱文推薦】"), (10, r"邀您填問卷.{0,10}抽咖啡")),
    "mail.rakuya.com.tw": ((9, r"^本週頭條[：:]"),),
    "vogue.com.tw": ((9, r"^VOGUE一週星座運勢|^本週精選.{0,10}時尚"),),
    "edm.linebank.com.tw": ((10, r"^專屬可申貸額度通知$|快點卡最新優惠"),),
    "insideapple.apple.com": ((10, r"^<AD>\s*"),),
    "ccg.nintendo.com": ((10, r"現正發售中|現已發布|快閃店首次登陸|人氣投票前幾名"),),
    "qsquare.com.tw": ((10, r"京站週年慶|卡友感謝慶|期間限定滿|年中慶.{0,8}折起|summer sale"),),
    "zeczec.com": ((9, r"^【[^】]{2,45}】.{4,160}[／/]\s*【[^】]{2,45}】"),),
    "top-link.com.tw": ((10, r"免費索票中|門票限時領取|限量免費.{0,15}搶先報名"),),
}
PATTERNS = {
    domain: tuple((category, re.compile(expression, re.I)) for category, expression in rules)
    for domain, rules in SUBJECTS.items()
}
ACTIONABLE = re.compile(
    r"訂單取消|退款通知|付款失敗|待付款|請付款|登入異常|驗證碼|重設密碼|等待回覆|"
    r"面試邀請|帳號安全|即將登機|action required|payment failed",
    re.I,
)


def reviewed_matches(domain, subject):
    matches = {category for category, pattern in PATTERNS.get(domain, ()) if pattern.search(subject)}
    if ACTIONABLE.search(subject):
        matches.difference_update((9, 10))
    return matches
