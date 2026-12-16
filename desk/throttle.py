"""Sign-in throttling backed by PostgreSQL.

Counters are keyed by an HMAC of (username, client address) and of the client address alone, so
neither typed usernames nor passwords are stored. A lock on the username+address pair does not
stop the same account signing in from another address, which limits deliberate lock-out of a
colleague. Feedback is identical for existing and unknown usernames.
"""
import hashlib
import hmac
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import SignInThrottle

WINDOW = timedelta(minutes=15)
LOCKOUT = timedelta(minutes=15)
PAIR_LIMIT = 5
ADDRESS_LIMIT = 20
MESSAGE = "Too many sign-in attempts. Wait {minutes} minutes and try again, or ask your steward for help."


def _key(*parts):
    message = "\x1f".join(parts).encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def keys(username, address):
    return {"pair": _key("pair", username.casefold(), address), "address": _key("address", address)}


def locked_for(username, address, now=None):
    now = now or timezone.now()
    until = (SignInThrottle.objects.filter(key__in=keys(username, address).values(), locked_until__gt=now)
             .order_by("-locked_until").values_list("locked_until", flat=True).first())
    return until


@transaction.atomic
def record_failure(username, address, now=None):
    now = now or timezone.now()
    for kind, key in keys(username, address).items():
        row, _ = SignInThrottle.objects.select_for_update().get_or_create(
            key=key, defaults={"window_start": now, "failures": 0})
        if now - row.window_start > WINDOW:
            row.window_start, row.failures = now, 0
        row.failures += 1
        if row.failures >= (PAIR_LIMIT if kind == "pair" else ADDRESS_LIMIT):
            row.locked_until = now + LOCKOUT
        row.save()


def record_success(username, address):
    SignInThrottle.objects.filter(key=keys(username, address)["pair"]).update(failures=0, locked_until=None)


class ThrottledAuthenticationForm(AuthenticationForm):
    throttled = False

    def clean(self):
        username = (self.data.get("username") or "")[:150]
        address = (self.request.META.get("REMOTE_ADDR", "") if self.request else "")[:64]
        until = locked_for(username, address)
        if until:
            minutes = max(1, int((until - timezone.now()).total_seconds() // 60) + 1)
            self.throttled = True
            raise ValidationError(MESSAGE.format(minutes=minutes), code="throttled")
        try:
            cleaned = super().clean()
        except ValidationError:
            record_failure(username, address)
            raise
        record_success(username, address)
        return cleaned
