#!/usr/bin/env python3
"""Convert the pages inside .cbz comics to WebP, replacing the files in place.

Usage: converter.py [schedule]
       converter.py status

`schedule` overrides the SCHEDULE variable: "once", an interval such as "6h"
or "30m", or a daily time such as "02:00". The first scan is always at start-up.
"""

import errno
import hashlib
import secrets
import stat as statmod
from contextlib import ExitStack, contextmanager
import fcntl
import io
import logging
import os
import re
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
import warnings
import zipfile
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageCms, ImageOps

log = logging.getLogger("comic-converter")

# Set by the GitHub build, for example 2026.12.29.1
BUILD_NUMBER = os.environ.get("BUILD_NUMBER") or "dev"

PAGE_EXTENSIONS = {".jpg", ".jpeg", ".jfif", ".png", ".gif", ".bmp", ".tif", ".tiff"}
SOURCE_FORMATS = {"JPEG", "PNG", "GIF", "BMP", "TIFF"}
STORED_EXTENSIONS = PAGE_EXTENSIONS | {".webp", ".avif", ".jxl"}
WEBP_MAX_SIDE = 16383
MAX_ATTEMPTS = 3
TEMP_PREFIX = ".comic-converter-"
MARKERS = {".comic-converter-data", ".comic-converter-backup"}
# These mean the whole disk has a problem, not one comic, so stop the scan.
FATAL_ERRNOS = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.ESTALE}

warnings.simplefilter("ignore", Image.DecompressionBombWarning)


class ConversionError(Exception):
    """This comic can't be converted safely; the original is left alone."""


# ---------------------------------------------------------------- settings


def env_bool(name, default):
    value = os.environ.get(name, str(default)).strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    sys.exit(f"{name} must be true or false, not {value!r}")


def env_int(name, default, low, high):
    value = os.environ.get(name, str(default)).strip()
    try:
        number = int(value)
    except ValueError:
        number = None
    if number is None or not low <= number <= high:
        sys.exit(f"{name} must be a whole number from {low} to {high}, not {value!r}")
    return number


@dataclass
class Config:
    comics: Path
    data: Path
    backup_dir: Path
    schedule: str = "once"
    quality: int = 85
    workers: int = 2
    min_saving: int = 5
    min_age: int = 10
    backup: bool = True
    backup_keep_days: int = 0
    log_keep_days: int = 0
    dry_run: bool = True
    max_page_size_mb: int = 100
    max_image_pixels: int = 80_000_000
    max_archive_size_mb: int = 2048
    max_archive_entries: int = 5000
    min_free_space_gb: int = 10

    @classmethod
    def from_env(cls):
        return cls(
            comics=Path(os.environ.get("COMICS_DIR", "/comics")),
            data=Path(os.environ.get("DATA_DIR", "/data")),
            backup_dir=Path(os.environ.get("BACKUP_DIR", "/backup")),
            schedule=os.environ.get("SCHEDULE", "02:00").strip(),
            quality=env_int("QUALITY", 85, 1, 100),
            workers=env_int("WORKERS", 2, 1, 64),
            min_saving=env_int("MIN_SAVING_PERCENT", 5, 0, 99),
            min_age=env_int("MIN_AGE_MINUTES", 10, 0, 100000),
            backup=env_bool("BACKUP", True),
            backup_keep_days=env_int("BACKUP_KEEP_DAYS", 0, 0, 36500),
            log_keep_days=env_int("LOG_KEEP_DAYS", 0, 0, 36500),
            max_page_size_mb=env_int("MAX_PAGE_SIZE_MB", 100, 1, 4096),
            max_image_pixels=env_int("MAX_IMAGE_PIXELS", 80_000_000, 1, 178_956_970),
            max_archive_size_mb=env_int("MAX_ARCHIVE_SIZE_MB", 2048, 1, 100000),
            max_archive_entries=env_int("MAX_ARCHIVE_ENTRIES", 5000, 1, 100000),
            min_free_space_gb=env_int("MIN_FREE_SPACE_GB", 10, 0, 100000),
            dry_run=env_bool("DRY_RUN", True),
        )

    @property
    def log_dir(self):
        return self.data / "logs"

    @property
    def settings_key(self):
        return f"q{self.quality}-s{self.min_saving}"


def parse_schedule(text):
    """Return ("once", None), ("every", seconds) or ("daily", (hour, minute))."""
    if text == "once":
        return "once", None
    if match := re.fullmatch(r"(\d+)([mh])", text):
        seconds = int(match[1]) * (60 if match[2] == "m" else 3600)
        if seconds:
            return "every", seconds
    if match := re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text):
        return "daily", (int(match[1]), int(match[2]))
    sys.exit(f'SCHEDULE must be "once", an interval like "6h", or a time like "02:00", not {text!r}')


def next_daily_run(now, hour, minute):
    run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return run if run > now else run + timedelta(days=1)


# ---------------------------------------------------------------- processed log


def printable(path):
    """File names on Linux can be invalid UTF-8, which SQLite and logs reject."""
    return os.fsencode(str(path)).decode("utf-8", "backslashreplace")


class Database:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY,
                size INTEGER NOT NULL,         -- of the file now on disk
                mtime_ns INTEGER NOT NULL,
                status TEXT NOT NULL,          -- converted, skipped, failed, dry-run
                attempts INTEGER NOT NULL,
                settings TEXT NOT NULL,
                size_before INTEGER NOT NULL,
                size_after INTEGER NOT NULL,
                note TEXT NOT NULL,
                processed_at TEXT NOT NULL)"""
        )
        self.create_backups_table()
        self.db.commit()

    def create_backups_table(self):
        """Backups keep the comic's old modified time, so their age is stored here."""
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS backups (path BLOB PRIMARY KEY, size INTEGER NOT NULL, "
            "created_at REAL NOT NULL, sha256 TEXT)")
        # Never infer ownership from old conversion records or trust a file retroactively.
        if "sha256" not in {r["name"] for r in self.db.execute("PRAGMA table_info(backups)")}:
            self.db.execute("ALTER TABLE backups ADD COLUMN sha256 TEXT")

    def add_backup(self, relative_path, size, digest):
        self.db.execute("INSERT OR REPLACE INTO backups VALUES (?,?,?,?)",
                        (os.fsencode(relative_path), size, time.time(), digest))
        self.db.commit()

    def backups_before(self, cutoff):
        return self.db.execute(
            "SELECT * FROM backups WHERE sha256 IS NOT NULL AND created_at < ? ORDER BY path", (cutoff,)).fetchall()

    def forget_backup(self, row):
        self.db.execute("DELETE FROM backups WHERE path = ?", (row["path"],))
        self.db.commit()

    def get(self, name):
        return self.db.execute("SELECT * FROM files WHERE path = ?", (name,)).fetchone()

    def record(self, name, stat, status, attempts, settings, before, after, note):
        self.db.execute(
            "INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?)",
            (name, stat.st_size, stat.st_mtime_ns, status, attempts, settings,
             before, after, note, datetime.now().isoformat(timespec="seconds")),
        )
        self.db.commit()


def needs_processing(row, stat, config):
    if row is None or (row["size"], row["mtime_ns"]) != (stat.st_size, stat.st_mtime_ns):
        return True
    if row["status"] == "converted":
        return False  # never re-encode, whatever the settings are now
    if row["settings"] != config.settings_key:
        return True
    if row["status"] == "failed":
        return row["attempts"] < MAX_ATTEMPTS
    if row["status"] == "dry-run":
        return not config.dry_run
    return False


# ---------------------------------------------------------------- pages


def normalise_colour(image):
    """Return (image, icc_profile) in a mode WebP can store, or None if unsafe."""
    icc = image.info.get("icc_profile")
    if icc and icc[16:20] != b"RGB ":
        # WebP pixels are always RGB, so a greyscale or CMYK profile has to be
        # applied here rather than embedded.
        if image.mode not in {"L", "CMYK"}:
            return None
        source = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        image = ImageCms.profileToProfile(
            image, source, ImageCms.createProfile("sRGB"), outputMode="RGB")
        return image, None
    if image.mode == "RGB" and "transparency" in image.info:
        return image.convert("RGBA"), icc
    if image.mode in {"RGB", "RGBA"}:
        return image, icc
    if image.mode in {"1", "L", "P", "LA", "PA"}:
        has_alpha = image.mode in {"LA", "PA"} or "transparency" in image.info
        return image.convert("RGBA" if has_alpha else "RGB"), icc
    return None  # CMYK without a profile, 16-bit and other rarities


def convert_page(data, quality, max_pixels=80_000_000):
    """Return (webp_bytes, size, None), or (None, None, reason) to keep the page."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in SOURCE_FORMATS:
                return None, None, f"unsupported format {image.format}"
            if getattr(image, "is_animated", False):
                return None, None, "animated"
            if max(image.size) > WEBP_MAX_SIDE:
                return None, None, "too large for WebP"
            if image.width * image.height > max_pixels:
                raise ConversionError("MAX_IMAGE_PIXELS exceeded")
            image.load()
            # Bake in EXIF rotation, because the EXIF data is not carried over.
            normalised = normalise_colour(ImageOps.exif_transpose(image))
            if normalised is None:
                return None, None, f"unsupported colour mode {image.mode}"
            page, icc = normalised
            out = io.BytesIO()
            page.save(out, "WEBP", quality=quality, method=4, icc_profile=icc or b"")
    except (MemoryError, ConversionError, Image.DecompressionBombError):
        raise
    except Exception as exc:  # Pillow raises many types for damaged images
        return None, None, f"unreadable image ({type(exc).__name__})"
    if out.tell() >= len(data):
        return None, None, "WebP not smaller"
    return out.getvalue(), page.size, None


# ---------------------------------------------------------------- archives


def is_page(info):
    path = Path(info.filename)
    return (not info.is_dir() and path.suffix.lower() in PAGE_EXTENSIONS
            and not path.name.startswith("._"))  # macOS resource forks


def open_comic(path):
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        with open(path, "rb") as file:
            if file.read(4) == b"Rar!":
                raise ConversionError("this is a RAR file named .cbz") from exc
        raise ConversionError(f"damaged zip: {exc}") from exc


def converted_pages(archive, entries, config, pool):
    """Yield (entry, data, result) in order, holding only a few pages in memory."""
    pending = deque()
    queued_bytes = 0
    for info in entries:
        while pending and queued_bytes + info.file_size > 128 * 1024**2:
            old, data, future = pending.popleft()
            queued_bytes -= len(data)
            yield old, data, future and future.result()
        data = archive.read(info)
        queued_bytes += len(data)
        future = pool.submit(convert_page, data, config.quality, config.max_image_pixels) if is_page(info) else None
        pending.append((info, data, future))
        if len(pending) > config.workers * 2:
            info, data, future = pending.popleft()
            queued_bytes -= len(data)
            yield info, data, future and future.result()
    while pending:
        info, data, future = pending.popleft()
        yield info, data, future and future.result()


def build_comic(source, target, config, pool):
    """Write the converted comic to `target`.

    Returns (expected, kept): `expected` maps entry names to the size of the
    WebP page, or None for entries copied unchanged. `kept` counts the reasons
    pages were not converted.
    """
    expected, kept = {}, Counter()
    with open_comic(source) as archive:
        entries = archive.infolist()
        if len(entries) > config.max_archive_entries:
            raise ConversionError("MAX_ARCHIVE_ENTRIES exceeded")
        if any(i.file_size > config.max_page_size_mb * 1024**2 for i in entries):
            raise ConversionError("MAX_PAGE_SIZE_MB exceeded")
        if sum(i.file_size for i in entries) > config.max_archive_size_mb * 1024**2:
            raise ConversionError("MAX_ARCHIVE_SIZE_MB exceeded")
        # Compare names without case so the result also works on Windows/macOS.
        taken = {info.filename.lower() for info in entries}
        if len(taken) != len(entries):
            raise ConversionError("archive has duplicate file names")
        if not any(is_page(info) for info in entries):
            return expected, kept

        with zipfile.ZipFile(target, "w") as output:
            for info, data, result in converted_pages(archive, entries, config, pool):
                name, size = info.filename, None
                if result:
                    webp, new_size, reason = result
                    new_name = name[: -len(Path(name).suffix)] + ".webp"
                    if webp and new_name.lower() in taken:
                        reason = "name clash"
                    if reason:
                        kept[reason] += 1
                    else:
                        taken.add(new_name.lower())
                        name, data, size = new_name, webp, new_size
                entry = zipfile.ZipInfo(name, info.date_time)
                entry.external_attr = info.external_attr
                stored = info.is_dir() or Path(name).suffix.lower() in STORED_EXTENSIONS
                entry.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
                require_space(Path(target).parent, len(data), config)
                output.writestr(entry, data)
                expected[name] = size
            output.comment = archive.comment
    return expected, kept


def verify_comic(path, expected):
    """Re-read the finished file from disk and check every entry."""
    with zipfile.ZipFile(path) as archive:
        if archive.namelist() != list(expected):
            raise ConversionError("verification failed: entries differ")
        for name, size in expected.items():
            data = archive.read(name)  # also checks the CRC
            if size is None:
                continue
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                if image.format != "WEBP" or image.size != size:
                    raise ConversionError(f"verification failed: {name}")


# ---------------------------------------------------------------- replacing files


def fsync_path(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def require_space(folder, needed, config):
    if shutil.disk_usage(folder).free < needed + config.min_free_space_gb * 1024**3:
        raise OSError(errno.ENOSPC, f"Insufficient free space in {folder}")


@contextmanager
def backup_parent(config, relative, create=False):
    """Anchor every operation to open directories, refusing links at every level."""
    if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() != ".cbz":
        raise ValueError("Invalid backup path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = os.open(config.backup_dir, flags)
        stack.callback(os.close, parent)
        ancestors = []
        for part in relative.parts[:-1]:
            if create:
                try:
                    os.mkdir(part, dir_fd=parent)
                    os.fsync(parent)
                except FileExistsError:
                    pass
            ancestors.append((parent, part))
            parent = os.open(part, flags, dir_fd=parent)
            stack.callback(os.close, parent)
            if any(os.path.samestat(os.fstat(parent), p.stat())
                   for p in (config.comics, config.data)):
                raise ValueError("Backup overlaps a managed folder")
        yield parent, ancestors


def back_up(source, config, database):
    relative = source.relative_to(config.comics)
    original = source.stat()
    require_space(config.backup_dir, original.st_size, config)
    with backup_parent(config, relative, create=True) as (parent, _):
        partial = TEMP_PREFIX + secrets.token_hex(16) + ".tmp"
        fd = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w+b") as out, source.open("rb") as src:
                digest = hashlib.sha256()
                while chunk := src.read(1024**2):
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.utime(out.fileno(), ns=(original.st_atime_ns, original.st_mtime_ns))
                os.fsync(out.fileno())
                out.seek(0)
                if (os.fstat(out.fileno()).st_size != original.st_size or
                        hashlib.file_digest(out, "sha256").digest() != digest.digest()):
                    raise ConversionError("Backup verification failed")
            # Publishing by hard link fails safely if the destination already exists.
            try:
                os.link(partial, relative.name, src_dir_fd=parent, dst_dir_fd=parent)
            except FileExistsError:
                relative = relative.with_stem(relative.stem + "." + secrets.token_hex(8))
                os.link(partial, relative.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            os.unlink(partial, dir_fd=parent)
        os.fsync(parent)
    database.add_backup(relative, original.st_size, digest.hexdigest())


def delete_old_backups(config, database):
    if not config.backup_keep_days or config.dry_run:
        return
    count = freed = 0
    for row in database.backups_before(time.time() - config.backup_keep_days * 86400):
        relative = Path(os.fsdecode(row["path"]))
        try:
            with backup_parent(config, relative) as (parent, ancestors):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(relative.name, flags, dir_fd=parent), "rb") as file:
                    before = os.fstat(file.fileno())
                    if (not statmod.S_ISREG(before.st_mode) or before.st_size != row["size"]
                            or hashlib.file_digest(file, "sha256").hexdigest() != row["sha256"]
                            or not same_file(before, os.stat(relative.name, dir_fd=parent,
                                                           follow_symlinks=False))):
                        log.warning("Keeping changed backup %s", printable(relative))
                        continue
                    os.unlink(relative.name, dir_fd=parent)
                for folder, part in reversed(ancestors):
                    try:
                        os.rmdir(part, dir_fd=folder)
                    except OSError:
                        break
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            log.warning("Cannot delete old backup %s: %s", printable(relative), exc)
            continue
        database.forget_backup(row)
        log.info("Deleted backup %s", printable(relative))
        count += 1
        freed += row["size"]
    if count:
        log.info("Deleted %d backup(s) older than %d days, freeing %s",
                 count, config.backup_keep_days, megabytes(freed))


def same_file(a, b):
    return (a.st_ino, a.st_size, a.st_mtime_ns) == (b.st_ino, b.st_size, b.st_mtime_ns)


def process_comic(path, stat, config, pool, database):
    """Convert one comic. Returns (status, size_after, note)."""
    # A dry run never writes to the comics folder, so it can be mounted read-only.
    temp_dir = config.data if config.dry_run else path.parent
    require_space(temp_dir, stat.st_size, config)
    fd, temp_name = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=".tmp", dir=temp_dir)
    os.close(fd)
    temp = Path(temp_name)
    try:
        expected, kept = build_comic(path, temp, config, pool)
        note = ", ".join(f"{count} page(s) kept: {why}" for why, count in kept.items())
        if not any(expected.values()):
            return "skipped", stat.st_size, note or "nothing to convert"

        size_after = temp.stat().st_size
        saving = 100 * (1 - size_after / stat.st_size)
        if size_after >= stat.st_size or saving < config.min_saving:
            return "skipped", stat.st_size, f"would only save {saving:.1f}%"
        verify_comic(temp, expected)
        if config.dry_run:
            return "dry-run", size_after, note

        os.chmod(temp, stat.st_mode & 0o7777)
        try:
            os.chown(temp, stat.st_uid, stat.st_gid)
        except PermissionError:
            pass  # only root can keep another user's ownership
        fsync_path(temp)
        if config.backup:
            back_up(path, config, database)
        if not same_file(path.stat(), stat):
            raise ConversionError("file changed during conversion")
        # The modified time is deliberately new: Komga uses it to spot changes.
        os.replace(temp, path)
        fsync_path(path.parent)
        return "converted", size_after, note
    finally:
        temp.unlink(missing_ok=True)


# ---------------------------------------------------------------- scanning


def find_comics(root, excluded=()):
    """List every .cbz below root, ignoring hidden files, folders and links."""
    def on_error(exc):
        log.warning("Cannot read folder: %s", exc)

    for folder, subfolders, files in os.walk(root, onerror=on_error):
        try:
            current = os.stat(folder)
        except OSError as exc:
            on_error(exc)
            subfolders.clear()
            continue
        if MARKERS.intersection(files) or any(os.path.samestat(current, item) for item in excluded):
            log.warning("Skipping managed folder %s", folder)
            subfolders.clear()
            continue
        subfolders[:] = sorted(
            d for d in subfolders if not d.startswith((".", "@", "#")))
        for name in sorted(files):
            path = Path(folder, name)
            if (name.lower().endswith(".cbz") and not name.startswith(".")
                    and not path.is_symlink()):
                yield path


def megabytes(size):
    return f"{size / 1_000_000:.1f} MB"


def scan(config, database):
    log.info("Scan started%s", " (dry run, nothing will be replaced)" if config.dry_run else "")
    totals, before, after = Counter(), 0, 0
    with ThreadPoolExecutor(config.workers) as pool:
        excluded = [p.stat() for p in (config.data, config.backup_dir) if p.is_dir()]
        for path in find_comics(config.comics, excluded):
            name = printable(path.relative_to(config.comics))
            try:
                stat = path.stat()
            except OSError as exc:
                log.warning("Cannot read %s: %s", name, exc)
                continue
            row = database.get(name)
            if not needs_processing(row, stat, config):
                totals["already processed"] += 1
                continue
            # ctime catches copies that preserve an old modified time.
            if time.time() - max(stat.st_mtime, stat.st_ctime) < config.min_age * 60:
                totals["too new"] += 1
                continue

            attempts, now_on_disk = 1, stat
            try:
                status, size_after, note = process_comic(path, stat, config, pool, database)
                if status == "converted":
                    now_on_disk = path.stat()
            except Exception as exc:  # one bad comic must not stop the rest
                if isinstance(exc, OSError) and exc.errno in FATAL_ERRNOS:
                    log.error("Scan stopped at %s: %s", name, exc)
                    return False
                unchanged = row and row["status"] == "failed" and (
                    row["size"], row["mtime_ns"], row["settings"]
                ) == (stat.st_size, stat.st_mtime_ns, config.settings_key)
                attempts = row["attempts"] + 1 if unchanged else 1
                status, size_after, note = "failed", stat.st_size, str(exc) or repr(exc)
            note = printable(note)
            database.record(name, now_on_disk, status, attempts, config.settings_key,
                            stat.st_size, size_after, note)
            totals[status] += 1
            if status in {"converted", "dry-run"}:
                before += stat.st_size
                after += size_after
                log.info("%s: %s, %s -> %s%s", status, name, megabytes(stat.st_size),
                         megabytes(size_after), f" ({note})" if note else "")
            else:
                level = logging.WARNING if status == "failed" else logging.INFO
                log.log(level, "%s: %s (%s)", status, name, note)
    summary = ", ".join(f"{count} {what}" for what, count in totals.items())
    log.info("Scan finished: %s. %s %s", summary or "no comics found",
             "Would save" if config.dry_run else "Saved", megabytes(before - after))
    return True


def show_status(database):
    print(f"Build {BUILD_NUMBER}")
    for row in database.db.execute(
            "SELECT status, COUNT(*) n, SUM(size_before - size_after) saved "
            "FROM files GROUP BY status ORDER BY status"):
        print(f"{row['status']:<10} {row['n']:>6} files  {megabytes(row['saved']):>12} saved")
    for row in database.db.execute("SELECT * FROM files WHERE status = 'failed' ORDER BY path"):
        print(f"FAILED {row['path']}: {row['note']}")


# ---------------------------------------------------------------- logs


class DailyLogHandler(logging.FileHandler):
    """Write each day's messages to its own file, such as 2026-12-29.log."""

    def __init__(self, folder):
        self.folder = folder
        self.day = date.today()
        super().__init__(folder / f"{self.day}.log", encoding="utf-8")

    def emit(self, record):
        try:
            day = date.fromtimestamp(record.created)
            if day != self.day:
                self.day = day
                self.baseFilename = os.path.abspath(self.folder / f"{day}.log")
                if self.stream:
                    self.stream.close()
                    self.stream = None  # reopened under the new name below
            super().emit(record)
        except OSError:  # a full disk must not stop the converter
            self.handleError(record)


def set_up_logging(folder):
    folder.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        handlers=[logging.StreamHandler(sys.stdout), DailyLogHandler(folder)],
        format=f"%(asctime)s [{BUILD_NUMBER}] %(levelname)s %(message)s")
    logging.getLogger("PIL").setLevel(logging.WARNING)


def delete_old_logs(config, today=None):
    """Delete daily logs more than LOG_KEEP_DAYS old, going by their file name."""
    if not config.log_keep_days:
        return
    cutoff = (today or date.today()) - timedelta(days=config.log_keep_days)
    count = 0
    for path in config.log_dir.glob("*.log"):
        try:
            if date.fromisoformat(path.stem) < cutoff:
                path.unlink()
                count += 1
        except ValueError:  # not one of our logs
            continue
        except OSError as exc:
            log.warning("Cannot delete old log %s: %s", path, exc)
    if count:
        log.info("Deleted %d log(s) older than %d days", count, config.log_keep_days)


# ---------------------------------------------------------------- start-up


def check_folders(config):
    def require(path, name, mode):
        if not path.is_dir():
            sys.exit(f"The {name} folder {path} does not exist. Check the volumes in the compose file.")
        if not os.access(path, mode):
            sys.exit(f"User {os.getuid()}:{os.getgid()} lacks permission on the {name} "
                     f"folder {path}. Check PUID/PGID and the folder's permissions.")

    write = os.R_OK | os.W_OK | os.X_OK
    require(config.data, "data", write)
    require(config.comics, "comics", os.R_OK | os.X_OK if config.dry_run else write)
    if config.backup and not config.dry_run:
        require(config.backup_dir, "backup", write)
    if any((config.comics / marker).exists() for marker in MARKERS):
        sys.exit("Comics folder contains a data or backup marker")
    roots = [config.comics, config.data]
    if config.backup or config.backup_keep_days:
        if config.backup_keep_days and not config.dry_run:
            require(config.backup_dir, "backup", write)
        if config.backup_dir.exists():
            roots.append(config.backup_dir)
    for i, root in enumerate(roots):
        if root.is_symlink():
            sys.exit(f"Refusing symbolic link root: {root}")
        for other in roots[:i]:
            if (root.samefile(other) or root.resolve() in other.resolve().parents
                    or other.resolve() in root.resolve().parents):
                sys.exit(f"Folders must be separate: {root} and {other}")


def main(args):
    config = Config.from_env()
    if args == ["status"]:
        show_status(Database(config.data / "processed.db"))
        return 0
    if args:
        config.schedule = args[0]
    kind, value = parse_schedule(config.schedule)
    check_folders(config)
    for root, role in ((config.data, "data"), (config.backup_dir, "backup")):
        if role == "backup" and (config.dry_run or not config.backup):
            continue
        marker = root / (TEMP_PREFIX + role)
        if not marker.exists():
            marker.touch(exist_ok=False)
    set_up_logging(config.log_dir)

    lock = open(config.data / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Another copy is already running. Stop it first.")

    # `docker stop` sends SIGTERM; exiting this way cleans up temporary files.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    database = Database(config.data / "processed.db")
    while True:
        delete_old_logs(config)
        delete_old_backups(config, database)  # first, to make room for new ones
        ok = scan(config, database)  # the first scan is always at start-up
        if kind == "once":
            return 0 if ok else 1
        if kind == "every":
            log.info("Next scan in %s", config.schedule)
            time.sleep(value)
        else:
            run_at = next_daily_run(datetime.now(), *value)
            log.info("Next scan at %s", run_at.strftime("%Y-%m-%d %H:%M"))
            while (wait := (run_at - datetime.now()).total_seconds()) > 0:
                time.sleep(min(wait, 60))  # short sleeps cope with clock changes


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
