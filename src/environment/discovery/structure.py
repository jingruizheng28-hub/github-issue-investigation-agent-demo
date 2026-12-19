"""Static helper run with -I -S. Parse bytes without importing checkout modules."""
import ast
import json
import re
import sys
from functools import cache

# CPython 3.12 ships the SHA-256 implementation in the interpreter.
# Avoid loading the shared OpenSSL library into every short-lived reader.
try:
    from _sha2 import sha256
except ImportError:
    from hashlib import sha256

# Keep evidence locations and a small vocabulary. Do not forward source, prose or Issue text.
CLUES = {
    "csv": r"\bcsv\b|逗号分隔值",
    "row": r"\b(?:single|one|a) (?:csv )?(?:record|row|line)\b|一行|单行",
    "strings": r"(?:list|array) of (?:strings?|str)\b|list\[str\]|字符串列表",
    "comma": r"comma[- ](?:separated|delimited|delimiter)|delimiter (?:is )?(?:a )?comma|逗号分隔",
    "empty": r"(?:keep|preserve|retain)s? (?:interior |middle |embedded )?empty fields?|保留(?:中间)?空字段",
    "quoted": r"quoted commas?|commas? (?:inside|in) (?:double[- ]?)?quotes|引号内(?:的)?逗号",
    "escaped": r"doubled? (?:double )?quotes? (?:as |for |to )?escap(?:e|es|ing)|escaped (?:double )?quotes?|双引号转义",
    "trailing": r"(?:retain|keep|preserve)s? (?:a )?trailing empty fields?|保留(?:末尾|尾部)空字段",
    "unicode": r"(?:preserve|keep|support|accept|retain)s? unicode(?: and leading zero(?:es|s)?)?|(?:保留|支持|接受)中文(?:(?:和|及|与)前导零)?",
    "leading": (r"\b(?:preserve|keep|retain)s? (?:unicode and )?(?:the |all )?leading zero(?:es|s)?\b"
                r"|保留(?:中文(?:和|及|与))?(?:所有)?前导零"),
    "paging": r"\bpaginat(?:e|ion|ed)\b|分页",
    "one_based": r"one[- ]based|1[- ]based|pages? start(?:s)? (?:at|from) 1|页码从 ?1 ?开始",
    "ordered": r"ascending (?:integer |item )?ids|ids in ascending order|升序\s*id",
    "endpoint": r"\bget /items$",
    "query": r"page 和 limit 参数",
    "return_ids": (r"returns? (?:the |a )?(?:list of )?(?:ascending )?(?:integer )?ids"
                   r"(?: as a list(?: of integers)?)?|返回(?:整数|商品)?\s*ids?\s*列表"),
    "last": r"(?:short|partial) (?:last|final) page|末页不足|末页可少于",
}


def symbol(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def pagination_assertions(cls):
    """Recognize the two documented calls and the real comparison, independent of HTTP faults."""
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    if not {"assert_page", "test_first_page", "test_second_page", "setUp"} <= methods.keys():
        return False
    helper = methods["assert_page"]
    assigned = any(isinstance(n, ast.Assign) and symbol(n.targets[0]) == "actual"
                   and isinstance(n.value, ast.Call) and symbol(n.value.func) == "fetch_page"
                   and [symbol(a) for a in n.value.args] == ["client"]
                   and {k.arg: symbol(k.value) for k in n.value.keywords} ==
                   {"page": "page", "page_size": "page_size"} for n in ast.walk(helper))
    compared = any(isinstance(n, ast.Call) and symbol(n.func) == "assertEqual"
                   and [symbol(a) for a in n.args] == ["actual", "expected"] for n in ast.walk(helper))
    transport = any(isinstance(n, ast.Call) and symbol(n.func) == "MockTransport"
                    and [symbol(a) for a in n.args] == ["handle_request"] for n in ast.walk(methods["setUp"]))
    for name, page, size, ids in (("test_first_page", 1, 2, [1, 2]), ("test_second_page", 2, 3, [4, 5, 6])):
        calls = [n for n in ast.walk(methods[name]) if isinstance(n, ast.Call) and symbol(n.func) == "assert_page"]
        if len(calls) != 1:
            return False
        try:
            if {k.arg: ast.literal_eval(k.value) for k in calls[0].keywords} != dict(
                    page=page, page_size=size, expected=ids):
                return False
        except (ValueError, TypeError):
            return False
    return assigned and compared and transport


# A mention of a capability is not an affirmative clause. Keep exclusions
# separately so that a later positive clause cannot erase a contradiction.
NEGATIVE = (
    r"\b(?:no|not|never|without|unsupported|except|cannot|[a-z]+n['’]t|may|might|optional(?:ly)?|"
    r"invalid|forbidden|disallowed|reject(?:s|ed|ing)?|exclude[sd]?|forbids?|disallows?|"
    r"(?:strip|trim|remove|drop|discard|ignore|omit|normalize)s?)\b"
    r"|不(?:能|可|支持|接受|允许|保留|返回|含|包括|提供)|拒绝|禁止|无效|排除|可能|可选|去掉|去除|移除|删除|忽略|丢弃")
SUBJECTS = {
    "empty": r"(?:interior |middle |embedded )?empty fields?|(?:中间)?空字段",
    "trailing": r"trailing empty fields?|(?:末尾|尾部)空字段",
    "leading": r"leading zero|前导零",
    "unicode": r"\bunicode\b|中文|non[- ]?ascii",
}
FIELDS = {"quoted", "escaped", "empty", "trailing", "unicode", "leading", "comma"}
RETURN = r"\b(?:returns?|yields?|output|tuple|generator|iterator|set of ids)\b|返回|元组|生成器"


@cache
def _patterns():
    # Only fixed vocabulary is cached. Test-only modules with no documented
    # top-level functions don't need the adapter grammar at all.
    return ({k: re.compile(v, re.I) for k, v in CLUES.items()},
            re.compile(NEGATIVE, re.I), re.compile(RETURN, re.I))


def contract_clues(doc):
    # Reject an overlong contract as a whole. Its unseen suffix could
    # qualify any promise in the prefix.
    if not doc:
        return set(), {}
    if len(doc) > 4096:
        return {"unsupported_return"}, {}
    patterns, denial, returns = _patterns()
    clauses = [s.strip() for s in re.split(r"[.;\n。；，]|\s+(?:but|however)\s+", doc, flags=re.I) if s.strip()]
    clues, excluded, positive = set(), set(), []
    for clause in clauses:
        negative = denial.search(clause)
        if re.search(r"\bascii[- ]only\b|\bonly ascii\b|仅(?:支持|限)?\s*ascii", clause, re.I):
            excluded.add("unicode")
        if negative:
            for key, pattern in patterns.items():
                if pattern.search(clause):
                    excluded.add(key)
            for key, pattern in SUBJECTS.items():
                if re.search(pattern, clause, re.I):
                    if key != "empty" or not re.search(SUBJECTS["trailing"], clause, re.I):
                        excluded.add(key)
            if re.search(r"\b(?:query|limit|params?|sort)\b", clause, re.I):
                clues.add("unsupported_query")
            if re.search(r"\b(?:response|json)\b|响应", clause, re.I):
                clues.add("unsupported_response")
            if re.search(r"\bbase url\b", clause, re.I):
                clues.add("unsupported_origin")
        else:
            positive.append(clause)
            field = re.sub(r"^(?:(?:supports?|accepts?|allows?) |支持|允许|接受)", "", clause, flags=re.I)
            for key, pattern in patterns.items():
                if key in FIELDS:
                    if pattern.fullmatch(clause) or pattern.fullmatch(field):
                        clues.add(key)
                elif key == "return_ids":
                    if pattern.fullmatch(clause):
                        clues.add(key)
                elif pattern.search(clause):
                    clues.add(key)
        if returns.search(clause) and (negative or not patterns["return_ids"].fullmatch(clause)):
            if not (not negative and patterns["strings"].search(clause)
                    and not re.search(r"\b(?:tuple|iterator|generator|or)\b|元组|或", clause, re.I)):
                clues.add("unsupported_return")
        if re.search(r"\b(?:zero|0)[- ]based\b|pages? starts? (?:at|from) 0|页码从 ?0", clause, re.I):
            excluded.add("one_based")
        if re.search(r"\bdescending\b|降序", clause, re.I):
            excluded.add("ordered")
    clues.difference_update(excluded)
    extra = {}
    if "paging" not in clues:
        return clues, extra
    for clause in positive:
        query = re.fullmatch(r"(?:query|params?|parameters?)[: =]+(.+)", clause, re.I)
        if query:
            params = re.split(r"(?:,\s*|\s+(?:and|&)\s+|\s+)", query[1])
            if params in (["page", "limit"], ["page", "limit", "sort"]):
                clues.add("query")
                if "sort" in params:
                    clues.add("sort")
            else:
                clues.add("unsupported_query")
        if re.search(r"\bsort\b", clause, re.I) and not query:
            if re.fullmatch(r"(?:always request )?sort\s*=\s*asc", clause, re.I):
                clues.add("sort_asc")
            else:
                clues.add("unsupported_query")
        if re.search(r"\b(?:response|json)\b|响应", clause, re.I):
            if re.fullmatch(r"response (?:json:\s*|contains (?:an? )?)ids (?:array|list)", clause, re.I):
                clues.add("response_ids")
            elif re.fullmatch(r"response contains results as objects with id", clause, re.I):
                clues.add("response_results")
            else:
                clues.add("unsupported_response")
    origins = re.findall(r"\bbase url\s*[:=]?\s*(\S+)", doc, re.I)
    if origins or re.search(r"https?://|\bbase url\b", doc, re.I):
        origin = origins[0].lower().removesuffix(".").removesuffix("/") if len(origins) == 1 else ""
        if len(origin) <= 255 and re.fullmatch(r"https?://[a-z0-9]+(?:[.-][a-z0-9]+)*", origin, re.ASCII):
            extra["origin"] = origin
        else:
            clues.add("unsupported_origin")
    return clues, extra


def function(node):
    doc = ast.get_docstring(node, clean=False) or ""
    clues, extra = contract_clues(doc)
    if node.returns:
        annotation = ast.unparse(node.returns).strip("'\"").removeprefix("typing.")
        if annotation in ("list[str]", "List[str]"):
            clues.add("unsupported_return" if "paging" in clues else "strings")
        elif annotation in ("list[int]", "List[int]"):
            if "csv" in clues:
                clues.add("unsupported_return")
        elif annotation not in ("list", "List"):
            clues.add("unsupported_return")
    if "unsupported_return" in clues:
        clues.discard("strings")
    calls = {symbol(n.func) for n in ast.walk(node) if isinstance(n, ast.Call)}
    if node.name == "handle_request":
        # Independent service contract, including its data set and slicing convention.
        nodes = list(ast.walk(node))
        values = {n.value for n in nodes if isinstance(n, ast.Constant) and type(n.value) is str}
        if {"/items", "GET", "ids", "limit", "page"} <= values:
            clues.add("catalog_endpoint")
        if ("catalog_endpoint" in clues
                and any(isinstance(n, ast.Call) and ast.unparse(n) == "range(1, 11)" for n in nodes)
                and any(isinstance(n, ast.BinOp) and ast.unparse(n) == "(page - 1) * limit" for n in nodes)
                and any(ast.unparse(n.value) ==
                        "httpx.Response(200, json={'ids': items[start:start + limit]})"
                        for n in nodes if isinstance(n, ast.Return) and n.value is not None)):
            clues.add("catalog_v2")
    args = node.args
    return dict(name=node.name, line=node.lineno, **extra,
                params=[a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)],
                clues=sorted(clues), calls=sorted(calls & {"reader", "split", "get", "json", "request"}),
                async_def=isinstance(node, ast.AsyncFunctionDef))


def extract(raw):
    tree = ast.parse(raw.decode("utf-8-sig"), filename="<candidate>")
    imports, references, classes, functions = set(), set(), [], []
    standard = {"TestCase", "IsolatedAsyncioTestCase"}
    testcase = standard.copy()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imports.update(a.name.split(".")[0] for a in n.names)
        if isinstance(n, ast.ImportFrom) and n.module and not n.level:
            imports.add(n.module.split(".")[0])
            for item in n.names:
                if n.module == "unittest" and item.name in standard:
                    testcase.add(item.asname or item.name)
                if n.module in ("catalog_client", "catalog_service") and not item.asname:
                    references.add(n.module + "." + item.name)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = [n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                       and n.name.startswith("test")]
            bases = [symbol(base) for base in node.bases]
            cls = dict(name=node.name, line=node.lineno, bases=bases, methods=methods,
                       unittest=bool(testcase.intersection(bases)))
            if cls["unittest"]:
                testcase.add(node.name)
            if node.name == "CatalogPaginationTests" and cls["unittest"]:
                cls["pagination"] = pagination_assertions(node)
            classes.append(cls)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(function(node))
    return dict(sha256=sha256(raw).hexdigest(), imports=sorted(imports),
                references=sorted(references), classes=classes, functions=functions)


def parse(raw):
    try:
        data = extract(raw)
        return "STRUCTURE_LIMIT" if len(json.dumps(data)) > 65536 else data
    except UnicodeError:
        return "ENCODING_ERROR"
    except SyntaxError:
        return "SYNTAX_ERROR"
    except (RecursionError, MemoryError, ValueError, OverflowError):
        return "AST_LIMIT"


if __name__ == "__main__":
    import base64
    import warnings
    warnings.simplefilter("ignore")
    for index, line in enumerate(sys.stdin.buffer):
        data = parse(base64.b64decode(line))
        print(json.dumps([index, data], ensure_ascii=True), flush=True)
