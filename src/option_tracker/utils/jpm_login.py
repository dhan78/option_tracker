"""
JPMorgan Workspace Login Automation Module (Updated for workspace.jpmchase.com)
Handles automated login and ICA client launch for JPM Workspace.
"""
# /// script
# dependencies = [
#   "selenium>=4.34.2"
# ]
# ///
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


@dataclass
class WorkspaceConfig:
    """Configuration settings for JPM workspace."""
    username: str = os.getenv("JPM_USER", "")
    password: str = os.getenv("JPM_PASSWORD", "")
    url: str = "https://workspace.jpmchase.com/"
    download_dir: Path = Path.home() / "Downloads"
    ica_path: Path = Path("/opt/Citrix/ICAClient/wfica.sh")
    app_alt: str = "ENT_CDC2_PRD_14"  # The alt text of the target application icon

    def validate(self) -> None:
        """Validate configuration settings."""
        if not self.username or not self.password:
            raise ValueError("JPM_USER and JPM_PASSWORD environment variables required")
        if not self.ica_path.exists():
            raise FileNotFoundError(f"ICA client not found at {self.ica_path}")


class WorkspaceAutomation:
    """Automates JPMorgan Workspace login and ICA client launch."""

    # Updated locators for the new workspace.jpmchase.com flow
    LOCATORS = {
        "username": (By.ID, "userNameInput"),
        "password": (By.ID, "usernamePagePassword"),
        "passcode": (By.ID, "passcodeInput"),
        "detect_receiver": (By.ID, "protocolhandler-welcome-installButton"),
        "already_installed": (By.ID, "protocolhandler-detect-alreadyInstalledLink"),
        # Target application icon
        "app_icon": (By.CSS_SELECTOR, 'img.storeapp-icon[alt="ENT_CDC2_PRD_14"]'),
    }

    def __init__(self, config: WorkspaceConfig, passcode: str):
        self.config = config
        self.passcode = passcode
        self.driver: Optional[webdriver.Firefox] = None
        self.config.validate()

    def _log(self, message: str) -> None:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}")

    def _wait_for(self, locator: tuple, timeout: int = 20) -> WebElement:
        """Wait until the element is clickable and return it."""
        return WebDriverWait(self.driver, timeout).until(
            EC.element_to_be_clickable(locator)
        )

    def _clean_ica_files(self) -> None:
        """Remove existing ICA files from download directory."""
        for ica_file in self.config.download_dir.glob("*.ica"):
            ica_file.unlink(missing_ok=True)
            self._log(f"Removed old ICA file: {ica_file}")

    def _wait_for_download(self, timeout: int = 60) -> Path:
        """Wait for a new .ica file to appear."""
        self._log("Waiting for ICA file download...")
        start = time.time()
        while time.time() - start < timeout:
            ica_files = list(self.config.download_dir.glob("*.ica"))
            if ica_files:
                ica_file = ica_files[0]
                self._log(f"Found ICA file: {ica_file}")
                return ica_file
            time.sleep(1)
        raise TimeoutError("Timed out waiting for ICA file download.")

    def _login(self) -> None:
        """Perform the new multi-page login flow."""
        self._log("Starting login sequence...")

        # 1. Username
        username_field = self._wait_for(self.LOCATORS["username"])
        username_field.clear()
        username_field.send_keys(self.config.username)
        username_field.send_keys(Keys.ENTER)  # triggers paginationManager.validateAndNext()
        self._log("Username entered")

        # 2. Password
        password_field = self._wait_for(self.LOCATORS["password"])
        password_field.clear()
        password_field.send_keys(self.config.password)
        password_field.send_keys(Keys.ENTER)  # triggers submitSignIn()
        self._log("Password entered")

        # 3. Passcode / Token
        passcode_field = self._wait_for(self.LOCATORS["passcode"])
        passcode_field.clear()
        passcode_field.send_keys(self.passcode)
        passcode_field.send_keys(Keys.ENTER)
        self._log("Passcode entered – login submitted")

    def _setup_protocol_handler_and_launch(self) -> None:
        """Handle Citrix protocol detection and open the target application."""
        self._log("Setting up protocol handler...")

        # Click "Detect Workspace App"
        try:
            self._wait_for(self.LOCATORS["detect_receiver"], timeout=10).click()
            self._log("Clicked 'Detect Workspace App'")
        except Exception:
            self._log("'Detect Workspace App' button not found – continuing")

        # Click "Already installed"
        try:
            self._wait_for(self.LOCATORS["already_installed"], timeout=10).click()
            self._log("Clicked 'Already installed'")
        except Exception:
            self._log("'Already installed' link not found – continuing")

        # Click the target application icon
        self._log(f"Looking for application with alt='{self.config.app_alt}'...")
        app_icon = self._wait_for(self.LOCATORS["app_icon"], timeout=25)

        try:
            app_icon.click()
        except Exception:
            self._log("Native click intercepted – using JavaScript click")
            self.driver.execute_script("arguments[0].click();", app_icon)

        self._log("Application icon clicked")

    def _start_ica_client(self, ica_file: Path) -> None:
        """Launch the local Citrix ICA client."""
        self._log(f"Launching ICA client with: {ica_file}")
        subprocess.Popen(
            [str(self.config.ica_path), str(ica_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _setup_driver_and_run(self) -> None:
        """Main browser automation sequence."""
        options = Options()
        # options.add_argument("-headless")  # uncomment if you want headless

        with webdriver.Firefox(options=options) as driver:
            self.driver = driver
            driver.get(self.config.url)
            self._log(f"Navigated to {self.config.url}")

            self._login()
            self._setup_protocol_handler_and_launch()

            ica_file = self._wait_for_download()
            self._start_ica_client(ica_file)

            self._log("Automation sequence finished – browser will close")

    def run(self) -> None:
        """Entry point for the full automation."""
        self._log("Starting JPM Workspace automation...")
        try:
            self._clean_ica_files()
            self._setup_driver_and_run()
            self._log("Workspace automation completed successfully")
        except Exception as e:
            self._log(f"Error during automation: {e}")
            raise


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: python jpm_login.py <passcode>")
        sys.exit(1)

    try:
        config = WorkspaceConfig()
        automation = WorkspaceAutomation(config, sys.argv[1])
        automation.run()
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
    