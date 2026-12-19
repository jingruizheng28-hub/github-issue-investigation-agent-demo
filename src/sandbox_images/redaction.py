"""Plain-text diagnostics only. Never use display text as an identity."""
import re
import unicodedata

# Shared with the byte-stream decoder. Keep the PEM label bounded so that
# a split delimiter needs only a short lookbehind, even in a very long log.
FIELD_NAME = (r"token|password|passwd|secret|authorization|api[_ -]?key|cookie|credential|"
              r"private[_ -]?key|secret[_ -]?key|access[_ -]?key(?:[_ -]?id)?")
PATH_START = r"(?<![a-z0-9])[a-z]:[\\/]|\\\\|/(?:users|home|root|var|etc|private|tmp|opt|mnt|usr|workspace)/"
PEM_BEGIN = r"-----BEGIN ((?:[A-Z0-9 -]{1,48} )?PRIVATE KEY(?: BLOCK)?)-----"
_PEM = re.compile(PEM_BEGIN + r".*?(?:-----END \1-----|\Z)", re.I | re.S)
_FIELD = re.compile(
    rf"""(?i)(?:{FIELD_NAME})["']?\s*[:=].*|(?:bearer|basic)\s+\S+|"""
    r"(?:gh[pousr]_|github_pat_|sk-)[\w-]+|AKIA[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.[\w-]+"
)
_PATH = re.compile(rf"""(?i)(?:{PATH_START})[^'"\n<>]*""")
_AUTH = re.compile(r"(?i)(://)[^/\s]*@")


def scrub(text):
    text = _PEM.sub("[redacted]", text)
    text = _AUTH.sub(r"\1[redacted]@", text)
    text = _FIELD.sub("[redacted]", text)
    return _PATH.sub("[path]", text)


def line(text):
    # Keep each untrusted value on one line even after rendering Unicode.
    return "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c
                   for c in scrub(text))
