"""Line-aware display policy. Holds only indentation and pending-value state."""
import re
import unicodedata

FIELD = re.compile(
    r"""(?i)(?:auth(?:entication)?|(?:auth|client|account|api)[_. -]?key|"""
    r"""(?:session|connection)[_. -]?(?:id|key|string)|authorization|"""
    r"""cookies?(?:[_. -]?(?:jar|value|header|string|data))?|"""
    r"""token|password|passwd|passphrase|secret|credentials?|密钥|密码|令牌|私钥|凭证|"""
    r"""(?:access|private|secret)[_. -]?key(?:[_. -]?id)?)"""
    r"""(?:\\?["']\s*+\]?)?\s*+[:=]""")
SCHEME = re.compile(r"(?i)(?:basic|bearer)\s*$")
EMPTY = re.compile(r"""\s*+(?:[|>][-+0-9]*|["']|\\)?\s*+(?:#.*)?$""")


def _markup(line):
    plain = line.replace("*", "").replace(chr(96), "")
    return re.sub(r"(?<!\w)(_{1,3})([^\W_][\w. -]{0,48}?)([:=]?)\1(?!\w)", r"\2\3", plain)


class Fields:
    def __init__(self):
        self.depth = None
        self.waiting = False

        self.uncertain = False

    def mask(self, raw):
        if self.uncertain:
            return True
        line = unicodedata.normalize("NFKC", raw).expandtabs()
        depth = len(line) - len(line.lstrip())
        marked = _markup(line)
        field = None
        for match in FIELD.finditer(marked):
            field = match
        scheme = SCHEME.search(marked)
        if self.depth is not None:
            if not line.strip():
                return True
            if not self.waiting and depth <= self.depth:
                self.depth = None
        if field or scheme or self.depth is not None:
            self.depth = depth if self.depth is None else min(depth, self.depth)
            value = marked[field.end():] if field else marked
            self.waiting = bool(scheme or (field and EMPTY.fullmatch(value)))
            self.inspect_value(value)
            return True
        return False

    def inspect_value(self, value):
        # No guessing an endpoint for incomplete structured or escaped values.
        if (value.rstrip().endswith("\\") or any(value.count(q) % 2 for q in ("'", '"'))
                or any(value.count(a) > value.count(b) for a,b in ("[]", "{}", "()"))):
            self.uncertain = True


def diagnostic(text):
    """A flattened worker marker cannot prove where a private value ended."""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = _markup(normalized)
    if ("[redacted]" in normalized.lower() or FIELD.search(normalized)
            or re.search(r"(?i)\b(?:basic|bearer)(?:\s|$)", normalized)):
        return "[redacted]"[:len(text)]
    return text


def streams(text):
    state = Fields()
    return "\n".join(("**"[:len(row)] if state.mask(row) else row)
                     for row in text.split("\n"))
