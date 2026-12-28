#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.14"
# dependencies = [
#   "stackops",
# ]
# ///
"""requirements: stackops"""

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Final, Literal, NoReturn, TypeAlias
from urllib.parse import quote, urlencode

import typer
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table

from stackops.utils.installer_utils.installer_locator_utils import check_tool_exists
from stackops.utils.options_utils.options import choose_from_options
from stackops.utils.options_utils.tv_options import choose_from_dict_with_preview


CodespaceLocation: TypeAlias = Literal["EastUs", "SouthEastAsia", "WestEurope", "WestUs2"]
OutputFormat: TypeAlias = Literal["table", "json", "names"]
GithubPlan: TypeAlias = Literal["free", "pro"]

REQUIREMENTS: Final[str] = "stackops"
DEFAULT_LIST_LIMIT: Final[int] = 30
DEFAULT_PREVIEW_SIZE_PERCENT: Final[float] = 70.0
DEFAULT_DOWNLOAD_LOCAL: Final[Path] = Path(".")
REMOTE_PREFIX: Final[str] = "remote:"
BYTES_PER_GIB: Final[int] = 1024**3
LIST_JSON_FIELDS: Final[str] = "createdAt,displayName,gitStatus,lastUsedAt,machineName,name,owner,repository,state,vscsTarget"
VIEW_JSON_FIELDS: Final[str] = (
    "billableOwner,createdAt,devcontainerPath,displayName,environmentId,gitStatus,idleTimeoutMinutes,lastUsedAt,"
    "location,machineDisplayName,machineName,name,owner,prebuild,recentFolders,repository,retentionExpiresAt,"
    "retentionPeriodDays,state,vscsTarget"
)
EXTRA_ARGS_CONTEXT_SETTINGS: Final[dict[str, bool]] = {"allow_extra_args": True, "ignore_unknown_options": True}
CODESPACES_PRODUCT: Final[str] = "codespaces"
CODESPACES_STORAGE_SKU: Final[str] = "Codespaces storage"
CODESPACES_COMPUTE_SKU_PATTERN: Final[re.Pattern[str]] = re.compile(r"Codespaces compute (\d+)-core")
CODESPACES_COMPUTE_UNIT_TYPE: Final[str] = "Hours"
# GitHub labels storage rows either way, but both are priced per GB-month.
CODESPACES_STORAGE_UNIT_TYPES: Final[frozenset[str]] = frozenset({"GigabyteMonths", "GigabyteHours"})
QUOTA_MACHINE_CORES: Final[tuple[int, ...]] = (2, 4, 8, 16, 32)
GH_ENV: Final[ContextVar[Mapping[str, str] | None]] = ContextVar("gh_env", default=None)
SSH_TRANSPORT_SUBCOMMANDS: Final[frozenset[str]] = frozenset({"cp", "ssh"})
MISSING_SSH_SERVER_ERROR_MARKERS: Final[tuple[str, ...]] = (
    "failed to start ssh server",
    "check if an ssh server is installed in the container",
    "does not have an ssh server",
)
DEVCONTAINER_SSHD_FEATURE_SNIPPET: Final[str] = """
"features": {
  "ghcr.io/devcontainers/features/sshd:1": {
    "version": "latest"
  }
}
""".strip()
REMOTE_EXEC_COMMAND_ENV: Final[str] = "STACKOPS_GH_EXEC_COMMAND"
REMOTE_EXEC_WRAPPER: Final[str] = (
    f"command_text=${REMOTE_EXEC_COMMAND_ENV}\n"
    """
source_path=
case $command_text in
  '$HOME/'*) source_path=$HOME/${command_text#'$HOME/'} ;;
  '~/'*) source_path=$HOME/${command_text#'~/'} ;;
  /*|./*|../*) source_path=$command_text ;;
esac
if [[ -n $source_path && $source_path == *.sh && -f $source_path ]]; then
  source "$source_path"
else
  eval "$command_text"
fi
"""
).strip()


@dataclass(frozen=True, slots=True)
class CodespaceFilters:
    repo: str | None
    repo_owner: str | None
    limit: int


@dataclass(frozen=True, slots=True)
class CodespaceSummary:
    name: str
    display_name: str
    repository: str
    state: str
    machine: str
    last_used_at: str
    created_at: str
    owner: str
    raw: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class MachineSummary:
    name: str
    display_name: str
    operating_system: str
    storage_bytes: int | None
    memory_bytes: int | None
    cpus: int | None
    raw: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class BillingAccount:
    login: str
    plan: GithubPlan


@dataclass(frozen=True, slots=True)
class IncludedQuota:
    core_hours: float
    storage_gb_months: float


@dataclass(frozen=True, slots=True)
class ComputeUsage:
    cores: int
    hours: float


@dataclass(frozen=True, slots=True)
class CodespacesUsage:
    compute: list[ComputeUsage]
    storage_gb_months: float
    net_amount: float


class GhcError(Exception):
    pass


def abort(message: str, code: int) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=code)


def is_codespace_ssh_transport_command(args: Sequence[str]) -> bool:
    return len(args) >= 2 and args[0] == "codespace" and args[1] in SSH_TRANSPORT_SUBCOMMANDS


def is_missing_codespace_ssh_server_error(output: str) -> bool:
    normalized = output.casefold()
    return any(marker in normalized for marker in MISSING_SSH_SERVER_ERROR_MARKERS)


def codespace_ssh_server_help() -> str:
    return "\n".join(
        [
            "GitHub Codespaces SSH/cp requires sshd inside the target Codespace.",
            "Add this to .devcontainer/devcontainer.json, rebuild the Codespace, then retry:",
            "",
            DEVCONTAINER_SSHD_FEATURE_SNIPPET,
        ]
    )


def codespace_ssh_server_hint() -> str:
    return "\n".join(
        [
            "",
            "Codespaces SSH/cp hint:",
            "If the error above says the SSH server failed to start, the target Codespace is missing sshd.",
            codespace_ssh_server_help(),
        ]
    )


def saved_login_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    env["GH_HOST"] = "github.com"
    return env


def run_gh_capture(args: Sequence[str]) -> str:
    command = ["gh", *args]
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True, env=GH_ENV.get())
    except FileNotFoundError as error:
        raise GhcError("gh CLI was not found on PATH.") from error
    if result.returncode != 0:
        output = result.stderr.strip() or result.stdout.strip() or f"gh exited with code {result.returncode}"
        if is_missing_codespace_ssh_server_error(output=output):
            raise GhcError(codespace_ssh_server_help())
        raise GhcError(output)
    return result.stdout


def run_gh_stream(args: Sequence[str]) -> None:
    command = ["gh", *args]
    try:
        result = subprocess.run(command, check=False, env=GH_ENV.get())
    except FileNotFoundError:
        abort("gh CLI was not found on PATH.", 127)
    if result.returncode != 0:
        if is_codespace_ssh_transport_command(args=args):
            typer.echo(codespace_ssh_server_hint(), err=True)
        raise typer.Exit(code=result.returncode)


def run_gh_stream_with_input(args: Sequence[str], input_data: bytes) -> None:
    command = ["gh", *args]
    try:
        result = subprocess.run(command, input=input_data, check=False, env=GH_ENV.get())
    except FileNotFoundError:
        abort("gh CLI was not found on PATH.", 127)
    if result.returncode != 0:
        if is_codespace_ssh_transport_command(args=args):
            typer.echo(codespace_ssh_server_hint(), err=True)
        raise typer.Exit(code=result.returncode)


def append_codespace_filters(args: list[str], filters: CodespaceFilters, include_limit: bool) -> None:
    if filters.repo is not None:
        args.extend(["--repo", filters.repo])
    if include_limit:
        args.extend(["--limit", str(filters.limit)])


def append_optional_flag(args: list[str], flag: str, value: str | None) -> None:
    if value is not None:
        args.extend([flag, value])


def append_bool_flag(args: list[str], flag: str, enabled: bool) -> None:
    if enabled:
        args.append(flag)


def github_api_endpoint(path: str, params: Mapping[str, str]) -> str:
    query = urlencode(params)
    if not query:
        return path
    return f"{path}?{query}"


def decode_json_list(stdout: str) -> list[dict[str, object]]:
    parsed: object = json.loads(stdout)
    if not isinstance(parsed, list):
        raise GhcError("gh returned JSON that was not a list.")
    normalized_items: list[dict[str, object]] = []
    for index, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise GhcError(f"gh returned a non-object item at index {index}.")
        normalized_item: dict[str, object] = {}
        for key, value in item.items():
            if not isinstance(key, str):
                raise GhcError(f"gh returned a non-string JSON key at index {index}.")
            normalized_item[key] = value
        normalized_items.append(normalized_item)
    return normalized_items


def decode_json_object(stdout: str) -> dict[str, object]:
    parsed: object = json.loads(stdout)
    if not isinstance(parsed, dict):
        raise GhcError("gh returned JSON that was not an object.")
    normalized: dict[str, object] = {}
    for key, value in parsed.items():
        if not isinstance(key, str):
            raise GhcError("gh returned a non-string JSON object key.")
        normalized[key] = value
    return normalized


def list_from_json_object(item: Mapping[str, object], key: str) -> list[dict[str, object]]:
    value = item.get(key)
    if not isinstance(value, list):
        raise GhcError(f"gh returned JSON without a '{key}' list.")
    normalized_items: list[dict[str, object]] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise GhcError(f"gh returned a non-object '{key}' item at index {index}.")
        normalized_entry: dict[str, object] = {}
        for entry_key, entry_value in entry.items():
            if not isinstance(entry_key, str):
                raise GhcError(f"gh returned a non-string '{key}' item key at index {index}.")
            normalized_entry[entry_key] = entry_value
        normalized_items.append(normalized_entry)
    return normalized_items


def item_int(item: Mapping[str, object], key: str) -> int | None:
    value = item.get(key)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def item_float(item: Mapping[str, object], key: str) -> float:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise GhcError(f"gh returned a non-numeric '{key}' value: {value!r}.")
    return float(value)


def value_to_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool | int | float):
        return str(value)
    if isinstance(value, Mapping):
        for key in ("nameWithOwner", "fullName", "name", "login"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def item_text(item: Mapping[str, object], key: str) -> str:
    return value_to_text(item.get(key))


def load_codespaces(filters: CodespaceFilters) -> list[CodespaceSummary]:
    args = ["codespace", "list", "--json", LIST_JSON_FIELDS]
    append_codespace_filters(args=args, filters=filters, include_limit=True)
    raw_items = decode_json_list(stdout=run_gh_capture(args=args))
    summaries: list[CodespaceSummary] = []
    for item in raw_items:
        name = item_text(item=item, key="name")
        if not name:
            raise GhcError("gh returned a codespace without a name.")
        summaries.append(
            CodespaceSummary(
                name=name,
                display_name=item_text(item=item, key="displayName"),
                repository=item_text(item=item, key="repository"),
                state=item_text(item=item, key="state"),
                machine=item_text(item=item, key="machineName"),
                last_used_at=item_text(item=item, key="lastUsedAt"),
                created_at=item_text(item=item, key="createdAt"),
                owner=item_text(item=item, key="owner"),
                raw=item,
            )
        )
    if filters.repo_owner is None:
        return summaries
    owner_prefix = f"{filters.repo_owner}/"
    return [summary for summary in summaries if summary.repository == filters.repo_owner or summary.repository.startswith(owner_prefix)]


def codespace_label(summary: CodespaceSummary) -> str:
    title = summary.display_name or summary.name
    repo = summary.repository or "-"
    state = summary.state or "-"
    return f"{state} | {repo} | {title} | {summary.name}"


def codespace_preview(summary: CodespaceSummary) -> str:
    raw_json = json.dumps(summary.raw, indent=2, sort_keys=True, ensure_ascii=False, default=str)
    lines = [
        f"# {summary.display_name or summary.name}",
        "",
        f"- Name: `{summary.name}`",
        f"- Repository: `{summary.repository or '-'}`",
        f"- State: `{summary.state or '-'}`",
        f"- Machine: `{summary.machine or '-'}`",
        f"- Owner: `{summary.owner or '-'}`",
        f"- Last used: `{summary.last_used_at or '-'}`",
        f"- Created: `{summary.created_at or '-'}`",
        "",
        "## Raw JSON",
        "",
        "```json",
        raw_json,
        "```",
    ]
    return "\n".join(lines)


def choose_labels(mapping: dict[str, str], msg: str, multi: bool) -> str | list[str] | None:
    if not mapping:
        return [] if multi else None
    if check_tool_exists("tv"):
        if multi:
            return choose_from_dict_with_preview(
                options_to_preview_mapping=mapping, extension="md", multi=True, preview_size_percent=DEFAULT_PREVIEW_SIZE_PERCENT
            )
        return choose_from_dict_with_preview(
            options_to_preview_mapping=mapping, extension="md", multi=False, preview_size_percent=DEFAULT_PREVIEW_SIZE_PERCENT
        )
    if multi:
        return choose_from_options(options=list(mapping.keys()), msg=msg, multi=True, custom_input=False, tv=False)
    return choose_from_options(options=list(mapping.keys()), msg=msg, multi=False, custom_input=False, tv=False)


def select_codespace(summaries: Sequence[CodespaceSummary], msg: str) -> CodespaceSummary | None:
    if not summaries:
        return None
    if len(summaries) == 1:
        return summaries[0]
    label_to_summary = {codespace_label(summary=summary): summary for summary in summaries}
    preview_mapping = {label: codespace_preview(summary=summary) for label, summary in label_to_summary.items()}
    selected_label = choose_labels(mapping=preview_mapping, msg=msg, multi=False)
    if not isinstance(selected_label, str):
        return None
    return label_to_summary[selected_label]


def select_codespaces(filters: CodespaceFilters, msg: str, select_all: bool) -> list[CodespaceSummary]:
    summaries = load_codespaces(filters=filters)
    if not summaries:
        return []
    if select_all:
        return summaries
    label_to_summary = {codespace_label(summary=summary): summary for summary in summaries}
    preview_mapping = {label: codespace_preview(summary=summary) for label, summary in label_to_summary.items()}
    selected_labels = choose_labels(mapping=preview_mapping, msg=msg, multi=True)
    if not isinstance(selected_labels, list):
        return []
    return [label_to_summary[label] for label in selected_labels]


def resolve_explicit_codespace_name(codespace: str, filters: CodespaceFilters) -> str:
    """Resolve a Codespace's API name or unique display name."""
    summaries = load_codespaces(filters=filters)
    for summary in summaries:
        if summary.name == codespace:
            return summary.name
    display_matches = [summary for summary in summaries if summary.display_name == codespace]
    if len(display_matches) == 1:
        return display_matches[0].name
    if len(display_matches) > 1:
        matching_names = ", ".join(summary.name for summary in display_matches)
        raise GhcError(f"Display name '{codespace}' is ambiguous. Use one of these Codespace names: {matching_names}")
    # Preserve gh's native behavior and error message for an unknown API name.
    return codespace


def resolve_codespace_name(codespace: str | None, filters: CodespaceFilters, msg: str) -> str:
    if codespace is not None:
        stripped = codespace.strip()
        if stripped:
            return resolve_explicit_codespace_name(codespace=stripped, filters=filters)
    summaries = load_codespaces(filters=filters)
    selected = select_codespace(summaries=summaries, msg=msg)
    if selected is None:
        abort("No codespace selected.", 1)
    return selected.name


def resolve_codespace_names(codespace: str | None, filters: CodespaceFilters, msg: str, select_all: bool) -> list[str]:
    if codespace is not None:
        stripped = codespace.strip()
        if stripped:
            return [resolve_explicit_codespace_name(codespace=stripped, filters=filters)]
    selected = select_codespaces(filters=filters, msg=msg, select_all=select_all)
    if not selected:
        abort("No codespaces selected.", 1)
    return [summary.name for summary in selected]


def newest_codespace_name(filters: CodespaceFilters) -> str:
    summaries = load_codespaces(filters=filters)
    if not summaries:
        abort("No codespaces found after create.", 1)
    newest = max(summaries, key=lambda summary: summary.created_at or summary.last_used_at or summary.name)
    return newest.name


def parse_repo_identifier(repo: str) -> tuple[str, str]:
    cleaned = repo.removesuffix(".git").strip("/")
    parts = cleaned.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise GhcError("Repository must use owner/name format.")
    return parts[0], parts[1]


def machine_summaries_from_response(response: Mapping[str, object]) -> list[MachineSummary]:
    raw_machines = list_from_json_object(item=response, key="machines")
    machines: list[MachineSummary] = []
    for item in raw_machines:
        name = item_text(item=item, key="name")
        if not name:
            raise GhcError("gh returned a machine without a name.")
        machines.append(
            MachineSummary(
                name=name,
                display_name=item_text(item=item, key="display_name"),
                operating_system=item_text(item=item, key="operating_system"),
                storage_bytes=item_int(item=item, key="storage_in_bytes"),
                memory_bytes=item_int(item=item, key="memory_in_bytes"),
                cpus=item_int(item=item, key="cpus"),
                raw=item,
            )
        )
    return machines


def load_repo_machines(repo: str, branch: str | None, location: CodespaceLocation | None) -> list[MachineSummary]:
    owner, repo_name = parse_repo_identifier(repo=repo)
    path = f"/repos/{quote(owner, safe='')}/{quote(repo_name, safe='')}/codespaces/machines"
    params: dict[str, str] = {}
    if branch is not None:
        params["ref"] = branch
    if location is not None:
        params["location"] = location
    response = decode_json_object(stdout=run_gh_capture(args=["api", github_api_endpoint(path=path, params=params)]))
    return machine_summaries_from_response(response=response)


def load_codespace_machines(codespace_name: str) -> list[MachineSummary]:
    path = f"/user/codespaces/{quote(codespace_name, safe='')}/machines"
    response = decode_json_object(stdout=run_gh_capture(args=["api", path]))
    return machine_summaries_from_response(response=response)


def gib_label(value_bytes: int | None) -> str:
    if value_bytes is None:
        return "-"
    return f"{value_bytes / BYTES_PER_GIB:.1f} GiB"


def cpu_label(cpus: int | None) -> str:
    if cpus is None:
        return "-"
    return f"{cpus} CPU"


def machine_label(summary: MachineSummary) -> str:
    display = summary.display_name or summary.name
    return f"{cpu_label(cpus=summary.cpus)} | {gib_label(value_bytes=summary.memory_bytes)} RAM | {gib_label(value_bytes=summary.storage_bytes)} disk | {display} | {summary.name}"


def machine_preview(summary: MachineSummary) -> str:
    raw_json = json.dumps(summary.raw, indent=2, sort_keys=True, ensure_ascii=False, default=str)
    lines = [
        f"# {summary.display_name or summary.name}",
        "",
        f"- Machine ID: `{summary.name}`",
        f"- CPU: `{cpu_label(cpus=summary.cpus)}`",
        f"- RAM: `{gib_label(value_bytes=summary.memory_bytes)}`",
        f"- Storage: `{gib_label(value_bytes=summary.storage_bytes)}`",
        f"- OS: `{summary.operating_system or '-'}`",
        "",
        "## Raw JSON",
        "",
        "```json",
        raw_json,
        "```",
    ]
    return "\n".join(lines)


def select_machine(machines: Sequence[MachineSummary], msg: str) -> MachineSummary | None:
    if not machines:
        return None
    label_to_machine = {machine_label(summary=summary): summary for summary in machines}
    preview_mapping = {label: machine_preview(summary=summary) for label, summary in label_to_machine.items()}
    selected_label = choose_labels(mapping=preview_mapping, msg=msg, multi=False)
    if not isinstance(selected_label, str):
        return None
    return label_to_machine[selected_label]


def resolve_repo_machine_name(repo: str, branch: str | None, location: CodespaceLocation | None) -> str:
    machines = load_repo_machines(repo=repo, branch=branch, location=location)
    selected = select_machine(machines=machines, msg="Select machine type")
    if selected is None:
        abort("No machine selected.", 1)
    return selected.name


def resolve_codespace_machine_name(codespace_name: str) -> str:
    machines = load_codespace_machines(codespace_name=codespace_name)
    selected = select_machine(machines=machines, msg="Select machine type")
    if selected is None:
        abort("No machine selected.", 1)
    return selected.name


def included_quota(plan: GithubPlan) -> IncludedQuota:
    match plan:
        case "free":
            return IncludedQuota(core_hours=120.0, storage_gb_months=15.0)
        case "pro":
            return IncludedQuota(core_hours=180.0, storage_gb_months=20.0)


def load_billing_account() -> BillingAccount:
    user = decode_json_object(stdout=run_gh_capture(args=["api", "user"]))
    login = item_text(item=user, key="login")
    if not login:
        raise GhcError("gh returned a user without a login.")
    plan_value = user.get("plan")
    if not isinstance(plan_value, Mapping):
        raise GhcError(
            f"GitHub did not return the plan for {login}. Billing data needs the 'user' token scope. "
            f"With {login} active in gh, run gh auth refresh -h github.com -s user"
        )
    plan_name = value_to_text(plan_value.get("name"))
    match plan_name:
        case "free" | "pro":
            return BillingAccount(login=login, plan=plan_name)
        case _:
            raise GhcError(f"Included Codespaces quota is unknown for plan '{plan_name}'.")


def load_codespaces_usage(login: str, year: int, month: int) -> CodespacesUsage:
    path = f"/users/{quote(login, safe='')}/settings/billing/usage"
    endpoint = github_api_endpoint(path=path, params={"year": str(year), "month": str(month)})
    response = decode_json_object(stdout=run_gh_capture(args=["api", endpoint]))
    hours_by_cores: dict[int, float] = {}
    storage_gb_months = 0.0
    net_amount = 0.0
    for item in list_from_json_object(item=response, key="usageItems"):
        if item_text(item=item, key="product") != CODESPACES_PRODUCT:
            continue
        sku = item_text(item=item, key="sku")
        unit_type = item_text(item=item, key="unitType")
        quantity = item_float(item=item, key="quantity")
        net_amount += item_float(item=item, key="netAmount")
        compute_match = CODESPACES_COMPUTE_SKU_PATTERN.fullmatch(sku)
        if compute_match is not None and unit_type == CODESPACES_COMPUTE_UNIT_TYPE:
            cores = int(compute_match.group(1))
            hours_by_cores[cores] = hours_by_cores.get(cores, 0.0) + quantity
        elif sku == CODESPACES_STORAGE_SKU and unit_type in CODESPACES_STORAGE_UNIT_TYPES:
            storage_gb_months += quantity
        else:
            raise GhcError(f"Unrecognised Codespaces usage item: sku='{sku}', unitType='{unit_type}'.")
    compute = [ComputeUsage(cores=cores, hours=hours) for cores, hours in sorted(hours_by_cores.items())]
    return CodespacesUsage(compute=compute, storage_gb_months=storage_gb_months, net_amount=net_amount)


def remote_spec(path: str) -> str:
    stripped = path.strip()
    if not stripped:
        abort("Remote path must not be empty.", 1)
    if stripped.startswith(REMOTE_PREFIX):
        return stripped
    return f"{REMOTE_PREFIX}{stripped}"


def resolved_existing_paths(paths: Sequence[Path]) -> list[Path]:
    resolved: list[Path] = []
    for path in paths:
        expanded = path.expanduser()
        if not expanded.exists():
            abort(f"Local path does not exist: {expanded}", 1)
        resolved.append(expanded.resolve())
    return resolved


def normalize_explicit_upload_remote(remote: str) -> str:
    stripped = remote.strip()
    if not stripped or stripped.startswith(REMOTE_PREFIX):
        return stripped
    local_home = Path.home().resolve()
    candidate = Path(stripped)
    if not candidate.is_absolute():
        return stripped
    try:
        relative = candidate.relative_to(local_home)
    except ValueError:
        return stripped
    normalized = f"~/{relative.as_posix()}"
    if stripped.endswith("/") and not normalized.endswith("/"):
        normalized += "/"
    return normalized


def inferred_upload_remote(sources: Sequence[Path]) -> str:
    home = Path.home().resolve()
    relative_parents: set[Path] = set()
    for source in sources:
        try:
            relative_parents.add(source.parent.relative_to(home))
        except ValueError:
            abort(f"Source is outside the local home directory; provide --remote explicitly: {source}", 1)
    if len(relative_parents) != 1:
        abort("Sources from different directories require an explicit --remote destination.", 1)
    relative_parent = next(iter(relative_parents))
    if relative_parent == Path("."):
        return "~/"
    return f"~/{relative_parent.as_posix()}/"


def upload_remote_directory(remote: str, source_count: int) -> str:
    path = remote.removeprefix(REMOTE_PREFIX).strip()
    if path.endswith("/") or source_count > 1:
        return path.rstrip("/") or "/"
    return str(PurePosixPath(path).parent)


def create_remote_upload_directory(codespace_name: str, remote_directory: str) -> None:
    if remote_directory in {"", ".", "~", "~/"}:
        return
    if remote_directory.startswith("~/"):
        shell_path = f"~/{shlex.quote(remote_directory.removeprefix('~/'))}"
    else:
        shell_path = shlex.quote(remote_directory)
    command = f"mkdir -p -- {shell_path}"
    run_gh_stream(args=["codespace", "ssh", "--codespace", codespace_name, command])


def render_codespaces_table(summaries: Sequence[CodespaceSummary]) -> None:
    table = Table(title="Codespaces")
    for column in ("State", "Repository", "Display", "Name", "Machine", "Last Used"):
        table.add_column(column)
    for summary in summaries:
        table.add_row(
            summary.state or "-",
            summary.repository or "-",
            summary.display_name or "-",
            summary.name,
            summary.machine or "-",
            summary.last_used_at or "-",
        )
    Console().print(table)


def render_machines_table(summaries: Sequence[MachineSummary]) -> None:
    table = Table(title="Codespace Machines")
    for column in ("Name", "Display", "CPU", "RAM", "Storage", "OS"):
        table.add_column(column)
    for summary in summaries:
        table.add_row(
            summary.name,
            summary.display_name or "-",
            str(summary.cpus) if summary.cpus is not None else "-",
            gib_label(value_bytes=summary.memory_bytes),
            gib_label(value_bytes=summary.storage_bytes),
            summary.operating_system or "-",
        )
    Console().print(table)


def render_quota(account: BillingAccount, year: int, month: int, usage: CodespacesUsage) -> None:
    console = Console()
    quota = included_quota(plan=account.plan)
    used_core_hours = sum(entry.cores * entry.hours for entry in usage.compute)
    remaining_core_hours = max(quota.core_hours - used_core_hours, 0.0)
    summary = Table(title=f"Codespaces usage {year}-{month:02d} | {account.login} ({account.plan} plan)")
    for column in ("Resource", "Used", "Included", "Remaining", "Used %"):
        summary.add_column(column)
    resources = (
        ("Compute (core-hours)", used_core_hours, quota.core_hours),
        ("Storage (GB-month)", usage.storage_gb_months, quota.storage_gb_months),
    )
    for resource, used, included in resources:
        summary.add_row(resource, f"{used:.2f}", f"{included:.0f}", f"{max(included - used, 0.0):.2f}", f"{used / included:.1%}")
    console.print(summary)
    if usage.compute:
        breakdown = Table(title="Compute by machine")
        for column in ("Machine", "Hours", "Core-hours"):
            breakdown.add_column(column)
        for entry in usage.compute:
            breakdown.add_row(f"{entry.cores}-core", f"{entry.hours:.2f}", f"{entry.cores * entry.hours:.2f}")
        console.print(breakdown)
    runtime = Table(title="Compute runtime left")
    runtime.add_column("Machine")
    runtime.add_column("Hours left")
    for cores in QUOTA_MACHINE_CORES:
        runtime.add_row(f"{cores}-core", f"{remaining_core_hours / cores:.1f}")
    console.print(runtime)
    console.print(f"Billed beyond included quota: ${usage.net_amount:.2f}")


QuotaOutputFormat: TypeAlias = Literal["table", "json"]


@dataclass(frozen=True, slots=True)
class AccountQuotaSummary:
    account: BillingAccount
    usage: CodespacesUsage
    active_codespaces: int


def saved_account_records() -> list[dict[str, object]]:
    args = [
        "auth",
        "status",
        "--hostname",
        "github.com",
        "--json",
        "hosts",
        "--jq",
        '.hosts["github.com"] // [] | map({login, active, state, scopes})',
    ]
    with GH_ENV.set(saved_login_env()):
        return decode_json_list(stdout=run_gh_capture(args=args))


def account_token_env(account: str) -> dict[str, str]:
    env = saved_login_env()
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com", f"--user={account}"], env=env, capture_output=True, text=True, check=False
        )
    except FileNotFoundError as error:
        raise GhcError("gh CLI was not found on PATH.") from error
    if result.returncode != 0 or not result.stdout.strip():
        raise GhcError(f"No usable github.com login for '{account}'. Check gh auth status.")
    return {**env, "GH_TOKEN": result.stdout.strip()}


def load_account_quota(login: str, year: int, month: int) -> AccountQuotaSummary:
    filters = CodespaceFilters(repo=None, repo_owner=None, limit=DEFAULT_LIST_LIMIT)
    with GH_ENV.set(account_token_env(account=login)):
        account = load_billing_account()
        usage = load_codespaces_usage(login=account.login, year=year, month=month)
        active_codespaces = len(load_codespaces(filters=filters))
    return AccountQuotaSummary(account=account, usage=usage, active_codespaces=active_codespaces)


def load_all_quotas(year: int, month: int, show_progress: bool) -> list[AccountQuotaSummary]:
    console = Console(stderr=True)
    with Progress(
        SpinnerColumn(),
        BarColumn(bar_width=24),
        TimeElapsedColumn(),
        TextColumn("{task.description}", markup=False),
        console=console,
        disable=not show_progress or not console.is_interactive,
        transient=True,
    ) as progress:
        task = progress.add_task("Reading GitHub accounts", total=None)
        logins = [
            login
            for record in saved_account_records()
            if item_text(record, "state") == "success" and (login := item_text(record, "login"))
        ]
        if not logins:
            return []
        progress.update(task, total=len(logins), description=f"Fetching quotas · 0/{len(logins)}", refresh=True)
        summaries: dict[str, AccountQuotaSummary] = {}
        executor = ThreadPoolExecutor(max_workers=10)
        try:
            jobs = {executor.submit(load_account_quota, login=login, year=year, month=month): login for login in logins}
            for job in as_completed(jobs):
                login = jobs[job]
                try:
                    summaries[login] = job.result()
                except GhcError as error:
                    raise GhcError(f"{login}: {error}") from error
                progress.update(task, advance=1, description=f"Fetched {len(summaries)}/{len(logins)} · {login}", refresh=True)
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
    return [summaries[login] for login in logins]


def quota_payload(account: BillingAccount, year: int, month: int, usage: CodespacesUsage, active_codespaces: int | None) -> dict[str, object]:
    quota = included_quota(plan=account.plan)
    used_core_hours = sum(entry.cores * entry.hours for entry in usage.compute)
    remaining_core_hours = max(quota.core_hours - used_core_hours, 0.0)
    payload: dict[str, object] = {
        "login": account.login,
        "plan": account.plan,
        "year": year,
        "month": month,
        "compute_used_core_hours": round(used_core_hours, 4),
        "compute_included_core_hours": quota.core_hours,
        "compute_remaining_core_hours": round(remaining_core_hours, 4),
        "storage_used_gb_months": round(usage.storage_gb_months, 4),
        "storage_included_gb_months": quota.storage_gb_months,
        "storage_remaining_gb_months": round(max(quota.storage_gb_months - usage.storage_gb_months, 0.0), 4),
        "billed_usd": round(usage.net_amount, 4),
        "compute_by_machine": [{"cores": entry.cores, "hours": round(entry.hours, 4), "core_hours": round(entry.cores * entry.hours, 4)} for entry in usage.compute],
    }
    if active_codespaces is not None:
        payload["active_codespaces"] = active_codespaces
    return payload


def render_all_quotas(summaries: Sequence[AccountQuotaSummary], year: int, month: int) -> None:
    console = Console()
    table = Table(title=f"Codespaces usage {year}-{month:02d} (all accounts)")
    for column in ("Account", "Plan", "Used ch", "Incl ch", "Rem ch", "% left", "4-core hrs", "Storage GB-mo", "Billed", "Codespaces"):
        table.add_column(column)
    total_used = 0.0
    total_included = 0.0
    total_remaining = 0.0
    total_billed = 0.0
    total_codespaces = 0
    for item in summaries:
        quota = included_quota(plan=item.account.plan)
        used = sum(entry.cores * entry.hours for entry in item.usage.compute)
        remaining = max(quota.core_hours - used, 0.0)
        total_used += used
        total_included += quota.core_hours
        total_remaining += remaining
        total_billed += item.usage.net_amount
        total_codespaces += item.active_codespaces
        table.add_row(
            item.account.login,
            item.account.plan,
            f"{used:.2f}",
            f"{quota.core_hours:.0f}",
            f"{remaining:.2f}",
            f"{remaining / quota.core_hours:.1%}",
            f"{remaining / 4.0:.1f}",
            f"{item.usage.storage_gb_months:.2f}/{quota.storage_gb_months:.0f}",
            f"${item.usage.net_amount:.2f}",
            str(item.active_codespaces),
        )
    table.add_section()
    table.add_row(
        "TOTAL",
        "-",
        f"{total_used:.2f}",
        f"{total_included:.0f}",
        f"{total_remaining:.2f}",
        f"{total_remaining / total_included:.1%}" if total_included else "-",
        f"{total_remaining / 4.0:.1f}",
        "-",
        f"${total_billed:.2f}",
        str(total_codespaces),
    )
    console.print(table)


def render_all_codespaces_table(rows: Sequence[tuple[str, CodespaceSummary]]) -> None:
    table = Table(title="Codespaces (all accounts)")
    for column in ("Account", "State", "Repository", "Display", "Name", "Machine", "Last Used"):
        table.add_column(column)
    for account_name, summary in rows:
        table.add_row(
            account_name,
            summary.state or "-",
            summary.repository or "-",
            summary.display_name or "-",
            summary.name,
            summary.machine or "-",
            summary.last_used_at or "-",
        )
    Console().print(table)


def accounts_cmd() -> None:
    try:
        accounts = saved_account_records()
    except GhcError as error:
        abort(str(error), 1)
    if not accounts:
        typer.echo("No saved github.com accounts. Run gh auth login.")
        return
    table = Table("Login", "Active", "Status", "codespace scope", "user scope", title="Saved github.com accounts")
    for account in accounts:
        scopes = {scope.strip() for scope in item_text(account, "scopes").split(",") if scope.strip()}
        table.add_row(
            item_text(account, "login"),
            "yes" if account.get("active") is True else "",
            item_text(account, "state"),
            *("yes" if scope in scopes else "no" if scopes else "-" for scope in ("codespace", "user")),
        )
    Console().print(table)


def list_cmd(
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces to list.")] = DEFAULT_LIST_LIMIT,
    all_accounts: Annotated[bool, typer.Option("--all-accounts", "-A", help="List codespaces across every saved github.com login.")] = False,
    output_format: Annotated[OutputFormat, typer.Option("--format", "-f", help="Output format.", case_sensitive=False)] = "table",
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    if all_accounts:
        try:
            accounts = saved_account_records()
            rows: list[tuple[str, CodespaceSummary]] = []
            for account in accounts:
                login = item_text(account, "login")
                if not login or item_text(account, "state") != "success":
                    continue
                with GH_ENV.set(account_token_env(account=login)):
                    for summary in load_codespaces(filters=filters):
                        rows.append((login, summary))
        except GhcError as error:
            abort(str(error), 1)
        match output_format:
            case "json":
                typer.echo(json.dumps([{"account": login, **summary.raw} for login, summary in rows], indent=2, sort_keys=True, ensure_ascii=False, default=str))
            case "names":
                typer.echo("\n".join(f"{login}:{summary.name}" for login, summary in rows))
            case "table":
                render_all_codespaces_table(rows=rows)
        return
    try:
        summaries = load_codespaces(filters=filters)
    except GhcError as error:
        abort(str(error), 1)
    match output_format:
        case "json":
            typer.echo(json.dumps([summary.raw for summary in summaries], indent=2, sort_keys=True, ensure_ascii=False, default=str))
        case "names":
            typer.echo("\n".join(summary.name for summary in summaries))
        case "table":
            render_codespaces_table(summaries=summaries)


def machines_cmd(
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Repository, owner/name. Uses the repository machine endpoint.")] = None,
    codespace: Annotated[
        str | None, typer.Option("--codespace", "-c", help="Codespace name. Uses the codespace transition machine endpoint.")
    ] = None,
    branch: Annotated[str | None, typer.Option("--branch", "-b", help="Branch or commit to check for repo machines.")] = None,
    location: Annotated[CodespaceLocation | None, typer.Option("--location", "-l", help="Location to check for repo machines.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner when choosing an existing codespace.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
    output_format: Annotated[OutputFormat, typer.Option("--format", "-f", help="Output format.", case_sensitive=False)] = "table",
) -> None:
    if repo is not None and codespace is not None:
        abort("Use either --repo or --codespace, not both.", 1)
    if codespace is not None and (branch is not None or location is not None):
        abort("--branch and --location only apply with --repo.", 1)
    try:
        if repo is not None:
            summaries = load_repo_machines(repo=repo, branch=branch, location=location)
        else:
            filters = CodespaceFilters(repo=None, repo_owner=repo_owner, limit=limit)
            codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to inspect machine options")
            summaries = load_codespace_machines(codespace_name=codespace_name)
    except GhcError as error:
        abort(str(error), 1)
    match output_format:
        case "json":
            typer.echo(json.dumps([summary.raw for summary in summaries], indent=2, sort_keys=True, ensure_ascii=False, default=str))
        case "names":
            typer.echo("\n".join(summary.name for summary in summaries))
        case "table":
            render_machines_table(summaries=summaries)


def create(
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Repository, owner/name.")] = None,
    machine: Annotated[
        str | None, typer.Option("--machine", "-m", help="Machine type ID. Omit with --repo to choose from available CPU/RAM/storage specs.")
    ] = None,
    branch: Annotated[str | None, typer.Option("--branch", "-b", help="Repository branch.")] = None,
    display_name: Annotated[str | None, typer.Option("--display-name", "-d", help="Codespace display name.")] = None,
    devcontainer_path: Annotated[str | None, typer.Option("--devcontainer-path", "-p", help="Path to devcontainer.json.")] = None,
    location: Annotated[CodespaceLocation | None, typer.Option("--location", "-l", help="Codespace location.")] = None,
    idle_timeout: Annotated[str | None, typer.Option("--idle-timeout", "-i", help='Allowed inactivity, for example "10m" or "1h".')] = None,
    retention_period: Annotated[str | None, typer.Option("--retention-period", "-r", help='Retention after shutdown, for example "72h".')] = None,
    default_permissions: Annotated[bool, typer.Option("--default-permissions", "-P", help="Do not prompt for extra permissions.")] = False,
    status: Annotated[bool, typer.Option("--status", "-s", help="Show post-create and dotfiles status.")] = False,
    web: Annotated[bool, typer.Option("--web", "-w", help="Create codespace from browser.")] = False,
    ssh_after: Annotated[bool, typer.Option("--ssh", "-S", help="SSH into the newest matching codespace after creation.")] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Limit used to find newest codespace after --ssh.")] = DEFAULT_LIST_LIMIT,
) -> None:
    if web and (display_name is not None or idle_timeout is not None or retention_period is not None):
        abort("--web cannot be combined with --display-name, --idle-timeout, or --retention-period.", 1)
    resolved_machine = machine
    if resolved_machine is None and repo is not None and not web:
        try:
            resolved_machine = resolve_repo_machine_name(repo=repo, branch=branch, location=location)
        except GhcError as error:
            abort(str(error), 1)
    args = ["codespace", "create"]
    append_optional_flag(args=args, flag="--repo", value=repo)
    append_optional_flag(args=args, flag="--machine", value=resolved_machine)
    append_optional_flag(args=args, flag="--branch", value=branch)
    append_optional_flag(args=args, flag="--display-name", value=display_name)
    append_optional_flag(args=args, flag="--devcontainer-path", value=devcontainer_path)
    append_optional_flag(args=args, flag="--location", value=location)
    append_optional_flag(args=args, flag="--idle-timeout", value=idle_timeout)
    append_optional_flag(args=args, flag="--retention-period", value=retention_period)
    append_bool_flag(args=args, flag="--default-permissions", enabled=default_permissions)
    append_bool_flag(args=args, flag="--status", enabled=status)
    append_bool_flag(args=args, flag="--web", enabled=web)
    run_gh_stream(args=args)
    if ssh_after:
        filters = CodespaceFilters(repo=repo, repo_owner=None, limit=limit)
        try:
            codespace_name = newest_codespace_name(filters=filters)
        except GhcError as error:
            abort(str(error), 1)
        run_gh_stream(args=["codespace", "ssh", "--codespace", codespace_name])


def ssh(
    ctx: typer.Context,
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to SSH into")
    except GhcError as error:
        abort(str(error), 1)
    args = ["codespace", "ssh", "--codespace", codespace_name]
    if ctx.args:
        args.extend(["--", *ctx.args])
    run_gh_stream(args=args)


def exec_cmd(
    command: Annotated[str, typer.Argument(help="Remote command to run through bash -lic.")],
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to execute command in")
    except GhcError as error:
        abort(str(error), 1)
    remote_command = shlex.join(["env", f"{REMOTE_EXEC_COMMAND_ENV}={command}", "bash", "-lic", REMOTE_EXEC_WRAPPER])
    args = ["codespace", "ssh", "--codespace", codespace_name, "--"]
    if sys.stdin.isatty():
        args.append("-t")
    args.append(remote_command)
    run_gh_stream(args=args)


def run_script(
    ctx: typer.Context,
    script: Annotated[Path, typer.Argument(help="Local script file to pipe into the codespace.")],
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    shell: Annotated[str, typer.Option("--shell", "-S", help="Remote shell used as '<shell> -s --'.")] = "bash",
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    script_path = script.expanduser().resolve()
    if not script_path.is_file():
        abort(f"Script file does not exist: {script_path}", 1)
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to run script in")
    except GhcError as error:
        abort(str(error), 1)
    args = ["codespace", "ssh", "--codespace", codespace_name, "--", shell, "-s", "--", *ctx.args]
    run_gh_stream_with_input(args=args, input_data=script_path.read_bytes())


def stop(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    all_: Annotated[bool, typer.Option("--all", "-a", help="Stop every codespace matching the filters.")] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        names = resolve_codespace_names(codespace=codespace, filters=filters, msg="Select codespaces to stop", select_all=all_)
    except GhcError as error:
        abort(str(error), 1)
    for name in names:
        run_gh_stream(args=["codespace", "stop", "--codespace", name])


def delete(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    all_: Annotated[bool, typer.Option("--all", "-a", help="Delete all codespaces matching gh filters.")] = False,
    days: Annotated[int | None, typer.Option("--days", "-d", min=1, help="Delete codespaces older than N days.")] = None,
    force: Annotated[bool, typer.Option("--force", "-f", help="Skip confirmation for unsaved changes.")] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    if all_ and codespace is not None:
        abort("Use either --all or --codespace, not both.", 1)
    if days is not None and codespace is not None:
        abort("Use either --days or --codespace, not both.", 1)
    if all_ or days is not None:
        args = ["codespace", "delete"]
        if repo is not None:
            args.extend(["--repo", repo])
        if repo_owner is not None:
            args.extend(["--repo-owner", repo_owner])
        append_bool_flag(args=args, flag="--all", enabled=all_)
        if days is not None:
            args.extend(["--days", str(days)])
        append_bool_flag(args=args, flag="--force", enabled=force)
        run_gh_stream(args=args)
        return
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        names = resolve_codespace_names(codespace=codespace, filters=filters, msg="Select codespaces to delete", select_all=False)
    except GhcError as error:
        abort(str(error), 1)
    for name in names:
        args = ["codespace", "delete", "--codespace", name]
        append_bool_flag(args=args, flag="--force", enabled=force)
        run_gh_stream(args=args)


def upload(
    sources: Annotated[list[Path], typer.Argument(help="Local files or directories to upload.")],
    remote: Annotated[
        str | None,
        typer.Option(
            "--remote",
            "-d",
            help="Remote destination. Defaults to the source directory relative to the remote home directory.",
        ),
    ] = None,
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    recursive: Annotated[bool, typer.Option("--recursive", "-r", help="Recursively copy directories.")] = False,
    no_expand: Annotated[
        bool,
        typer.Option("--no-expand", "-e", help="Disable expansion of remote paths on the remote shell."),
    ] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    local_sources = resolved_existing_paths(paths=sources)
    if any(source.is_dir() for source in local_sources) and not recursive:
        abort("Uploading directories requires --recursive.", 1)
    resolved_remote = inferred_upload_remote(sources=local_sources) if remote is None else normalize_explicit_upload_remote(remote=remote)
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to upload to")
    except GhcError as error:
        abort(str(error), 1)
    remote_directory = upload_remote_directory(remote=resolved_remote, source_count=len(local_sources))
    create_remote_upload_directory(codespace_name=codespace_name, remote_directory=remote_directory)
    args = ["codespace", "cp", "--codespace", codespace_name]
    append_bool_flag(args=args, flag="--recursive", enabled=recursive)
    append_bool_flag(args=args, flag="--expand", enabled=not no_expand)
    args.extend(str(source) for source in local_sources)
    args.append(remote_spec(path=resolved_remote))
    run_gh_stream(args=args)


def download(
    remote_sources: Annotated[list[str], typer.Argument(help="Remote files or directories to download.")],
    local: Annotated[Path, typer.Option("--local", "-l", help="Local destination.")] = DEFAULT_DOWNLOAD_LOCAL,
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    recursive: Annotated[bool, typer.Option("--recursive", "-r", help="Recursively copy directories.")] = False,
    expand: Annotated[bool, typer.Option("--expand", "-e", help="Expand remote path on the remote shell.")] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    local_dest = local.expanduser()
    if not local_dest.parent.exists():
        abort(f"Local destination parent does not exist: {local_dest.parent}", 1)
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to download from")
    except GhcError as error:
        abort(str(error), 1)
    args = ["codespace", "cp", "--codespace", codespace_name]
    append_bool_flag(args=args, flag="--recursive", enabled=recursive)
    append_bool_flag(args=args, flag="--expand", enabled=expand)
    args.extend(remote_spec(path=source) for source in remote_sources)
    args.append(str(local_dest))
    run_gh_stream(args=args)


def view(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to view")
        output = run_gh_capture(args=["codespace", "view", "--codespace", codespace_name, "--json", VIEW_JSON_FIELDS])
    except GhcError as error:
        abort(str(error), 1)
    typer.echo(json.dumps(json.loads(output), indent=2, sort_keys=True, ensure_ascii=False, default=str))


def code(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    web: Annotated[bool, typer.Option("--web", "-w", help="Open in VS Code web.")] = False,
    insiders: Annotated[bool, typer.Option("--insiders", "-i", help="Use VS Code Insiders.")] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to open in VS Code")
    except GhcError as error:
        abort(str(error), 1)
    args = ["codespace", "code", "--codespace", codespace_name]
    append_bool_flag(args=args, flag="--web", enabled=web)
    append_bool_flag(args=args, flag="--insiders", enabled=insiders)
    run_gh_stream(args=args)


def jupyter(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to open in JupyterLab")
    except GhcError as error:
        abort(str(error), 1)
    run_gh_stream(args=["codespace", "jupyter", "--codespace", codespace_name])


def logs(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    follow: Annotated[bool, typer.Option("--follow", "-f", help="Follow logs.")] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to show logs")
    except GhcError as error:
        abort(str(error), 1)
    args = ["codespace", "logs", "--codespace", codespace_name]
    append_bool_flag(args=args, flag="--follow", enabled=follow)
    run_gh_stream(args=args)


def ports(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    raw_json: Annotated[bool, typer.Option("--json", "-j", help="Print gh JSON output.")] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to list ports")
    except GhcError as error:
        abort(str(error), 1)
    args = ["codespace", "ports", "--codespace", codespace_name]
    if raw_json:
        args.extend(["--json", "browseUrl,label,sourcePort,visibility"])
    run_gh_stream(args=args)


def rebuild(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    full: Annotated[bool, typer.Option("--full", "-f", help="Perform a full rebuild.")] = False,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to rebuild")
    except GhcError as error:
        abort(str(error), 1)
    args = ["codespace", "rebuild", "--codespace", codespace_name]
    append_bool_flag(args=args, flag="--full", enabled=full)
    run_gh_stream(args=args)


def edit(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    display_name: Annotated[str | None, typer.Option("--display-name", "-d", help="New display name.")] = None,
    machine: Annotated[str | None, typer.Option("--machine", "-m", help="New machine type.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace to edit")
        resolved_machine = machine
        if resolved_machine is None and display_name is None:
            resolved_machine = resolve_codespace_machine_name(codespace_name=codespace_name)
    except GhcError as error:
        abort(str(error), 1)
    args = ["codespace", "edit", "--codespace", codespace_name]
    append_optional_flag(args=args, flag="--display-name", value=display_name)
    append_optional_flag(args=args, flag="--machine", value=resolved_machine)
    run_gh_stream(args=args)


def config_cmd(
    codespace: Annotated[str | None, typer.Option("--codespace", "-c", help="Codespace name.")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-R", help="Filter by repository, owner/name.")] = None,
    repo_owner: Annotated[str | None, typer.Option("--repo-owner", "-O", help="Filter by repository owner.")] = None,
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Write OpenSSH config to this file.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-L", min=1, help="Maximum codespaces in picker.")] = DEFAULT_LIST_LIMIT,
) -> None:
    filters = CodespaceFilters(repo=repo, repo_owner=repo_owner, limit=limit)
    try:
        codespace_name = resolve_codespace_name(codespace=codespace, filters=filters, msg="Select codespace for SSH config")
        ssh_config = run_gh_capture(args=["codespace", "ssh", "--codespace", codespace_name, "--config"])
    except GhcError as error:
        abort(str(error), 1)
    if output is None:
        typer.echo(ssh_config, nl=False)
        return
    output_path = output.expanduser()
    if not output_path.parent.exists():
        abort(f"Output parent does not exist: {output_path.parent}", 1)
    output_path.write_text(ssh_config, encoding="utf-8")
    typer.echo(f"Wrote SSH config to {output_path}")


def quota_cmd(
    year: Annotated[int | None, typer.Option("--year", "-y", min=2020, help="Billing year. Defaults to the current UTC year.")] = None,
    month: Annotated[int | None, typer.Option("--month", "-m", min=1, max=12, help="Billing month. Defaults to the current UTC month.")] = None,
    all_accounts: Annotated[bool, typer.Option("--all", "-a", help="Show usage across every saved github.com login.")] = False,
    output_format: Annotated[QuotaOutputFormat, typer.Option("--format", "-f", help="Output format.", case_sensitive=False)] = "table",
) -> None:
    now = datetime.now(tz=UTC)
    resolved_year = year if year is not None else now.year
    resolved_month = month if month is not None else now.month
    if all_accounts:
        try:
            summaries = load_all_quotas(year=resolved_year, month=resolved_month, show_progress=output_format == "table")
        except GhcError as error:
            abort(str(error), 1)
        match output_format:
            case "json":
                typer.echo(
                    json.dumps(
                        [quota_payload(account=item.account, year=resolved_year, month=resolved_month, usage=item.usage, active_codespaces=item.active_codespaces) for item in summaries],
                        indent=2,
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                )
            case "table":
                render_all_quotas(summaries=summaries, year=resolved_year, month=resolved_month)
        return
    try:
        account = load_billing_account()
        usage = load_codespaces_usage(login=account.login, year=resolved_year, month=resolved_month)
    except GhcError as error:
        abort(str(error), 1)
    match output_format:
        case "json":
            typer.echo(json.dumps(quota_payload(account=account, year=resolved_year, month=resolved_month, usage=usage, active_codespaces=None), indent=2, sort_keys=True, ensure_ascii=False))
        case "table":
            render_quota(account=account, year=resolved_year, month=resolved_month, usage=usage)


@dataclass(frozen=True, slots=True)
class CommandSpec:
    name: str
    alias: str
    callback: Callable[..., None]
    help_text: str
    short_help: str
    passes_extra_args: bool


COMMAND_SPECS: Final[tuple[CommandSpec, ...]] = (
    CommandSpec(
        name="accounts",
        alias="a",
        callback=accounts_cmd,
        help_text="List saved github.com logins and the OAuth scopes used by Codespaces and quota.",
        short_help="List GitHub accounts",
        passes_extra_args=False,
    ),
    CommandSpec(name="list", alias="l", callback=list_cmd, help_text="List codespaces with table, JSON, or names output.", short_help="List codespaces", passes_extra_args=False),
    CommandSpec(
        name="machines",
        alias="m",
        callback=machines_cmd,
        help_text="List available machine types with CPU, RAM, and storage specs for a repo or selected codespace.",
        short_help="List machine specs",
        passes_extra_args=False,
    ),
    CommandSpec(
        name="create",
        alias="c",
        callback=create,
        help_text="Create a codespace. If --repo is supplied and --machine is omitted, choose a machine with CPU/RAM/storage preview.",
        short_help="Create codespace",
        passes_extra_args=False,
    ),
    CommandSpec(name="ssh", alias="s", callback=ssh, help_text="SSH into a selected codespace. Extra args after the command are passed to ssh.", short_help="SSH into codespace", passes_extra_args=True),
    CommandSpec(name="exec", alias="x", callback=exec_cmd, help_text="Run a remote command through an interactive Bash login shell in a selected codespace.", short_help="Execute remote command", passes_extra_args=False),
    CommandSpec(name="run-script", alias="r", callback=run_script, help_text="Pipe a local script into a selected codespace over gh codespace ssh.", short_help="Run local script remotely", passes_extra_args=True),
    CommandSpec(name="stop", alias="t", callback=stop, help_text="Stop one or more selected codespaces.", short_help="Stop codespaces", passes_extra_args=False),
    CommandSpec(name="delete", alias="d", callback=delete, help_text="Delete selected codespaces, all matching codespaces, or codespaces older than N days.", short_help="Delete codespaces", passes_extra_args=False),
    CommandSpec(name="upload", alias="u", callback=upload, help_text="Upload local files or directories to a selected codespace using gh codespace cp.", short_help="Upload to codespace", passes_extra_args=False),
    CommandSpec(name="download", alias="w", callback=download, help_text="Download remote files or directories from a selected codespace using gh codespace cp.", short_help="Download from codespace", passes_extra_args=False),
    CommandSpec(name="view", alias="v", callback=view, help_text="View full JSON details for a selected codespace.", short_help="View codespace details", passes_extra_args=False),
    CommandSpec(name="code", alias="o", callback=code, help_text="Open a selected codespace in VS Code desktop or web.", short_help="Open in VS Code", passes_extra_args=False),
    CommandSpec(name="jupyter", alias="j", callback=jupyter, help_text="Open a selected codespace in JupyterLab.", short_help="Open JupyterLab", passes_extra_args=False),
    CommandSpec(name="logs", alias="g", callback=logs, help_text="Show or follow logs for a selected codespace.", short_help="Show logs", passes_extra_args=False),
    CommandSpec(name="ports", alias="p", callback=ports, help_text="List forwarded ports for a selected codespace.", short_help="List ports", passes_extra_args=False),
    CommandSpec(name="rebuild", alias="b", callback=rebuild, help_text="Rebuild a selected codespace.", short_help="Rebuild codespace", passes_extra_args=False),
    CommandSpec(
        name="edit",
        alias="e",
        callback=edit,
        help_text="Edit a selected codespace display name or machine type. If no edit option is supplied, choose a machine with specs preview.",
        short_help="Edit codespace",
        passes_extra_args=False,
    ),
    CommandSpec(name="config", alias="k", callback=config_cmd, help_text="Print or write OpenSSH config for a selected codespace.", short_help="SSH config", passes_extra_args=False),
    CommandSpec(
        name="quota",
        alias="q",
        callback=quota_cmd,
        help_text="Show Codespaces compute and storage used in a month against the plan's free included quota.",
        short_help="Free quota usage",
        passes_extra_args=False,
    ),
)

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Convenient GitHub Codespaces CLI over gh.",
    context_settings={"help_option_names": ["-h", "--help"]},
)


@app.callback()
def select_account(
    ctx: typer.Context,
    account: Annotated[str | None, typer.Option("--account", "-a", metavar="USER", help="Use a saved github.com login only for this command.")] = None,
) -> None:
    if account is None:
        return
    if not account.strip():
        abort("--account requires a GitHub username.", 2)
    try:
        env = account_token_env(account=account)
    except GhcError as error:
        abort(str(error), 127 if "not found on PATH" in str(error) else 1)
    ctx.with_resource(GH_ENV.set(env))


def register_commands() -> None:
    for spec in COMMAND_SPECS:
        context_settings = EXTRA_ARGS_CONTEXT_SETTINGS if spec.passes_extra_args else None
        app.command(spec.name, help=spec.help_text, short_help=f"<{spec.alias}> {spec.short_help}", context_settings=context_settings)(spec.callback)
        app.command(spec.alias, hidden=True, help=f"Alias for {spec.name}.", context_settings=context_settings)(spec.callback)


register_commands()


def main() -> None:
    app()


if __name__ == "__main__":
    main()
