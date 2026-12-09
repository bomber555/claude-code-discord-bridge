"""The plain-language permission card: what for, what permission, which steps.

What the card says
------------------
An approver decides on three things, and the card shows only those:

* a title that asks for one concrete permission — "本番 DB の読み取りの許可をください"
* why, in one sentence — the working AI's own ``description`` of the call
* the steps, in order — "本番 DB の `users` の `status` 列を変える (WHERE id=123)"

The title and the steps are read from the command itself (tables, columns,
files, hosts), so they describe what will actually run. The raw script is not
on the card; the approver opens it with a button when they want to read it.

Everything returned here is masked for secrets of the common shapes.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

#: Discord's embed description limit.
CARD_LIMIT = 4096
#: Steps shown on the card; the rest are counted.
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
    # only the scheme word ("Bearer") and leave the token itself.
    (re.compile(r"(?i)(authorization:\s*(?:bearer|token|basic)\s+)\S+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_-]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|"
            r"ACCESS[_-]?KEY|CREDENTIAL)[A-Z0-9_-]*)(\\?[\"']?\s*[=:]\s*)"
            r"(\\\"(?:[^\"\\]|\\[^\"])*\\\"|\"[^\"]*\"|'[^']*'|[^\s,}]+)"
        ),
        r"\1\2***",
    ),
    (re.compile(r"(?i)(--(?:password|passwd|token|secret|api-key)\s+)\S+"), r"\1***"),
    (re.compile(r"(\b(?:mysql\w*|mariadb\w*)\b[^\n|;]*?\s-p)(?!\s)\S+"), r"\1***"),
    (re.compile(r"(\bsshpass\s+-p\s*)\S+"), r"\1***"),
    (re.compile(r"(\s(?:-u|--user)\s+[^:\s]+:)\S+"), r"\1***"),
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
# Splitting a shell command into steps
# ---------------------------------------------------------------------------

_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1")


@dataclass
class _Cmd:
    text: str
    body: str = ""  # heredoc fed to this command's stdin


def _split_top_level(line: str) -> list[str]:
    """Split on ``&&``, ``||``, ``;`` and ``|`` outside quotes."""
    parts: list[str] = []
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
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        elif ch in ";|":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _split_commands(script: str) -> list[_Cmd]:
    """Commands in order, each with the heredoc it reads, if any."""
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
        pieces = _split_top_level(line)
        for piece in pieces:
            cmd = _Cmd(piece)
            if marker and _HEREDOC_RE.search(piece):
                cmd.body = "\n".join(body_lines)
            cmds.append(cmd)
    return cmds


def _tokens(text: str) -> list[str]:
    try:
        return shlex.split(text, comments=False, posix=True)
    except ValueError:
        return text.split()


# ---------------------------------------------------------------------------
# Describing one command
# ---------------------------------------------------------------------------

_PROD_RE = re.compile(r"(?i)prod")


def _place(host: str) -> str:
    if not host:
        return ""
    return "本番サーバー" if _PROD_RE.search(host) else f"`{host}`"


@dataclass
class _Step:
    text: str
    kind: str = "other"  # db_write / db_read / service / publish / log / send / file / other
    path: str = ""
    host: str = ""


_SQL_SPLIT_RE = re.compile(r";;?\s*(?:\n|$)|;\s+(?=[A-Za-z])")
_DB_WRITE_RE = re.compile(
    r"(?is)^\s*(UPDATE\s+`?(\w+)`?\s+SET\s+(.+?)(?:\s+WHERE\s+(.+))?$"
    r"|INSERT\s+(?:IGNORE\s+)?INTO\s+`?(\w+)`?"
    r"|REPLACE\s+INTO\s+`?(\w+)`?"
    r"|DELETE\s+FROM\s+`?(\w+)`?(?:\s+WHERE\s+(.+))?$)"
)
_DDL_RE = re.compile(
    r"(?is)^\s*(ALTER|DROP|TRUNCATE|CREATE)\s+(?:TABLE|INDEX|VIEW|DATABASE)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?`?(\w+)`?"
)
_FROM_RE = re.compile(r"(?i)\b(?:FROM|JOIN)\s+`?([A-Za-z_]\w*)`?")
_SELECT_RE = re.compile(r"(?is)^\s*(SELECT|EXPLAIN|SHOW|DESCRIBE)\b")
_AGG_RE = re.compile(r"(?i)\b(COUNT|SUM|AVG|MAX|MIN|GROUP\s+BY)\b")


def _short(text: str, limit: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _sql_steps(sql: str, db: str) -> list[_Step]:
    statements = [s.strip() for s in _SQL_SPLIT_RE.split(sql) if s and s.strip()]
    steps: list[_Step] = []
    read_tables: list[str] = []
    reads = 0
    aggregate = False
    for stmt in statements:
        ddl = _DDL_RE.match(stmt)
        if ddl:
            steps.append(
                _Step(
                    f"{db} の `{ddl.group(2)}` の構造を変える ({ddl.group(1).upper()})", "db_write"
                )
            )
            continue
        w = _DB_WRITE_RE.match(stmt)
        if w:
            if w.group(2):
                cols = sorted(
                    {c.split("=")[0].strip(" `") for c in re.split(r",(?![^()]*\))", w.group(3))}
                )
                where = f" (WHERE {_short(w.group(4))})" if w.group(4) else " (WHERE なし・全行)"
                col_text = "、".join(f"`{c}`" for c in cols if c)
                steps.append(
                    _Step(f"{db} の `{w.group(2)}` の {col_text} 列を変える{where}", "db_write")
                )
            elif w.group(5) or w.group(6):
                steps.append(_Step(f"{db} の `{w.group(5) or w.group(6)}` に行を足す", "db_write"))
            else:
                where = f" (WHERE {_short(w.group(8))})" if w.group(8) else " (WHERE なし・全行)"
                steps.append(_Step(f"{db} の `{w.group(7)}` から行を消す{where}", "db_write"))
            continue
        if _SELECT_RE.match(stmt):
            reads += 1
            aggregate = aggregate or bool(_AGG_RE.search(stmt))
            for t in _FROM_RE.findall(stmt):
                if t not in read_tables and t.lower() not in {"select", "dual"}:
                    read_tables.append(t)
    if reads:
        tables = "、".join(f"`{t}`" for t in read_tables[:6]) or "テーブル"
        what = "集計" if aggregate else "クエリ"
        steps.insert(0, _Step(f"{db} の {tables} を読む ({what} {reads} 本)", "db_read"))
    return steps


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
_QUOTED_SQL_RE = re.compile(
    r"([\"'])\s*((?:SELECT|UPDATE|INSERT|DELETE|REPLACE|ALTER|DROP|TRUNCATE|CREATE)\b[^\"']*)\1",
    re.I,
)


def _sql_in_code(code: str) -> str:
    """SQL string literals inside a script (PHP / Python), one per line."""
    found = [m.group(2) for m in _QUOTED_SQL_RE.finditer(code)]
    return ";\n".join(found) if found else code


_LOG_READERS = {"cat", "tail", "head", "grep", "zcat", "zgrep", "less", "awk", "wc", "sed"}
_NOISE = {"echo", "printf", "cd", "true", "export", "sleep", "set", "date", ":"}
_SERVICE_VERBS = {
    "restart": "再起動する",
    "stop": "止める",
    "start": "起動する",
    "reload": "再読み込みする",
    "enable": "自動起動を有効にする",
    "disable": "自動起動を無効にする",
}


def _redirect_target(text: str) -> str:
    m = re.search(r"(?<![-=0-9&<>])>>?\s*([^\s;&|]+)", text)
    if not m or m.group(1).startswith("/dev/"):
        return ""
    return m.group(1).strip("'\"")


def _describe(cmd: _Cmd, host: str, db_name: str, files: dict[str, str]) -> list[_Step]:
    """Steps for one command. ``files`` remembers what written files contain."""
    # The heredoc marker belongs to the shell, not to the command's arguments.
    cmd = _Cmd(_HEREDOC_RE.sub("", cmd.text).strip(), cmd.body)
    toks = _tokens(cmd.text)
    if not toks:
        return []
    if toks[0] == "sudo":
        toks = toks[1:] or toks
    name = toks[0].rsplit("/", 1)[-1]
    where = _place(host)
    at = f"{where}で " if where else ""
    of = f"{where}の" if where else ""

    if name == "ssh":
        rest = [t for t in toks[1:]]
        while rest and rest[0].startswith("-"):
            opt = rest.pop(0)
            if opt in {"-i", "-p", "-o", "-l", "-F", "-J"} and rest:
                rest.pop(0)
        if not rest:
            return [_Step("ssh で接続する")]
        target = rest[0].split("@")[-1]
        inner = " ".join(rest[1:])
        db = "本番 DB" if _PROD_RE.search(target) else f"`{target}` の DB"
        steps: list[_Step] = []
        for sub in _split_top_level(inner):
            # The heredoc is stdin for the remote side; only an interpreter reads it.
            first = (_tokens(sub) or [""])[0].rsplit("/", 1)[-1]
            body = cmd.body if first in _STDIN_READERS else ""
            steps += _describe(_Cmd(sub, body), target, db, files)
        return steps or [_Step(f"{_place(target)}に接続する", host=target)]

    if name in {"scp", "rsync"}:
        args = [t for t in toks[1:] if not t.startswith("-")]
        if len(args) >= 2:
            dst = args[-1]
            if ":" in dst:
                h, _, p = dst.partition(":")
                h = h.split("@")[-1]
                if args[0] in files:
                    files[p] = files[args[0]]
                return [_Step(f"`{args[0]}` を{_place(h)}の `{p}` に送る", "send", path=p, host=h)]
            src = args[0]
            if ":" in src:
                h, _, p = src.partition(":")
                return [_Step(f"{_place(h.split('@')[-1])}の `{p}` を手元に取ってくる", "other")]
        return [_Step("ファイルを転送する", "send")]

    sql = (
        cmd.body
        if _SELECT_RE.search(cmd.body) or _DB_WRITE_RE.search(cmd.body) or _DDL_RE.search(cmd.body)
        else ""
    )
    if name in {"mysql", "mariadb"}:
        for i, t in enumerate(toks):
            if t in {"-e", "--execute"} and i + 1 < len(toks):
                sql = toks[i + 1]
            elif t.startswith("--execute="):
                sql = t.split("=", 1)[1]
    if sql:
        db = db_name or ("本番 DB" if _PROD_RE.search(cmd.text + sql) else "DB")
        steps = _sql_steps(sql, db)
        if steps:
            return steps

    if name == "cat" and _redirect_target(cmd.text):
        path = _redirect_target(cmd.text)
        files[path] = cmd.body
        label = "一時ファイル" if path.startswith("/tmp/") else "ファイル"
        if where:
            return [_Step(f"{where}に{label} `{path}` を置く", "send", path=path, host=host)]
        return [_Step(f"{label} `{path}` を作る", "file", path=path, host=host)]

    if name in {"rm", "unlink", "shred"}:
        paths = [t for t in toks[1:] if not t.startswith("-")]
        label = "一時ファイル" if all(p.startswith("/tmp/") for p in paths) else "ファイル"
        return [
            _Step(
                f"{of}{label} " + "、".join(f"`{p}`" for p in paths) + " を消す", "file", host=host
            )
        ]

    if name in {"systemctl", "service"}:
        verb = next((t for t in toks[1:] if t in _SERVICE_VERBS), "")
        unit = next((t for t in toks[1:] if not t.startswith("-") and t not in _SERVICE_VERBS), "")
        if verb:
            return [_Step(f"{of}サービス `{unit}` を{_SERVICE_VERBS[verb]}", "service", host=host)]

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
            elif t in {"-d", "--data", "--data-binary", "-F", "--form"} and method == "GET":
                method = "POST"
        if method == "GET":
            return [_Step(f"`{_short(url, 80)}` を読む")]
        return [_Step(f"`{_short(url, 80)}` に {method} を送る", "send")]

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

    if name == "sed" and any(t.startswith("-i") for t in toks[1:]):
        target = toks[-1]
        return [_Step(f"{of}ファイル `{target}` を書き換える", "file", path=target, host=host)]
    if name in {"cp", "mv"}:
        args = [t for t in toks[1:] if not t.startswith("-")]
        if len(args) >= 2:
            verb = "コピーする" if name == "cp" else "移動する"
            return [
                _Step(f"{of}`{args[0]}` を `{args[-1]}` に{verb}", "file", path=args[-1], host=host)
            ]
    if name in {"chmod", "chown"}:
        return [_Step(f"{of}`{toks[-1]}` の権限を変える", "file", host=host)]
    if name == "crontab":
        return [_Step(f"{of}cron を変える", "service", host=host)]

    redirect = _redirect_target(cmd.text)
    if name in _NOISE and not redirect:
        return []
    if redirect:
        return [
            _Step(
                f"{at}`{name}` の出力を `{redirect}` に書き込む", "file", path=redirect, host=host
            )
        ]
    if name in {"php", "python", "python3", "node", "bash", "sh"} and len(toks) > 1:
        inner_sql = files.get(toks[1], "")
        if _QUOTED_SQL_RE.search(inner_sql):
            sql_steps = _sql_steps(_sql_in_code(inner_sql), db_name or "DB")
            if sql_steps:
                return sql_steps
        return [_Step(f"{at}`{toks[1]}` を実行する", host=host)]
    return [_Step(f"{at}`{name}` を実行する", host=host)]


def _merge_temp_upload(steps: list[_Step]) -> list[_Step]:
    """'create /tmp/x locally' + 'send /tmp/x to prod' reads as one step."""
    merged: list[_Step] = []
    i = 0
    while i < len(steps):
        s = steps[i]
        nxt = steps[i + 1] if i + 1 < len(steps) else None
        if (
            s.kind == "file"
            and not s.host
            and s.path
            and nxt is not None
            and nxt.kind == "send"
            and f"`{s.path}`" in nxt.text
        ):
            label = "一時ファイル" if nxt.path.startswith("/tmp/") else "ファイル"
            merged.append(
                _Step(
                    f"{_place(nxt.host)}に{label} `{nxt.path}` を置く", "send", nxt.path, nxt.host
                )
            )
            i += 2
            continue
        merged.append(s)
        i += 1
    return merged


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------

_TITLE_ORDER = (
    ("db_write", "{prod}DB の変更の許可をください"),
    ("service", "{prod}サービスを操作する許可をください"),
    ("publish", "GitHub への反映の許可をください"),
    ("db_read", "{prod}DB の読み取りの許可をください"),
    ("log", "{prod}ログを読む許可をください"),
    ("send", "{prod}サーバーへの送信の許可をください"),
    ("file", "{prod}ファイルを変える許可をください"),
)


@dataclass
class ApprovalCard:
    """Title, why and steps — already masked."""

    title: str
    why: str
    steps: list[str] = field(default_factory=list)
    details: str = ""

    def render(self) -> str:
        rows = [self.why, "", "やること:"]
        shown = self.steps[:MAX_STEPS]
        rows += [f"{i}. {s}" for i, s in enumerate(shown, 1)]
        if len(self.steps) > MAX_STEPS:
            rows.append(f"…ほか {len(self.steps) - MAX_STEPS} 手順 (「スクリプトを見る」で全部)")
        return "\n".join(rows)


def _raw_input(tool_input: dict[str, Any]) -> str:
    try:
        return json.dumps(tool_input, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(tool_input)


def build_card(tool_name: str, tool_input: dict[str, Any]) -> ApprovalCard:
    """Build the card for one permission request. Pure; no I/O."""
    why = str(tool_input.get("description") or "").strip() or "(作業 AI が理由を書いていません)"

    if tool_name == "Bash":
        script = str(tool_input.get("command") or "")
        steps: list[_Step] = []
        files: dict[str, str] = {}
        # Mask first, so a multi-line secret cannot be read as commands.
        for cmd in _split_commands(mask_secrets(script)):
            steps += _describe(cmd, "", "", files)
        steps = _merge_temp_upload(steps)
        extras = [k for k in tool_input if k not in {"command", "description"}]
        details = script + (
            "\n\n# 追加の指定: "
            + json.dumps({k: tool_input[k] for k in extras}, ensure_ascii=False)
            if extras
            else ""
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
        steps = [_Step(f"`{tool_name}` を実行する")]
        details = _raw_input(tool_input)

    if not steps:
        steps = [_Step(f"`{tool_name}` を実行する")]

    kinds = {s.kind for s in steps}
    prod = any(_PROD_RE.search(s.host) for s in steps) or any("本番" in s.text for s in steps)
    title = "コマンドを実行する許可をください"
    for kind, template in _TITLE_ORDER:
        if kind in kinds:
            title = template.format(
                prod="本番 " if prod and kind.startswith("db") else ("本番の" if prod else "")
            )
            break

    return ApprovalCard(
        title=mask_secrets(title),
        why=mask_secrets(why)[:400],
        steps=[mask_secrets(s.text) for s in steps],
        details=mask_secrets(details),
    )


def render_card(card: ApprovalCard) -> tuple[str, str]:
    """Header and body for the card, fitted to Discord's limits."""
    header = f"\U0001f510 {card.title}"[:256]
    return header, card.render()[:CARD_LIMIT]
