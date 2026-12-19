"""Resolve repeated preferences in the supplied order."""


def choose(values, mode):
    if mode == "first":
        return values[0]
    if mode == "last":
        return values[-1]
    raise ValueError("unsupported mode")
