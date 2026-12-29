"""
Core archiving logic for the File Archiver Service.

Handles file discovery, grouping by month, atomic zip operations,
duplicate handling, source cleanup, and retention-based purging.
"""

import glob
import os
import re
import shutil
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta

from db_logger import DbLogger


@dataclass
class ArchiveTask:
    """Configuration for a single archive activity."""
    name: str
    source: str
    destination: str
    file_mask: str
    max_age_days: int
    retention_months: int
    dry_run: bool = False


class Archiver:
    """Performs archive operations for a list of configured tasks."""

    def __init__(self, logger: DbLogger):
        self.logger = logger

    # -- public entry point ---------------------------------------------------

    def run_task(self, task: ArchiveTask):
        """Execute one full archive cycle for a single task."""
        mode_label = "[DRY RUN] " if task.dry_run else ""
        self.logger.info(task.name, f"{mode_label}Starting archive task: source={task.source}, "
                         f"mask={task.file_mask}, max_age={task.max_age_days}d")

        # Validate paths
        if not os.path.isdir(task.source):
            self.logger.error(task.name, f"Source directory does not exist: {task.source}")
            return
        if not task.dry_run:
            os.makedirs(task.destination, exist_ok=True)

        # Phase 1: Discover and filter files
        candidates = self._find_files(task)
        if not candidates:
            self.logger.info(task.name, f"{mode_label}No files eligible for archiving")
            if not task.dry_run:
                self._purge_old_archives(task)
            else:
                self._report_purge_candidates(task)
            return

        # Phase 2: Group by calendar month (YYYYMM)
        month_groups = self._group_by_month(candidates)

        if task.dry_run:
            # Log what would happen without touching anything
            total_files = 0
            for month_key, file_list in month_groups.items():
                archive_filename = f"{task.name}_{month_key}.zip"
                archive_path = os.path.join(task.destination, archive_filename)
                exists = os.path.exists(archive_path)
                action = "Append to" if exists else "Create"
                for filepath in file_list:
                    self.logger.info(
                        task.name,
                        f"[DRY RUN] Would {action.lower()}: {archive_filename}",
                        file_name=filepath,
                        archive_name=archive_filename,
                    )
                self.logger.info(
                    task.name,
                    f"[DRY RUN] {action} archive with {len(file_list)} file(s)",
                    archive_name=archive_filename,
                )
                total_files += len(file_list)
            self.logger.info(
                task.name,
                f"[DRY RUN] Would delete {total_files} source file(s) after archiving",
            )
            self._report_purge_candidates(task)
            self.logger.info(task.name, f"[DRY RUN] Task complete: {total_files} file(s) "
                             f"would be archived")
            return

        # Phase 3: Archive each month group atomically; track files to delete
        files_to_delete: list[str] = []
        for month_key, file_list in month_groups.items():
            archive_filename = f"{task.name}_{month_key}.zip"
            archive_path = os.path.join(task.destination, archive_filename)

            archived = self._atomic_archive(task.name, archive_path,
                                            archive_filename, file_list)
            if archived:
                files_to_delete.extend(file_list)

        # Phase 4: Delete source files only after ALL archiving is complete
        self._delete_sources(task.name, files_to_delete)

        # Phase 5: Purge archives past retention period
        self._purge_old_archives(task)

        self.logger.info(task.name, f"Task complete: {len(files_to_delete)} file(s) archived")

    # -- file discovery -------------------------------------------------------

    def _find_files(self, task: ArchiveTask) -> list[str]:
        """Find files matching the mask that exceed the maximum age."""
        pattern = os.path.join(task.source, task.file_mask)
        cutoff = datetime.now() - timedelta(days=task.max_age_days)
        eligible = []

        for filepath in glob.glob(pattern):
            if not os.path.isfile(filepath):
                continue

            # Skip any of our own temp/old files
            basename = os.path.basename(filepath)
            if basename.endswith((".tmp.zip", ".old.zip")):
                continue

            mod_time = datetime.fromtimestamp(os.path.getmtime(filepath))
            if mod_time < cutoff:
                # Check if file is locked
                if self._is_locked(filepath):
                    self.logger.warning(
                        task.name,
                        f"File is locked, skipping",
                        file_name=filepath,
                    )
                    continue
                eligible.append(filepath)

        return eligible

    @staticmethod
    def _is_locked(filepath: str) -> bool:
        """Check whether a file is locked by another process."""
        try:
            with open(filepath, "rb"):
                return False
        except (IOError, PermissionError):
            return True

    # -- grouping -------------------------------------------------------------

    @staticmethod
    def _group_by_month(files: list[str]) -> dict[str, list[str]]:
        """Group files by YYYYMM based on their modification date."""
        groups: dict[str, list[str]] = {}
        for filepath in files:
            mod_time = datetime.fromtimestamp(os.path.getmtime(filepath))
            month_key = mod_time.strftime("%Y%m")
            groups.setdefault(month_key, []).append(filepath)
        return groups

    # -- atomic archive -------------------------------------------------------

    def _atomic_archive(self, task_name: str, archive_path: str,
                        archive_filename: str, files: list[str]) -> bool:
        """
        Archive files using a temp-file strategy for atomicity.

        Returns True if all files were successfully archived.
        """
        temp_path = archive_path + ".tmp"
        old_path = archive_path + ".old"

        try:
            # Copy existing archive to temp, or start fresh
            if os.path.exists(archive_path):
                shutil.copy2(archive_path, temp_path)
            # (If no existing archive, ZipFile will create temp_path)

            # Append files to the temp archive
            with zipfile.ZipFile(temp_path, "a", zipfile.ZIP_DEFLATED) as zf:
                for filepath in files:
                    arcname = self._unique_arcname(zf, os.path.basename(filepath))
                    try:
                        zf.write(filepath, arcname)
                        self.logger.info(
                            task_name,
                            f"Added to archive",
                            file_name=filepath,
                            archive_name=archive_filename,
                        )
                    except Exception as exc:
                        self.logger.error(
                            task_name,
                            f"Failed to add file to archive: {exc}",
                            file_name=filepath,
                            archive_name=archive_filename,
                        )
                        raise  # Abort this month's archive

            # Verify the temp archive is readable
            with zipfile.ZipFile(temp_path, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    raise zipfile.BadZipFile(
                        f"Integrity check failed on member: {bad}"
                    )

            # Swap: original -> .old, temp -> final
            if os.path.exists(archive_path):
                os.replace(archive_path, old_path)
            os.rename(temp_path, archive_path)

            # Clean up .old
            if os.path.exists(old_path):
                os.remove(old_path)

            return True

        except Exception as exc:
            self.logger.error(
                task_name,
                f"Archive operation failed, rolling back: {exc}",
                archive_name=archive_filename,
            )
            # Clean up temp file on failure
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
            return False

    @staticmethod
    def _unique_arcname(zf: zipfile.ZipFile, name: str) -> str:
        """
        Return a unique name for the archive member.

        If 'report.txt' already exists, returns 'report.txt.1',
        then 'report.txt.2', etc.
        """
        existing = set(zf.namelist())
        if name not in existing:
            return name
        counter = 1
        while f"{name}.{counter}" in existing:
            counter += 1
        return f"{name}.{counter}"

    # -- source cleanup -------------------------------------------------------

    def _delete_sources(self, task_name: str, files: list[str]):
        """Delete source files after successful archiving."""
        for filepath in files:
            try:
                os.remove(filepath)
                self.logger.info(task_name, f"Deleted source file",
                                 file_name=filepath)
            except Exception as exc:
                self.logger.error(task_name,
                                  f"Failed to delete source file: {exc}",
                                  file_name=filepath)

    # -- retention purge ------------------------------------------------------

    @staticmethod
    def _retention_cutoff(retention_months: int) -> str:
        """Return the YYYYMM cutoff string for retention-based purging."""
        now = datetime.now()
        cutoff_year = now.year
        cutoff_month = now.month - retention_months
        while cutoff_month <= 0:
            cutoff_month += 12
            cutoff_year -= 1
        return f"{cutoff_year:04d}{cutoff_month:02d}"

    def _find_purge_candidates(self, task: ArchiveTask) -> list[tuple[str, str]]:
        """Return list of (filepath, basename) for archives past retention."""
        cutoff_str = self._retention_cutoff(task.retention_months)
        candidates = []
        pattern = os.path.join(task.destination, f"{task.name}_*.zip")
        for filepath in glob.glob(pattern):
            basename = os.path.basename(filepath)
            if basename.endswith((".tmp.zip", ".old.zip")):
                continue
            match = re.search(r"_(\d{6})\.zip$", basename)
            if match and match.group(1) < cutoff_str:
                candidates.append((filepath, basename))
        return candidates

    def _purge_old_archives(self, task: ArchiveTask):
        """Delete archive zip files that exceed the retention period."""
        for filepath, basename in self._find_purge_candidates(task):
            try:
                os.remove(filepath)
                self.logger.info(
                    task.name,
                    f"Purged archive past retention ({task.retention_months} months)",
                    archive_name=basename,
                )
            except Exception as exc:
                self.logger.error(
                    task.name,
                    f"Failed to purge archive: {exc}",
                    archive_name=basename,
                )

    def _report_purge_candidates(self, task: ArchiveTask):
        """Log which archives would be purged (dry run)."""
        candidates = self._find_purge_candidates(task)
        if candidates:
            for _, basename in candidates:
                self.logger.info(
                    task.name,
                    f"[DRY RUN] Would purge archive past retention "
                    f"({task.retention_months} months)",
                    archive_name=basename,
                )
        else:
            self.logger.info(task.name, "[DRY RUN] No archives eligible for purging")
