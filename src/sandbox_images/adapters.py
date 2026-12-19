"""Static eligibility and import/signature verification. Discovery never invokes a target."""
import inspect
import unittest
from pathlib import Path

from .rules import CASES, PARAMETERS, TEMPLATE_CLASSES, PaginationSpec, eligibility
from .scope import ROOT, Unreproducible, configure, digest, load


def parameter_map(template, params):
    mapping = {}
    for key, aliases in PARAMETERS[template].items():
        matches = aliases.intersection(params)
        if len(matches) != 1:
            return None
        mapping[key], = matches
    return mapping


def arguments(signature, mapping, values):
    kwargs = {name: values[key] for key, name in mapping.items()}
    args = []
    for parameter in signature.parameters.values():
        if parameter.kind == parameter.POSITIONAL_ONLY and parameter.name in kwargs:
            args.append(kwargs.pop(parameter.name))
    bound = signature.bind(*args, **kwargs)
    if set(bound.arguments) != set(mapping.values()):
        raise TypeError("ambiguous positional argument")
    return args, kwargs


def entry(module, name, path, line):
    target = vars(module).get(name)
    if (type(line) is not int or not 0 < line < 2 ** 31
            or not inspect.isfunction(target) or target.__code__.co_firstlineno != line
            or target.__module__ != module.__name__
            or target.__name__ != name or inspect.iscoroutinefunction(target)
            or inspect.isgeneratorfunction(target) or inspect.isasyncgenfunction(target)
            or Path(target.__code__.co_filename).resolve() != ROOT / path):
        raise Unreproducible
    return target


def template_class(template):
    # Resolve and check the registered image class before enabling checkout
    # imports in either worker. CSV jobs need not import the HTTP client.
    if template == "csv":
        from .templates.csv_row import Csv as cls
        filename = "csv_row.py"
    elif template == "pagination":
        from .templates.pagination import Pagination as cls
        filename = "pagination.py"
    else:
        raise Unreproducible
    expected = Path("/opt/issue-agent/_issue_agent_runtime/templates") / filename
    if (f"{cls.__module__}.{cls.__qualname__}" != TEMPLATE_CLASSES[template]
            or Path(inspect.getfile(cls)).resolve(strict=True) != expected):
        raise Unreproducible
    return cls


def verify(job, emit, problem):
    pending = []
    for function in job["functions"]:
        key = dict(path=job["path"], function=function["name"], line=function["line"])
        template, selected, reason = eligibility(job, function)
        if not template:
            emit(**key, status="NOT_APPLICABLE", stage="business")
        elif not selected:
            emit(**key, status="INSUFFICIENT_EVIDENCE", stage="expectations", template=template,
                 omitted=dict.fromkeys(CASES[template], reason or "INSUFFICIENT_EVIDENCE"))
        elif function["async_def"]:
            emit(**key, status="ENTRY_MISMATCH", stage="entry")
        else:
            pending.append((key, function, template, selected))
    if not pending:
        return
    try:
        for template in {item[2] for item in pending}:
            template_class(template)
        configure(job["import_root"])
        if digest(job["path"]) != job["sha256"] or any(
                digest(path) != value for path, value in job.get("catalog_v2", {}).items()):
            raise Unreproducible
        module = load(job["name"], job["path"])
    except BaseException as exc:
        for key, *_ in pending:
            emit(**key, **problem(exc, "import"))
        return
    for key, function, template, selected in pending:
        try:
            target = entry(module, key["function"], job["path"], key["line"])
        except BaseException:
            emit(**key, status="ENTRY_MISMATCH", stage="entry")
            continue
        mapping = parameter_map(template, function["params"])
        try:
            if not mapping:
                raise TypeError
            signature = inspect.signature(target, follow_wrapped=False)
            arguments(signature, mapping, dict.fromkeys(mapping))
        except (TypeError, ValueError):
            emit(**key, status="ARGUMENT_MISMATCH", stage="parameters")
            continue
        emit(**key, status="ready", stage="complete", template=template, mapping=mapping,
             cases=selected, count=len(selected), sha256=job["sha256"],
             omitted={c: "INSUFFICIENT_EVIDENCE" for c in CASES[template] if c not in selected})


def template_suite(plan):
    binding = plan["binding"]
    template = binding["template_id"]
    selected = plan["selected_case_ids"]
    if not selected or selected != [case for case in CASES[template] if case in selected]:
        raise Unreproducible
    cls = template_class(template)
    protocol = binding["pagination"]
    if template == "pagination":
        protocol = PaginationSpec(**protocol)
        if not protocol.valid():
            raise Unreproducible
    elif protocol is not None:
        raise Unreproducible
    configure(plan["import_root"])
    module = load(binding["target_module"], plan["relative_path"])
    target = entry(module, binding["target_function"], plan["relative_path"], binding.get("definition_line"))
    signature = inspect.signature(target, follow_wrapped=False)
    mapping = dict(binding["parameter_map"])
    if not mapping or parameter_map(template, signature.parameters) != mapping:
        raise Unreproducible
    arguments(signature, mapping, dict.fromkeys(mapping))

    def invoke(**values):
        args, kwargs = arguments(signature, mapping, values)
        return target(*args, **kwargs)

    suite = unittest.TestSuite()
    for case in selected:
        instance = cls(case)
        if protocol is not None:
            instance.protocol = protocol
        instance.invoke = invoke
        suite.addTest(instance)
    return suite
