"""Public facts used by the booking assistant."""

from zoneinfo import ZoneInfo

from django.utils import timezone

from bookings.models import BlockedDate, EmergencyClosure, Service


def list_services(tenant):
    return list(
        Service.objects.filter(tenant=tenant, is_active=True)
        .order_by("name", "pk")
        .values("name", "description", "price", "currency", "duration_minutes")
    )


def public_profile(tenant):
    fields = (
        "business_name",
        "business_description",
        "public_address",
        "public_phone",
        "public_email",
        "parking_information",
        "working_hours",
        "timezone",
        "allow_customer_cancellation",
        "allow_customer_rescheduling",
        "booking_buffer_minutes",
        "cancellation_notice_minutes",
        "rescheduling_notice_minutes",
        "allow_same_day_booking",
        "minimum_booking_notice_minutes",
        "maximum_booking_horizon_days",
    )
    today = timezone.localdate(timezone=ZoneInfo(tenant.timezone))
    return {
        **{key: getattr(tenant, key) for key in fields},
        "closed_dates": list(
            BlockedDate.objects.filter(tenant=tenant, date__gte=today)
            .order_by("date")
            .values_list("date", flat=True)
        ),
        "emergency_closures": list(
            EmergencyClosure.objects.filter(
                tenant=tenant, reopened_at__isnull=True, last_date__gte=today
            ).values("first_date", "last_date", "interval_start", "interval_end")
        ),
        "services": list_services(tenant),
    }


def render_services(rows, language):
    index = ("en", "ar", "fr", "arabizi").index(language)
    if not rows:
        return (
            "No services are currently listed.",
            "ما في خدمات مدرجة حالياً.",
            "Aucun service disponible.",
            "Ma fi khadamat madrouje.",
        )[index]
    lines = []
    for row in rows:
        price = (
            f'{row["price"]} {row["currency"]}'.strip()
            if row["price"] is not None
            else (
                "Price unavailable",
                "السعر مش مذكور",
                "Tarif indisponible",
                "Se3r mesh ma3rouf",
            )[index]
        )
        unit = ("min", "دقيقة", "min", "d2i2a")[index]
        details = [
            row["name"],
            row["description"],
            f'{row["duration_minutes"]} {unit}',
            price,
        ]
        lines.append(" · ".join(part for part in details if part))
    return "\n".join(lines)


PUBLIC_DETAILS = {
    "business_description": ("About", "عن المؤسسة", "Présentation", "3an el mahal"),
    "public_phone": ("Phone", "تلفون", "Téléphone", "Telephone"),
    "public_email": ("Email", "إيميل", "E-mail", "Email"),
    "public_address": ("Address", "العنوان", "Adresse", "3enwen"),
    "parking_information": ("Parking", "الموقف", "Stationnement", "Parking"),
}


def get_business_info(tenant, detail):
    if detail not in PUBLIC_DETAILS:
        raise ValueError("Unknown public detail")
    return detail, getattr(tenant, detail)


def render_detail(result, language):
    index = ("en", "ar", "fr", "arabizi").index(language)
    detail, value = result
    unavailable = ("Not listed", "مش مذكور", "Non renseigné", "Mesh ma3rouf")[index]
    return f"{PUBLIC_DETAILS[detail][index]}: {value or unavailable}"
