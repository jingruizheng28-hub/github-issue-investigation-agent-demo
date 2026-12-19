"""Only the explicit unit lane. No SDK imports, transport, target execution or network."""
import sys
import types
import re
from boot import check


class Flat:
    # Only for exercising the six closed, flat schemas in this pinned release.
    @staticmethod
    def check_schema(s):
        check(s["type"] == "object" and s["additionalProperties"] is False)
        for v in s["properties"].values():
            check(set(v) <= {"type", "minimum", "maximum", "pattern", "description", "minLength", "maxLength"})

    def __init__(self, s):
        self.check_schema(s)
        self.schema = s

    def is_valid(self, args):
        s = self.schema
        if not set(s["required"]) <= args.keys() <= s["properties"].keys():
            return False
        for k, x in args.items():
            spec = s["properties"][k]
            if spec["type"] == "string":
                if (type(x) is not str or not spec.get("minLength", 0) <= len(x) <= spec.get("maxLength", 2048)
                        or not re.fullmatch(spec.get("pattern", "(?s:.*)"), x)):
                    return False
            elif type(x) is not int or not spec["minimum"] <= x <= spec["maximum"]:
                return False
        return True


def install():
    http = sys.modules["httpx"] = types.ModuleType("httpx")
    http.Response = http.Client = object
    schema = sys.modules["jsonschema"] = types.ModuleType("jsonschema")
    schema.Draft202012Validator = Flat
    errors = sys.modules["jsonschema.exceptions"] = types.ModuleType("jsonschema.exceptions")
    errors.SchemaError = ValueError
