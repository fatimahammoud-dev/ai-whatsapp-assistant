"""Deterministic customer transaction messages; verified data is formatted separately."""  # noqa: E501

from datetime import datetime
from zoneinfo import ZoneInfo

LANG = ("en", "ar", "fr", "arabizi")
TEXT = {
    "deferred": (
        "Of course. I will keep the details for later; nothing has been booked.",
        "أكيد، منخلّي التفاصيل لوقت ما تكون جاهز. ما حجزت شي.",
        "Bien sûr, je garde les détails pour plus tard. Rien n’a été réservé.",
        "Akid, mnkhalli el tafasil la ba3den. Ma 7ajazet shi.",
    ),
    "time_conflict": (
        "I want to make sure I have the right time. Did you mean {time}? Nothing has been booked.",  # noqa: E501
        "بس لنتأكد من الساعة: قصدك {time}؟ ما حجزت شي.",
        "Pour vérifier : souhaitez-vous {time} ? Rien n’a été réservé.",
        "Bas la net2akkad: asdak {time}? Ma 7ajazet shi.",
    ),
    "missing_selection": (
        "Which service and appointment time would you like?",
        "أي خدمة وأي وقت بناسبك؟",
        "Quel service et quel créneau souhaitez-vous ?",
        "Ayya khedme w ayya wa2et bynesbak?",
    ),
    "selection_unavailable": (
        "I checked again and that time is not available for this service. Would you like another time that day?",  # noqa: E501
        "رجعت تأكدت، وهالوقت مش متاح لهالخدمة. بدك شوفلك وقت تاني بنفس النهار؟",
        "Après vérification, ce créneau n’est pas disponible pour ce service. Souhaitez-vous un autre horaire le même jour ?",  # noqa: E501
        "Rje3et t2akkadet, hal wa2et mesh meteh. Badak wa2et tene bi nafs el nhar?",
    ),
    "recovered_selection": (
        "I checked again: {service} on {start} is available. Is that the time you mean?",  # noqa: E501
        "رجعت تأكدت: {service} بـ {start} متاحة. هيدا الموعد اللي قصدك عليه؟",
        "Après vérification : {service}, le {start}, est disponible. Est-ce le créneau souhaité ?",  # noqa: E501
        "T2akkadet: {service} bi {start} meteh. Hayda el maw3ad asdak?",
    ),
    "created": (
        "Your appointment has been booked successfully for {start}.",
        "تم حجز موعدك بنجاح بـ {start}.",
        "Votre rendez-vous a été confirmé pour le {start}.",
        "Tam 7ajez maw3adak la {start}.",
    ),
    "moved": (
        "Your appointment has been rescheduled for {start}.",
        "تم تغيير موعدك لـ {start}.",
        "Votre rendez-vous a été déplacé au {start}.",
        "Tam taghyir maw3adak la {start}.",
    ),
    "cancelled": (
        "Your appointment has been cancelled.",
        "تم إلغاء موعدك.",
        "Votre rendez-vous a été annulé.",
        "Tam elgha2 maw3adak.",
    ),
    "already_cancelled": (
        "That appointment was already cancelled.",
        "هالموعد ملغى من قبل.",
        "Ce rendez-vous était déjà annulé.",
        "Hal maw3ad melghe men abel.",
    ),
    "unavailable": (
        "That appointment time is no longer available.",
        "هالوقت ما عاد متاح.",
        "Ce créneau n’est plus disponible.",
        "Hal wa2et ma ba2a meteh.",
    ),
    "policy": (
        "The business policy prevents that change. Please contact staff.",
        "سياسة المؤسسة ما بتسمح بهالتغيير. تواصل مع الموظفين.",
        "La politique de l’établissement ne permet pas ce changement. Contactez le personnel.",  # noqa: E501
        "Siyeset el business ma btesma7 bi hal taghyir. Tawasal ma3 el mwazzafin.",
    ),
    "review_required": (
        "Please contact staff to review the external calendar.",
        "تواصل مع الموظفين ليراجعوا التقويم الخارجي.",
        "Contactez le personnel pour vérifier le calendrier externe.",
        "Tawasal ma3 el mwazzafin la yraj3o el calendar el kharije.",
    ),
    "lookup_failed": (
        "I could not verify availability. Please try again.",
        "ما قدرت أتأكد من توفر الموعد. جرّب مرة تانية.",
        "Je n’ai pas pu vérifier la disponibilité. Réessayez.",
        "Ma 2dert et2akkad men el availability. Jarrib marra tenye.",
    ),
    "stale": (
        "That proposal is no longer current. Please choose again.",
        "هالاقتراح ما عاد صالح. اختار من جديد.",
        "Cette proposition n’est plus valide. Choisissez à nouveau.",
        "Hal i2tira7 ma ba2a sale7. Khtar men jdid.",
    ),
    "sync": (
        "External calendar synchronization has been queued.",
        "مزامنة التقويم الخارجي قيد الانتظار.",
        "La synchronisation du calendrier externe est en attente.",
        "Mouzamane el calendar el kharije ba3da natrane.",
    ),
    "date_required": (
        "Please specify the appointment date.",
        "حدّد تاريخ الموعد لو سمحت.",
        "Veuillez préciser la date du rendez-vous.",
        "7added tarikh el maw3ad law sama7et.",
    ),
    "which": (
        "Which appointment do you mean?",
        "أي موعد قصدك؟",
        "De quel rendez-vous s’agit-il ?",
        "Ayya maw3ad asdak?",
    ),
    "no_upcoming": (
        "No matching upcoming appointment was found.",
        "ما لقيت موعد جايي مطابق لطلبك.",
        "Aucun rendez-vous à venir correspondant trouvé.",
        "Ma la2et maw3ad jeye byetabe2 talabik.",
    ),
    "service_missing": (
        "I could not match that service. Please specify the service.",
        "ما لقيت هالخدمة. حدّد الخدمة لو سمحت.",
        "Je n’ai pas trouvé ce service. Veuillez le préciser.",
        "Ma la2et hal khedme. 7added el khedme law sama7et.",
    ),
    "fallback": (
        "Sorry, something went wrong on our side. Please try again in a moment.",
        "صار في مشكلة من جهتنا. جرّب مرة تانية بعد شوي.",
        "Un problème est survenu de notre côté. Réessayez dans un instant.",
        "Sar fi meshkle men 3enna. Jarrib marra tenye ba3d shway.",
    ),
}
ACTIONS = {
    "create": ("create", "حجز", "réserver", "7ajez"),
    "move": ("move", "تغيير موعد", "déplacer", "taghyir maw3ad"),
    "cancel": ("cancel", "إلغاء موعد", "annuler", "elgha2 maw3ad"),
}
HEADERS = (
    "Please confirm:",
    "أكّد الطلب لو سمحت:",
    "Veuillez confirmer :",
    "2akked el talab law sama7et:",
)


def message(key, language="en", **values):
    index = LANG.index(language) if language in LANG else 0
    return TEXT[key][index].format(**values)


def operation_reply(result, tenant, language):
    outcome = result["outcome"]
    if outcome in ("created", "moved"):
        value = datetime.fromisoformat(result["start"])
        if value.utcoffset() is None:
            raise ValueError("Authoritative booking timestamp must be aware")
        start = value.astimezone(ZoneInfo(tenant.timezone)).strftime("%Y-%m-%d %H:%M")
        reply = message(outcome, language, start=start)
    else:
        key = (
            outcome
            if outcome
            in {
                "cancelled",
                "already_cancelled",
                "unavailable",
                "policy",
                "review_required",
                "lookup_failed",
            }
            else "stale"
        )
        reply = message(key, language)
    if result.get("sync") == "pending":
        reply += " " + message("sync", language)
    return reply


def proposal_reply(kind, service, details, zone, language):
    index = LANG.index(language) if language in LANG else 0
    return f"{HEADERS[index]} {ACTIONS[kind][index]} {service}, {' → '.join(details)} ({zone.key})."  # noqa: E501
