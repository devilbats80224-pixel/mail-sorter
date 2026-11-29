"""Domain-scoped templates reviewed from aggregate Yahoo header samples."""

import re

REVISION = "2026-11-28.4"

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
GROUP_TEMPLATES = {
    "mail.cake.me": ((1, r"熱烈招募中"),),
    "team.cake.me": ((1, r"已收到你的應徵資料"),),
    "twitch.tv": ((9, r"開台了[：:]"),),
    "singoldating.com": ((11, r"最新訊息接收提示"),),
    "518.com.tw": ((9, r"年收入低於這金額免繳稅"),),
    "mebill-mail.fetnet.net": ((2, r"遠傳.{0,15}(帳單|繳費通知)|電信.{0,10}電子帳單"),),
    "hohoho.com.tw": (
        (6, r"^HoHo[-－](訂購通知信|退款完成通知信)$"),
        (8, r"^【HoHo[-－]紅利到期提醒】|^【通知】紅利即將過期"),
    ),
    "info.foodpanda.com.tw": ((10, r"開信領取.{0,12}折扣優惠|折扣優惠.{0,7}等你領取|採買\s*\+\s*優惠|鍋物湯頭與配料都超推"),),
    "citiesocial.com": ((5, r"^【[^】]+】.{0,12}(慎防假冒|.{0,5}防詐騙|.{0,5}資訊安全聲明)"),),
    "pinkoi.com": ((10, r"全站消費現折|水瓶下殺|專屬訂戶的隱藏折扣碼|會員日.{0,18}(折抵|免運|折扣)"),),
    "bid.tw.yahoo.net": ((10, r"限時好價|天天免運|火熱競標中|一次逛|滿.{0,8}免運"),),
    "marketing.businesstoday.com.tw": ((10, r"早鳥優惠|現場訂閱還可抽|熱賣好評延長|最後.{0,5}天.{0,15}住宿劵"),),
}
SUMMARY_DOMAINS = {
    "info.foodpanda.com.tw", "citiesocial.com", "pinkoi.com", "bid.tw.yahoo.net",
    "vogue.com.tw", "mail.rakuya.com.tw", "marketing.businesstoday.com.tw", "edm.techbang.com",
}
PATTERNS = {
    domain: tuple((category, re.compile(expression, re.I)) for category, expression in rules)
    for domain in SUBJECTS.keys() | GROUP_TEMPLATES.keys()
    for rules in (SUBJECTS.get(domain, ()) + GROUP_TEMPLATES.get(domain, ()),)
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


def classify_excerpt(sender, subject, excerpt):
    domain = (sender or "").rsplit("@", 1)[-1].casefold()
    if domain not in SUMMARY_DOMAINS or not subject or not excerpt:
        return 12
    content = f"{subject} {excerpt}"
    if ACTIONABLE.search(content) or re.search(
        r"訂單編號|退款進度|配送進度|信用卡交易|帳單|服務續約|取消訂單|點數到期|防詐騙", content, re.I
    ):
        return 12
    commercial = (
        re.search(r"折扣|免運|優惠|現折|期間限定", excerpt, re.I)
        and re.search(r"立即選購|現在開逛|前往購買|領取優惠|輸入優惠碼|立即搶購|限時活動", excerpt, re.I)
    )
    editorial = (
        re.search(r"閱讀全文|看更多文章|延伸閱讀|編輯推薦", excerpt, re.I)
        and re.search(r"本文|文章|本週|專欄|報導|趨勢", content, re.I)
    )
    if commercial and not editorial:
        return 10
    if editorial and not commercial:
        return 9
    return 12
