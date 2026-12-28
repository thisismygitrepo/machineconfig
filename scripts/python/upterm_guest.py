#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.13"
# dependencies = [
#   "pillow",
#   "rich",
#   "typer",
#   "zxing-cpp",
# ]
# ///

from dataclasses import dataclass
import hashlib
import io
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
from typing import Annotated, Final, Literal, NoReturn, TypeAlias
from urllib.request import urlopen

from PIL import Image
from rich.console import Console
import typer
import zxingcpp  # pyright: ignore[reportMissingImports]

RelayName: TypeAlias = Literal["s1", "gcp"]

UPTERM_VERSION: Final[str] = "v0.41.1"
RELEASE_BASE_URL: Final[str] = f"https://github.com/owenthereal/upterm/releases/download/{UPTERM_VERSION}"
DOWNLOAD_TIMEOUT_SECONDS: Final[int] = 60

S1_AUTHORIZED_HOSTS: Final[Path] = Path.home().joinpath(".config", "uptermd", "authorized_hosts")
S1_OWNER_PUBKEY: Final[Path] = Path.home().joinpath(".ssh", "id_ed25519.pub")
S1_RELAY_HOST_PUBKEY: Final[Path] = Path.home().joinpath(".local", "state", "uptermd", "host_ed25519.pub")
S1_NODE_B64: Final[str] = "MTI3LjAuMC4xOjEyMTQx"
S1_SSH_PORT: Final[int] = 12141

GCP_SSH_ALIAS: Final[str] = "gcp"
GCP_PUBLIC_HOST: Final[str] = "35.212.207.42"
GCP_SSH_PORT: Final[int] = 2222
GCP_NODE_B64: Final[str] = "Wzo6XToyMjIy"
GCP_KNOWN_HOST_LINE: Final[str] = "[35.212.207.42]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN4VCRfMLkuQvTeCxrYxAsIsQVqx3MjtVHmIuvp4TJY5"
S1_PUBLIC_KNOWN_HOST_LINE: Final[str] = "[upterm.alexsaffar.com]:443 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEg99EGRs3kvcK2c3AXCMFrflSQmL+bNz8yWcUWPouNw"

ASSET_SHA256: Final[dict[tuple[str, str], tuple[str, str]]] = {
    ("darwin", "amd64"): ("upterm_darwin_amd64.tar.gz", "fc4b80d3f57b42b4addf5c4b182ea16334d6e1196e988b9ea0ff69a123709b17"),
    ("darwin", "arm64"): ("upterm_darwin_arm64.tar.gz", "47076b7012ec914d403e6c8d91de80732ac8d6dba5e8d62439f1bfcce5f15c86"),
    ("linux", "amd64"): ("upterm_linux_amd64.tar.gz", "3007d4ce09e9f70a390e1b52e5a0b591fc9fa473196ca76d8f72b5f1cd723b31"),
    ("linux", "arm64"): ("upterm_linux_arm64.tar.gz", "25353fd52538acb9b2a5c95f2d9d3caa6df14f50413c2a56f33cded83b9bc1e9"),
    ("windows", "amd64"): ("upterm_windows_amd64.tar.gz", "7d50afedb81aa91cedadf774ec2a9cad949d1081f3a8383c2bb47be4ab11afc6"),
    ("windows", "arm64"): ("upterm_windows_arm64.tar.gz", "a9991e47dc90309e7d76894a9f1ee35f2f727fbafdc603b4ee7042b6dbb55a24"),
}


@dataclass(frozen=True, slots=True)
class BoundSession:
    session_id: str
    ssh_user: str
    ssh_host: str
    ssh_port: int
    known_host_line: str


app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Guest & relay helper: decode host QR public keys, authorize on s1/gcp, capture session ID, and connect.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
console = Console()


def abort(message: str, code: int) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=code)


def run_checked(cmd: list[str]) -> str:
    result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        abort(f"Command failed ({' '.join(cmd)}): {detail}", result.returncode)
    return result.stdout


def decode_qr_image(image_path: Path) -> str:
    if not image_path.is_file():
        abort(f"QR image file not found: {image_path}", 1)
    image = Image.open(image_path)
    barcodes = zxingcpp.read_barcodes(image)
    for barcode in barcodes:
        text = barcode.text.strip()
        if text:
            return text
    abort(f"No QR code found in {image_path}", 1)


def resolve_public_key_input(key_or_image: str) -> str:
    stripped = key_or_image.strip()
    candidate = Path(stripped).expanduser()
    raw_text = decode_qr_image(image_path=candidate) if candidate.is_file() else stripped
    first_line = raw_text.splitlines()[0].strip()
    parts = first_line.split()
    if len(parts) < 2 or not parts[0].startswith(("ssh-", "ecdsa-", "sk-")):
        abort(f"Input is not a valid SSH public key: {first_line!r}", 1)
    return first_line


def s1_local_known_host_line() -> str:
    parts = S1_RELAY_HOST_PUBKEY.read_text(encoding="utf-8").strip().split()
    return f"[127.0.0.1]:{S1_SSH_PORT} {parts[0]} {parts[1]}"


def authorize_on_relay(relay: RelayName, pubkey: str) -> None:
    match relay:
        case "s1":
            existing = S1_AUTHORIZED_HOSTS.read_text(encoding="utf-8").splitlines() if S1_AUTHORIZED_HOSTS.is_file() else []
            if pubkey not in existing:
                S1_AUTHORIZED_HOSTS.write_text("\n".join([*existing, pubkey]) + "\n", encoding="utf-8")
            run_checked(["systemctl", "--user", "restart", "uptermd.service"])
            run_checked(["systemctl", "--user", "start", "cf-tunnel@upterm.service"])
        case "gcp":
            quoted = shlex.quote(pubkey)
            remote_script = (
                f"grep -qxF {quoted} /etc/uptermd/authorized_hosts || "
                f"printf '%s\\n' {quoted} | sudo tee -a /etc/uptermd/authorized_hosts >/dev/null; "
                "sudo systemctl restart uptermd.service"
            )
            run_checked(["ssh", "-o", "BatchMode=yes", GCP_SSH_ALIAS, remote_script])


def revoke_on_relay(relay: RelayName) -> None:
    owner_key = S1_OWNER_PUBKEY.read_text(encoding="utf-8").strip()
    match relay:
        case "s1":
            S1_AUTHORIZED_HOSTS.write_text(f"{owner_key}\n", encoding="utf-8")
            run_checked(["systemctl", "--user", "restart", "uptermd.service"])
            run_checked(["systemctl", "--user", "stop", "cf-tunnel@upterm.service"])
        case "gcp":
            quoted = shlex.quote(owner_key)
            remote_script = (
                f"printf '%s\\n' {quoted} | sudo tee /etc/uptermd/authorized_hosts >/dev/null && "
                "sudo systemctl restart uptermd.service"
            )
            run_checked(["ssh", "-o", "BatchMode=yes", GCP_SSH_ALIAS, remote_script])


def wait_for_bound_session(relay: RelayName, timeout_seconds: int) -> BoundSession:
    import json

    match relay:
        case "s1":
            cmd = ["journalctl", "--user", "-u", "uptermd", "-n", "10", "-f", "-o", "cat"]
        case "gcp":
            cmd = ["ssh", "-o", "BatchMode=yes", GCP_SSH_ALIAS, "journalctl -u uptermd -n 10 -f -o cat"]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    timer = threading.Timer(float(timeout_seconds), proc.terminate)
    timer.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if '"attempt to bind"' not in line:
                continue
            try:
                record: object = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            tunnel_host = record.get("tunnel-host")
            if isinstance(tunnel_host, str) and tunnel_host:
                match relay:
                    case "s1":
                        return BoundSession(
                            session_id=tunnel_host,
                            ssh_user=f"{tunnel_host}:{S1_NODE_B64}",
                            ssh_host="127.0.0.1",
                            ssh_port=S1_SSH_PORT,
                            known_host_line=s1_local_known_host_line(),
                        )
                    case "gcp":
                        return BoundSession(
                            session_id=tunnel_host,
                            ssh_user=f"{tunnel_host}:{GCP_NODE_B64}",
                            ssh_host=GCP_PUBLIC_HOST,
                            ssh_port=GCP_SSH_PORT,
                            known_host_line=GCP_KNOWN_HOST_LINE,
                        )
    finally:
        timer.cancel()
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    abort(f"Timed out after {timeout_seconds}s waiting for host to bind on {relay}.", 1)


def resolve_upterm_binary(work_dir: Path) -> Path:
    binary_name = "upterm.exe" if platform.system().casefold() == "windows" else "upterm"
    found = shutil.which(binary_name)
    if found is not None:
        return Path(found)
    local_bin = Path.home().joinpath(".local", "bin", binary_name)
    if local_bin.is_file():
        return local_bin

    raw_os = platform.system().casefold()
    raw_arch = platform.machine().casefold()
    arch_name = "amd64" if raw_arch in {"x86_64", "amd64"} else "arm64" if raw_arch in {"arm64", "aarch64"} else raw_arch
    asset_info = ASSET_SHA256.get((raw_os, arch_name))
    if asset_info is None:
        abort(f"No prebuilt upterm binary for {raw_os}/{arch_name}", 1)
    asset_name, expected_sha = asset_info
    with urlopen(f"{RELEASE_BASE_URL}/{asset_name}", timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
        archive_bytes: bytes = response.read()
    if hashlib.sha256(archive_bytes).hexdigest() != expected_sha:
        abort(f"Checksum mismatch for {asset_name}", 1)
    extracted = work_dir.joinpath(binary_name)
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.isfile() and Path(member.name).name == binary_name:
                source_file = archive.extractfile(member)
                if source_file is None:
                    break
                extracted.write_bytes(source_file.read())
                if raw_os != "windows":
                    extracted.chmod(0o755)
                return extracted
    abort(f"Archive {asset_name} did not contain {binary_name}.", 1)


@app.command()
def decode(
    qr_image: Annotated[Path, typer.Argument(help="Path to a QR screenshot containing the host's disposable SSH public key.")],
) -> None:
    pubkey = resolve_public_key_input(key_or_image=str(qr_image))
    typer.echo(pubkey)


@app.command()
def revoke(
    relay: Annotated[RelayName, typer.Option("--relay", "-r", help="Relay to reset to owner-only authorized_hosts.")] = "s1",
) -> None:
    revoke_on_relay(relay=relay)
    console.print(f"[green]Revoked disposable keys on {relay} and closed relay exposure.[/green]")


@app.command()
def connect(
    key_or_image: Annotated[str, typer.Argument(help="SSH public key string OR path to a QR screenshot image.")],
    relay: Annotated[RelayName, typer.Option("--relay", "-r", help="Relay where the host is connecting: s1 or gcp.")] = "s1",
    wait_seconds: Annotated[int, typer.Option("--wait-seconds", "-w", help="Seconds to wait for the host to bind its session.")] = 60,
    exec_command: Annotated[str | None, typer.Option("--exec", "-x", help="Optional single command to execute instead of opening an interactive shell.")] = None,
    no_connect: Annotated[bool, typer.Option("--no-connect", help="Authorize and print the bound session SSH command without connecting.")] = False,
    keep_open: Annotated[bool, typer.Option("--keep-open", help="Do not revoke the disposable key or stop cf-tunnel@upterm on exit.")] = False,
) -> None:
    pubkey = resolve_public_key_input(key_or_image=key_or_image)
    console.print(f"[cyan]Authorizing disposable key on {relay}:[/cyan] {pubkey}")
    authorize_on_relay(relay=relay, pubkey=pubkey)
    try:
        console.print(f"[cyan]Waiting up to {wait_seconds}s for host to connect to {relay}...[/cyan]")
        session = wait_for_bound_session(relay=relay, timeout_seconds=wait_seconds)
        console.print(f"[green]Bound session:[/green] {session.session_id}")
        if no_connect:
            typer.echo(f"ssh -p {session.ssh_port} {session.ssh_user}@{session.ssh_host}")
            return
        with tempfile.TemporaryDirectory(prefix="upterm-guest-") as temp_dir_name:
            kh_path = Path(temp_dir_name).joinpath("known_hosts")
            kh_path.write_text(f"{session.known_host_line}\n", encoding="utf-8")
            ssh_cmd = [
                "ssh",
                "-o",
                f"UserKnownHostsFile={kh_path}",
                "-p",
                str(session.ssh_port),
                f"{session.ssh_user}@{session.ssh_host}",
            ]
            if exec_command is not None:
                ssh_cmd.extend(["--", exec_command])
            result = subprocess.run(ssh_cmd, check=False)
            if result.returncode != 0:
                raise typer.Exit(code=result.returncode)
    finally:
        if not keep_open:
            revoke_on_relay(relay=relay)
            console.print(f"[yellow]Revoked disposable key on {relay} and stopped tunnel.[/yellow]")


@app.command()
def join(
    target: Annotated[str, typer.Argument(help="Upterm join URL (e.g. wss://<USER>@upterm.alexsaffar.com or ssh://<USER>@35.212.207.42:2222).")],
    identity: Annotated[Path | None, typer.Option("--identity", "-i", help="Optional SSH private key file.")] = None,
) -> None:
    with tempfile.TemporaryDirectory(prefix="upterm-join-") as temp_dir_name:
        work_dir = Path(temp_dir_name)
        upterm_bin = resolve_upterm_binary(work_dir=work_dir)
        kh_path = work_dir.joinpath("known_hosts")
        kh_path.write_text(f"{S1_PUBLIC_KNOWN_HOST_LINE}\n{GCP_KNOWN_HOST_LINE}\n", encoding="utf-8")
        cmd = [str(upterm_bin), "join", "--known-hosts", str(kh_path)]
        if identity is not None:
            cmd.extend(["-i", str(identity.expanduser())])
        cmd.append(target)
        result = subprocess.run(cmd, check=False)
        raise typer.Exit(code=result.returncode)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
