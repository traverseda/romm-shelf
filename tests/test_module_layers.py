"""The package keeps a layer structure: no module imports its dependent back (#6194c88).

Measured 2026-11-29 with this file's own `targets()` logic, over every module under `src/romm_shelf`:
**127 module-level edges** inside `romm_shelf`, and zero that point back. (An earlier run of this check
counted 44 by reading the imported *symbols* of `from romm_shelf.server import Shelf` instead of the module
named by `node.module`; it passed while a real cycle sat in the tree.)

Some pairs are held apart by imports inside a function or class body instead: **29 of those**, in 10 files
(`patches` 10, `cli` 5, `native` 3, `steam` 3, `emulators` 2, `proton` 2, and one each in `bios`, `execute`,
`packs`, `service`). The pairs they hold apart include `patches <-> emulators`, `execute -> games`,
`steam -> emulators/patches/player`, `native -> proton` and `service -> emulators`. This check looks at
module level only: a lazy import is an acknowledged seam, a top-level one is a cycle. The guard was proved
by injecting `from romm_shelf import server` into `service.py`, watching the test name the cycle, and
reverting it (commit d6f96a3).
"""

import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "romm_shelf"


def _module_names():
    return {p.stem for p in SRC.rglob("*.py") if p.name != "__init__.py"}


def _edges():
    """module -> the romm_shelf modules it imports outside a function or class body."""
    names = _module_names()
    graph = {}

    def targets(node):
        """The sibling modules this statement reaches, whether it names the module or imports from it."""
        found = []
        if isinstance(node, ast.ImportFrom):
            origin = node.module or ""
            if node.level:  # `from . import x`, `from .x import Y`
                found.append(origin.split(".")[0] if origin else "")
                if not origin:
                    found += [a.name for a in node.names]
            elif origin == "romm_shelf":
                found += [a.name for a in node.names]  # `from romm_shelf import server`
            elif origin.startswith("romm_shelf."):
                found.append(origin.split(".")[1])  # `from romm_shelf.server import Shelf`
        elif isinstance(node, ast.Import):
            found += [a.name.split(".")[1] for a in node.names if a.name.startswith("romm_shelf.")]
        return [t for t in found if t in names and t != me]

    def walk(node, inside_body):
        for child in ast.iter_child_nodes(node):
            if inside_body:
                pass  # a lazy import is a seam, not an edge
            else:
                graph[me].update(targets(child))
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk(child, True)
            elif isinstance(child, (ast.If, ast.Try, ast.For, ast.While, ast.With)):
                walk(child, inside_body)  # still top level

    for path in SRC.rglob("*.py"):
        if path.name == "__init__.py":
            continue
        me = path.stem
        graph.setdefault(me, set())
        walk(ast.parse(path.read_text()), False)
    return graph


def test_no_module_import_cycle():
    graph = _edges()
    assert graph, f"found no modules under {SRC}"
    stack, seen, on_stack = [], set(), set()

    def visit(node):
        on_stack.add(node)
        for dep in graph.get(node, ()):
            if dep in on_stack:
                yield [*stack, node, dep]
            elif dep not in seen:
                seen.add(dep)
                stack.append(dep)
                yield from visit(dep)
                stack.pop()
        on_stack.discard(node)

    cycles = []
    for start in sorted(graph):
        seen.add(start)
        cycles.extend(visit(start))
    assert not cycles, f"module-level import cycle: {cycles[0]}"
