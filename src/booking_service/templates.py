"""Fixed message templates. The model never writes a message body or picks a destination (NFR-12).

Customer SMS templates exist in every supported language (FR-10); anything without a
translation falls back to English. Translations were machine-drafted: have a native speaker
review them before going live in that language.
"""

from __future__ import annotations

import re
from string import Formatter

TEMPLATES: dict[str, dict[str, str]] = {
    "sms_booked": {
        "body": "{business}: your {service} is booked for {when}{with_provider}. Ref {ref}. "
                "Reply C to confirm or X to cancel. Reply STOP to opt out.",
    },
    "sms_rescheduled": {
        "body": "{business}: your {service} has moved to {when}{with_provider}. Ref {ref}. "
                "Reply X to cancel. Reply STOP to opt out.",
    },
    "sms_cancelled": {
        "body": "{business}: your {service} on {when} is cancelled. Call {phone} to rebook. Reply STOP to opt out.",
    },
    "sms_reminder": {
        "body": "{business} reminder: {service} {when}{with_provider}. Reply C to confirm or X to cancel. "
                "Reply STOP to opt out.",
    },
    "sms_missed_call": {
        "body": "Sorry we missed your call to {business}. Call back on {phone}{booking_link_text}. Reply STOP to opt out.",
    },
    "sms_dropped_call": {
        "body": "{business}: sorry, it looks like we got cut off. Call back on {phone}{booking_link_text}, "
                "or reply CALL and we'll ring you. Reply STOP to opt out.",
    },
    "sms_waitlist_open": {
        "body": "{business}: a {service} slot has opened on {when}. Call {phone} to book it. Reply STOP to opt out.",
    },
    "sms_verify_code": {"body": "{business}: your verification code is {code}. It expires in 10 minutes."},
    "sms_queue_joined": {
        "body": "{business}: you're number {position} in the queue. Expected wait about {wait} minutes. "
                "We'll text when you're nearly up.",
    },
    "sms_queue_next": {"body": "{business}: you're nearly up ({position} ahead of you). Please make your way back."},
    "sms_confirm_ack": {"body": "{business}: thanks, your {service} on {when} is confirmed."},
    "sms_cancel_ack": {"body": "{business}: your {service} on {when} is cancelled. Call {phone} to rebook."},
    "sms_cancel_too_late": {
        "body": "{business}: your {service} on {when} is inside the {cutoff}-hour cancellation window. "
                "Please call {phone}.",
    },
    "sms_callback_ack": {"body": "{business}: thanks, the team will call you back as soon as they can."},
    "sms_opt_out_ack": {"body": "{business}: you will no longer receive messages. Reply START to opt back in."},
    "sms_unknown_reply": {"body": "{business}: reply C to confirm, X to cancel, or call {phone}."},
    "email_booked": {
        "subject": "Your {service} at {business} on {when}",
        "body": "Hello {name},\n\nYour {service} at {business} is booked for {when}{with_provider}.\n"
                "Reference: {ref}\nAddress: {address}\n\nTo change or cancel, call {phone}.\n\n{business}",
    },
    "email_rescheduled": {
        "subject": "Your {service} at {business} has moved to {when}",
        "body": "Hello {name},\n\nYour {service} at {business} has moved to {when}{with_provider}.\n"
                "Reference: {ref}\nAddress: {address}\n\nTo change or cancel, call {phone}.\n\n{business}",
    },
    "email_cancelled": {
        "subject": "Your {service} at {business} on {when} is cancelled",
        "body": "Hello {name},\n\nYour {service} at {business} on {when} has been cancelled.\n"
                "To book again, call {phone}.\n\n{business}",
    },
    "email_call_summary": {
        "subject": "[{business}] Call from {caller}: {outcome}",
        "body": "Call summary\n\nCaller: {caller} ({caller_phone})\nWhen: {when}\nDuration: {duration}\n"
                "Intent: {intent}\nOutcome: {outcome}\nActions: {actions}\n\nSummary:\n{summary}\n\n"
                "Recording: {recording}\n",
    },
    "email_message_taken": {
        "subject": "[{business}] Message from {caller}",
        "body": "A caller left a message.\n\nName: {caller}\nPhone: {caller_phone}\nWhen: {when}\n\n"
                "Message:\n{message}\n",
    },
    "email_alert": {"subject": "[AI receptionist alert] {kind}", "body": "{message}\n"},
}

# Customer-facing SMS translations (FR-10). Placeholders must match the English template.
TRANSLATIONS: dict[str, dict[str, str]] = {
    "es": {
        "sms_booked": "{business}: su cita de {service} está reservada para el {when}{with_provider}. Ref. {ref}. "
                      "Responda C para confirmar o X para cancelar. Responda STOP para no recibir mensajes.",
        "sms_rescheduled": "{business}: su cita de {service} se ha cambiado al {when}{with_provider}. Ref. {ref}. "
                           "Responda X para cancelar. Responda STOP para no recibir mensajes.",
        "sms_cancelled": "{business}: su cita de {service} del {when} está cancelada. Llame al {phone} para "
                         "reservar de nuevo. Responda STOP para no recibir mensajes.",
        "sms_reminder": "Recordatorio de {business}: {service} el {when}{with_provider}. Responda C para confirmar "
                        "o X para cancelar. Responda STOP para no recibir mensajes.",
        "sms_missed_call": "Lamentamos no haber atendido su llamada a {business}. Llámenos al {phone}"
                           "{booking_link_text}. Responda STOP para no recibir mensajes.",
        "sms_dropped_call": "{business}: parece que se cortó la llamada. Llámenos al {phone}{booking_link_text} "
                            "o responda CALL y le llamaremos. Responda STOP para no recibir mensajes.",
        "sms_waitlist_open": "{business}: hay una cita libre de {service} el {when}. Llame al {phone} para "
                             "reservarla. Responda STOP para no recibir mensajes.",
        "sms_verify_code": "{business}: su código de verificación es {code}. Caduca en 10 minutos.",
        "sms_queue_joined": "{business}: es el número {position} en la cola. Espera aproximada: {wait} minutos. "
                            "Le avisaremos cuando le falte poco.",
        "sms_queue_next": "{business}: ya casi es su turno ({position} por delante). Por favor, regrese.",
        "sms_confirm_ack": "{business}: gracias, su cita de {service} del {when} está confirmada.",
        "sms_cancel_ack": "{business}: su cita de {service} del {when} está cancelada. Llame al {phone} para "
                          "reservar de nuevo.",
        "sms_cancel_too_late": "{business}: su cita de {service} del {when} está dentro del plazo de cancelación "
                               "de {cutoff} horas. Llame al {phone}.",
        "sms_callback_ack": "{business}: gracias, el equipo le llamará lo antes posible.",
        "sms_opt_out_ack": "{business}: ya no recibirá mensajes. Responda START para volver a recibirlos.",
        "sms_unknown_reply": "{business}: responda C para confirmar, X para cancelar, o llame al {phone}.",
    },
    "ar": {
        "sms_booked": "{business}: تم حجز موعد {service} يوم {when}{with_provider}. الرقم المرجعي {ref}. "
                      "أرسل C للتأكيد أو X للإلغاء. أرسل STOP لإيقاف الرسائل.",
        "sms_rescheduled": "{business}: تم نقل موعد {service} إلى {when}{with_provider}. الرقم المرجعي {ref}. "
                           "أرسل X للإلغاء. أرسل STOP لإيقاف الرسائل.",
        "sms_cancelled": "{business}: تم إلغاء موعد {service} يوم {when}. اتصل على {phone} لحجز موعد جديد. "
                         "أرسل STOP لإيقاف الرسائل.",
        "sms_reminder": "تذكير من {business}: موعد {service} يوم {when}{with_provider}. أرسل C للتأكيد أو X للإلغاء. "
                        "أرسل STOP لإيقاف الرسائل.",
        "sms_missed_call": "نعتذر لعدم الرد على مكالمتك إلى {business}. اتصل بنا على {phone}{booking_link_text}. "
                           "أرسل STOP لإيقاف الرسائل.",
        "sms_dropped_call": "{business}: يبدو أن المكالمة انقطعت. اتصل بنا على {phone}{booking_link_text} "
                            "أو أرسل CALL وسنتصل بك. أرسل STOP لإيقاف الرسائل.",
        "sms_waitlist_open": "{business}: يتوفر موعد {service} يوم {when}. اتصل على {phone} لحجزه. "
                             "أرسل STOP لإيقاف الرسائل.",
        "sms_verify_code": "{business}: رمز التحقق الخاص بك هو {code}. ينتهي خلال 10 دقائق.",
        "sms_queue_joined": "{business}: ترتيبك في قائمة الانتظار هو {position}. مدة الانتظار المتوقعة حوالي {wait} "
                            "دقيقة. سنرسل لك رسالة عندما يقترب دورك.",
        "sms_queue_next": "{business}: اقترب دورك (أمامك {position}). يرجى العودة.",
        "sms_confirm_ack": "{business}: شكرًا، تم تأكيد موعد {service} يوم {when}.",
        "sms_cancel_ack": "{business}: تم إلغاء موعد {service} يوم {when}. اتصل على {phone} لحجز موعد جديد.",
        "sms_cancel_too_late": "{business}: موعد {service} يوم {when} ضمن مهلة الإلغاء البالغة {cutoff} ساعة. "
                               "يرجى الاتصال على {phone}.",
        "sms_callback_ack": "{business}: شكرًا، سيتصل بك الفريق في أقرب وقت ممكن.",
        "sms_opt_out_ack": "{business}: لن تصلك رسائل بعد الآن. أرسل START لإعادة الاشتراك.",
        "sms_unknown_reply": "{business}: أرسل C للتأكيد أو X للإلغاء، أو اتصل على {phone}.",
    },
    "ur": {
        "sms_booked": "{business}: آپ کی {service} کی بکنگ {when}{with_provider} کے لیے ہو گئی ہے۔ حوالہ {ref}۔ "
                      "تصدیق کے لیے C یا منسوخی کے لیے X بھیجیں۔ پیغامات بند کرنے کے لیے STOP بھیجیں۔",
        "sms_rescheduled": "{business}: آپ کی {service} اب {when}{with_provider} کو ہے۔ حوالہ {ref}۔ "
                           "منسوخی کے لیے X بھیجیں۔ پیغامات بند کرنے کے لیے STOP بھیجیں۔",
        "sms_cancelled": "{business}: {when} کی آپ کی {service} منسوخ کر دی گئی ہے۔ دوبارہ بکنگ کے لیے {phone} پر "
                         "کال کریں۔ پیغامات بند کرنے کے لیے STOP بھیجیں۔",
        "sms_reminder": "{business} کی یاد دہانی: {service}، {when}{with_provider}۔ تصدیق کے لیے C یا منسوخی کے لیے "
                        "X بھیجیں۔ پیغامات بند کرنے کے لیے STOP بھیجیں۔",
        "sms_missed_call": "معذرت، {business} کو آپ کی کال کا جواب نہیں دیا جا سکا۔ {phone} پر واپس کال کریں"
                           "{booking_link_text}۔ پیغامات بند کرنے کے لیے STOP بھیجیں۔",
        "sms_dropped_call": "{business}: لگتا ہے کال کٹ گئی۔ {phone} پر واپس کال کریں{booking_link_text}، یا CALL "
                            "بھیجیں اور ہم آپ کو کال کریں گے۔ پیغامات بند کرنے کے لیے STOP بھیجیں۔",
        "sms_waitlist_open": "{business}: {when} کو {service} کا وقت خالی ہوا ہے۔ بکنگ کے لیے {phone} پر کال کریں۔ "
                             "پیغامات بند کرنے کے لیے STOP بھیجیں۔",
        "sms_verify_code": "{business}: آپ کا تصدیقی کوڈ {code} ہے۔ یہ 10 منٹ میں ختم ہو جائے گا۔",
        "sms_queue_joined": "{business}: قطار میں آپ کا نمبر {position} ہے۔ متوقع انتظار تقریباً {wait} منٹ۔ "
                            "باری قریب آنے پر ہم آپ کو پیغام بھیجیں گے۔",
        "sms_queue_next": "{business}: آپ کی باری قریب ہے (آپ سے پہلے {position})۔ براہ کرم واپس آ جائیں۔",
        "sms_confirm_ack": "{business}: شکریہ، {when} کی آپ کی {service} کی تصدیق ہو گئی ہے۔",
        "sms_cancel_ack": "{business}: {when} کی آپ کی {service} منسوخ ہو گئی ہے۔ دوبارہ بکنگ کے لیے {phone} پر "
                          "کال کریں۔",
        "sms_cancel_too_late": "{business}: {when} کی آپ کی {service} {cutoff} گھنٹے کی منسوخی کی مدت کے اندر ہے۔ "
                               "براہ کرم {phone} پر کال کریں۔",
        "sms_callback_ack": "{business}: شکریہ، ٹیم جلد از جلد آپ کو کال کرے گی۔",
        "sms_opt_out_ack": "{business}: اب آپ کو پیغامات نہیں ملیں گے۔ دوبارہ شروع کرنے کے لیے START بھیجیں۔",
        "sms_unknown_reply": "{business}: تصدیق کے لیے C، منسوخی کے لیے X بھیجیں، یا {phone} پر کال کریں۔",
    },
}

_URL = re.compile(r"(https?://|www\.)\S+", re.I)


def clean_text(value: str, limit: int = 60) -> str:
    """Strip anything link-like or control characters from model-supplied text placed in a template."""
    value = _URL.sub("", value or "")
    value = re.sub(r"[\x00-\x1f<>]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit]


def clean_name(value: str) -> str:
    v = re.sub(r"[^\w\s'.-]", "", clean_text(value, 60), flags=re.UNICODE)
    return re.sub(r"\s+", " ", v).strip()


def _fields(text: str) -> set[str]:
    return {f for _, f, _, _ in Formatter().parse(text) if f}


def render(template: str, lang: str = "en", **values: object) -> tuple[str | None, str]:
    """Return (subject, body). Every placeholder must be supplied."""
    tpl = TEMPLATES[template]
    body_tpl = TRANSLATIONS.get(lang or "en", {}).get(template, tpl["body"])
    needed = _fields(body_tpl + tpl.get("subject", ""))
    missing = needed - values.keys()
    if missing:
        raise KeyError(f"template {template} missing values: {sorted(missing)}")
    subject = tpl["subject"].format(**values) if "subject" in tpl else None
    return subject, body_tpl.format(**values)
