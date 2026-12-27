"""Keeping stored credentials out of what the web pages get to see.

The settings page receives MASK in place of a stored password or token. When
it sends the settings back, MASK means "unchanged" and the stored value is
filled in again, but only for the same server and username: otherwise
changing the address would send the password to another server.
"""

MASK = "\u2022" * 8
_SECRET_KEYS = ("password", "token")


def same_server(a, b) -> bool:
    return str(a or "").strip().rstrip("/") == str(b or "").strip().rstrip("/")


def mask_presets(presets) -> list:
    """The DICOMweb presets with every stored password and token masked."""
    out = []
    for preset in presets or []:
        if isinstance(preset, dict):
            preset = {**preset, **{k: MASK for k in _SECRET_KEYS if preset.get(k)}}
        out.append(preset)
    return out


def unmask_presets(new, stored) -> str | None:
    """Fill in the masked values of *new* from *stored*, in place.

    Returns an error message when a masked value belongs to nothing stored.
    """
    for preset in new:
        for key in _SECRET_KEYS:
            if preset.get(key) != MASK:
                continue
            old = [p for p in stored or [] if p.get(key)
                   and same_server(p.get("base_url"), preset.get("base_url"))
                   and (p.get("username") or "") == (preset.get("username") or "")]
            # The same preset first; it may also have been renamed.
            old.sort(key=lambda p: p.get("name") != preset.get("name"))
            if not old:
                return (f"Enter the password or token of DICOMweb preset "
                        f"'{preset.get('name', '')}' again: the stored one belongs to "
                        "another server or username.")
            preset[key] = old[0][key]
    return None
