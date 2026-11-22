#!/usr/bin/env python3
"""Check that a range of commits only moved Python definitions between modules.

The backend split (docs/design/backend-split-plan.md) must be mechanically
verifiable: a moved function keeps its AST, and the only allowed differences
are name references that had to change because the code now lives in another
module. For two git revisions this tool lists, for every top-level function,
class, method and module constant under the scanned directories:

- where each moved definition went, and whether its AST is identical;
- AST differences, split into "only renames from the mapping" and "other
  changes". A difference counts as a rename only when applying the mapping to
  the old AST gives exactly the new AST *and* every rewritten name provably
  refers to the same definition (resolved through both revisions' imports);
- definitions that disappeared and new definitions;
- top-level statements, comments and imports that changed.

Every free global name of a compared definition is also resolved in its old
and new module: a moved function whose new module lacks an import, or where a
name now means something else, is reported as an other change.

Exit status: 0 when nothing is left unexplained, 1 otherwise, 2 on bad usage.
Standard library only (ast, symtable, tokenize); Python 3.9.

    tools/verify_move.py tatai-v1..HEAD
    tools/verify_move.py --map docs/design/backend-split-map.json OLD NEW
    tools/verify_move.py --fragment-params HEAD server:launch_cli_followup_spec "provider == 'codex'"
"""
import argparse
import ast
import builtins
from collections import Counter
import copy
import difflib
import io
import json
import os
from pathlib import Path
import subprocess
import symtable
import sys
import tokenize

WORKTREE = 'WORKTREE'
DEFAULT_ROOTS = ('scripts', 'tatai')
DEFAULT_MAP = 'docs/design/backend-split-map.json'
# Module globals whose value depends on the module a definition lives in.
MODULE_DUNDERS = frozenset({'__file__', '__name__', '__spec__', '__loader__', '__package__',
                            '__path__', '__cached__', '__builtins__', '__doc__'})
KIND_LABELS = {'function': '函数', 'class': '类', 'method': '方法', 'constant': '常量'}
STATUS_LABELS = {'identical': '相同', 'renamed': '改名', 'other': '其他', 'explained': '已解释'}


# -- sources -------------------------------------------------------------------

def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True).stdout


def read_sources(repo, rev, roots=DEFAULT_ROOTS):
    """{repo-relative path: source} of the .py files under `roots` at `rev`."""
    sources = {}
    if rev == WORKTREE:
        for root in roots:
            for path in sorted((Path(repo) / root).rglob('*.py')):
                if '__pycache__' not in path.parts:
                    sources[path.relative_to(repo).as_posix()] = path.read_text(encoding='utf-8')
        return sources
    listing = _git(repo, 'ls-tree', '-r', '-z', '--name-only', rev, '--', *roots).decode()
    for name in sorted(filter(None, listing.split('\0'))):
        if name.endswith('.py'):
            sources[name] = _git(repo, 'show', f'{rev}:{name}').decode('utf-8')
    return sources


def module_name(path):
    """Import name of a scanned file: scripts/ holds flat modules imported by bare name."""
    parts = path[:-3].split('/')
    if parts[0] == 'scripts':
        parts = parts[1:]
    if parts[-1] == '__init__':
        parts = parts[:-1]
    return '.'.join(parts)


# -- per-module model ----------------------------------------------------------

class Definition:
    def __init__(self, module, qualname, kind, node, compare, span, excluded=()):
        self.module = module
        self.qualname = qualname
        self.kind = kind
        self.node = node
        self.compare = compare  # what is compared: function, class shell or constant assignment
        self.span = span
        self.excluded = list(excluded)  # line spans of nested definitions (class shells)

    @property
    def key(self):
        return f'{self.module.name}:{self.qualname}'

    def comments(self):
        start, end = self.span
        return [text for line, text in self.module.comments
                if start <= line <= end and not any(a <= line <= b for a, b in self.excluded)]


def _span(node):
    start = min([node.lineno] + [item.lineno for item in getattr(node, 'decorator_list', [])])
    return start, node.end_lineno


def _target_names(target):
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for item in target.elts for name in _target_names(item)]
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    return []


def _placeholder(text, node):
    """Stands for a nested definition inside a class shell: keeps the members' order, and binds the
    name in the class scope like the definition does (`start = run` in a class body stays local)."""
    target = ast.copy_location(ast.Name(id=node.name, ctx=ast.Store()), node)
    value = ast.copy_location(ast.Constant(value=text), node)
    return ast.copy_location(ast.Assign(targets=[target], value=value, type_comment=None), node)


def _comments(source):
    found = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                found.append((token.start[0], token.string))
    except (tokenize.TokenError, IndentationError):
        pass
    return found


class Module:
    def __init__(self, path, source):
        self.path = path
        self.name = module_name(path)
        self.is_package = path.endswith('/__init__.py')
        self.source = source
        self.tree = ast.parse(source, filename=path)
        self.comments = _comments(source)
        self.defs = {}
        self.bindings = {}
        self.stars = []
        self.statements = []
        self.imports = []
        self._collect()

    def _base(self, node):
        if not node.level:
            return node.module
        package = self.name if self.is_package else self.name.rpartition('.')[0]
        for _ in range(node.level - 1):
            package = package.rpartition('.')[0]
        return package + ('.' + node.module if node.module else '') if package else node.module

    def _bind_block(self, body):
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.bindings[stmt.name] = ('def', self.name, stmt.name)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for name in _target_names(target):
                        self.bindings[name] = ('def', self.name, name)
            elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
                for name in _target_names(stmt.target):
                    self.bindings[name] = ('def', self.name, name)
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.asname:
                        self.bindings[alias.asname] = ('module', alias.name)
                    else:
                        head = alias.name.split('.')[0]
                        self.bindings[head] = ('module', head)
            elif isinstance(stmt, ast.ImportFrom):
                base = self._base(stmt)
                for alias in stmt.names:
                    if alias.name == '*':
                        self.stars.append(base)
                    else:
                        self.bindings[alias.asname or alias.name] = ('from', base, alias.name)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                for name in _target_names(stmt.target):
                    self.bindings[name] = ('def', self.name, name)
                self._bind_block(stmt.body + stmt.orelse)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if item.optional_vars is not None:
                        for name in _target_names(item.optional_vars):
                            self.bindings[name] = ('def', self.name, name)
                self._bind_block(stmt.body)
            elif isinstance(stmt, (ast.If, ast.While)):
                self._bind_block(stmt.body + stmt.orelse)
            elif isinstance(stmt, ast.Try):
                self._bind_block(stmt.body)
                for handler in stmt.handlers:
                    if handler.name:
                        self.bindings[handler.name] = ('def', self.name, handler.name)
                    self._bind_block(handler.body)
                self._bind_block(stmt.orelse + stmt.finalbody)

    def _add(self, definition):
        self.defs[definition.qualname] = definition

    def _add_class(self, node, prefix):
        qualname = prefix + node.name
        shell = copy.copy(node)
        shell.body = []
        nested = []
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._add(Definition(self, f'{qualname}.{child.name}', 'method', child, child, _span(child)))
                shell.body.append(_placeholder(f'<method {child.name}>', child))
                nested.append(_span(child))
            elif isinstance(child, ast.ClassDef):
                self._add_class(child, qualname + '.')
                shell.body.append(_placeholder(f'<class {child.name}>', child))
                nested.append(_span(child))
            else:
                shell.body.append(child)
        self._add(Definition(self, qualname, 'class', node, shell, _span(node), nested))

    def _collect(self):
        self._bind_block(self.tree.body)
        for node in ast.walk(self.tree):  # `global X` assignments inside functions bind module names too
            if isinstance(node, ast.Global):
                for name in node.names:
                    self.bindings.setdefault(name, ('def', self.name, name))
        for index, stmt in enumerate(self.tree.body):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._add(Definition(self, stmt.name, 'function', stmt, stmt, _span(stmt)))
            elif isinstance(stmt, ast.ClassDef):
                self._add_class(stmt, '')
            elif isinstance(stmt, ast.Assign) and all(isinstance(t, ast.Name) for t in stmt.targets):
                for target in stmt.targets:
                    compare = ast.copy_location(ast.Assign(targets=[ast.copy_location(
                        ast.Name(id=target.id, ctx=ast.Store()), target)], value=stmt.value, type_comment=None), stmt)
                    self._add(Definition(self, target.id, 'constant', stmt, compare, _span(stmt)))
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                self._add(Definition(self, stmt.target.id, 'constant', stmt, stmt, _span(stmt)))
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                self.imports.append(ast.unparse(stmt))
            elif (index == 0 and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)):
                continue  # module docstring
            else:
                self.statements.append(stmt)


class Revision:
    def __init__(self, label, sources):
        self.label = label
        self.modules = {}
        self.errors = []
        for path, source in sources.items():
            try:
                module = Module(path, source)
            except SyntaxError as exc:
                self.errors.append(f'{path}: {exc}')
                continue
            self.modules[module.name] = module

    def resolve(self, origin, depth=0):
        """Follow `from m import n` chains to the defining module when it is scanned."""
        if origin is None or origin[0] != 'from' or depth > 20:
            return origin
        _, base, name = origin
        module = self.modules.get(base)
        if module is None:
            if f'{base}.{name}' in self.modules:
                return ('module', f'{base}.{name}')
            return ('ext', base, name)
        if name in module.bindings:
            return self.resolve(module.bindings[name], depth + 1)
        if f'{base}.{name}' in self.modules:
            return ('module', f'{base}.{name}')
        for star in module.stars:
            found = self.resolve(('from', star, name), depth + 1)
            if found and found[0] != 'missing':
                return found
        return ('missing', base, name)

    def lookup(self, module, name):
        """What a module-level name means in `module`, or None when it is not bound there."""
        origin = module.bindings.get(name)
        return self.resolve(origin) if origin is not None else None

    def expr_origin(self, module, node):
        """Origin of a dotted name expression (`x`, `mod.attr`) read in `module`."""
        parts = _dotted(node)
        if parts is None:
            return None
        origin = self.lookup(module, parts[0])
        for attr in parts[1:]:
            if origin is None or origin[0] != 'module':
                return None
            origin = self.resolve(('from', origin[1], attr))
        return origin

    def constant_value(self, origin):
        if not origin or origin[0] != 'def':
            return None
        module = self.modules.get(origin[1])
        definition = module.defs.get(origin[2]) if module else None
        if definition is None or definition.kind != 'constant' or definition.node.value is None:
            return None
        try:
            return (ast.literal_eval(definition.node.value),)
        except ValueError:
            return None


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return parts[::-1]


def _dump(node):
    if isinstance(node, list):
        return '\n'.join(ast.dump(item, include_attributes=False) for item in node)
    return ast.dump(node, include_attributes=False)


def _unparse(node):
    if isinstance(node, list):
        return '\n'.join(ast.unparse(item) for item in node)
    return ast.unparse(node)


def _fragment_function(statements):
    arguments = ast.arguments(posonlyargs=[], args=[], vararg=None, kwonlyargs=[], kw_defaults=[],
                              kwarg=None, defaults=[])
    function = ast.FunctionDef(name='__fragment__', args=arguments, body=statements, decorator_list=[],
                               returns=None, type_comment=None)
    return ast.fix_missing_locations(ast.copy_location(function, statements[0]) if statements else function)


def free_globals(node):
    """Module-level names a definition (or a list of statements) reads or writes."""
    if isinstance(node, list):
        node = _fragment_function(node)
    table = symtable.symtable(ast.unparse(node), '<verify_move>', 'exec')
    names = {symbol.get_name() for symbol in table.get_symbols()
             if symbol.is_referenced() and not symbol.is_assigned() and not symbol.is_imported()}
    pending = list(table.get_children())
    while pending:
        child = pending.pop()
        pending.extend(child.get_children())
        for symbol in child.get_symbols():
            if symbol.is_global() and (symbol.is_referenced() or symbol.is_assigned()):
                names.add(symbol.get_name())
    names.discard('__class__')  # implicit cell of zero-argument super()
    names.discard('__fragment__')
    return names


def bound_names(node):
    """Names bound inside any function, lambda, comprehension or class scope of a definition.

    A rename target such as `paths.DATA_DIR` is wrong there when `paths` is one of
    them: the local (a parameter `paths`, say) shadows the module.
    """
    if isinstance(node, list):
        node = _fragment_function(node)
    table = symtable.symtable(ast.unparse(node), '<verify_move>', 'exec')
    names = set()
    pending = list(table.get_children())
    while pending:
        child = pending.pop()
        pending.extend(child.get_children())
        for symbol in child.get_symbols():
            if (symbol.is_local() or symbol.is_parameter()) and not symbol.is_global():
                names.add(symbol.get_name())
    return names


def function_locals(node):
    table = symtable.symtable(ast.unparse(node), '<verify_move>', 'exec').get_children()[0]
    return {symbol.get_name() for symbol in table.get_symbols() if symbol.is_local() or symbol.is_parameter()}


# -- mapping -------------------------------------------------------------------

class Mapping:
    """Allowed renames, recorded moves and explanations (see the plan's appendix)."""

    def __init__(self, data=None):
        data = data or {}
        self.names = {}  # 'X' or 'a.b' -> [(target node, target text, where)], scoped rules first
        self.literals = []
        self.labels = []
        for rule in data.get('rules', []):
            target = ast.parse(rule['to'], mode='eval').body
            where = set(rule['where']) if rule.get('where') else None
            if 'literal' in rule:
                self.literals.append((rule['literal'], target, where, rule['to']))
                self.labels.append(f"{rule['literal']!r} → {rule['to']}")
            else:
                self.names.setdefault(rule['from'], []).append((target, rule['to'], where))
                self.names[rule['from']].sort(key=lambda item: item[2] is None)
                self.labels.append(f"{rule['from']} → {rule['to']}")
        self.moves = dict(data.get('moves', {}))
        self.module_moves = dict(data.get('module_moves', {}))
        self.fragments = list(data.get('fragments', []))
        self.explained = list(data.get('explained', []))

    def name_rule(self, name, location):
        """The rule for `name` at a new location ('module:qualname'): a scoped one first."""
        module = location.split(':', 1)[0]
        for target, text, where in self.names.get(name, ()):
            if where is None or location in where or module in where:
                return target, text
        return None

    def explanation(self, kind, **fields):
        for entry in self.explained:
            if kind == 'def' and entry.get('def') and entry['def'] in (fields.get('old'), fields.get('new')):
                return entry['reason']
            if (kind == 'statement' and entry.get('statement') == fields['module']
                    and entry.get('contains', '') in fields['text']):
                return entry['reason']
            if kind == 'comment' and entry.get('comment') == fields['text']:
                return entry['reason']
        return None


# -- comparison ----------------------------------------------------------------

class Context:
    def __init__(self, old, new, mapping):
        self.old = old
        self.new = new
        self.mapping = mapping
        self.moves = {}  # (old module, top-level name) -> (new module, name)
        self.rule_uses = Counter()

    def canon_old(self, origin):
        if origin is None:
            return None
        if origin[0] == 'def':
            module = self.mapping.module_moves.get(origin[1], origin[1])
            return ('def',) + self.moves.get((origin[1], origin[2]), (module, origin[2]))
        if origin[0] == 'module':
            return ('module', self.mapping.module_moves.get(origin[1], origin[1]))
        if origin[0] in ('ext', 'missing'):
            return (origin[0], self.mapping.module_moves.get(origin[1], origin[1]), origin[2])
        return origin

    def same_reference(self, old_module, old_node, new_module, new_node):
        before = self.canon_old(self.old.expr_origin(old_module, old_node))
        after = self.new.expr_origin(new_module, new_node)
        return before is not None and before[0] != 'missing' and before == after


class _Rewriter(ast.NodeTransformer):
    """Apply the mapping to an old AST, only where the rename keeps the same referent."""

    def __init__(self, ctx, old_module, new_module, location, globals_old, shadowed=()):
        self.ctx = ctx
        self.old_module = old_module
        self.new_module = new_module
        self.location = location
        self.globals_old = globals_old
        self.shadowed = set(shadowed)  # names bound locally in the new code
        self.applied = Counter()
        self.rejected = Counter()
        self.introduced = set()

    def _replace(self, node, target, label):
        root = _dotted(_unwrap(target)[0])[0]
        if root in self.shadowed:
            self.rejected[f'{label}（{root} 在这里是局部变量）'] += 1
            return node
        if self.ctx.same_reference(self.old_module, node, self.new_module, target):
            self.applied[label] += 1
            self.introduced.add(root)
            return ast.copy_location(copy.deepcopy(target), node)
        self.rejected[label] += 1
        return node

    def visit_Name(self, node):
        rule = self.ctx.mapping.name_rule(node.id, self.location)
        if rule and isinstance(node.ctx, ast.Load) and node.id in self.globals_old:
            return self._replace(node, rule[0], f'{node.id} → {rule[1]}')
        return node

    def visit_Attribute(self, node):
        parts = _dotted(node)
        if parts and isinstance(node.ctx, ast.Load) and parts[0] in self.globals_old:
            rule = self.ctx.mapping.name_rule('.'.join(parts), self.location)
            if rule:
                return self._replace(node, rule[0], f"{'.'.join(parts)} → {rule[1]}")
        return self.generic_visit(node)

    def visit_Import(self, node):
        """`import old [as a]` of a moved module -> `from parent import leaf as (a or old)`."""
        moves = self.ctx.mapping.module_moves
        if len(node.names) == 1 and node.names[0].name in moves:
            alias = node.names[0]
            parent, _, leaf = moves[alias.name].rpartition('.')
            self.applied[f'import {alias.name} → {moves[alias.name]}'] += 1
            replacement = ast.ImportFrom(module=parent, names=[ast.alias(name=leaf, asname=alias.asname or alias.name)],
                                         level=0)
            return ast.copy_location(replacement, node)
        return node

    def visit_ImportFrom(self, node):
        """`from old import x` of a moved module -> `from new import x`."""
        moves = self.ctx.mapping.module_moves
        if node.level == 0 and node.module in moves:
            self.applied[f'from {node.module} → {moves[node.module]}'] += 1
            return ast.copy_location(ast.ImportFrom(module=moves[node.module], names=node.names, level=0), node)
        return node

    def visit_Constant(self, node):
        module = self.location.split(':', 1)[0]
        for value, target, where, label in self.ctx.mapping.literals:
            if type(node.value) is not type(value) or node.value != value:
                continue
            if where is not None and self.location not in where and module not in where:
                continue
            root = _dotted(_unwrap(target)[0])[0]
            if root not in self.shadowed and self._literal_holds(value, target):
                self.applied[f'{value!r} → {label}'] += 1
                self.introduced.add(root)
                return ast.copy_location(copy.deepcopy(target), node)
            self.rejected[f'{value!r} → {label}'] += 1
        return node

    def _literal_holds(self, value, target):
        inner, wrapper = _unwrap(target)
        found = self.ctx.new.constant_value(self.ctx.new.expr_origin(self.new_module, inner))
        if found is None:
            return False
        actual = found[0]
        if wrapper is not None:
            actual = wrapper(actual)
        return type(actual) is type(value) and actual == value


def _unwrap(target):
    """`str(identity.X)` / `int(identity.X)` -> (identity.X, str|int); plain names -> (target, None)."""
    if (isinstance(target, ast.Call) and isinstance(target.func, ast.Name) and target.func.id in {'str', 'int'}
            and len(target.args) == 1 and not target.keywords):
        return target.args[0], {'str': str, 'int': int}[target.func.id]
    return target, None


def _diff(before, after, old_label, new_label):
    lines = difflib.unified_diff(_unparse(before).splitlines(), _unparse(after).splitlines(),
                                 old_label, new_label, lineterm='', n=2)
    return list(lines)


def _builtin(name):
    return hasattr(builtins, name)


def check_names(ctx, old_module, new_module, raw_old, mapped_old, new_node, introduced, old_locals=()):
    """Every free global of the new code must mean what it meant in the old code."""
    problems = []
    old_names = free_globals(raw_old) - set(old_locals)
    new_names = free_globals(new_node)
    for name in sorted(new_names):
        if name in MODULE_DUNDERS:
            if old_module.name != new_module.name and name in old_names:
                problems.append(f'{name} 随定义换了模块，取值可能不同')
            continue
        after = ctx.new.lookup(new_module, name)
        if name in old_names:
            before = ctx.old.lookup(old_module, name)
            if before is None and after is None:
                if not _builtin(name):
                    problems.append(f'{name} 在新旧模块里都没有绑定')
                continue
            if after is None or (after[0] == 'missing'):
                problems.append(f'{name} 在 {new_module.name} 里没有绑定（运行时会 NameError）')
            elif ctx.canon_old(before) != after:
                problems.append(f'{name} 的指向变了：{_fmt(before)} → {_fmt(after)}')
        elif name in introduced:
            continue
        elif after is None and not _builtin(name):
            problems.append(f'{name} 在 {new_module.name} 里没有绑定（运行时会 NameError）')
    return problems


def _fmt(origin):
    if origin is None:
        return '内置/未绑定'
    if origin[0] == 'def':
        return f'{origin[1]}:{origin[2]}'
    if origin[0] == 'module':
        return f'模块 {origin[1]}'
    return f'{origin[1]}.{origin[2]}' + ('（不存在）' if origin[0] == 'missing' else '')


def compare(ctx, old_def, new_def):
    """Classify one old/new pair: identical, renamed (mapping only) or other."""
    location = new_def.key
    raw_equal = _dump(old_def.compare) == _dump(new_def.compare)
    mapped, applied, rejected, introduced = old_def.compare, Counter(), Counter(), set()
    if not raw_equal:
        rewriter = _Rewriter(ctx, old_def.module, new_def.module, location, free_globals(old_def.compare),
                             bound_names(new_def.compare))
        mapped = rewriter.visit(copy.deepcopy(old_def.compare))
        applied, rejected, introduced = rewriter.applied, rewriter.rejected, rewriter.introduced
    equal = raw_equal or _dump(mapped) == _dump(new_def.compare)
    problems = check_names(ctx, old_def.module, new_def.module, old_def.compare, mapped, new_def.compare, introduced)
    ctx.rule_uses.update(applied)
    result = {'old': old_def.key, 'new': new_def.key, 'kind': old_def.kind, 'applied': dict(applied),
              'problems': problems, 'diff': [], 'comments': None}
    if equal and not problems:
        result['status'] = 'identical' if raw_equal else 'renamed'
    else:
        result['status'] = 'other'
        if rejected:
            problems.extend(f'映射规则在此处不成立：{label}' for label in sorted(rejected))
        if not equal:
            result['diff'] = _diff(mapped, new_def.compare, f'{old_def.key}（旧，已套用映射）', f'{new_def.key}（新）')
    old_comments, new_comments = old_def.comments(), new_def.comments()
    if old_comments != new_comments:
        result['comments'] = {'old': old_comments, 'new': new_comments}
    return result


def _find_branch(body, test, with_chain=False):
    """The `if`/`elif` node whose condition is `test`, searched along each top-level if/elif chain.

    With `with_chain`, returns (branch, the top-level statement the chain starts at)."""
    for stmt in body:
        node = stmt
        while isinstance(node, ast.If):
            if ast.unparse(node.test) == test:
                return (node, stmt) if with_chain else node
            node = node.orelse[0] if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If) else None
    return (None, None) if with_chain else None


def _fragment(definition, test, with_chain=False):
    found = _find_branch(definition.node.body, test, with_chain)
    if (found[0] if with_chain else found) is None:
        raise LookupError(f'{definition.key} 里没有条件为 {test!r} 的分支')
    return found


def _own_returns(statements):
    """Return statements of `statements` themselves, not of functions, lambdas or classes inside them."""
    found, pending = [], list(statements)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Return):
            found.append(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        pending.extend(ast.iter_child_nodes(node))
    return found


def branch_end_problem(definition, branch, chain):
    """Why code after the branch could behave differently once the branch body is a function of its own.

    A branch that ends with return/raise never runs anything after it. A branch of an if/elif chain that
    is the enclosing function's last statement falls off the end of the function, which is a bare
    `return`; that is equivalent as long as every return inside the branch is bare too, so the old
    function returned None on every path through the branch and a caller may discard the extracted
    function's result. Anything else needs a person to check."""
    body = branch.body
    if body and isinstance(body[-1], (ast.Return, ast.Raise)):
        return None
    if chain is definition.node.body[-1]:
        valued = [node for node in _own_returns(body) if node.value is not None]
        if not valued:
            return None
        return ('分支所在的 if/elif 链是函数的最后一条语句，但分支里有带值的 return '
                f'（第 {valued[0].lineno} 行）：落到函数末尾返回 None，抽出后需要人工确认返回值')
    return '分支不以 return/raise 结束：抽出后分支之后的代码看到的局部变量会不同，需要人工确认'


def compare_fragment(ctx, old_def, test, new_def):
    """An `if <test>:` branch of an old function moved verbatim into the body of a new function."""
    branch, chain = _fragment(old_def, test, with_chain=True)
    old_body = branch.body
    new_body = new_def.node.body
    if (new_body and isinstance(new_body[0], ast.Expr) and isinstance(new_body[0].value, ast.Constant)
            and isinstance(new_body[0].value.value, str) and _dump(new_body[0]) != _dump(old_body[0])):
        new_body = new_body[1:]  # the extracted function may add a docstring
    old_locals = function_locals(old_def.node)
    rewriter = _Rewriter(ctx, old_def.module, new_def.module, new_def.key, free_globals(old_body) - old_locals,
                         bound_names(new_def.node))
    mapped = rewriter.visit(copy.deepcopy(_fragment_function(old_body))).body
    equal = _dump(mapped) == _dump(new_body)
    problems = check_names(ctx, old_def.module, new_def.module, old_body, mapped, new_def.node,
                           rewriter.introduced, old_locals)
    ctx.rule_uses.update(rewriter.applied)
    end_problem = branch_end_problem(old_def, branch, chain)
    if end_problem:
        problems.append(end_problem)
    result = {'old': f'{old_def.key} [if {test}]', 'new': new_def.key, 'kind': 'fragment',
              'applied': dict(rewriter.applied), 'problems': problems, 'diff': [], 'comments': None}
    result['status'] = ('renamed' if rewriter.applied else 'identical') if equal and not problems else 'other'
    if not equal:
        result['diff'] = _diff(mapped, new_body, result['old'], new_def.key)
    return result


def fragment_params(revision, key, test):
    """Locals of the enclosing function that an `if <test>:` branch reads: the extracted signature."""
    module_name_, qualname = key.split(':', 1)
    definition = revision.modules[module_name_].defs[qualname]
    branch = _fragment(definition, test)
    return sorted(free_globals(branch.body) & function_locals(definition.node))


# -- whole-range analysis ------------------------------------------------------

def _match_moves(old, new, mapping):
    old_keys = {(m.name, q) for m in old.modules.values() for q in m.defs}
    new_keys = {(m.name, q) for m in new.modules.values() for q in m.defs}
    stays = sorted(old_keys & new_keys)
    gone = sorted(old_keys - new_keys)
    fresh = set(new_keys - old_keys)
    by_qualname, by_method = {}, {}
    for key in fresh:
        by_qualname.setdefault(key[1], []).append(key)
        definition = new.modules[key[0]].defs[key[1]]
        if definition.kind == 'method':
            by_method.setdefault(key[1].rsplit('.', 1)[1], []).append(key)
    moves, ambiguous = [], []
    taken = set()
    for key in gone:
        definition = old.modules[key[0]].defs[key[1]]
        explicit = mapping.moves.get(f'{key[0]}:{key[1]}')
        moved_module = (mapping.module_moves.get(key[0]), key[1])
        if explicit:
            target = tuple(explicit.split(':', 1))
            candidates = [target] if target in fresh else []
        elif moved_module in fresh and moved_module not in taken:
            candidates = [moved_module]  # a whole module moved: its definitions go with it
        else:
            candidates = [k for k in by_qualname.get(key[1], []) if k not in taken]
            if not candidates and definition.kind == 'method':
                candidates = [k for k in by_method.get(key[1].rsplit('.', 1)[1], []) if k not in taken]
        if len(candidates) > 1:
            same = [k for k in candidates
                    if _dump(new.modules[k[0]].defs[k[1]].compare) == _dump(definition.compare)]
            candidates = same if len(same) == 1 else candidates
        if len(candidates) == 1:
            moves.append((key, candidates[0]))
            taken.add(candidates[0])
        elif candidates:
            ambiguous.append((key, sorted(candidates)))
    return stays, moves, ambiguous, gone, fresh, taken


def analyse(old, new, mapping):
    ctx = Context(old, new, mapping)
    stays, moves, ambiguous, gone, fresh, taken = _match_moves(old, new, mapping)
    for (old_key, new_key) in moves:
        if '.' not in old_key[1]:
            ctx.moves[old_key] = new_key
    report = {'old': old.label, 'new': new.label, 'errors': old.errors + new.errors,
              'moved': [], 'in_place': [], 'fragments': [], 'ambiguous': [], 'gone': [], 'new_defs': [],
              'copies': [], 'statements': [], 'imports': [], 'comments_removed': [], 'comments_added': []}
    for old_key, new_key in moves:
        result = compare(ctx, old.modules[old_key[0]].defs[old_key[1]], new.modules[new_key[0]].defs[new_key[1]])
        report['moved'].append(result)
    for key in stays:
        result = compare(ctx, old.modules[key[0]].defs[key[1]], new.modules[key[0]].defs[key[1]])
        if result['status'] != 'identical' or result['comments']:
            report['in_place'].append(result)
    for entry in mapping.fragments:
        old_module_, old_qualname = entry['old'].split(':', 1)
        new_module_, new_qualname = entry['new'].split(':', 1)
        try:
            old_def = old.modules[old_module_].defs[old_qualname]
            new_def = new.modules[new_module_].defs[new_qualname]
            report['fragments'].append(compare_fragment(ctx, old_def, entry['test'], new_def))
        except (KeyError, LookupError) as exc:
            report['fragments'].append({'old': f"{entry['old']} [if {entry['test']}]", 'new': entry['new'],
                                        'kind': 'fragment', 'status': 'other', 'applied': {},
                                        'problems': [f'找不到片段或目标：{exc}'], 'diff': [], 'comments': None})
    for key, candidates in ambiguous:
        report['ambiguous'].append({'old': f'{key[0]}:{key[1]}',
                                    'candidates': [f'{m}:{q}' for m, q in candidates]})
    moved_from = {old_key for old_key, _ in moves} | {key for key, _ in ambiguous}
    for key in gone:
        if key not in moved_from:
            definition = old.modules[key[0]].defs[key[1]]
            report['gone'].append({'old': f'{key[0]}:{key[1]}', 'kind': definition.kind})
    old_dumps = {}
    for module in old.modules.values():
        for definition in module.defs.values():
            old_dumps.setdefault(_dump(definition.compare), []).append(definition.key)
    for key in sorted(fresh - taken):
        definition = new.modules[key[0]].defs[key[1]]
        report['new_defs'].append({'new': f'{key[0]}:{key[1]}', 'kind': definition.kind})
        if definition.kind != 'class':
            twins = old_dumps.get(_dump(definition.compare), [])
            if twins:
                report['copies'].append({'new': definition.key, 'same_as': twins})
    for name in sorted(set(old.modules) | set(new.modules)):
        before, after = old.modules.get(name), new.modules.get(name)
        old_statements = before.statements if before else []
        new_statements = after.statements if after else []
        mapped = []
        for stmt in old_statements:
            if after is not None:
                rewriter = _Rewriter(ctx, before, after, f'{name}:<module>', free_globals(stmt), bound_names(stmt))
                stmt = rewriter.visit(copy.deepcopy(stmt))
                ctx.rule_uses.update(rewriter.applied)
            mapped.append(stmt)
        left = Counter(_unparse(stmt) for stmt in mapped)
        right = Counter(_unparse(stmt) for stmt in new_statements)
        for text in sorted((left - right).elements()):
            report['statements'].append({'module': name, 'change': 'removed', 'text': text})
        for text in sorted((right - left).elements()):
            report['statements'].append({'module': name, 'change': 'added', 'text': text})
        old_imports = Counter(before.imports if before else [])
        new_imports = Counter(after.imports if after else [])
        for text in sorted((old_imports - new_imports).elements()):
            report['imports'].append({'module': name, 'change': 'removed', 'text': text})
        for text in sorted((new_imports - old_imports).elements()):
            report['imports'].append({'module': name, 'change': 'added', 'text': text})
    old_comments = Counter(text for module in old.modules.values() for _, text in module.comments)
    new_comments = Counter(text for module in new.modules.values() for _, text in module.comments)
    report['comments_removed'] = sorted((old_comments - new_comments).elements())
    report['comments_added'] = sorted((new_comments - old_comments).elements())
    report['rules'] = {'used': dict(sorted(ctx.rule_uses.items())),
                       'unused': [label for label in mapping.labels if label not in ctx.rule_uses]}
    _explain(report, mapping)
    return report


def _explain(report, mapping):
    issues = []
    for section in ('moved', 'in_place', 'fragments'):
        for item in report[section]:
            needs = item['status'] == 'other' or item['comments'] is not None
            if needs:
                reason = mapping.explanation('def', old=item['old'].split(' [')[0], new=item['new'])
                if reason:
                    item['explained'] = reason
                else:
                    issues.append(f"{item['old']} → {item['new']}")
    for item in report['gone']:
        reason = mapping.explanation('def', old=item['old'])
        if reason:
            item['explained'] = reason
        else:
            issues.append(f"消失：{item['old']}")
    for item in report['ambiguous']:
        issues.append(f"无法确定去向：{item['old']}")
    for item in report['copies']:
        reason = mapping.explanation('def', new=item['new'])
        if reason:
            item['explained'] = reason
        else:
            issues.append(f"复制而不是搬迁：{item['new']}")
    for item in report['statements']:
        reason = mapping.explanation('statement', module=item['module'], text=item['text'])
        if reason:
            item['explained'] = reason
        else:
            issues.append(f"顶层语句{'新增' if item['change'] == 'added' else '删除'}：{item['module']}")
    removed = []
    for text in report['comments_removed']:
        reason = mapping.explanation('comment', text=text)
        removed.append({'text': text, 'explained': reason})
        if not reason:
            issues.append(f'注释消失：{text}')
    report['comments_removed'] = removed
    issues.extend(f'无法解析：{error}' for error in report['errors'])
    report['issues'] = issues


# -- output --------------------------------------------------------------------

def _count(items, status):
    return sum(1 for item in items if item['status'] == status)


def render(report, verbose=True):
    out = []
    add = out.append
    moved, in_place, fragments = report['moved'], report['in_place'], report['fragments']
    add(f"== 搬迁核对：{report['old']} → {report['new']} ==")
    add('')
    add('汇总')
    other_moved = [item for item in moved if item['status'] == 'other']
    add(f"  搬迁的定义      {len(moved)}：AST 相同 {_count(moved, 'identical')}，仅映射内改名 "
        f"{_count(moved, 'renamed')}，其他变化 {len(other_moved)}"
        f"（已解释 {sum(1 for item in other_moved if item.get('explained'))}）")
    other_in_place = [item for item in in_place if item['status'] == 'other']
    add(f"  原地修改的定义  {len(in_place)}：仅映射内改名 {_count(in_place, 'renamed')}，其他变化 "
        f"{len(other_in_place)}（已解释 {sum(1 for item in other_in_place if item.get('explained'))}）")
    if fragments:
        add(f"  抽出的分支      {len(fragments)}：一致 {len(fragments) - _count(fragments, 'other')}，"
            f"其他变化 {_count(fragments, 'other')}")
    add(f"  消失的定义      {len(report['gone'])}（已解释 {sum(1 for i in report['gone'] if i.get('explained'))}）")
    add(f"  新增的定义      {len(report['new_defs'])}（其中复制 {len(report['copies'])}）")
    added = sum(1 for item in report['statements'] if item['change'] == 'added')
    add(f"  顶层语句变化    新增 {added}，删除 {len(report['statements']) - added}"
        f"（已解释 {sum(1 for i in report['statements'] if i.get('explained'))}）")
    comment_defs = sum(1 for item in moved + in_place if item['comments'] is not None)
    add(f"  注释变化        定义内 {comment_defs}；全仓库删除 {len(report['comments_removed'])}、"
        f"新增 {len(report['comments_added'])}")
    add(f"  未解释的问题    {len(report['issues'])}")
    if verbose:
        add('')
        add('搬迁清单')
        for item in moved:
            add('  ' + _line(item))
        if in_place:
            add('')
            add('原地修改（位置不变、AST 有变化）')
            for item in in_place:
                add('  ' + _line(item))
        if fragments:
            add('')
            add('抽出的分支')
            for item in fragments:
                add('  ' + _line(item))
    details = [item for item in moved + in_place + fragments if item['status'] == 'other' or item['comments']]
    if details:
        add('')
        add('需要说明的定义（逐条）')
        for item in details:
            add(f"  {item['old']} → {item['new']}")
            if item.get('explained'):
                add(f"    说明：{item['explained']}")
            for problem in item['problems']:
                add(f'    {problem}')
            if item['comments'] is not None:
                add(f"    注释不一致：旧 {item['comments']['old']}，新 {item['comments']['new']}")
            for line in item['diff']:
                add('    ' + line)
    for title, key in (('无法确定去向', 'ambiguous'), ('消失的定义', 'gone')):
        if report[key]:
            add('')
            add(title)
            for item in report[key]:
                extra = ('，候选：' + '、'.join(item['candidates'])) if 'candidates' in item else ''
                note = f"（说明：{item['explained']}）" if item.get('explained') else ''
                add(f"  {item['old']}{extra}{note}")
    if report['new_defs'] and verbose:
        add('')
        add('新增的定义')
        for item in report['new_defs']:
            add(f"  [{KIND_LABELS[item['kind']]}] {item['new']}")
    if report['copies']:
        add('')
        add('与旧版本某个定义完全相同的新增定义（复制）')
        for item in report['copies']:
            note = f"    说明：{item['explained']}" if item.get('explained') else ''
            add(f"  {item['new']} ＝ {'、'.join(item['same_as'])}{note}")
    if report['statements']:
        add('')
        add('顶层语句（非定义、非 import）')
        for item in report['statements']:
            sign = '+' if item['change'] == 'added' else '-'
            note = f"    说明：{item['explained']}" if item.get('explained') else ''
            add(f"  {sign} {item['module']}: {item['text'].splitlines()[0][:160]}{note}")
    if report['imports'] and verbose:
        add('')
        add('import 变化（仅供查看）')
        for item in report['imports']:
            add(f"  {'+' if item['change'] == 'added' else '-'} {item['module']}: {item['text'][:200]}")
    if report['comments_removed'] or (report['comments_added'] and verbose):
        add('')
        add('注释的增删（全仓库）')
        for item in report['comments_removed']:
            note = f"    说明：{item['explained']}" if item['explained'] else ''
            add(f"  - {item['text']}{note}")
        if verbose:
            for text in report['comments_added']:
                add(f'  + {text}')
    add('')
    add('映射规则使用情况')
    for label, count in report['rules']['used'].items():
        add(f'  {count:4d}  {label}')
    for label in report['rules']['unused']:
        add(f'     0  {label}（未用到）')
    if report['issues']:
        add('')
        add('未解释的问题')
        for issue in report['issues']:
            add(f'  {issue}')
    return '\n'.join(out) + '\n'


def _line(item):
    label = STATUS_LABELS['explained' if item.get('explained') else item['status']]
    renames = ''
    if item['applied']:
        renames = '（' + '，'.join(f'{name} ×{count}' for name, count in sorted(item['applied'].items())) + '）'
    kind = KIND_LABELS.get(item['kind'], '分支')
    target = item['new'] if item['old'] != item['new'] else ''
    arrow = f' → {target}' if target else ''
    return f"[{label}] {kind} {item['old']}{arrow}{renames}"


# -- command line --------------------------------------------------------------

def load_mapping(path):
    if path is None:
        return Mapping()
    return Mapping(json.loads(Path(path).read_text(encoding='utf-8')))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('revisions', nargs='*', help='OLD..NEW, or OLD NEW (NEW may be WORKTREE)')
    parser.add_argument('--repo', default='.', help='git checkout to read (default: current directory)')
    parser.add_argument('--map', dest='mapping', help=f'mapping file (default: {DEFAULT_MAP} when present)')
    parser.add_argument('--root', action='append', dest='roots', help='directory to scan (repeatable)')
    parser.add_argument('--json', action='store_true', help='print the report as JSON')
    parser.add_argument('--brief', action='store_true', help='only the summary and what needs explaining')
    parser.add_argument('--fragment-params', nargs=3, metavar=('REV', 'MODULE:QUALNAME', 'TEST'),
                        help='print the enclosing-function locals an `if TEST:` branch reads, then exit')
    args = parser.parse_args(argv)
    try:
        repo = Path(_git(args.repo, 'rev-parse', '--show-toplevel').decode().strip())
    except (OSError, subprocess.CalledProcessError) as exc:
        parser.error(f'not a git checkout: {args.repo} ({exc})')
    roots = tuple(args.roots or DEFAULT_ROOTS)
    if args.fragment_params:
        rev, key, test = args.fragment_params
        revision = Revision(rev, read_sources(repo, rev, roots))
        print(', '.join(fragment_params(revision, key, test)))
        return 0
    if len(args.revisions) == 1 and '..' in args.revisions[0]:
        old_rev, new_rev = args.revisions[0].split('..', 1)
    elif len(args.revisions) == 2:
        old_rev, new_rev = args.revisions
    else:
        parser.error('give OLD..NEW or OLD NEW')
    mapping_path = args.mapping
    if mapping_path is None and (repo / DEFAULT_MAP).is_file():
        mapping_path = repo / DEFAULT_MAP
    try:
        old = Revision(old_rev, read_sources(repo, old_rev, roots))
        new = Revision(new_rev or 'HEAD', read_sources(repo, new_rev or 'HEAD', roots))
    except subprocess.CalledProcessError as exc:
        parser.error(f'git failed: {exc.stderr.decode(errors="replace").strip()}')
    report = analyse(old, new, load_mapping(mapping_path))
    report['mapping'] = str(mapping_path) if mapping_path else None
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        sys.stdout.write(f"映射文件：{report['mapping'] or '（无）'}；扫描目录：{', '.join(roots)}\n")
        sys.stdout.write(render(report, verbose=not args.brief))
    return 1 if report['issues'] else 0


if __name__ == '__main__':
    sys.exit(main())
