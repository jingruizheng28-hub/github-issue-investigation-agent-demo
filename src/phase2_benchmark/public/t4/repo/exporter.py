"""Encode a sequence using the optional sheet backend."""


def export(rows):
    from sheet_backend_ext import encode
    return encode(rows)
