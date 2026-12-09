"""Read aliases for the single-operator owner. Writes keep the real subject."""

_OWNER = frozenset({"local-admin", "default_user"})


def owner_subject_aliases(subject: str) -> set[str]:
    """local-admin and default_user are one owner for entitlement and usage reads."""
    if subject in _OWNER:
        return set(_OWNER)
    return {subject}
