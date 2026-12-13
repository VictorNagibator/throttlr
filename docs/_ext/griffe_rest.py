"""Griffe extension: render the reST markup of throttlr's docstrings as Markdown.

The docstrings follow the Google convention but use a little reST, which reads
well in ``help()`` and IDEs: cross-reference roles (``:class:`~throttlr.Limiter```),
literal blocks introduced by ``::`` and ``.. code-block::`` directives.
mkdocstrings renders docstrings as Markdown, so this extension rewrites those
three constructs once the package is loaded:

* a role becomes an autorefs link, ``[`Limiter`][throttlr.Limiter]``. Short
  targets (``:meth:`enforce```) are resolved the way Sphinx resolves them:
  against the current object, then each enclosing object, then as written,
  which lets the Python inventory resolve ``ValueError`` and friends;
* a literal block or a ``code-block`` becomes a fenced code block.

It is used by ``mkdocs.yml`` only and is not part of the package.
"""

from __future__ import annotations

import ast
import functools
import re
import textwrap

from griffe import Alias, AliasResolutionError, CyclicAliasError, Extension, Module, Object

ROLE = re.compile(r":(?:class|meth|func|attr|data|mod|exc|obj):`(~?)([\w.]+)`")
DIRECTIVE = re.compile(r"^(\s*)\.\. code-block::\s*(\w+)\s*$")


class RestToMarkdown(Extension):
    """Rewrite reST roles and literal blocks in every docstring of a package."""

    def on_package(self, *, pkg: Module, **kwargs: object) -> None:
        """Rewrite the docstrings once the whole package is loaded.

        Args:
            pkg: The loaded package; every target is resolved against it.
            **kwargs: Other hook arguments, unused.
        """
        for obj in _walk(pkg):
            if obj.docstring is not None:
                text = _code_blocks(obj.docstring.value)
                obj.docstring.value = ROLE.sub(functools.partial(_link, obj=obj, pkg=pkg), text)


def _walk(obj: Object) -> list[Object]:
    """Return ``obj`` and every object defined under it, skipping aliases."""
    found = [obj]
    for member in obj.members.values():
        if not isinstance(member, Alias):
            found.extend(_walk(member))
    return found


def _find(pkg: Module, path: str) -> Object | Alias | None:
    """Return the object of ``pkg`` that ``path`` names, aliases included."""
    parts = path.split(".")
    if parts[0] != pkg.name:
        return None
    obj: Object | Alias = pkg
    try:
        for part in parts[1:]:
            obj = obj.members[part]
    except (KeyError, AliasResolutionError, CyclicAliasError):
        return None  # missing, or an alias to another package
    return obj


def _link(match: re.Match[str], *, obj: Object, pkg: Module) -> str:
    """Turn one role into an autorefs link, resolving short targets."""
    short, target = match.group(1), match.group(2)
    text = target.rsplit(".", 1)[-1] if short else target
    scope: Object | None = obj
    while scope is not None:
        found = _find(pkg, f"{scope.path}.{target}")
        if found is not None:
            # An attribute documented only in its class's "Attributes" section
            # gets no heading of its own, so there is nothing to link to.
            if found.is_attribute and found.docstring is None:
                return f"`{text}`"
            return f"[`{text}`][{scope.path}.{target}]"
        scope = scope.parent
    return f"[`{text}`][{target}]"


def _code_blocks(text: str) -> str:
    """Turn ``::`` literal blocks and ``code-block`` directives into fences."""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        directive = DIRECTIVE.match(line)
        if directive:
            indent, lang = directive.group(1), directive.group(2)
        elif line.rstrip().endswith("::"):
            indent = line[: len(line) - len(line.lstrip())]
            lang = ""
            head = line.rstrip()[:-2].rstrip()
            if head:  # "text::" reads "text:"; a lone "::" after text disappears
                out.append(head if line.rstrip().endswith(" ::") else head + ":")
        else:
            out.append(line)
            i += 1
            continue
        i += 1
        body: list[str] = []
        while i < len(lines) and (
            not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > len(indent)
        ):
            body.append(lines[i])
            i += 1
        while body and not body[-1].strip():
            body.pop()
        code = textwrap.dedent("\n".join(body)).strip("\n")
        lang = lang or _guess(code)
        out.append("")
        out.append(f"{indent}```{lang}")
        out.extend(f"{indent}{c}" if c else "" for c in code.splitlines())
        out.append(f"{indent}```")
        out.append("")
    return "\n".join(out)


def _guess(code: str) -> str:
    """Return the language of a literal block: Python if it parses, else text."""
    if code.lstrip().startswith(">>>"):
        return "pycon"
    try:
        ast.parse(code)
    except SyntaxError:
        return "text"
    return "python"
