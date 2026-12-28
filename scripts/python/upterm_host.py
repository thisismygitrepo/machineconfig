#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.13"
# dependencies = [
#   "cryptography",
#   "qrcode",
#   "rich",
#   "typer",
# ]
# ///

from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path
import platform
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from types import FrameType
from typing import Annotated, Final, Literal, NoReturn, TypeAlias
from urllib.request import urlopen

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
import qrcode
from qrcode.constants import ERROR_CORRECT_L
from rich.console import Console
import typer

RelayName: TypeAlias = Literal["s1", "gcp"]

UPTERM_VERSION: Final[str] = "v0.41.1"
RELEASE_BASE_URL: Final[str] = f"https://github.com/owenthereal/upterm/releases/download/{UPTERM_VERSION}"
SCRIPTS_GITHUB_USER: Final[str] = "thisismygitrepo"
DEFAULT_AUTHORIZED_USER: Final[str] = f"github:{SCRIPTS_GITHUB_USER}"
DOWNLOAD_TIMEOUT_SECONDS: Final[int] = 60
QR_BORDER_MODULES: Final[int] = 2
SESSION_END_GRACE_SECONDS: Final[float] = 3.0
RELAY_NOT_READY_ERRORS: Final[tuple[str, ...]] = ("Permission denied (publickey)", "dial error")
EXPECTED_WHILE_WAITING: Final[tuple[str, ...]] = ("Permission denied (publickey)", "websocket: bad handshake")

ASSET_SHA256: Final[dict[tuple[str, str], tuple[str, str]]] = {
    ("darwin", "amd64"): ("upterm_darwin_amd64.tar.gz", "fc4b80d3f57b42b4addf5c4b182ea16334d6e1196e988b9ea0ff69a123709b17"),
    ("darwin", "arm64"): ("upterm_darwin_arm64.tar.gz", "47076b7012ec914d403e6c8d91de80732ac8d6dba5e8d62439f1bfcce5f15c86"),
    ("linux", "amd64"): ("upterm_linux_amd64.tar.gz", "3007d4ce09e9f70a390e1b52e5a0b591fc9fa473196ca76d8f72b5f1cd723b31"),
    ("linux", "arm64"): ("upterm_linux_arm64.tar.gz", "25353fd52538acb9b2a5c95f2d9d3caa6df14f50413c2a56f33cded83b9bc1e9"),
    ("windows", "amd64"): ("upterm_windows_amd64.tar.gz", "7d50afedb81aa91cedadf774ec2a9cad949d1081f3a8383c2bb47be4ab11afc6"),
    ("windows", "arm64"): ("upterm_windows_arm64.tar.gz", "a9991e47dc90309e7d76894a9f1ee35f2f727fbafdc603b4ee7042b6dbb55a24"),
}


@dataclass(frozen=True, slots=True)
class RelaySpec:
    server_url: str
    known_hosts_line: str


RELAYS: Final[dict[RelayName, RelaySpec]] = {
    "s1": RelaySpec(
        server_url="wss://upterm.alexsaffar.com",
        known_hosts_line="[upterm.alexsaffar.com]:443 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEg99EGRs3kvcK2c3AXCMFrflSQmL+bNz8yWcUWPouNw",
    ),
    "gcp": RelaySpec(
        server_url="ssh://35.212.207.42:2222",
        known_hosts_line="[35.212.207.42]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN4VCRfMLkuQvTeCxrYxAsIsQVqx3MjtVHmIuvp4TJY5",
    ),
}

app = typer.Typer(
    add_completion=False,
    pretty_exceptions_show_locals=False,
    help="Share this terminal through an Upterm relay. The QR code tells an agent the whole story: scan it and send the text.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
console = Console()


def abort(message: str, code: int) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=code)


def detect_platform_key() -> tuple[str, str]:
    raw_os = platform.system().casefold()
    match raw_os:
        case "darwin" | "linux" | "windows":
            os_name = raw_os
        case _:
            abort(f"Unsupported OS: {platform.system()}", 1)

    raw_arch = platform.machine().casefold()
    match raw_arch:
        case "x86_64" | "amd64":
            arch_name = "amd64"
        case "arm64" | "aarch64":
            arch_name = "arm64"
        case _:
            abort(f"Unsupported architecture: {platform.machine()}", 1)
    return (os_name, arch_name)


def resolve_upterm_binary(work_dir: Path) -> Path:
    binary_name = "upterm.exe" if platform.system().casefold() == "windows" else "upterm"
    installed = shutil.which(binary_name) or str(Path.home().joinpath(".local", "bin", binary_name))
    if Path(installed).is_file():
        reported = subprocess.run([installed, "version"], check=False, capture_output=True, text=True).stdout
        if UPTERM_VERSION.removeprefix("v") in reported.split():
            return Path(installed)

    platform_key = detect_platform_key()
    asset_info = ASSET_SHA256.get(platform_key)
    if asset_info is None:
        abort(f"No prebuilt upterm binary for {platform_key[0]}/{platform_key[1]}", 1)
    asset_name, expected_sha = asset_info
    url = f"{RELEASE_BASE_URL}/{asset_name}"
    console.print(f"[cyan]Downloading {asset_name} ({UPTERM_VERSION})...[/cyan]")
    with urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
        archive_bytes: bytes = response.read()
    actual_sha = hashlib.sha256(archive_bytes).hexdigest()
    if actual_sha != expected_sha:
        abort(f"Checksum mismatch for {asset_name}: expected {expected_sha}, got {actual_sha}", 1)

    extracted_binary = work_dir.joinpath(binary_name)
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.isfile() and Path(member.name).name == binary_name:
                source_file = archive.extractfile(member)
                if source_file is None:
                    break
                extracted_binary.write_bytes(source_file.read())
                if platform_key[0] != "windows":
                    extracted_binary.chmod(0o755)
                return extracted_binary
    abort(f"Archive {asset_name} did not contain {binary_name}.", 1)


def generate_ephemeral_keypair(work_dir: Path) -> tuple[Path, str]:
    private_key = ed25519.Ed25519PrivateKey.generate()
    private_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    )
    private_path = work_dir.joinpath("ephemeral_ed25519")
    private_path.write_bytes(private_bytes)
    if platform.system().casefold() != "windows":
        private_path.chmod(0o600)
    return (private_path, public_bytes.decode("ascii"))


def build_story(public_key: str, relay: RelayName, custom_server: str | None, allow_exec: bool, read_only: bool) -> str:
    if read_only:
        access = "You can watch but not type."
    elif allow_exec:
        access = "You may run commands without asking."
    else:
        access = "Type in the shared terminal; other commands need my OK."
    intro = f"I'm sharing my terminal on {socket.gethostname()} ({platform.system()}) via my Upterm relay. Connect and help me."
    if custom_server is not None:
        return "\n".join(
            [
                intro,
                f"The relay is {custom_server}. Add this one-time public key to the hosts it accepts:",
                public_key,
                "Then ask me for the join link on my screen.",
                access,
            ]
        )
    command = shlex.join(["devops", "scripts", "run", "-g", SCRIPTS_GITHUB_USER, "upterm_guest", "open", public_key, "-r", relay])
    return "\n".join(
        [
            intro,
            "Run on s1:",
            command,
            "It lets in this one-time public key, waits for me, then prints how to use and close the session.",
            access,
            "Then say you're in and ask what I need.",
        ]
    )


def print_story_with_qr(story: str) -> None:
    qr = qrcode.QRCode(border=QR_BORDER_MODULES, error_correction=ERROR_CORRECT_L)
    qr.add_data(story)
    qr.make(fit=True)
    buffer = io.StringIO()
    qr.print_ascii(out=buffer, invert=True)
    qr_lines = buffer.getvalue().rstrip("\n").splitlines()
    typer.echo(f"{story}\n")
    typer.echo("\n".join(qr_lines))
    console.print("[bold]Scan it with your phone and send the text to your agent. It needs no other prompt.[/bold]")
    window = shutil.get_terminal_size()
    needed_columns = len(qr_lines[0])
    needed_lines = len(qr_lines) + 3
    if window.columns < needed_columns or window.lines < needed_lines:
        console.print(f"[yellow]This window is {window.columns}x{window.lines}. Enlarge it to {needed_columns}x{needed_lines} to see the whole QR code.[/yellow]")


def exit_on_signal(signal_number: int, _frame: FrameType | None) -> NoReturn:
    raise SystemExit(128 + signal_number)


def session_record(binary: Path, session_name: str) -> dict[str, object] | None:
    result = subprocess.run([str(binary), "session", "info", session_name, "-o", "json"], check=False, capture_output=True, text=True)
    if result.returncode != 0:
        return None
    record: dict[str, object] = json.loads(result.stdout)
    return record


def settled_session_record(binary: Path, session_name: str) -> dict[str, object] | None:
    deadline = time.monotonic() + SESSION_END_GRACE_SECONDS
    while True:
        record = session_record(binary=binary, session_name=session_name)
        if record is None or record["status"] == "ended" or time.monotonic() >= deadline:
            return record
        time.sleep(0.2)


def host_until_finished(binary: Path, cmd: list[str], session_name: str, error_log: Path, retry_seconds: float, no_retry: bool) -> int:
    shown_error = ""
    while True:
        with error_log.open("wb") as error_stream:
            returncode = subprocess.run(cmd, check=False, stderr=error_stream).returncode
        error = error_log.read_text(encoding="utf-8", errors="replace").strip()
        record = settled_session_record(binary=binary, session_name=session_name)
        if record is not None and record["status"] != "ended":
            console.print(f"[yellow]The session is still running. Return to it: upterm attach {session_name}. End it: upterm session stop {session_name}[/yellow]")
            return returncode
        never_started = record is None or record.get("reason") == "startup_failed"
        relay_not_ready = never_started and any(marker in error for marker in RELAY_NOT_READY_ERRORS)
        if no_retry or not relay_not_ready:
            if error:
                typer.echo(error, err=True)
            return returncode
        if error != shown_error and not any(marker in error for marker in EXPECTED_WHILE_WAITING):
            typer.echo(error, err=True)
            shown_error = error
        time.sleep(retry_seconds)


def build_upterm_command(
    binary: Path,
    session_name: str,
    server_url: str,
    private_key_path: Path,
    known_hosts_path: Path,
    authorized_user: str | None,
    allow_exec: bool,
    read_only: bool,
    command_args: list[str],
) -> list[str]:
    cmd: list[str] = [
        str(binary),
        "host",
        "--name",
        session_name,
        "--server",
        server_url,
        "--private-key",
        str(private_key_path),
        "--known-hosts",
        str(known_hosts_path),
        "--accept",
    ]
    if authorized_user is not None and authorized_user.strip():
        cmd.extend(["--authorized-user", authorized_user.strip()])
    if allow_exec:
        cmd.append("--allow-exec")
    if read_only:
        cmd.append("--read-only")
    if command_args:
        cmd.append("--")
        cmd.extend(command_args)
    return cmd


@app.command()
def host(
    relay: Annotated[RelayName, typer.Option("--relay", "-r", help="Target relay: s1 (wss://upterm.alexsaffar.com) or gcp (ssh://35.212.207.42:2222).")] = "s1",
    server: Annotated[str | None, typer.Option("--server", "-s", help="Override relay URL instead of using --relay.")] = None,
    authorized_user: Annotated[str | None, typer.Option("--authorized-user", "-u", help="Guest GitHub/GitLab user allowed to join. Pass empty string to disable.")] = DEFAULT_AUTHORIZED_USER,
    allow_exec: Annotated[bool, typer.Option("--allow-exec", help="Allow guest ssh exec commands without interactive ~a approval.")] = False,
    read_only: Annotated[bool, typer.Option("--read-only", help="Disallow guest typing, uploads, exec, and port forwarding.")] = False,
    retry_seconds: Annotated[float, typer.Option("--retry-seconds", help="Seconds between retries while waiting for the relay to authorize the key.")] = 2.0,
    no_retry: Annotated[bool, typer.Option("--no-retry", help="Run upterm host once without retrying.")] = False,
    qr_only: Annotated[bool, typer.Option("--qr-only", help="Print the story and its QR code, then exit without starting upterm.")] = False,
    command: Annotated[list[str] | None, typer.Argument(help="Optional command to host instead of the default shell.")] = None,
) -> None:
    relay_spec = RELAYS[relay]
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for signal_name in ("SIGHUP", "SIGTERM"):
        if signal_name in signal.Signals.__members__:
            signal.signal(signal.Signals[signal_name], exit_on_signal)

    with tempfile.TemporaryDirectory(prefix="upterm-ephemeral-") as temp_dir_name:
        work_dir = Path(temp_dir_name)
        private_key_path, public_key = generate_ephemeral_keypair(work_dir=work_dir)
        story = build_story(public_key=public_key, relay=relay, custom_server=server, allow_exec=allow_exec, read_only=read_only)
        if qr_only:
            print_story_with_qr(story=story)
            return

        known_hosts_path = work_dir.joinpath("known_hosts")
        known_hosts_path.write_text(f"{relay_spec.known_hosts_line}\n" if server is None else "", encoding="utf-8")
        upterm_bin = resolve_upterm_binary(work_dir=work_dir)
        session_name = f"shared-{secrets.token_hex(3)}"
        cmd = build_upterm_command(
            binary=upterm_bin,
            session_name=session_name,
            server_url=server if server is not None else relay_spec.server_url,
            private_key_path=private_key_path,
            known_hosts_path=known_hosts_path,
            authorized_user=authorized_user,
            allow_exec=allow_exec,
            read_only=read_only,
            command_args=list(command) if command is not None else [],
        )
        print_story_with_qr(story=story)
        console.print("[cyan]Waiting for the agent to open the relay... (Ctrl+C to cancel)[/cyan]")
        try:
            returncode = host_until_finished(
                binary=upterm_bin,
                cmd=cmd,
                session_name=session_name,
                error_log=work_dir.joinpath("upterm_errors.log"),
                retry_seconds=retry_seconds,
                no_retry=no_retry,
            )
        except (KeyboardInterrupt, SystemExit) as interruption:
            subprocess.run([str(upterm_bin), "session", "stop", session_name], check=False, capture_output=True)
            if isinstance(interruption, SystemExit):
                raise
            console.print("\n[yellow]Stopped sharing and deleted the one-time key.[/yellow]")
            raise typer.Exit(code=130) from None
    raise typer.Exit(code=returncode)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
