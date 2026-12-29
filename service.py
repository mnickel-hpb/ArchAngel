"""
File Archiver Windows Service.

A configurable Windows service that periodically archives files from
monitored directories into monthly zip files, with database logging
and automatic retention-based purging.

Usage:
    python service.py install     Install the service
    python service.py start       Start the service
    python service.py stop        Stop the service
    python service.py remove      Uninstall the service
    python service.py debug       Run interactively for debugging
"""

import os
import sys
import tomllib

import servicemanager
import win32event
import win32service
import win32serviceutil

from archiver import Archiver, ArchiveTask
from db_logger import DbLogger


# Default config location — override via SERVICE_CONFIG_PATH environment variable
# or by placing config.toml alongside this script.
DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.toml")


def load_config(path: str) -> dict:
    """Load and return the TOML configuration."""
    with open(path, "rb") as f:
        return tomllib.load(f)


class FileArchiverService(win32serviceutil.ServiceFramework):
    """Windows service that runs file archiving on a configured schedule."""

    _svc_name_ = "FileArchiverSvc"
    _svc_display_name_ = "File Archiver Service"
    _svc_description_ = (
        "Periodically archives files from configured directories into "
        "monthly zip files with retention-based purging."
    )

    def __init__(self, args):
        win32serviceutil.ServiceFramework.__init__(self, args)
        self.stop_event = win32event.CreateEvent(None, 0, 0, None)
        self.config_path = os.environ.get("FILE_ARCHIVER_CONFIG", DEFAULT_CONFIG)
        self.logger = None

    def SvcStop(self):
        """Handle service stop request."""
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.stop_event)

    def SvcDoRun(self):
        """Main service entry point."""
        servicemanager.LogMsg(
            servicemanager.EVENTLOG_INFORMATION_TYPE,
            servicemanager.PYS_SERVICE_STARTED,
            (self._svc_name_, ""),
        )
        self._main_loop()

    def _main_loop(self):
        """Core service loop: load config, process tasks, sleep, repeat."""
        try:
            config = load_config(self.config_path)
        except Exception as exc:
            servicemanager.LogErrorMsg(
                f"FileArchiverSvc: Failed to load config from "
                f"{self.config_path}: {exc}"
            )
            return

        # Initialize database logger
        db_cfg = config.get("database", {})
        self.logger = DbLogger(
            connection_string=db_cfg.get("connection_string", ""),
            table_name=db_cfg.get("table_name", "archive_log"),
        )

        interval_minutes = config.get("service", {}).get("interval_minutes", 30)
        interval_ms = interval_minutes * 60 * 1000

        self.logger.info(None, f"Service started. Interval: {interval_minutes} min, "
                         f"Config: {self.config_path}")

        archiver = Archiver(self.logger)

        while True:
            # Reload config each cycle so changes take effect without restart
            try:
                config = load_config(self.config_path)
                interval_minutes = config.get("service", {}).get("interval_minutes", 30)
                interval_ms = interval_minutes * 60 * 1000
            except Exception as exc:
                self.logger.error(None, f"Failed to reload config, using previous: {exc}")

            # Process each archive task
            tasks = config.get("archive", [])
            for task_cfg in tasks:
                try:
                    task = ArchiveTask(
                        name=task_cfg["name"],
                        source=task_cfg["source"],
                        destination=task_cfg["destination"],
                        file_mask=task_cfg.get("file_mask", "*.*"),
                        max_age_days=task_cfg["max_age_days"],
                        retention_months=task_cfg["retention_months"],
                        dry_run=task_cfg.get("dry_run", False),
                    )
                    archiver.run_task(task)
                except KeyError as exc:
                    self.logger.error(
                        task_cfg.get("name", "UNKNOWN"),
                        f"Missing required config field: {exc}",
                    )
                except Exception as exc:
                    self.logger.error(
                        task_cfg.get("name", "UNKNOWN"),
                        f"Unhandled error during task execution: {exc}",
                    )

            # Wait for the configured interval, or until stop is signalled
            result = win32event.WaitForSingleObject(self.stop_event, interval_ms)
            if result == win32event.WAIT_OBJECT_0:
                # Stop event was signalled
                break

        self.logger.info(None, "Service stopped")
        self.logger.close()


if __name__ == "__main__":
    if len(sys.argv) == 1:
        # Launched by the Windows SCM
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(FileArchiverService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        # Command-line management (install, start, stop, remove, debug)
        win32serviceutil.HandleCommandLine(FileArchiverService)
