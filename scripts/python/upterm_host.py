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
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Annotated, Final, Literal, NoReturn, TypeAlias
from urllib.request import urlopen

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
import qrcode
from rich.console import Console
from rich.panel import Panel
import typer

RelayName: TypeAlias = Literal["s1", "gcp"]

UPTERM_VERSION: Final[str] = "v0.41.1"
RELEASE_BASE_URL: Final[str] = f"https://github.com/owenthereal/upterm/releases/download/{UPTERM_VERSION}"
DEFAULT_AUTHORIZED_USER: Final[str] = "github:thisismygitrepo"
DOWNLOAD_TIMEOUT_SECONDS: Final[int] = 60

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
    help="Start a disposable Upterm host session with an ephemeral ED25519 key and terminal QR code.",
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
    found = shutil.which(binary_name)
    if found is not None:
        return Path(found)
    local_bin = Path.home().joinpath(".local", "bin", binary_name)
    if local_bin.is_file():
        return local_bin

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


def generate_ephemeral_keypair(work_dir: Path, label: str) -> tuple[Path, str]:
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
    public_line = f"{public_bytes.decode('ascii')} {label}"
    private_path = work_dir.joinpath("ephemeral_ed25519")
    public_path = work_dir.joinpath("ephemeral_ed25519.pub")
    private_path.write_bytes(private_bytes)
    public_path.write_text(f"{public_line}\n", encoding="utf-8")
    if platform.system().casefold() != "windows":
        private_path.chmod(0o600)
        public_path.chmod(0o644)
    return (private_path, public_line)


def render_qr_ascii(payload: str) -> str:
    qr = qrcode.QRCode(border=2)
    qr.add_data(payload)
    qr.make(fit=True)
    buffer = io.StringIO()
    qr.print_ascii(out=buffer, invert=True)
    return buffer.getvalue().rstrip("\n")


def build_upterm_command(
    binary: Path,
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
    qr_only: Annotated[bool, typer.Option("--qr-only", help="Generate and print the disposable public key QR and exit without starting upterm.")] = False,
    command: Annotated[list[str] | None, typer.Argument(help="Optional command to host instead of the default shell.")] = None,
) -> None:
    relay_spec = RELAYS[relay]
    target_server = server if server is not None else relay_spec.server_url
    host_label = f"ephemeral-{socket.gethostname()}"

    with tempfile.TemporaryDirectory(prefix="upterm-ephemeral-") as temp_dir_name:
        work_dir = Path(temp_dir_name)
        private_key_path, public_line = generate_ephemeral_keypair(work_dir=work_dir, label=host_label)
        known_hosts_path = work_dir.joinpath("known_hosts")
        known_hosts_content = f"{relay_spec.known_hosts_line}\n" if server is None else ""
        known_hosts_path.write_text(known_hosts_content, encoding="utf-8")

        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        qr_text = render_qr_ascii(payload=public_line)
        typer.echo(qr_text)
        typer.echo(public_line)
        console.print(
            Panel.fit(
                f"[dim]Relay: {target_server} | Private key stays in temp dir and is deleted on exit.[/dim]",
                title="Scan QR or copy PUBLIC key above to guest / s1",
            )
        )
        if qr_only:
            return

        upterm_bin = resolve_upterm_binary(work_dir=work_dir)
        cmd = build_upterm_command(
            binary=upterm_bin,
            server_url=target_server,
            private_key_path=private_key_path,
            known_hosts_path=known_hosts_path,
            authorized_user=authorized_user,
            allow_exec=allow_exec,
            read_only=read_only,
            command_args=list(command) if command is not None else [],
        )
        console.print("[cyan]Waiting for relay authorization... (Ctrl+C to cancel)[/cyan]")
        try:
            while True:
                result = subprocess.run(cmd, check=False, env=os.environ.copy())
                if result.returncode == 0 or no_retry:
                    raise typer.Exit(code=result.returncode)
                time.sleep(retry_seconds)
        except KeyboardInterrupt:
            console.print("\n[yellow]Stopped and cleaned up ephemeral key.[/yellow]")
            raise typer.Exit(code=130) from None


def main() -> None:
    app()


if __name__ == "__main__":
    main()
