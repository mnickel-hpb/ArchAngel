# File Archiver Service

A Windows service that periodically archives files from configured directories into monthly zip files, with database logging and automatic retention-based purging.

## Features

- **Configurable archive tasks** — multiple source/destination pairs, each with their own file mask, age threshold, and retention policy
- **Monthly zip archives** — files grouped by modification-date month into `taskname_YYYYMM.zip`
- **Atomic operations** — uses a temp-file strategy so a crash mid-archive never corrupts an existing zip
- **Duplicate handling** — files with names that already exist in the archive get a numeric extension (e.g. `report.txt.1`)
- **Locked file handling** — locked files are skipped and logged; picked up on the next cycle
- **Dry run mode** — per-task flag that logs exactly what would happen (which files archived, which sources deleted, which archives purged) without modifying anything on disk
- **Retention purging** — old archives are automatically deleted based on a configurable retention period
- **Database logging** — all activity logged to a SQL Server table, with automatic fallback to a local text file if the database is unavailable
- **Hot-reloadable config** — the TOML config is re-read each cycle, so changes take effect without restarting the service

## Requirements

- Python 3.11+
- Windows with ODBC Driver 17+ for SQL Server
- SQL Server database (for logging)

## Installation

### 1. Set up the database

Run `schema.sql` against your target SQL Server database to create the logging table.

### 2. Install Python dependencies

```
pip install -r requirements.txt
```

### 3. Configure

Copy `config.toml` and edit it for your environment. See the comments in the file for details on each setting.

By default the service looks for `config.toml` in the same directory as `service.py`. To use a different location, set the `FILE_ARCHIVER_CONFIG` environment variable before installing the service.

### 4. Install the service

Open an elevated (Administrator) command prompt:

```
python service.py install
```

### 5. Start the service

```
python service.py start
```

Or use the Windows Services console (`services.msc`).

## Management Commands

| Command | Description |
|---|---|
| `python service.py install` | Install the service |
| `python service.py start` | Start the service |
| `python service.py stop` | Stop the service |
| `python service.py remove` | Uninstall the service |
| `python service.py debug` | Run interactively (for troubleshooting) |

## Configuration Reference

```toml
[service]
interval_minutes = 30           # How often to check for files

[database]
connection_string = "..."       # pyodbc connection string
table_name = "archive_log"      # Logging table name

[[archive]]                     # Repeat this block for each task
name = "my-task"                # Unique task name (used in archive filenames)
source = "C:\\Data\\Input"      # Directory to monitor
destination = "C:\\Data\\Zips"  # Where to write zip archives
file_mask = "*.csv"             # File pattern to match
max_age_days = 30               # Files older than this are archived
retention_months = 12           # Archives older than this are deleted
dry_run = false                 # Log what would happen without changing anything
```

## How It Works

Each cycle, for every configured task:

1. **Discover** — scan the source directory for files matching the mask whose modification date exceeds `max_age_days`
2. **Group** — group eligible files by their modification-date month (YYYYMM)
3. **Archive** — for each month group, atomically append to (or create) the corresponding zip file using a temp-file swap strategy
4. **Clean up** — after ALL archiving succeeds, delete the source files
5. **Purge** — delete any archive zips older than `retention_months`

If any step fails for a month group, that group's source files are left untouched and retried on the next cycle.

## Dry Run Mode

Set `dry_run = true` on any archive task to preview its behavior without modifying anything on disk. In dry run mode the service will:

- Discover and filter eligible files as normal
- Log which files would be archived, and into which zip files
- Report whether each archive would be created new or appended to
- Log how many source files would be deleted
- Report which existing archives would be purged under the retention policy

No zip files are created, modified, or deleted. No source files are deleted. All output goes to the log with a `[DRY RUN]` prefix, making it easy to filter. This is useful both for validating a new task configuration before going live and for periodic auditing of what a task would do if it were active.

## Fallback Logging

If the database is unreachable, log entries are written to `archiver_fallback.log` in the service directory. Once the database connection is restored, new entries resume going to the database. The fallback file should be checked periodically and can be safely truncated.
