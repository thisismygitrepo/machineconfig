#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.14,<3.16"
# dependencies = [
#   "stackops @ https://github.com/thisismygitrepo/stackops/archive/refs/heads/main.zip",
#   "typer",
# ]
# ///

import typer

from stackops.scripts.python.helpers.helpers_devops import cli_nw


def receive_safe() -> None:
    """Receive a file from my agent into this folder. Photograph the QR code, send the picture to the agent and say which file.

    Nothing in the QR code opens the file. A computer without a GPG key makes a one-time key and deletes it afterwards.
    """
    cli_nw.get_app()(["receive", "--propose", "--encryption", "asymmetric", "--install-dep"], prog_name="devops network")


if __name__ == "__main__":
    typer.run(receive_safe)
