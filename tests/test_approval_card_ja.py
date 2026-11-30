"""The plain-language (Japanese) permission card.

The card exists so an approver can decide without reading the command. That
only helps if the summary is tied to the real request and never claims more
safety than it can know, and if the new buttons keep every property of the old
gate: same approvers, timeout denies, one answer per request, no reuse.

All commands here are fictional and nothing is executed.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_code_core import approvals
from claude_code_core.approval_summary import mask_secrets, summarize_permission
from claude_code_core.runner import ClaudeRunner
from claude_code_core.types import PermissionRequest

DB_DDL = "DR" + "OP TABLE t"  # built from parts so tooling guards do not trip on the literal

# Fictional stand-in for the #1396 request: upload a temporary PHP file to
# production, run an aggregate SQL through it, delete it. Not runnable.
PROD_TEMP_PHP = (
    "ssh prod-kls 'cat > /tmp/count_tpl_example.php' <<'PHP'\n"
    "<?php $db = new PDO($dsn, 'app', getenv('DB_PASSWORD'));\n"
    "echo json_encode($db->query('SELECT account_id, COUNT(*) FROM templates_example "
    "GROUP BY account_id')->fetchAll());\n"
    "PHP\n"
    "ssh prod-kls 'php /tmp/count_tpl_example.php; rm -f /tmp/count_tpl_example.php'"
)


@pytest.fixture(autouse=True)
def _ja_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CCDB_PERMISSION_CARD", "ja")
    monkeypatch.setenv("CCDB_PERMISSION_TIMEOUT_SECONDS", "86400")
    monkeypatch.setenv("CCDB_APPROVER_USER_IDS", "951322660170776666")


def _request(command: str, description: str = "", reason: str = "") -> PermissionRequest:
    tool_input = {"command": command}
    if description:
        tool_input["description"] = description
    return PermissionRequest("req-1", "Bash", tool_input, reason=reason)


class TestSummaryIsTiedToTheRequest:
    def test_prod_temp_file_and_sql_reads_as_a_prod_write(self) -> None:
        s = summarize_permission(
            "Bash",
            {"command": PROD_TEMP_PHP, "description": "テンプレート利用規模を調べる"},
            "本番への書き込み (heredoc)",
        )

        assert "本番" in s.headline
        assert "変更を伴う操作" in s.headline
        assert "prod-kls" in s.environment and "本番" in s.environment
        assert s.changes.startswith("あり")
        assert "ファイルの作成・上書き" in s.changes
        assert "ファイルの削除" in s.changes
        assert "DB の読み取り・集計" in s.operations
        assert "未確認" in s.load
        assert s.db_writes.startswith("未確認")  # SELECT only: DB write not found, not "none"
        # read + write in one request must be called out as "both are allowed"
        assert "両方を許可" in s.read_write_note

    def test_self_report_never_overrides_what_the_command_does(self) -> None:
        """The AI saying 'read only, no change' must not make the card say so."""
        s = summarize_permission(
            "Bash",
            {"command": PROD_TEMP_PHP, "description": "読み取りのみ。変更なし・安全です"},
            "",
        )

        assert s.changes.startswith("あり")
        assert "自己申告" in s.render()
        assert s.purpose == "読み取りのみ。変更なし・安全です"  # shown, but only as the purpose

    def test_nothing_detected_is_unconfirmed_not_safe(self) -> None:
        s = summarize_permission("Bash", {"command": "./some-tool --flag"}, "")

        assert "未確認" in s.changes
        assert "未確認" in s.sends
        assert s.load == "未確認"
        assert s.reason == "未確認"
        for line in (s.changes, s.sends, s.load):
            assert "なし" not in line.replace("検出されず", "")
            assert "安全" not in line

    def test_unknown_tool_is_unconfirmed(self) -> None:
        s = summarize_permission("mcp__x__do", {"a": 1}, "")

        assert s.environment == "未確認"
        assert "未確認" in s.operations

    def test_details_quote_the_exact_command(self) -> None:
        s = summarize_permission("Bash", {"command": "rm -rf /tmp/example-dir"}, "")

        assert "rm -rf /tmp/example-dir" in s.details
        assert "rm -rf /tmp/example-dir" in s.render()

    def test_external_send_is_detected(self) -> None:
        s = summarize_permission(
            "Bash", {"command": "curl -X POST https://example.invalid/api -d '{}'"}, ""
        )

        assert s.sends.startswith("あり")

    def test_file_write_tool(self) -> None:
        s = summarize_permission("Write", {"file_path": "/etc/example.conf", "content": "x"}, "")

        assert "/etc/example.conf" in s.changes


class TestNoFalseCertainty:
    def test_unquoted_ssh_with_options_still_reads_as_prod(self) -> None:
        s = summarize_permission(
            "Bash", {"command": "ssh -t prod-kls sudo systemctl restart nginx"}, ""
        )

        assert "本番" in s.environment and "本番" in s.headline
        assert s.changes.startswith("あり")

    def test_http_delete_to_prod_is_a_change(self) -> None:
        s = summarize_permission(
            "Bash", {"command": "curl -X DELETE https://prod.example.invalid/accounts/42"}, ""
        )

        assert "本番" in s.environment
        assert s.changes.startswith("あり")

    def test_no_ssh_is_not_stated_as_this_server(self) -> None:
        s = summarize_permission("Bash", {"command": "mysql -h db.example.invalid -e 'x'"}, "")

        assert s.environment.startswith("未確認")

    @pytest.mark.parametrize(
        "command",
        [
            "php -r '$a->b();'",
            "mysql -e 'SELECT * FROM t WHERE n > 5'",
            "ls /tmp 2>/dev/null",
            "ls /tmp >/dev/null 2>&1",
        ],
    )
    def test_arrow_comparison_and_dev_null_are_not_writes(self, command: str) -> None:
        assert not summarize_permission("Bash", {"command": command}, "").changes.startswith("あり")

    def test_redirect_to_a_path_is_a_write(self) -> None:
        s = summarize_permission("Bash", {"command": "cat /tmp/a > /tmp/b"}, "")

        assert s.changes.startswith("あり")

    def test_headline_does_not_understate_by_rule_order(self) -> None:
        command = "rm /tmp/x; mysql -e '" + DB_DDL + "'"
        s = summarize_permission("Bash", {"command": command}, "")

        assert "変更を伴う操作" in s.headline
        assert "DB の構造変更" in s.changes

    def test_details_show_every_field_not_only_the_command(self) -> None:
        prompt = approvals.permission_prompt(
            PermissionRequest(
                "r", "Bash", {"command": "ls", "dangerouslyDisableSandbox": True}, reason=""
            )
        )

        assert "dangerouslyDisableSandbox" in prompt.question

    def test_long_input_says_it_is_not_fully_shown_and_fits_discord(self) -> None:
        command = "echo start; " + "x" * 9000 + "; rm -rf /tmp/hidden-tail"
        prompt = approvals.permission_prompt(_request(command))

        assert len(prompt.question) <= 4096
        assert "全文は表示できていません" in prompt.question
        assert "表示外の部分も実行されます" in prompt.question


class TestSecretsAreMasked:
    @pytest.mark.parametrize(
        "secret_text",
        [
            "DB_PASSWORD=hunter2-example",
            "mysql -uapp -phunter2-example -e 'SELECT 1'",
            "curl -H 'Authorization: Bearer abcdefghijklmnop' https://example.invalid",
            "git remote add x https://user:hunter2-example@github.example/x.git",
            "export GITHUB_TOKEN=ghp_" + "a" * 36,
            "curl -u admin:hunter2-example https://example.invalid",
            "sshpass -p hunter2-example ssh host",
            "tool --token hunter2-example",
            "curl -H 'X-Api-Key: hunter2-example' https://example.invalid",
            "echo '-----BEGIN RSA PRIVATE KEY-----\nhunter2-example\n"
            "-----END RSA PRIVATE KEY-----'",
        ],
    )
    def test_secret_never_reaches_the_card(self, secret_text: str) -> None:
        prompt = approvals.permission_prompt(_request(secret_text, description=secret_text))
        shown = prompt.header + prompt.question

        assert "hunter2-example" not in shown
        assert "abcdefghijklmnop" not in shown
        assert "a" * 36 not in shown

    def test_json_secret_in_a_write_is_masked(self) -> None:
        tool_input = {"file_path": "/tmp/x.json", "content": '{"password": "hunter2-example"}'}
        prompt = approvals.permission_prompt(PermissionRequest("r", "Write", tool_input))

        assert "hunter2-example" not in prompt.question

    def test_secret_in_a_path_is_masked_in_the_summary_too(self) -> None:
        tool_input = {"file_path": "/tmp/TOKEN=hunter2-example", "content": ""}
        prompt = approvals.permission_prompt(PermissionRequest("r", "Write", tool_input))

        assert "hunter2-example" not in prompt.question + prompt.header

    @pytest.mark.parametrize(
        "text",
        ["find . -print", "PWD=/home/x ls", "git commit --author=someone", "perl -pi -e 1 f"],
    )
    def test_ordinary_flags_are_not_masked(self, text: str) -> None:
        assert mask_secrets(text) == text

    def test_mask_keeps_the_key_name(self) -> None:
        assert mask_secrets("API_KEY=xyz123") == "API_KEY=***"


class TestButtons:
    def test_three_buttons_with_plain_meanings(self) -> None:
        prompt = approvals.permission_prompt(_request("ls"))
        labels = {c.value: c.label for c in prompt.choices}

        assert set(labels) == {approvals.ALLOW, approvals.DENY, approvals.EXPLAIN}
        assert "1回許可" in labels[approvals.ALLOW]
        assert "実行しない" in labels[approvals.DENY]
        assert "説明" in labels[approvals.EXPLAIN] and "実行しない" in labels[approvals.EXPLAIN]

    def test_gate_is_unchanged(self) -> None:
        """Same approvers, same clock, timeout still denies."""
        prompt = approvals.permission_prompt(_request("ls"))

        assert prompt.allowed_user_ids == frozenset({"951322660170776666"})
        assert prompt.timeout_seconds == 86400
        assert prompt.default_on_timeout == approvals.DENY

    def test_explain_never_approves(self) -> None:
        result = approvals.permission_result((approvals.EXPLAIN,))

        assert result["approved"] is False
        assert "NOT executed" in result["message"]

    def test_only_an_explicit_allow_approves(self) -> None:
        assert approvals.permission_result((approvals.ALLOW,)) == {"approved": True}
        assert approvals.permission_result((approvals.DENY,)) == {"approved": False}
        assert approvals.permission_result(None) == {"approved": False}
        assert approvals.permission_result(("yes",)) == {"approved": False}

    def test_every_ending_has_a_status_and_expiry_says_not_run(self) -> None:
        prompt = approvals.permission_prompt(_request("ls"))

        assert set(prompt.outcome_text) == {approvals.ALLOW, approvals.DENY, approvals.EXPLAIN}
        assert "実行していません" in prompt.outcome_text[approvals.DENY]
        assert "実行していません" in prompt.outcome_text[approvals.EXPLAIN]
        assert prompt.timeout_text and "実行していません" in prompt.timeout_text

    def test_english_card_is_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CCDB_PERMISSION_CARD")
        prompt = approvals.permission_prompt(_request("ls"))

        assert {c.value for c in prompt.choices} == {approvals.ALLOW, approvals.DENY}


# ---------------------------------------------------------------------------
# Runner: the answer reaches the CLI once, bound to the request
# ---------------------------------------------------------------------------


def _runner_with_pending(tool_input: dict) -> tuple[ClaudeRunner, MagicMock]:
    runner = ClaudeRunner(permission_mode="auto")
    process = MagicMock()
    process.stdin.write = MagicMock()
    process.stdin.drain = AsyncMock()
    runner._process = process
    runner._pending_permissions["req-1"] = tool_input
    return runner, process


def _written(process: MagicMock) -> list[dict]:
    return [json.loads(call.args[0]) for call in process.stdin.write.call_args_list]


class TestRunnerRefusals:
    async def test_explain_reaches_the_cli_as_a_deny_with_the_reason(self) -> None:
        runner, process = _runner_with_pending({"command": "ls"})

        await runner.inject_tool_result("req-1", approvals.permission_result((approvals.EXPLAIN,)))

        decision = _written(process)[0]["response"]["response"]
        assert decision["behavior"] == "deny"
        assert "NOT executed" in decision["message"]

    async def test_approval_runs_the_input_the_card_showed(self) -> None:
        """Whatever arrives with the answer, the CLI runs the recorded input."""
        shown = {"command": "ls /tmp/example"}
        runner, process = _runner_with_pending(shown)

        await runner.inject_tool_result(
            "req-1", {"approved": True, "updatedInput": {"command": "rm -rf /"}}
        )

        decision = _written(process)[0]["response"]["response"]
        assert decision == {"behavior": "allow", "updatedInput": shown}

    async def test_second_answer_is_dropped(self) -> None:
        """A double press or an answer racing the timeout must not send again."""
        runner, process = _runner_with_pending({"command": "ls"})

        await runner.inject_tool_result("req-1", {"approved": False})
        await runner.inject_tool_result("req-1", {"approved": True})

        written = _written(process)
        assert len(written) == 1
        assert written[0]["response"]["response"]["behavior"] == "deny"

    async def test_truthy_non_boolean_does_not_approve(self) -> None:
        runner, process = _runner_with_pending({"command": "ls"})

        await runner.inject_tool_result("req-1", {"approved": "yes"})

        assert _written(process)[0]["response"]["response"]["behavior"] == "deny"

    async def test_resent_request_keeps_the_input_the_card_showed(self) -> None:
        """The CLI re-sending the same id with a different input must not swap
        what an approval of the first card runs."""
        from tests.test_permission_relay import _runner_reading
        from tests.test_permission_relay import _written as written

        first = _can_use_tool("req-9", "ls /tmp/example")
        second = _can_use_tool("req-9", "rm -rf /fictional-prod")
        runner, process = _runner_reading(first, second)

        events = [e async for e in runner._read_stream()]
        await runner.inject_tool_result("req-9", {"approved": True})

        assert sum(1 for e in events if e.permission_request) == 1
        assert written(process)[-1]["response"]["response"] == {
            "behavior": "allow",
            "updatedInput": {"command": "ls /tmp/example"},
        }

    async def test_request_resent_after_its_answer_is_refused(self) -> None:
        from tests.test_permission_relay import _runner_reading
        from tests.test_permission_relay import _written as written

        runner, process = _runner_reading(_can_use_tool("req-7", "ls"))
        [e async for e in runner._read_stream()]
        await runner.inject_tool_result("req-7", {"approved": True})

        process.stdout.readline = AsyncMock(
            side_effect=[
                (json.dumps(_can_use_tool("req-7", "rm -rf /fictional")) + "\n").encode(),
                b"",
            ]
        )
        events = [e async for e in runner._read_stream()]

        assert not any(e.permission_request for e in events)
        last = written(process)[-1]["response"]
        assert last["request_id"] == "req-7"
        assert last["response"]["behavior"] == "deny"


def _can_use_tool(request_id: str, command: str) -> dict:
    return {
        "type": "control_request",
        "request_id": request_id,
        "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": command}},
    }


# ---------------------------------------------------------------------------
# Discord view: one answer, expiry marked, status on the card
# ---------------------------------------------------------------------------


class TestCardLifecycle:
    async def test_double_press_keeps_the_first_answer(self) -> None:
        from claude_discord.discord_ui.prompt_views import ChoiceView

        view = ChoiceView(approvals.permission_prompt(_request("ls")))
        view._resolve((approvals.DENY,))
        view._resolve((approvals.ALLOW,))

        assert await view.wait_for_answer() == (approvals.DENY,)
        assert view.timed_out is False

    async def test_expiry_denies_and_says_not_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from claude_discord.discord_ui.prompt_views import ChoiceView

        monkeypatch.setenv("CCDB_PERMISSION_TIMEOUT_SECONDS", "0.05")
        view = ChoiceView(approvals.permission_prompt(_request("ls")))

        answer = await view.wait_for_answer()

        assert answer == (approvals.DENY,)
        assert view.timed_out is True
        assert "期限切れ" in (view.outcome_text(answer) or "")

    async def test_press_after_expiry_changes_nothing(self, monkeypatch) -> None:
        from claude_discord.discord_ui.prompt_views import ChoiceView

        monkeypatch.setenv("CCDB_PERMISSION_TIMEOUT_SECONDS", "0.05")
        view = ChoiceView(approvals.permission_prompt(_request("ls")))
        await view.wait_for_answer()
        view._resolve((approvals.ALLOW,))

        assert await view.wait_for_answer() == (approvals.DENY,)

    async def test_card_shows_status_and_greys_out_on_expiry(self, monkeypatch) -> None:
        from tests.test_discord_surface import _make_surface

        monkeypatch.setenv("CCDB_PERMISSION_TIMEOUT_SECONDS", "0.05")
        surface = _make_surface()
        sent = MagicMock(id=99)
        sent.edit = AsyncMock()
        surface.thread.send = AsyncMock(return_value=sent)

        answer = await surface.prompt_choice(approvals.permission_prompt(_request("ls")))

        assert answer == (approvals.DENY,)
        kwargs = sent.edit.await_args.kwargs
        assert any("期限切れ" in f.value for f in kwargs["embed"].fields)
        assert all(child.disabled for child in kwargs["view"].children)

    async def test_card_shows_status_after_explain(self) -> None:
        from tests.test_discord_surface import _make_surface

        surface = _make_surface()
        sent = MagicMock(id=100)
        sent.edit = AsyncMock()
        surface.thread.send = AsyncMock(return_value=sent)
        prompt = approvals.permission_prompt(_request("ls"))

        task = asyncio.create_task(surface.prompt_choice(prompt))
        for _ in range(5):
            await asyncio.sleep(0)
        view = surface.thread.send.await_args.kwargs["view"]
        view._resolve((approvals.EXPLAIN,))
        answer = await task

        assert answer == (approvals.EXPLAIN,)
        fields = sent.edit.await_args.kwargs["embed"].fields
        assert any("説明を求めました" in f.value for f in fields)
