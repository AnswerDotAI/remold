# NB: this file is designed for an LLM reader, not a human. Add it to your LLM's context and ask it to explain.
r'''Structural search and rewrite for Python source: declarative ast-grep pattern rules, LibCST matcher transforms for everything patterns can't express, and tree-based symbol queries. Use this to edit code by structure (rename calls, move methods, rewrite APIs) where regexes break and `ast` loses comments.

notation: /why

- `from remold import *`: also `cst` (libcst), `m` (libcst.matchers)
- `astmap`, `cstmap`: composable `str -> str` transforms; source outside each match kept intact, comments included

### astmap: ast-grep patterns

- use: rewrite expressible as before pattern, after template; callable `repl(match) -> str` when new text needs computing
- template `$VAR` the pattern didn't capture: `KeyError`

```python
from remold import *
fix_tests = astmap(
    ("test_fail(lambda: $BODY, contains=$MSG)", "with expect_fail(Exception, $MSG): $BODY"),
    ("test_fail(lambda: $BODY)",                "with expect_fail(Exception): $BODY"))
fix_tests("test_fail(lambda: f(x), contains='boom')  # tricky case\n")
# with expect_fail(Exception, 'boom'): f(x)  # tricky case
```

### cstmap: LibCST matcher and a function

- use: what patterns can't express, comment- or whitespace-only changes too
- approach: match structure in the tree, where matching is easy; write new code as a string, where comments and whitespace are just characters
- `fn` str result: reparsed in place, so output always parses; several statements: siblings; `''`: statement deleted; CST node: full surgery
- matchers: https://libcst.readthedocs.io/en/latest/matchers.html

Same transform; `trivia='keep'` keeps the comment:

```python
tf = m.SimpleStatementLine(body=[m.Expr(m.Call(
    func=m.Name('test_fail'),
    args=[m.Arg(m.Lambda(body=m.SaveMatchedNode(m.DoNotCare(), 'body'))),
          m.Arg(keyword=m.Name('contains'), value=m.SaveMatchedNode(m.DoNotCare(), 'msg'))]))])
def fix(node, caps): return f"with expect_fail(Exception, {code(caps['msg'])}): {code(caps['body'])}"
cstmap(tf, fix)("test_fail(lambda: f(x), contains='boom')  # tricky case\n")
```

- `trivia='given'`: you place trivia, e.g. a statement's trailing comment (`node.trailing_whitespace.comment`) moved above it: return `f"{code(c)}\n{new}" if c else new`

### Comments and layout

- param comment: travels with its param (`code(p)`); comment after `def ...:`: `fd.body.header.comment`
- where LibCST keeps anything else: `whereis(snippet, *frags)`; copy the paths into `fn`    /no searching node docs

```python
sig = "def f(foo, # hey\n      bam, # gg\n      bar): # ho\n    pass\n"
whereis(sig, 'foo', '# ho', '# hey')
# {'foo': ['.body[0].params.params[0].name'], '# ho': ['.body[0].body.header.comment', ...],
#  '# hey': ['.body[0].params.params[0].comma.whitespace_after.first_line.comment', ...]}
```

Layout-only change, one param per line:

```python
def fix(fd, _):
    ps = [code(p).strip() for p in fd.params.params]
    c = fd.body.header.comment
    if c: ps[-1] = f"{ps[-1]} {code(c)}"
    return f"def {fd.name.value}(\n    " + "\n    ".join(ps) + "\n):" + code(fd.body.with_changes(header=cst.TrailingWhitespace()))
cstmap(m.FunctionDef(), fix, trivia='given')(sig)
# def f(
#     foo, # hey
#     bam, # gg
#     bar # ho
# ):
#     pass
```

### Moving code across depths

- returned string: parsed as its own module, statements spliced in; LibCST indentation is depth, not columns (statement lines, bracket continuations, comment lines): code written at any depth lands at the target depth, in target's `default_indent`; multiline string contents never re-indented    /that would change the program
- move code: match the enclosing node (e.g. `ClassDef`), return the whole new arrangement    /matching the `FunctionDef` replaces it in place, still inside the class

Method `f` → top-level fastcore `@patch` function:

```python
def fix(cd, _):
    fs = [s for s in cd.body.body if m.matches(s, m.FunctionDef(name=m.Name('f')))]
    if not fs: return None
    fd = fs[0]
    rest = cd.with_changes(body=cd.body.with_changes(body=[s for s in cd.body.body if s is not fd]))
    p1 = code(fd.params.params[0]).strip().rstrip(',')
    ps = ', '.join([f'{p1}:{cd.name.value}'] + [code(p).strip().rstrip(',') for p in fd.params.params[1:]])
    return f"{code(rest)}\n@patch\ndef {fd.name.value}({ps}):{code(fd.body)}"
src = "class A:\n    def __init__(self): self.x = 1\n\n    def f(self, n): # add `n` to `x`\n        y = self.x+n\n        return y\n"
cstmap(m.ClassDef(), fix, trivia='given')(src)
```

- result: `class A` without `f`, then `@patch def f(self:A, n): # add `n` to `x``, body dedented a level; `code(fd.body)` carried body and def-line comment

### Finding

- where a short name is defined: `symdefs`, any binding syntax (unpacking, `for`, `with ... as`, walrus, imports, `def`, `class`)    /text search needs a regex per binding syntax, floods on two-letter names
- `symdefs`, `symrefs`: unparseable source → empty set    /safe to map over mixed content unguarded
'''
# - title: API reference
__version__ = "0.1.2"

import ast, re
from dataclasses import fields
from typing import Callable

import libcst as cst
import libcst.matchers as m
from ast_grep_py import SgRoot

__all__ = ['cst', 'm', 'astmap', 'astfind', 'cstmap', 'code', 'whereis', 'symdefs', 'symrefs']


"""## Pattern transforms

Use `astmap` when a rewrite fits an ast-grep before/after pattern, and `astfind` to collect matching source spans without rewriting.
"""


def _expand(tmpl, mch):
    "Fill `$VAR` holes in `tmpl` from ast-grep match `mch`"
    def _sub(mo):
        node = mch.get_match(mo.group(1))
        if node is None: raise KeyError(f'${mo.group(1)} not captured by the pattern')
        return node.text()
    return re.sub(r'\$([A-Z_][A-Z0-9_]*)', _sub, tmpl)


def astmap(
    *rules: tuple[str, str | Callable], # `(pattern, repl)` pairs where `repl` is a `$VAR` template or `callable(match) -> str`
) -> Callable[[str], str]: # Composable `src -> src` source transform
    r"""Return a `str -> str` transform applying ast-grep pattern rules in order, reparsing between rules.

    Raises `KeyError` if a template references a `$VAR` not captured by its pattern.

    ```{python}
    fix = astmap(("test_fail(lambda: $BODY)", "with expect_fail(Exception): $BODY"))
    assert fix("test_fail(lambda: f(x))  # keep\n") == "with expect_fail(Exception): f(x)  # keep\n"
    ```
    """
    def _f(src):
        for pat,repl in rules:
            root = SgRoot(src, 'python').root()
            edits = [mch.replace(repl(mch) if callable(repl) else _expand(repl, mch))
                     for mch in root.find_all(pattern=pat)]
            if edits: src = root.commit_edits(edits)
        return src
    return _f


def astfind(
    src: str,     # Python source text to search
    pattern: str, # ast-grep pattern, e.g. `"save($$$, ts=$_)"`
) -> list[str]:   # Matching source substrings in appearance order
    "Return the source text of each ast-grep `pattern` match in `src`."
    return [mch.text() for mch in SgRoot(src, 'python').root().find_all(pattern=pattern)]


"""## CST transforms

Use `cstmap` for structural, layout, or comment-aware rewrites that pattern rules cannot express; render nodes with `code` and discover LibCST attribute paths with `whereis`.
"""

_render = cst.Module([]).code_for_node


def _reparse(node, s):
    "Parse `s` as whatever fits where `node` sits"
    if isinstance(node, (cst.SimpleStatementLine, cst.BaseCompoundStatement)):
        mod = cst.parse_module(s)
        stmts = list(mod.body)
        if any(l.comment for l in mod.footer):
            raise ValueError(f'{s!r} ends with a comment after its last statement, which no statement node can carry; put it before or inline')
        if not stmts: return cst.RemovalSentinel.REMOVE
        if mod.header: stmts[0] = stmts[0].with_changes(leading_lines=[*mod.header, *stmts[0].leading_lines])
        return stmts[0] if len(stmts)==1 else cst.FlattenSentinel(stmts)
    if isinstance(node, cst.BaseSmallStatement):
        stmts = cst.parse_module(s).body
        if len(stmts)==1 and isinstance(stmts[0], cst.SimpleStatementLine) and len(stmts[0].body)==1: return stmts[0].body[0]
        raise ValueError(f'{s!r} is not a single small statement, which is what {type(node).__name__} sits as')
    if isinstance(node, cst.BaseExpression): return cst.parse_expression(s)
    raise TypeError(f"Can't reparse a str in place of {type(node).__name__}; return a CST node instead")


def _trailing(n):
    "The `TrailingWhitespace` of statement `n`, or None"
    if isinstance(n, cst.SimpleStatementLine): return n.trailing_whitespace
    if isinstance(n, cst.BaseCompoundStatement):
        if isinstance(n.body, cst.SimpleStatementSuite): return n.body.trailing_whitespace
        if isinstance(n.body, cst.IndentedBlock): return n.body.header
    return None


def _set_trailing(n, tw):
    if isinstance(n, cst.SimpleStatementLine): return n.with_changes(trailing_whitespace=tw)
    if isinstance(n, cst.BaseCompoundStatement):
        if isinstance(n.body, cst.SimpleStatementSuite): return n.with_changes(body=n.body.with_changes(trailing_whitespace=tw))
        if isinstance(n.body, cst.IndentedBlock): return n.with_changes(body=n.body.with_changes(header=tw))
    return n


def _keep_trivia(old, new):
    "Carry `old`'s leading lines and trailing comment onto `new`"
    nodes = list(new.nodes) if isinstance(new, cst.FlattenSentinel) else [new]
    if hasattr(old, 'leading_lines') and hasattr(nodes[0], 'leading_lines'):
        nodes[0] = nodes[0].with_changes(leading_lines=old.leading_lines)
    tw = _trailing(old)
    if tw is not None and tw.comment is not None: nodes[-1] = _set_trailing(nodes[-1], tw)
    return cst.FlattenSentinel(nodes) if isinstance(new, cst.FlattenSentinel) else nodes[0]


class _Mapper(cst.CSTTransformer):
    def __init__(self, matcher, fn, trivia):
        super().__init__()
        self.matcher,self.fn,self.trivia = matcher,fn,trivia

    def on_leave(self, orig, updated):
        caps = m.extract(updated, self.matcher)
        if caps is None: return updated
        res = self.fn(updated, caps)
        if res is None: return updated
        if isinstance(res, str): res = _reparse(updated, res)
        if self.trivia=='keep' and not isinstance(res, cst.RemovalSentinel): res = _keep_trivia(updated, res)
        return res


def cstmap(
    matcher,                 # `libcst.matchers` matcher; `m.SaveMatchedNode` captures arrive in `fn`'s second arg
    fn: Callable,            # `fn(node, caps)` returning `None` (unchanged), a `str` (reparsed in place), or a CST node
    trivia: str = 'keep',    # `'keep'` carries leading lines and trailing comment; `'given'` takes `fn`'s output verbatim
) -> Callable[[str], str]:   # Composable `src -> src` source transform
    "Return a `str -> str` transform replacing every LibCST node matching `matcher` with `fn`'s result."
    def _f(src): return cst.parse_module(src).visit(_Mapper(matcher, fn, trivia)).code
    return _f


def code(
    node: cst.CSTNode, # LibCST node to render
) -> str:              # Exact source text including trivia
    "Render source text for LibCST `node`, preserving comments and whitespace."
    return _render(node)


def _walk(node, path=''):
    yield path, node
    for f in fields(node):
        v = getattr(node, f.name)
        if isinstance(v, cst.CSTNode): yield from _walk(v, f'{path}.{f.name}')
        elif isinstance(v, (tuple, list)):
            for i,x in enumerate(v):
                if isinstance(x, cst.CSTNode): yield from _walk(x, f'{path}.{f.name}[{i}]')


def whereis(
    src: str,             # Python source snippet to inspect
    *frags: str,          # Source fragments to locate (e.g. `'foo'`, `'# note'`)
    contains: bool = False, # Match nodes containing `frag` rather than equaling it
) -> dict[str, list[str]]: # `{frag: [attr_paths...]}` ordered deepest node first
    "Return the LibCST attribute paths where each fragment lives, deepest node first."
    mod = cst.parse_module(src)
    def _hit(n, frag):
        try: c = _render(n).strip()
        except Exception: return False
        return frag in c if contains else c==frag
    return {frag: [p for p,n in sorted(((p,n) for p,n in _walk(mod) if p and _hit(n, frag)), key=lambda o: -len(o[0]))]
            for frag in frags}


"""## Symbol queries

Inspect top-level bindings and referenced names across any Python binding syntax; both return an empty set when `src` does not parse.
"""


def _target_names(t):
    "Names bound by assignment target `t`"
    if isinstance(t, ast.Name): yield t.id
    elif isinstance(t, ast.Starred): yield from _target_names(t.value)
    elif isinstance(t, (ast.Tuple, ast.List)):
        for e in t.elts: yield from _target_names(e)


def _bound(n):
    "Names `n` binds in the enclosing scope, recursing into same-scope children only"
    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield n.name
        return
    if isinstance(n, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)): return
    if isinstance(n, ast.Assign): yield from (x for t in n.targets for x in _target_names(t))
    elif isinstance(n, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)): yield from _target_names(n.target)
    elif isinstance(n, (ast.For, ast.AsyncFor)): yield from _target_names(n.target)
    elif isinstance(n, (ast.Import, ast.ImportFrom)): yield from ((a.asname or a.name.split('.')[0]) for a in n.names)
    elif isinstance(n, (ast.With, ast.AsyncWith)): yield from (x for it in n.items if it.optional_vars for x in _target_names(it.optional_vars))
    elif isinstance(n, ast.ExceptHandler) and n.name: yield n.name
    elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name: yield n.name
    elif isinstance(n, ast.MatchMapping) and n.rest: yield n.rest
    for c in ast.iter_child_nodes(n): yield from _bound(c)


def symdefs(
    src: str, # Python source text
) -> set[str]: # Names bound in `src`'s top-level scope (empty set on `SyntaxError`)
    r"""Return all names bound in `src`'s top-level scope across assignments, imports, loops, `def`, `class`, and `match`.

    ```{python}
    assert symdefs("x, *rest = items\ndef helper(): pass\n") == {'x', 'rest', 'helper'}
    ```
    """
    try: tree = ast.parse(src)
    except SyntaxError: return set()
    return {x for n in tree.body for x in _bound(n)}


def symrefs(
    src: str, # Python source text
) -> set[str]: # Names referenced anywhere in `src` (empty set on `SyntaxError`)
    "Return all names loaded anywhere in `src` (empty set if `src` does not parse)."
    try: tree = ast.parse(src)
    except SyntaxError: return set()
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
