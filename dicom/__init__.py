"""DICOM helper package."""


def save_dataset(ds, dest) -> None:
    """Write *ds* to *dest* (a path or file-like object).

    Wraps ``Dataset.save_as()``, falling back to the pydicom 2.x keyword
    (``write_like_original``) when the 3.x keyword (``enforce_file_format``)
    isn't supported by the installed pydicom version.
    """
    try:
        ds.save_as(dest, enforce_file_format=True)
    except TypeError:
        ds.save_as(dest, write_like_original=False)


# Largest picture that is decoded, in pixels and in bytes. A small compressed
# file can claim to be far larger than the computer's memory.
MAX_IMAGE_PIXELS  = 60_000_000
MAX_DECODED_BYTES = 2 * 1024 ** 3


def check_pixel_size(ds) -> None:
    """Raise ValueError when the decoded pixel data of *ds* would be huge."""
    def number(name, default):
        return max(1, int(getattr(ds, name, None) or default))

    size = (number("Rows", 1) * number("Columns", 1) * number("SamplesPerPixel", 1)
            * number("NumberOfFrames", 1) * number("BitsAllocated", 8) / 8)
    if size > MAX_DECODED_BYTES:
        raise ValueError(f"the image is too large to decode ({size / 1024 ** 3:.1f} GB, "
                         f"limit {MAX_DECODED_BYTES // 1024 ** 3} GB)")
