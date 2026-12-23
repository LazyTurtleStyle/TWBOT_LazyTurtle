"""Villages in the config that the last overview did not list.

Most likely lost. They keep their settings and their cached snapshot until that
is certain (TWB.prune_lost_villages), but in the meantime nothing may be sent
to them or sold from them: the game answers for a village that is not yours
with one that is, so such a request does something else than it says.
"""

missing = set()


def update(configured, found):
    """Note which of the configured villages a complete overview did not show."""
    missing.clear()
    missing.update({str(v) for v in configured} - {str(v) for v in found})


def present(villages):
    """A {village id: ...} dict without the villages that are missing."""
    return {vid: v for vid, v in (villages or {}).items() if str(vid) not in missing}
