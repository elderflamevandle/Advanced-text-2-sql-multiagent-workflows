"""A very small Go-template/Helm subset renderer, used only by tests/deploy.

Why it exists: there is no `helm` binary in this build environment, so the chart in
`deploy/helm/text2sql` cannot be linted or templated by Helm itself. Stripping the Helm
directives and parsing what is left would not catch anything interesting, so this module
interprets the directives the chart actually uses and produces YAML that is then parsed
and asserted on.

What it covers
    {{ ... }} and the whitespace-trim forms {{- ... -}}
    define / template / include, if / else if / else, with, range (over lists and maps,
    with and without `$k, $v :=`), variable assignment, pipelines, parenthesised
    sub-expressions, `.`, `$`, `$var`, dotted paths, string and numeric literals
    the functions this chart uses (see FUNCS below)
    Helm's .Values / .Chart / .Release / .Capabilities / .Template context
    `fail` and `required`, raised as TemplateFail so a test can assert on the message

What it does NOT cover (so a green test here is not a substitute for `helm lint`)
    Helm/Sprig as a whole: only the functions in FUNCS exist, and `toYaml` is PyYAML's
    dump, which is not byte-identical to Helm's
    lookup, .Files, subcharts, dependencies, hooks, tpl, Go's exact numeric semantics
    schema validation (the tests do that separately with jsonschema)
    how the API server would react to the manifests (no OpenAPI validation, no dry run)
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import yaml


class TemplateFail(Exception):
    """A `fail` or `required` call in a template, or a render-time error."""


# --------------------------------------------------------------------------- lexing

_ACTION = re.compile(r"\{\{(-?)(.*?)(-?)\}\}", re.S)


def _lex(text: str):
    """Yield ('text', s) and ('action', s) pieces, applying the - trim markers."""
    pieces: list[list] = []
    pos = 0
    for match in _ACTION.finditer(text):
        literal = text[pos:match.start()]
        if match.group(1) == "-":
            literal = literal.rstrip()
        pieces.append(["text", literal])
        pieces.append(["action", match.group(2).strip()])
        pos = match.end()
        if match.group(3) == "-":
            # Mark that the next literal must be left-stripped.
            pieces.append(["trimnext", ""])
    pieces.append(["text", text[pos:]])
    out = []
    trim = False
    for kind, value in pieces:
        if kind == "trimnext":
            trim = True
            continue
        if kind == "text":
            if trim:
                value = value.lstrip()
                trim = False
            if value:
                out.append(("text", value))
        else:
            out.append(("action", value))
    return out


# --------------------------------------------------------------------------- parsing

class Node:
    pass


class Text(Node):
    def __init__(self, s):
        self.s = s


class Action(Node):
    def __init__(self, src):
        self.src = src


class Assign(Node):
    def __init__(self, name, src):
        self.name, self.src = name, src


class If(Node):
    def __init__(self, branches, otherwise):
        self.branches, self.otherwise = branches, otherwise


class With(Node):
    def __init__(self, src, body, otherwise):
        self.src, self.body, self.otherwise = src, body, otherwise


class Range(Node):
    def __init__(self, keyvar, valvar, src, body, otherwise):
        self.keyvar, self.valvar, self.src = keyvar, valvar, src
        self.body, self.otherwise = body, otherwise


_ASSIGN = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)\s*:=\s*(.+)$", re.S)
_RANGE_VARS = re.compile(
    r"^range\s+\$([A-Za-z_][A-Za-z0-9_]*)\s*(?:,\s*\$([A-Za-z_][A-Za-z0-9_]*)\s*)?:=\s*(.+)$", re.S)


def _parse(pieces, i=0, stop=()):
    body: list[Node] = []
    while i < len(pieces):
        kind, value = pieces[i]
        if kind == "text":
            body.append(Text(value))
            i += 1
            continue
        word = value.split(None, 1)[0] if value else ""
        if word in stop:
            return body, i
        if word == "if":
            branches, otherwise, i = _parse_if(pieces, i)
            body.append(If(branches, otherwise))
            continue
        if word == "with":
            inner, i = _parse(pieces, i + 1, stop=("end", "else"))
            otherwise = []
            if pieces[i][1].split(None, 1)[0] == "else":
                otherwise, i = _parse(pieces, i + 1, stop=("end",))
            body.append(With(value[4:].strip(), inner, otherwise))
            i += 1
            continue
        if word == "range":
            match = _RANGE_VARS.match(value)
            keyvar, valvar, src = (match.group(1), match.group(2), match.group(3)) \
                if match else (None, None, value[5:].strip())
            inner, i = _parse(pieces, i + 1, stop=("end", "else"))
            otherwise = []
            if pieces[i][1].split(None, 1)[0] == "else":
                otherwise, i = _parse(pieces, i + 1, stop=("end",))
            body.append(Range(keyvar, valvar, src, inner, otherwise))
            i += 1
            continue
        if word == "define":
            name = _unquote(value[6:].strip())
            inner, i = _parse(pieces, i + 1, stop=("end",))
            _DEFINES_BUFFER.append((name, inner))
            i += 1
            continue
        if word in ("end", "else"):
            raise TemplateFail(f"unexpected {{{{{value}}}}}")
        match = _ASSIGN.match(value)
        if match:
            body.append(Assign(match.group(1), match.group(2)))
        else:
            body.append(Action(value))
        i += 1
    if stop:
        raise TemplateFail(f"missing {{{{end}}}} (expected one of {stop})")
    return body, i


def _parse_if(pieces, i):
    cond = pieces[i][1][2:].strip()
    branches = []
    while True:
        inner, i = _parse(pieces, i + 1, stop=("end", "else"))
        branches.append((cond, inner))
        directive = pieces[i][1].strip()
        if directive == "end":
            return branches, [], i + 1
        if directive.startswith("else if"):
            cond = directive[7:].strip()
            continue
        if directive.startswith("else"):
            otherwise, i = _parse(pieces, i + 1, stop=("end",))
            return branches, otherwise, i + 1
        raise TemplateFail(f"unexpected {{{{{directive}}}}}")


_DEFINES_BUFFER: list = []


# --------------------------------------------------------------------------- expressions

_TOKEN = re.compile(r"""
      (?P<space>\s+)
    | (?P<str>"(?:[^"\\]|\\.)*"|`[^`]*`)
    | (?P<pipe>\|)
    | (?P<lparen>\()
    | (?P<rparen>\))
    | (?P<var>\$[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*
             |\$(?:\.[A-Za-z_][A-Za-z0-9_]*)+|\$)
    | (?P<path>\.(?:[A-Za-z_][A-Za-z0-9_]*)(?:\.[A-Za-z_][A-Za-z0-9_]*)*|\.)
    | (?P<num>-?\d+(?:\.\d+)?)
    | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
""", re.X)


def _tokenize(src: str):
    tokens, pos = [], 0
    while pos < len(src):
        match = _TOKEN.match(src, pos)
        if match is None:
            raise TemplateFail(f"cannot tokenize {src[pos:]!r} in {src!r}")
        pos = match.end()
        kind = match.lastgroup
        if kind != "space":
            tokens.append((kind, match.group()))
    return tokens


def _unquote(s: str):
    s = s.strip()
    if s.startswith("`"):
        return s[1:-1]
    return json.loads(s) if s.startswith('"') else s


class _Parser:
    def __init__(self, tokens):
        self.tokens, self.i = tokens, 0

    def peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else (None, None)

    def pipeline(self):
        node = self.command()
        while self.peek()[0] == "pipe":
            self.i += 1
            node = ("pipe", node, self.command())
        return node

    def command(self):
        parts = []
        while True:
            kind, value = self.peek()
            if kind in (None, "pipe", "rparen"):
                break
            self.i += 1
            if kind == "lparen":
                parts.append(self.pipeline())
                if self.peek()[0] != "rparen":
                    raise TemplateFail("unbalanced ( in template expression")
                self.i += 1
            elif kind == "str":
                parts.append(("lit", _unquote(value)))
            elif kind == "num":
                parts.append(("lit", float(value) if "." in value else int(value)))
            elif kind == "ident":
                if value == "true":
                    parts.append(("lit", True))
                elif value == "false":
                    parts.append(("lit", False))
                elif value == "nil":
                    parts.append(("lit", None))
                else:
                    parts.append(("ident", value))
            elif kind == "var":
                parts.append(("var", value))
            elif kind == "path":
                parts.append(("path", value))
        if not parts:
            raise TemplateFail("empty template expression")
        return ("call", parts[0], parts[1:]) if len(parts) > 1 else parts[0]


def _parse_expr(src: str):
    parser = _Parser(_tokenize(src))
    node = parser.pipeline()
    if parser.peek()[0] is not None:
        raise TemplateFail(f"trailing tokens in {src!r}")
    return node


# --------------------------------------------------------------------------- evaluation

def truthy(value) -> bool:
    if value is None or value is False:
        return False
    if value is True:
        return True
    if isinstance(value, (int, float)):
        return value != 0
    return len(value) != 0


def _lookup(value, parts):
    for part in parts:
        if value is None:
            return None
        if isinstance(value, dict):
            value = value.get(part)
        else:
            value = getattr(value, part, None)
    return value


class Renderer:
    def __init__(self, defines, context):
        self.defines = defines
        self.context = context

    # -- expressions
    def eval(self, node, env):
        kind = node[0]
        if kind == "lit":
            return node[1]
        if kind == "path":
            if node[1] == ".":
                return env["dot"]
            return _lookup(env["dot"], node[1][1:].split("."))
        if kind == "var":
            name = node[1]
            if name == "$":
                return env["root"]
            if name.startswith("$."):
                return _lookup(env["root"], name[2:].split("."))
            head, _, rest = name[1:].partition(".")
            if head not in env["vars"]:
                raise TemplateFail(f"undefined variable ${head}")
            value = env["vars"][head]
            return _lookup(value, rest.split(".")) if rest else value
        if kind == "ident":
            return self.call(node[1], [], env)
        if kind == "pipe":
            left = self.eval(node[1], env)
            right = node[2]
            if right[0] == "ident":
                return self.call(right[1], [("lit", left)], env)
            if right[0] == "call" and right[1][0] == "ident":
                return self.call(right[1][1], list(right[2]) + [("lit", left)], env)
            raise TemplateFail("the right side of | must be a function")
        if kind == "call":
            head, args = node[1], node[2]
            if head[0] == "ident":
                return self.call(head[1], args, env)
            target = self.eval(head, env)
            if callable(target):
                return target(*[self.eval(a, env) for a in args])
            raise TemplateFail(f"{head} is not a function")
        raise TemplateFail(f"cannot evaluate {node!r}")

    def call(self, name, args, env):
        if name == "include":
            values = [self.eval(a, env) for a in args]
            return self.render_define(values[0], values[1])
        if name == "template":
            values = [self.eval(a, env) for a in args]
            return self.render_define(values[0], values[1])
        if name in FUNCS:
            return FUNCS[name](*[self.eval(a, env) for a in args])
        raise TemplateFail(f"unsupported function {name!r} "
                           f"(helmlite implements only what the chart uses)")

    # -- nodes
    def render(self, nodes, env) -> str:
        out = []
        for node in nodes:
            if isinstance(node, Text):
                out.append(node.s)
            elif isinstance(node, Action):
                value = self.eval(_parse_expr(node.src), env)
                out.append(_stringify(value))
            elif isinstance(node, Assign):
                env["vars"][node.name] = self.eval(_parse_expr(node.src), env)
            elif isinstance(node, If):
                for cond, body in node.branches:
                    if truthy(self.eval(_parse_expr(cond), env)):
                        out.append(self.render(body, env))
                        break
                else:
                    out.append(self.render(node.otherwise, env))
            elif isinstance(node, With):
                value = self.eval(_parse_expr(node.src), env)
                if truthy(value):
                    out.append(self.render(node.body, _child(env, value)))
                else:
                    out.append(self.render(node.otherwise, env))
            elif isinstance(node, Range):
                out.append(self._range(node, env))
            else:
                raise TemplateFail(f"unknown node {node!r}")
        return "".join(out)

    def _range(self, node, env):
        value = self.eval(_parse_expr(node.src), env)
        items: list = []
        if isinstance(value, dict):
            items = [(k, value[k]) for k in sorted(value)]
        elif isinstance(value, (list, tuple)):
            items = list(enumerate(value))
        elif value:
            raise TemplateFail(f"range over a {type(value).__name__}")
        if not items:
            return self.render(node.otherwise, env)
        out = []
        for key, item in items:
            child = _child(env, item)
            if node.keyvar and node.valvar:
                child["vars"][node.keyvar] = key
                child["vars"][node.valvar] = item
            elif node.keyvar:
                child["vars"][node.keyvar] = item
            out.append(self.render(node.body, child))
        return "".join(out)

    def render_define(self, name, dot):
        if name not in self.defines:
            raise TemplateFail(f"no template named {name!r}")
        env = {"dot": dot, "root": self.context, "vars": {}}
        return self.render(self.defines[name], env)


def _child(env, dot):
    return {"dot": dot, "root": env["root"], "vars": dict(env["vars"])}


def _stringify(value) -> str:
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# --------------------------------------------------------------------------- functions

def _go_printf(fmt, *args):
    out, arg_index, i = [], 0, 0
    while i < len(fmt):
        char = fmt[i]
        if char != "%":
            out.append(char)
            i += 1
            continue
        i += 1
        spec = ""
        while i < len(fmt) and fmt[i] in "0123456789.+-# ":
            spec += fmt[i]
            i += 1
        verb = fmt[i]
        i += 1
        if verb == "%":
            out.append("%")
            continue
        value = args[arg_index]
        arg_index += 1
        if verb in ("s", "v"):
            out.append(("%" + spec + "s") % _stringify(value))
        elif verb == "q":
            out.append(json.dumps(_stringify(value)))
        elif verb in ("d", "f"):
            out.append(("%" + spec + verb) % value)
        else:
            raise TemplateFail(f"printf verb %{verb} is not implemented")
    return "".join(out)


def _to_yaml(value):
    return yaml.safe_dump(value, default_flow_style=False, sort_keys=False).rstrip("\n")


def _indent(width, text):
    pad = " " * int(width)
    return "\n".join(pad + line for line in _stringify(text).split("\n"))


def _required(message, value):
    if not truthy(value):
        raise TemplateFail(message)
    return value


def _fail(message):
    raise TemplateFail(_stringify(message))


def _and(*values):
    for value in values:
        if not truthy(value):
            return value
    return values[-1] if values else True


def _or(*values):
    for value in values:
        if truthy(value):
            return value
    return values[-1] if values else False


def _regex_match(pattern, text):
    return re.search(_go_regex(pattern), _stringify(text)) is not None


def _go_regex(pattern: str) -> str:
    return pattern  # the chart's patterns are valid in Python too


FUNCS = {
    "default": lambda *a: a[-1] if truthy(a[-1]) else a[0],
    "quote": lambda v: json.dumps(_stringify(v)),
    "squote": lambda v: "'" + _stringify(v) + "'",
    "toYaml": _to_yaml,
    "toJson": lambda v: json.dumps(v),
    "nindent": lambda n, s: "\n" + _indent(n, s),
    "indent": _indent,
    "printf": _go_printf,
    "print": lambda *a: "".join(_stringify(x) for x in a),
    "trunc": lambda n, s: _stringify(s)[:int(n)] if int(n) >= 0 else _stringify(s)[int(n):],
    "trimSuffix": lambda suffix, s: _stringify(s)[:-len(suffix)]
    if suffix and _stringify(s).endswith(suffix) else _stringify(s),
    "trimPrefix": lambda prefix, s: _stringify(s)[len(prefix):]
    if prefix and _stringify(s).startswith(prefix) else _stringify(s),
    "trim": lambda s: _stringify(s).strip(),
    "replace": lambda old, new, s: _stringify(s).replace(old, new),
    "contains": lambda sub, s: sub in _stringify(s),
    "hasPrefix": lambda prefix, s: _stringify(s).startswith(prefix),
    "lower": lambda s: _stringify(s).lower(),
    "upper": lambda s: _stringify(s).upper(),
    "sha256sum": lambda s: hashlib.sha256(_stringify(s).encode()).hexdigest(),
    "required": _required,
    "fail": _fail,
    "regexMatch": _regex_match,
    "len": lambda v: 0 if v is None else len(v),
    "empty": lambda v: not truthy(v),
    "not": lambda v: not truthy(v),
    "and": _and,
    "or": _or,
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
    "gt": lambda a, b: a > b,
    "lt": lambda a, b: a < b,
    "ge": lambda a, b: a >= b,
    "le": lambda a, b: a <= b,
    "int": lambda v: int(v),
    "int64": lambda v: int(v),
    "toString": _stringify,
    "hasKey": lambda d, k: isinstance(d, dict) and k in d,
    "dict": lambda *a: {a[i]: a[i + 1] for i in range(0, len(a) - 1, 2)},
    "list": lambda *a: list(a),
    "first": lambda v: v[0] if v else None,
    "kindIs": lambda kind, v: _kind_of(v) == kind,
}


def _kind_of(value):
    if value is None:
        return "invalid"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, str):
        return "string"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float64"
    if isinstance(value, dict):
        return "map"
    return "slice"


# --------------------------------------------------------------------------- chart API

class Capabilities:
    def __init__(self, api_versions):
        self.APIVersions = _APIVersions(api_versions)
        self.KubeVersion = {"Version": "v1.29.0", "Major": "1", "Minor": "29"}


class _APIVersions:
    def __init__(self, versions):
        self._versions = set(versions)

    def Has(self, version):
        return version in self._versions


def merge_values(base, overlay):
    """Helm's value merge: maps merge recursively, everything else is replaced."""
    if not isinstance(overlay, dict):
        return overlay
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge_values(out[key], value)
        else:
            out[key] = value
    return out


def _chart_fields(chart: dict) -> dict:
    """Helm exposes Chart.yaml with capitalised field names (.Chart.AppVersion)."""
    special = {"apiVersion": "APIVersion", "appVersion": "AppVersion",
               "kubeVersion": "KubeVersion"}
    return {special.get(k, k[:1].upper() + k[1:]): v for k, v in (chart or {}).items()}


def render_chart(chart_dir, overrides=None, *, release="t2s", namespace="text2sql",
                 api_versions=("v1", "apps/v1", "networking.k8s.io/v1", "policy/v1",
                               "autoscaling/v2")):
    """Render every template of the chart. Returns {template name: rendered text}."""
    chart_dir = Path(chart_dir)
    chart = _chart_fields(yaml.safe_load((chart_dir / "Chart.yaml").read_text()))
    values = yaml.safe_load((chart_dir / "values.yaml").read_text()) or {}
    if overrides:
        values = merge_values(values, overrides)

    context = {
        "Values": values,
        "Chart": chart,
        "Release": {"Name": release, "Namespace": namespace, "Service": "Helm",
                    "IsInstall": True, "IsUpgrade": False, "Revision": 1},
        "Capabilities": Capabilities(api_versions),
        "Template": {"BasePath": f"{chart['Name']}/templates"},
    }

    files = sorted((chart_dir / "templates").glob("*"))
    parsed: dict[str, list] = {}
    defines: dict[str, list] = {}
    global _DEFINES_BUFFER
    for path in files:
        if path.name.startswith(".") or path.is_dir():
            continue
        _DEFINES_BUFFER = []
        body, _ = _parse(_lex(path.read_text()))
        for name, nodes in _DEFINES_BUFFER:
            defines[name] = nodes
        _DEFINES_BUFFER = []
        parsed[f"{chart['Name']}/templates/{path.name}"] = body

    renderer = Renderer(defines, context)
    # Make `include "<chart>/templates/x.yaml"` work (used for the config checksum).
    for name, body in parsed.items():
        defines[name] = body

    rendered = {}
    for name, body in parsed.items():
        if Path(name).name.startswith("_"):
            continue
        env = {"dot": context, "root": context, "vars": {}}
        rendered[name] = renderer.render(body, env)
    return rendered


def documents(rendered):
    """All YAML documents from a render result, keyed by 'Kind/name'."""
    out = {}
    for name, text in rendered.items():
        if Path(name).name == "NOTES.txt":
            continue
        for doc in yaml.safe_load_all(text):
            if not doc:
                continue
            out[f"{doc['kind']}/{doc['metadata']['name']}"] = doc
    return out
