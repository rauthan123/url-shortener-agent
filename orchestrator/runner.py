import argparse
import ast
import hashlib
import json
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

from approvals.store import ApprovalStore
from orchestrator.codegen import generate_implementation_patch
from orchestrator.graph import GovernedOrchestrator, Stage
from orchestrator.patching import (
    create_patch_workspace,
    load_patch_spec,
    restore_patch_workspace,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = PROJECT_ROOT / "artifacts"

FEATURE_RULES = (
    ("url_shortening", re.compile(r"\b(url|shortener|shorten|link|alias)\b")),
    ("click_analytics", re.compile(r"\b(click|stats|analytics|tracking)\b")),
    ("idempotency", re.compile(r"\bidempotenc\w*\b")),
    ("link_expiration", re.compile(r"\b(expir\w*|ttl|time.to.live)\b")),
    ("documentation", re.compile(r"\b(documentation|docs|readme|architecture)\b")),
)

FEATURE_IMPACT = {
    "url_shortening": {
        "symbols": {"create_url", "redirect_url", "_make_code"},
        "files": ["service/main.py", "tests/test_shortener.py"],
        "tests": ["tests/test_shortener.py"],
    },
    "click_analytics": {
        "symbols": {"redirect_url", "stats", "clicks"},
        "files": ["service/main.py", "tests/test_shortener.py"],
        "tests": ["tests/test_shortener.py"],
    },
    "idempotency": {
        "symbols": {"create_url", "_payload_hash", "idempotency_key", "idempotency"},
        "files": ["service/main.py", "tests/test_shortener.py"],
        "tests": ["tests/test_shortener.py"],
    },
    "link_expiration": {
        "symbols": {"expires_at", "expiration", "expire", "redirect_url", "stats"},
        "files": ["service/main.py", "tests/test_shortener.py"],
        "tests": ["tests/test_shortener.py"],
    },
    "release_governance": {
        "symbols": {"requires_approval", "approval_fn", "approval_decision", "approvalstore"},
        "files": [
            "orchestrator/graph.py",
            "orchestrator/gates.py",
            "orchestrator/runner.py",
            "approvals/store.py",
            "tests/test_orchestrator.py",
        ],
        "tests": ["tests/test_orchestrator.py"],
    },
}


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)


def _acceptance_criteria(ctx: dict, requirement: str) -> tuple[list[str], bool]:
    criteria = ctx.get("acceptance_criteria")
    if isinstance(criteria, list) and all(isinstance(item, str) for item in criteria):
        cleaned = [item.strip() for item in criteria if item.strip()]
        if cleaned:
            return cleaned, False

    match = re.search(
        r"acceptance criteria\s*:\s*(.+)",
        requirement,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if match:
        parsed = [
            item.strip(" -\t\r\n")
            for item in re.split(r"[\n;]+", match.group(1))
            if item.strip(" -\t\r\n")
        ]
        if parsed:
            return parsed, False

    return [], False


def _acceptance_criteria_test_mapping_errors(
    criteria: list[str], test_mapping: dict
) -> list[str]:
    criterion_ids = {f"AC-{index}" for index in range(1, len(criteria) + 1)}
    if not isinstance(test_mapping, dict):
        return ["Acceptance-criteria test mappings must be an object."]

    errors = []
    missing_ids = sorted(criterion_ids - set(test_mapping))
    extra_ids = sorted(set(test_mapping) - criterion_ids)
    if missing_ids:
        errors.append(f"Missing test mappings for: {', '.join(missing_ids)}.")
    if extra_ids:
        errors.append(f"Unknown acceptance-criteria IDs: {', '.join(extra_ids)}.")

    selector_pattern = re.compile(
        r"tests/(?:[A-Za-z0-9_.-]+/)*test_[A-Za-z0-9_]+\.py::"
        r"(?:[A-Za-z_][A-Za-z0-9_]*::)*test_[A-Za-z0-9_]+"
        r"(?:\[[A-Za-z0-9_,.-]+\])?"
    )
    for criterion_id in sorted(criterion_ids.intersection(test_mapping)):
        selectors = test_mapping[criterion_id]
        if not isinstance(selectors, list) or not selectors:
            errors.append(f"{criterion_id} must map to at least one pytest node ID.")
            continue
        for selector in selectors:
            if not isinstance(selector, str):
                errors.append(
                    f"{criterion_id} has an invalid pytest node ID: {selector!r}."
                )
                continue
            test_path = Path(selector.partition("::")[0])
            if (
                not selector_pattern.fullmatch(selector)
                or test_path.is_absolute()
                or ".." in test_path.parts
                or not test_path.parts
                or test_path.parts[0] != "tests"
            ):
                errors.append(
                    f"{criterion_id} has an invalid pytest node ID: {selector!r}."
                )
    return errors


def _parse_acceptance_test_args(arguments: list[str]) -> dict[str, list[str]]:
    test_mapping: dict[str, list[str]] = {}
    for argument in arguments:
        criterion_id, separator, selector = argument.partition("=")
        if (
            not separator
            or not re.fullmatch(r"AC-[1-9][0-9]*", criterion_id)
            or not selector
        ):
            raise ValueError(
                "Acceptance tests must use AC-ID=tests/path.py::test_name."
            )
        test_mapping.setdefault(criterion_id, []).append(selector)
    return test_mapping


def _acceptance_criteria_test_results(
    junit_path: Path, criteria: list[str], test_mapping: dict
) -> list[dict]:
    errors = _acceptance_criteria_test_mapping_errors(criteria, test_mapping)
    if errors:
        raise ValueError(" ".join(errors))

    try:
        test_cases = ET.parse(junit_path).findall(".//testcase")
    except ET.ParseError as exc:
        raise RuntimeError("Could not read pytest acceptance-test results.") from exc
    if not test_cases:
        raise RuntimeError("The full pytest suite collected no test cases.")

    def selector_cases(selector: str) -> list[ET.Element]:
        parts = selector.split("::")
        module = ".".join(Path(parts[0]).with_suffix("").parts)
        expected_class = ".".join([module, *parts[1:-1]])
        expected_name = parts[-1]
        return [
            case
            for case in test_cases
            if case.attrib.get("classname") == expected_class
            and (
                case.attrib.get("name") == expected_name
                or case.attrib.get("name", "").startswith(expected_name + "[")
            )
        ]

    results = []
    for index, _criterion in enumerate(criteria, start=1):
        criterion_id = f"AC-{index}"
        criterion_selectors = test_mapping[criterion_id]
        cases_by_selector = {
            selector: selector_cases(selector) for selector in criterion_selectors
        }
        missing = [
            selector for selector, cases in cases_by_selector.items() if not cases
        ]
        if missing:
            raise RuntimeError(
                f"Acceptance tests were not present in pytest results for "
                f"{criterion_id}: {missing}"
            )
        non_passing = [
            case.attrib.get("name", "unknown test")
            for cases in cases_by_selector.values()
            for case in cases
            if any(
                result.tag in {"failure", "error", "skipped"}
                for result in case
            )
        ]
        if non_passing:
            raise RuntimeError(
                f"Acceptance tests for {criterion_id} did not all pass: "
                f"{non_passing}"
            )
        results.append(
            {
                "id": criterion_id,
                "status": "passed",
                "test_selectors": criterion_selectors,
                "passed_test_count": sum(
                    len(cases) for cases in cases_by_selector.values()
                ),
            }
        )
    return results


def _task_outline(requirement: str) -> list[str]:
    return _requirement_features(requirement) or ["requested_change"]


def _run_command(*arguments: str, cwd: Path = PROJECT_ROOT) -> dict:
    completed = subprocess.run(
        [sys.executable, *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    result = {
        "command": [sys.executable, *arguments],
        "exit_code": completed.returncode,
        "stdout": completed.stdout[-8000:],
        "stderr": completed.stderr[-8000:],
    }
    if completed.returncode != 0:
        raise RuntimeError(
            f"{' '.join(result['command'])} failed with exit code "
            f"{completed.returncode}\n{completed.stdout}\n{completed.stderr}"
        )
    return result


def _requirement_features(requirement: str) -> list[str]:
    lowered = requirement.lower()
    features = [
        name for name, pattern in FEATURE_RULES if pattern.search(lowered)
    ]
    if re.search(r"\b(release gate|approval|human approval)\b", lowered):
        features.append("release_governance")
    return features


def _requirement_id(requirement: str) -> str:
    return "REQ-" + hashlib.sha256(requirement.encode("utf-8")).hexdigest()[:8]


ANALYSIS_STOP_WORDS = {
    "a",
    "add",
    "an",
    "and",
    "api",
    "as",
    "at",
    "by",
    "existing",
    "expose",
    "for",
    "from",
    "in",
    "into",
    "it",
    "link",
    "of",
    "on",
    "or",
    "the",
    "to",
    "with",
}


def _concept_tokens(value: str) -> set[str]:
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    tokens = re.findall(r"[a-z0-9]+", separated.lower())
    normalized = set()
    for token in tokens:
        if token in ANALYSIS_STOP_WORDS or len(token) < 3:
            continue
        if token in {"apis", "keys"}:
            token = token[:-1]
        elif token.endswith("ies") and len(token) > 4:
            token = token[:-3] + "y"
        elif token.endswith("s") and len(token) > 4 and not token.endswith("ss"):
            token = token[:-1]
        normalized.add(token)
    return normalized


def _function_scope(node: ast.FunctionDef | ast.AsyncFunctionDef):
    pending = list(node.body)
    while pending:
        child = pending.pop()
        if isinstance(
            child,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
        ):
            continue
        yield child
        pending.extend(ast.iter_child_nodes(child))


def _sql_table_access(statements: list[str]) -> dict[str, set[str]]:
    table_access: dict[str, set[str]] = {}
    patterns = (
        ("schema", r"\b(?:create|alter)\s+table(?:\s+if\s+not\s+exists)?\s+([a-z_][a-z0-9_]*)"),
        ("read", r"\b(?:from|join)\s+([a-z_][a-z0-9_]*)"),
        ("write", r"\binsert\s+into\s+([a-z_][a-z0-9_]*)"),
        ("write", r"\bupdate\s+([a-z_][a-z0-9_]*)"),
        ("write", r"\bdelete\s+from\s+([a-z_][a-z0-9_]*)"),
    )
    for statement in statements:
        for operation, pattern in patterns:
            for table in re.findall(pattern, statement, re.IGNORECASE):
                table_access.setdefault(table.lower(), set()).add(operation)
    return table_access


def _module_facts(root: Path) -> dict[str, dict]:
    facts: dict[str, dict] = {}
    ignored = {".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "artifacts"}
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if any(part in ignored for part in relative.parts):
            continue
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, UnicodeError, SyntaxError):
            continue

        module = ".".join(relative.with_suffix("").parts)
        imports: set[str] = set()
        import_bindings = []
        identifiers: set[str] = set()
        function_facts: dict[str, dict] = {}
        class_members: dict[str, list[str]] = {}
        routes: list[dict] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.add(alias.name)
                    import_bindings.append(
                        {
                            "module": alias.name,
                            "symbol": None,
                            "bound_name": alias.asname or alias.name.split(".")[0],
                        }
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
                import_bindings.extend(
                    {
                        "module": node.module,
                        "symbol": alias.name,
                        "bound_name": alias.asname or alias.name,
                    }
                    for alias in node.names
                    if alias.name != "*"
                )
            elif isinstance(node, ast.ClassDef):
                class_members[node.name] = [
                    child.name
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = list(_function_scope(node))
                function_identifiers = {
                    child.id.lower()
                    for child in scope
                    if isinstance(child, ast.Name)
                }
                function_identifiers.update(
                    child.attr.lower()
                    for child in scope
                    if isinstance(child, ast.Attribute)
                )
                function_calls = {
                    child.func.id.lower()
                    if isinstance(child.func, ast.Name)
                    else child.func.attr.lower()
                    for child in scope
                    if isinstance(child, ast.Call)
                    and isinstance(child.func, (ast.Name, ast.Attribute))
                }
                statements = [
                    child.args[0].value
                    for child in scope
                    if isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "execute"
                    and child.args
                    and isinstance(child.args[0], ast.Constant)
                    and isinstance(child.args[0].value, str)
                    and re.match(
                        r"\s*(select|insert|update|delete|create|alter)",
                        child.args[0].value,
                        re.IGNORECASE,
                    )
                ]
                function_facts[node.name] = {
                    "identifiers": sorted(function_identifiers),
                    "calls": sorted(function_calls),
                    "sql_statements": statements,
                    "table_access": _sql_table_access(statements),
                }
                for decorator in node.decorator_list:
                    if not isinstance(decorator, ast.Call):
                        continue
                    function = decorator.func
                    if not (
                        isinstance(function, ast.Attribute)
                        and isinstance(function.value, ast.Name)
                        and function.value.id == "app"
                        and function.attr
                        in {
                            "get",
                            "post",
                            "put",
                            "patch",
                            "delete",
                            "options",
                            "head",
                        }
                    ):
                        continue
                    try:
                        route_path = ast.literal_eval(decorator.args[0])
                    except (IndexError, ValueError):
                        continue
                    if isinstance(route_path, str):
                        routes.append(
                            {
                                "module": relative.as_posix(),
                                "method": function.attr.upper(),
                                "path": route_path,
                                "handler": node.name,
                            }
                        )

        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                identifiers.add(node.id.lower())
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr.lower())
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                identifiers.add(node.name.lower())

        facts[module] = {
            "path": relative.as_posix(),
            "source": source,
            "imports": sorted(imports),
            "import_bindings": import_bindings,
            "identifiers": identifiers,
            "functions": function_facts,
            "class_members": class_members,
            "routes": routes,
        }
    return facts


def _brownfield_impact(root: Path, requirement: str) -> dict:
    facts = _module_facts(root)
    features = _requirement_features(requirement)
    requirement_terms = _concept_tokens(requirement)
    expanded_terms = set()
    if re.search(r"\brelease\s+gate\b", requirement, re.IGNORECASE):
        expanded_terms.update({"approval", "approved", "approver"})
    analysis_terms = requirement_terms | expanded_terms
    selected: set[str] = set()
    selected_functions: set[tuple[str, str]] = set()
    module_reasons: dict[str, list[dict]] = {}
    function_matches: dict[tuple[str, str], dict[str, list[str]]] = {}
    matched_terms: set[str] = set()

    def add_reason(module: str, reason: dict) -> None:
        reasons = module_reasons.setdefault(module, [])
        if reason not in reasons:
            reasons.append(reason)

    for module, fact in facts.items():
        matched_module_symbols = sorted(
            symbol
            for symbol in fact["identifiers"]
            if _concept_tokens(symbol).intersection(analysis_terms)
        )
        if matched_module_symbols:
            selected.add(module)
            matched_terms.update(
                term
                for symbol in matched_module_symbols
                for term in _concept_tokens(symbol).intersection(analysis_terms)
            )
            add_reason(
                module,
                {
                    "type": "module_symbol_match",
                    "symbols": matched_module_symbols,
                },
            )
        for function_name, function in fact["functions"].items():
            matched_symbols = sorted(
                symbol
                for symbol in {function_name.lower(), *function["identifiers"]}
                if _concept_tokens(symbol).intersection(analysis_terms)
            )
            sql_terms = {
                token
                for statement in function["sql_statements"]
                for token in _concept_tokens(statement)
            }
            matched_sql_terms = sorted(sql_terms.intersection(analysis_terms))
            if not matched_symbols and not matched_sql_terms:
                continue
            function_key = (module, function_name)
            function_matches[function_key] = {
                "symbols": matched_symbols,
                "sql_terms": matched_sql_terms,
            }
            selected_functions.add(function_key)
            selected.add(module)
            matched_terms.update(
                term
                for symbol in matched_symbols
                for term in _concept_tokens(symbol).intersection(analysis_terms)
            )
            matched_terms.update(matched_sql_terms)
            add_reason(
                module,
                {
                    "type": "requirement_term_match",
                    "function": function_name,
                    "symbols": matched_symbols,
                    "sql_terms": matched_sql_terms,
                },
            )

    local_call_edges = []
    for module, fact in facts.items():
        for function_name, function in fact["functions"].items():
            referenced = set(function["calls"]).union(function["identifiers"])
            for called_function in fact["functions"]:
                if (
                    called_function != function_name
                    and called_function.lower() in referenced
                ):
                    local_call_edges.append(
                        {
                            "caller": (module, function_name),
                            "callee": (module, called_function),
                        }
                    )

    changed = True
    while changed:
        changed = False
        for edge in local_call_edges:
            caller = edge["caller"]
            callee = edge["callee"]
            if caller in selected_functions and callee not in selected_functions:
                selected_functions.add(callee)
                changed = True
                add_reason(
                    callee[0],
                    {
                        "type": "local_call_dependency",
                        "caller": caller[1],
                        "callee": callee[1],
                    },
                )

    dependency_edges = []
    for module, fact in facts.items():
        for binding in fact["import_bindings"]:
            imported_module = binding["module"]
            symbol = binding["symbol"]
            submodule = (
                f"{imported_module}.{symbol}"
                if symbol and f"{imported_module}.{symbol}" in facts
                else None
            )
            resolved = submodule or (
                imported_module if imported_module in facts else None
            )
            bound_name = binding["bound_name"].lower()
            used_by_functions = sorted(
                function_name
                for function_name, function in fact["functions"].items()
                if bound_name in function["identifiers"]
            )
            module_scope_use = (
                bound_name in fact["identifiers"] and not used_by_functions
            )
            if not resolved or not (used_by_functions or module_scope_use):
                continue
            edge = {
                "importer": module,
                "dependency": resolved,
                "imported_symbol": symbol,
                "bound_name": binding["bound_name"],
                "used_by_functions": used_by_functions,
                "module_scope_use": module_scope_use,
            }
            dependency_edges.append(edge)
            if module.startswith("tests.") and resolved in selected:
                selected.add(module)
                add_reason(
                    module,
                    {
                        "type": "imports_impacted_module",
                        "module": facts[resolved]["path"],
                        "symbol": symbol,
                    },
                )

    all_routes = []
    for fact in facts.values():
        for route in fact["routes"]:
            function = fact["functions"].get(route["handler"], {})
            module = ".".join(Path(route["module"]).with_suffix("").parts)
            function_key = (module, route["handler"])
            all_routes.append(
                {
                    **route,
                    "module_key": module,
                    "selected": function_key in selected_functions,
                    "evidence": sorted(
                        set(function.get("calls", []))
                        | set(function_matches.get(function_key, {}).get("symbols", []))
                    ),
                    "sql_statements": function.get("sql_statements", []),
                    "table_access": {
                        table: sorted(operations)
                        for table, operations in function.get(
                            "table_access", {}
                        ).items()
                    },
                }
            )

    directly_impacted_tables = {
        table
        for route in all_routes
        if route["selected"]
        for table in route["table_access"]
    }
    impacted_routes = []
    for route in all_routes:
        shared_tables = sorted(
            set(route["table_access"]).intersection(directly_impacted_tables)
        )
        if not route["selected"] and not shared_tables:
            continue
        route = dict(route)
        route["relationship"] = (
            "requirement_or_local_call_match"
            if route["selected"]
            else "shared_persistence_table"
        )
        route["shared_tables"] = shared_tables
        route["database_tables"] = [
            {
                "table": table,
                "operations": sorted(route["table_access"][table]),
            }
            for table in sorted(route["table_access"])
        ]
        impacted_routes.append(route)
        selected.add(route["module_key"])
        if shared_tables:
            add_reason(
                route["module_key"],
                {
                    "type": "shared_persistence_flow",
                    "endpoint": route["path"],
                    "tables": shared_tables,
                },
            )

    data_flows = []
    for route in impacted_routes:
        data_flows.append(
            {
                "endpoint": route["path"],
                "handler": route["handler"],
                "module": route["module"],
                "evidence": route["evidence"],
                "relationship": route["relationship"],
                "shared_tables": route["shared_tables"],
                "database_tables": route["database_tables"],
                "sql_statements": route["sql_statements"],
            }
        )

    module_evidence = [
        {
            "module": facts[module]["path"],
            "reason": module_reasons.get(module, []),
        }
        for module in sorted(selected)
    ]
    return {
        "requirement": requirement,
        "features": features,
        "analysis": {
            "method": (
                "Requirement-term AST identifier and literal-SQL matching, "
                "same-module calls, local imports, route handlers, and shared "
                "SQLite tables"
            ),
            "requirement_terms": sorted(requirement_terms),
            "expanded_terms": sorted(expanded_terms),
            "matched_terms": sorted(matched_terms),
            "unmatched_terms": sorted(requirement_terms - matched_terms),
            "limitations": [
                "Lexical identifier matching with explicit release-gate expansion may miss synonyms or indirect behavior.",
                "Static Python AST only; dynamic dispatch and reflection are not resolved.",
                "Only literal SQL statements are parsed; dynamically assembled SQL may be missed.",
                "Shared-table relationships indicate a data-flow connection, not proof every endpoint must change.",
                "External services and non-Python dependencies are outside this analysis.",
            ],
        },
        "impacted_modules": [facts[module]["path"] for module in sorted(selected)],
        "module_evidence": module_evidence,
        "dependency_edges": [
            edge
            for edge in dependency_edges
            if edge["importer"] in selected or edge["dependency"] in selected
        ],
        "call_edges": [
            {
                "caller_module": facts[edge["caller"][0]]["path"],
                "caller_function": edge["caller"][1],
                "callee_module": facts[edge["callee"][0]]["path"],
                "callee_function": edge["callee"][1],
            }
            for edge in local_call_edges
            if edge["caller"][0] in selected or edge["callee"][0] in selected
        ],
        "impacted_apis": impacted_routes,
        "data_flows": data_flows,
    }


def _api_routes(root: Path) -> list[dict]:
    routes = []
    for path in sorted(root.rglob("*.py")):
        if any(part in {".venv", "__pycache__", ".pytest_cache"} for part in path.parts):
            continue
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, UnicodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                function = decorator.func
                if not (
                    isinstance(function, ast.Attribute)
                    and isinstance(function.value, ast.Name)
                    and function.value.id == "app"
                    and function.attr
                    in {"get", "post", "put", "patch", "delete", "options", "head"}
                ):
                    continue
                try:
                    route_path = ast.literal_eval(decorator.args[0])
                except (IndexError, ValueError):
                    continue
                if isinstance(route_path, str):
                    routes.append(
                        {
                            "module": str(path.relative_to(root)),
                            "method": function.attr.upper(),
                            "path": route_path,
                            "handler": node.name,
                        }
                    )
    return routes


def _implemented_feature_evidence(
    requirement: str, project_root: Path = PROJECT_ROOT
) -> tuple[bool, list[dict]]:
    features = _requirement_features(requirement)
    source_path = project_root / "service" / "main.py"
    source = source_path.read_text(encoding="utf-8")
    routes = {
        (route["method"], route["path"], route["handler"])
        for route in _api_routes(project_root)
        if Path(route["module"]).as_posix() == "service/main.py"
    }
    evidence = []

    for feature in features:
        supported = False
        details = []
        if feature == "url_shortening":
            required_routes = {
                ("POST", "/urls", "create_url"),
                ("GET", "/r/{code}", "redirect_url"),
            }
            supported = required_routes.issubset(routes) and (
                "status_code=307" in source.replace(" ", "")
            )
            details = sorted(f"{method} {path}" for method, path, _ in required_routes)
            details.append("307 redirect response")
        elif feature == "click_analytics":
            supported = (
                ("GET", "/urls/{code}/stats", "stats") in routes
                and "UPDATE urls SET clicks = clicks + 1" in source
            )
            details = ["redirect click-count update", "GET /urls/{code}/stats"]
        elif feature == "idempotency":
            supported = all(
                marker in source
                for marker in (
                    "CREATE TABLE IF NOT EXISTS idempotency",
                    "idempotency_key",
                    "_payload_hash",
                )
            )
            details = [
                "idempotency SQLite table",
                "request idempotency key",
                "canonical payload hash",
            ]
        elif feature == "link_expiration":
            compact_source = source.replace(" ", "")
            supported = (
                "expires_at" in source
                and "status_code=410" in compact_source
                and "expires_at:str|None" in compact_source
                and 'expires_at=rec["expires_at"]' in compact_source
                and ("GET", "/urls/{code}/stats", "stats") in routes
            )
            details = [
                "timezone-aware expiration field",
                "HTTP 410 for expired redirects",
                "expiration value included in URL stats",
            ]
        elif feature == "documentation":
            supported = all(
                (PROJECT_ROOT / name).is_file()
                for name in ("README.md", "docs/architecture.md")
            )
            details = ["README.md", "docs/architecture.md"]
        elif feature == "release_governance":
            graph_source = (PROJECT_ROOT / "orchestrator" / "graph.py").read_text(
                encoding="utf-8"
            )
            supported = "requires_approval" in graph_source and (
                "self.approval_fn = approval_fn or (lambda name, ctx: False)"
                in graph_source
            )
            details = ["stage approval gate", "deny-by-default approval callback"]

        evidence.append(
            {
                "feature": feature,
                "supported": supported,
                "evidence": details,
            }
        )

    return bool(evidence) and all(item["supported"] for item in evidence), evidence


def _validate_patch_coverage(patch_spec: dict, missing_features: list[str]) -> None:
    changes = patch_spec.get("changes", [])
    changed_paths = {
        Path(str(change.get("path", ""))).as_posix()
        for change in changes
        if isinstance(change, dict)
    }
    declared = patch_spec.get("implements", [])
    if not isinstance(declared, list) or not all(
        isinstance(feature, str) for feature in declared
    ):
        raise ValueError("Patch 'implements' must be a list of feature names")

    undeclared = sorted(set(missing_features) - set(declared))
    if undeclared:
        raise ValueError(
            "Patch must declare all unsupported requested features: "
            + ", ".join(undeclared)
        )

    for feature in missing_features:
        mapping = FEATURE_IMPACT.get(feature)
        if not mapping:
            raise ValueError(
                f"No bounded source/test targets are configured for '{feature}'"
            )
        targets = set(mapping["files"])
        tests = set(mapping["tests"])
        if not changed_paths.intersection(targets):
            raise ValueError(
                f"Patch for '{feature}' must change a mapped source file"
            )
        if not changed_paths.intersection(tests):
            raise ValueError(
                f"Patch for '{feature}' must include a mapped test file"
            )


def build_default_pipeline(
    mode: str,
    approval_store: ApprovalStore | None = None,
    auto_approve: bool = False,
    interactive: bool = False,
    stop_after_stage: str | None = None,
    checkpoint_path: Path | None = None,
) -> GovernedOrchestrator:
    store = approval_store or ApprovalStore(ARTIFACTS / "audit" / "approvals.jsonl")
    requirements_artifact = ARTIFACTS / f"{mode}-requirements.json"
    plan_artifact = ARTIFACTS / f"{mode}-task-plan.json"
    design_artifact = ARTIFACTS / f"{mode}-design.json"
    implementation_artifact = ARTIFACTS / "generated" / f"{mode}-implementation.json"
    implementation_backup = implementation_artifact.with_suffix(".json.bak")
    snapshot_state: dict[str, bool | None] = {"existed": None}

    def requirements(ctx: dict) -> dict:
        requirement = str(ctx.get("requirement", "")).strip()
        criteria, inferred = _acceptance_criteria(ctx, requirement)
        test_mapping = ctx.get("acceptance_criteria_tests", {})
        vague = bool(
            re.search(
                r"\b(better|improve|good|fix it|make it work)\b",
                requirement,
                re.IGNORECASE,
            )
        ) or len(requirement) < 12
        if ctx.get("ambiguous") or vague:
            if interactive:
                answer = input(
                    f"Clarify requirement '{requirement}'. Enter a specific requirement: "
                ).strip()
                if answer:
                    requirement = answer
                    vague = False
                    criteria_text = input(
                        "Enter explicit acceptance criteria separated by semicolons: "
                    ).strip()
                    criteria = [
                        item.strip()
                        for item in criteria_text.split(";")
                        if item.strip()
                    ]
                    test_mapping = {}
                    for index in range(1, len(criteria) + 1):
                        raw_selectors = input(
                            f"Enter pytest node IDs for AC-{index}, separated by commas: "
                        ).strip()
                        test_mapping[f"AC-{index}"] = [
                            selector.strip()
                            for selector in raw_selectors.split(",")
                            if selector.strip()
                        ]
                else:
                    vague = True
            if vague or ctx.get("ambiguous") and not interactive:
                mapping_errors = (
                    _acceptance_criteria_test_mapping_errors(criteria, test_mapping)
                    if criteria
                    else []
                )
                normalized = {
                    "scenario": mode,
                    "requirement_id": _requirement_id(requirement),
                    "original_requirement": ctx.get("requirement", ""),
                    "normalized_requirement": requirement,
                    "acceptance_criteria": criteria,
                    "acceptance_criteria_ids": [
                        f"AC-{index}" for index in range(1, len(criteria) + 1)
                    ],
                    "acceptance_criteria_tests": test_mapping,
                    "acceptance_criteria_inferred": inferred,
                    "missing_acceptance_criteria": not criteria,
                    "missing_acceptance_criteria_tests": bool(mapping_errors),
                    "ambiguities": [
                        "Requirement is too vague to implement safely",
                        *mapping_errors,
                    ],
                    "status": "awaiting_clarification",
                }
                _write_json(requirements_artifact, normalized)
                return {
                    "requirement_artifact": str(requirements_artifact),
                    "normalized_requirement": requirement,
                    "acceptance_criteria": criteria,
                    "acceptance_criteria_tests": test_mapping,
                    "acceptance_criteria_inferred": inferred,
                    "clarification_required": True,
                    "awaiting_clarification": True,
                    "rationale": "The requirement lacks enough detail to plan safe work.",
                }

        mapping_errors = _acceptance_criteria_test_mapping_errors(
            criteria, test_mapping
        )
        requirement_errors = []
        if not criteria:
            requirement_errors.append(
                "Explicit acceptance criteria are required before planning."
            )
        requirement_errors.extend(mapping_errors)
        if requirement_errors:
            normalized = {
                "scenario": mode,
                "requirement_id": _requirement_id(requirement),
                "original_requirement": ctx.get("requirement", ""),
                "normalized_requirement": requirement,
                "acceptance_criteria": criteria,
                "acceptance_criteria_ids": [
                    f"AC-{index}" for index in range(1, len(criteria) + 1)
                ],
                "acceptance_criteria_tests": test_mapping,
                "acceptance_criteria_inferred": False,
                "missing_acceptance_criteria": not criteria,
                "missing_acceptance_criteria_tests": bool(mapping_errors),
                "ambiguities": requirement_errors,
                "status": "awaiting_clarification",
            }
            _write_json(requirements_artifact, normalized)
            return {
                "requirement_artifact": str(requirements_artifact),
                "normalized_requirement": requirement,
                "acceptance_criteria": criteria,
                "acceptance_criteria_tests": test_mapping,
                "acceptance_criteria_inferred": False,
                "missing_acceptance_criteria": not criteria,
                "missing_acceptance_criteria_tests": bool(mapping_errors),
                "clarification_required": True,
                "awaiting_clarification": True,
                "rationale": "Explicit acceptance criteria and passing pytest node IDs are required before planning.",
            }

        normalized = {
            "scenario": mode,
            "requirement_id": _requirement_id(requirement),
            "original_requirement": ctx.get("requirement", ""),
            "normalized_requirement": requirement,
            "acceptance_criteria": criteria,
            "acceptance_criteria_ids": [
                f"AC-{index}" for index in range(1, len(criteria) + 1)
            ],
            "acceptance_criteria_tests": test_mapping,
            "acceptance_criteria_inferred": inferred,
            "missing_acceptance_criteria": False,
            "missing_acceptance_criteria_tests": False,
            "ambiguities": [],
            "status": "ready",
        }
        feature_tasks = _task_outline(requirement)
        _write_json(requirements_artifact, normalized)
        return {
            "requirement": requirement,
            "normalized_requirement": requirement,
            "acceptance_criteria": criteria,
            "acceptance_criteria_tests": test_mapping,
            "acceptance_criteria_inferred": inferred,
            "acceptance_criteria_ids": [
                f"AC-{index}" for index in range(1, len(criteria) + 1)
            ],
            "requirement_artifact": str(requirements_artifact),
            "task_outline": feature_tasks,
            "clarification_required": False,
            "awaiting_clarification": False,
            "needs_replan": True,
            "rationale": "Normalized requirement and acceptance criteria are recorded.",
        }

    def decompose(ctx: dict) -> dict:
        outline = ctx.get("task_outline", ["requested_change"])
        requirement_id = _requirement_id(ctx["normalized_requirement"])
        criteria = ctx.get("acceptance_criteria", [])
        criteria_tests = ctx.get("acceptance_criteria_tests", {})
        criterion_ids = [f"AC-{index}" for index in range(1, len(criteria) + 1)]
        task_files = {
            feature: FEATURE_IMPACT.get(feature, {}).get("files", [])
            for feature in outline
        }
        task_tests = {
            feature: FEATURE_IMPACT.get(feature, {}).get("tests", [])
            for feature in outline
        }
        tasks = [
            {
                "id": "T-requirements",
                "name": "requirements",
                "dependencies": [],
                "requirement_ids": [requirement_id],
                "acceptance_criteria_ids": criterion_ids,
                "affected_files": [
                    requirements_artifact.relative_to(PROJECT_ROOT).as_posix()
                ],
                "test_files": [],
            },
            {
                "id": "T-decompose",
                "name": "decompose",
                "dependencies": ["requirements"],
                "requirement_ids": [requirement_id],
                "acceptance_criteria_ids": criterion_ids,
                "affected_files": [
                    plan_artifact.relative_to(PROJECT_ROOT).as_posix()
                ],
                "test_files": [],
            },
            {
                "id": "T-design",
                "name": "design",
                "dependencies": ["decompose"],
                "requirement_ids": [requirement_id],
                "acceptance_criteria_ids": criterion_ids,
                "affected_files": [
                    design_artifact.relative_to(PROJECT_ROOT).as_posix()
                ],
                "test_files": [],
            },
        ]
        implementation_dependency = "design"
        if mode == "brownfield":
            tasks.append(
                {
                    "id": "T-brownfield-analysis",
                    "name": "brownfield_analysis",
                    "dependencies": ["design"],
                    "requirement_ids": [requirement_id],
                    "acceptance_criteria_ids": criterion_ids,
                    "affected_files": ["artifacts/brownfield-impact.json"],
                    "test_files": [],
                }
            )
            implementation_dependency = "brownfield_analysis"
        implementation_stage = f"implement_{outline[0]}"
        tasks.append(
            {
                "id": f"T-{implementation_stage}",
                "name": implementation_stage,
                "dependencies": [implementation_dependency],
                "work_items": outline,
                "requirement_ids": [requirement_id],
                "acceptance_criteria_ids": criterion_ids,
                "affected_files": sorted(
                    {
                        path
                        for feature in outline
                        for path in task_files.get(feature, [])
                    }
                ),
                "test_files": sorted(
                    {
                        path
                        for feature in outline
                        for path in task_tests.get(feature, [])
                    }
                ),
            }
        )
        for name in ("tests", "lint", "security_check", "docs"):
            tasks.append(
                {
                    "id": f"T-{name}",
                    "name": name,
                    "dependencies": [implementation_stage],
                    "requirement_ids": [requirement_id],
                    "acceptance_criteria_ids": criterion_ids,
                    "affected_files": [],
                    "test_files": (
                        ["tests/test_shortener.py"]
                        if name in {"tests", "security_check"}
                        else []
                    ),
                }
            )
        tasks.extend(
            [
                {
                    "id": "T-join",
                    "name": "join",
                    "dependencies": ["tests", "lint", "security_check", "docs"],
                    "requirement_ids": [requirement_id],
                    "acceptance_criteria_ids": criterion_ids,
                    "affected_files": [],
                    "test_files": [],
                },
                {
                    "id": "T-traceability",
                    "name": "traceability",
                    "dependencies": ["join"],
                    "requirement_ids": [requirement_id],
                    "acceptance_criteria_ids": criterion_ids,
                    "affected_files": [f"artifacts/{mode}-traceability.json"],
                    "test_files": [],
                },
                {
                    "id": "T-release",
                    "name": "release",
                    "dependencies": ["traceability"],
                    "requirement_ids": [requirement_id],
                    "acceptance_criteria_ids": criterion_ids,
                    "affected_files": [],
                    "test_files": [],
                },
            ]
        )
        _write_json(
            plan_artifact,
            {
                "requirement": ctx["normalized_requirement"],
                "requirement_id": requirement_id,
                "acceptance_criteria": [
                    {
                        "id": criterion_ids[index],
                        "text": criterion,
                        "test_selectors": criteria_tests[criterion_ids[index]],
                    }
                    for index, criterion in enumerate(criteria)
                ],
                "tasks": tasks,
            },
        )
        return {
            "tasks": tasks,
            "task_plan": str(plan_artifact),
            "task_count": len(tasks),
            "requirement_id": requirement_id,
            "rationale": "Tasks and dependency edges were derived from this requirement.",
        }

    def design(ctx: dict) -> dict:
        design = {
            "scenario": mode,
            "requirement": ctx["normalized_requirement"],
            "components": [
                "FastAPI service",
                "SQLite persistence",
                "governed orchestration stages",
            ],
            "execution_branches": [
                "tests",
                "lint",
                "security_check",
                "docs",
            ],
            "release_gate": "explicit human approval",
        }
        _write_json(design_artifact, design)
        return {
            "design_artifact": str(design_artifact),
            "architecture": design,
            "rationale": "Design artifact records components, parallel checks, and release control.",
        }

    def brownfield_analysis(ctx: dict) -> dict:
        report = _brownfield_impact(
            PROJECT_ROOT, ctx["normalized_requirement"]
        )
        impact_path = ARTIFACTS / "brownfield-impact.json"
        _write_json(impact_path, report)
        return {
            "impact_report": str(impact_path),
            "impacted_modules": report["impacted_modules"],
            "impacted_apis": report["impacted_apis"],
            "module_evidence": report["module_evidence"],
            "rationale": (
                "Impact entries include AST symbol matches, local import edges, "
                "route-handler references, and literal SQLite statements."
            ),
        }

    def implement(ctx: dict) -> dict:
        patch_spec = ctx.get("implementation_patch")
        patch_artifact_path = None
        workspace_root = None
        diff_path = None
        workspace_path = None
        patch_snapshots: list[dict] = []
        feature_satisfied, feature_evidence = _implemented_feature_evidence(
            ctx["normalized_requirement"]
        )
        if patch_spec is None and ctx.get("generate_implementation_patch"):
            patch_spec = generate_implementation_patch(
                ctx["normalized_requirement"], PROJECT_ROOT
            )
            if patch_spec is not None:
                correlation_id = re.sub(
                    r"[^A-Za-z0-9_.-]", "_", str(ctx["correlation_id"])
                )
                patch_artifact_path = (
                    ARTIFACTS
                    / "generated"
                    / f"{mode}-{correlation_id}-implementation.patch.json"
                )
                _write_json(patch_artifact_path, patch_spec)
        if patch_spec is not None:
            if not isinstance(patch_spec, dict):
                raise RuntimeError("Implementation patch must be a JSON object")
            missing_features = [
                item["feature"] for item in feature_evidence if not item["supported"]
            ]
            try:
                _validate_patch_coverage(patch_spec, missing_features)
            except ValueError as exc:
                raise RuntimeError(f"Implementation patch coverage failed: {exc}") from exc
            correlation_id = re.sub(
                r"[^A-Za-z0-9_.-]", "_", str(ctx["correlation_id"])
            )
            workspace_root = ARTIFACTS / "workspaces" / correlation_id
            workspace_created = False
            try:
                patch_snapshots, source_diff = create_patch_workspace(
                    PROJECT_ROOT, workspace_root, patch_spec
                )
                workspace_created = True
                workspace_path = workspace_root / "project"
                _run_command(
                    "-m",
                    "compileall",
                    "-q",
                    "service",
                    "orchestrator",
                    "approvals",
                    cwd=workspace_path,
                )
                patched_feature_satisfied, patched_feature_evidence = (
                    _implemented_feature_evidence(
                        ctx["normalized_requirement"], workspace_path
                    )
                )
                if not patched_feature_satisfied:
                    raise RuntimeError(
                        "Patched workspace does not satisfy the requested feature checks"
                    )
                feature_evidence = patched_feature_evidence
                diff_path = (
                    ARTIFACTS
                    / "generated"
                    / f"{mode}-{correlation_id}-implementation.diff"
                )
                diff_path.parent.mkdir(parents=True, exist_ok=True)
                diff_path.write_text(source_diff, encoding="utf-8")
            except (OSError, ValueError, RuntimeError) as exc:
                if workspace_created and workspace_root.exists():
                    shutil.rmtree(workspace_root)
                raise RuntimeError(f"Isolated source patch failed: {exc}") from exc
        elif not feature_satisfied:
            missing_features = [
                item["feature"] for item in feature_evidence if not item["supported"]
            ]
            return {
                "awaiting_implementation": True,
                "implementation_status": "awaiting_patch",
                "missing_features": missing_features,
                "implementation_evidence": feature_evidence,
                "rationale": (
                    "The requirement is not already implemented, and no "
                    "built-in generator supports the missing feature. Supply "
                    "a reviewable JSON source patch with --implementation-patch."
                ),
            }

        try:
            snapshot_state["existed"] = implementation_artifact.exists()
            if snapshot_state["existed"]:
                implementation_backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(implementation_artifact, implementation_backup)
            payload = {
                "scenario": mode,
                "requirement": ctx["normalized_requirement"],
                "acceptance_criteria": ctx["acceptance_criteria"],
                "work_items": ctx.get("task_outline", []),
                "target_artifact": str(implementation_artifact),
                "impact_report": ctx.get("impact_report"),
                "source_change": {
                    "status": (
                        "patched_in_isolated_workspace"
                        if patch_spec is not None
                        else "already_implemented"
                    ),
                    "changed_files": [item["path"] for item in patch_snapshots],
                    "implements": (
                        patch_spec.get("implements", [])
                        if patch_spec is not None
                        else []
                    ),
                    "diff_artifact": str(diff_path) if diff_path else None,
                    "patch_artifact": (
                        str(patch_artifact_path) if patch_artifact_path else None
                    ),
                    "workspace": str(workspace_path) if workspace_path else None,
                    "evidence": feature_evidence,
                },
                "status": "recorded",
            }
            _write_json(implementation_artifact, payload)
        except OSError as exc:
            if workspace_root and workspace_root.exists():
                restore_patch_workspace(workspace_root, patch_snapshots)
            if diff_path and diff_path.exists():
                diff_path.unlink()
            raise RuntimeError(f"Implementation record write failed: {exc}") from exc
        return {
            "implementation_artifact": str(implementation_artifact),
            "implementation_backup": (
                str(implementation_backup)
                if snapshot_state["existed"]
                else None
            ),
            "implementation_preexisting": bool(snapshot_state["existed"]),
            "implementation_status": (
                "patched_in_isolated_workspace"
                if patch_spec is not None
                else "already_implemented"
            ),
            "implementation_changed_files": [
                item["path"] for item in patch_snapshots
            ],
            "implementation_diff": str(diff_path) if diff_path else None,
            "implementation_patch_artifact": (
                str(patch_artifact_path) if patch_artifact_path else None
            ),
            "implementation_workspace": str(workspace_path) if workspace_path else None,
            "implementation_feature_evidence": feature_evidence,
            "missing_features": [
                item["feature"] for item in feature_evidence if not item["supported"]
            ],
            "rationale": (
                (
                    "Generated and applied a bounded source patch in an isolated "
                    "workspace."
                    if patch_artifact_path
                    else "Applied and syntax-checked the supplied source patch in "
                    "an isolated workspace."
                )
                if patch_spec is not None
                else "Source inspection confirms the requested feature is already implemented."
            ),
        }

    def rollback_implementation(ctx: dict) -> dict:
        workspace_value = ctx.get("implementation_workspace")
        if workspace_value:
            workspace_path = Path(workspace_value)
            workspace_root = workspace_path.parent
            if not workspace_root.resolve().is_relative_to(
                (ARTIFACTS / "workspaces").resolve()
            ):
                raise RuntimeError(
                    f"Refusing to roll back an external workspace: {workspace_root}"
                )
            restore_patch_workspace(
                workspace_root,
                [],
            )
            diff_value = ctx.get("implementation_diff")
            if diff_value:
                diff_path = Path(diff_value)
                if diff_path.parent.resolve() != (ARTIFACTS / "generated").resolve():
                    raise RuntimeError(
                        f"Refusing to remove an external patch diff: {diff_path}"
                    )
                diff_path.unlink(missing_ok=True)
        artifact = Path(ctx.get("implementation_artifact", implementation_artifact))
        backup_value = ctx.get("implementation_backup")
        backup = Path(backup_value) if backup_value else implementation_backup
        existed = ctx.get("implementation_preexisting", snapshot_state["existed"])
        if backup.exists():
            artifact.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, artifact)
            backup.unlink()
        elif existed is False and artifact.exists():
            artifact.unlink()
        return {"implementation_rolled_back": True}

    def run_tests(ctx: dict) -> dict:
        workspace = Path(ctx.get("implementation_workspace") or PROJECT_ROOT)
        junit_directory = workspace / ".pytest_cache"
        junit_directory.mkdir(parents=True, exist_ok=True)
        correlation_id = re.sub(
            r"[^A-Za-z0-9_-]", "_", str(ctx.get("correlation_id", "run"))
        )
        junit_path = junit_directory / f"ac-results-{correlation_id}.xml"
        try:
            result = _run_command(
                "-m",
                "pytest",
                "-v",
                "--junitxml",
                str(junit_path),
                cwd=workspace,
            )
            acceptance_criteria_test_results = (
                _acceptance_criteria_test_results(
                    junit_path,
                    ctx.get("acceptance_criteria", []),
                    ctx.get("acceptance_criteria_tests", {}),
                )
            )
        finally:
            junit_path.unlink(missing_ok=True)
        return {
            "tests_run": True,
            "acceptance_criteria_test_results": acceptance_criteria_test_results,
            "test_exit_code": result["exit_code"],
            "test_output": result["stdout"],
            "tests_status": "passed",
            "test_command": result["command"],
            "rationale": (
                "Every mapped acceptance-criteria test and the full pytest suite "
                "completed successfully."
            ),
        }

    def run_lint(ctx: dict) -> dict:
        workspace = Path(ctx.get("implementation_workspace") or PROJECT_ROOT)
        result = _run_command("-m", "ruff", "check", ".", cwd=workspace)
        return {
            "lint_run": True,
            "lint_exit_code": result["exit_code"],
            "lint_output": result["stdout"],
            "lint_status": "passed",
            "lint_command": result["command"],
            "rationale": "Ruff completed without diagnostics.",
        }

    def run_security_check(ctx: dict) -> dict:
        workspace = Path(ctx.get("implementation_workspace") or PROJECT_ROOT)
        result = _run_command(
            "-m",
            "pytest",
            "-q",
            "tests/test_shortener.py",
            "-k",
            "ssrf or alias",
            cwd=workspace,
        )
        return {
            "security_check_status": "passed",
            "security_check_exit_code": result["exit_code"],
            "security_check_output": result["stdout"],
            "security_check_command": result["command"],
            "rationale": "SSRF and custom-alias validation tests passed.",
        }

    def check_docs(ctx: dict) -> dict:
        workspace = Path(ctx.get("implementation_workspace") or PROJECT_ROOT)
        required_docs = (
            workspace / "README.md",
            workspace / "docs" / "architecture.md",
            workspace / "docs" / "test-strategy-and-risks.md",
        )
        missing = [str(path) for path in required_docs if not path.is_file()]
        if missing:
            raise RuntimeError(f"Required documentation is missing: {missing}")
        report_path = ARTIFACTS / "generated" / f"{mode}-docs-check.json"
        _write_json(
            report_path,
            {
                "checked_files": [str(path) for path in required_docs],
                "status": "passed",
            },
        )
        return {
            "docs_status": "passed",
            "docs_check_artifact": str(report_path),
            "rationale": "Required user and engineering documentation exists.",
        }

    def join_checks(ctx: dict) -> dict:
        statuses = {
            name: ctx.get(f"{name}_status")
            for name in ("tests", "lint", "security_check", "docs")
        }
        if any(value != "passed" for value in statuses.values()):
            raise RuntimeError(f"Verification join rejected incomplete branches: {statuses}")
        return {
            "verification_status": "passed",
            "verification_branches": statuses,
            "rationale": "All parallel verification branches passed before release.",
        }

    def write_traceability(ctx: dict) -> dict:
        requirement_id = ctx.get("requirement_id", "REQ-1")
        criteria = ctx.get("acceptance_criteria", [])
        criteria_tests = ctx.get("acceptance_criteria_tests", {})
        criteria_test_results = {
            item["id"]: item
            for item in ctx.get("acceptance_criteria_test_results", [])
        }
        criterion_rows = [
            {
                "id": f"AC-{index}",
                "text": text,
                "requirement_id": requirement_id,
                "test_selectors": criteria_tests[f"AC-{index}"],
                "test_status": criteria_test_results[f"AC-{index}"]["status"],
                "verified_by": [
                    "mapped_pytest_tests",
                    "full_pytest_suite",
                    "verification_join",
                ],
                "verification_status": criteria_test_results[f"AC-{index}"][
                    "status"
                ],
                "verification_method": (
                    "all mapped pytest node IDs passed; full pytest suite and "
                    "verification branches also passed"
                ),
            }
            for index, text in enumerate(criteria, start=1)
        ]
        verification_results = {
            name: {
                "status": ctx.get(f"{name}_status"),
                "command": ctx.get(
                    {
                        "tests": "test_command",
                        "lint": "lint_command",
                        "security_check": "security_check_command",
                    }.get(name, "")
                ),
                "method": (
                    "file_existence_check" if name == "docs" else "command"
                ),
                "checked_files": (
                    json.loads(
                        Path(ctx["docs_check_artifact"]).read_text(
                            encoding="utf-8"
                        )
                    ).get("checked_files", [])
                    if name == "docs"
                    else []
                ),
                "artifact": (
                    ctx.get("docs_check_artifact") if name == "docs" else None
                ),
                "exit_code": ctx.get(
                    {
                        "tests": "test_exit_code",
                        "lint": "lint_exit_code",
                        "security_check": "security_check_exit_code",
                    }.get(name, "")
                ),
                "acceptance_criteria_test_results": (
                    ctx.get("acceptance_criteria_test_results", [])
                    if name == "tests"
                    else []
                ),
            }
            for name in ("tests", "lint", "security_check", "docs")
        }
        tasks = []
        for task in ctx.get("tasks", []):
            task = dict(task)
            if task["name"] == "tests":
                task["execution_status"] = ctx.get("tests_status")
            elif task["name"] == "lint":
                task["execution_status"] = ctx.get("lint_status")
            elif task["name"] == "security_check":
                task["execution_status"] = ctx.get("security_check_status")
            elif task["name"] == "docs":
                task["execution_status"] = ctx.get("docs_status")
            elif task["name"].startswith("implement_"):
                task["execution_status"] = ctx.get("implementation_status")
            elif task["name"] == "release":
                task["execution_status"] = "awaiting_approval"
            else:
                task["execution_status"] = "passed"
            tasks.append(task)
        brownfield_modules = {
            item["module"]: item.get("reason", [])
            for item in ctx.get("module_evidence", [])
        }
        affected_files = sorted(
            {
                Path(path).as_posix()
                for task in tasks
                for path in task.get("affected_files", [])
            }
            | set(brownfield_modules)
        )
        report_path = ARTIFACTS / f"{mode}-traceability.json"
        _write_json(
            report_path,
            {
                "requirement": {
                    "id": requirement_id,
                    "text": ctx["normalized_requirement"],
                    "artifact": requirements_artifact.relative_to(
                        PROJECT_ROOT
                    ).as_posix(),
                },
                "acceptance_criteria": criterion_rows,
                "acceptance_criteria_test_results": ctx.get(
                    "acceptance_criteria_test_results", []
                ),
                "tasks": tasks,
                "affected_files": [
                    {
                        "path": path,
                        "brownfield_evidence": brownfield_modules.get(path, []),
                    }
                    for path in affected_files
                ],
                "brownfield_report": ctx.get("impact_report"),
                "verification_results": verification_results,
                "final_verification": {
                    "status": ctx.get("verification_status"),
                    "branches": ctx.get("verification_branches", {}),
                    "release_approval": "awaiting approval",
                },
            },
        )
        return {
            "traceability_artifact": str(report_path),
            "traceability_status": "passed",
            "rationale": (
                "Requirement, acceptance criteria, tasks, affected files, tests, "
                "and verification results are linked in the traceability artifact."
            ),
        }

    def release(ctx: dict) -> dict:
        if ctx.get("verification_status") != "passed":
            raise RuntimeError("Release blocked because the verification join did not pass")
        if ctx.get("traceability_status") != "passed":
            raise RuntimeError("Release blocked because traceability was not recorded")
        if not ctx.get("approval_granted"):
            raise RuntimeError("Release requires explicit approval")
        report_path = Path(ctx["traceability_artifact"])
        report = json.loads(report_path.read_text(encoding="utf-8"))
        for task in report["tasks"]:
            if task["name"] == "release":
                task["execution_status"] = "passed"
        report["final_verification"].update(
            {
                "release_approval": "approved",
                "release_status": "ready",
                "approval": {
                    "approver": ctx.get("approval_approver", "operator"),
                    "reason": ctx.get("approval_reason", "approval callback accepted"),
                    "correlation_id": ctx["correlation_id"],
                },
            }
        )
        _write_json(report_path, report)
        return {"release_status": "ready"}

    def approval_fn(stage_name: str, ctx: dict) -> bool:
        if auto_approve:
            reason = "CLI --approve flag"
            approver = "command-line operator"
            store.record(
                stage_name, reason, True, ctx["correlation_id"], approver
            )
            ctx["approval_reason"] = reason
            ctx["approval_approver"] = approver
            return True
        if interactive:
            answer = input(
                f"Approve stage '{stage_name}' for scenario '{mode}'? [y/N]: "
            ).strip().lower()
            approved = answer in {"y", "yes"}
            reason = "Interactive CLI prompt"
            approver = "interactive operator"
            store.record(
                stage_name, reason, approved, ctx["correlation_id"], approver
            )
            ctx["approval_reason"] = reason
            ctx["approval_approver"] = approver
            return approved
        reason = "No approval provided (default halt)"
        approver = "default deny policy"
        store.record(stage_name, reason, False, ctx["correlation_id"], approver)
        ctx["approval_reason"] = reason
        ctx["approval_approver"] = approver
        return False

    def stage_exit(status_key: str) -> Callable[[dict], tuple[bool, str]]:
        def check(ctx: dict) -> tuple[bool, str]:
            passed = ctx.get(status_key) == "passed"
            return passed, (
                "ok" if passed else f"Stage did not produce {status_key}=passed"
            )

        return check

    requirements_stage = Stage(
        "requirements",
        [],
        requirements,
        entry_gate=lambda ctx: (
            bool(str(ctx.get("requirement", "")).strip()),
            "A non-empty requirement is required",
        ),
    )

    def replan(ctx: dict, current_stages: list[Stage]) -> list[Stage]:
        known = {stage.name: stage for stage in current_stages}
        requirement_stage = known.get("requirements", requirements_stage)
        outline = ctx.get("task_outline", ["requested_change"])
        implementation_stage_name = f"implement_{outline[0]}"
        implementation_dependency = "design"
        stages = [
            requirement_stage,
            Stage("decompose", ["requirements"], decompose),
            Stage("design", ["decompose"], design),
        ]
        if mode == "brownfield":
            stages.append(
                Stage("brownfield_analysis", ["design"], brownfield_analysis)
            )
            implementation_dependency = "brownfield_analysis"
        stages.append(
            Stage(
                implementation_stage_name,
                [implementation_dependency],
                implement,
                rollback_handler=rollback_implementation,
            )
        )
        stages.extend(
            [
                Stage(
                    "tests",
                    [implementation_stage_name],
                    run_tests,
                    exit_gate=stage_exit("tests_status"),
                ),
                Stage(
                    "lint",
                    [implementation_stage_name],
                    run_lint,
                    exit_gate=stage_exit("lint_status"),
                ),
                Stage(
                    "security_check",
                    [implementation_stage_name],
                    run_security_check,
                    exit_gate=stage_exit("security_check_status"),
                ),
                Stage(
                    "docs",
                    [implementation_stage_name],
                    check_docs,
                    exit_gate=stage_exit("docs_status"),
                ),
                Stage(
                    "join",
                    ["tests", "lint", "security_check", "docs"],
                    join_checks,
                    exit_gate=lambda ctx: (
                        ctx.get("verification_status") == "passed",
                        "All test, lint, security and docs branches must pass",
                    ),
                ),
                Stage(
                    "traceability",
                    ["join"],
                    write_traceability,
                    exit_gate=stage_exit("traceability_status"),
                ),
                Stage(
                    "release",
                    ["traceability"],
                    release,
                    requires_approval=True,
                    entry_gate=lambda ctx: (
                        ctx.get("verification_status") == "passed"
                        and ctx.get("traceability_status") == "passed",
                        "Release entry requires passed verification and traceability",
                    ),
                ),
            ]
        )
        return stages

    return GovernedOrchestrator(
        stages=[requirements_stage],
        approval_fn=approval_fn,
        audit_dir=ARTIFACTS / "audit",
        checkpoint_path=checkpoint_path,
        final_exit_gate=lambda ctx: (
            ctx.get("approval_granted") is True
            and ctx.get("verification_status") == "passed"
            and ctx.get("traceability_status") == "passed"
            and ctx.get("release_status") == "ready",
            "Final gate requires approval, passing verification and traceability, and a ready release",
        ),
        replan_fn=replan,
        stop_after_stage=stop_after_stage,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--scenario",
        choices=["greenfield", "brownfield", "ambiguous"],
        default="greenfield",
    )
    parser.add_argument(
        "--approve", action="store_true", help="Explicitly approve release gates"
    )
    parser.add_argument(
        "--interactive", action="store_true", help="Prompt for clarification and approvals"
    )
    parser.add_argument("--resume", action="store_true", help="Resume a stopped run")
    parser.add_argument(
        "--stop-after-stage",
        help="Checkpoint and stop after this completed stage",
    )
    parser.add_argument(
        "--clarification",
        help="Clarified requirement to apply when resuming an ambiguous run",
    )
    parser.add_argument(
        "--acceptance-criteria",
        action="append",
        help="Explicit acceptance criterion; repeat once for each criterion",
    )
    parser.add_argument(
        "--acceptance-test",
        action="append",
        metavar="AC-ID=PYTEST-NODEID",
        help=(
            "Pytest node ID mapped to a criterion, e.g. "
            "AC-1=tests/test_shortener.py::test_reshorten_preserves_click_count; "
            "repeat to map multiple tests"
        ),
    )
    patch_options = parser.add_mutually_exclusive_group()
    patch_options.add_argument(
        "--implementation-patch",
        help="JSON file containing exact source replacements for an isolated implementation",
    )
    patch_options.add_argument(
        "--apply-patch",
        action="store_true",
        help="Generate and apply a supported source patch in an isolated workspace",
    )
    args = parser.parse_args()
    try:
        acceptance_test_mapping = _parse_acceptance_test_args(
            args.acceptance_test or []
        )
    except ValueError as exc:
        parser.error(str(exc))

    fixture_path = PROJECT_ROOT / "fixtures" / "scenarios" / f"{args.scenario}.json"
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    patch_spec = (
        load_patch_spec(Path(args.implementation_patch))
        if args.implementation_patch
        else None
    )
    checkpoint_path = ARTIFACTS / "audit" / f"checkpoint-{args.scenario}.json"
    store = ApprovalStore(ARTIFACTS / "audit" / "approvals.jsonl")
    orchestrator = build_default_pipeline(
        mode=args.scenario,
        approval_store=store,
        auto_approve=args.approve,
        interactive=args.interactive,
        stop_after_stage=args.stop_after_stage,
        checkpoint_path=checkpoint_path,
    )
    if args.resume:
        context_updates = {}
        if args.clarification:
            context_updates.update(
                {
                    "requirement": args.clarification,
                    "ambiguous": False,
                    "clarification_required": False,
                    "acceptance_criteria": args.acceptance_criteria or [],
                    "acceptance_criteria_tests": acceptance_test_mapping,
                }
            )
        elif args.acceptance_criteria or args.acceptance_test:
            context_updates["acceptance_criteria"] = args.acceptance_criteria or []
            context_updates["acceptance_criteria_tests"] = acceptance_test_mapping
        if patch_spec is not None:
            context_updates["implementation_patch"] = patch_spec
        if args.apply_patch:
            context_updates["generate_implementation_patch"] = True
        result = orchestrator.resume(
            context_updates=context_updates or None,
            rerun_stages=(
                ["requirements"]
                if args.clarification or args.acceptance_criteria or args.acceptance_test
                else None
            ),
        )
    else:
        if args.acceptance_criteria is not None:
            payload["acceptance_criteria"] = args.acceptance_criteria
        if args.acceptance_test:
            payload["acceptance_criteria_tests"] = acceptance_test_mapping
        if patch_spec is not None:
            payload["implementation_patch"] = patch_spec
        if args.apply_patch:
            payload["generate_implementation_patch"] = True
        result = orchestrator.run(payload)
    result["approvals"] = [record.__dict__ for record in store.records]
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
