import getpass

from ..models import AuditEntry


def current_user():
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return ""


def log(action, summary, details=None, pair=None):
    return AuditEntry.objects.create(user=current_user(), action=action, summary=summary[:500],
                                     details=details or {}, pair=pair)
