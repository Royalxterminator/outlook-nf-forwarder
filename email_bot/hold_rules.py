"""Pure matching rules for the Netflix hold monitor.

- ``BUILTIN_SUBJECTS``: the subjects that are always checked.
- ``classify``: decides whether an email is a "hold" email.
- ``detect_country``: best-effort country code of the Netflix account.
"""

import re
import unicodedata
from collections import Counter

# Always checked (compulsory). Matching ignores case, dash style and spacing.
BUILTIN_SUBJECTS = [
    "Update required – Netflix account on hold",
    "Miss us? We miss you",
    "Only 2 days left to update payment",
    "Last reminder: Your membership will be canceled tomorrow",
    "อัปเดตวิธีการชำระเงินก่อนหมดเวลา",
    "โปรดอัปเดตข้อมูล – บัญชี Netflix อยู่ระหว่างการพักใช้",
    "Perlu diperbarui – Akun Netflix ditangguhkan",
    "Pembayaranmu tidak berhasil",
]

# Best-effort phrases used for Netflix hold / failed-payment emails sent in
# other languages. They are ONLY applied to mail sent from a netflix.com
# address. Subjects Netflix sends that match nothing here are listed on the
# Info page ("Other Netflix emails seen") so they can be added in one click.
AUTO_PATTERNS = [
    # English
    "on hold", "payment failed", "payment didn't go through", "payment wasn't successful",
    "update your payment", "update payment", "update required", "membership will be canceled",
    "membership has been canceled",
    # Thai
    "พักใช้", "อัปเดตวิธีการชำระเงิน", "อัปเดตข้อมูล", "ชำระเงินไม่สำเร็จ",
    # Indonesian / Malay
    "ditangguhkan", "pembayaranmu tidak berhasil", "pembayaran anda tidak berjaya",
    "perbarui metode pembayaran", "kemas kini kaedah pembayaran", "perlu diperbarui",
    # Spanish
    "en espera", "en pausa", "suspendid", "actualiza tu método de pago", "actualiza tu forma de pago",
    "no pudimos procesar tu pago", "problema con tu pago",
    # Portuguese
    "em espera", "suspensa", "atualize seu pagamento", "atualize a forma de pagamento",
    "não conseguimos processar seu pagamento", "problema com seu pagamento",
    # French
    "en attente", "suspendu", "mettez à jour votre moyen de paiement", "mettez à jour vos informations de paiement",
    "problème de paiement", "paiement a échoué",
    # German
    "pausiert", "angehalten", "zahlungsinformationen aktualisieren", "zahlung fehlgeschlagen",
    "problem mit deiner zahlung", "zahlungsmethode aktualisieren",
    # Italian
    "in sospeso", "sospeso", "aggiorna il metodo di pagamento", "aggiorna i dati di pagamento",
    "pagamento non riuscito", "problema con il pagamento",
    # Dutch
    "in de wacht", "betaalgegevens bijwerken", "betaling mislukt", "betaalmethode bijwerken",
    # Turkish
    "askıya alındı", "ödeme bilgilerini güncelle", "ödeme yönteminizi güncelle", "ödemeniz başarısız",
    # Polish
    "wstrzymane", "zaktualizuj metodę płatności", "płatność nie powiodła się",
    # Russian
    "приостановлен", "обновите способ оплаты", "платёж не прошёл", "платеж не прошел",
    # Vietnamese
    "tạm ngưng", "tạm dừng", "cập nhật phương thức thanh toán", "thanh toán không thành công",
    # Japanese
    "一時停止", "保留中", "お支払い方法を更新", "お支払いが完了できません",
    # Korean
    "일시 중지", "결제 정보를 업데이트", "결제에 실패",
    # Chinese
    "暂停", "暫停", "更新付款方式", "更新支付方式", "付款失败", "付款失敗",
    # Arabic
    "قيد الانتظار", "تحديث طريقة الدفع", "فشل الدفع",
    # Hindi
    "होल्ड पर", "भुगतान विधि अपडेट", "भुगतान विफल",
    # Filipino
    "naka-hold", "i-update ang iyong paraan ng pagbabayad",
]


def normalize(text):
    """Lowercase + unify dashes/quotes/spaces so small formatting changes don't matter."""
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return " ".join(text.casefold().split())


_AUTO_NORMALIZED = [normalize(p) for p in AUTO_PATTERNS]


def is_netflix_sender(address):
    address = (address or "").strip().lower()
    if "@" not in address:
        return False
    domain = address.rsplit("@", 1)[1]
    return domain == "netflix.com" or domain.endswith(".netflix.com")


def classify(subject, sender, subject_needles):
    """Return 'subject' (matches a configured subject), 'auto' (multilingual
    pattern on a Netflix-sent mail) or None.

    ``subject_needles`` must already be normalized.
    """
    norm = normalize(subject)
    if not norm:
        return None
    if any(needle in norm for needle in subject_needles):
        return "subject"
    if is_netflix_sender(sender) and any(p in norm for p in _AUTO_NORMALIZED):
        return "auto"
    return None


# --------------------------------------------------------------------------
# Country detection
# --------------------------------------------------------------------------

ISO_COUNTRIES = set(
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ "
    "CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR "
    "GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO "
    "JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR "
    "MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO "
    "RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV "
    "TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW".split()
)

# netflix.com/<country>[-<language>]/...  e.g. netflix.com/th-en/ , netflix.com/in/
_LOCALE_URL = re.compile(
    r"netflix\.com/([a-z]{2})(?:-[a-z]{2,4})?(?=[/?#\"'\s<>)\]]|$)", re.IGNORECASE
)
_NOT_COUNTRY_PATHS = {"TV"}  # netflix.com/tv is the TV-sign-in page, not a country


def account_region_from_footer(*texts):
    """Country code from the Netflix footer, exactly like the Login Code feature.

    Netflix puts e.g. ``SRC: 61C271AA_863f4b2c_en-GB_IN_EVO`` at the bottom of
    its emails; ``IN`` is the account country.
    """
    from email_bot.extractors import extract_account_region

    for text in texts:
        if not text:
            continue
        code = extract_account_region(text)
        if code:
            return code
    return None


def detect_country(subject, body, text=None):
    """Country code of the Netflix account, or ``(None, None)`` if unknown.

    Returns ``(code, source)``:

    - ``'src'``: read from the Netflix footer (same logic the Login Code
      lookup uses) - reliable.
    - ``'link'``: fallback, taken from ``netflix.com/<country>-<language>/``
      links in the email - shown as an estimate.

    ``text`` is the plain-text version of the email, ``body`` the raw body.
    """
    code = account_region_from_footer(text, body)
    if code:
        return code, "src"

    counts = Counter()
    for match in _LOCALE_URL.finditer(body or ""):
        code = match.group(1).upper()
        if code in ISO_COUNTRIES and code not in _NOT_COUNTRY_PATHS:
            counts[code] += 1
    if counts:
        return counts.most_common(1)[0][0], "link"
    return None, None


def flag_emoji(code):
    code = (code or "").upper()
    if len(code) != 2 or not code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in code)
