"""The plain-language permission card: what permission, why, which steps.

What the card says
------------------
An approver decides on three things, and the card shows only those:

* a title that asks for one concrete permission — "本番 DB の読み取りの許可をください"
* why, in one sentence — the working AI's own ``description`` of the call
* the steps, in order — "本番 DB の `users` の `status` 列を変える (WHERE id=123)"

The steps are read from the command (tables, columns, files, hosts). The raw
script is not on the card; the approver opens it with a button.

The title must never be lighter than what runs
----------------------------------------------
With no caveat rows, the title is the line an approver acts on, so:

1. **Only a positively recognised read is a read.** A command, flag, verb,
   shell construct or SQL statement the parser does not recognise becomes at
   least "コマンドを実行する" — never "読む".
2. **Writes are found from tokens, for every command, first.** A redirect to
   anything but ``/dev/*`` is a file write whatever the command is.
3. **A full-text net backs up the parser.** It looks at the *unmasked* script
   (heredoc bodies included) for writes, deletes, service changes, pushes,
   outbound sends and command/process substitution. Any kind it finds that
   no step has becomes a step of its own, and the title is the heaviest step.
4. **Remembered file contents are dropped when the file is touched again**,
   and a PHP script only "runs the SQL" shown when every function it calls is
   on a small read-only allowlist.

Parsing works on the unmasked script so that masking cannot hide structure;
only multi-line private keys are masked first. Every line that leaves this
module is masked.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

#: Discord's embed description limit.
CARD_LIMIT = 4096
#: Longest single step line.
STEP_LIMIT = 200
#: Steps shown at most; the rest are counted.
MAX_STEPS = 8

# ---------------------------------------------------------------------------
# Secret masking
# ---------------------------------------------------------------------------

_VALUE = r"(\"[^\"]*\"|'[^']*'|[^\s'\";&|]+)"
_PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_PEM_RE, "-----PRIVATE KEY ***-----"),
    # Authorization headers first: the generic key rule would otherwise mask
    # only the scheme word ("Bearer") and leave the token itself.
    (re.compile(r"(?i)(authorization:\s*(?:bearer|token|basic)\s+)[^\s'\";&|]+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_-]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|"
            r"ACCESS[_-]?KEY|CREDENTIAL|MYSQL_PWD)[A-Z0-9_-]*)(\\?[\"']?\s*[=:]\s*)"
            r"(\\\"(?:[^\"\\]|\\[^\"])*\\\"|\"[^\"]*\"|'[^']*'|[^\s,}'\";&|()]+)"
        ),
        r"\1\2***",
    ),
    (re.compile(r"(?i)(--(?:password|passwd|token|secret|api-key)[\s=]+)" + _VALUE), r"\1***"),
    (re.compile(r"(\b(?:mysql\w*|mariadb\w*)\b[^\n|;]*?\s-p)(?!\s)" + _VALUE), r"\1***"),
    (re.compile(r"(\bsshpass\s+-p\s*)" + _VALUE), r"\1***"),
    (re.compile(r"(\s(?:-u|--user)\s+['\"]?[^:\s'\"]+:)[^\s'\"]+"), r"\1***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "gh*_***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "github_pat_***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "sk-***"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), "xox*-***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***"),
    (re.compile(r"(://[^/\s:@]+:)[^@\s/]+@"), r"\1***@"),
)


def mask_secrets(text: str) -> str:
    """Replace credentials of the common shapes with ``***``."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# ---------------------------------------------------------------------------
# Steps and their weight
# ---------------------------------------------------------------------------

#: Heaviest first. The title comes from the heaviest kind among the steps.
_KIND_ORDER = (
    "db_write",
    "service",
    "publish",
    "file",
    "send",
    "unknown",
    "db_read",
    "log",
    "read",
    "temp",
)
_TITLES = {
    "db_write": "{prod_db}DB の変更の許可をください",
    "service": "{prod}サービスを操作する許可をください",
    "publish": "GitHub への反映の許可をください",
    "file": "{prod}ファイルを変える許可をください",
    "send": "{prod}外部への送信の許可をください",
    "unknown": "{prod}コマンドを実行する許可をください",
    "db_read": "{prod_db}DB の読み取りの許可をください",
    "log": "{prod}ログを読む許可をください",
    "read": "{prod}情報を読む許可をください",
    "temp": "{prod}コマンドを実行する許可をください",
}
_KIND_LABELS = {
    "db_write": "DB の変更",
    "service": "サービスの操作",
    "publish": "GitHub への反映",
    "file": "ファイルの変更",
    "send": "外部への送信",
    "unknown": "読めないコマンド",
}


@dataclass
class _Step:
    text: str
    kind: str = "unknown"
    path: str = ""
    host: str = ""
    temp_upload: bool = False  # created by cat <<heredoc under /tmp
    keep_memory: bool = False  # does not invalidate remembered file contents


_PROD_RE = re.compile(r"(?i)prod")


def _place(host: str) -> str:
    if not host:
        return ""
    return "本番サーバー" if _PROD_RE.search(host) else f"`{host}`"


def _is_temp(path: str) -> bool:
    if not path.startswith("/tmp/") or ".." in path.split("/"):
        return False
    return posixpath.normpath(path).startswith("/tmp/")


def _short(text: str, limit: int = 60) -> str:
    text = mask_secrets(" ".join(text.split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


_SECRET_ASSIGN_RE = re.compile(
    r"(?i)^-{0,2}[A-Z0-9_-]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|"
    r"ACCESS[_-]?KEY|CREDENTIAL|MYSQL_PWD)[A-Z0-9_-]*="
)


def _cmdline(toks: list[str]) -> str:
    """A command shown as typed (shortened), so no argument is silently dropped."""
    shown: list[str] = []
    prev = ""
    for t in toks:
        if _SECRET_ASSIGN_RE.match(t):
            t = t.split("=", 1)[0] + "=***"
        elif re.match(r"^-p\S", t) and toks and toks[0].startswith(("mysql", "mariadb")):
            t = "-p***"
        elif prev in {"-u", "--user", "-p", "--password", "--token"} and (":" in t or prev != "-u"):
            t = (t.split(":", 1)[0] + ":***") if prev in {"-u", "--user"} else "***"
        shown.append(t)
        prev = t
    return f"`{_short(' '.join(shown), 120)}`"


# ---------------------------------------------------------------------------
# Splitting a shell script into commands
# ---------------------------------------------------------------------------

#: ``<<WORD`` (not ``<<<``); the word starts with a letter so ``1 << 20`` is not one.
_HEREDOC_RE = re.compile(r"(?<!<)<<-?(?!<)\s*(['\"]?)([A-Za-z_]\w*)\1")
#: Command and process substitution: code we do not parse.
_SUBST_RE = re.compile(r"\$\(|`|<\(|>\(")


@dataclass
class _Cmd:
    text: str
    body: str = ""  # what this command reads on stdin (heredoc or piped echo)
    broken: bool = False  # heredoc without its end marker


def _split_top_level(line: str) -> list[tuple[str, str]]:
    """Pieces with the operator that follows: ``&&``, ``||``, ``;``, ``|``, ``&``."""
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(line):
                buf.append(line[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch == "\\" and i + 1 < len(line):
            buf.append(line[i : i + 2])
            i += 2
            continue
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif line.startswith(("&&", "||"), i):
            parts.append(("".join(buf), line[i : i + 2]))
            buf = []
            i += 2
            continue
        elif ch == "&" and (i == 0 or line[i - 1] not in "<>") and line[i + 1 : i + 2] != ">":
            parts.append(("".join(buf), "&"))
            buf = []
        elif ch in ";|":
            parts.append(("".join(buf), ch))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append(("".join(buf), ""))
    return [(p.strip(), op) for p, op in parts if p.strip()]


def _quote_open(text: str) -> bool:
    """Whether ``text`` ends inside an unclosed shell quote."""
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch == "\\":
            i += 2
            continue
        elif ch in "'\"":
            quote = ch
        i += 1
    return bool(quote)


def _heredoc_marker(line: str) -> re.Match[str] | None:
    """The first ``<<WORD`` that is not inside quotes."""
    for m in _HEREDOC_RE.finditer(line):
        if not _quote_open(line[: m.start()]):
            return m
    return None


def _split_commands(script: str) -> list[_Cmd]:
    """Commands in order, each with what it reads on stdin, if anything."""
    lines = script.splitlines()
    cmds: list[_Cmd] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        # One logical line: "\" continuations and quotes that span lines.
        while i < len(lines) and (line.endswith("\\") or _quote_open(line)):
            if line.endswith("\\") and not _quote_open(line[:-1]):
                line = line[:-1] + " " + lines[i]
            else:
                line = line + "\n" + lines[i]
            i += 1
        marker = _heredoc_marker(line)
        body_lines: list[str] = []
        broken = False
        if marker:
            end = marker.group(2)
            start = i
            while i < len(lines) and lines[i].strip() != end:
                i += 1
            if i >= len(lines):
                # No end marker: do not swallow the rest of the script.
                broken = True
                i = start
            else:
                body_lines = lines[start:i]
                i += 1  # the end marker
        piped = ""
        for piece, op in _split_top_level(line):
            cmd = _Cmd(piece, piped)
            piped = ""
            if marker and _heredoc_marker(piece):
                cmd.body = "\n".join(body_lines)
                cmd.broken = broken
            if op == "|":
                toks = _tokens(piece) or [""]
                if toks[0] in {"echo", "printf"}:
                    piped = " ".join(toks[1:])
            cmds.append(cmd)
    return cmds


def _tokens(text: str) -> list[str] | None:
    try:
        return shlex.split(text, comments=False, posix=True)
    except ValueError:
        return None


#: Redirect targets that write nowhere that matters.
_HARMLESS_DEV = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/fd/")


def _harmless(target: str) -> bool:
    return (
        target in {"-", ""}
        or target.startswith(_HARMLESS_DEV)
        or bool(re.fullmatch(r"&\d", target))
    )


def _scan_redirects(text: str) -> tuple[str, list[str], set[str]]:
    """Remove unquoted ``>`` redirections; return the rest and the files written.

    Quote-aware, so ``'SELECT ...'>/var/www/u.csv`` (no space) is a write and
    ``'a > 5'`` inside quotes is not.
    """
    out: list[str] = []
    targets: list[str] = []
    appends: set[str] = set()
    quote = ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch == ">" and not (i + 1 < n and text[i + 1] == "("):
            # "2>" / "&>": drop the fd prefix when it stands alone.
            if out and out[-1] in "0123456789&" and (len(out) == 1 or out[-2] in " \t"):
                out.pop()
            j = i + 1
            append = j < n and text[j] == ">"
            if append:
                j += 1
            if j < n and text[j] == "&":  # >&2 — duplicate a descriptor
                j += 1
                while j < n and text[j].isdigit():
                    j += 1
                out.append(" ")
                i = j
                continue
            while j < n and text[j] in " \t":
                j += 1
            start = j
            if j < n and text[j] in "'\"":
                q = text[j]
                j += 1
                while j < n and text[j] != q:
                    j += 1
                target = text[start + 1 : j]
                j += 1
            else:
                while j < n and text[j] not in " \t;|&<>":
                    j += 1
                target = text[start:j]
            if not _harmless(target):
                targets.append(target)
                if append:
                    appends.add(target)
            out.append(" ")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out), targets, appends


def _drop_inputs(toks: list[str]) -> tuple[list[str], list[str]]:
    """Arguments without ``< file`` input redirections, and those input files."""
    args: list[str] = []
    inputs: list[str] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "<":
            if i + 1 < len(toks):
                inputs.append(toks[i + 1])
            i += 2
            continue
        if t.startswith("<") and not t.startswith(("<<", "<(")):
            inputs.append(t[1:])
            i += 1
            continue
        args.append(t)
        i += 1
    return args, inputs


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

_SQL_START_RE = re.compile(
    r"(?is)^\s*(SELECT|EXPLAIN|SHOW|DESCRIBE|DESC|WITH|UPDATE|INSERT|REPLACE|DELETE|"
    r"ALTER|DROP|TRUNCATE|CREATE|RENAME|CALL|GRANT|REVOKE|LOAD|SET|USE)\b"
)
_READ_START_RE = re.compile(r"(?is)^\s*(SELECT|EXPLAIN|SHOW|DESCRIBE|DESC|WITH)\b")
_NEUTRAL_SQL_RE = re.compile(
    r"(?is)^\s*(USE\s+\w+|SET\s+(?:NAMES|CHARACTER\s+SET|SESSION\s+\w|@(?!@))"
    r"|BEGIN|START\s+TRANSACTION|COMMIT|ROLLBACK)\b"
)
_OUTFILE_RE = re.compile(r"(?is)\bINTO\s+(?:OUTFILE|DUMPFILE)\s+['\"]([^'\"]+)['\"]")
_FROM_RE = re.compile(r"(?i)\b(?:FROM|JOIN)\s+`?([A-Za-z_][\w.]*)`?")
_AGG_RE = re.compile(r"(?i)\b(COUNT|SUM|AVG|MAX|MIN|GROUP\s+BY)\b")
_TABLE = r"`?([A-Za-z_][\w.]*)`?"
_TABLES = r"((?:`?[A-Za-z_][\w.]*`?\s*,\s*)*`?[A-Za-z_][\w.]*`?)"
_UPDATE_RE = re.compile(
    rf"(?is)^\s*UPDATE\s+(?:LOW_PRIORITY\s+|IGNORE\s+)*{_TABLE}(?:\s+(?:AS\s+)?\w+)?\s+SET\s+(.*)$"
)
_INSERT_RE = re.compile(rf"(?is)^\s*INSERT\s+(?:LOW_PRIORITY\s+|IGNORE\s+|INTO\s+)*{_TABLE}")
_DELETE_RE = re.compile(
    rf"(?is)^\s*DELETE\s+(?:LOW_PRIORITY\s+|QUICK\s+|IGNORE\s+)*FROM\s+{_TABLE}(.*)$"
)
_DROP_RE = re.compile(
    rf"(?is)^\s*DROP\s+(TABLE|DATABASE|SCHEMA|VIEW|INDEX)\s+(?:IF\s+EXISTS\s+)?{_TABLES}"
)
_TRUNCATE_RE = re.compile(rf"(?is)^\s*TRUNCATE\s+(?:TABLE\s+)?{_TABLE}\s*$")
_ALTER_RE = re.compile(
    rf"(?is)^\s*(ALTER|CREATE|RENAME)\s+(?:TABLE\s+|INDEX\s+\w+\s+ON\s+|VIEW\s+|DATABASE\s+)?"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?{_TABLE}"
)
#: Anything in a script that looks like a DB write, wherever it appears.
_ANY_DB_WRITE_RE = re.compile(
    r"(?i)\b(?:UPDATE\b[^;]*?\bSET\b|INSERT\s+(?:IGNORE\s+)?INTO\b|REPLACE\s+INTO\b"
    r"|DELETE\b[^;]*?\bFROM\b|(?:ALTER|DROP|CREATE|RENAME)\s+(?:TABLE|DATABASE|SCHEMA|INDEX|VIEW)\b"
    r"|TRUNCATE\s+\w+|CALL\s+\w+\s*\(|GRANT\b|REVOKE\b|SET\s+@@)"
    r"|->(?:exec|update|delete|insert|truncate)\s*\("
)
_ANY_DB_READ_RE = re.compile(r"(?is)\bSELECT\b.{0,2000}?\bFROM\b")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)


def _top_level_where(text: str) -> tuple[str, str]:
    """Split at a WHERE that is not inside parentheses or quotes."""
    depth = 0
    quote = ""
    upper = text.upper()
    escaped = False
    for i, ch in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif (
            depth == 0
            and upper.startswith("WHERE", i)
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_"))
            and not (text[i + 5 : i + 6].isalnum() or text[i + 5 : i + 6] == "_")
        ):
            return text[:i], text[i + 5 :]
    return text, ""


def _split_sql(sql: str) -> list[tuple[str, bool]]:
    """Statements with comments removed, and whether each had a comment.

    ``/*! … */`` is executed by MySQL, so it counts as a comment that hides
    code: the statement is reported as unreadable when it writes.
    """
    out: list[tuple[str, bool]] = []
    buf: list[str] = []
    commented = False
    quote = ""
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(sql[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "'\"`":
            quote = ch
            buf.append(ch)
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            commented = True
            buf.append(" ")
            i = n if end < 0 else end + 2
            continue
        elif ch == "#" or (sql.startswith("--", i) and (i + 2 >= n or sql[i + 2] in " \t\n")):
            end = sql.find("\n", i)
            commented = True
            i = n if end < 0 else end
            continue
        elif ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append((stmt, commented))
            buf, commented = [], False
        else:
            buf.append(ch)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        out.append((stmt, commented))
    return out


def _where_text(where: str) -> str:
    if not where.strip():
        return " (WHERE なし・全行)"
    flat = " ".join(where.split())
    if len(flat) > 80:
        return " (WHERE の条件が長いので「スクリプトを見る」で確認)"
    return f" (WHERE {_short(flat, 81)})"


def _set_columns(set_part: str) -> list[str]:
    cols: list[str] = []
    depth = 0
    buf = ""
    for ch in set_part + ",":
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            col = buf.split("=")[0].strip(" `\n")
            if col and col not in cols:
                cols.append(col)
            buf = ""
        else:
            buf += ch
    return cols


def _sql_steps(sql: str, db: str) -> list[_Step]:
    """One step per write, consecutive reads merged — in statement order.

    A statement is a read only when it starts as one and contains nothing that
    writes; anything unrecognised is shown as an unreadable SQL change.
    """
    steps: list[_Step] = []
    pending_tables: list[str] = []
    pending_reads = 0
    pending_agg = False

    def flush() -> None:
        nonlocal pending_tables, pending_reads, pending_agg
        if pending_reads:
            tables = "、".join(f"`{t}`" for t in pending_tables[:6]) or "テーブル"
            more = f" ほか {len(pending_tables) - 6}" if len(pending_tables) > 6 else ""
            what = "集計" if pending_agg else "クエリ"
            steps.append(
                _Step(f"{db} の {tables}{more} を読む ({what} {pending_reads} 本)", "db_read")
            )
        pending_tables, pending_reads, pending_agg = [], 0, False

    for stmt, commented in _split_sql(sql):
        if _NEUTRAL_SQL_RE.match(stmt) and not commented:
            continue
        if (
            _READ_START_RE.match(stmt)
            and not _ANY_DB_WRITE_RE.search(stmt)
            and not _OUTFILE_RE.search(stmt)
        ):
            pending_reads += 1
            pending_agg = pending_agg or bool(_AGG_RE.search(stmt))
            for t in _FROM_RE.findall(stmt):
                if t not in pending_tables:
                    pending_tables.append(t)
            continue
        flush()
        if commented:
            steps.append(
                _Step(f"{db} でコメント入りの SQL を実行する (`{_short(stmt, 40)}`)", "db_write")
            )
        elif (out := _OUTFILE_RE.search(stmt)) and _READ_START_RE.match(stmt):
            tables = "、".join(f"`{t}`" for t in _FROM_RE.findall(stmt)[:6]) or "テーブル"
            steps.append(
                _Step(
                    f"{db} の {tables} を読み、結果をファイル `{out.group(1)}` に書き出す", "file"
                )
            )
        elif m := _UPDATE_RE.match(stmt):
            set_part, where = _top_level_where(m.group(2))
            cols = _set_columns(set_part)
            more_cols = f" ほか {len(cols) - 5}" if len(cols) > 5 else ""
            col_text = "、".join(f"`{c}`" for c in cols[:5]) + more_cols + " 列" if cols else "列"
            steps.append(
                _Step(
                    f"{db} の `{m.group(1)}` の {col_text}を変える{_where_text(where)}", "db_write"
                )
            )
        elif m := _DELETE_RE.match(stmt):
            _, where = _top_level_where(m.group(2))
            steps.append(
                _Step(f"{db} の `{m.group(1)}` から行を消す{_where_text(where)}", "db_write")
            )
        elif m := _DROP_RE.match(stmt):
            what = {"TABLE": "テーブル", "VIEW": "ビュー", "INDEX": "索引"}.get(
                m.group(1).upper(), "データベース"
            )
            names = "、".join(f"`{n.strip(' `')}`" for n in m.group(2).split(","))
            steps.append(_Step(f"{db} の{what} {names} を丸ごと消す (DROP)", "db_write"))
        elif m := _TRUNCATE_RE.match(stmt):
            steps.append(_Step(f"{db} の `{m.group(1)}` の全行を消す (TRUNCATE)", "db_write"))
        elif m := _ALTER_RE.match(stmt):
            steps.append(
                _Step(f"{db} の `{m.group(2)}` の構造を変える (`{_short(stmt, 80)}`)", "db_write")
            )
        elif (m := _INSERT_RE.match(stmt)) and "DUPLICATE KEY" not in stmt.upper():
            steps.append(_Step(f"{db} の `{m.group(1)}` に行を足す", "db_write"))
        else:
            steps.append(
                _Step(f"{db} で読めない SQL を実行する (`{_short(stmt, 40)}`)", "db_write")
            )
    flush()
    return steps


#: PHP calls a "read the DB and print" script may make. Anything else is shown.
_PHP_READ_ONLY_CALLS = {
    "define", "explode", "implode",
    "stream_get_contents", "trim", "rtrim", "ltrim", "preg_match", "preg_split", "json_encode",
    "json_decode", "count", "is_array", "is_string", "is_numeric", "intval", "strval",
    "sprintf", "printf", "print", "print_r", "var_dump", "var_export", "array_map",
    "array_keys", "array_values", "array_filter", "array_slice", "in_array", "strlen",
    "substr", "str_replace", "strtolower", "strtoupper", "foreach", "for", "if", "elseif",
    "while", "isset", "empty", "PDO", "query", "fetch", "fetchAll", "fetchColumn",
    "setAttribute", "array", "list", "echo", "date", "microtime", "number_format",
    "getenv", "catch", "switch", "function", "fn", "return", "die", "exit", "throw",
    "Exception", "RuntimeException", "PDOException", "max", "min", "round", "floor", "ceil",
}  # fmt: skip
_PHP_CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
#: Function names that change something, also when passed as a string callback.
_PHP_DANGER_NAMES = {
    "unlink", "rmdir", "rename", "copy", "mkdir", "touch", "symlink", "link", "chmod",
    "chown", "file_put_contents", "fopen", "fwrite", "fputs", "exec", "shell_exec", "system",
    "passthru", "popen", "proc_open", "mail", "curl_exec", "fsockopen", "eval", "assert",
}  # fmt: skip


def _php_scan(code: str) -> tuple[str, list[str], bool]:
    """Code with strings and comments removed, the string contents, and whether
    the scan could follow the code (heredoc strings and unclosed quotes cannot)."""
    out: list[str] = []
    literals: list[str] = []
    i = 0
    n = len(code)
    ok = "<<<" not in code
    while i < n:
        ch = code[i]
        if ch in "'\"":
            j = i + 1
            buf: list[str] = []
            while j < n and code[j] != ch:
                if code[j] == "\\" and j + 1 < n:
                    buf.append(code[j + 1])
                    j += 2
                    continue
                buf.append(code[j])
                j += 1
            if j >= n:
                ok = False
            literals.append("".join(buf))
            out.append("''")
            i = j + 1
        elif code.startswith("//", i) or (ch == "#" and not code.startswith("#[", i)):
            end = code.find("\n", i)
            i = n if end < 0 else end
        elif code.startswith("/*", i):
            end = code.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out), literals, ok


def _php_extra_calls(code: str) -> list[str]:
    """Calls in a PHP script that are not on the read-only allowlist."""
    stripped, literals, ok = _php_scan(code)
    calls: list[str] = [] if ok else ["(読めない書き方)"]
    for m in _PHP_CALL_RE.finditer(stripped):
        name = m.group(1)
        if name not in _PHP_READ_ONLY_CALLS and name not in calls:
            calls.append(name)
    for lit in literals:
        name = lit.strip().lower()
        if name in _PHP_DANGER_NAMES and name not in calls:
            calls.append(name)
    # include/require run another file. Only the application's config is allowed.
    included = re.findall(r"\b(?:include|require)(?:_once)?\b\s*\(?\s*(['\"])([^'\"]*)\1", code)
    total = len(re.findall(r"\b(?:include|require)(?:_once)?\b", stripped))
    allowed = sum(1 for _q, path in included if "/application/config/" in path)
    if total > allowed:
        calls.append("include/require (別のファイルを実行)")
    if "`" in stripped:
        calls.append("`…`")
    return calls


def _php_sql(code: str) -> list[str]:
    """SQL string literals in a PHP script."""
    _, literals, _ = _php_scan(code)
    return [lit for lit in literals if _SQL_START_RE.match(lit)]


def _looks_like_sql(text: str) -> bool:
    return bool(_SQL_START_RE.match(text)) and bool(
        _ANY_DB_READ_RE.search(text) or _ANY_DB_WRITE_RE.search(text) or _READ_START_RE.match(text)
    )


# ---------------------------------------------------------------------------
# One command
# ---------------------------------------------------------------------------

_STDIN_READERS = {
    "cat",
    "tee",
    "php",
    "mysql",
    "mariadb",
    "python",
    "python3",
    "psql",
    "bash",
    "sh",
}
_INTERPRETERS = {"php", "python", "python3", "node", "bash", "sh", "ruby", "perl"}
_LOG_READERS = {"cat", "tail", "head", "grep", "zcat", "zgrep", "less", "wc"}
#: Commands that only look (writes are caught from redirect tokens before this).
_PLAIN_READERS = {
    "ls", "cat", "head", "tail", "grep", "zgrep", "zcat", "less", "wc", "stat", "df", "du",
    "ps", "id", "pwd", "sort", "uniq", "cut", "tr", "jq", "column", "awk", "nl", "rev",
}  # fmt: skip
#: Commands whose meaning changes with an unexpanded $VAR in their arguments.
_VAR_SENSITIVE = {"find", "curl", "systemctl", "service"} | _PLAIN_READERS
_NOISE = {"echo", "printf", "cd", "true", "sleep", ":"}
_SERVICE_VERBS = {
    "restart": "再起動する",
    "stop": "止める",
    "start": "起動する",
    "reload": "再読み込みする",
    "enable": "自動起動を有効にする",
    "disable": "自動起動を無効にする",
}
_SYSTEMCTL_READS = {"status", "show", "is-active", "is-enabled", "is-failed", "list-units", "cat"}
_FIND_READ_ONLY = {
    "-name", "-iname", "-type", "-path", "-ipath", "-mtime", "-mmin", "-ctime", "-atime",
    "-size", "-maxdepth", "-mindepth", "-newer", "-user", "-group", "-perm", "-empty",
    "-print", "-print0", "-ls", "-not", "!", "-o", "-a", "-and", "-or", "(", ")", "-follow",
    "-regex", "-iregex", "-xdev", "-mount", "-readable", "-writable", "-executable",
}  # fmt: skip
#: curl short flags that take no argument and neither send nor write.
_CURL_SAFE_SHORT = set("sSfLkviI")
#: curl short flags that take an argument, and what the argument means.
_CURL_ARG_SHORT = {
    "X": "method", "o": "output", "c": "output", "D": "output", "H": "safe", "m": "safe",
    "A": "safe", "w": "safe", "u": "safe", "e": "safe", "b": "safe",
    "d": "data", "F": "data", "T": "upload",
}  # fmt: skip
_CURL_SAFE_LONG = {
    "--silent", "--show-error", "--fail", "--location", "--insecure", "--verbose",
    "--include", "--head", "--compressed", "--globoff", "--http1.1", "--http2",
}  # fmt: skip
_CURL_LONG_ARG = {
    "--header": "safe", "--max-time": "safe", "--connect-timeout": "safe",
    "--write-out": "safe", "--user-agent": "safe", "--user": "safe", "--referer": "safe",
    "--request": "method", "--output": "output", "--cookie-jar": "output",
    "--dump-header": "output", "--data": "data", "--data-raw": "data",
    "--data-binary": "data", "--data-urlencode": "data", "--json": "data", "--form": "data",
    "--upload-file": "upload",
}  # fmt: skip
_SSH_ARG_OPTS = set("bcDEeFIiJLlmOoPpQRSWw")
_SUDO_ARG_OPTS = {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"}


def _file_step(text: str, path: str, host: str) -> _Step:
    return _Step(text, "temp" if _is_temp(path) else "file", path=path, host=host)


@dataclass
class _Ctx:
    #: Contents of files written by a heredoc, keyed by (host, path). A path
    #: written any other way afterwards is forgotten.
    files: dict[tuple[str, str], str] = field(default_factory=dict)
    #: /tmp paths this request itself created; only these are scratch.
    created: set[tuple[str, str]] = field(default_factory=set)
    depth: int = 0

    def forget(self, host: str, path: str) -> None:
        self.files.pop((host, path), None)


def _curl_steps(args: list[str], of: str, host: str) -> list[_Step]:
    urls: list[str] = []
    method = ""
    sends = False
    unknown: list[str] = []
    outputs: list[str] = []

    def take(role: str, value: str) -> None:
        nonlocal method, sends
        if role == "method":
            method = value.upper()
        elif role == "output":
            outputs.append(value)
        elif role in {"data", "upload"}:
            sends = True
            method = method or ("PUT" if role == "upload" else "POST")

    i = 1
    while i < len(args):
        t = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if not t.startswith("-"):
            urls.append(t)
        elif t.startswith("--"):
            name, eq, inline = t.partition("=")
            role = _CURL_LONG_ARG.get(name)
            if name in _CURL_SAFE_LONG:
                pass
            elif role:
                if not eq:
                    i += 1
                take(role, inline if eq else nxt)
            else:
                unknown.append(name)
        else:
            j = 1
            while j < len(t):
                ch = t[j]
                if ch in _CURL_SAFE_SHORT:
                    j += 1
                    continue
                role = _CURL_ARG_SHORT.get(ch)
                if role is None:
                    unknown.append(f"-{ch}")
                    j += 1
                    continue
                rest = t[j + 1 :]
                if not rest:
                    i += 1
                take(role, rest or nxt)
                break
        i += 1
    shown = "、".join(f"`{_short(u, 80)}`" for u in urls) or "(URL なし)"
    if unknown:
        steps = [
            _Step(
                f"{shown} に {_cmdline(args)} を実行する (読めないオプション: {' '.join(unknown)})",
                "send",
            )
        ]
    elif sends or (method and method not in {"GET", "HEAD"}):
        steps = [_Step(f"{shown} に {method or 'POST'} を送る", "send")]
    else:
        steps = [_Step(f"{shown} を読む", "read")]
    for target in outputs:
        if not _harmless(target):
            steps.append(_file_step(f"{of}結果を `{target}` に書き込む", target, host))
    return steps


def _describe(cmd: _Cmd, host: str, db_name: str, ctx: _Ctx) -> list[_Step]:
    """Steps for one command on ``host`` ("" = this server)."""
    text = _HEREDOC_RE.sub("", cmd.text).strip()
    where = _place(host)
    at = f"{where}で " if where else ""
    of = f"{where}の" if where else ""
    clean, redirects, appends = _scan_redirects(text)
    raw = _tokens(clean)
    if raw is None or cmd.broken:
        return [
            _Step(f"{at}読めないコマンドを実行する (`{_short(text, 40)}`)", "unknown", host=host)
        ]
    toks, inputs = _drop_inputs(raw)
    if inputs and toks:
        first = toks[0] if toks[0] != "sudo" else (toks[1] if len(toks) > 1 else "")
        first = first.rsplit("/", 1)[-1]
        listed = "、".join(f"`{x}`" for x in inputs)
        if first in {"mysql", "mariadb", "psql"}:
            return [
                _Step(
                    f"{at}{listed} の SQL を{where or ''}DB で実行する (中身は読めず)",
                    "db_write",
                    host=host,
                )
            ]
        if first in _INTERPRETERS:
            return [
                _Step(f"{at}{listed} のスクリプトを実行する (中身は読めず)", "unknown", host=host)
            ]
        if first == "ssh":
            # The input goes to the remote command: name it by what runs there.
            target = next((t for t in toks[1:] if not t.startswith("-")), "")
            rplace = _place(target.split("@")[-1]) or "接続先"
            names = {t.rsplit("/", 1)[-1] for t in toks[2:]}
            if names & {"mysql", "mariadb", "psql"}:
                return [
                    _Step(
                        f"{rplace}で {listed} の SQL を DB で実行する (中身は読めず)",
                        "db_write",
                        host=target,
                    )
                ]
            return [
                _Step(
                    f"{rplace}で {listed} を流し込んで実行する (中身は読めず)",
                    "unknown",
                    host=target,
                )
            ]

    # "cat > /tmp/x <<EOF" — a file written from a heredoc, remembered by content.
    if toks[:1] == ["cat"] and len(toks) == 1 and len(redirects) == 1:
        path = redirects[0]
        appending = path in appends
        if cmd.body and not appending:
            ctx.files[(host, path)] = cmd.body
        elif cmd.body and (host, path) in ctx.files:
            ctx.files[(host, path)] += "\n" + cmd.body
        else:
            ctx.forget(host, path)  # content from elsewhere (< file) or appended to unknown
        if not appending:
            ctx.created.add((host, path))
        label = "一時ファイル" if _is_temp(path) else "ファイル"
        if appending:
            verb = f"{of}{label} `{path}` に追記する"
        else:
            verb = f"{where}に{label} `{path}` を置く" if where else f"{label} `{path}` を作る"
        step = _file_step(verb, path, host)
        step.temp_upload = _is_temp(path) and bool(cmd.body)
        step.keep_memory = True
        return [step]

    writes = []
    for target in redirects:
        ctx.forget(host, target)
        writes.append(_file_step(f"{of}出力をファイル `{target}` に書き込む", target, host))
    steps = _describe_args(cmd, toks, host, db_name, ctx, where, at, of) + writes
    if toks[:1] == ["sudo"]:
        for step in steps:
            if not step.text.endswith("(sudo)"):
                step.text += " (sudo)"
    if any(s.kind not in _SAFE_KINDS and not s.keep_memory for s in steps):
        # Something changed between writing a file and running it: what a
        # remembered file contains is no longer known.
        ctx.files.clear()
    return steps


_SAFE_KINDS = {"read", "log", "db_read"}


def _describe_args(  # noqa: PLR0911, PLR0912 — one branch per command family
    cmd: _Cmd, toks: list[str], host: str, db_name: str, ctx: _Ctx, where: str, at: str, of: str
) -> list[_Step]:
    while toks and toks[0] == "sudo":
        toks = toks[1:]
        while toks and toks[0].startswith("-"):
            opt = toks.pop(0)
            if opt in _SUDO_ARG_OPTS and toks:
                toks.pop(0)
    while toks and re.match(r"^[A-Za-z_]\w*=", toks[0]):
        toks = toks[1:]  # VAR=value prefixes
    # Shell keywords: describe the command they introduce; loop headers are not steps.
    while toks and toks[0] in {"do", "then", "else", "elif", "if", "while", "until", "!", "{"}:
        toks = toks[1:]
    if toks and toks[0] in {"done", "fi", "esac", "}", "for", "case", "select"}:
        return []
    # Wrappers that run another command.
    while toks and toks[0] in {"timeout", "nohup", "nice", "env", "time", "stdbuf", "ionice"}:
        toks = toks[1:]
        while toks and (toks[0].startswith("-") or re.fullmatch(r"\d+[smhd]?", toks[0])):
            toks = toks[1:]
    if toks and toks[0] == "xargs":
        toks = [t for t in toks[1:] if not t.startswith("-")] or ["xargs"]
        if toks[0] in {"rm", "unlink", "shred", "rmdir", "mv", "cp", "chmod", "chown"}:
            return [_Step(f"{of}`xargs {toks[0]}` で渡されたファイルを処理する", "file", host=host)]
    if not toks:
        return []
    name = toks[0].rsplit("/", 1)[-1]
    db = db_name or ("本番 DB" if _PROD_RE.search(host) else "DB")

    if name == "cd":
        ctx.files.clear()
        return []

    if name == "ssh":
        rest = toks[1:]
        while rest and rest[0].startswith("-"):
            opt = rest.pop(0)
            if len(opt) == 2 and opt[1] in _SSH_ARG_OPTS and rest:
                rest.pop(0)
        if not rest:
            return [_Step("ssh の接続先が読めないコマンドを実行する", "unknown")]
        target = rest[0].split("@")[-1]
        inner_toks = rest[1:]
        while inner_toks and inner_toks[0] == "sudo":
            inner_toks = inner_toks[1:]
        inner = " ".join(inner_toks).strip()
        rdb = "本番 DB" if _PROD_RE.search(target) else f"`{target}` の DB"
        if cmd.body and inner in {"", "bash", "sh", "bash -s", "sh -s"}:
            # The heredoc is a script that runs on the remote side.
            steps: list[_Step] = []
            for sub in _split_commands(cmd.body):
                steps += _describe(sub, target, rdb, ctx)
            return steps or [_Step(f"{_place(target)}でコマンドを実行する", "unknown", host=target)]
        steps = []
        for sub, _op in _split_top_level(" ".join(rest[1:])):
            first = ((_tokens(sub) or [""]) or [""])[0].rsplit("/", 1)[-1]
            body = cmd.body if first in _STDIN_READERS or first == "sudo" else ""
            steps += _describe(_Cmd(sub, body), target, rdb, ctx)
        return steps or [_Step(f"{_place(target)}に接続する", "unknown", host=target)]

    if name in {"bash", "sh"} and len(toks) > 2 and toks[1] == "-c":
        steps = []
        for sub in _split_commands(toks[2]):
            steps += _describe(sub, host, db_name, ctx)
        return steps

    if name in {"scp", "rsync"}:
        flags = [t for t in toks[1:] if t.startswith("-")]
        args = [t for t in toks[1:] if not t.startswith("-")]
        shown_flags = f" ({' '.join(flags)})" if flags else ""
        if len(args) >= 2 and ":" in args[-1]:
            src, dst = " ".join(args[:-1]), args[-1]
            h, _, p = dst.partition(":")
            h = h.split("@")[-1]
            if len(args) == 2 and (host, args[0]) in ctx.files:
                ctx.files[(h, p)] = ctx.files[(host, args[0])]
            else:
                ctx.forget(h, p)
            label = "一時ファイル" if _is_temp(p) else "ファイル"
            step = _file_step(
                f"`{src}` を{_place(h)}の{label} `{p}` に送って置く{shown_flags}", p, h
            )
            step.keep_memory = (h, p) in ctx.files
            if _is_temp(p) and len(args) == 2:
                ctx.created.add((h, p))
            if any(f.startswith(("--del", "--remove")) for f in flags):
                step.kind = "file"
                step.text += "。宛先にしか無いファイル・送り元のファイルを消すことがある"
            return [step]
        if len(args) >= 2 and ":" in args[0]:
            h, _, p = args[0].partition(":")
            dest = args[-1]
            ctx.forget(host, dest)
            step = _file_step(
                f"{_place(h.split('@')[-1])}の `{p}` を手元の `{dest}` に取ってくる{shown_flags}",
                dest,
                "",
            )
            if any(f.startswith(("--del", "--remove")) for f in flags):
                step.kind = "file"
                step.text += "。手元にしか無いファイルを消すことがある"
            return [step]
        return [_Step(f"{of}{_cmdline(toks)} を実行する", "file", host=host)]

    var_args = [t for t in toks[1:] if not t.startswith("-")]
    if name in {"awk", "grep", "zgrep"} and var_args:
        var_args = var_args[1:]  # the program / pattern uses $ for its own meaning
    has_var = any("$" in t for t in var_args)
    if has_var and name in _VAR_SENSITIVE:
        return [
            _Step(f"{at}{_cmdline(toks)} を実行する (変数の中身は読めず)", "unknown", host=host)
        ]

    # SQL on stdin (heredoc / piped) or via mysql -e, only for commands that read it.
    if name in {"mysql", "mariadb", "psql"}:
        sql = cmd.body  # whatever it is, the DB runs it
    else:
        sql = (
            cmd.body
            if name in _STDIN_READERS and name not in {"cat", "tee"} and _looks_like_sql(cmd.body)
            else ""
        )
    if name in {"mysql", "mariadb"}:
        for i, t in enumerate(toks):
            if t in {"-e", "--execute"} and i + 1 < len(toks):
                sql = toks[i + 1]
            elif t.startswith("--execute="):
                sql = t.split("=", 1)[1]
            elif t.startswith("-e") and len(t) > 2:
                sql = t[2:]
            elif re.fullmatch(r"-[A-Za-z]+e", t) and i + 1 < len(toks):  # -Ne, -BNe
                sql = toks[i + 1]
            elif t.startswith("-h") and len(t) > 2:
                h = t[2:]
                db = f"本番 DB (`{h}`)" if _PROD_RE.search(h) else f"DB (`{h}`)"
            elif t in {"-h", "--host"} and i + 1 < len(toks):
                h = toks[i + 1]
                db = f"本番 DB (`{h}`)" if _PROD_RE.search(h) else f"DB (`{h}`)"
            elif t.startswith("--host="):
                h = t.split("=", 1)[1]
                db = f"本番 DB (`{h}`)" if _PROD_RE.search(h) else f"DB (`{h}`)"
            elif t.startswith("--tee") or t == "-T":
                return [
                    _Step(
                        f"{at}{_cmdline(toks)} を実行する (結果をファイルに書く)", "file", host=host
                    )
                ]
    if sql:
        steps = _sql_steps(sql, db)
        if name in _INTERPRETERS and len(toks) > 1 and steps:
            script_path = toks[1]
            steps[0].text = f"{at}`{script_path}` を実行して、{steps[0].text}"
            known = ctx.files.get((host, script_path))
            if known is None:
                steps.append(
                    _Step(
                        f"{at}`{script_path}` の中身はこの手順の中で確かめられません",
                        "unknown",
                        host=host,
                    )
                )
            elif name == "php" and (extra := _php_extra_calls(known)):
                steps.append(_extra_calls_step(script_path, extra, at, host))
            elif name != "php":
                steps.append(
                    _Step(
                        f"{at}`{script_path}` が SQL 以外に何をするかは読めません",
                        "unknown",
                        host=host,
                    )
                )
        if steps:
            return steps

    if name == "tee" and len(toks) > 1:
        paths = [t for t in toks[1:] if not t.startswith("-")]
        for path in paths:
            ctx.forget(host, path)
        listed = "、".join(f"`{x}`" for x in paths)
        kind = "temp" if paths and all(_is_temp(x) for x in paths) else "file"
        return [_Step(f"{of}ファイル {listed} に書き込む", kind, host=host)]

    if name in {"rm", "unlink", "shred", "rmdir"}:
        paths = [t for t in toks[1:] if not t.startswith("-")]
        for p in paths:
            ctx.forget(host, p)
        scratch = paths and all(_is_temp(p) and (host, p) in ctx.created for p in paths)
        label = "一時ファイル" if scratch else "ファイル"
        kind = "temp" if scratch else "file"
        listed = "、".join(f"`{p}`" for p in paths[:5]) + (
            f" ほか {len(paths) - 5} 件" if len(paths) > 5 else ""
        )
        return [_Step(f"{of}{label} {listed} を消す", kind, host=host)]

    if name == "find":
        preds = [t for t in toks[1:] if t.startswith("-") or t in {"!", "(", ")"}]
        if all(p in _FIND_READ_ONLY for p in preds):
            return [_Step(f"{of}{_cmdline(toks)} でファイルを探す", "read", host=host)]
        return [
            _Step(
                f"{of}{_cmdline(toks)} を実行する (見つけたファイルを消す・書き換えることがある)",
                "file",
                host=host,
            )
        ]

    if name == "sed" and any(
        re.match(r"^-[A-Za-z]*i", t) or t.startswith("--in-place") for t in toks[1:]
    ):
        target = toks[-1]
        ctx.forget(host, target)
        return [_file_step(f"{of}ファイル `{target}` を書き換える", target, host)]
    if name in {"cp", "mv", "install", "ln"}:
        dest = ""
        if "-t" in toks and toks.index("-t") + 1 < len(toks):
            dest = toks[toks.index("-t") + 1]
        args = [t for t in toks[1:] if not t.startswith("-") and t != dest]
        if not dest and len(args) >= 2:
            dest, args = args[-1], args[:-1]
        if dest and args:
            ctx.forget(host, dest)
            if dest.endswith("/"):
                ctx.files.clear()
            verb = {"cp": "コピーする", "mv": "移動する", "install": "置く", "ln": "リンクを張る"}[
                name
            ]
            step = _file_step(f"{of}`{' '.join(args)}` を `{dest}` に{verb}", dest, host)
            if name == "mv" and not all(_is_temp(a) for a in args):
                step.kind = "file"
            return [step]
    if name in {"chmod", "chown"}:
        paths = [t for t in toks[2:] if not t.startswith("-")]
        kind = "temp" if paths and all(_is_temp(x) for x in paths) else "file"
        step = _Step(f"{of}{_cmdline(toks)} で権限を変える", kind, host=host)
        step.keep_memory = all((host, x) in ctx.files for x in paths) and bool(paths)
        return [step]

    if name in {"systemctl", "service"}:
        words = [t for t in toks[1:] if not t.startswith("-")]
        flags = [t for t in toks[1:] if t.startswith("-")]
        verb = words[0] if words else ""
        units = words[1:]
        if name == "service" and len(words) >= 2:
            verb, units = words[1], [words[0]]
        display = {
            "--no-pager",
            "-l",
            "--full",
            "-n",
            "--lines",
            "--plain",
            "--no-legend",
            "-a",
            "--all",
        }
        if (
            name == "systemctl"
            and verb in _SYSTEMCTL_READS
            and all(f in display or f.startswith(("--lines=", "-n")) for f in flags)
        ):
            shown = "、".join(f"`{u}`" for u in units) or "一覧"
            return [_Step(f"{of}サービス {shown} の状態を見る", "read", host=host)]
        if verb in _SERVICE_VERBS and not (set(flags) - {"--now", "-q", "--quiet", "--no-block"}):
            shown = "、".join(f"`{u}`" for u in units) or "(名前なし)"
            now = " (今すぐ起動・停止も)" if "--now" in flags else ""
            return [
                _Step(f"{of}サービス {shown} を{_SERVICE_VERBS[verb]}{now}", "service", host=host)
            ]
        return [_Step(f"{of}{_cmdline(toks)} を実行する", "service", host=host)]
    if name in {"kill", "pkill", "killall", "reboot", "shutdown", "poweroff", "halt"}:
        return [
            _Step(
                f"{of}{_cmdline(toks)} を実行する (プロセス・サーバーを止める)",
                "service",
                host=host,
            )
        ]
    if name == "nginx" and "-s" in toks:
        return [_Step(f"{of}{_cmdline(toks)} を実行する", "service", host=host)]
    if name == "crontab":
        return [_Step(f"{of}cron を変える ({_cmdline(toks)})", "service", host=host)]
    if name in {"dnf", "yum", "apt", "apt-get", "pip", "pip3", "npm", "composer"} and len(toks) > 1:
        return [_Step(f"{of}{_cmdline(toks)} を実行する (パッケージの変更)", "service", host=host)]

    if name == "git" and "push" in toks[1:]:
        return [_Step(f"{_cmdline(toks)} を実行する", "publish")]
    if name == "gh" and toks[1:3] == ["pr", "merge"]:
        return [_Step(f"{_cmdline(toks)} を実行する", "publish")]

    if name == "curl":
        return _curl_steps(toks, of, host)

    if name in _LOG_READERS:
        files = _reader_files(name, toks)
        if files and all("/log/" in p or p.endswith(".log") for p in files):
            kind = " nginx の" if any("nginx" in p for p in files) else ""
            listed = "、".join(f"`{p}`" for p in files)
            return [_Step(f"{of}{kind}ログ {listed} を読む", "log", host=host)]

    if name in _INTERPRETERS and len(toks) > 1:
        script_path = toks[1]
        if script_path.startswith("-"):
            return [_Step(f"{at}{_cmdline(toks)} で書いたコードを実行する", "unknown", host=host)]
        known = ctx.files.get((host, script_path))
        if known is not None and name in {"bash", "sh"} and ctx.depth < 2:
            steps = [_Step(f"{at}`{script_path}` を実行する (中身は次のとおり)", "temp", host=host)]
            ctx.depth += 1
            try:
                for sub in _split_commands(known):
                    steps += _describe(sub, host, db_name, ctx)
            finally:
                ctx.depth -= 1
            return steps
        if known is not None and name == "php":
            found = _php_sql(known)
            extra = _php_extra_calls(known)
            if found and not extra:
                steps = _sql_steps(";\n".join(found), db)
                if steps:
                    steps[0].text = f"{at}`{script_path}` を実行して、{steps[0].text}"
                    return steps
            if extra:
                return [_extra_calls_step(script_path, extra, at, host)]
        return [_Step(f"{at}{_cmdline(toks)} を実行する", "unknown", host=host)]

    if name in _NOISE:
        return []
    if name == "date":
        if any(t in {"-s", "--set"} or t.startswith(("--set=", "-s")) for t in toks[1:]):
            return [_Step(f"{of}時刻を変える ({_cmdline(toks)})", "service", host=host)]
        return []
    if name == "sort" and any(
        t.startswith("--output") or (t.startswith("-") and not t.startswith("--") and "o" in t)
        for t in toks[1:]
    ):
        return [_Step(f"{at}{_cmdline(toks)} を実行する (結果をファイルに書く)", "file", host=host)]
    if name == "uniq" and len([t for t in toks[1:] if not t.startswith("-")]) >= 2:
        return [_Step(f"{at}{_cmdline(toks)} を実行する (結果をファイルに書く)", "file", host=host)]
    if name == "awk" and (
        any(t == "-f" or t.startswith(("-i", "--file", "--include")) for t in toks[1:])
        or any(
            re.search(r">|\bsystem\b|\||getline|fflush", t)
            for t in toks[1:]
            if not t.startswith("-")
        )
    ):
        return [_Step(f"{at}{_cmdline(toks)} を実行する", "unknown", host=host)]
    if name in _PLAIN_READERS:
        args = " ".join(t for t in toks[1:] if not t.startswith("-"))
        text = (
            f"{at}`{name}` で `{_short(args, 60)}` を見る"
            if args
            else f"{at}{_cmdline(toks)} を実行する"
        )
        return [_Step(text, "read", host=host)]
    return [_Step(f"{at}{_cmdline(toks)} を実行する", "unknown", host=host)]


def _reader_files(name: str, toks: list[str]) -> list[str]:
    """The files a reader command reads: option values and grep's pattern skipped."""
    files: list[str] = []
    skip = False
    pattern_seen = name not in {"grep", "zgrep"}
    takes_value = (
        {"-e", "-f", "-m", "-A", "-B", "-C"}
        if name in {"grep", "zgrep"}
        else {"-n", "-c", "--lines", "--bytes"}
    )
    for t in toks[1:]:
        if skip:
            skip = False
        elif t in takes_value:
            skip = True
        elif t.startswith("-"):
            pass
        elif not pattern_seen:
            pattern_seen = True
        else:
            files.append(t)
    return files


def _extra_calls_step(script: str, calls: list[str], at: str, host: str) -> _Step:
    listed = "、".join(f"`{c}`" for c in calls[:6])
    return _Step(f"{at}`{script}` は DB を読む以外の処理もする ({listed})", "unknown", host=host)


def _merge_temp_upload(steps: list[_Step]) -> list[_Step]:
    """'write /tmp/x from a heredoc' + 'send it to the same /tmp/x' reads as one step."""
    merged: list[_Step] = []
    i = 0
    while i < len(steps):
        s = steps[i]
        nxt = steps[i + 1] if i + 1 < len(steps) else None
        if (
            s.temp_upload
            and not s.host
            and nxt is not None
            and nxt.text.startswith(f"`{s.path}` を")
            and nxt.path == s.path
            and nxt.kind == "temp"
        ):
            merged.append(
                _Step(
                    f"{_place(nxt.host)}に一時ファイル `{nxt.path}` を置く",
                    "temp",
                    nxt.path,
                    nxt.host,
                )
            )
            i += 2
            continue
        merged.append(s)
        i += 1
    return merged


# ---------------------------------------------------------------------------
# Full-text safety net (runs on the unmasked script)
# ---------------------------------------------------------------------------

_NET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("db_write", _ANY_DB_WRITE_RE),
    (
        "service",
        re.compile(
            r"\b(?:systemctl|service)\s+(?!status\b|show\b|is-|list-|cat\b)[a-z-]+"
            r"|\b(?:nginx\s+-s|crontab|kill|pkill|killall|reboot|shutdown|poweroff|halt)\b"
        ),
    ),
    ("publish", re.compile(r"\bgit\b[^\n;|&]*\bpush\b|\bgh\s+pr\s+merge\b")),
    (
        "file",
        # A shell redirect needs a space before ">" so SQL comparisons (n>100)
        # and PHP arrows (->, =>) do not count.
        re.compile(
            # Plain /tmp/ files are scratch; /tmp/.. is not.
            r"\b(?:rm|rmdir|unlink|shred|truncate|dd)\s+(?:-\S+\s+)*(?!/tmp/(?!\S*\.\.))[/~.\w$\"']"
            r"|\bsed\s+(?:\S+\s+)*-i|\s(?:\d|&)?>>?\s*(?!/dev/(?:null|stdout|stderr|fd/)|/tmp/(?!\S*\.\.))[/~.$]"
            r"|\bfind\b[^\n]*\s-(?:delete|exec|fprint)|INTO\s+(?:OUTFILE|DUMPFILE)\b"
            r"|\bfopen\s*\([^)]*['\"][wax]"
        ),
    ),
    (
        "send",
        re.compile(
            r"\bcurl\b[^\n]*(?:-\w*X\s*(?:POST|PUT|PATCH|DELETE)|--request"
            r"|\s(?:-d|--data\S*|--json|-F|--form|-T|--upload-file)\b)"
            r"|\b(?:sftp|sendmail)\b|\bmail\s*\("
        ),
    ),
    ("unknown", _SUBST_RE),
)
_NET_TEXT = "自動で読めない部分に{label}が含まれます (スクリプトを見てください)"


def _safety_net(raw_script: str, steps: list[_Step]) -> list[_Step]:
    """Add a step for each kind the script contains but no step shows."""
    kinds = {s.kind for s in steps}
    unreadable = "unknown" in kinds
    extra = []
    for kind, pattern in _NET_RULES:
        if kind in kinds and kind != "unknown" and not unreadable:
            continue
        if not pattern.search(raw_script):
            continue
        if kind == "unknown":
            label = "コマンドの中のコマンド (`$( … )` など)"
        else:
            label = _KIND_LABELS[kind]
            label = f" {label}" if label[0].isascii() else label
        extra.append(_Step(_NET_TEXT.format(label=label), kind))
    return steps + extra


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------


@dataclass
class ApprovalCard:
    """Title, why and steps — already masked."""

    title: str
    why: str
    steps: list[str] = field(default_factory=list)
    kinds: list[str] = field(default_factory=list)
    details: str = ""

    def render(self, limit: int = CARD_LIMIT) -> str:
        """Why and steps, fitted to ``limit``; steps that do not fit are counted.

        Steps from the safety net come first, so a cut never hides that part
        of the script could not be read.
        """
        order = sorted(
            range(len(self.steps)),
            key=lambda i: (not self.steps[i].startswith("自動で読めない"), i),
        )
        steps = [_short(self.steps[i], STEP_LIMIT) for i in order]
        kinds = [self.kinds[i] if i < len(self.kinds) else "unknown" for i in order]
        for shown in range(min(len(steps), MAX_STEPS), -1, -1):
            rows = [self.why, "", "やること:"]
            rows += [f"{n}. {s}" for n, s in enumerate(steps[:shown], 1)]
            hidden = kinds[shown:]
            if hidden:
                heavy = next((k for k in _KIND_ORDER if k in hidden and k in _KIND_LABELS), "")
                note = f"、うち{_KIND_LABELS[heavy]}を含む" if heavy else ""
                rows.append(f"…ほか {len(hidden)} 手順{note} (「スクリプトを見る」で全部)")
            text = "\n".join(rows)
            if len(text) <= limit:
                return text
        return self.why[: limit - 40] + "\n\n(手順は「スクリプトを見る」で)"


def _raw_input(tool_input: dict[str, Any]) -> str:
    try:
        return json.dumps(tool_input, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(tool_input)


def build_card(tool_name: str, tool_input: dict[str, Any]) -> ApprovalCard:
    """Build the card for one permission request. Pure; no I/O."""
    why = (
        _short(str(tool_input.get("description") or ""), 400) or "(作業 AI が理由を書いていません)"
    )
    prod = False

    if tool_name == "Bash":
        raw_script = str(tool_input.get("command") or "")
        # Only multi-line keys are masked before parsing (they would split into
        # "commands"); everything else is masked on the way out.
        script = _PEM_RE.sub("-----PRIVATE KEY ***-----", raw_script)
        ctx = _Ctx()
        steps: list[_Step] = []
        for cmd in _split_commands(script):
            steps += _describe(cmd, "", "", ctx)
        steps = _safety_net(raw_script, _merge_temp_upload(steps))
        prod = bool(_PROD_RE.search(raw_script))
        extras = {k: v for k, v in tool_input.items() if k not in {"command", "description"}}
        details = raw_script + (
            "\n\n# 追加の指定: " + json.dumps(extras, ensure_ascii=False) if extras else ""
        )
    elif tool_name == "Write":
        path = str(tool_input.get("file_path") or "")
        steps = [_Step(f"ファイル `{path}` に書き込む (新規作成か上書き)", "file")]
        details = _raw_input(tool_input)
    elif tool_name in {"Edit", "MultiEdit", "NotebookEdit"}:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        steps = [_Step(f"ファイル `{path}` を書き換える", "file")]
        details = _raw_input(tool_input)
    else:
        steps = [_Step(f"`{tool_name}` を実行する", "unknown")]
        details = _raw_input(tool_input)

    if not steps:
        steps = [_Step(f"`{tool_name}` を実行する", "unknown")]

    kinds = {s.kind for s in steps}
    top = next((k for k in _KIND_ORDER if k in kinds), "unknown")
    title = _TITLES[top].format(prod="本番の" if prod else "", prod_db="本番 " if prod else "")

    return ApprovalCard(
        title=mask_secrets(title),
        why=mask_secrets(why),
        steps=[mask_secrets(s.text) for s in steps],
        kinds=[s.kind for s in steps],
        details=mask_secrets(details),
    )


def render_card(card: ApprovalCard) -> tuple[str, str]:
    """Header and body for the card, fitted to Discord's limits."""
    header = f"\U0001f510 {card.title}"[:256]
    return header, card.render()
