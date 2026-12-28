#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.13"
# dependencies = [
#   "pillow",
#   "typer",
#   "zxing-cpp",
# ]
# ///

import base64
from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
from types import FrameType
from typing import Annotated, Final, Literal, NoReturn, TypeAlias
from urllib.request import urlopen

from PIL import Image
import typer
import zxingcpp  # pyright: ignore[reportMissingImports]

RelayName: TypeAlias = Literal["s1", "gcp"]

SCRIPTS_GITHUB_USER: Final[str] = "thisismygitrepo"
PUBLIC_KEY_PATTERN: Final[re.Pattern[str]] = re.compile(r"\b(?:ssh-|ecdsa-|sk-)[A-Za-z0-9@.-]+ [A-Za-z0-9+/]{40,}={0,2}")
STORY_RELAY_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s(?:-r|--relay) (s1|gcp)\b")
GUEST_STATE_DIR: Final[Path] = Path.home().joinpath(".local", "state", "upterm-guest")

UPTERM_VERSION: Final[str] = "v0.41.1"
RELEASE_BASE_URL: Final[str] = f"https://github.com/owenthereal/upterm/releases/download/{UPTERM_VERSION}"
DOWNLOAD_TIMEOUT_SECONDS: Final[int] = 60

S1_AUTHORIZED_HOSTS: Final[Path] = Path.home().joinpath(".config", "uptermd", "authorized_hosts")
S1_OWNER_PUBKEY: Final[Path] = Path.home().joinpath(".ssh", "id_ed25519.pub")
S1_RELAY_HOST_PUBKEY: Final[Path] = Path.home().joinpath(".local", "state", "uptermd", "host_ed25519.pub")
S1_NODE_B64: Final[str] = "MTI3LjAuMC4xOjEyMTQx"
S1_SSH_PORT: Final[int] = 12141

GCP_SSH_ALIAS: Final[str] = "gcp"
GCP_AUTHORIZED_HOSTS: Final[str] = "/etc/uptermd/authorized_hosts"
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
class HostInvite:
    public_key: str
    relay: RelayName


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
    help="Reach a terminal shared with upterm_host.py. Agents: `open` it, use the ssh commands it prints, then `close` it.",
    context_settings={"help_option_names": ["-h", "--help"]},
)


def abort(message: str, code: int) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=code)


def run_checked(cmd: list[str]) -> str:
    result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        abort(f"{cmd[0]} failed: {detail}", result.returncode)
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


def read_invite(story_or_image: str, relay: RelayName | None) -> HostInvite:
    story = story_or_image if PUBLIC_KEY_PATTERN.search(story_or_image) else decode_qr_image(image_path=Path(story_or_image).expanduser())
    key_match = PUBLIC_KEY_PATTERN.search(story)
    if key_match is None:
        abort(f"No SSH public key in: {story!r}", 1)
    if relay is not None:
        return HostInvite(public_key=key_match.group(), relay=relay)
    relay_match = STORY_RELAY_PATTERN.search(story)
    return HostInvite(public_key=key_match.group(), relay="gcp" if relay_match is not None and relay_match.group(1) == "gcp" else "s1")


def key_fingerprint(public_key: str) -> str:
    digest = hashlib.sha256(base64.b64decode(public_key.split()[1])).digest()
    return f"SHA256:{base64.b64encode(digest).decode('ascii').rstrip('=')}"


def exit_on_signal(signal_number: int, _frame: FrameType | None) -> NoReturn:
    raise SystemExit(128 + signal_number)


def require_relay_access(relay: RelayName) -> None:
    if relay == "s1" and not S1_RELAY_HOST_PUBKEY.is_file():
        abort("The s1 relay runs on s1, not on this machine. Run the same command there, for example through `ssh s1`.", 1)


def guest_command(*args: str) -> str:
    return shlex.join(["devops", "scripts", "run", "-g", SCRIPTS_GITHUB_USER, "upterm_guest", *args])


def s1_local_known_host_line() -> str:
    parts = S1_RELAY_HOST_PUBKEY.read_text(encoding="utf-8").strip().split()
    return f"[127.0.0.1]:{S1_SSH_PORT} {parts[0]} {parts[1]}"


def owner_public_key() -> str:
    return S1_OWNER_PUBKEY.read_text(encoding="utf-8").strip()


def rewrite_authorized_hosts(relay: RelayName, wanted: list[str], dropped: list[str] | None) -> list[str]:
    match relay:
        case "s1":
            shell, sudo, systemctl, hosts_file = ["sh", "-c"], "", "systemctl --user", str(S1_AUTHORIZED_HOSTS)
        case "gcp":
            shell, sudo, systemctl, hosts_file = ["ssh", "-o", "BatchMode=yes", GCP_SSH_ALIAS], "sudo ", "sudo systemctl", GCP_AUTHORIZED_HOSTS
    if dropped is None:
        others = "true"
    else:
        others = f"{sudo}grep -vF {' '.join(f'-e {shlex.quote(key)}' for key in dropped)} {shlex.quote(hosts_file)} || true"
    script = f"""set -e
others=$({others})
printf '%s\\n' {shlex.join(wanted)} "$others" | grep . | {sudo}tee {shlex.quote(hosts_file)}
{systemctl} reset-failed uptermd.service
{systemctl} restart uptermd.service"""
    return run_checked([*shell, script]).splitlines()


def authorize_on_relay(invite: HostInvite) -> None:
    rewrite_authorized_hosts(relay=invite.relay, wanted=[invite.public_key], dropped=[invite.public_key])
    if invite.relay == "s1":
        run_checked(["systemctl", "--user", "start", "cf-tunnel@upterm.service"])


def revoke_on_relay(relay: RelayName, public_key: str | None) -> None:
    owner_key = owner_public_key()
    accepted = rewrite_authorized_hosts(relay=relay, wanted=[owner_key], dropped=None if public_key is None else [public_key, owner_key])
    if relay == "s1" and accepted == [owner_key]:
        run_checked(["systemctl", "--user", "stop", "cf-tunnel@upterm.service"])


def find_bound_session_id(log_lines: Iterable[str], fingerprint: str) -> str | None:
    last_granted = ""
    for line in log_lines:
        if '"access granted"' not in line and '"attempt to bind"' not in line:
            continue
        record: dict[str, object] = json.loads(line)
        if record["msg"] == "access granted":
            last_granted = str(record["fingerprint"])
        elif last_granted == fingerprint:
            return str(record["tunnel-host"])
    return None


def wait_for_bound_session(invite: HostInvite, timeout_seconds: int) -> BoundSession:
    follow = "journalctl {scope} _SYSTEMD_INVOCATION_ID=$(systemctl {scope} show -p InvocationID --value uptermd.service) --no-tail -f -o cat"
    match invite.relay:
        case "s1":
            cmd = ["sh", "-c", f"exec {follow.format(scope='--user')}"]
        case "gcp":
            cmd = ["ssh", "-o", "BatchMode=yes", GCP_SSH_ALIAS, f"exec {follow.format(scope='--system')}"]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    timer = threading.Timer(float(timeout_seconds), proc.terminate)
    timer.start()
    try:
        assert proc.stdout is not None
        session_id = find_bound_session_id(log_lines=proc.stdout, fingerprint=key_fingerprint(public_key=invite.public_key))
    finally:
        timer.cancel()
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    if session_id is None:
        abort(f"The host did not reach {invite.relay} within {timeout_seconds}s. Check that upterm_host.py is still running there, then retry.", 1)
    match invite.relay:
        case "s1":
            return BoundSession(
                session_id=session_id,
                ssh_user=f"{session_id}:{S1_NODE_B64}",
                ssh_host="127.0.0.1",
                ssh_port=S1_SSH_PORT,
                known_host_line=s1_local_known_host_line(),
            )
        case "gcp":
            return BoundSession(
                session_id=session_id,
                ssh_user=f"{session_id}:{GCP_NODE_B64}",
                ssh_host=GCP_PUBLIC_HOST,
                ssh_port=GCP_SSH_PORT,
                known_host_line=GCP_KNOWN_HOST_LINE,
            )


def admit_host(invite: HostInvite, wait_seconds: int) -> BoundSession:
    require_relay_access(relay=invite.relay)
    typer.echo(f"Letting this one-time key onto {invite.relay}: {invite.public_key}")
    try:
        authorize_on_relay(invite=invite)
        typer.echo(f"Waiting up to {wait_seconds}s for the host to connect...")
        return wait_for_bound_session(invite=invite, timeout_seconds=wait_seconds)
    except BaseException:
        revoke_on_relay(relay=invite.relay, public_key=invite.public_key)
        typer.echo("Removed the one-time key again.", err=True)
        raise


def ssh_command(session: BoundSession, known_hosts: Path) -> list[str]:
    return [
        "ssh",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-p",
        str(session.ssh_port),
        f"{session.ssh_user}@{session.ssh_host}",
    ]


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


@app.callback()
def clean_up_when_stopped() -> None:
    for signal_name in ("SIGHUP", "SIGTERM"):
        if signal_name in signal.Signals.__members__:
            signal.signal(signal.Signals[signal_name], exit_on_signal)


@app.command()
def decode(
    qr_image: Annotated[Path, typer.Argument(help="Image of the QR code that upterm_host.py shows.")],
) -> None:
    typer.echo(decode_qr_image(image_path=qr_image))


@app.command("open")
def open_session(
    story_or_image: Annotated[str, typer.Argument(help="The host's one-time public key, the text of its QR code, or an image of it.")],
    relay: Annotated[RelayName | None, typer.Option("--relay", "-r", help="Relay the host uses. Defaults to the one its text names, else s1.")] = None,
    wait_seconds: Annotated[int, typer.Option("--wait-seconds", "-w", help="Seconds to wait for the host to connect.")] = 60,
) -> None:
    """Let the host in, print how to use its terminal, and leave it open until `close`."""
    invite = read_invite(story_or_image=story_or_image, relay=relay)
    session = admit_host(invite=invite, wait_seconds=wait_seconds)
    known_hosts = GUEST_STATE_DIR.joinpath(f"known_hosts_{invite.relay}")
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    known_hosts.write_text(f"{session.known_host_line}\n", encoding="utf-8")
    ssh = shlex.join(ssh_command(session=session, known_hosts=known_hosts))
    typer.echo(f"""
The shared terminal is open. Session: {session.session_id}

Type in the shared terminal (the person there sees it). Commands are sent as keystrokes and the screen comes back:
  (echo 'hostname'; sleep 2) | {ssh} -tt
For longer work, run the same ssh with -tt and no pipe inside a tmux pane.

Run a command outside the shared terminal and get clean output and its exit code:
  {ssh} 'hostname'
If that hangs, the person has to approve it: they press Enter, then ~a. Until then use the shared terminal.

When the work is finished, close it:
  {guest_command("close", invite.public_key, "-r", invite.relay)}""")


@app.command()
def close(
    story_or_image: Annotated[str | None, typer.Argument(help="The key, text or image given to `open`. Omit to remove every one-time key.")] = None,
    relay: Annotated[RelayName | None, typer.Option("--relay", "-r", help="Relay to close. Defaults to the one the text names, else s1.")] = None,
) -> None:
    """Remove a host's one-time key from the relay, which cuts off its session."""
    if story_or_image is None:
        closed_relay: RelayName = relay if relay is not None else "s1"
        public_key = None
    else:
        invite = read_invite(story_or_image=story_or_image, relay=relay)
        closed_relay = invite.relay
        public_key = invite.public_key
    require_relay_access(relay=closed_relay)
    revoke_on_relay(relay=closed_relay, public_key=public_key)
    typer.echo(f"Closed. {closed_relay} no longer accepts {'any one-time key' if public_key is None else 'that one-time key'}.")


@app.command()
def connect(
    story_or_image: Annotated[str, typer.Argument(help="The host's one-time public key, the text of its QR code, or an image of it.")],
    relay: Annotated[RelayName | None, typer.Option("--relay", "-r", help="Relay the host uses. Defaults to the one its text names, else s1.")] = None,
    wait_seconds: Annotated[int, typer.Option("--wait-seconds", "-w", help="Seconds to wait for the host to connect.")] = 60,
    exec_command: Annotated[str | None, typer.Option("--exec", "-x", help="Run one command instead of opening the shared terminal.")] = None,
) -> None:
    """Join the shared terminal from this one, and close it on exit."""
    if exec_command is None and not sys.stdin.isatty():
        abort("`connect` needs a terminal. Without one, use `open`.", 1)
    invite = read_invite(story_or_image=story_or_image, relay=relay)
    session = admit_host(invite=invite, wait_seconds=wait_seconds)
    try:
        with tempfile.TemporaryDirectory(prefix="upterm-guest-") as temp_dir_name:
            known_hosts = Path(temp_dir_name).joinpath("known_hosts")
            known_hosts.write_text(f"{session.known_host_line}\n", encoding="utf-8")
            ssh = ssh_command(session=session, known_hosts=known_hosts)
            returncode = subprocess.run(ssh if exec_command is None else [*ssh, exec_command], check=False).returncode
    finally:
        revoke_on_relay(relay=invite.relay, public_key=invite.public_key)
        typer.echo("Closed the session and removed the one-time key.", err=True)
    raise typer.Exit(code=returncode)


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
