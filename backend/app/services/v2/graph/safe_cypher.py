"""用户 / 模型给出的 Cypher 的隔离编译（设计 §4.7）

解析 → 从解析树按白名单重新生成 Cypher。Neo4j 只执行这里生成的文本：
- 标识符一律反引号转义，字面量全部变成参数，用户参数改名为 `__u_<name>`；
- 每个节点、关系、变长路径都注入 `ontology_id = $__oid`；
- 映射不到白名单的语法（CALL、写子句、UNION、模式谓词、子查询、`*` 投影、
  无上限的变长关系……）一律拒绝；
- 每个节点的 `id` 作为见证列返回，执行后由 `verified_rows` 到 SQL 回读校验。

解析器只是识别器：即使它与 Neo4j 对原文的理解不一致，Neo4j 收到的也只是这里
重新生成的查询，最坏结果是合法查询被拒绝。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from antlr4 import CommonTokenStream, InputStream
from antlr4.error.ErrorListener import ErrorListener
from antlr4.tree.Tree import TerminalNode

from app.services.v2.graph.cypher_parser.generated.CypherLexer import CypherLexer
from app.services.v2.graph.cypher_parser.generated.CypherParser import CypherParser as P

MAX_LIMIT = 500
MAX_HOPS = 3
OID_PARAM = "__oid"

# 小写名 → 规范名。不在表中的函数一律拒绝（含 apoc.* / db.* / gds.*、keys()、properties()）
_FUNCTIONS = {name.lower(): name for name in (
    "toLower", "toUpper", "trim", "ltrim", "rtrim", "replace", "substring", "left", "right",
    "split", "reverse", "toString", "toInteger", "toFloat", "toBoolean", "size", "length",
    "coalesce", "head", "last", "tail", "range", "abs", "ceil", "floor", "round", "sign",
    "sqrt", "exp", "log", "log10", "nodes", "relationships", "labels", "type", "startNode",
    "endNode", "elementId", "date", "datetime", "localdatetime", "localtime", "time",
    "duration", "timestamp",
)}
_AGGREGATES = {name.lower(): name for name in ("count", "sum", "avg", "min", "max", "collect")}

_PARAM_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class CypherRejected(ValueError):
    """查询不在允许的子集内。"""


@dataclass
class CompiledQuery:
    text: str
    params: dict
    witness_columns: list[str]
    # False：有聚合或 DISTINCT，部分节点没有见证列，回读只覆盖仍带见证的部分
    fully_witnessed: bool


class _RaiseOnError(ErrorListener):
    def syntaxError(self, recognizer, offendingSymbol, line, column, msg, e):
        raise CypherRejected(f"syntax error at {line}:{column}: {msg}")


def _ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _name_text(ctx) -> str:
    text = ctx.getText()
    return text[1:-1] if text.startswith("`") and text.endswith("`") else text


_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "'": "'", "\\": "\\"}
_ESCAPE_RE = re.compile(r"\\(u+[0-9a-fA-F]{4}|[0-3]?[0-7]{1,2}|.)")


def _unescape(body: str) -> str:
    def repl(m: re.Match) -> str:
        seq = m.group(1)
        if seq[0] == "u":
            return chr(int(seq.lstrip("u"), 16))
        if seq[0].isdigit():
            return chr(int(seq, 8))
        if seq in _ESCAPES:
            return _ESCAPES[seq]
        raise CypherRejected(f"unsupported escape \\{seq}")
    return _ESCAPE_RE.sub(repl, body)


def _number(text: str) -> int | float:
    t = text.lower().replace("_", "")
    if t.startswith("0x"):
        return int(t, 16)
    if t.startswith("0o"):
        return int(t[2:], 8)
    if t.endswith(("f", "d")):
        return float(t[:-1])
    if any(c in t for c in ".e"):
        return float(t)
    return int(t)


class _Compiler:
    def __init__(self, user_params: dict, row_restricted: bool):
        self.user_params = user_params
        self.row_restricted = row_restricted
        self.params: dict = {}
        self.counter = 0
        self.pending: list[str] = []      # 本段 MATCH 新出现、尚未写入见证列的节点/路径见证表达式
        self.carried: list[str] = []      # 已写入的见证列名，需要穿过后续 WITH
        self.fully_witnessed = True
        self.aggregates_seen = 0

    # ── 工具 ──────────────────────────────────────────────────────
    def _fresh(self, prefix: str) -> str:
        self.counter += 1
        return f"__{prefix}{self.counter}"

    def _bind(self, value) -> str:
        name = self._fresh("l")
        self.params[name] = value
        return "$" + _ident(name)

    def _user_symbol(self, ctx) -> str:
        name = _name_text(ctx)
        if name.startswith("__"):
            raise CypherRejected(f"identifiers starting with '__' are reserved: {name}")
        return name

    # ── 语句 ──────────────────────────────────────────────────────
    def compile(self, script) -> str:
        query = script.query()
        if query.standaloneCall() is not None:
            raise CypherRejected("CALL is not allowed")
        regular = query.regularQuery()
        if regular.unionSt():
            raise CypherRejected("UNION is not allowed")
        parts: list[str] = []
        self._single_query(regular.singleQuery(), parts)
        return " ".join(parts)

    def _single_query(self, ctx, parts: list[str]) -> None:
        body = ctx.singlePartQ() or ctx.multiPartQ()
        self._clauses(body, parts)

    def _clauses(self, ctx, parts: list[str]) -> None:
        for child in ctx.getChildren():
            if isinstance(child, P.ReadingStatementContext):
                parts.append(self._reading(child))
            elif isinstance(child, P.UpdatingStatementContext):
                raise CypherRejected("write clauses are not allowed")
            elif isinstance(child, P.WithStContext):
                parts.append(self._with(child))
            elif isinstance(child, P.ReturnStContext):
                parts.append(self._return(child))
            elif isinstance(child, P.SinglePartQContext):
                self._clauses(child, parts)
            else:
                raise CypherRejected(f"unsupported clause: {child.getText()[:40]}")
        if isinstance(ctx, P.SinglePartQContext) and ctx.returnSt() is None:
            raise CypherRejected("query must end with RETURN")

    def _reading(self, ctx) -> str:
        if ctx.matchSt() is None:
            raise CypherRejected("only MATCH / OPTIONAL MATCH may read data")
        match = ctx.matchSt()
        scoped: list[str] = []
        patterns = [self._pattern_part(p, scoped) for p in match.patternWhere().pattern().patternPart()]
        conditions = list(scoped)
        where = match.patternWhere().where()
        if where is not None:
            conditions.append("(" + self._expr(where.expression()) + ")")
        keyword = "OPTIONAL MATCH" if match.OPTIONAL() is not None else "MATCH"
        return f"{keyword} {', '.join(patterns)} WHERE {' AND '.join(conditions)}"

    # ── 模式 ──────────────────────────────────────────────────────
    def _pattern_part(self, ctx, scoped: list[str]) -> str:
        elem = ctx.patternElem()
        if elem.nodePattern() is None or elem.qppElemChain():
            raise CypherRejected("parenthesised / quantified path patterns are not allowed")
        chains = elem.patternElemChain()
        variable_length = any(
            c.relationshipPattern().relationDetail() is not None
            and c.relationshipPattern().relationDetail().rangeLit() is not None
            for c in chains
        )
        path = None
        if ctx.symbol() is not None:
            path = self._user_symbol(ctx.symbol())
        elif variable_length:
            path = self._fresh("p")

        text = self._node(elem.nodePattern(), scoped, check=not variable_length)
        for chain in chains:
            text += self._relationship(chain.relationshipPattern(), scoped, check=not variable_length)
            text += self._node(chain.nodePattern(), scoped, check=not variable_length)

        if variable_length:
            p = _ident(path)
            scoped.append(f"all(`__x` IN nodes({p}) WHERE `__x`.ontology_id = ${OID_PARAM})")
            scoped.append(f"all(`__y` IN relationships({p}) WHERE `__y`.ontology_id = ${OID_PARAM})")
            self.pending.append(f"[`__x` IN nodes({p}) | coalesce(`__x`.id, '')]")
        return f"{_ident(path)} = {text}" if path is not None else text

    def _node(self, ctx, scoped: list[str], check: bool) -> str:
        var = self._user_symbol(ctx.symbol()) if ctx.symbol() is not None else self._fresh("n")
        v = _ident(var)
        text = v + self._labels(ctx.nodeLabels()) + self._properties(ctx.properties())
        if check:
            scoped.append(f"{v}.ontology_id = ${OID_PARAM}")
            self.pending.append(f"CASE WHEN {v} IS NULL THEN NULL ELSE coalesce({v}.id, '') END")
        return f"({text})"

    def _labels(self, ctx) -> str:
        if ctx is None:
            return ""
        return "".join(":" + _ident(_name_text(n)) for n in ctx.name())

    def _properties(self, ctx) -> str:
        if ctx is None:
            return ""
        if ctx.mapLit() is None:
            raise CypherRejected("pattern properties must be a map literal")
        return " " + self._map(ctx.mapLit())

    def _relationship(self, ctx, scoped: list[str], check: bool) -> str:
        detail = ctx.relationDetail()
        inner = ""
        if detail is not None:
            rng = detail.rangeLit()
            if rng is not None and detail.symbol() is not None:
                raise CypherRejected("name the path (p = ...) instead of a variable-length relationship")
            if rng is None:
                var = self._user_symbol(detail.symbol()) if detail.symbol() is not None else self._fresh("r")
            else:
                var = None
            types = detail.relationshipTypes()
            inner = _ident(var) if var else ""
            if types is not None:
                inner += ":" + "|".join(_ident(_name_text(n)) for n in types.name())
            if rng is not None:
                inner += self._range(rng)
            inner += self._properties(detail.properties())
            if check and var is not None:
                scoped.append(f"{_ident(var)}.ontology_id = ${OID_PARAM}")
        else:
            var = self._fresh("r")
            inner = _ident(var)
            if check:
                scoped.append(f"{_ident(var)}.ontology_id = ${OID_PARAM}")
        left = "<-" if ctx.LT() is not None else "-"
        right = "->" if ctx.GT() is not None else "-"
        return f"{left}[{inner}]{right}"

    def _range(self, ctx) -> str:
        nums = [_number(n.getText()) for n in ctx.numLit()]
        has_range = ctx.RANGE() is not None
        if not has_range:
            if not nums:
                raise CypherRejected(f"variable-length relationships need an upper bound <= {MAX_HOPS}")
            low = high = nums[0]
        else:
            range_pos = ctx.RANGE().getSymbol().tokenIndex
            low = next((_number(n.getText()) for n in ctx.numLit() if n.start.tokenIndex < range_pos), 1)
            highs = [_number(n.getText()) for n in ctx.numLit() if n.start.tokenIndex > range_pos]
            if not highs:
                raise CypherRejected(f"variable-length relationships need an upper bound <= {MAX_HOPS}")
            high = highs[0]
        if not (isinstance(low, int) and isinstance(high, int)) or low < 0 or high > MAX_HOPS or low > high:
            raise CypherRejected(f"variable-length relationships need bounds within 0..{MAX_HOPS}")
        return f"*{low}..{high}"

    # ── 投影 ──────────────────────────────────────────────────────
    def _with(self, ctx) -> str:
        text = "WITH " + self._projection(ctx.projectionBody(), final=False)
        if ctx.where() is not None:
            text += " WHERE " + self._expr(ctx.where().expression())
        return text

    def _return(self, ctx) -> str:
        return "RETURN " + self._projection(ctx.projectionBody(), final=True)

    def _projection(self, ctx, final: bool) -> str:
        items_ctx = ctx.projectionItems()
        if items_ctx.MULT() is not None:
            raise CypherRejected("'*' projections are not allowed; name the columns")
        before = self.aggregates_seen
        items = []
        for item in items_ctx.projectionItem():
            expr = self._expr(item.expression())
            if item.symbol() is not None:
                alias = self._user_symbol(item.symbol())
            else:
                alias = _source_text(item.expression())
                if alias.startswith("__"):
                    raise CypherRejected("identifiers starting with '__' are reserved")
            items.append(f"{expr} AS {_ident(alias)}")
        distinct = ctx.DISTINCT() is not None
        collapses = distinct or self.aggregates_seen > before
        if collapses:
            if self.row_restricted:
                raise CypherRejected("aggregation and DISTINCT are not allowed under a row policy")
            self.fully_witnessed = False
            self.pending, self.carried = [], []
        else:
            items.extend(f"{_ident(c)} AS {_ident(c)}" for c in self.carried)
            for witness in self.pending:
                column = self._fresh("w")
                items.append(f"{witness} AS {_ident(column)}")
                self.carried.append(column)
            self.pending = []
        text = ("DISTINCT " if distinct else "") + ", ".join(items)
        if ctx.orderSt() is not None:
            text += " ORDER BY " + ", ".join(self._order_item(o) for o in ctx.orderSt().orderItem())
        if ctx.skipSt() is not None:
            text += " SKIP " + self._bind(self._int_arg(ctx.skipSt().expression(), "SKIP"))
        limit = self._int_arg(ctx.limitSt().expression(), "LIMIT") if ctx.limitSt() is not None else None
        if final:
            limit = MAX_LIMIT if limit is None else min(limit, MAX_LIMIT)
        if limit is not None:
            text += " LIMIT " + self._bind(limit)
        return text

    def _order_item(self, ctx) -> str:
        text = self._expr(ctx.expression())
        if ctx.DESC() is not None or ctx.DESCENDING() is not None:
            text += " DESC"
        return text

    def _int_arg(self, ctx, clause: str) -> int:
        text = ctx.getText()
        if re.fullmatch(r"[0-9]+", text):
            return int(text)
        value = self.user_params.get(text[1:]) if text.startswith("$") else None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        raise CypherRejected(f"{clause} must be an integer literal or integer parameter")

    # ── 表达式 ────────────────────────────────────────────────────
    def _expr(self, ctx) -> str:
        method = getattr(self, "_e_" + type(ctx).__name__.removesuffix("Context"), None)
        if method is None:
            raise CypherRejected(f"unsupported expression: {ctx.getText()[:40]}")
        return method(ctx)

    def _chain(self, ctx, ops: dict[int, str]) -> str:
        out = []
        for child in ctx.getChildren():
            if isinstance(child, TerminalNode):
                out.append(ops[child.getSymbol().type])
            else:
                out.append(self._expr(child))
        return out[0] if len(out) == 1 else "(" + " ".join(out) + ")"

    def _e_Expression(self, ctx):
        return self._chain(ctx, {P.OR: "OR"})

    def _e_XorExpression(self, ctx):
        return self._chain(ctx, {P.XOR: "XOR"})

    def _e_AndExpression(self, ctx):
        return self._chain(ctx, {P.AND: "AND"})

    def _e_NotExpression(self, ctx):
        inner = self._expr(ctx.comparisonExpression())
        for _ in ctx.NOT():
            inner = f"(NOT {inner})"
        return inner

    def _e_ComparisonExpression(self, ctx):
        operands = [self._expr(o) for o in ctx.stringListNullExpression()]
        signs = [s.getText() for s in ctx.comparisonSigns()]
        if not signs:
            return operands[0]
        pairs = [f"{operands[i]} {signs[i]} {operands[i + 1]}" for i in range(len(signs))]
        return "(" + " AND ".join(pairs) + ")"

    def _e_StringListNullExpression(self, ctx):
        left = self._expr(ctx.addSubExpression())
        if ctx.stringExpression() is not None:
            s = ctx.stringExpression()
            prefix = s.stringExpPrefix()
            op = "STARTS WITH" if prefix.STARTS() else "ENDS WITH" if prefix.ENDS() else "CONTAINS"
            return f"({left} {op} {self._expr(s.addSubExpression())})"
        if ctx.inExpression() is not None:
            return f"({left} IN {self._expr(ctx.inExpression().addSubExpression())})"
        if ctx.nullExpression() is not None:
            return f"({left} IS {'NOT ' if ctx.nullExpression().NOT() else ''}NULL)"
        return left

    def _e_AddSubExpression(self, ctx):
        return self._chain(ctx, {P.PLUS: "+", P.SUB: "-"})

    def _e_MultDivExpression(self, ctx):
        return self._chain(ctx, {P.MULT: "*", P.DIV: "/", P.MOD: "%"})

    def _e_PowerExpression(self, ctx):
        return self._chain(ctx, {P.CARET: "^"})

    def _e_UnaryAddSubExpression(self, ctx):
        inner = self._expr(ctx.atomicExpression())
        if ctx.SUB() is not None:
            return f"(-{inner})"
        return inner

    def _e_AtomicExpression(self, ctx):
        text = self._expr(ctx.propertyOrLabelExpression())
        for lst in ctx.listExpression():
            exprs = lst.expression()
            if lst.RANGE() is None:
                text += f"[{self._expr(exprs[0])}]"
            else:
                range_pos = lst.RANGE().getSymbol().tokenIndex
                lo = next((self._expr(e) for e in exprs if e.start.tokenIndex < range_pos), "")
                hi = next((self._expr(e) for e in exprs if e.start.tokenIndex > range_pos), "")
                text += f"[{lo}..{hi}]"
        return text

    def _e_PropertyOrLabelExpression(self, ctx):
        text = self._expr(ctx.propertyExpression())
        if ctx.nodeLabels() is not None:
            return f"({text}{self._labels(ctx.nodeLabels())})"
        return text

    def _e_PropertyExpression(self, ctx):
        text = self._atom(ctx.atom())
        for name in ctx.name():
            text += "." + _ident(_name_text(name))
        return text

    def _atom(self, ctx) -> str:
        if ctx.literal() is not None:
            return self._literal(ctx.literal())
        if ctx.parameter() is not None:
            return self._parameter(ctx.parameter())
        if ctx.symbol() is not None:
            return _ident(self._user_symbol(ctx.symbol()))
        if ctx.parenthesizedExpression() is not None:
            return "(" + self._expr(ctx.parenthesizedExpression().expression()) + ")"
        if ctx.functionInvocation() is not None:
            return self._function(ctx.functionInvocation())
        if ctx.countAll() is not None:
            self.aggregates_seen += 1
            return "count(*)"
        if ctx.caseExpression() is not None:
            return self._case(ctx.caseExpression())
        raise CypherRejected(
            "pattern predicates, comprehensions, quantifiers and subqueries are not allowed: "
            + ctx.getText()[:40])

    def _literal(self, ctx) -> str:
        if ctx.boolLit() is not None:
            return "true" if ctx.boolLit().TRUE() is not None else "false"
        if ctx.NULL_W() is not None:
            return "null"
        if ctx.numLit() is not None:
            return self._bind(_number(ctx.numLit().getText()))
        if ctx.stringLit() is not None or ctx.charLit() is not None:
            return self._bind(_unescape(ctx.getText()[1:-1]))
        if ctx.listLit() is not None:
            chain = ctx.listLit().expressionChain()
            return "[" + (", ".join(self._expr(e) for e in chain.expression()) if chain else "") + "]"
        return self._map(ctx.mapLit())

    def _map(self, ctx) -> str:
        pairs = [f"{_ident(_name_text(p.name()))}: {self._expr(p.expression())}" for p in ctx.mapPair()]
        return "{" + ", ".join(pairs) + "}"

    def _parameter(self, ctx) -> str:
        if ctx.symbol() is None:
            raise CypherRejected("positional parameters are not allowed")
        name = _name_text(ctx.symbol())
        if not _PARAM_NAME.match(name) or name.startswith("__"):
            raise CypherRejected(f"invalid parameter name: {name}")
        if name not in self.user_params:
            raise CypherRejected(f"missing parameter: {name}")
        bound = f"__u_{name}"
        self.params[bound] = self.user_params[name]
        return "$" + _ident(bound)

    def _function(self, ctx) -> str:
        parts = [_name_text(s) for s in ctx.invocationName().symbol()]
        if len(parts) != 1:
            raise CypherRejected(f"function not allowed: {'.'.join(parts)}")
        key = parts[0].lower()
        if key in _AGGREGATES:
            name = _AGGREGATES[key]
            self.aggregates_seen += 1
        elif key in _FUNCTIONS:
            name = _FUNCTIONS[key]
            if ctx.DISTINCT() is not None:
                raise CypherRejected("DISTINCT is only allowed inside aggregates")
        else:
            raise CypherRejected(f"function not allowed: {parts[0]}")
        chain = ctx.expressionChain()
        args = ", ".join(self._expr(e) for e in chain.expression()) if chain else ""
        return f"{name}({'DISTINCT ' if ctx.DISTINCT() is not None else ''}{args})"

    def _case(self, ctx) -> str:
        out = ["CASE"]
        for child in ctx.getChildren():
            if isinstance(child, TerminalNode):
                token = child.getSymbol().type
                out.append({P.CASE: "", P.WHEN: "WHEN", P.THEN: "THEN", P.ELSE: "ELSE", P.END: "END"}[token])
            else:
                out.append(self._expr(child))
        return "(" + " ".join(t for t in out if t) + ")"


def _source_text(ctx) -> str:
    stream = ctx.start.getInputStream()
    return stream.getText(ctx.start.start, ctx.stop.stop)


def compile_user_cypher(query: str, user_params: dict | None, ontology_id: str,
                        row_restricted: bool = False) -> CompiledQuery:
    """把用户 / 模型的 Cypher 编译成隔离到 `ontology_id` 的查询；不在子集内时抛 CypherRejected。"""
    lexer = CypherLexer(InputStream(query))
    lexer.removeErrorListeners()
    lexer.addErrorListener(_RaiseOnError())
    parser = P(CommonTokenStream(lexer))
    parser.removeErrorListeners()
    parser.addErrorListener(_RaiseOnError())
    script = parser.script()

    compiler = _Compiler(user_params or {}, row_restricted)
    text = compiler.compile(script)
    params = {**compiler.params, OID_PARAM: ontology_id}
    return CompiledQuery(text, params, compiler.carried, compiler.fully_witnessed)


def _witness_ids(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return [v for item in value for v in _witness_ids(item)]
    return [value]


def verified_rows(rows: list[dict], compiled: CompiledQuery, known_ids) -> list[dict]:
    """丢弃见证了任何 SQL 中不存在（或不属于本体）的节点的行，并去掉见证列。

    `known_ids(ids) -> set` 返回其中属于本体的 id。空字符串表示节点没有 id，不会被认可。"""
    wanted = {i for row in rows for c in compiled.witness_columns for i in _witness_ids(row.get(c))}
    known = known_ids(wanted) if wanted else set()
    out = []
    for row in rows:
        ids = [i for c in compiled.witness_columns for i in _witness_ids(row.get(c))]
        if all(i in known for i in ids):
            out.append({k: v for k, v in row.items() if k not in compiled.witness_columns})
    return out
