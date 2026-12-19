"""Trusted vocabulary shared by host-side plan validation and the isolated adapters."""
import re
from dataclasses import dataclass

TEMPLATE_CLASSES = {"csv": "_issue_agent_runtime.templates.csv_row.Csv",
                    "pagination": "_issue_agent_runtime.templates.pagination.Pagination"}
CASES = {"csv": ("plain", "empty", "quoted_comma", "escaped_quote", "mixed"),
         "pagination": ("first_page", "page_offset", "resize", "last_page", "sequence")}
PARAMETERS = {"csv": {"text": {"line", "text", "row", "record", "csv_line", "csv_text", "csv_row"}},
              "pagination": {"client": {"client", "http_client"}, "page": {"page", "page_number"},
                             "size": {"page_size", "size", "limit", "per_page"}}}


CSV_CONDITIONS = {
    "plain": {"comma"},
    "empty": {"comma", "empty"},
    "quoted_comma": {"comma", "quoted"},
    "escaped_quote": {"comma", "escaped"},
    "mixed": {"comma", "quoted", "escaped", "trailing", "unicode", "leading"},
}


@dataclass(frozen=True, order=True)
class PaginationSpec:
    response: str
    sort: str = ""
    origin: str = ""

    def valid(self):
        return (self.response in ("ids", "results") and self.sort in ("", "asc")
                and type(self.origin) is str and len(self.origin) <= 255
                and (not self.origin or re.fullmatch(r"https?://[a-z0-9]+(?:[.-][a-z0-9]+)*",
                                                     self.origin, re.ASCII) is not None))


def pagination_spec(job, function):
    if "unsupported_return" in function["clues"]:
        return None, "RETURN_UNVERIFIED"
    # The known service handler is independent of the client's request code.
    if "catalog_v2" in job and function["name"] == "fetch_page":
        return PaginationSpec("ids"), None
    clues = set(function["clues"])
    if not {"endpoint", "one_based", "ordered", "return_ids"} <= clues:
        return None, "PAGE_CONVENTION_UNVERIFIED"
    if "query" not in clues or "unsupported_query" in clues:
        return None, "QUERY_UNVERIFIED"
    if "sort" in clues and "sort_asc" not in clues:
        return None, "SORT_UNVERIFIED"
    shapes = [key for key in ("ids", "results") if "response_" + key in clues]
    if len(shapes) != 1 or "unsupported_response" in clues:
        return None, "RESPONSE_UNVERIFIED"
    spec = PaginationSpec(shapes[0], "asc" if "sort_asc" in clues else "", function.get("origin", ""))
    if "unsupported_origin" in clues or not spec.valid():
        return None, "ORIGIN_UNVERIFIED"
    return spec, None


def eligibility(job, function):
    """Use the same independent evidence at admission and when verifying a worker record."""
    clues = set(function["clues"])
    if {"csv", "row", "strings"} <= clues:
        return "csv", [key for key, needs in CSV_CONDITIONS.items() if needs <= clues], None
    known = "catalog_v2" in job and function["name"] == "fetch_page"
    if known or "paging" in clues:
        spec, reason = pagination_spec(job, function)
        if spec is None:
            return "pagination", [], reason
        cases = CASES["pagination"]
        return "pagination", list(cases if known or "last" in clues else cases[:3]), None
    return None, [], None
