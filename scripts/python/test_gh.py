import os
import shlex
import subprocess
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

import gh


@pytest.mark.parametrize(("account_flag", "command"), [("--account", "ssh"), ("-a", "run-script")])
def test_account_is_scoped_to_one_invocation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, account_flag: str, command: str) -> None:
    monkeypatch.setenv("GH_TOKEN", "inherited")
    monkeypatch.setenv("GITHUB_TOKEN", "other")
    monkeypatch.setenv("GH_HOST", "example.org")
    listing = subprocess.CompletedProcess(["gh"], 0, stdout='[{"name":"target"}]')
    run = Mock(side_effect=[subprocess.CompletedProcess(["gh"], 0, stdout="selected\n"), listing, subprocess.CompletedProcess(["gh"], 0), listing])
    monkeypatch.setattr(subprocess, "run", run)
    args = [account_flag, "octocat", command, "-c", "target"]
    if command == "run-script":
        script = tmp_path / "hello.sh"
        script.write_text("echo hello", encoding="utf-8")
        args.append(str(script))
    runner = CliRunner()
    result = runner.invoke(gh.app, args)
    assert result.exit_code == 0, result.output
    lookup, capture, stream = run.call_args_list
    assert lookup.args[0] == ["gh", "auth", "token", "--hostname", "github.com", "--user=octocat"]
    assert "GH_TOKEN" not in lookup.kwargs["env"]
    assert "GITHUB_TOKEN" not in lookup.kwargs["env"]
    assert capture.args[0][:3] == ["gh", "codespace", "list"]
    assert stream.args[0][:3] == ["gh", "codespace", "ssh"]
    for call in (capture, stream):
        assert call.kwargs["env"]["GH_TOKEN"] == "selected"
        assert call.kwargs["env"]["GH_HOST"] == "github.com"
        assert "GITHUB_TOKEN" not in call.kwargs["env"]
        assert "selected" not in call.args[0]
    assert "selected" not in result.output
    assert os.environ["GH_TOKEN"] == "inherited"
    assert os.environ["GITHUB_TOKEN"] == "other"
    assert os.environ["GH_HOST"] == "example.org"
    default = runner.invoke(gh.app, ["l", "--format", "names"])
    assert default.exit_code == 0, default.output
    assert default.stdout.strip() == "target"
    assert run.call_args.kwargs["env"] is None


@pytest.mark.parametrize(("returncode", "stdout"), [(1, "private-output"), (0, "  \n")])
def test_failed_account_lookup_stops_before_command(monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str) -> None:
    run = Mock(return_value=subprocess.CompletedProcess(["gh"], returncode, stdout=stdout, stderr="private-error"))
    monkeypatch.setattr(subprocess, "run", run)
    result = CliRunner().invoke(gh.app, ["--account", "missing", "stop", "--all"])
    assert result.exit_code == 1
    assert "No usable github.com login" in result.output
    assert "private" not in result.output
    run.assert_called_once()


def test_blank_account_never_uses_active_login(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    result = CliRunner().invoke(gh.app, ["--account", " ", "list"])
    assert result.exit_code == 2
    run.assert_not_called()


def test_accounts_lists_saved_logins_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "inherited")
    rows = """[
        {"login":"octocat","active":true,"state":"success","scopes":"codespace, user","token":"private-output"},
        {"login":"other","active":false,"state":"error","scopes":"user:email"}
    ]"""
    run = Mock(return_value=subprocess.CompletedProcess(["gh"], 0, stdout=rows))
    monkeypatch.setattr(subprocess, "run", run)
    result = CliRunner().invoke(gh.app, ["accounts"], terminal_width=120)
    assert result.exit_code == 0, result.output
    run.assert_called_once()
    assert run.call_args.args[0][:3] == ["gh", "auth", "status"]
    assert "GH_TOKEN" not in run.call_args.kwargs["env"]
    assert "private-output" not in result.output
    active = next(line for line in result.stdout.splitlines() if "octocat" in line)
    inactive = next(line for line in result.stdout.splitlines() if "other" in line)
    assert "success" in active and active.count("yes") == 3
    assert "error" in inactive and "yes" not in inactive and inactive.count("no") == 2


@pytest.mark.parametrize("arguments", [[], ["--no-expand"], ["-e"]])
def test_upload_remote_path_expansion_can_be_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: list[str]
) -> None:
    source = tmp_path / "upload.txt"
    source.write_text("upload", encoding="utf-8")
    run_gh_stream = Mock()
    monkeypatch.setattr(gh, "resolve_codespace_name", Mock(return_value="target"))
    monkeypatch.setattr(gh, "create_remote_upload_directory", Mock())
    monkeypatch.setattr(gh, "run_gh_stream", run_gh_stream)

    result = CliRunner().invoke(gh.app, ["upload", str(source), "--remote", "/target/upload.txt", *arguments])

    assert result.exit_code == 0, result.output
    assert ("--expand" in run_gh_stream.call_args.kwargs["args"]) is (len(arguments) == 0)


def test_resolve_codespace_name_skips_picker_for_single_target(monkeypatch: pytest.MonkeyPatch) -> None:
    filters = gh.CodespaceFilters(repo=None, repo_owner=None, limit=30)
    target = gh.CodespaceSummary(
        name="sole-target",
        display_name="Sole target",
        repository="owner/repository",
        state="Available",
        machine="standardLinux32gb",
        last_used_at="2026-07-31T00:00:00Z",
        created_at="2026-07-30T00:00:00Z",
        owner="owner",
        raw={},
    )
    load_codespaces = Mock(return_value=[target])
    choose_labels = Mock(side_effect=AssertionError("Interactive picker must not run for one target."))
    monkeypatch.setattr(gh, "load_codespaces", load_codespaces)
    monkeypatch.setattr(gh, "choose_labels", choose_labels)

    resolved_name = gh.resolve_codespace_name(codespace=None, filters=filters, msg="Select target")

    assert resolved_name == target.name
    load_codespaces.assert_called_once_with(filters=filters)
    choose_labels.assert_not_called()


def test_exec_uses_interactive_login_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    target = gh.CodespaceSummary(
        name="sole-target",
        display_name="Sole target",
        repository="owner/repository",
        state="Available",
        machine="standardLinux32gb",
        last_used_at="2026-07-31T00:00:00Z",
        created_at="2026-07-30T00:00:00Z",
        owner="owner",
        raw={},
    )
    run_gh_stream = Mock()
    monkeypatch.setattr(gh, "load_codespaces", Mock(return_value=[target]))
    monkeypatch.setattr(gh, "run_gh_stream", run_gh_stream)
    monkeypatch.setattr(gh.sys, "stdin", Mock(isatty=Mock(return_value=True)))

    gh.exec_cmd(command="$HOME/remote-script.sh", codespace=None, repo=None, repo_owner=None, limit=30)

    run_gh_stream.assert_called_once_with(
        args=[
            "codespace",
            "ssh",
            "--codespace",
            target.name,
            "--",
            "-t",
            shlex.join(
                [
                    "env",
                    f"{gh.REMOTE_EXEC_COMMAND_ENV}=$HOME/remote-script.sh",
                    "bash",
                    "-lic",
                    gh.REMOTE_EXEC_WRAPPER,
                ]
            ),
        ]
    )


def test_remote_exec_wrapper_sources_standalone_shell_script(tmp_path: Path) -> None:
    script = tmp_path.joinpath("remote-script.sh")
    script.write_text("printf sourced", encoding="utf-8")

    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", gh.REMOTE_EXEC_WRAPPER],
        check=True,
        capture_output=True,
        env={gh.REMOTE_EXEC_COMMAND_ENV: str(script)},
        text=True,
    )

    assert result.stdout == "sourced"


@pytest.mark.parametrize(("output_format", "interactive"), [("json", True), ("table", False), ("table", True)])
def test_quota_all_accounts_aggregates_saved_logins(monkeypatch: pytest.MonkeyPatch, output_format: str, interactive: bool) -> None:
    monkeypatch.setenv("COLUMNS", "120")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("TTY_COMPATIBLE", "1" if interactive else "0")
    monkeypatch.setenv("TTY_INTERACTIVE", "1" if interactive else "0")
    monkeypatch.setattr(
        gh,
        "saved_account_records",
        Mock(
            return_value=[
                {"login": "alpha", "active": True, "state": "success", "scopes": "codespace, user"},
                {"login": "broken", "active": False, "state": "error", "scopes": ""},
                {"login": "beta", "active": False, "state": "success", "scopes": "codespace, user"},
            ]
        ),
    )
    monkeypatch.setattr(gh, "account_token_env", Mock(side_effect=lambda account: {"GH_TOKEN": f"tok-{account}"}))
    both_fetching = Barrier(2, timeout=5)
    accounts = {
        "tok-alpha": gh.BillingAccount(login="alpha", plan="free"),
        "tok-beta": gh.BillingAccount(login="beta", plan="pro"),
    }

    def load_billing_account() -> gh.BillingAccount:
        both_fetching.wait()
        env = gh.GH_ENV.get()
        assert env is not None
        return accounts[env["GH_TOKEN"]]

    def load_codespaces_usage(login: str, year: int, month: int) -> gh.CodespacesUsage:
        assert gh.GH_ENV.get() == {"GH_TOKEN": f"tok-{login}"}
        assert (year, month) == (2026, 12)
        if login == "alpha":
            return gh.CodespacesUsage(compute=[gh.ComputeUsage(cores=4, hours=2.5)], storage_gb_months=0.5, net_amount=0.0)
        return gh.CodespacesUsage(compute=[], storage_gb_months=0.0, net_amount=0.0)

    monkeypatch.setattr(gh, "load_billing_account", load_billing_account)
    monkeypatch.setattr(gh, "load_codespaces_usage", load_codespaces_usage)
    monkeypatch.setattr(gh, "load_codespaces", Mock(return_value=[]))

    result = CliRunner().invoke(gh.app, ["quota", "--all", "--year", "2026", "--month", "12", "--format", output_format])
    assert result.exit_code == 0, result.output
    assert "tok-" not in result.output
    assert result.stdout.index("alpha") < result.stdout.index("beta")
    assert "Fetching quotas" not in result.stdout and "Fetched" not in result.stdout
    if interactive and output_format == "table":
        assert "Reading GitHub accounts" in result.stderr
        assert "Fetching quotas · 0/2" in result.stderr
        assert "Fetched 1/2" in result.stderr and "Fetched 2/2" in result.stderr
        assert "· alpha" in result.stderr and "· beta" in result.stderr
        assert "broken" not in result.stderr
    else:
        assert result.stderr == ""
    if output_format == "table":
        assert "% left" in result.stdout
        for login, percent in (("alpha", "91.7%"), ("beta", "100.0%"), ("TOTAL", "96.7%")):
            assert percent in next(line for line in result.stdout.splitlines() if login in line)
        return
    assert '"login": "alpha"' in result.output
    assert '"compute_remaining_core_hours": 110.0' in result.output
    assert '"login": "beta"' in result.output
    assert '"compute_remaining_core_hours": 180.0' in result.output


def test_list_all_accounts_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gh,
        "saved_account_records",
        Mock(return_value=[{"login": "alpha", "active": True, "state": "success", "scopes": "codespace"}]),
    )
    monkeypatch.setattr(gh, "account_token_env", Mock(return_value={"GH_TOKEN": "tok-alpha"}))
    summary = gh.CodespaceSummary(
        name="cs-1",
        display_name="Run 1",
        repository="github/codespaces-blank",
        state="Available",
        machine="standardLinux32gb",
        last_used_at="2026-12-12T00:00:00Z",
        created_at="2026-12-12T00:00:00Z",
        owner="alpha",
        raw={"name": "cs-1"},
    )
    monkeypatch.setattr(gh, "load_codespaces", Mock(return_value=[summary]))

    result = CliRunner().invoke(gh.app, ["list", "--all-accounts", "--format", "names"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "alpha:cs-1"
    assert "tok-alpha" not in result.output
