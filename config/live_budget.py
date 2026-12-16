"""Local admission gate shared by the supported live entry points."""
import fcntl
import os
from decimal import Decimal

# The combined ceiling for every live-AI ledger on this machine, in NZ$ ledger units (requests are priced conservatively
# at NZ$2.00 per US$; see scripts/pilot.py PRICING). Historical spend is never reset; the gate refuses any request that
# cannot be reserved under this ceiling. A small default; set DATADESK_AI_CEILING_NZD to choose your own limit.
CEILING = Decimal(os.environ.get("DATADESK_AI_CEILING_NZD", "2.00"))
if not CEILING.is_finite() or CEILING < 0:
    raise ValueError("DATADESK_AI_CEILING_NZD must be a non-negative amount.")
LOCK_NAME = "live-ai.lock"
LOCK_ENV = "DATADESK_OPENAI_LOCK_FD"


def inherited_lock(state, descriptor):
    """Verify the live launcher handed Django the open, locked file description."""
    try:
        fd = int(descriptor)
        if fd < 3 or not os.path.samestat(os.fstat(fd), (state / LOCK_NAME).stat()):
            return False
        # An unrelated open file description cannot acquire a lock while the launcher holds it.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (TypeError, ValueError, OSError):
        return False
    os.set_inheritable(fd, False)
    return True
