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
With no caveat rows, the title is the line an approver acts on, so two rules
hold everywhere in this module:

1. **Only a positively recognised read is a read.** A command, flag, verb or
   SQL statement the parser does not recognise becomes at least
   "コマンドを実行する" — never "読む".
2. **A full-text net backs up the parser.** It counts writes, deletes,
   service changes, pushes, outbound sends and command substitutions in the
   whole script (heredoc bodies included). When it finds more of a kind than
   the parsed steps explain, it adds a step saying so, and the title is taken
   from the heaviest step. A parser miss makes the card heavier, not lighter.

Everything returned here is masked for secrets of the common shapes, and the
masking runs before parsing.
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

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        "-----PRIVATE KEY ***-----",
    ),
    # Authorization headers first: the generic key rule would otherwise mask
    # only the scheme word ("Bearer") and leave the token itself. Unquoted
    # values stop at quotes and shell operators so they cannot swallow them.
    (re.compile(r"(?i)(authorization:\s*(?:bearer|token|basic)\s+)[^\s'\";&|]+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_-]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|"
            r"ACCESS[_-]?KEY|CREDENTIAL|MYSQL_PWD)[A-Z0-9_-]*)(\\?[\"']?\s*[=:]\s*)"
            r"(\\\"(?:[^\"\\]|\\[^\"])*\\\"|\"[^\"]*\"|'[^']*'|[^\s,}'\";&|]+)"
        ),
        r"\1\2***",
    ),
    (re.compile(r"(?i)(--(?:password|passwd|token|secret|api-key)[\s=]+)" + _VALUE), r"\1***"),
    (re.compile(r"(\b(?:mysql\w*|mariadb\w*)\b[^\n|;]*?\s-p)(?!\s)" + _VALUE), r"\1***"),
    (re.compile(r"(\bsshpass\s+-p\s*)" + _VALUE), r"\1***"),
    (re.compile(r"(\s(?:-u|--user)\s+[^:\s'\"]+:)[^\s'\";&|]+"), r"\1***"),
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
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# Splitting a shell script into commands
# ---------------------------------------------------------------------------

#: ``<<WORD`` (not ``<<<``); the word starts with a letter so ``1 << 20`` is not one.
_HEREDOC_RE = re.compile(r"(?<!<)<<-?(?!<)\s*(['\"]?)([A-Za-z_]\w*)\1")
_SUBST_RE = re.compile(r"\$\(|`")


@dataclass
class _Cmd:
    text: str
    body: str = ""  # what this command reads on stdin (heredoc or piped echo)
    broken: bool = False  # heredoc without its end marker


def _split_top_level(line: str) -> list[tuple[str, str]]:
    """Pieces with the operator that follows each: ``&&``, ``||``, ``;``, ``|``."""
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif line.startswith(("&&", "||"), i):
            parts.append(("".join(buf), line[i : i + 2]))
            buf = []
            i += 2
            continue
        elif ch in ";|":
            parts.append(("".join(buf), ch))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append(("".join(buf), ""))
    return [(p.strip(), op) for p, op in parts if p.strip()]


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
        marker = _HEREDOC_RE.search(line)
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
            if marker and _HEREDOC_RE.search(piece):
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


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

_SQL_START_RE = re.compile(
    r"(?is)^\s*(SELECT|EXPLAIN|SHOW|DESCRIBE|DESC|WITH|UPDATE|INSERT|REPLACE|DELETE|"
    r"ALTER|DROP|TRUNCATE|CREATE|RENAME|CALL|GRANT|REVOKE|LOAD|SET|USE)\b"
)
_READ_START_RE = re.compile(r"(?is)^\s*(SELECT|EXPLAIN|SHOW|DESCRIBE|DESC)\b")
_OUTFILE_RE = re.compile(r"(?is)\bINTO\s+(?:OUTFILE|DUMPFILE)\s+['\"]([^'\"]+)['\"]")
_FROM_RE = re.compile(r"(?i)\b(?:FROM|JOIN)\s+`?([A-Za-z_][\w.]*)`?")
_AGG_RE = re.compile(r"(?i)\b(COUNT|SUM|AVG|MAX|MIN|GROUP\s+BY)\b")
_TABLE = r"`?([A-Za-z_][\w.]*)`?"
_UPDATE_RE = re.compile(
    rf"(?is)^\s*UPDATE\s+(?:LOW_PRIORITY\s+|IGNORE\s+)*{_TABLE}(?:\s+(?:AS\s+)?\w+)?\s+SET\s+(.*)$"
)
_INSERT_RE = re.compile(rf"(?is)^\s*INSERT\s+(?:LOW_PRIORITY\s+|IGNORE\s+|INTO\s+)*{_TABLE}")
_DELETE_RE = re.compile(
    rf"(?is)^\s*DELETE\s+(?:LOW_PRIORITY\s+|QUICK\s+|IGNORE\s+)*FROM\s+{_TABLE}(.*)$"
)
_DROP_RE = re.compile(
    rf"(?is)^\s*DROP\s+(TABLE|DATABASE|SCHEMA|VIEW|INDEX)\s+(?:IF\s+EXISTS\s+)?{_TABLE}"
)
_TRUNCATE_RE = re.compile(rf"(?is)^\s*TRUNCATE\s+(?:TABLE\s+)?{_TABLE}")
_ALTER_RE = re.compile(
    rf"(?is)^\s*(ALTER|CREATE|RENAME)\s+(?:TABLE\s+|INDEX\s+\w+\s+ON\s+|VIEW\s+|DATABASE\s+)?"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?{_TABLE}"
)
#: Anything in a script that looks like a DB write, wherever it appears.
_ANY_DB_WRITE_RE = re.compile(
    r"(?i)\b(?:UPDATE\s+\S+\s+(?:\w+\s+)?SET\b|INSERT\s+(?:IGNORE\s+)?INTO\b|REPLACE\s+INTO\b"
    r"|DELETE\s+FROM\b|(?:ALTER|DROP|CREATE|RENAME)\s+(?:TABLE|DATABASE|SCHEMA|INDEX|VIEW)\b"
    r"|TRUNCATE\s+\w+|CALL\s+\w+\s*\()"
    r"|->(?:exec|update|delete|insert|truncate)\s*\("
)
_ANY_DB_READ_RE = re.compile(r"(?is)\bSELECT\b.{0,2000}?\bFROM\b")


def _top_level_where(text: str) -> tuple[str, str]:
    """Split at a WHERE that is not inside parentheses or quotes."""
    depth = 0
    quote = ""
    upper = text.upper()
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and upper.startswith("WHERE", i) and (i == 0 or not text[i - 1].isalnum()):
            return text[:i], text[i + 5 :]
    return text, ""


def _split_sql(sql: str) -> list[str]:
    out: list[str] = []
    buf: list[str] = []
    quote = ""
    for ch in sql:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
            buf.append(ch)
        elif ch == ";":
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    out.append("".join(buf))
    cleaned = []
    for stmt in out:
        lines = [ln for ln in stmt.splitlines() if not ln.strip().startswith("--")]
        stmt = "\n".join(lines).strip()
        if stmt:
            cleaned.append(stmt)
    return cleaned


def _where_text(where: str) -> str:
    return f" (WHERE {_short(where)})" if where.strip() else " (WHERE なし・全行)"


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

    for stmt in _split_sql(sql):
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
        if (out := _OUTFILE_RE.search(stmt)) and _READ_START_RE.match(stmt):
            tables = "、".join(f"`{t}`" for t in _FROM_RE.findall(stmt)[:6]) or "テーブル"
            steps.append(
                _Step(
                    f"{db} の {tables} を読み、結果をファイル `{out.group(1)}` に書き出す", "file"
                )
            )
        elif m := _UPDATE_RE.match(stmt):
            set_part, where = _top_level_where(m.group(2))
            cols = _set_columns(set_part)
            col_text = "、".join(f"`{c}`" for c in cols) + " 列" if cols else "列"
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
            steps.append(_Step(f"{db} の{what} `{m.group(2)}` を丸ごと消す (DROP)", "db_write"))
        elif m := _TRUNCATE_RE.match(stmt):
            steps.append(_Step(f"{db} の `{m.group(1)}` の全行を消す (TRUNCATE)", "db_write"))
        elif m := _ALTER_RE.match(stmt):
            steps.append(
                _Step(f"{db} の `{m.group(2)}` の構造を変える ({m.group(1).upper()})", "db_write")
            )
        elif (m := _INSERT_RE.match(stmt)) and "DUPLICATE KEY" not in stmt.upper():
            steps.append(_Step(f"{db} の `{m.group(1)}` に行を足す", "db_write"))
        else:
            steps.append(
                _Step(f"{db} で読めない SQL を実行する (`{_short(stmt, 40)}`)", "db_write")
            )
    flush()
    return steps


_QUOTED_SQL_RE = re.compile(
    r"([\"'])\s*((?:SELECT|UPDATE|INSERT|DELETE|REPLACE|ALTER|DROP|TRUNCATE|CREATE)\b[^\"']*)\1",
    re.I,
)
#: Things a script can do besides running the SQL we found in it.
_SCRIPT_SIDE_EFFECT_RE = re.compile(
    r"(?i)\b(unlink|rmdir|rename|file_put_contents|fwrite|fputs|copy|mkdir|chmod|chown|mail|"
    r"exec|shell_exec|system|passthru|proc_open|popen|curl_exec|fsockopen|header|"
    r"os\.remove|os\.system|subprocess|requests\.(?:post|put|delete))\s*\("
    r"|->(?:exec|update|delete|insert|truncate|save|send)\s*\(|`[^`]+`"
)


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
#: Commands that only look, as long as they write nothing (redirects handled first).
_PLAIN_READERS = {"ls", "cat", "head", "tail", "grep", "wc", "stat", "df", "du", "ps", "id", "pwd"}
_NOISE = {"echo", "printf", "cd", "true", "sleep", "date", ":"}
_SERVICE_VERBS = {
    "restart": "再起動する",
    "stop": "止める",
    "start": "起動する",
    "reload": "再読み込みする",
    "enable": "自動起動を有効にする",
    "disable": "自動起動を無効にする",
}
_SYSTEMCTL_READS = {"status", "show", "is-active", "is-enabled", "is-failed", "list-units", "cat"}
#: curl options that neither send data nor change the method.
_CURL_SAFE = {
    "-s",
    "-S",
    "-sS",
    "-Ss",
    "-f",
    "-fsS",
    "-sSf",
    "-L",
    "-sL",
    "-fsSL",
    "-k",
    "-v",
    "-i",
    "-I",
    "--silent",
    "--show-error",
    "--fail",
    "--location",
    "--insecure",
    "--verbose",
    "--include",
    "--head",
    "--compressed",
}
_CURL_SAFE_WITH_ARG = {
    "-H",
    "--header",
    "-m",
    "--max-time",
    "--connect-timeout",
    "-w",
    "--write-out",
    "-A",
    "--user-agent",
}
_SSH_ARG_OPTS = set("bcDEeFIiJLlmOoPpQRSWw")
_SUDO_ARG_OPTS = {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"}


def _redirect_target(text: str) -> str:
    m = re.search(r"(?<![-=0-9&<>])>>?\s*([^\s;&|]+)", text)
    if not m or m.group(1).startswith("/dev/"):
        return ""
    return m.group(1).strip("'\"")


def _file_step(text: str, path: str, host: str) -> _Step:
    return _Step(text, "temp" if _is_temp(path) else "file", path=path, host=host)


@dataclass
class _Ctx:
    #: Contents of files written earlier, keyed by (host, path).
    files: dict[tuple[str, str], str] = field(default_factory=dict)


def _curl_steps(toks: list[str], of: str, redirect: str, host: str) -> list[_Step]:
    url = next((t for t in toks[1:] if t.startswith("http")), "")
    method = "GET"
    unknown = False
    out_file = ""
    i = 1
    while i < len(toks):
        t = toks[i]
        if t.startswith("http"):
            pass
        elif t in {"-X", "--request"} and i + 1 < len(toks):
            method = toks[i + 1].upper()
            i += 1
        elif t.startswith("--request="):
            method = t.split("=", 1)[1].upper()
        elif t in {"-o", "--output"} and i + 1 < len(toks):
            out_file = toks[i + 1]
            i += 1
        elif t in _CURL_SAFE:
            pass
        elif t in _CURL_SAFE_WITH_ARG:
            i += 1
        elif t.startswith("-") and not t.startswith("--") and "X" in t:
            # -sX DELETE, -XDELETE
            rest = t[t.index("X") + 1 :]
            if rest:
                method = rest.upper()
            elif i + 1 < len(toks):
                method = toks[i + 1].upper()
                i += 1
        elif t.startswith(("-d", "--data", "--json", "-F", "--form", "-T", "--upload-file")):
            method = (
                method if method != "GET" else ("PUT" if t in {"-T", "--upload-file"} else "POST")
            )
            if t in {
                "-d",
                "--data",
                "--data-raw",
                "--data-binary",
                "--data-urlencode",
                "--json",
                "-F",
                "--form",
                "-T",
                "--upload-file",
            }:
                i += 1
        else:
            unknown = True
        i += 1
    steps: list[_Step]
    if method == "GET" and not unknown:
        steps = [_Step(f"`{_short(url, 80)}` を読む", "read")]
    elif method == "GET":
        steps = [_Step(f"`{_short(url, 80)}` にリクエストを送る (送る中身は読めず)", "send")]
    else:
        steps = [_Step(f"`{_short(url, 80)}` に {method} を送る", "send")]
    for target in (out_file, redirect):
        if target and not target.startswith("/dev/"):
            steps.append(_file_step(f"{of}結果を `{target}` に書き込む", target, host))
    return steps


def _describe(cmd: _Cmd, host: str, db_name: str, ctx: _Ctx) -> list[_Step]:
    """Steps for one command on ``host`` ("" = this server)."""
    text = _HEREDOC_RE.sub("", cmd.text).strip()
    toks = _tokens(text)
    where = _place(host)
    at = f"{where}で " if where else ""
    of = f"{where}の" if where else ""
    if toks is None or cmd.broken:
        return [
            _Step(f"{at}読めないコマンドを実行する (`{_short(text, 40)}`)", "unknown", host=host)
        ]
    if not toks:
        return []
    while toks and toks[0] == "sudo":
        toks = toks[1:]
        while toks and toks[0].startswith("-"):
            opt = toks.pop(0)
            if opt in _SUDO_ARG_OPTS and toks:
                toks.pop(0)
    while toks and re.match(r"^[A-Za-z_]\w*=", toks[0]):
        toks = toks[1:]  # VAR=value prefixes
    if not toks:
        return []
    name = toks[0].rsplit("/", 1)[-1]
    db = db_name or ("本番 DB" if _PROD_RE.search(host) else "DB")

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
        if len(args) >= 2 and ":" in args[-1]:
            src, dst = args[0], args[-1]
            h, _, p = dst.partition(":")
            h = h.split("@")[-1]
            if (host, src) in ctx.files:
                ctx.files[(h, p)] = ctx.files[(host, src)]
            label = "一時ファイル" if _is_temp(p) else "ファイル"
            extra = "。宛先にしか無いファイルは消す (--delete)" if "--delete" in flags else ""
            step = _file_step(f"`{src}` を{_place(h)}の{label} `{p}` に送って置く{extra}", p, h)
            if extra:
                step.kind = "file"
            return [step]
        if len(args) >= 2 and ":" in args[0]:
            h, _, p = args[0].partition(":")
            dest = args[-1]
            return [
                _file_step(
                    f"{_place(h.split('@')[-1])}の `{p}` を手元の `{dest}` に取ってくる", dest, ""
                )
            ]
        return [_Step("読めないファイル転送をする", "send")]

    # SQL on stdin (heredoc / piped) or via mysql -e, only for commands that read it.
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
    if sql:
        steps = _sql_steps(sql, db)
        if name in _INTERPRETERS and len(toks) > 1 and steps:
            steps[0].text = f"{at}`{toks[1]}` を実行して、{steps[0].text}"
            inner = ctx.files.get((host, toks[1]), "")
            if inner and _SCRIPT_SIDE_EFFECT_RE.search(inner):
                steps.append(_side_effect_step(toks[1], inner, at, host))
        if steps:
            return steps

    redirect = _redirect_target(text)
    if name in {"cat", "tee"} and (redirect or (name == "tee" and len(toks) > 1)):
        path = redirect or toks[-1]
        ctx.files[(host, path)] = cmd.body
        label = "一時ファイル" if _is_temp(path) else "ファイル"
        verb = f"{where}に{label} `{path}` を置く" if where else f"{label} `{path}` を作る"
        step = _file_step(verb, path, host)
        step.temp_upload = _is_temp(path) and bool(cmd.body)
        return [step]

    if name in {"rm", "unlink", "shred", "rmdir"}:
        paths = [t for t in toks[1:] if not t.startswith("-")]
        label = "一時ファイル" if paths and all(_is_temp(p) for p in paths) else "ファイル"
        kind = "temp" if label == "一時ファイル" else "file"
        listed = "、".join(f"`{p}`" for p in paths[:5]) + (
            f" ほか {len(paths) - 5} 件" if len(paths) > 5 else ""
        )
        return [_Step(f"{of}{label} {listed} を消す", kind, host=host)]

    if name == "find":
        args = " ".join(t for t in toks[1:] if not t.startswith("-"))
        if any(t in {"-delete", "-exec", "-execdir", "-ok", "-fprint"} for t in toks):
            return [
                _Step(
                    f"{of}`find` で見つけたファイル (`{_short(args, 50)}`) を消す・処理する",
                    "file",
                    host=host,
                )
            ]
        return [_Step(f"{of}`find` でファイルを探す (`{_short(args, 50)}`)", "read", host=host)]

    if name == "sed" and any(t.startswith("-i") or t == "--in-place" for t in toks[1:]):
        target = toks[-1]
        return [_file_step(f"{of}ファイル `{target}` を書き換える", target, host)]
    if name in {"cp", "mv", "install", "ln"}:
        args = [t for t in toks[1:] if not t.startswith("-")]
        if len(args) >= 2:
            verb = {"cp": "コピーする", "mv": "移動する", "install": "置く", "ln": "リンクを張る"}[
                name
            ]
            step = _file_step(f"{of}`{args[0]}` を `{args[-1]}` に{verb}", args[-1], host)
            if name == "mv" and not _is_temp(args[0]):
                step.kind = "file"
            return [step]
    if name in {"chmod", "chown"}:
        return [_file_step(f"{of}`{toks[-1]}` の権限を変える", toks[-1], host)]

    if name in {"systemctl", "service"}:
        verb = next((t for t in toks[1:] if not t.startswith("-")), "")
        unit = (
            next((t for t in toks[2:] if not t.startswith("-")), "")
            if name == "systemctl"
            else toks[1]
            if len(toks) > 1
            else ""
        )
        if name == "service" and len(toks) > 2:
            verb, unit = toks[2], toks[1]
        if verb in _SERVICE_VERBS:
            return [_Step(f"{of}サービス `{unit}` を{_SERVICE_VERBS[verb]}", "service", host=host)]
        if name == "systemctl" and verb in _SYSTEMCTL_READS:
            return [_Step(f"{of}サービス `{unit or '一覧'}` の状態を見る", "read", host=host)]
        return [_Step(f"{of}`{name} {' '.join(toks[1:3])}` を実行する", "service", host=host)]
    if name in {"kill", "pkill", "killall", "reboot", "shutdown", "poweroff", "halt"}:
        return [
            _Step(
                f"{of}`{' '.join(toks[:3])}` を実行する (プロセス・サーバーを止める)",
                "service",
                host=host,
            )
        ]
    if name == "nginx" and "-s" in toks:
        return [_Step(f"{of}nginx に `{toks[-1]}` を送る", "service", host=host)]
    if name == "crontab":
        return [_Step(f"{of}cron を変える", "service", host=host)]
    if name in {"dnf", "yum", "apt", "apt-get", "pip", "pip3", "npm", "composer"} and len(toks) > 1:
        return [
            _Step(f"{of}`{' '.join(toks[:3])}` を実行する (パッケージの変更)", "service", host=host)
        ]

    if name == "git" and len(toks) > 1 and toks[1] == "push":
        return [_Step(f"`git push {' '.join(toks[2:])}` を実行する", "publish")]
    if name == "gh" and toks[1:3] == ["pr", "merge"]:
        return [_Step(f"`gh pr merge {' '.join(toks[3:])}` を実行する", "publish")]

    if name == "curl":
        return _curl_steps(toks, of, redirect, host)

    if redirect:
        return [_file_step(f"{at}`{name}` の出力を `{redirect}` に書き込む", redirect, host)]

    if name in _LOG_READERS:
        files = [t for t in toks[1:] if not t.startswith("-") and "/" in t]
        if files and all("/log/" in p or p.endswith(".log") for p in files):
            kind = " nginx の" if any("nginx" in p for p in files) else ""
            listed = "、".join(f"`{p}`" for p in files)
            return [_Step(f"{of}{kind}ログ {listed} を読む", "log", host=host)]

    if name in _INTERPRETERS and len(toks) > 1:
        script_path = toks[1]
        if script_path.startswith("-"):
            return [
                _Step(f"{at}`{name} {script_path}` で書いたコードを実行する", "unknown", host=host)
            ]
        inner = ctx.files.get((host, script_path), "")
        found = [m.group(2) for m in _QUOTED_SQL_RE.finditer(inner)]
        if found:
            steps = _sql_steps(";\n".join(found), db)
            if steps:
                steps[0].text = f"{at}`{script_path}` を実行して、{steps[0].text}"
                if _SCRIPT_SIDE_EFFECT_RE.search(inner):
                    steps.append(_side_effect_step(script_path, inner, at, host))
                return steps
        return [_Step(f"{at}`{script_path}` を実行する", "unknown", host=host)]

    if name in _NOISE:
        return []
    if name in _PLAIN_READERS:
        args = " ".join(t for t in toks[1:] if not t.startswith("-") and ">" not in t)
        text = (
            f"{at}`{name}` で `{_short(args, 60)}` を見る" if args else f"{at}`{name}` を実行する"
        )
        return [_Step(text, "read", host=host)]
    return [_Step(f"{at}`{' '.join(toks[:2])}` を実行する", "unknown", host=host)]


def _side_effect_step(script: str, code: str, at: str, host: str) -> _Step:
    names = sorted(
        {m.group(0).rstrip("( ").lstrip("->") for m in _SCRIPT_SIDE_EFFECT_RE.finditer(code)}
    )
    return _Step(
        f"{at}`{script}` は DB 以外の処理もする ({'、'.join(f'`{n}`' for n in names[:5])})",
        "unknown",
        host=host,
    )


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
# Full-text safety net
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
    ("publish", re.compile(r"\bgit\s+push\b|\bgh\s+pr\s+merge\b")),
    (
        "file",
        # A shell redirect needs a space before ">" and a path after it, so SQL
        # comparisons (n>100) and PHP arrows (->, =>) do not count.
        re.compile(
            r"\b(?:rm|rmdir|unlink|shred)\s+(?:-\S+\s+)*[/~.\w$]|\bsed\s+(?:\S+\s+)*-i"
            r"|\s>>?\s*(?!/dev/)[/~.$]|\bfind\b[^\n]*\s-(?:delete|exec)|INTO\s+(?:OUTFILE|DUMPFILE)\b"
        ),
    ),
    (
        "send",
        re.compile(
            r"\bcurl\b[^\n]*(?:-\w*X\s*(?:POST|PUT|PATCH|DELETE)|--request|\s(?:-d|--data\S*|--json|-F|--form|-T|--upload-file)\b)"
            r"|\b(?:sftp|sendmail)\b|\bmail\s*\("
        ),
    ),
    ("unknown", _SUBST_RE),
)
_NET_TEXT = "自動で読めない部分に{label}が含まれます (スクリプトを見てください)"


def _safety_net(script: str, steps: list[_Step]) -> list[_Step]:
    """Add a step for each kind the script contains more often than the steps explain."""
    extra = []
    for kind, pattern in _NET_RULES:
        found = len(pattern.findall(script))
        explained = sum(1 for s in steps if s.kind == kind or (kind == "file" and s.kind == "temp"))
        if found > explained:
            label = "コマンドの中のコマンド (`$( … )`)" if kind == "unknown" else _KIND_LABELS[kind]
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

        Steps from the safety net come first among the hidden ones, so a cut
        never hides that part of the script could not be read.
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
    why = str(tool_input.get("description") or "").strip() or "(作業 AI が理由を書いていません)"
    prod = False

    if tool_name == "Bash":
        script = mask_secrets(str(tool_input.get("command") or ""))
        ctx = _Ctx()
        steps: list[_Step] = []
        for cmd in _split_commands(script):
            steps += _describe(cmd, "", "", ctx)
        steps = _safety_net(script, _merge_temp_upload(steps))
        prod = bool(_PROD_RE.search(script))
        extras = {k: v for k, v in tool_input.items() if k not in {"command", "description"}}
        details = script + (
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
        why=mask_secrets(why)[:400],
        steps=[mask_secrets(s.text) for s in steps],
        kinds=[s.kind for s in steps],
        details=mask_secrets(details),
    )


def render_card(card: ApprovalCard) -> tuple[str, str]:
    """Header and body for the card, fitted to Discord's limits."""
    header = f"\U0001f510 {card.title}"[:256]
    return header, card.render()
