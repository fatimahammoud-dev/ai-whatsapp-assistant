"""Conservative screening of optional AI memory, not a general PII detector."""

import re

_SENSITIVE = re.compile(
    r"\b(?:passwords?|passcodes?|credentials?|secrets?|api[ _-]*keys?|access[ _-]*tokens?|refresh[ _-]*tokens?|tokens?|bearer|diagnos(?:is|es|ed|tic)|prescriptions?|ordonnances?|mot de passe)\b"  # noqa: E501
    r"|كلمة السر|كلمة المرور|رمز الدخول|مفتاح الواجهة|تشخيص|وصفة طبية",
    re.IGNORECASE,
)


def safe_memory_text(value):
    """Discard suspicious free text rather than propagating it across turns."""
    if not isinstance(value, str) or _SENSITIVE.search(value):
        return ""
    return value
