"""Which fields are private: passwords, codes, keys and payment cards. One definition for the browser and the desktop."""

from __future__ import annotations

import re
import unicodedata
from typing import Any


#
# One definition for every tool: typing, keys, select boxes, pictures and the desktop. Names are compared
# after folding, so "ŞİFRE", "Şifre" and "sifre" are the same, and so are "cardNumber" and "card-number".

def fold(text: str) -> str:
    """Lower case without accents, with words apart. Both Turkish letters i become a plain i."""
    text = re.sub(r"(?<=[a-zçğıöşü])(?=[A-ZÇĞİÖŞÜ])", " ", text)
    text = text.replace("İ", "i").replace("I", "i").replace("ı", "i").lower()
    text = "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


_CODE = r"(?:codes?|kod|kodu|kodunu|kodunuz|kodunuzu)"

# Everyday codes, cards and dates. They are taken out before the search for private ones.
_CARD_WORD = r"(?:cards?|kart|karti|kartin)"
_CARD_NUMBER = r"(?:number|num|no|nr|numarasi)"
_ORDINARY_CODE = re.compile(
    r"\b(?:discount|promo|promotion|coupon|voucher|gift|referral|post|postal|zip|area|country|project|product|item|stock|colou?r|currency"
    r"|language|dial|dialling|phone|tax|bar|qr|source|cost|branch|sort|bank|dress|error|airport|order|customer|employee|department|job reset"
    r"|indirim|kupon|hediye|posta|alan|ulke|proje|urun|stok|renk|birimi|dil|telefon|vergi|kare|hata|sube|banka|personel|musteri|siparis|hat)"
    rf" {_CODE}\b"
    r"|\bpin code (?:postal|area)\b|\b(?:pin|tan) (?:colou?rs?|types?|size|count|layout|rengi|board)\b|\baccess code of (?:the |this )?(?:building|room|gate|door|house)\b"
    r"|\b(?:id|identity|library|loyalty|student|business|membership|member|staff|employee|bonus|sim|kimlik|kutuphane|sadakat|ogrenci|personel|uyelik|uye)"
    rf" {_CARD_WORD} {_CARD_NUMBER}\b|\b(?:kunden|ausweis|bibliotheks|studenten|mitglieds) ?kartennummer\b"
    r"|\bnumero de (?:la )?carte d (?:identite|etudiant|electeur)\b|\bnumero de (?:la )?carte de (?:fidelite|bibliotheque|membre)\b"
    r"|\bnumero de (?:la )?tarjeta de (?:fidelidad|identidad|estudiante|biblioteca|socio)\b"
    r"|\b(?:passport|visa|licen[cs]e|contract|certificate|offer|link|membership|subscription|product|domain|document|warranty|guarantee|insurance|permit|id"
    r"|pasaport|vize|ehliyet|sozlesme|sertifika|uyelik|urun|belge|garanti|sigorta|kimlik)\w* (?:expiry|expiration|expires|son kullan(?:ma|im) tarihi)\b")
_PRIVATE = re.compile("|".join((
    r"\bpass ?(?:words?|wort|wd|codes?|phrases?|key)", r"\bpasswd", r"\b(?:pwd|psw|pswd)\b", r"password|passwort|kennwort", r"\bcontrasen", r"\bmots? de passe",
    r"\bsifre(?!le|li\b)", r"\bparola", r"\bpin(?: (?:code|kodu?|number|no))?\b", r"\b(?:otp|totp|2 ?fa|mfa|[mi]?tan)\b", r"\bone ?time\b", r"\beinmal ?(?:passwort|kennwort|code|pin|tan)\b",
    r"\b(?:2|two|iki) ?(?:step|factor|faktor\w*|adimli|asamali)\b(?! (?:recipes?|analysis|model|design|tarif|analiz))", r"\bmemorable (?:word|phrase|information|date)\b", r"\bsecurity (?:answer|question)\b",
    r"\b(?:guvenlik|gizli) (?:sorusu|soru|cevap|cevabi)\b", r"\b(?:bestatigungs|sicherheits|zugangs|verifizierungs|freigabe|prufungs) ?code\b",
    r"\bcode (?:de|a) (?:la )?(?:verification|securite|confirmation|validation|usage unique)\b", r"\bcodigo de (?:verificacion|seguridad|confirmacion|acceso|un solo uso)\b", r"\btek kullanimlik\b",
    rf"\b(?:verification|verify|confirmation|confirm|security|log ?in|sign ?in|access|authentication|authenticator|authorization|auth|sms|back ?up|recovery"
    rf"|activation|unlock|reset|secret|dogrulama|onay|guvenlik|giris|erisim|aktivasyon|kurtarma|yedek|mobil onay) {_CODE}\b",
    rf"\b(?:\d+|four|five|six|seven|eight|dort|bes|alti|yedi|sekiz) (?:digits?|haneli|basamakli|stellig\w*) (?:\w+ ){{0,2}}?{_CODE}\b",
    rf"\benter (?:the |your )?{_CODE}\b", r"\bkod(?:u|unu|unuzu)? gir(?!ilecek)\w*", r"\b(?:gelen|gonderilen|gonderdigimiz|ilettigimiz) (?:\d+ )?kod\w*", rf"\b{_CODE} (?:from (?:your|the)|sent|we sent|that we sent|you received)\b",
    r"\b(?:card|kart|karti|kartin|kartinizin) (?:number|num|no|nr|numarasi|numaraniz)\b", r"\bkart uzerindeki\b", r"\bnumero de (?:la )?(?:carte|tarjeta)\b", r"\b(?:cardnumber|cardnum|cardno|kartno|kartnumarasi)\b",
    r"\bcc ?(?:number|num|no|csc|cvc|cvv|exp\w*)\b", r"\b(?:cvv|cvc|csc|cvn)(?: ?2)?\b", r"\w*karten(?:nummer|prufnummer)\b",
    r"\b(?:expiry|expiration|expires)\b", r"\bexp (?:date|month|year)\b", r"\bson kullan(?:ma|im)\b", r"\bskt\b", r"\bdate d expiration\b", r"\bfecha de caducidad\b",
    r"\b(?:mm|aa|ay) (?:yy|yyyy|yil)\b", r"\b(?:api|secret|private) ?key\b", r"\b(?:access|auth|bearer|refresh|2 ?fa|security) ?token\b",
    r"\b(?:seed|recovery) phrase\b",
)))


def private_name(name: str) -> bool:
    """True when a field with this name takes a password, a code, a key or payment card details."""
    return _PRIVATE.search(_ORDINARY_CODE.sub(" ", fold(name))) is not None


def private_field(hints: dict[str, Any]) -> bool:
    """The same for a field of a page, with everything the page says about it."""
    if hints.get("type") == "password" or hints.get("masked") or hints.get("boxes"):
        return True
    if any(word in ("current-password", "new-password", "one-time-code") or word.startswith("cc-")
           for word in str(hints.get("auto") or "").lower().split()):
        return True
    texts = [fold(str(text)) for text in hints.get("texts") or () if text]
    if any(_PRIVATE.search(_ORDINARY_CODE.sub(" ", text)) for text in texts):
        return True
    short_number = hints.get("mode") in ("numeric", "decimal", "tel") and int(hints.get("max") or 6) in range(4, 11)
    return short_number and any(re.search(rf"\b{_CODE}\b", text) for text in texts) and not any(_ORDINARY_CODE.search(text) for text in texts)


_ONE_TIME = re.compile("|".join((
    r"\b(?:otp|totp|2 ?fa|mfa|[mi]?tan)\b", r"\bone ?time\b", r"\beinmal ?(?:passwort|kennwort|code|pin|tan)\b", r"\btek kullanimlik\b",
    r"\b(?:2|two|iki) ?(?:step|factor|faktor\w*|adimli|asamali)\b", r"\b(?:bestatigungs|sicherheits|zugangs|verifizierungs|freigabe|prufungs) ?code\b",
    r"\bcode (?:de|a) (?:la )?(?:verification|securite|confirmation|validation|usage unique)\b", r"\bcodigo de (?:verificacion|seguridad|confirmacion|acceso|un solo uso)\b",
    rf"\b(?:verification|verify|confirmation|confirm|security|log ?in|sign ?in|access|authentication|authenticator|authorization|auth|sms|back ?up|recovery|dogrulama|onay|guvenlik"
    rf"|giris|erisim|kurtarma|yedek|mobil onay) {_CODE}\b",
    rf"\b(?:\d+|four|five|six|seven|eight|dort|bes|alti|yedi|sekiz) (?:digits?|haneli|basamakli|stellig\w*) (?:\w+ ){{0,2}}?{_CODE}\b", rf"\benter (?:the |your )?{_CODE}\b",
    r"\bkod(?:u|unu|unuzu)? gir(?!ilecek)\w*", r"\b(?:gelen|gonderilen|gonderdigimiz|ilettigimiz) (?:\d+ )?kod\w*")))
_CARD_OR_KEY = re.compile(rf"\b(?:cards?|kart\w*|cvv|cvc|csc|cvn|cc|iban|expiry|expiration|expires|skt)\b|\bson kullan|kart(?:e|en)nummer|\btarjeta|\bcarte\b|\b(?:api|secret|private|recovery|seed) ?(?:key|phrase)\b|{_CARD_WORD}no\b")


def card_field(hints: dict[str, Any]) -> bool:
    """A field of a payment, or for a key. Never one to sign in with."""
    return any(word.startswith("cc-") for word in str(hints.get("auto") or "").lower().split()) or any(
        _CARD_OR_KEY.search(fold(str(text))) for text in hints.get("texts") or () if text)


def one_time_code(hints: dict[str, Any]) -> bool:
    """A field for the code that a site sends after the password. Narrower than ``private_field``: Buddy types into this one."""
    if card_field(hints):
        return False
    if hints.get("boxes") or "one-time-code" in str(hints.get("auto") or "").lower().split():
        return True
    texts = [fold(str(text)) for text in hints.get("texts") or () if text]
    return not any(_ORDINARY_CODE.search(text) for text in texts) and any(_ONE_TIME.search(text) for text in texts)


def only_named_code(hints: dict[str, Any]) -> bool:
    """A field that says "code" and nothing else. What the page around it says has to decide."""
    texts = [fold(str(text)) for text in hints.get("texts") or () if text]
    return not card_field(hints) and not any(_ORDINARY_CODE.search(text) for text in texts) and any(re.fullmatch(_CODE, text) for text in texts)


def speaks_of_a_code(text: str) -> bool:
    return _ONE_TIME.search(fold(text)) is not None


def looks_like_card(text: str) -> bool:
    """A payment card number: a known prefix and length, and a correct check digit."""
    for match in re.finditer(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)", text):
        digits = re.sub(r"\D", "", match[0])
        known = re.fullmatch(r"4\d{12}(\d{3}){0,2}|5[1-5]\d{14}|2[2-7]\d{14}|3[47]\d{13}|3(0[0-5]|[68]\d)\d{11}|6(011|5\d\d)\d{12}", digits)
        total = sum(sum(divmod(int(d) * (1 + i % 2), 10)) for i, d in enumerate(reversed(digits)))
        if known and total % 10 == 0:
            return True
    return False
