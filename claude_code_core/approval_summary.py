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

#: Discord's embed description limit. The details block gets what the
#: summary leaves of it; anything cut is said on the card.
CARD_LIMIT = 4096

_UNKNOWN = "未確認"

# ---------------------------------------------------------------------------
# Secret masking
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM blocks
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        "-----PRIVATE KEY ***-----",
    ),
    # Authorization headers first: the generic key rule would otherwise mask
    # only the scheme word ("Bearer") and leave the token itself.
    (re.compile(r"(?i)(authorization:\s*(?:bearer|token|basic)\s+)\S+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    # key=value, key: value, "key": "value" where the key names a secret.
    # The key may be quoted (JSON) and may use hyphens (X-Api-Key).
    (
        re.compile(
            r"(?i)\b([A-Z0-9_-]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|"
            r"ACCESS[_-]?KEY|CREDENTIAL)[A-Z0-9_-]*)(\\?[\"']?\s*[=:]\s*)(\\\"(?:[^\"\\]|\\[^\"])*\\\"|\"[^\"]*\"|'[^']*'|[^\s,}]+)"
        ),
        r"\1\2***",
    ),
    # --password x / --token x / --secret x (space separated)
    (re.compile(r"(?i)(--(?:password|passwd|token|secret|api-key)\s+)\S+"), r"\1***"),
    # mysql -pSECRET, sshpass -p SECRET
    (re.compile(r"(\b(?:mysql\w*|mariadb\w*)\b[^\n|;]*?\s-p)(?!\s)\S+"), r"\1***"),
    (re.compile(r"(\bsshpass\s+-p\s*)\S+"), r"\1***"),
    # curl -u user:pass
    (re.compile(r"(\s(?:-u|--user)\s+[^:\s]+:)\S+"), r"\1***"),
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
    """Replace credentials of the common shapes with ``***``.

    Pattern based, so not complete: an unusual shape passes through. The card
    therefore does not claim that secrets are hidden.
    """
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


_REMOTE_RE = re.compile(r"\b(?:ssh|scp|rsync|sftp)\b")
_PROD_WORD_RE = re.compile(r"(?i)[\w.@-]*prod[\w.-]*")

_BASH_RULES: tuple[tuple[re.Pattern[str], _Finding], ...] = (
    (re.compile(r"\b(?:scp|rsync|sftp)\b"), _Finding("ファイルの転送", writes=True, sends=True)),
    (
        re.compile(
            r"(?:\bcat\s*>|\btee\b|(?<![-=0-9&>])>>?\s*(?!/dev/(?:null|stderr|stdout))"
            r"(?:/|~|\./|\$\{?\w|\"|'))"
        ),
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
        re.compile(r"\bcurl\b[^\n]*-X\s*(?:PUT|PATCH|DELETE)\b"),
        _Finding("HTTP での変更 (PUT/PATCH/DELETE)", writes=True, sends=True),
    ),
    (
        re.compile(r"\bcurl\b[^\n]*(?:-X\s*POST\b|\s(?:-d|--data\S*|-F|--form)\s)"),
        _Finding("HTTP での送信", sends=True),
    ),
    (re.compile(r"\bsudo\b"), _Finding("管理者権限 (sudo)")),
)


def _bash_findings(command: str) -> tuple[list[_Finding], str, bool]:
    """Findings, the target description, and whether production may be involved.

    The target is never stated as "this server": a command without ssh can
    still reach elsewhere (mysql -h, curl, kubectl), so that case is 未確認.
    Production is flagged whenever any word contains "prod" — over-reporting
    is the safe side for a card that asks permission.
    """
    findings = [f for pattern, f in _BASH_RULES if pattern.search(command)]
    prod_words = sorted(set(_PROD_WORD_RE.findall(command)))[:3]
    if prod_words:
        environment = "本番を含むとみられる (コマンド内: " + "、".join(prod_words) + ")"
    elif _REMOTE_RE.search(command):
        environment = f"別のサーバー (宛先は{_UNKNOWN})"
    else:
        environment = f"{_UNKNOWN} (ssh などは見つからず。このサーバーで動くとみられる)"
    return findings, environment, bool(prod_words)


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
    db_writes: str
    sends: str
    load: str
    scope: str
    refusal: str
    read_write_note: str = ""
    details: str = ""

    def render(self, details_limit: int = 2500) -> str:
        """The card body: summary first, the exact input last."""
        details = self.details
        truncated = len(details) > details_limit
        if truncated:
            details = details[:details_limit] + "\n... (ここから先は表示できていません)"
        scope = (
            f"⚠ 入力が長く、全文は表示できていません (全 {len(self.details)} 字中"
            f" {details_limit} 字まで)。許可すると表示外の部分も実行されます。"
            "全文を確かめたいときは「説明を求める」で分割を頼んでください。"
            if truncated
            else self.scope
        )
        rows = [
            f"**目的** (作業 AI の説明・自己申告): {self.purpose}",
            f"**承認が要る理由**: {self.reason}",
            f"**対象**: {self.environment}",
            f"**実際に行う操作** (自動判定): {self.operations}",
            f"**変更**: {self.changes}",
            f"**DB の書き込み**: {self.db_writes}",
            f"**他のサーバー・外部への送信**: {self.sends}",
            f"**負荷**: {self.load}",
        ]
        if self.read_write_note:
            rows.append(f"**⚠ 読み取りと書き込み**: {self.read_write_note}")
        rows += [
            f"**許可する範囲**: {scope}",
            f"**許可しないと**: {self.refusal}",
            "",
            "**実行内容の詳細** (許可するとこの内容が実行されます)",
            f"```\n{details}\n```",
        ]
        return "\n".join(rows)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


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
    purpose = description or "記載なし"
    why = reason.strip() if reason and reason.strip() else _UNKNOWN

    # The details always quote the whole input, so fields such as
    # dangerouslyDisableSandbox or run_in_background are visible too.
    details = mask_secrets(_raw_input(tool_input))
    prod = False
    if tool_name == "Bash":
        command = str(tool_input.get("command") or "")
        findings, environment, prod = _bash_findings(command)
    elif tool_name in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        findings = [_Finding(f"ファイルの書き込み ({path or 'パス不明'})", writes=True)]
        environment = "このサーバー上のファイル"
    else:
        findings = []
        environment = _UNKNOWN

    labels = [f.label for f in findings]
    writes = [f.label for f in findings if f.writes]
    sends = [f.label for f in findings if f.sends]
    reads = [f.label for f in findings if f.reads]

    not_found = f"{_UNKNOWN} (自動判定で見つからなかっただけで、無いとは限りません)"
    operations = "、".join(labels) if labels else f"{tool_name} の実行 (中身は{_UNKNOWN})"
    changes = "あり — " + "、".join(writes) if writes else not_found
    sending = "あり — " + "、".join(sends) if sends else not_found
    db = [w for w in writes if w.startswith("DB ")]
    db_writes = "あり — " + "、".join(db) if db else not_found
    load = f"{_UNKNOWN} (DB の集計を含む)" if reads else _UNKNOWN

    read_write_note = ""
    if reads and writes:
        read_write_note = (
            "読み取り (" + "、".join(reads) + ") と書き込み (" + "、".join(writes) + ") が"
            " 1 つの操作にまとまっています。このカードで許可すると両方を許可します。"
            "分けたいときは「説明を求める」で分割を頼んでください。"
        )

    # The headline names the class of the request, not one operation picked
    # by rule order — picking would understate "rm tmp; DROP TABLE".
    if writes:
        core = "変更を伴う操作"
    elif sends:
        core = "他のサーバー・外部への送信を伴う操作"
    else:
        core = f"操作 (中身は{_UNKNOWN})"
    headline = f"{'本番を含むとみられる' if prod else ''}{core}を行ってよいですか？"

    return ApprovalSummary(
        headline=headline,
        purpose=_clip(purpose, 300),
        reason=_clip(why, 300),
        environment=environment,
        operations=operations,
        changes=changes,
        db_writes=db_writes,
        sends=sending,
        load=load,
        scope=(
            "下の「実行内容の詳細」の操作を、この 1 回だけ実行します。"
            "内容が変われば新しいカードになります。"
        ),
        refusal=(
            "実行しません。作業 AI には拒否が返ります。代わりの手は「説明を求める」で聞けます。"
        ),
        read_write_note=read_write_note,
        details=details,
    )


def render_card(summary: ApprovalSummary) -> tuple[str, str]:
    """Header and body for a card, fitted to :data:`CARD_LIMIT` and masked.

    Masking runs over the finished text, so a secret in a path or in the AI's
    description is caught in the summary lines as well as in the details.
    """
    header = mask_secrets(f"\U0001f510 承認のお願い: {summary.headline}")[:256]
    without_details = len(summary.render(details_limit=0))
    limit = max(200, CARD_LIMIT - without_details - 200)
    body = mask_secrets(summary.render(details_limit=limit))
    return header, body[:CARD_LIMIT]
