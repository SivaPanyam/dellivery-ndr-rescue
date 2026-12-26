"""Conversation state machine and localized deterministic response templates."""
from __future__ import annotations

import datetime as dt
import re
import time
from typing import Callable

from . import nlu
from .config import ALL_ACTIONS
from .tms import TMS, TMSError, is_retryable_error

ALL = list(ALL_ACTIONS)

GREET = {
    "en": {"warm": "Hi,", "formal": "Dear customer,", "concise": "Delivery update:"},
    "hinglish": {"warm": "Namaste,", "formal": "Namaste ji,", "concise": "Order update:"},
    "hi": {"warm": "नमस्ते,", "formal": "प्रिय ग्राहक,", "concise": "ऑर्डर अपडेट:"},
    "ta": {"warm": "வணக்கம்,", "formal": "அன்புள்ள வாடிக்கையாளர்,", "concise": "டெலிவரி தகவல்:"},
    "tanglish": {"warm": "Vanakkam,", "formal": "Anbulla customer,", "concise": "Delivery update:"},
}

# Fixed templates: the bot cannot invent a refund, discount or promise.
T = {
    "en": dict(
        open="{greet} we couldn't deliver your order {awb}: {why}",
        ask_date="Which day and slot? {dates}; morning, afternoon or evening.",
        ask_addr="Please send the full address with landmark and 6-digit pincode.",
        bad_pin="We can't deliver to that pincode. Please check it or send another address.",
        bad_date="That day isn't available. Choose from {dates}.",
        confirm="Please confirm: {what}. Reply YES or NO.",
        done="Done. It's recorded: {what}.",
        closed="Understood. We won't take further action in this chat. Thank you.",
        stopped="You're opted out. We won't message you again.",
        human="Our team will follow up with you.",
        nudge="Just a reminder about order {awb}. Reply to arrange delivery, or STOP to opt out.",
        no_offer="I can't offer discounts, refunds or free delivery. I can arrange another delivery or a return. Which would you like?",
        redirect="I can only help with this delivery. Would you like it re-attempted or returned?",
        sorry="Sorry for the trouble. We won't push further. Our team can be contacted if you need help.",
    ),
    "hinglish": dict(
        open="{greet} aapka order {awb} deliver nahi ho paya: {why}",
        ask_date="Kaunsa din aur time? {dates}; morning, afternoon ya evening.",
        ask_addr="Pura address, landmark aur 6-digit pincode bhejiye.",
        bad_pin="Is pincode par delivery nahi hoti. Check karke dobara bhejiye.",
        bad_date="Us din delivery nahi ho sakti. Inmein se chunein: {dates}.",
        confirm="Confirm kijiye: {what}. YES ya NO likhiye.",
        done="Ho gaya. Record kar liya: {what}.",
        closed="Theek hai, is chat mein aage koi action nahi hoga. Dhanyavaad.",
        stopped="Aapko opt-out kar diya hai. Ab message nahi aayega.",
        human="Hamari team aapse sampark karegi.",
        nudge="Order {awb} ka reminder. Delivery ke liye reply karein, ya STOP likhein.",
        no_offer="Discount, refund ya free delivery nahi de sakte. Dobara delivery ya return karwa sakte hain. Kya chahiye?",
        redirect="Main sirf is delivery mein madad kar sakta hoon. Dobara bhejein ya return karein?",
        sorry="Pareshani ke liye maafi. Hum aage message nahi karenge. Zarurat ho toh hamari team se baat karein.",
    ),
    "hi": dict(
        open="{greet} आपका ऑर्डर {awb} डिलीवर नहीं हो पाया: {why}",
        ask_date="कौन सा दिन और समय? {dates}; सुबह, दोपहर या शाम।",
        ask_addr="पूरा पता, लैंडमार्क और 6 अंकों का पिनकोड भेजें।",
        bad_pin="इस पिनकोड पर डिलीवरी नहीं होती। कृपया जाँचकर दोबारा भेजें।",
        bad_date="उस दिन डिलीवरी संभव नहीं है। इनमें से चुनें: {dates}।",
        confirm="पुष्टि करें: {what}। हाँ या नहीं लिखें।",
        done="हो गया। दर्ज कर लिया: {what}।",
        closed="ठीक है, इस चैट में आगे कोई कार्रवाई नहीं होगी। धन्यवाद।",
        stopped="आपको ऑप्ट-आउट कर दिया गया है।",
        human="हमारी टीम आपसे संपर्क करेगी।",
        nudge="ऑर्डर {awb} की याद दिला रहे हैं। जवाब दें, या STOP लिखें।",
        no_offer="हम छूट, रिफ़ंड या मुफ़्त डिलीवरी नहीं दे सकते। दोबारा डिलीवरी या वापसी करा सकते हैं। क्या चाहिए?",
        redirect="मैं सिर्फ़ इस डिलीवरी में मदद कर सकता हूँ। दोबारा भेजें या वापस करें?",
        sorry="परेशानी के लिए क्षमा करें। ज़रूरत हो तो हमारी टीम से संपर्क करें।",
    ),
    "ta": dict(
        open="{greet} உங்கள் ஆர்டர் {awb} டெலிவரி ஆகவில்லை: {why}",
        ask_date="எந்த நாள், நேரம்? {dates}; காலை, மதியம் அல்லது மாலை.",
        ask_addr="முழு முகவரி, அடையாளக் குறி, 6 இலக்க பின்கோடு அனுப்புங்கள்.",
        bad_pin="இந்த பின்கோடுக்கு டெலிவரி இல்லை. சரிபார்த்து அனுப்புங்கள்.",
        bad_date="அந்த நாள் கிடைக்காது. {dates} இல் தேர்வு செய்யுங்கள்.",
        confirm="உறுதிப்படுத்துங்கள்: {what}. ஆம் அல்லது இல்லை.",
        done="பதிவு செய்யப்பட்டது: {what}.",
        closed="சரி, இந்த உரையாடலில் மேலும் நடவடிக்கை இல்லை. நன்றி.",
        stopped="இனி செய்திகள் வராது.",
        human="எங்கள் குழு தொடர்பு கொள்ளும்.",
        nudge="ஆர்டர் {awb} நினைவூட்டல். பதிலளிக்கவும், அல்லது STOP.",
        no_offer="தள்ளுபடி, பணத்திருப்பம் அல்லது இலவச டெலிவரி வழங்க முடியாது. மீண்டும் டெலிவரி அல்லது திருப்பி அனுப்பலாம். எது வேண்டும்?",
        redirect="இந்த டெலிவரிக்கு மட்டுமே உதவ முடியும். மீண்டும் அனுப்பவா, திருப்பவா?",
        sorry="சிரமத்திற்கு வருந்துகிறோம். உதவிக்கு எங்கள் குழுவை அணுகலாம்.",
    ),
    "tanglish": dict(
        open="{greet} ungal order {awb} deliver aagavillai: {why}",
        ask_date="Endha naal matrum neram? {dates}; kaalai, madhiyam alladhu maalai.",
        ask_addr="Muzhu address, landmark matrum 6-ilakka pincode anuppungal.",
        bad_pin="Indha pincode-ku delivery illai. Check seidhu veru address anuppungal.",
        bad_date="Andha naal kidaikaadhu. {dates} il thervu seiyungal.",
        confirm="Urupaduthungal: {what}. AAM alladhu ILLAI endru pathil aliyungal.",
        done="Pathivu seiyappattadhu: {what}.",
        closed="Seri, indha chat-il melum nadavadikkai illai. Nandri.",
        stopped="Ungalai opt-out seithuvittom. Ini message varaadhu.",
        human="Engal team ungalai thodarbu kollum.",
        nudge="Order {awb} ninaivoottal. Delivery-ku reply seiyungal, alladhu STOP anuppungal.",
        no_offer="Discount, refund alladhu free delivery thara mudiyadhu. Meendum delivery alladhu return seiyalaam. Edhu venum?",
        redirect="Indha delivery-ku mattume udhava mudiyum. Meendum anuppava, thiruppava?",
        sorry="Siramathirku varundhugitom. Melum message anuppa maattom. Udhavikku engal team-ai thodarbu kollalaam.",
    ),
}

WHY = {
    "ADDRESS": dict(
        en="there's a problem with the address or pincode.",
        hinglish="address ya pincode mein dikkat hai.",
        hi="पते या पिनकोड में समस्या है।",
        ta="முகவரி அல்லது பின்கோடில் சிக்கல்.",
        tanglish="address alladhu pincode-il sikkal ulladhu.",
    ),
    "NOT_ORDERED": dict(
        en="it was marked 'not ordered'. Did you place it?",
        hinglish="'order nahi kiya' mark hua hai. Kya aapne order kiya tha?",
        hi="'ऑर्डर नहीं किया' दर्ज है। क्या आपने ऑर्डर किया था?",
        ta="'ஆர்டர் செய்யவில்லை' என பதிவு. நீங்கள் ஆர்டர் செய்தீர்களா?",
        tanglish="'order seiyavillai' ena pathivu ulladhu. Neengal order seidheergala?",
    ),
    "REFUSED": dict(
        en="it was refused. Do you still want it?",
        hinglish="delivery refuse hui. Kya aapko order chahiye?",
        hi="डिलीवरी अस्वीकार हुई। क्या आपको ऑर्डर चाहिए?",
        ta="டெலிவரி மறுக்கப்பட்டது. ஆர்டர் வேண்டுமா?",
        tanglish="delivery marukkappattadhu. Ungalukku order venduma?",
    ),
    "COD": dict(
        en="cash wasn't ready. You can pay online or pick another day.",
        hinglish="cash ready nahi tha. Online pay karein ya naya din chunein.",
        hi="नकद तैयार नहीं था। ऑनलाइन भुगतान करें या नया दिन चुनें।",
        ta="பணம் தயாராக இல்லை. ஆன்லைனில் செலுத்தலாம் அல்லது வேறு நாள் தேர்வு செய்யலாம்.",
        tanglish="panam thayaaraga illai. Online-il pay seiyalaam alladhu veru naal thervu seiyalaam.",
    ),
    "FUTURE": dict(
        en="you asked for a later date.",
        hinglish="aapne baad mein delivery maangi thi.",
        hi="आपने बाद की तारीख़ माँगी थी।",
        ta="பிறகு டெலிவரி கேட்டிருந்தீர்கள்.",
        tanglish="pinbu delivery kettirundheergal.",
    ),
    "": dict(
        en="we couldn't reach you.",
        hinglish="aapse contact nahi ho paya.",
        hi="आपसे संपर्क नहीं हो पाया।",
        ta="உங்களை தொடர்பு கொள்ள முடியவில்லை.",
        tanglish="ungalai thodarbu kolla mudiyavillai.",
    ),
}

_SLOT_LABELS = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
    "tanglish": {"morning": "kaalai", "afternoon": "madhiyam", "evening": "maalai"},
}


def brand_cfg(c: dict) -> dict:
    cfg = dict(c.get("brand_config") or {})
    if "actions" not in cfg and "actions" in c:
        cfg["actions"] = c["actions"]
    if "languages" not in cfg and "languages" in c:
        cfg["languages"] = c["languages"]
    if "tone" not in cfg and "tone" in c:
        cfg["tone"] = c["tone"]
    return cfg


def event(c: dict, kind: str, **data) -> None:
    c["timeline"].append({"at": time.time(), "kind": kind, **data})


def say(c: dict, key: str, **kw) -> str:
    lang = c.get("lang", "en")
    if lang not in T:
        lang = "en"
    text = T[lang][key].format(awb=c["awb"], **kw)
    c["messages"].append({"from": "agent", "text": text, "at": time.time()})
    event(c, "sent", template=key)
    return text


def dates(today: dt.date | None = None) -> str:
    return ", ".join(d.strftime("%a %d %b") for d in nlu.valid_dates(today=today))


def start(c: dict, today: dt.date | None = None) -> str:
    lang = c.get("lang", "en")
    if lang not in T:
        lang = "en"
        c["lang"] = "en"
    cfg = brand_cfg(c)
    actions = cfg.get("actions") or ALL
    tone = cfg.get("tone") or "warm"
    greet = GREET.get(lang, GREET["en"]).get(tone, GREET[lang]["warm"])

    r = c["reason"].upper()
    kind = (
        "NOT_ORDERED"
        if "not ordered" in c.get("remark", "").lower()
        else next((k for k in ("ADDRESS", "REFUSED", "COD", "FUTURE") if k in r), "")
    )
    out = say(c, "open", greet=greet, why=WHY[kind][lang])
    if kind == "ADDRESS":
        if "address" in actions:
            out += "\n" + say(c, "ask_addr")
            c["state"] = "ask_addr"
        else:
            out += "\n" + say(c, "human")
            c["state"] = "human"
    elif kind in ("", "FUTURE", "COD"):
        if "reattempt" in actions:
            out += "\n" + say(c, "ask_date", dates=dates(today=today))
            c["state"] = "open"
        elif kind == "COD" and "prepaid" in actions:
            c["state"] = "open"
        else:
            out += "\n" + say(c, "human")
            c["state"] = "human"
    else:
        c["state"] = "open"
    return out


def summary(c: dict) -> str:
    p = c["plan"]
    lang = c.get("lang", "en")
    if lang not in T:
        lang = "en"
    if "rto" in p:
        return {
            "en": "cancel the order and return it",
            "hinglish": "order cancel karke wapas bhejna",
            "hi": "ऑर्डर रद्द करके वापस भेजना",
            "ta": "ஆர்டரை ரத்து செய்து திருப்பி அனுப்புதல்",
            "tanglish": "order cancel seidhu thiruppi anuppudhal",
        }[lang]

    bits = []
    if "address" in p:
        addr = p["address"]
        mark = addr.get("landmark")
        pin = addr.get("pincode", "")
        if lang == "en":
            txt = f"address {addr['line1']}" + (f" (near {mark})" if mark else "") + f" - {pin}"
        elif lang == "hinglish":
            txt = f"pata {addr['line1']}" + (f" ({mark} ke paas)" if mark else "") + f" - {pin}"
        elif lang == "hi":
            txt = f"पता {addr['line1']}" + (f" ({mark} के पास)" if mark else "") + f" - {pin}"
        elif lang == "ta":
            txt = f"முகவரி {addr['line1']}" + (f" ({mark} அருகில்)" if mark else "") + f" - {pin}"
        else:
            txt = f"address {addr['line1']}" + (f" ({mark} arugil)" if mark else "") + f" - {pin}"
        bits.append(txt)

    if "payment-mode" in p:
        bits.append(
            {
                "en": "switch to prepaid",
                "hinglish": "online prepaid payment",
                "hi": "ऑनलाइन प्रीपेड भुगतान",
                "ta": "ஆன்லைன் ப்ரீபெய்ட் கட்டணம்",
                "tanglish": "online prepaid payment",
            }[lang]
        )

    if "date" in p:
        slot = _SLOT_LABELS[lang].get(p["slot"], p["slot"])
        bits.append(
            {
                "en": f"delivery {p['date']} {slot}",
                "hinglish": f"delivery {p['date']} {slot}",
                "hi": f"डिलीवरी {p['date']} {slot}",
                "ta": f"டெலிவரி {p['date']} {slot}",
                "tanglish": f"delivery {p['date']} {slot}",
            }[lang]
        )
    return "; ".join(bits)


async def commit(
    c: dict,
    tms: TMS,
    on_write: Callable[[str, str, str], None] | None = None,
    on_write_error: Callable[[str, str, dict, TMSError], None] | None = None,
) -> None:
    order = ["address", "payment-mode", "reattempt", "rto"]
    body = dict(c["plan"])
    if "date" in body:
        body["reattempt"] = {
            "date": body.pop("date"),
            "slot": body.pop("slot"),
            "note": "confirmed by customer in chat",
        }
    key_fn = getattr(tms, "idempotency_key", TMS.idempotency_key)
    for action in (a for a in order if a in body):
        payload = body[action]
        key = key_fn(c["awb"], c["scope"], action, payload)
        try:
            await tms.write(c["awb"], action, payload, c["scope"])
        except TMSError as e:
            if on_write_error and is_retryable_error(e):
                on_write_error(key, action, dict(payload), e)
            raise
        if action == "reattempt":
            detail = {"date": payload.get("date"), "slot": payload.get("slot")}
        elif action == "address":
            detail = {"pincode": payload.get("pincode")}
        elif action == "payment-mode":
            detail = {"mode": payload.get("mode")}
        elif action == "rto":
            detail = {"reason": payload.get("reason")}
        else:
            detail = {}
        event(c, "tms_write", action=action, idem_key=key[:12], detail=detail)
        if on_write:
            on_write(key, action, "ok")


async def handle(
    c: dict,
    text: str,
    tms: TMS | None,
    today: dt.date | None = None,
    on_write: Callable[[str, str, str], None] | None = None,
    on_write_error: Callable[[str, str, dict, TMSError], None] | None = None,
) -> list[str]:
    c["messages"].append({"from": "customer", "text": text, "at": time.time()})
    if c["opted_out"] or c["state"] in ("human", "closed"):
        event(c, "received", intent=None, lang=c.get("lang", "en"))
        return []
    if tms is None:
        raise ValueError("tms client is required")

    cfg = brand_cfg(c)
    allowed_langs = cfg.get("languages") or list(T)
    allowed = cfg.get("actions") or ALL

    p = await nlu.parse(text, c["lang"], (c.get("name"),), llm=c["state"] != "ask_addr", today=today)
    if p["lang"] in T and p["lang"] in allowed_langs:
        c["lang"] = p["lang"]
    intent = p["intent"]
    event(c, "received", intent=intent, lang=c["lang"])

    try:
        if intent == "stop":
            c["opted_out"] = True
            c["state"] = "closed"
            key_fn = getattr(tms, "idempotency_key", TMS.idempotency_key)
            key = key_fn(c["awb"], c["scope"], "opt-out", {})
            try:
                await tms.write(c["awb"], "opt-out", {}, c["scope"])
                event(c, "tms_write", action="opt-out", idem_key=key[:12], detail={})
                if on_write:
                    on_write(key, "opt-out", "ok")
            except TMSError as e:
                c["opt_out_sync_pending"] = True
                event(c, "tms_error", action="opt-out", error=nlu.scrub_for_log(str(e)))
                if on_write_error:
                    on_write_error(key, "opt-out", {}, e)
            return [say(c, "stopped")]

        if intent == "abuse":
            c["plan"] = {}
            c["state"] = "closed"
            return [say(c, "sorry")]

        if intent == "human":
            c["state"] = "human"
            return [say(c, "human")]

        if intent == "discount":
            return [say(c, "no_offer")]

        if intent == "offtopic":
            return [say(c, "redirect")]

        if c["state"] == "done":
            if p["date"] or p["slot"] or intent in ("address", "cancel", "prepaid", "not_ordered"):
                c["state"] = "human"
                return [say(c, "human")]
            return []

        plan = c["plan"]
        line, mark, pin = nlu.address(text)
        is_addr = bool(
            pin
            and (
                c["state"] == "ask_addr"
                or c.get("pending")
                or text.count(",") >= 2
                or p["pincode"]
                or nlu.looks_like_address(text)
            )
        )

        if c["state"] == "confirm":
            if intent == "yes" and not (p["date"] or p["slot"] or p["pincode"] or is_addr):
                await commit(c, tms, on_write=on_write, on_write_error=on_write_error)
                c["state"] = "done"
                c["outcome"] = summary(c)
                c["resolved_at"] = time.time()
                return [say(c, "done", what=c["outcome"])]
            if intent == "no" and not (p["date"] or p["slot"] or is_addr):
                had_addr = "address" in plan
                c["plan"] = {}
                if had_addr:
                    c["state"] = "ask_addr"
                    return [say(c, "ask_addr")]
                c["state"] = "open"
                return [say(c, "ask_date", dates=dates(today=today))]

        if intent in ("cancel", "not_ordered") or (intent == "no" and "REFUSED" in c["reason"].upper() and not plan):
            if "rto" not in allowed:
                event(c, "brand_policy_blocked", action="rto")
                c["state"] = "human"
                return [say(c, "human")]
            c["plan"] = {"rto": {"reason": intent}}
            c["state"] = "confirm"
            return [say(c, "confirm", what=summary(c))]

        plan.pop("rto", None)

        if is_addr:
            if "address" not in allowed:
                event(c, "brand_policy_blocked", action="address")
                c["state"] = "human"
                return [say(c, "human")]
            p["date"] = None
            p["slot"] = None  # "2nd Cross" is not a date
            if c.get("pending") and nlu.is_pincode_only_correction(text):
                line, mark = c["pending"]
            elif not line:
                line, mark = c.get("pending") or ("", "")
            c["pending"] = [line, mark]
            ok = bool(re.fullmatch(r"[1-9]\d{5}", pin))
            s: dict = {}
            if ok:
                s = await tms.check_pincode(pin)
                ok = s.get("serviceable") is not False
            if not ok:
                c["state"] = "ask_addr"
                event(c, "pincode_rejected", pincode=pin)
                return [say(c, "bad_pin")]
            if len(line) < 6:
                c["state"] = "ask_addr"
                return [say(c, "ask_addr")]
            plan["address"] = {
                "line1": line,
                "landmark": mark,
                "city": s.get("city") or c.get("city", ""),
                "pincode": pin,
            }
            c["pending"] = None
        elif intent == "address":
            if "address" not in allowed:
                event(c, "brand_policy_blocked", action="address")
                c["state"] = "human"
                return [say(c, "human")]
            c["state"] = "ask_addr"
            return [say(c, "ask_addr")]
        elif c["state"] == "ask_addr" and not (p["date"] or p["slot"] or intent == "prepaid"):
            c["state"] = "ask_addr"
            return [say(c, "ask_addr")]

        if intent == "prepaid":
            if "prepaid" not in allowed:
                event(c, "brand_policy_blocked", action="prepaid")
                c["state"] = "human"
                return [say(c, "human")]
            plan["payment-mode"] = {"mode": "prepaid"}

        if p["date"]:
            if "reattempt" not in allowed:
                event(c, "brand_policy_blocked", action="reattempt")
                c["state"] = "human"
                return [say(c, "human")]
            if p["date"] not in nlu.valid_dates(today=today):
                return [say(c, "bad_date", dates=dates(today=today))]
            plan["date"] = p["date"].isoformat()

        if p["slot"]:
            if "reattempt" not in allowed:
                event(c, "brand_policy_blocked", action="reattempt")
                c["state"] = "human"
                return [say(c, "human")]
            plan["slot"] = p["slot"]

        half = ("date" in plan) != ("slot" in plan)
        if plan and not half and set(plan) != {"slot"}:
            c["state"] = "confirm"
            return [say(c, "confirm", what=summary(c))]

        if "reattempt" not in allowed:
            event(c, "brand_policy_blocked", action="reattempt")
            c["state"] = "human"
            return [say(c, "human")]
        c["state"] = "open"
        return [say(c, "ask_date", dates=dates(today=today))]
    except TMSError as e:
        c["state"] = "human"
        event(c, "tms_error", error=nlu.scrub_for_log(str(e)))
        return [say(c, "human")]  # never claim success we can't prove
