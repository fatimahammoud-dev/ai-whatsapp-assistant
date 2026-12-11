"""Deterministic replies for authoritative customer booking reads."""

import re

LANGUAGES = ("en", "ar", "fr", "arabizi")
TEXT = {
    "not_found": (
        "No matching appointment was found.",
        "ما لقيت موعد مطابق لطلبك.",
        "Aucun rendez-vous correspondant trouvé.",
        "Ma la2et maw3ad byetabe2 talabik.",
    ),
    "lookup_failed": (
        "I could not verify your appointments right now. Please try again.",
        "ما قدرت أتأكد من مواعيدك هلّق. جرّب مرة تانية.",
        "Je ne peux pas vérifier vos rendez-vous pour le moment.",
        "Ma 2dert et2akkad men mawa3idak halla2.",
    ),
    "invalid": (
        "Please check the requested date, time or filter.",
        "تأكّد من التاريخ والوقت المطلوبين.",
        "Veuillez vérifier la date, l’heure ou le filtre.",
        "T2akkad men el tarikh wel wa2et.",
    ),
    "ambiguous": (
        "Which appointment do you mean?",
        "أي موعد قصدك؟",
        "De quel rendez-vous s’agit-il ?",
        "Ayya maw3ad asdak?",
    ),
    "available": (
        "That appointment time is available.",
        "هالوقت متاح.",
        "Ce créneau est disponible.",
        "Hal wa2et meteh.",
    ),
    "unavailable": (
        "That appointment time is unavailable.",
        "هالوقت مش متاح.",
        "Ce créneau est indisponible.",
        "Hal wa2et mesh meteh.",
    ),
    "more": (
        "More appointments are on the next page.",
        "في مواعيد كمان بالصفحة الجاية.",
        "D’autres rendez-vous figurent sur la page suivante.",
        "Fi mawa3id kamen bel saf7a el jeye.",
    ),
    "confirmed": ("confirmed", "مؤكّد", "confirmé", "m2akkad"),
    "cancelled": ("cancelled", "ملغى", "annulé", "melghe"),
    "completed": ("completed", "مكتمل", "terminé", "mektamel"),
    "no_show": ("missed", "غياب", "absent", "ghiyeb"),
}


def explicit_language(text):
    lowered = text.casefold()
    explicit = (
        (
            "arabizi",
            r"\barabizi\b|\blatin (?:letters|script)\b|بالأحرف اللاتينية|بحروف لاتينية",
        ),
        ("en", r"\bin english\b|\ben anglais\b|بالإنجليزي|بالانجليزي|بالإنكليزي"),
        ("fr", r"\bin french\b|\ben français\b|\ben francais\b|بالفرنسي|بالفرنسية"),
        ("ar", r"\bin arabic\b|\ben arabe\b|بالعربي|باللغة العربية|باللبناني"),
    )
    for language, pattern in explicit:
        if re.search(pattern, lowered):
            return language
    return None


def remember_explicit_language(text, conversation):
    """Only persist a deliberate language preference, never free-form sensitive text."""
    from conversations.models import EndUser
    from integrations.work import fenced

    language = explicit_language(text)
    if not language or not conversation.tenant.memory_enabled:
        return
    if conversation.end_user.tenant_id != conversation.tenant_id:
        return

    @fenced
    def persist():
        EndUser.objects.filter(
            pk=conversation.end_user_id, tenant_id=conversation.tenant_id
        ).update(preferred_language=language)

    persist()
    conversation.end_user.preferred_language = language


def language_for(text, conversation):
    requested = explicit_language(text)
    if requested:
        return requested
    lowered = text.casefold()
    if re.search(r"[\u0600-\u06ff]", text):
        return "ar"
    if re.search(
        r"\b(maw3ad|mawa3id|baddi|bade|badi|shou|shu|akeed|akid|eh|ma bade|bokra|bukra|fathen|fat7in|fate7in|feke|fiki|fik|taatene|ta3tine|adeh|addeh|tyb|tayeb|halla2|hala2|wa2et|3andak|3andkon|ma3le)\b",  # noqa: E501
        lowered,
    ):
        return "arabizi"
    if re.search(
        r"\b(français|francais|bonjour|rendez-vous|réservation|disponible|horaires|merci|annuler|parler|humain|conseiller|dimanche|lundi|mardi|mercredi|jeudi|vendredi|samedi|ouverts?|ouvertes?|fermé|fermés|demain)\b",
        lowered,
    ):
        return "fr"
    if re.search(
        r"\b(my|when|appointment|appointments|please|bookings|available|book|hello|cancel|human|staff|speak|talk)\b",
        lowered,
    ):
        return "en"
    aliases = {"english": "en", "arabic": "ar", "lebanese arabic": "ar", "french": "fr"}
    defaults = conversation.tenant.language_defaults or []
    if not isinstance(defaults, list):
        defaults = []
    for value in (conversation.end_user.preferred_language, *defaults):
        if isinstance(value, str):
            language = aliases.get(value.casefold(), value.casefold())
            if language in LANGUAGES:
                return language
    return "en"


def render_availability(
    slots, *, language, tenant, more=False, exact_time=None, complete_day=False
):
    from zoneinfo import ZoneInfo

    headers = {
        "en": (
            "Available appointment times: ",
            "No appointment times are available for that request.",
        ),
        "ar": ("هيدي المواعيد المتاحة: ", "ما في مواعيد متاحة لهالطلب."),
        "fr": (
            "Voici les horaires disponibles : ",
            "Aucun créneau n'est disponible pour cette demande.",
        ),
        "arabizi": (
            "Hayde el mawa3id el metaha: ",
            "Ma fi mawa3id metaha la hal talab.",
        ),
    }
    available, empty = headers[language]
    if not slots:
        if exact_time:
            return {
                "en": "No available appointment starts at {time} in the requested period.",  # noqa: E501
                "ar": "ما في موعد متاح الساعة {time} ضمن الفترة اللي طلبتيها.",
                "fr": "Aucun rendez-vous disponible à {time} sur la période demandée.",
                "arabizi": "Ma fi maw3ad meteh se3a {time} bel fatra li talabtiya.",
            }[language].format(time=exact_time)
        return empty
    zone = ZoneInfo(tenant.timezone)

    def local_start(slot):
        value = slot.start
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=zone)
        return value.astimezone(zone)

    reply = available + ", ".join(
        local_start(slot).strftime("%Y-%m-%d %H:%M") for slot in slots
    )
    if more:
        reply += (
            "\n"
            + {
                "en": "More matching times are available; ask for more times.",
                "ar": "في أوقات إضافية متاحة كمان، فيك تطلبي باقي الأوقات.",
                "fr": "D’autres créneaux correspondent à votre demande.",
                "arabizi": "Fi aw2at metaha kamen, fike tetlobe el ba2ye.",
            }[language]
        )
    elif complete_day:
        reply += (
            "\n"
            + {
                "en": "These are all the remaining matching times for this day.",
                "ar": "هيدي كل الأوقات المتبقية اللي بتناسب طلبك بهالنهار.",
                "fr": "Ce sont tous les créneaux restants correspondant à votre demande ce jour-là.",  # noqa: E501
                "arabizi": "Hayde kell el aw2at el ba2ye li bteneseb talabik hal nhar.",
            }[language]
        )
    return reply


def render_lookup(result, *, language, exact=False):
    index = LANGUAGES.index(language)
    lines = []
    if result.bookings:
        if result.outcome == "ambiguous":
            lines.append(TEXT["ambiguous"][index])
        for item in result.bookings:
            lines.append(
                f"{item.start:%Y-%m-%d %H:%M}–{item.end:%H:%M} "
                f"{item.service} ({TEXT[item.status][index]})"
            )
        if result.has_more:
            lines.append(TEXT["more"][index])
    else:
        key = result.outcome
        if not exact and key == "unavailable":
            key = "lookup_failed"
        lines.append(TEXT[key][index])
    return "\n".join(lines)


def booking_lookup_signals(request, reply):
    """Return distinct request and assertion signals for a conservative read guard."""
    personal = (
        r"(?:my (?:next |existing |upcoming |confirmed )?(?:appointments?|bookings?)"
        r"|do i have (?:an? |any )?(?:appointments?|bookings?)"
        r"|mes rendez-vous|mon rendez-vous|موعدي|مواعيدي|maw3ade|mawa3ide)"
    )
    assertion = (
        r"(?:you (?:have|don't have|do not have) (?:an? |any |no |\d+ )?(?:upcoming |confirmed )?(?:appointments?|bookings?)|your (?:appointment|booking) "  # noqa: E501
        r"(?:is|was|has)|no (?:appointments?|bookings?) (?:exist|were found)"
        r"|vous (?:avez|n[’']avez) (?:pas de |un |des )?rendez-vous|موعدك (?:مؤكد|ملغى)|ما عندك موعد)"  # noqa: E501
    )
    appointment = (
        r"appointment|booking|reservation|réservation|rendez-vous|موعد|مواعيد|maw3ad"
    )
    return (
        bool(re.search(personal, request, re.I)),
        bool(re.search(appointment, reply, re.I) and re.search(assertion, reply, re.I)),
    )


def requires_booking_lookup(request, reply):
    """Compatibility: conservative read guard for callers without semantic context."""
    return any(booking_lookup_signals(request, reply))
