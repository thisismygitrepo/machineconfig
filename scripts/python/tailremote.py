import platform
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Final

from stackops.utils.installer_utils.directory_bundle_install import link_unix_binary
from stackops.utils.installer_utils.installer_class import Installer
from stackops.utils.installer_utils.installer_helper import install_dmg_package
from stackops.utils.installer_utils.installer_main_protocol import InstallerPythonScriptMain
from stackops.utils.path_core import delete_path
from stackops.utils.schemas.installer.installer_types import InstallerData, InstallerFileNamePatterns


TAILREMOTE_RELEASE_FILE_NAME_PATTERN: Final[InstallerFileNamePatterns] = {
    "amd64": {
        "linux": None,
        "darwin": None,
        "windows": "TailRemote-windows-x64-setup.exe",
    },
    "arm64": {
        "linux": None,
        "darwin": "TailRemote-arm64.dmg",
        "windows": None,
    },
}
MACOS_TAILREMOTE_CLI_PATH: Final[Path] = Path("/Applications/TailRemote.app/Contents/MacOS/TailRemote")


def main(installer_data: InstallerData, version: str | None, update: bool) -> None:
    _ = update
    release_installer_data = InstallerData(
        appName=installer_data["appName"],
        license=installer_data["license"],
        repoURL=installer_data["repoURL"],
        doc=installer_data["doc"],
        categoryLabels=installer_data["categoryLabels"],
        fileNamePattern=TAILREMOTE_RELEASE_FILE_NAME_PATTERN,
    )
    match platform.system():
        case "Darwin":
            downloaded_dmg, resolved_version = Installer(installer_data=release_installer_data).binary_download(version=version)
            if not downloaded_dmg.is_file():
                raise FileNotFoundError(f"""Expected TailRemote macOS DMG to be a file, got: {downloaded_dmg}""")
            try:
                install_dmg_package(downloaded=downloaded_dmg)
            finally:
                delete_path(downloaded_dmg, verbose=False)
            link_unix_binary(target=MACOS_TAILREMOTE_CLI_PATH, link_name="tailremote")
            print(f"""✅ Installed TailRemote {resolved_version} at /Applications/TailRemote.app""")
        case "Windows":
            setup_executable, resolved_version = Installer(installer_data=release_installer_data).binary_download(version=version)
            if not setup_executable.is_file():
                raise FileNotFoundError(f"""Expected TailRemote Windows installer to be a file, got: {setup_executable}""")
            try:
                subprocess.run([str(setup_executable), "/VERYSILENT"], text=True, check=True)
            finally:
                delete_path(setup_executable, verbose=False)
            print(f"""✅ Installed TailRemote {resolved_version} via Windows setup""")
        case operating_system:
            raise NotImplementedError(f"""TailRemote installer script is not supported on {operating_system}.""")


if __name__ == "__main__":
    if TYPE_CHECKING:
        _main_protocol_check: InstallerPythonScriptMain = main
