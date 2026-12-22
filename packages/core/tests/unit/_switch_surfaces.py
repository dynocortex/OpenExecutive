"""What a person or the Executive can reach, listed from the code: the switch
test's half that reads the code (``test_switch_list.py`` holds the rules).

Seven kinds of item, each a string:

- ``route:METHOD /path``, every API route (the ``/fixtures`` ones included);
- ``tool:name``, every chat tool with a handler (a ``*_TOOL_HANDLERS`` map);
- ``mcp:name``, every tool of Open Executive's own MCP server;
- ``kind:name``, every scheduled kind the scheduler runs by name;
- ``loop:name``, every task the API's lifespan starts;
- ``sweep:name``, every job the scheduler's loop runs on its own clock;
- ``page:/path``, every page of the web app.

``Code`` answers whether a function, or what it calls, reads a name: used to
check that a switch is read on the way into a feature, on the server."""
from __future__ import annotations

import ast
import importlib
import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2] / "openexecutive"
UI_APP = Path(__file__).resolve().parents[3] / "ui" / "src" / "app"

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)
# Names too common to follow by name alone: a call to one of these is not
# taken as a call to every function of ours with that name.
_COMMON = frozenset({
    "add", "all", "any", "append", "call", "cancel", "check", "clear", "close", "copy", "count",
    "create", "delete", "dict", "encode", "end", "execute", "extend", "filter", "format", "get",
    "handle", "index", "info", "items", "join", "keys", "len", "list", "load", "lower", "map",
    "match", "pop", "post", "put", "read", "record", "replace", "reply", "resolve", "run", "save",
    "search", "send", "set", "sort", "split", "start", "stop", "strip", "submit", "text", "update",
    "upper", "values", "warning", "write",
})


@dataclass
class Entry:
    """Where an item starts on the server: the functions it runs first, and
    the ``if`` tests that decide whether it starts at all (a loop's)."""

    functions: list[ast.AST] = field(default_factory=list)
    guards: list[ast.expr] = field(default_factory=list)


def _module_name(path: Path) -> str:
    rel = path.relative_to(ROOT.parent).with_suffix("")
    return ".".join(rel.parts).removesuffix(".__init__")


class Code:
    """Every function under ``openexecutive/``, and what each calls: a name
    is followed where its module's imports (or its own class, for
    ``self.x``) say it leads, or to the one function of ours with that name."""

    def __init__(self) -> None:
        self.trees: dict[str, ast.Module] = {}
        self.by_name: dict[str, list[ast.AST]] = defaultdict(list)
        self.by_key: dict[str, ast.AST] = {}
        self._where: dict[int, tuple[str, str | None]] = {}
        self._paths: dict[str, str] = {}
        self._imports: dict[str, dict[str, tuple[str, str | None]]] = {}
        self._mentions: dict[int, set[str]] = {}
        self._calls: dict[int, list[ast.AST]] = {}
        for path in sorted(ROOT.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            self.trees[rel] = tree
            self._paths[_module_name(path)] = rel
            imports: dict[str, tuple[str, str | None]] = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    imports.update({a.asname or a.name: (node.module, a.name) for a in node.names})
                elif isinstance(node, ast.Import):
                    imports.update({(a.asname or a.name).split(".")[0]: (a.name, None) for a in node.names})
            self._imports[rel] = imports
            for node in tree.body:
                if isinstance(node, _DEFS):
                    self._add(rel, None, node)
                elif isinstance(node, ast.ClassDef):
                    for method in (n for n in node.body if isinstance(n, _DEFS)):
                        self._add(rel, node.name, method)

    def _add(self, rel: str, cls: str | None, node: ast.AST) -> None:
        name = node.name  # type: ignore[attr-defined]
        self.by_name[name].append(node)
        self.by_key[f"{rel}::{cls}.{name}" if cls else f"{rel}::{name}"] = node
        self._where[id(node)] = (rel, cls)

    def place(self, node: ast.AST, rel: str, cls: str | None = None) -> None:
        """Say which module a piece of code (not a whole function) is from."""
        self._where[id(node)] = (rel, cls)

    @staticmethod
    def names(node: ast.AST) -> set[str]:
        """Each name, attribute and string a piece of code mentions."""
        out: set[str] = set()
        for n in ast.walk(node):
            if isinstance(n, ast.Name):
                out.add(n.id)
            elif isinstance(n, ast.Attribute):
                out.add(n.attr)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                out.add(n.value)
        return out

    def _in_module(self, module: str, name: str, hops: int = 0) -> ast.AST | None:
        rel = self._paths.get(module)
        if rel is None:
            return None
        node = self.by_key.get(f"{rel}::{name}")
        if node is None and hops < 4 and name in self._imports[rel]:
            source, attr = self._imports[rel][name]
            if attr is not None:
                return self._in_module(source, attr, hops + 1)
        return node

    def _unique(self, name: str) -> ast.AST | None:
        found = self.by_name.get(name, [])
        return found[0] if len(found) == 1 and name not in _COMMON else None

    def calls(self, node: ast.AST, rel: str | None, cls: str | None) -> list[ast.AST]:
        """The functions of ours ``node`` refers to."""
        imports = self._imports.get(rel, {}) if rel else {}
        out: list[ast.AST] = []
        for n in ast.walk(node):
            target: ast.AST | None = None
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                if rel and f"{rel}::{n.id}" in self.by_key:
                    target = self.by_key[f"{rel}::{n.id}"]
                elif n.id in imports and imports[n.id][1] is not None:
                    target = self._in_module(*imports[n.id])  # type: ignore[arg-type]
            elif isinstance(n, ast.Attribute):
                base = n.value.id if isinstance(n.value, ast.Name) else None
                if base in ("self", "cls") and rel and cls:
                    target = self.by_key.get(f"{rel}::{cls}.{n.attr}")
                elif base is not None and rel and f"{rel}::{base}.{n.attr}" in self.by_key:
                    # A class of this module: ``ReviewSettings.load()``.
                    target = self.by_key[f"{rel}::{base}.{n.attr}"]
                elif base in imports and imports[base][1] is not None and self._in_module(
                    imports[base][0], f"{imports[base][1]}.{n.attr}"
                ):
                    # An imported class: ``from x import Cls``, ``Cls.load()``.
                    target = self._in_module(imports[base][0], f"{imports[base][1]}.{n.attr}")
                elif base in imports:
                    module, attr = imports[base]
                    dotted = module if attr is None else f"{module}.{attr}"
                    target = self._in_module(dotted, n.attr)
                if target is None and base not in imports:
                    target = self._unique(n.attr)
            if target is not None:
                out.append(target)
        return out

    def within(self, start: Iterable[ast.AST], depth: int = 3) -> set[str]:
        """Every name ``start`` mentions, and the functions it calls
        (``depth`` calls deep)."""
        seen: set[int] = set()
        found: set[str] = set()
        frontier = [(node, *self._where.get(id(node), (None, None))) for node in start]
        for _ in range(depth + 1):
            following: list[tuple[ast.AST, str | None, str | None]] = []
            for node, rel, cls in frontier:
                if id(node) in seen:
                    continue
                seen.add(id(node))
                if id(node) not in self._mentions:
                    self._mentions[id(node)] = self.names(node)
                    self._calls[id(node)] = self.calls(node, rel, cls)
                found |= self._mentions[id(node)]
                following.extend((t, *self._where[id(t)]) for t in self._calls[id(node)])
            frontier = following
        return found


def _function_node(code: Code, fn: Callable[..., Any]) -> ast.AST | None:
    fn = getattr(fn, "__wrapped__", fn)
    module = getattr(fn, "__module__", "") or ""
    if not module.startswith("openexecutive."):
        return None
    rel = module.removeprefix("openexecutive.").replace(".", "/")
    for candidate in (f"{rel}.py", f"{rel}/__init__.py"):
        node = code.by_key.get(f"{candidate}::{fn.__qualname__}")
        if node is not None:
            return node
    return None


def routes(code: Code) -> dict[str, Entry]:
    """Every route of the app, ``/fixtures`` included."""
    from fastapi.routing import APIRoute

    from openexecutive.api.main import create_app

    out: dict[str, Entry] = {}
    for route in create_app().routes:
        if not isinstance(route, APIRoute):
            continue
        functions: list[ast.AST] = []
        pending = [route.dependant]
        calls: list[Callable[..., Any]] = [route.endpoint]
        while pending:
            dependant = pending.pop()
            for dep in dependant.dependencies:
                if dep.call is not None:
                    calls.append(dep.call)
                pending.append(dep)
        for call in calls:
            node = _function_node(code, call)
            if node is not None:
                functions.append(node)
        for method in sorted(route.methods):
            out[f"route:{method} {route.path}"] = Entry(functions=functions)
    return out


def tools(code: Code) -> dict[str, Entry]:
    """Every chat tool a ``*_TOOL_HANDLERS`` map names, with its handler."""
    out: dict[str, Entry] = {}
    for rel, tree in code.trees.items():
        maps = [
            target.id
            for node in tree.body
            if isinstance(node, (ast.Assign, ast.AnnAssign))
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name) and target.id.endswith("_TOOL_HANDLERS")
        ]
        if not maps:
            continue
        module = importlib.import_module("openexecutive." + rel.removesuffix(".py").replace("/", "."))
        for name in maps:
            for tool, handler in getattr(module, name).items():
                node = _function_node(code, handler)
                out[f"tool:{tool}"] = Entry(functions=[node] if node is not None else [])
    return out


def extension_tools(code: Code) -> dict[str, Entry]:
    """Every chat tool an extension module registers (``register_tool``),
    with its handler and its ``offered``. Each module's ``register()`` runs
    against an empty registry, which is put back after."""
    from openexecutive.orchestrator import extensions

    out: dict[str, Entry] = {}
    for rel, tree in code.trees.items():
        registers = any(
            isinstance(n, _DEFS) and n.name == "register" and "register_tool" in Code.names(n)
            for n in tree.body
        )
        if not registers:
            continue
        module = importlib.import_module("openexecutive." + rel.removesuffix(".py").replace("/", "."))
        saved = dict(extensions._tools)
        extensions._tools.clear()
        try:
            module.register()
            registered = dict(extensions._tools)
        finally:
            extensions._tools.clear()
            extensions._tools.update(saved)
        for name, tool in registered.items():
            nodes = [_function_node(code, f) for f in (tool.handler, tool.offered) if f is not None]
            out[f"tool:{name}"] = Entry(functions=[n for n in nodes if n is not None])
    return out


def mcp_tools(code: Code) -> dict[str, Entry]:
    """Every tool of Open Executive's own MCP server (``@mcp.tool``)."""
    tree = code.trees["mcp_server/server.py"]
    return {
        f"mcp:{node.name}": Entry(functions=[node])
        for node in tree.body
        if isinstance(node, _DEFS)
        and any("mcp.tool" in ast.unparse(d) for d in node.decorator_list)
    }


def kinds(code: Code) -> dict[str, Entry]:
    """Every kind ``scheduler/runner.py`` runs by name, with the code under
    its ``if action.kind ...`` (the recurring kinds run through the brief's
    branch, so they share it)."""
    runner = importlib.import_module("openexecutive.scheduler.runner")
    out: dict[str, Entry] = {}

    def value(expr: ast.expr) -> list[str]:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return [expr.value]
        if isinstance(expr, ast.Name):
            found = getattr(runner, expr.id)
            return [found] if isinstance(found, str) else [str(k) for k in found]
        return []

    for node in ast.walk(code.trees["scheduler/runner.py"]):
        if not isinstance(node, ast.If):
            continue
        tests = [node.test.values[0]] if isinstance(node.test, ast.BoolOp) else [node.test]
        for test in tests:
            if (
                isinstance(test, ast.Compare)
                and ast.unparse(test.left) == "action.kind"
                and isinstance(test.ops[0], (ast.Eq, ast.In))
            ):
                body = ast.Module(body=node.body, type_ignores=[])
                code.place(body, "scheduler/runner.py")
                for kind in value(test.comparators[0]):
                    entry = out.setdefault(f"kind:{kind}", Entry())
                    entry.functions.append(body)
                    entry.guards.append(node.test)
    for kind in runner._RECURRING_KIND_ENV:
        out.setdefault(f"kind:{kind}", Entry())
    return out


def loops(code: Code) -> dict[str, Entry]:
    """Every task the API's lifespan starts (``asyncio.create_task`` or a
    ``start_*`` helper), with the ``if`` tests around the start."""
    tree = code.trees["api/main.py"]
    lifespan = next(n for n in ast.walk(tree) if isinstance(n, _DEFS) and n.name == "lifespan")
    out: dict[str, Entry] = {}

    def walk(node: ast.AST, guards: list[ast.expr]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If):
                walk(ast.Module(body=child.body, type_ignores=[]), [*guards, child.test])
                walk(ast.Module(body=child.orelse, type_ignores=[]), guards)
                continue
            if isinstance(child, ast.Call):
                func = ast.unparse(child.func)
                started: ast.expr | None = None
                if func.endswith("create_task") and child.args:
                    started = child.args[0]
                    if isinstance(started, ast.Call):
                        started = started.func
                elif re.search(r"(^|\.)_?start_\w+$", func):
                    started = child.func
                if started is not None:
                    dotted = ast.unparse(started).split(".")
                    name = dotted[-1]
                    # ``bot.start``: a common method's name says nothing alone.
                    label = ".".join(dotted[-2:]) if name in _COMMON else name
                    entry = out.setdefault(f"loop:{label}", Entry())
                    entry.guards.extend(guards)
                    entry.functions.extend(code.by_name.get(name, ()) if name not in _COMMON else ())
            walk(child, guards)

    walk(lifespan, [])
    return out


def sweeps(code: Code) -> dict[str, Entry]:
    """Every job the scheduler's loop runs on its own clock rather than as a
    queued kind: each ``with _sweep("label")`` block and each ``_maybe_*``
    call in ``run_scheduler``, with the ``if`` tests around it."""
    rel = "scheduler/runner.py"
    tree = code.trees[rel]
    run = next(n for n in ast.walk(tree) if isinstance(n, _DEFS) and n.name == "run_scheduler")
    out: dict[str, Entry] = {}

    def add(label: str, body: ast.AST, guards: list[ast.expr]) -> None:
        code.place(body, rel)
        entry = out.setdefault(f"sweep:{label}", Entry())
        entry.functions.append(body)
        entry.guards.extend(guards)

    def walk(node: ast.AST, guards: list[ast.expr]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If):
                walk(ast.Module(body=child.body, type_ignores=[]), [*guards, child.test])
                walk(ast.Module(body=child.orelse, type_ignores=[]), guards)
                continue
            if isinstance(child, (ast.With, ast.AsyncWith)):
                labels = [
                    item.context_expr.args[0].value
                    for item in child.items
                    if isinstance(item.context_expr, ast.Call)
                    and ast.unparse(item.context_expr.func) == "_sweep"
                    and item.context_expr.args
                    and isinstance(item.context_expr.args[0], ast.Constant)
                ]
                if labels:
                    for label in labels:
                        add(str(label), ast.Module(body=child.body, type_ignores=[]), guards)
                    continue
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                name = child.func.id
                if name.startswith("_maybe_"):
                    add(name.removeprefix("_maybe_").replace("_", "-"), child, guards)
            walk(child, guards)

    walk(run, [])
    return out


def pages() -> dict[str, Entry]:
    """Every page of the web app, by its URL (route groups left out)."""
    out: dict[str, Entry] = {}
    for page in sorted(UI_APP.rglob("page.tsx")):
        parts = [p for p in page.parent.relative_to(UI_APP).parts if not p.startswith("(")]
        out["page:/" + "/".join(parts)] = Entry()
    return out


def everything(code: Code) -> dict[str, Entry]:
    return {
        **routes(code), **tools(code), **extension_tools(code), **mcp_tools(code),
        **kinds(code), **loops(code), **sweeps(code), **pages(),
    }
