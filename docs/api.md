---
title: API reference
description: Structural Python transforms with ast-grep patterns, LibCST matchers, and symbol queries
module: remold
---

`remold` provides composable `str -> str` transforms that preserve comments and formatting outside each match. `from remold import *` also exposes `cst` (`libcst`) and `m` (`libcst.matchers`).

## Pattern transforms

Use `astmap` when a rewrite fits an ast-grep before/after pattern. Each rule takes a pattern string and either a `$VAR` template or a `repl(match) -> str` callable. Use `astfind` to collect matching source spans without rewriting.

```python
fix_tests = astmap(
    ("test_fail(lambda: $BODY, contains=$MSG)", "with expect_fail(Exception, $MSG): $BODY"),
    ("test_fail(lambda: $BODY)", "with expect_fail(Exception): $BODY"),
)
fix_tests("test_fail(lambda: f(x), contains='boom')  # keep comment\n")
astfind(src, "save($$$, ts=$_)")
```

{{< doc astmap >}}

{{< doc astfind >}}

## CST transforms

Use `cstmap` for structural rewrites, layout edits, or comment-aware edits that pattern rules cannot express. Match structure with `libcst.matchers`, write replacement code as strings or CST nodes, and inspect where LibCST attaches comments or tokens with `whereis`.

```python
whereis("def f(a, # note\n      b): pass\n", "# note")
```

{{< doc cstmap >}}

{{< doc code >}}

{{< doc whereis >}}

## Symbol queries

`symdefs` and `symrefs` inspect top-level bindings and symbol references across any Python binding syntax (assignments, unpacking, imports, loops, walrus targets, `def`, and `class`). Both return an empty set if the source does not parse.

```python
symdefs("x, *rest = items\ndef helper(): pass\n")
symrefs("return helper(x)")
```

{{< doc symdefs >}}

{{< doc symrefs >}}
