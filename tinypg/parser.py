"""From SQL text to PostgreSQL 19's raw parse tree (lesson 22).

PostgreSQL parses in two steps before it looks at any table. The scanner
(scan.l) cuts the text into tokens, and the grammar (gram.y, 20,000 lines
for bison) puts them together into a tree of nodes. The tree says what was
written and where, not what it means: no table, column, function or type is
looked up (the comment at the top of parser.c says why).

Here: the scanner, and a parser written by hand for a part of SELECT. The
clauses have a function each, and expressions are parsed by precedence
climbing with the levels of gram.y's table. out() writes the tree as the
server's nodeToString() does, so that the two can be compared. Not here,
and refused with NotInSubset: statements other than SELECT, sub-selects,
set operations, WITH, window functions, CASE, BETWEEN, arrays, casts with
type modifiers, and the many constructs with a syntax of their own.
"""

import re
from dataclasses import dataclass, field, fields
from typing import Any, NamedTuple

from .keywords import AS_LABEL, COL_NAME, KEYWORDS, TYPE_FUNC_NAME, UNRESERVED


class ParseError(Exception):
    """A syntax error, with the server's message and the byte it points at."""

    def __init__(self, message, location):
        super().__init__(message)
        self.location = location


class NotInSubset(Exception):
    """PostgreSQL may well accept this; tinypg has no rule for it."""


# -- the scanner (scan.l) --

class Token(NamedTuple):
    """kind: IDENT, ICONST, FCONST, SCONST, Op, EOF, a keyword in lower
    case, or the character or operator itself."""
    kind: str
    value: Any
    location: int
    text: str


SPACE = re.compile(r"(?:[ \t\n\r\f\v]|--[^\n\r]*)+")
IDENTIFIER = re.compile(r"[A-Za-z\x80-\xff_][A-Za-z\x80-\xff_0-9$]*")
QUOTED = re.compile(r'"((?:[^"]|"")*)"')
STRING = re.compile(r"'((?:[^']|'')*)'")
INT = r"[0-9](?:_?[0-9])*"
NUMBER = re.compile(rf"(?:{INT}(?:\.(?!\.)(?:{INT})?)?|\.{INT})(?:[Ee][-+]?{INT})?")
OPERATOR = re.compile(r"[~!@#^&|`?+\-*/%<>=]+")
SELF = ",()[].;:+-*/%^<>="
COMPARISONS = ("<", ">", "=", "<=", ">=", "<>")
OTHER_LITERALS = re.compile(r"[EeBbXxNn]'|[Uu]&['\"]|\$|0[xXoObB]")


def to_text(latin):
    """The scanner reads bytes, one character for each; this is the text."""
    return latin.encode("latin-1").decode("utf-8")


def skip_space(s, pos):
    """Spaces and comments; /* */ comments nest."""
    while True:
        if m := SPACE.match(s, pos):
            pos = m.end()
        if not s.startswith("/*", pos):
            return pos
        start, depth = pos, 0
        while True:
            if s.startswith("/*", pos):
                depth, pos = depth + 1, pos + 2
            elif s.startswith("*/", pos):
                depth, pos = depth - 1, pos + 2
                if depth == 0:
                    break
            elif pos >= len(s):
                raise ParseError(f'unterminated /* comment at or near "{to_text(s[start:])}"', start)
            else:
                pos += 1


def operator_length(op):
    """An operator stops before a comment, and one made only of the SQL
    standard's characters can't end in + or -, so that a=-1 works."""
    ends = [i for i in (op.find("/*"), op.find("--")) if i > 0]
    n = min(ends, default=len(op))
    if not set(op[:n]) & set("~!@#^&|`?%"):
        while n > 1 and op[n - 1] in "+-":
            n -= 1
    return n


def scan(sql):
    """The tokens of a text. Locations count bytes, from 0."""
    s = sql.encode("utf-8").decode("latin-1")
    tokens, pos = [], 0

    def add(kind, value, end):
        nonlocal pos
        tokens.append(Token(kind, value, pos, to_text(s[pos:end])))
        pos = end

    while (pos := skip_space(s, pos)) < len(s):
        if m := OTHER_LITERALS.match(s, pos):
            raise NotInSubset(f"a literal that starts with {m[0]}")
        if m := IDENTIFIER.match(s, pos):
            word = re.sub("[A-Z]+", lambda c: c[0].lower(), m[0])
            if word in KEYWORDS:
                add(word, word, m.end())
            else:
                add("IDENT", clip(word), m.end())
        elif m := QUOTED.match(s, pos):
            if not m[1]:
                raise ParseError('zero-length delimited identifier at or near """"', pos)
            add("IDENT", clip(m[1].replace('""', '"')), m.end())
        elif m := STRING.match(s, pos):
            add("SCONST", to_text(m[1].replace("''", "'")), m.end())
        elif s[pos] in "'\"":
            what = "string" if s[pos] == "'" else "identifier"
            raise ParseError(f'unterminated quoted {what} at or near "{to_text(s[pos:])}"', pos)
        elif m := NUMBER.match(s, pos):
            junk = re.compile(r"[Ee][-+]").match(s, m.end()) or IDENTIFIER.match(s, m.end())
            if junk:
                raise ParseError("trailing junk after numeric literal at or near"
                                 f' "{to_text(s[pos:junk.end()])}"', pos)
            value = m[0].replace("_", "")
            if value.isdigit() and int(value) < 2 ** 31:
                add("ICONST", int(value), m.end())
            else:
                add("FCONST", m[0], m.end())
        elif s.startswith("::", pos):
            add("::", "::", pos + 2)
        elif m := OPERATOR.match(s, pos):
            op = m[0][:operator_length(m[0])]
            value = "<>" if op == "!=" else op
            own = op in SELF or value in COMPARISONS
            add(value if own else "Op", value, pos + len(op))
        else:
            add(s[pos], s[pos], pos + 1)
    tokens.append(Token("EOF", None, pos, ""))
    return tokens


LOOK_AHEAD = {"not": ("between", "in", "like", "ilike", "similar"), "nulls": ("first", "last")}


def filtered(tokens):
    """base_yylex(): the grammar sees one token ahead, which is too little
    after a NOT or a NULLS. So these get another kind when the next word
    makes them part of NOT IN or NULLS FIRST. (The server does the same for
    three more words.)"""
    return [t._replace(kind=t.kind + "_la") if after and after.kind in LOOK_AHEAD.get(t.kind, ())
            else t for t, after in zip(tokens, tokens[1:] + [None])]


def clip(name):
    """A name has at most 63 bytes (NAMEDATALEN - 1)."""
    return name.encode("latin-1")[:63].decode("utf-8", "ignore")


# -- the nodes (parsenodes.h, primnodes.h), fields in the server's order --

class String(str):
    """A string that is a node of its own, as in a list of names."""


@dataclass
class A_Star:
    pass


@dataclass
class ColumnRef:
    fields: list
    location: int


@dataclass
class A_Const:
    val: Any                             # int, Float, String, bool or None
    location: int


class Float(str):
    """A number that is not an int4, kept as it was written."""


@dataclass
class A_Expr:
    kind: str                            # "", "IN", "LIKE" or "ILIKE"
    name: list
    lexpr: Any
    rexpr: Any
    location: int
    rexpr_list_start: int = 0
    rexpr_list_end: int = 0


@dataclass
class BoolExpr:
    boolop: str
    args: list
    location: int


@dataclass
class NullTest:
    arg: Any
    nulltesttype: int                    # 0: IS NULL, 1: IS NOT NULL
    argisrow: bool
    location: int


@dataclass
class TypeName:
    names: list
    location: int
    typeOid: int = 0
    setof: bool = False
    pct_type: bool = False
    typmods: list = None
    typemod: int = -1
    arrayBounds: list = None


@dataclass
class TypeCast:
    arg: Any
    typeName: TypeName
    location: int


@dataclass
class FuncCall:
    funcname: list
    args: list
    location: int
    agg_order: list = None
    agg_filter: Any = None
    over: Any = None
    ignore_nulls: int = 0
    agg_within_group: bool = False
    agg_star: bool = False
    agg_distinct: bool = False
    func_variadic: bool = False
    funcformat: int = 0


@dataclass
class ResTarget:
    name: str
    indirection: list
    val: Any
    location: int


@dataclass
class Alias:
    aliasname: str
    colnames: list


@dataclass
class RangeVar:
    catalogname: str
    schemaname: str
    relname: str
    alias: Alias
    location: int
    inh: bool = True
    relpersistence: str = "p"


@dataclass
class JoinExpr:
    jointype: int                        # 0 inner, 1 left, 2 full, 3 right
    isNatural: bool
    larg: Any
    rarg: Any
    quals: Any
    usingClause: list = None
    join_using_alias: Any = None
    alias: Any = None
    rtindex: int = 0


@dataclass
class SortBy:
    node: Any
    sortby_dir: int                      # 0 nothing said, 1 ASC, 2 DESC
    sortby_nulls: int                    # 0 nothing said, 1 FIRST, 2 LAST
    useOp: list = None
    location: int = -1


@dataclass
class SelectStmt:
    distinctClause: list = None
    intoClause: Any = None
    targetList: list = field(default_factory=list)
    fromClause: list = None
    whereClause: Any = None
    groupClause: list = None
    groupDistinct: bool = False
    havingClause: Any = None
    windowClause: list = None
    valuesLists: list = None
    sortClause: list = None
    limitOffset: Any = None
    limitCount: Any = None
    limitOption: int = 0
    lockingClause: list = None
    withClause: Any = None
    op: int = 0
    all: bool = False
    larg: Any = None
    rarg: Any = None


@dataclass
class RawStmt:
    stmt: Any
    stmt_location: int
    stmt_len: int


# -- the grammar (gram.y) --

# Precedence, lowest first, as in gram.y's %left, %right and %nonassoc lines.
OR, AND, NOT, IS, COMPARE, IN_LIKE, ANY_OP, ADD, MUL, POWER, UMINUS, CAST = range(1, 13)
BINARY = {"or": OR, "and": AND, "is": IS, "in": IN_LIKE, "like": IN_LIKE, "ilike": IN_LIKE,
          "not_la": IN_LIKE,
          "Op": ANY_OP, "+": ADD, "-": ADD, "*": MUL, "/": MUL, "%": MUL, "^": POWER, "::": CAST,
          **dict.fromkeys(COMPARISONS, COMPARE)}
LIKE_OPS = {"like": "~~", "ilike": "~~*"}
TYPES = {"int": "int4", "integer": "int4", "smallint": "int2", "bigint": "int8",
         "real": "float4", "decimal": "numeric", "dec": "numeric", "numeric": "numeric",
         "boolean": "bool"}
JOIN_TYPES = {"inner": 0, "left": 1, "full": 2, "right": 3}

# What can come after a complete column of a SELECT.
AFTER_TARGET = (",", "from", "where", "group", "having", "order", "limit", "offset", ";", "EOF")

# Words and signs that start something the full grammar has and this one lacks.
ELSEWHERE = frozenset("""
all analyse analyze any array asymmetric at between binary case cast collate collation current_catalog
current_date current_role current_schema current_time current_timestamp current_user escape except
fetch filter for grouping intersect into isnull lateral localtime localtimestamp natural notnull only
operator order over overlaps rows row select similar some symmetric table tablesample union user using
values variadic window with within session_user system_user [ => :
""".split())


class Parser:
    def __init__(self, sql):
        self.tokens = filtered(scan(sql))
        self.at = 0

    # tokens

    @property
    def token(self):
        return self.tokens[self.at]

    def next(self):
        self.at += 1
        return self.tokens[self.at - 1]

    def accept(self, *kinds):
        """The next token if it is one of these, else None."""
        return self.next() if self.token.kind in kinds else None

    def expect(self, kind):
        return self.accept(kind) or self.fail()

    def fail(self):
        t = self.token
        if t.kind in ELSEWHERE:
            raise NotInSubset(f'"{t.text}" at byte {t.location}')
        if t.kind == "EOF":
            raise ParseError("syntax error at end of input", t.location)
        raise ParseError(f'syntax error at or near "{t.text}"', t.location)

    # statements

    def statements(self):
        """stmtmulti: statements with ; between them, some of them empty."""
        out = []
        while True:
            if self.token.kind not in (";", "EOF"):
                start = self.token.location
                out.append(RawStmt(self.select(), start, 0))
                if self.token.kind == ";":
                    out[-1].stmt_len = self.token.location - start
            if self.accept("EOF"):
                return out
            self.expect(";")

    def select(self):
        if self.token.kind != "select" and self.token.kind in KEYWORDS:
            raise NotInSubset(f"a statement that starts with {self.token.text}")
        self.expect("select")
        s = SelectStmt()
        if self.accept("distinct"):
            if self.token.kind == "on":
                raise NotInSubset("DISTINCT ON")
            s.distinctClause = [None]
        else:
            self.accept("all")
        if s.distinctClause or self.token.kind not in AFTER_TARGET[1:]:
            s.targetList = self.list_of(self.target)
        if self.accept("from"):
            s.fromClause = self.list_of(self.table_ref)
        if self.accept("where"):
            s.whereClause = self.a_expr()
        if self.accept("group"):
            self.expect("by")
            s.groupClause = self.list_of(self.a_expr)
        if self.accept("having"):
            s.havingClause = self.a_expr()
        if self.accept("order"):
            self.expect("by")
            s.sortClause = self.list_of(self.sortby)
        while word := self.accept("limit", "offset"):
            name = "limitCount" if word.kind == "limit" else "limitOffset"
            if getattr(s, name) is not None:
                self.at -= 1
                self.fail()
            setattr(s, name, self.a_expr())
        return s

    def list_of(self, item):
        out = [item()]
        while self.accept(","):
            out.append(item())
        return out

    def target(self):
        """target_el: an expression, perhaps with a label. Without AS the
        label can be any word but those of AS_LABEL."""
        t = self.token
        if self.accept("*"):
            return ResTarget(None, None, ColumnRef([A_Star()], t.location), t.location)
        val, name = self.a_expr(in_target=True), None
        if self.accept("as"):
            name = self.name(KEYWORDS)
        elif self.token.kind == "IDENT" or self.token.kind in KEYWORDS - AS_LABEL:
            name = self.next().value
        return ResTarget(name, None, val, t.location)

    def name(self, words=UNRESERVED | COL_NAME):
        """ColId: a name, or a keyword that isn't reserved here."""
        if self.token.kind == "IDENT" or self.token.kind in words:
            return self.next().value
        self.fail()

    def sortby(self):
        node = self.a_expr()
        word = self.accept("asc", "desc")
        nulls = 0
        if self.accept("nulls_la"):
            nulls = 1 if self.next().kind == "first" else 2
        return SortBy(node, {None: 0, "asc": 1, "desc": 2}[word and word.kind], nulls)

    # FROM

    def table_ref(self):
        """Tables joined from left to right. A join that needs an ON takes
        every join up to that ON as its right side."""
        left = self.relation()
        while word := self.accept("join", "cross", *JOIN_TYPES):
            if word.kind != "join":
                if word.kind in ("left", "right", "full"):
                    self.accept("outer")
                self.expect("join")
            if word.kind == "cross":
                left = JoinExpr(0, False, left, self.relation(), None)
                continue
            right = self.table_ref()
            self.expect("on")
            left = JoinExpr(JOIN_TYPES.get(word.kind, 0), False, left, right, self.a_expr())
        return left

    def relation(self):
        start = self.token.location
        if self.token.kind == "(":
            raise NotInSubset("parentheses in FROM")
        if self.accept(*TYPE_FUNC_NAME):  # only as a function, left(...)
            if self.token.kind not in ("(", "."):
                self.fail()
            raise NotInSubset("a function in FROM")
        names = [self.name()]
        while self.accept("."):
            names.append(self.name(KEYWORDS))
        if self.token.kind == "(" or len(names) > 3:
            raise NotInSubset("a function in FROM, or a name of more than three parts")
        alias = None
        if self.accept("as") or self.token.kind == "IDENT" or self.token.kind in UNRESERVED | COL_NAME:
            alias = Alias(self.name(), None)
            if self.token.kind == "(":
                raise NotInSubset("column names in an alias")
        catalog, schema, rel = [None] * (3 - len(names)) + names
        return RangeVar(catalog, schema, rel, alias, start)

    # expressions

    def a_expr(self, lowest=OR, in_target=False):
        """Precedence climbing: an operand, and then every operator that
        binds at least as tightly as lowest, each with its right side."""
        left = self.operand()
        chained = 0
        while True:
            op = self.token
            level = BINARY.get(op.kind, 0)
            if level < lowest or not level:
                return left
            if in_target and op.kind in KEYWORDS and self.tokens[self.at + 1].kind in AFTER_TARGET:
                return left             # SELECT 1 or: a column named "or"
            if level == chained:         # %nonassoc: a < b < c is an error
                self.fail()
            self.next()
            left, chained = self.operator(op, level, left)

    def operator(self, op, level, left):
        """The node for an operator whose left side is known. Also returns
        the level if the same level may not follow at once."""
        negated = op.kind == "not_la"
        word = op.kind
        if negated:
            word = self.next().kind
            if word not in ("in", "like", "ilike"):
                raise NotInSubset(f"NOT {word.upper()}")
        if word == "is":
            no = self.accept("not")
            if self.token.kind != "null":
                raise NotInSubset("IS with something other than NULL")
            self.next()
            return NullTest(left, 1 if no else 0, False, op.location), 0
        if word == "in":
            start = self.expect("(").location
            args = self.list_of(self.a_expr)
            end = self.expect(")").location
            return A_Expr("IN", [String("<>" if negated else "=")], left, args, op.location,
                          start, end), 0
        if word == "::":
            return TypeCast(left, self.type_name(), op.location), 0
        right = self.a_expr(level + 1)
        if word in ("and", "or"):
            if isinstance(left, BoolExpr) and left.boolop == word:
                left.args.append(right)  # a AND b AND c is one node
                return left, 0
            return BoolExpr(word, [left, right], op.location), 0
        if word in LIKE_OPS:
            name = String(("!" if negated else "") + LIKE_OPS[word])
            return A_Expr(word.upper(), [name], left, right, op.location), level
        return (A_Expr("", [String(op.value)], left, right, op.location),
                level if level == COMPARE else 0)

    def operand(self):
        """A prefix operator and its operand, or a c_expr."""
        t = self.token
        if self.accept("not", "not_la"):
            return BoolExpr("not", [self.a_expr(NOT)], t.location)
        if self.accept("-", "+"):
            return negate(self.a_expr(UMINUS), t) if t.kind == "-" else A_Expr(
                "", [String("+")], None, self.a_expr(UMINUS), t.location)
        if self.accept("Op"):
            return A_Expr("", [String(t.value)], None, self.a_expr(ANY_OP + 1), t.location)
        if self.accept("("):
            if self.token.kind == "select":
                raise NotInSubset("a sub-select")
            inner = self.a_expr()
            if self.token.kind == ",":
                raise NotInSubset("a row in parentheses")
            self.expect(")")
            return inner                 # parentheses leave no trace
        if self.accept("ICONST"):
            return A_Const(t.value, t.location)
        if self.accept("FCONST"):
            return A_Const(Float(t.value), t.location)
        if self.accept("SCONST"):
            return A_Const(String(t.value), t.location)
        if self.accept("true", "false"):
            return A_Const(t.kind == "true", t.location)
        if self.accept("null"):
            return A_Const(None, t.location)
        return self.column_or_function()

    def column_or_function(self):
        t = self.token
        names = [self.name(UNRESERVED | COL_NAME | TYPE_FUNC_NAME)]
        while self.accept("."):
            names.append(A_Star() if self.accept("*") else self.name(KEYWORDS))
            if isinstance(names[-1], A_Star):
                break
        names = [n if isinstance(n, A_Star) else String(n) for n in names]
        if self.token.kind == "SCONST":
            raise NotInSubset("a constant of a named type")
        if self.token.kind == "(":
            if len(names) == 1 and t.kind in COL_NAME:
                raise NotInSubset(f"{t.text}(), which has a syntax of its own")
            self.next()
            return self.arguments(names, t.location)
        if len(names) == 1 and t.kind in TYPE_FUNC_NAME:
            self.fail()
        return ColumnRef(names, t.location)

    def arguments(self, names, location):
        call = FuncCall(names, None, location)
        if self.accept("*"):
            call.agg_star = True
        elif self.token.kind != ")":
            if self.accept("distinct"):
                call.agg_distinct = True
            call.args = self.list_of(self.a_expr)
        self.expect(")")
        if self.token.kind in ("over", "filter", "within"):
            self.fail()
        return call

    def type_name(self):
        t = self.token
        if t.kind in TYPES:
            names = ["pg_catalog", TYPES[self.next().kind]]
        elif t.kind in COL_NAME:
            raise NotInSubset(f"the type {t.text}")
        else:
            names = [self.name(UNRESERVED | TYPE_FUNC_NAME)]
            while self.accept("."):
                names.append(self.name(KEYWORDS))
        if self.token.kind in ("(", "["):
            raise NotInSubset("a type with a modifier, or an array")
        return TypeName([String(n) for n in names], t.location)


def negate(node, minus):
    """doNegate(): a minus before a number becomes part of the number."""
    if isinstance(node, A_Const):
        node.location = minus.location   # for every constant, as the server does
        if type(node.val) is int:
            node.val = -node.val
            return node
        if isinstance(node.val, Float):
            node.val = Float(node.val[1:] if node.val[0] == "-" else "-" + node.val)
            return node
    return A_Expr("", [String("-")], None, node, minus.location)


def parse(sql):
    """raw_parser(): the list of RawStmts of a text."""
    return Parser(sql).statements()


# -- the tree as text (outfuncs.c) --

def token_text(s):
    """outToken(): a backslash where the server's reader needs one."""
    if s == "":
        return '""'
    first = s[0] in '<"' or re.match(r"[0-9]|[-+][0-9.]", s)
    return ("\\" if first else "") + re.sub(r"([ \n\t(){}\\])", r"\\\1", s)


LAST = ("rexpr_list_start", "rexpr_list_end", "location")


def out(x):
    """nodeToString()."""
    if x is None or x == []:
        return "<>"
    if isinstance(x, list):
        return "(" + " ".join(map(out, x)) + ")"
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, String):
        return f'"{token_text(x) if x else ""}"'
    if isinstance(x, (int, Float)):
        return str(x)
    if isinstance(x, str):
        return token_text(x)
    parts = [type(x).__name__.upper()]
    if isinstance(x, A_Const) and x.val is None:
        return f"{{A_CONST NULL :location {x.location}}}"
    names = [f.name for f in fields(x)]
    if isinstance(x, A_Expr):
        names.remove("kind")
        parts += [x.kind] if x.kind else []
    names.sort(key=lambda n: LAST.index(n) + 1 if n in LAST else 0)
    if isinstance(x, RangeVar):
        names = ["catalogname", "schemaname", "relname", "inh", "relpersistence", "alias", "location"]
    if isinstance(x, JoinExpr):
        names = ["jointype", "isNatural", "larg", "rarg", "usingClause", "join_using_alias",
                 "quals", "alias", "rtindex"]
    return "{" + " ".join(parts + [f":{n} {out(getattr(x, n))}" for n in names]) + "}"


def label(x):
    """One line for a node: its type, what it says, and where it was."""
    name, at = type(x).__name__, getattr(x, "location", -1)
    says = {
        ColumnRef: lambda: ".".join("*" if isinstance(f, A_Star) else f for f in x.fields),
        A_Const: lambda: out(x.val) if x.val is not None else "NULL",
        A_Expr: lambda: f"{x.kind} {x.name[0]}".strip(),
        BoolExpr: lambda: x.boolop.upper(),
        NullTest: lambda: "IS NOT NULL" if x.nulltesttype else "IS NULL",
        TypeCast: lambda: ".".join(x.typeName.names),
        FuncCall: lambda: (".".join(x.funcname) + "(" + "DISTINCT " * x.agg_distinct
                           + "*" * x.agg_star + ")"),
        ResTarget: lambda: f"AS {x.name}" if x.name else "",
        RangeVar: lambda: (".".join(n for n in (x.catalogname, x.schemaname, x.relname) if n)
                           + (f" AS {x.alias.aliasname}" if x.alias else "")),
        JoinExpr: lambda: ("INNER", "LEFT", "FULL", "RIGHT")[x.jointype],
        SortBy: lambda: ("", "ASC", "DESC")[x.sortby_dir],
    }.get(type(x), lambda: "")()
    return " ".join(p for p in (name, says, f"@{at}" if at >= 0 else "") if p)


def children(x):
    """(field, node) for every node below this one."""
    for f in fields(x):
        value = getattr(x, f.name)
        for v in value if isinstance(value, list) else [value]:
            if hasattr(v, "__dataclass_fields__") and not isinstance(v, (A_Star, Alias, TypeName)):
                yield f.name, v


def tree(x, indent=0):
    """The tree for people to read: one node a line, empty fields left out."""
    lines, last = [" " * indent + label(x)], None
    for name, child in children(x):
        if isinstance(x, (SelectStmt, JoinExpr)):
            if name != last:
                lines.append(" " * (indent + 2) + name)
            lines += tree(child, indent + 4)
            last = name
        else:
            lines += tree(child, indent + 2)
    return lines
