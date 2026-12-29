#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.14,<3.16"
# dependencies = [
#   "stackops @ https://github.com/thisismygitrepo/stackops/archive/refs/heads/main.zip",
#   "typer",
# ]
# ///

from pathlib import Path
from typing import Annotated, Final

import typer

from stackops.scripts.python.helpers.helpers_devops import cli_nw

MY_GITHUB_ACCOUNT: Final[str] = "thisismygitrepo"


def send_safe(path: Annotated[Path, typer.Argument(help="File or folder to send.", exists=True)]) -> None:
    """Send a file from this computer to my agent. Photograph the QR code and send the picture to the agent.

    Only my private GPG key opens the file. This computer gets the public one from my GitHub account.
    """
    cli_nw.get_app()(["send", "--propose", "--github-key", MY_GITHUB_ACCOUNT, "--install-dep", "--", str(path)], prog_name="devops network")


if __name__ == "__main__":
    typer.run(send_safe)
