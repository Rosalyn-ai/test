"""US-06.2 可测目标树：纯静态分析，绝不执行用户代码。

安全约束（实现必须遵守）：
- 本模块只允许 `ast.parse`（仅解析）与正则匹配；
- 禁止 import 用户代码、exec、eval、compile(..., "exec")、runpy 等任何执行行为；
- 因此用户源码里的 `open(...).write(...)`、`raise SystemExit(1)` 等副作用不会被触发。

解析规则按语言分层：Python 用 ast，Java / JS / TS / Go 用逐行正则。
所有提取结果都只是"展示与归属"用的静态结构，不构成对被测服务的调用。
"""

from __future__ import annotations

import ast
import re
from typing import Any

LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".java": "java",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
}
SKIP_DIR_PARTS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "target",
    "__pycache__",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
}
ROUTE_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}
MAX_FILES = 300
MAX_TARGETS = 3000
MAX_TREE_DEPTH = 12
MAX_PARSE_ERRORS = 20

_FASTAPI_FACTORIES = {"FastAPI", "APIRouter"}

# ---- Java ----
# 单行长度护栏：超长行（压缩产物、异常缩进）直接跳过，避免正则回溯爆炸。
MAX_JAVA_LINE_LENGTH = 400
_JAVA_MODIFIER_RE = r"(?:(?:public|protected|private)\s+)?(?:(?:static|final|synchronized|abstract|native|default|strictfp)\s+)*"
# 返回类型：不允许内部出现空格，避免与后面的 `\s+` 产生重叠回溯。
_JAVA_TYPE_RE = r"[\w$.]+(?:<[^<>]*>)?(?:\[\])*"
# 类名只在 `class` 关键字后，天然是线性匹配。
_JAVA_CLASS_RE = re.compile(r"^\s*" + _JAVA_MODIFIER_RE + r"class\s+([A-Za-z_$][\w$]*)")
# 方法：`修饰符 返回类型 方法名(参数) [throws ...] {`。各段互不重叠，不存在灾难性回溯。
_JAVA_METHOD_RE = re.compile(
    r"^\s*"
    + _JAVA_MODIFIER_RE
    + r"("
    + _JAVA_TYPE_RE
    + r")\s+([A-Za-z_$][\w$]*)\s*\(([^()]*)\)\s*(?:throws\s+[^;{]+)?\{"
)
_JAVA_MAPPING_RE = re.compile(r"^\s*@(Get|Post|Put|Delete|Patch|Request)Mapping\b")
_JAVA_METHOD_ATTR_RE = re.compile(r"method\s*=\s*\{?\s*RequestMethod\.(\w+)")

# ---- JS / TS ----
_JS_ROUTE_RE = re.compile(r"(?:app|router|server|api)\.(get|post|put|patch|delete)\(\s*[`'\"]([^`'\"]+)")
_JS_FUNCTION_RE = re.compile(r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+(\w+)")
_JS_ARROW_RE = re.compile(r"(?:export\s+)?const\s+(\w+)\s*=\s*(?:async\s*)?\(")
_JS_CLASS_RE = re.compile(r"class\s+(\w+)")

# ---- Go ----
_GO_METHOD_RE = re.compile(r"^\s*func\s*\(([^)]*)\)\s*(\w+)\s*\(")
_GO_FUNC_RE = re.compile(r"^\s*func\s+(\w+)\s*\(")
_GO_ROUTE_RE = re.compile(r"\.(GET|POST|PUT|PATCH|DELETE)\(\s*\"([^\"]+)\"")
_GO_HANDLE_RE = re.compile(r"HandleFunc\(\s*\"([^\"]+)\"")

# ---- 路由参数归一化 ----
_ANGLE_PARAM_RE = re.compile(r"<[^>]*>")
_BRACE_PARAM_RE = re.compile(r"\{[^}]*\}")
_COLON_PARAM_RE = re.compile(r":[A-Za-z_][A-Za-z0-9_]*")
_MULTI_SLASH_RE = re.compile(r"/{2,}")


def is_analyzable(path: str) -> bool:
    """后缀属于可分析语言，且路径分段不含构建产物/依赖目录时返回 True。"""

    normalized = _normalize_key(path)
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return False
    if any(part in SKIP_DIR_PARTS for part in parts):
        return False
    return _suffix_of(parts[-1]) in LANGUAGE_BY_SUFFIX


def analyze_sources(files: dict[str, str]) -> dict[str, Any]:
    """静态分析源码字典，输出统计、目录树、扁平目标列表与解析错误。

    入参 `files` 为 `{相对路径: 文本内容}`。只解析、不执行；单个文件解析失败
    只记录到 parseErrors，不影响其它文件。
    """

    languages: dict[str, int] = {}
    targets: list[dict[str, Any]] = []
    parse_errors: list[dict[str, str]] = []
    file_target_ids: dict[str, list[str]] = {}
    file_languages: dict[str, str] = {}
    file_count = 0
    skipped_files = 0

    for path in sorted(files):
        text = files.get(path)
        if not isinstance(text, str):
            text = ""
        if not is_analyzable(path):
            skipped_files += 1
            continue
        language = _language_of(path)
        if language is None:
            # 文件名取不到（例如尾部只有斜杠）或后缀不支持：跳过，绝不抛 KeyError。
            skipped_files += 1
            continue
        file_count += 1
        languages[language] = languages.get(language, 0) + 1
        file_languages[path] = language
        try:
            if language == "python":
                extracted, error = _analyze_python(path, text)
            elif language == "java":
                extracted, error = _analyze_java(path, text)
            elif language in {"javascript", "typescript"}:
                extracted, error = _analyze_js(path, text, language)
            else:
                extracted, error = _analyze_go(path, text)
        except Exception as exc:  # noqa: BLE001 - 单文件异常只记录，不中断整体分析
            extracted, error = [], f"{type(exc).__name__}: {exc}"[:200]
        if error is not None:
            if len(parse_errors) < MAX_PARSE_ERRORS:
                parse_errors.append({"path": path, "message": error})
            # 解析失败的文件仍出现在树里（targetCount=0），让用户看到文件存在但不可分析。
            file_target_ids[path] = []
            continue
        if len(targets) < MAX_TARGETS:
            room = MAX_TARGETS - len(targets)
            accepted = extracted[:room]
            targets.extend(accepted)
            file_target_ids[path] = [item["id"] for item in accepted]
        else:
            file_target_ids[path] = []

    route_count = sum(len(item["routes"]) for item in targets)
    tree = _build_tree(file_target_ids, file_languages)
    return {
        "stats": {
            "fileCount": file_count,
            "targetCount": len(targets),
            "routeCount": route_count,
            "skippedFiles": skipped_files,
            "parseErrors": len(parse_errors),
            "languages": languages,
        },
        "tree": tree,
        "targets": targets,
        "parseErrors": parse_errors,
    }


def normalize_route_path(path: str) -> str:
    """归一化路由路径：去查询串，参数占位统一成 `*`，合并斜杠，去尾部斜杠。"""

    raw = (path or "").split("?", 1)[0].split("#", 1)[0].strip()
    raw = raw.replace("\\", "/")
    raw = _ANGLE_PARAM_RE.sub("*", raw)
    raw = _BRACE_PARAM_RE.sub("*", raw)
    raw = _COLON_PARAM_RE.sub("*", raw)
    merged = _MULTI_SLASH_RE.sub("/", raw)
    if not merged.startswith("/"):
        merged = "/" + merged
    if len(merged) > 1:
        merged = merged.rstrip("/")
    if not merged:
        merged = "/"
    return merged


def attribute_endpoints(
    endpoints: list[dict[str, str]], targets: list[dict[str, Any]]
) -> dict[str, Any]:
    """把接口契约归属到源码目标：先精确匹配，再按路径后缀匹配，结果稳定可复现。"""

    # (方法, 归一化路径) -> 目标 id 集合；顺序由排好序的目标决定，保证同输入同输出。
    exact: dict[tuple[str, str], list[str]] = {}
    route_list: list[tuple[str, str, str]] = []
    for target in targets:
        target_id = str(target.get("id") or "")
        if not target_id:
            continue
        for route in target.get("routes") or []:
            if not isinstance(route, dict):
                continue
            method = str(route.get("method") or "").upper()
            path = normalize_route_path(str(route.get("path") or ""))
            if not method or not path:
                continue
            route_list.append((target_id, method, path))
            bucket = exact.setdefault((method, path), [])
            if target_id not in bucket:
                bucket.append(target_id)

    by_endpoint: dict[str, list[str]] = {}
    unmatched: list[str] = []
    for endpoint in endpoints:
        endpoint_id = str(endpoint.get("id") or "")
        if not endpoint_id:
            continue
        method = str(endpoint.get("method") or "").upper()
        path = normalize_route_path(str(endpoint.get("path") or ""))
        hit = exact.get((method, path))
        if hit:
            by_endpoint[endpoint_id] = sorted(hit)
            continue
        candidates: list[tuple[int, str]] = []
        for target_id, route_method, route_path in route_list:
            if route_method != method:
                continue
            if path == route_path:
                candidates.append((len(route_path), target_id))
            elif path.endswith(route_path):
                candidates.append((len(route_path), target_id))
            elif route_path.endswith(path):
                candidates.append((len(path), target_id))
        if not candidates:
            unmatched.append(endpoint_id)
            continue
        longest = max(item[0] for item in candidates)
        chosen = sorted(item[1] for item in candidates if item[0] == longest)
        by_endpoint[endpoint_id] = [chosen[0]]
    return {"byEndpoint": by_endpoint, "unmatched": unmatched}


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #


def _normalize_key(path: str) -> str:
    return str(path or "").replace("\\", "/").strip()


def _file_name(path: str) -> str:
    """取路径最后一段文件名；尾部斜杠/反斜杠先行归一，取不到时返回空串。"""

    normalized = _normalize_key(path).rstrip("/")
    if not normalized:
        return ""
    return normalized.rsplit("/", 1)[-1]


def _language_of(path: str) -> str | None:
    """按文件名后缀判定语言；取不到文件名或后缀不支持时返回 None。"""

    suffix = _suffix_of(_file_name(path))
    if not suffix:
        return None
    return LANGUAGE_BY_SUFFIX.get(suffix)


def _suffix_of(name: str) -> str:
    index = name.rfind(".")
    if index <= 0:
        return ""
    return name[index:].lower()


def _make_target(
    path: str,
    language: str,
    kind: str,
    qualified_name: str,
    name: str,
    line: int,
    routes: list[dict[str, str]],
) -> dict[str, Any]:
    """统一构造目标结构。id 严格按 `<path>::<qualifiedName>` 拼接。"""

    return {
        "id": f"{path}::{qualified_name}",
        "path": path,
        "language": language,
        "kind": kind,
        "qualifiedName": qualified_name,
        "name": name,
        "line": int(line or 1),
        "routes": routes,
    }


def _module_target(path: str, language: str) -> dict[str, Any]:
    name = _file_name(path)
    return _make_target(path, language, "module", path, name, 1, [])


def _join_route(prefix: str, path: str) -> str:
    """拼接路由前缀。避免出现重复斜杠，空结果回退到根路径。"""

    segments = []
    for part in (prefix or "", path or ""):
        cleaned = str(part).strip().strip("/")
        if cleaned:
            segments.append(cleaned)
    if not segments:
        return "/"
    return "/" + "/".join(segments)


def _first_string_literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _keyword_string(call: ast.Call, names: set[str]) -> str | None:
    for keyword in call.keywords or []:
        if keyword.arg in names:
            value = _first_string_literal(keyword.value)
            if value is not None:
                return value
    return None


def _fastapi_prefixes(module: ast.AST) -> dict[str, str]:
    """收集 `变量 = FastAPI(prefix=...) / APIRouter(prefix=...)` 的前缀映射。"""

    prefixes: dict[str, str] = {}
    for node in getattr(module, "body", []):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        factory = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
        if factory not in _FASTAPI_FACTORIES:
            continue
        prefix = _keyword_string(node.value, {"prefix"})
        if not prefix:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                prefixes[target.id] = prefix
    return prefixes


def _route_from_decorator(
    decorator: ast.AST, prefixes: dict[str, str]
) -> dict[str, str] | None:
    if not isinstance(decorator, ast.Call):
        return None
    func = decorator.func
    if not isinstance(func, ast.Attribute):
        return None
    attr = func.attr.lower()
    if attr not in ROUTE_METHODS and attr != "route":
        return None
    raw_path = None
    for arg in decorator.args:
        candidate = _first_string_literal(arg)
        if candidate is not None:
            raw_path = candidate
            break
    if raw_path is None:
        raw_path = _keyword_string(decorator, {"path", "url", "rule"})
    if raw_path is None:
        # 路径不是字符串字面量（如常量引用、变量）时不猜默认值，
        # 否则会产出 `{"method": "GET", "path": "/"}` 这类幻影路由。
        return None
    method = attr.upper()
    if attr == "route":
        method = "GET"
        for keyword in decorator.keywords or []:
            if keyword.arg != "methods":
                continue
            values = keyword.value.elts if isinstance(keyword.value, (ast.List, ast.Tuple)) else []
            for element in values:
                candidate = _first_string_literal(element)
                if candidate:
                    method = candidate.upper()
                    break
    receiver = func.value.id if isinstance(func.value, ast.Name) else ""
    prefix = prefixes.get(receiver, "")
    joined = _join_route(prefix, raw_path)
    if not joined:
        return None
    return {"method": method, "path": joined}


def _routes_from_decorators(
    decorators: list[ast.AST], prefixes: dict[str, str]
) -> list[dict[str, str]]:
    routes: list[dict[str, str]] = []
    for decorator in decorators or []:
        route = _route_from_decorator(decorator, prefixes)
        if route is not None:
            routes.append(route)
    return routes


def _analyze_python(path: str, text: str) -> tuple[list[dict[str, Any]], str | None]:
    """ast 解析 Python 源码（只解析，不编译执行）。"""

    try:
        module = ast.parse(text, filename=path)
    except (SyntaxError, ValueError) as exc:
        return [], _syntax_error_message(exc)
    prefixes = _fastapi_prefixes(module)
    targets: list[dict[str, Any]] = [_module_target(path, "python")]
    for node in module.body:
        if isinstance(node, ast.ClassDef):
            targets.append(
                _make_target(
                    path,
                    "python",
                    "class",
                    node.name,
                    node.name,
                    getattr(node, "lineno", 1),
                    _routes_from_decorators(node.decorator_list, prefixes),
                )
            )
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    targets.append(
                        _make_target(
                            path,
                            "python",
                            "method",
                            f"{node.name}.{sub.name}",
                            sub.name,
                            getattr(sub, "lineno", 1),
                            _routes_from_decorators(sub.decorator_list, prefixes),
                        )
                    )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            targets.append(
                _make_target(
                    path,
                    "python",
                    "function",
                    node.name,
                    node.name,
                    getattr(node, "lineno", 1),
                    _routes_from_decorators(node.decorator_list, prefixes),
                )
            )
    return targets, None


def _syntax_error_message(exc: Exception) -> str:
    if isinstance(exc, SyntaxError):
        line = exc.lineno or 0
        return f"语法错误（第 {line} 行）：{exc.msg}"
    return f"解析失败：{exc}"


def _java_mapping(kind: str, line: str) -> dict[str, Any]:
    """解析 Java 映射注解：优先 `value=`/`path=`，否则取第一个字符串字面量。"""

    explicit_path = re.search(r"(?:value|path)\s*=\s*\"([^\"]*)\"", line)
    if explicit_path is not None:
        raw_path = explicit_path.group(1)
    else:
        first = re.search(r"\"([^\"]*)\"", line)
        raw_path = first.group(1) if first is not None else ""
    explicit_method = _JAVA_METHOD_ATTR_RE.search(line)
    if kind == "Request":
        # 保守近似：@RequestMapping 未写 method 时按 GET 处理，避免漏掉路由。
        method = explicit_method.group(1).upper() if explicit_method is not None else "GET"
    else:
        method = kind.upper()
    return {"kind": kind, "method": method, "path": raw_path}


def _analyze_java(path: str, text: str) -> tuple[list[dict[str, Any]], str | None]:
    targets: list[dict[str, Any]] = [_module_target(path, "java")]
    current_class: str | None = None
    class_prefix = ""
    pending: dict[str, Any] | None = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        # 先判长度再 match：超长行不进入任何正则，杜绝回溯爆炸。
        if len(line) > MAX_JAVA_LINE_LENGTH:
            continue
        mapping = _JAVA_MAPPING_RE.match(line)
        if mapping is not None:
            pending = _java_mapping(mapping.group(1), line)
            continue
        class_match = _JAVA_CLASS_RE.match(line)
        if class_match is not None:
            current_class = class_match.group(1)
            class_prefix = ""
            if pending is not None:
                # 类声明前的 @RequestMapping 作为该类的路径前缀，不作为独立路由。
                if pending["kind"] == "Request":
                    class_prefix = str(pending["path"])
                pending = None
            targets.append(
                _make_target(path, "java", "class", current_class, current_class, lineno, [])
            )
            continue
        method_match = _JAVA_METHOD_RE.match(line)
        if method_match is not None:
            # group(1) 是返回类型，group(2) 才是方法名。
            name = method_match.group(2)
            routes: list[dict[str, str]] = []
            if pending is not None:
                routes.append(
                    {
                        "method": str(pending["method"]),
                        "path": _join_route(class_prefix, str(pending["path"])),
                    }
                )
                pending = None
            if current_class is not None:
                targets.append(
                    _make_target(
                        path, "java", "method", f"{current_class}.{name}", name, lineno, routes
                    )
                )
            else:
                targets.append(_make_target(path, "java", "function", name, name, lineno, routes))
    return targets, None


def _analyze_js(
    path: str, text: str, language: str
) -> tuple[list[dict[str, Any]], str | None]:
    module_target = _module_target(path, language)
    targets: list[dict[str, Any]] = [module_target]
    last_target: dict[str, Any] = module_target
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in _JS_CLASS_RE.finditer(line):
            name = match.group(1)
            created = _make_target(path, language, "class", name, name, lineno, [])
            targets.append(created)
            last_target = created
        for pattern in (_JS_FUNCTION_RE, _JS_ARROW_RE):
            for match in pattern.finditer(line):
                name = match.group(1)
                created = _make_target(path, language, "function", name, name, lineno, [])
                targets.append(created)
                last_target = created
        for match in _JS_ROUTE_RE.finditer(line):
            # 路由注册挂在同文件最近一个函数/类目标上；没有函数时挂到文件模块目标。
            last_target["routes"].append(
                {"method": match.group(1).upper(), "path": match.group(2)}
            )
    return targets, None


def _go_receiver_type(receiver: str) -> str:
    tokens = [token for token in str(receiver or "").replace("*", " ").split() if token]
    return tokens[-1] if tokens else ""


def _analyze_go(path: str, text: str) -> tuple[list[dict[str, Any]], str | None]:
    module_target = _module_target(path, "go")
    targets: list[dict[str, Any]] = [module_target]
    last_target: dict[str, Any] = module_target
    for lineno, line in enumerate(text.splitlines(), start=1):
        route_hit = False
        for match in _GO_ROUTE_RE.finditer(line):
            last_target["routes"].append({"method": match.group(1).upper(), "path": match.group(2)})
            route_hit = True
        if not route_hit:
            for match in _GO_HANDLE_RE.finditer(line):
                # HandleFunc 不声明方法，按 GET 记录（保守近似）。
                last_target["routes"].append({"method": "GET", "path": match.group(1)})
        method_match = _GO_METHOD_RE.match(line)
        if method_match is not None:
            name = method_match.group(2)
            receiver_type = _go_receiver_type(method_match.group(1))
            qualified = f"{receiver_type}.{name}" if receiver_type else name
            created = _make_target(path, "go", "method", qualified, name, lineno, [])
            targets.append(created)
            last_target = created
            continue
        func_match = _GO_FUNC_RE.match(line)
        if func_match is not None:
            name = func_match.group(1)
            created = _make_target(path, "go", "function", name, name, lineno, [])
            targets.append(created)
            last_target = created
    return targets, None


def _build_tree(
    file_target_ids: dict[str, list[str]], file_languages: dict[str, str]
) -> list[dict[str, Any]]:
    """按路径构造目录/文件树：目录在前、文件在后，同级按名称升序。"""

    root: dict[str, Any] = {}
    for path in sorted(file_target_ids):
        parts = _normalize_key(path).split("/")
        parts = [part for part in parts if part]
        if not parts:
            continue
        cursor = root
        for part in parts[:-1]:
            node = cursor.get(part)
            if node is None or not node.get("isDir"):
                node = {"isDir": True, "children": {}}
                cursor[part] = node
            cursor = node["children"]
        cursor[parts[-1]] = {
            "isDir": False,
            "path": path,
            "targetIds": list(file_target_ids[path]),
            "language": file_languages.get(path, ""),
        }
    return _render_tree(root, "", 1)


def _render_tree(nodes: dict[str, Any], parent_path: str, depth: int) -> list[dict[str, Any]]:
    rendered: list[dict[str, Any]] = []
    for name in nodes:
        node = nodes[name]
        if node.get("isDir"):
            current_path = f"{parent_path}/{name}" if parent_path else name
            children = [] if depth >= MAX_TREE_DEPTH else _render_tree(node["children"], current_path, depth + 1)
            rendered.append(
                {"type": "dir", "name": name, "path": current_path, "children": children}
            )
        else:
            rendered.append(
                {
                    "type": "file",
                    "name": name,
                    "path": node["path"],
                    "language": node["language"],
                    "targetCount": len(node["targetIds"]),
                    "targetIds": node["targetIds"],
                }
            )
    rendered.sort(key=lambda item: (0 if item["type"] == "dir" else 1, item["name"]))
    return rendered
