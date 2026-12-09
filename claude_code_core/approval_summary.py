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
With no caveat rows, the title is the line an approver acts on. So it is not
decided by the step parser alone. A full-text scan of the whole script (heredoc
bodies included) looks for writes, deletes, service changes, pushes and
outbound HTTP; anything it finds that no parsed step explains becomes its own
step — "自動で読めない部分に DB の変更が含まれます" — and the title is chosen
from all steps. A parser miss therefore makes the card heavier, never lighter.
Commands or SQL the parser cannot read are listed as such, by name.

Everything returned here is masked for secrets of the common shapes, and the
masking runs before parsing.
"""

from __future__ import annotations

import json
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

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        "-----PRIVATE KEY ***-----",
    ),
    # Authorization headers first: the generic key rule would otherwise mask
    # only the scheme word ("Bearer") and leave the token itself. The token
    # match stops at quotes and shell operators so it cannot swallow them.
    (re.compile(r"(?i)(authorization:\s*(?:bearer|token|basic)\s+)[^\s'\";&|]+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_-]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|"
            r"ACCESS[_-]?KEY|CREDENTIAL)[A-Z0-9_-]*)(\\?[\"']?\s*[=:]\s*)"
            r"(\\\"(?:[^\"\\]|\\[^\"])*\\\"|\"[^\"]*\"|'[^']*'|[^\s,}'\";&|]+)"
        ),
        r"\1\2***",
    ),
    (re.compile(r"(?i)(--(?:password|passwd|token|secret|api-key)\s+)[^\s'\";&|]+"), r"\1***"),
    (re.compile(r"(\b(?:mysql\w*|mariadb\w*)\b[^\n|;]*?\s-p)(?!\s)[^\s'\";&|]+"), r"\1***"),
    (re.compile(r"(\bsshpass\s+-p\s*)[^\s'\";&|]+"), r"\1***"),
    (re.compile(r"(\s(?:-u|--user)\s+[^:\s]+:)[^\s'\";&|]+"), r"\1***"),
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
    return path.startswith("/tmp/")


def _short(text: str, limit: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# Splitting a shell script into commands
# ---------------------------------------------------------------------------

_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1")


@dataclass
class _Cmd:
    text: str
    body: str = ""  # what this command reads on stdin (heredoc or piped echo)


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
        if marker:
            end = marker.group(2)
            while i < len(lines) and lines[i].strip() != end:
                body_lines.append(lines[i])
                i += 1
            i += 1  # the end marker
        piped = ""
        for piece, op in _split_top_level(line):
            cmd = _Cmd(piece, piped)
            piped = ""
            if marker and _HEREDOC_RE.search(piece):
                cmd.body = "\n".join(body_lines)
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
_FROM_RE = re.compile(r"(?i)\b(?:FROM|JOIN)\s+`?([A-Za-z_][\w.]*)`?")
_AGG_RE = re.compile(r"(?i)\b(COUNT|SUM|AVG|MAX|MIN|GROUP\s+BY)\b")
_TABLE = r"`?([A-Za-z_][\w.]*)`?"
_UPDATE_RE = re.compile(
    rf"(?is)^\s*UPDATE\s+(?:LOW_PRIORITY\s+|IGNORE\s+)*{_TABLE}(?:\s+(?:AS\s+)?\w+)?\s+SET\s+(.*)$"
)
_INSERT_RE = re.compile(
    rf"(?is)^\s*(?:INSERT|REPLACE)\s+(?:LOW_PRIORITY\s+|IGNORE\s+|INTO\s+)*{_TABLE}"
)
_DELETE_RE = re.compile(
    rf"(?is)^\s*DELETE\s+(?:LOW_PRIORITY\s+|QUICK\s+|IGNORE\s+)*FROM\s+{_TABLE}(.*)$"
)
_DDL_RE = re.compile(
    rf"(?is)^\s*(ALTER|DROP|TRUNCATE|CREATE|RENAME)\s+(?:TABLE\s+|INDEX\s+\w+\s+ON\s+|VIEW\s+|DATABASE\s+)?"
    rf"(?:IF\s+(?:NOT\s+)?EXISTS\s+)?{_TABLE}"
)
#: Anything in a script that looks like a DB write, wherever it appears.
_ANY_DB_WRITE_RE = re.compile(
    r"(?i)\b(UPDATE\s+\S+\s+(?:\w+\s+)?SET\b|INSERT\s+(?:IGNORE\s+)?INTO\b|REPLACE\s+INTO\b|DELETE\s+FROM\b"
    r"|(?:ALTER|DROP|TRUNCATE|CREATE|RENAME)\s+(?:TABLE|DATABASE|INDEX|VIEW)\b|TRUNCATE\s+\w+"
    r"|\bCALL\s+\w+\s*\(|->exec\s*\()"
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


def _sql_steps(sql: str, db: str) -> list[_Step]:
    """One step per write, consecutive reads merged — in statement order."""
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
        if _READ_START_RE.match(stmt) and not _ANY_DB_WRITE_RE.search(stmt):
            pending_reads += 1
            pending_agg = pending_agg or bool(_AGG_RE.search(stmt))
            for t in _FROM_RE.findall(stmt):
                if t not in pending_tables:
                    pending_tables.append(t)
            continue
        flush()
        if m := _UPDATE_RE.match(stmt):
            set_part, where = _top_level_where(m.group(2))
            cols = []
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
            col_text = "、".join(f"`{c}`" for c in cols) + " 列" if cols else "列 "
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
        elif m := _DDL_RE.match(stmt):
            steps.append(
                _Step(f"{db} の `{m.group(2)}` の構造を変える ({m.group(1).upper()})", "db_write")
            )
        elif m := _INSERT_RE.match(stmt):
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
_LOG_READERS = {"cat", "tail", "head", "grep", "zcat", "zgrep", "less", "awk", "wc"}
_PLAIN_READERS = {"ls", "cat", "head", "tail", "grep", "find", "wc", "stat", "df", "du", "ps", "id"}
_NOISE = {"echo", "printf", "cd", "true", "export", "sleep", "set", "date", ":"}
_SERVICE_VERBS = {
    "restart": "再起動する",
    "stop": "止める",
    "start": "起動する",
    "reload": "再読み込みする",
    "enable": "自動起動を有効にする",
    "disable": "自動起動を無効にする",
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


def _describe(cmd: _Cmd, host: str, db_name: str, ctx: _Ctx) -> list[_Step]:
    """Steps for one command on ``host`` ("" = this server)."""
    text = _HEREDOC_RE.sub("", cmd.text).strip()
    toks = _tokens(text)
    where = _place(host)
    at = f"{where}で " if where else ""
    of = f"{where}の" if where else ""
    if toks is None:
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
        inner = " ".join(rest[1:]).strip()
        rdb = "本番 DB" if _PROD_RE.search(target) else f"`{target}` の DB"
        if cmd.body and inner in {"", "bash", "sh", "bash -s", "sh -s"}:
            # The heredoc is a script that runs on the remote side.
            steps: list[_Step] = []
            for sub in _split_commands(cmd.body):
                steps += _describe(sub, target, rdb, ctx)
            return steps or [_Step(f"{_place(target)}でコマンドを実行する", "unknown", host=target)]
        steps = []
        for sub, _op in _split_top_level(inner):
            first = ((_tokens(sub) or [""]) or [""])[0].rsplit("/", 1)[-1]
            body = cmd.body if first in _STDIN_READERS else ""
            steps += _describe(_Cmd(sub, body), target, rdb, ctx)
        return steps or [_Step(f"{_place(target)}に接続する", "unknown", host=target)]

    if name in {"bash", "sh"} and len(toks) > 2 and toks[1] == "-c":
        steps = []
        for sub in _split_commands(toks[2]):
            steps += _describe(sub, host, db_name, ctx)
        return steps

    if name in {"scp", "rsync"}:
        args = [t for t in toks[1:] if not t.startswith("-")]
        if len(args) >= 2 and ":" in args[-1]:
            src, dst = args[0], args[-1]
            h, _, p = dst.partition(":")
            h = h.split("@")[-1]
            if (host, src) in ctx.files:
                ctx.files[(h, p)] = ctx.files[(host, src)]
            label = "一時ファイル" if _is_temp(p) else "ファイル"
            kind = "temp" if _is_temp(p) else "send"
            return [_Step(f"`{src}` を{_place(h)}の{label} `{p}` に送る", kind, path=p, host=h)]
        if len(args) >= 2 and ":" in args[0]:
            h, _, p = args[0].partition(":")
            return [_Step(f"{_place(h.split('@')[-1])}の `{p}` を手元に取ってくる", "read")]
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

    if name in {"rm", "unlink", "shred"}:
        paths = [t for t in toks[1:] if not t.startswith("-")]
        label = "一時ファイル" if paths and all(_is_temp(p) for p in paths) else "ファイル"
        kind = "temp" if label == "一時ファイル" else "file"
        listed = "、".join(f"`{p}`" for p in paths[:5]) + (
            f" ほか {len(paths) - 5} 件" if len(paths) > 5 else ""
        )
        return [_Step(f"{of}{label} {listed} を消す", kind, host=host)]

    if name == "sed" and any(t.startswith("-i") or t == "--in-place" for t in toks[1:]):
        target = toks[-1]
        return [_file_step(f"{of}ファイル `{target}` を書き換える", target, host)]
    if name in {"cp", "mv", "install", "ln"}:
        args = [t for t in toks[1:] if not t.startswith("-")]
        if len(args) >= 2:
            verb = {"cp": "コピーする", "mv": "移動する", "install": "置く", "ln": "リンクを張る"}[
                name
            ]
            return [_file_step(f"{of}`{args[0]}` を `{args[-1]}` に{verb}", args[-1], host)]
    if name in {"chmod", "chown"}:
        return [_file_step(f"{of}`{toks[-1]}` の権限を変える", toks[-1], host)]

    if name in {"systemctl", "service"}:
        verb = next((t for t in toks[1:] if t in _SERVICE_VERBS), "")
        unit = next((t for t in toks[1:] if not t.startswith("-") and t not in _SERVICE_VERBS), "")
        if verb:
            return [_Step(f"{of}サービス `{unit}` を{_SERVICE_VERBS[verb]}", "service", host=host)]
        return [_Step(f"{of}`{name}` で状態を見る", "read", host=host)]
    if name == "nginx" and "-s" in toks:
        return [_Step(f"{of}nginx に `{toks[-1]}` を送る", "service", host=host)]
    if name == "crontab":
        return [_Step(f"{of}cron を変える", "service", host=host)]

    if name == "git" and len(toks) > 1 and toks[1] == "push":
        target = " ".join(t for t in toks[2:] if not t.startswith("-"))
        return [_Step(f"git の変更を push する ({target or '既定の送り先'})", "publish")]
    if name == "gh" and toks[1:3] == ["pr", "merge"]:
        num = next((t for t in toks[3:] if not t.startswith("-")), "")
        return [_Step(f"PR {num} をマージする", "publish")]

    if name == "curl":
        url = next((t for t in toks[1:] if t.startswith("http")), "")
        method = "GET"
        for i, t in enumerate(toks):
            if t in {"-X", "--request"} and i + 1 < len(toks):
                method = toks[i + 1].upper()
            elif t.startswith("-X") and len(t) > 2:
                method = t[2:].upper()
            elif t in {"-T", "--upload-file"}:
                method = "PUT" if method == "GET" else method
            elif (t.startswith(("-d", "--data", "--json", "-F", "--form"))) and method == "GET":
                method = "POST"
        steps = (
            [_Step(f"`{_short(url, 80)}` を読む", "read")]
            if method == "GET"
            else [_Step(f"`{_short(url, 80)}` に {method} を送る", "send")]
        )
        if redirect:
            steps.append(_file_step(f"{of}結果を `{redirect}` に書き込む", redirect, host))
        return steps

    if redirect:
        return [_file_step(f"{at}`{name}` の出力を `{redirect}` に書き込む", redirect, host)]

    if name in _LOG_READERS:
        logs = [t for t in toks[1:] if "/log/" in t or t.endswith(".log")]
        if logs:
            kind = " nginx の" if any("nginx" in p for p in logs) else ""
            return [
                _Step(
                    f"{of}{kind}ログ " + "、".join(f"`{p}`" for p in logs) + " を読む",
                    "log",
                    host=host,
                )
            ]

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
                return steps
        return [_Step(f"{at}`{script_path}` を実行する", "unknown", host=host)]

    if name in _NOISE:
        return []
    if name in _PLAIN_READERS:
        args = " ".join(t for t in toks[1:] if not t.startswith("-") and ">" not in t)
        return [
            _Step(
                f"{at}`{name}` で `{_short(args, 60)}` を見る"
                if args
                else f"{at}`{name}` を実行する",
                "read",
                host=host,
            )
        ]
    return [_Step(f"{at}`{name}` を実行する", "unknown", host=host)]


def _merge_temp_upload(steps: list[_Step]) -> list[_Step]:
    """'write /tmp/x from a heredoc' + 'send /tmp/x' reads as one step."""
    merged: list[_Step] = []
    i = 0
    while i < len(steps):
        s = steps[i]
        nxt = steps[i + 1] if i + 1 < len(steps) else None
        if (
            s.temp_upload
            and not s.host
            and nxt is not None
            and f"`{s.path}`" in nxt.text
            and _is_temp(nxt.path)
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

_NET_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "db_write",
        _ANY_DB_WRITE_RE,
        "自動で読めない部分に DB の変更が含まれます (スクリプトを見てください)",
    ),
    (
        "service",
        re.compile(
            r"\b(?:systemctl|service)\s+(?:\S+\s+)?(?:restart|stop|start|reload|enable|disable)\b|\bnginx\s+-s\b|\bcrontab\b"
        ),
        "自動で読めない部分にサービスの操作が含まれます (スクリプトを見てください)",
    ),
    (
        "publish",
        re.compile(r"\bgit\s+push\b|\bgh\s+pr\s+merge\b"),
        "自動で読めない部分に GitHub への反映が含まれます (スクリプトを見てください)",
    ),
    (
        "file",
        re.compile(
            # A shell redirect needs a space before ">" and a path after it, so
            # SQL comparisons (n>100) and PHP arrows (->, =>) do not count.
            r"\brm\s+(?:-\S+\s+)*(?!/tmp/)[/~.\w$]|\bsed\s+(?:\S+\s+)*-i"
            r"|\s>>?\s*(?!/dev/|/tmp/)[/~.$]"
        ),
        "自動で読めない部分にファイルの変更・削除が含まれます (スクリプトを見てください)",
    ),
    (
        "send",
        re.compile(
            r"\bcurl\b[^\n]*(?:-X\s*(?:POST|PUT|PATCH|DELETE)|\s(?:-d|--data\S*|--json|-F|--form|-T|--upload-file)\b)|\b(?:sftp|mail|sendmail)\b"
        ),
        "自動で読めない部分に外部への送信が含まれます (スクリプトを見てください)",
    ),
)


def _safety_net(script: str, steps: list[_Step]) -> list[_Step]:
    kinds = {s.kind for s in steps}
    extra = []
    for kind, pattern, text in _NET_RULES:
        if kind not in kinds and pattern.search(script):
            extra.append(_Step(text, kind))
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
    details: str = ""

    def render(self, limit: int = CARD_LIMIT) -> str:
        """Why and steps, fitted to ``limit``; steps that do not fit are counted."""
        steps = [_short(s, STEP_LIMIT) for s in self.steps]
        for shown in range(min(len(steps), MAX_STEPS), -1, -1):
            rows = [self.why, "", "やること:"]
            rows += [f"{i}. {s}" for i, s in enumerate(steps[:shown], 1)]
            if len(steps) > shown:
                rows.append(f"…ほか {len(steps) - shown} 手順 (「スクリプトを見る」で全部)")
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
        details=mask_secrets(details),
    )


def render_card(card: ApprovalCard) -> tuple[str, str]:
    """Header and body for the card, fitted to Discord's limits."""
    header = f"\U0001f510 {card.title}"[:256]
    return header, card.render()
