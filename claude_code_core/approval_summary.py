"""A plain-language summary of a tool permission request (Japanese card).

Why this exists
---------------
A permission card that shows only the raw tool input asks the approver to read
code. When the command uploads a temporary PHP file to production, runs an
aggregate SQL there and deletes the file, the approver cannot tell from a JSON
blob that this is a write to production. This module turns the request into
the few facts a person decides on: what for, where, what it changes, what it
sends out, how far the permission reaches, and what happens if they refuse.

What it must never do
---------------------
Every line is derived from the request itself (tool name, tool input, the hook's
reason). The working AI's own ``description`` is shown, but labelled as its own
claim, and it never decides a safety line. Detection is pattern based and
therefore incomplete, so the absence of a match is reported as
"検出されず（未確認）", never as "なし" or "安全". Load is never inferred.

Secrets are masked in everything this module returns, including the details
block that quotes the raw input.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

#: Longest raw input quoted in the details block.
MAX_DETAIL_CHARS = 2500

_UNKNOWN = "未確認"

# ---------------------------------------------------------------------------
# Secret masking
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization headers first: the generic key rule would otherwise mask
    # only the scheme word ("Bearer") and leave the token itself.
    (re.compile(r"(?i)(authorization:\s*(?:bearer|token|basic)\s+)\S+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    # key=value / key: value where the key names a secret
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|PWD|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|"
            r"ACCESS_?KEY|CREDENTIAL|AUTH)[A-Z0-9_]*)(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
        ),
        r"\1\2***",
    ),
    # mysql -pSECRET / --password=SECRET
    (re.compile(r"(\s-p)(?!\s)\S+"), r"\1***"),
    (re.compile(r"(?i)(--password[= ])\S+"), r"\1***"),
    # Well-known token shapes
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "gh*_***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "github_pat_***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "sk-***"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), "xox*-***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***"),
    # URL credentials: scheme://user:pass@host
    (re.compile(r"(://[^/\s:@]+:)[^@\s/]+@"), r"\1***@"),
)


def mask_secrets(text: str) -> str:
    """Replace anything that looks like a credential with ``***``."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


@dataclass
class _Finding:
    label: str
    writes: bool = False
    sends: bool = False
    reads: bool = False


_REMOTE_RE = re.compile(r"\bssh\s+(?:-\S+\s+(?:\S+\s+)?)*([A-Za-z0-9_.@-]+)")
_SCP_RE = re.compile(r"\b(?:scp|rsync)\b[^\n;|&]*?\s([A-Za-z0-9_.@-]+):")

_BASH_RULES: tuple[tuple[re.Pattern[str], _Finding], ...] = (
    (re.compile(r"\b(?:scp|rsync|sftp)\b"), _Finding("ファイルの転送", writes=True, sends=True)),
    (
        re.compile(r"(?:\bcat\s*>|\btee\b|(?<![0-9&])>\s*[~/\w.$\"'-])"),
        _Finding("ファイルの作成・上書き", writes=True),
    ),
    (re.compile(r"\b(?:rm|unlink|shred)\s"), _Finding("ファイルの削除", writes=True)),
    (re.compile(r"\b(?:mv|cp|install|ln)\s"), _Finding("ファイルの移動・コピー", writes=True)),
    (re.compile(r"\b(?:chmod|chown)\s"), _Finding("権限の変更", writes=True)),
    (re.compile(r"\bsed\s+(?:-\S*\s+)*-i"), _Finding("ファイルの書き換え", writes=True)),
    (
        re.compile(r"(?i)\b(?:INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM|REPLACE\s+INTO)\b"),
        _Finding("DB の書き込み", writes=True),
    ),
    (
        re.compile(r"(?i)\b(?:DROP|TRUNCATE|ALTER|CREATE)\s+(?:TABLE|DATABASE|INDEX|VIEW)\b"),
        _Finding("DB の構造変更", writes=True),
    ),
    (re.compile(r"(?i)\bSELECT\b[\s\S]*?\bFROM\b"), _Finding("DB の読み取り・集計", reads=True)),
    (
        re.compile(r"\b(?:systemctl|service)\s+(?:restart|stop|start|reload|enable|disable)\b"),
        _Finding("サービスの起動・停止", writes=True),
    ),
    (re.compile(r"\bnginx\s+-s\b"), _Finding("サービスの再読み込み", writes=True)),
    (re.compile(r"\bcrontab\b"), _Finding("cron の変更", writes=True)),
    (
        re.compile(r"\b(?:dnf|yum|apt(?:-get)?|pip|npm)\s+(?:install|remove|update|upgrade)\b"),
        _Finding("パッケージの変更", writes=True),
    ),
    (re.compile(r"\bgit\s+push\b"), _Finding("git の push", writes=True, sends=True)),
    (re.compile(r"\bgh\s+pr\s+merge\b"), _Finding("PR のマージ", writes=True, sends=True)),
    (
        re.compile(
            r"\bcurl\b[^\n]*(?:-X\s*(?:POST|PUT|PATCH|DELETE)|\s(?:-d|--data\S*|-F|--form)\s)"
        ),
        _Finding("HTTP での送信", sends=True),
    ),
    (re.compile(r"\bsudo\b"), _Finding("管理者権限 (sudo)")),
)

_PROD_HOST_RE = re.compile(r"(?i)prod")


def _bash_findings(command: str) -> tuple[list[_Finding], list[str]]:
    findings = [f for pattern, f in _BASH_RULES if pattern.search(command)]
    hosts: list[str] = []
    for regex in (_REMOTE_RE, _SCP_RE):
        for host in regex.findall(command):
            host = host.split("@")[-1]
            if host and host not in hosts:
                hosts.append(host)
    return findings, hosts


def _describe_hosts(hosts: list[str]) -> str:
    if not hosts:
        return "このサーバー (作業 AI が動いている箱)"
    named = []
    for host in hosts:
        named.append(f"本番サーバー ({host})" if _PROD_HOST_RE.search(host) else f"{host}")
    return "、".join(named)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


@dataclass
class ApprovalSummary:
    """The facts a person decides on, already masked."""

    headline: str
    purpose: str
    reason: str
    environment: str
    operations: str
    changes: str
    sends: str
    load: str
    scope: str
    refusal: str
    read_write_note: str = ""
    details: str = ""

    def render(self) -> str:
        """The card body: summary first, raw input last."""
        rows = [
            f"**目的** (作業 AI の説明・自己申告): {self.purpose}",
            f"**承認が要る理由**: {self.reason}",
            f"**対象**: {self.environment}",
            f"**実際に行う操作**: {self.operations}",
            f"**変更**: {self.changes}",
            f"**外部への送信**: {self.sends}",
            f"**負荷**: {self.load}",
        ]
        if self.read_write_note:
            rows.append(f"**⚠ 読み取りと書き込み**: {self.read_write_note}")
        rows += [
            f"**許可する範囲**: {self.scope}",
            f"**許可しないと**: {self.refusal}",
            "",
            "**実行内容の詳細** (判断には上の要約を使ってください)",
            f"```\n{self.details}\n```",
        ]
        return "\n".join(rows)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n... (以下省略)"


def _raw_input(tool_input: dict[str, Any]) -> str:
    try:
        return json.dumps(tool_input, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(tool_input)


def summarize_permission(
    tool_name: str, tool_input: dict[str, Any], reason: str
) -> ApprovalSummary:
    """Build the summary for one permission request. Pure; no I/O."""
    description = str(tool_input.get("description") or "").strip()
    purpose = mask_secrets(description) if description else "記載なし"
    why = mask_secrets(reason.strip()) if reason and reason.strip() else _UNKNOWN

    if tool_name == "Bash":
        command = str(tool_input.get("command") or "")
        details = mask_secrets(command)
        findings, hosts = _bash_findings(command)
        environment = _describe_hosts(hosts)
    elif tool_name in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        details = mask_secrets(_raw_input(tool_input))
        findings = [_Finding(f"ファイルの書き込み ({path or 'パス不明'})", writes=True)]
        environment = "このサーバー (作業 AI が動いている箱)"
    else:
        details = mask_secrets(_raw_input(tool_input))
        findings = []
        environment = _UNKNOWN

    labels = [f.label for f in findings]
    writes = [f.label for f in findings if f.writes]
    sends = [f.label for f in findings if f.sends]
    reads = [f.label for f in findings if f.reads]

    operations = "、".join(labels) if labels else f"{tool_name} の実行 (種類は{_UNKNOWN})"
    changes = (
        "あり — " + "、".join(writes)
        if writes
        else f"自動判定では検出されず ({_UNKNOWN}。下の詳細で確かめてください)"
    )
    sending = "あり — " + "、".join(sends) if sends else f"自動判定では検出されず ({_UNKNOWN})"
    load = f"{_UNKNOWN} (DB の集計を含むため)" if reads else _UNKNOWN

    read_write_note = ""
    if reads and writes:
        read_write_note = (
            "読み取り (" + "、".join(reads) + ") と書き込み (" + "、".join(writes) + ") が"
            " 1 つの操作にまとまっています。このカードで許可すると両方を許可します。"
            "分けたいときは「説明を求める」で分割を依頼してください。"
        )

    target = (
        "本番"
        if any(_PROD_HOST_RE.search(h) for h in (hosts if tool_name == "Bash" else []))
        else ""
    )
    head_op = writes[0] if writes else (labels[0] if labels else f"{tool_name} の実行")
    headline = f"{target}{'で' if target else ''}{head_op}を行ってよいですか？"

    return ApprovalSummary(
        headline=headline[:200],
        purpose=_clip(purpose, 300),
        reason=_clip(why, 300),
        environment=environment,
        operations=operations,
        changes=changes,
        sends=sending,
        load=load,
        scope=(
            "下の「実行内容の詳細」の操作を、この 1 回だけ実行します。"
            "内容が変われば新しいカードになります。"
        ),
        refusal="実行しません。作業 AI には拒否が返ります。",
        read_write_note=read_write_note,
        details=_clip(details, MAX_DETAIL_CHARS),
    )
