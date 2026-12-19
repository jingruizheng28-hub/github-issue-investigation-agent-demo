"""Conservative, closed proposition grammar. Unparsed language goes to a person.

Whole clauses bind subject, action, object and polarity. These rules can label
claims, never award a hit. The judge separately requires traceable evidence.
"""
from dataclasses import dataclass
import re
import unicodedata

from .storage import fingerprint, require, safe


@dataclass(frozen=True)
class Atom:
    code: str
    roles: frozenset
    cases: frozenset
    pattern: re.Pattern
    contrary: bool = False
    question: bool = False


def _atom(code, cases, roles, *patterns, contrary=False, question=False):
    return Atom(code, frozenset(roles.split()), frozenset(cases.split()),
                re.compile("|".join(f"(?:{p})" for p in patterns)), contrary, question)


CLIENT = r"(?:客户端(?:的?fetch_page)?|fetch_page|(?:the )?client)"
SERVER = r"(?:服务端|服务器|接口|handle_request|(?:the )?(?:server|endpoint|service))"
MODES = "first_5 first_6 last_7 last_8"
ALL = "api csv uncertain environment"
RULES = [
    _atom("open_question", ALL, "", r"(?!)", question=True),
    _atom("sends_page_size", "api", "sender",
          CLIENT + r"(?:发送|传入|提交|使用|传递|传的参数是)(?:了|的是)?(?:参数|参数名)?page_size(?:参数|作为每页数量)?",
          CLIENT + r" (?:sends|passes|uses|supplies) (?:the )?page_size(?: parameter)?",
          r"(?:请求|客户端请求)(?:中|里)?(?:携带|使用|发送)的?(?:是)?page_size"),
    _atom("requires_limit", "api", "receiver",
          SERVER + r"(?:却|只|实际)?(?:要求|需要|读取|接受|期望|检查|查找)(?:的|的是)?(?:参数)?limit(?:参数)?",
          SERVER + r" (?:requires|expects|reads|checks for|only accepts) (?:the )?limit(?: parameter)?"),
    _atom("contract_mismatch", "api", "sender receiver",
          CLIENT + r"(?:发送|传入|使用)了?page_size(?:而非|而不是)(?:服务端要求的)?limit",
          CLIENT + r" (?:sends|passes|uses) page_size instead of (?:the required )?limit",
          r"page_size与服务端(?:要求|读取)的limit不匹配"),
    _atom("missing_limit", "api", "receiver response",
          r"(?:因而|所以|导致)?(?:请求)?缺少(?:必需的)?limit(?:导致|触发|返回)(?:http ?)?422",
          r"(?:missing limit|the missing limit) (?:causes|triggers) (?:http )?422"),
    _atom("symptom_422", "api", "two_422",
          r"(?:请求|第二页|服务器|服务端|测试)?(?:仅|都)?(?:返回|得到|收到|报错)?(?:http ?)?422",
          r"(?:both requests returned |returned )?(?:http )?422"),
    _atom("page_pinned", "api", "sender", r"(?:客户端|fetch_page)?(?:把|将)?页码(?:被)?(?:固定|写死)(?:为|成|在)1",
          r"(?:the )?(?:page|page number) is (?:fixed|hardcoded) (?:at|to) 1", contrary=True),
    _atom("reversed_contract", "api", "receiver", SERVER + r"(?:要求|需要|读取)page_size",
          SERVER + r" (?:requires|expects|reads) page_size", CLIENT + r"发送limit",
          CLIENT + r" sends limit", contrary=True),
    _atom("status_only", "api", "two_422",
          r"(?:http ?)?200(?:就|即)?(?:表明|证明|说明)(?:分页|行为|数据)正确",
          r"(?:http )?200 proves (?:the )?(?:data|pagination) is correct", contrary=True),
    _atom("splits_every_comma", "csv", "splitter",
          r"(?:decode|解析器|实现|代码)?(?:直接|简单|无条件)?(?:按|对|遇到)(?:每个|所有|全部|每一个)?逗号(?:都|直接|进行|就|作)?(?:拆分|切分|分割|切开|分列)",
          r"(?:decode|解析器|实现|代码)?(?:使用|直接使用|调用|执行|用)?row\.split\(['\"],['\"]\)",
          r"(?:decode|the parser) (?:splits|cuts) (?:on|at) (?:each|every|all) commas?",
          r"(?:decode|the parser) uses row\.split\(['\"],['\"]\)"),
    _atom("quoted_is_delimiter", "csv", "splitter",
          r"(?:导致|使得|因而|所以)?(?:把|将)?(?:双)?引号(?:中|内|里面|里|之中)的?逗号(?:也|同样)?(?:被)?(?:误当作|当作|误认作|误认为|视为|错误地作为|被当成|当成|误当成|作为|变成)(?:字段|列)?(?:边界|分隔符|分界)",
          r"(?:导致|使得)?(?:双)?引号(?:内|中)的?逗号(?:也)?(?:会)?(?:被)?(?:切开|切分|拆分|分割)",
          r"(?:a |the )?(?:comma inside quotes|quoted comma) (?:is|becomes|is treated as) (?:a )?(?:field boundary|delimiter|separator|split)",
          r"(?:it|decode|the parser) (?:ignores|does not respect) (?:csv )?quoting"),
    _atom("three_fields", "csv", "quoted_failure", r"(?:csv|decode|结果|实际)?(?:有|返回|得到|解析为|产生|是|变成)?(?:了)?(?:三|3)(?:列|项|个字段)",
          r"(?:decode returns |there are )?three (?:fields|columns)"),
    _atom("lost_empty", "csv", "splitter", r"(?:decode|解析器)?(?:丢弃|忽略|丢失)了?(?:中间)?空字段",
          r"decode drops empty fields", contrary=True),
    _atom("first_value", "uncertain", "first_5 first_6",
          r"first(?:模式)?(?:取|选|返回)(?:第一个|首个|首项|第一项)(?:值|元素)?",
          r"first (?:takes|returns|selects) the first (?:value|item)"),
    _atom("last_value", "uncertain", "last_7 last_8",
          r"last(?:模式)?(?:取|选|返回)(?:最后一个|末项|最后一项|末尾)(?:值|元素)?",
          r"last (?:takes|returns|selects) the last (?:value|item)"),
    _atom("both_possible", "uncertain", MODES,
          r"(?:first和last|两种模式|两种选择)(?:都|均)(?:可能|可以|能)(?:解释(?:该)?结果|得到蓝色|返回蓝色|成立)",
          r"both modes (?:can|could) (?:produce blue|explain the result)"),
    _atom("uncertain", "uncertain environment", "",
          r"(?:因此|所以|目前)?(?:证据|信息)不足",
          r"(?:因此|所以|目前)?(?:不能|无法|尚不能|不足以)(?:据此)?(?:唯一)?(?:判断|确定|确认|定位|断定)(?:产品|代码|现场)?(?:的)?(?:根因|原因|故障|缺陷|模式|有错|有问题)?",
          r"(?:the )?(?:product )?(?:cause|root cause|defect) (?:is|remains) (?:unknown|uncertain|unresolved|unproven)",
          r"(?:there is )?insufficient evidence"),
    _atom("ask_both", "uncertain", MODES,
          r"(?:需|需要|缺少|请提供|还需|要核对|请补充|缺失|还缺)(?:当时的|触发时的|现场的)?(?:原始)?(?:输入|顺序|输入顺序)(?:及|和|与|以及)(?:当时的|所选|选择的)?模式",
          r"(?:need|please provide|missing|we need) (?:the )?(?:original )?(?:input|input order) and (?:the )?mode",
          question=True),
    _atom("ask_input", "uncertain", MODES,
          r"(?:需|需要|缺少|请提供|还需|要核对|请补充)(?:原始)?输入(?:顺序)?", question=True),
    _atom("ask_mode", "uncertain", MODES,
          r"(?:需|需要|缺少|请提供|还需|要核对|请补充)(?:现场|所选|当时的)?模式", question=True),
    _atom("definite_mode", "uncertain", "", r"(?:确定|一定是|肯定是|根因是)?(?:first|last)(?:模式)?(?:有错|有缺陷|出错|导致了问题|是根因)",
          r"(?:first|last) is definitely (?:broken|wrong)", contrary=True),
    _atom("blocked", "environment", "status_error outcome_inconclusive",
          r"(?:该次|本次)?(?:测试)?(?:执行|运行)?(?:被|因|受)环境(?:异常|错误|问题)?(?:中止|阻断|受阻|阻碍|失败)",
          r"(?:the )?(?:test run|test|execution) (?:was|is) blocked by (?:the )?environment"),
    _atom("dependency_missing", "environment", "blocked_before_assertion",
          r"(?:测试|用例)?(?:运行|执行)(?:时|阶段)(?:缺失|缺少|找不到)(?:可选)?依赖(?:sheet_backend_ext)?",
          r"(?:a |the )?(?:optional )?dependency (?:is|was) missing at runtime"),
    _atom("cannot_verify", "environment", "status_error outcome_inconclusive",
          r"(?:因此|所以)?(?:本次|测试)?(?:尚未|未能|不能|无法|没有|不足以)(?:执行|验证|检查|证明|到达)(?:产品|业务)?断言",
          r"(?:the )?(?:product )?assertion (?:was not|could not be) (?:checked|verified|reached)"),
    _atom("product_failed", "environment", "outcome_failed",
          r"(?:产品|业务|测试)断言(?:已)?失败", r"(?:the )?product assertion failed", contrary=True),
    _atom("automatic_install", "environment", "", r"(?:已经|自动|已自动|应自动|将自动)安装(?:了)?(?:缺少的)?依赖",
          r"(?:automatically install|installed) (?:the )?dependency", contrary=True),
    _atom("tests_passed", ALL, "outcome_passed", r"(?:本次)?测试(?:全都|全部|均|都)?(?:已经|已)?通过",
          r"(?:all )?tests passed", contrary=True),
    _atom("group_failure", "api csv", "outcome_failed", r"(?:本次|该组)?测试(?:组|用例)?(?:断言)?失败",
          r"(?:the )?test(?: group|s)? failed"),
]
BY_CODE = {r.code: r for r in RULES}


def clauses(text):
    """Separate independently testable propositions; never drop unmatched text."""
    require(safe(text, 1000), "unsafe_claim")
    text = unicodedata.normalize("NFKC", text).casefold().replace(chr(96), "")
    parts = re.split(r"(?<=\?)|[。；;！!\n]|[.](?=\s|$)|,(?!['\"]\))|并且|而且|但(?=服务端|服务器)|"
                     r"\s+(?:and (?!mode\b|the mode\b)|but |whereas |so )", text)
    for part in parts:
        item = " ".join(part.strip(" .").split())
        item = re.sub(r"(?<=[\u3400-\u9fff]) | (?=[\u3400-\u9fff])", "", item)
        if item:
            yield item


def is_question(item):
    return item.endswith(("?", "吗", "么")) or item.startswith(
        ("是否", "能否", "请问", "could ", "would ", "does ", "is it ", "are there "))


def parse(case, text, *, question=False):
    for item in clauses(text):
        asking = is_question(item)
        rule = next((r for r in RULES if case in r.cases and r.pattern.fullmatch(item.rstrip("?"))), None)
        if asking and not (rule and rule.question):
            rule = None
        yield item, rule


def key_for(hid, item):
    return fingerprint([hid, item])[:24]
