import errno
import io
import logging
import os
import random
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import pytest
from PIL import Image, ImageCms

import converter
from converter import Config, Database, convert_page, scan


def picture(fmt="JPEG", mode="RGB", size=(300, 400), **options):
    # Smooth but detailed enough for WebP to beat a high-quality JPEG.
    noise = Image.frombytes("L", (30, 40), random.Random(1).randbytes(1200))
    out = io.BytesIO()
    if fmt == "JPEG":
        options.setdefault("quality", 97)
    noise.resize(size, Image.BICUBIC).convert(mode).save(out, fmt, **options)
    return out.getvalue()


def make_cbz(path, entries, comment=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries:
            archive.writestr(name, data)
        archive.comment = comment
    os.utime(path, (1_600_000_000, 1_600_000_000))


def names(path):
    with zipfile.ZipFile(path) as archive:
        return archive.namelist()


@pytest.fixture
def env(tmp_path):
    config = Config(tmp_path / "comics", tmp_path / "data", tmp_path / "backup",
                    min_age=0, dry_run=False, min_free_space_gb=0)
    for folder in (config.comics, config.data, config.backup_dir):
        folder.mkdir()
    return config, Database(config.data / "processed.db")


def test_converts_in_place_and_keeps_everything_else(env):
    config, db = env
    comic = config.comics / "Series" / "One.CBZ"
    webp = picture("WEBP")
    entries = [("ch1/001.jpg", picture()), ("ch1/002.PNG", picture("PNG")),
               ("ch2/001.jpeg", picture()), ("ch2/002.webp", webp),
               ("ch2/003.jxl", b"unknown page"), ("ComicInfo.xml", b"<ComicInfo/>")]
    make_cbz(comic, entries, b"a comment")
    os.chmod(comic, 0o664)
    original, old = comic.read_bytes(), comic.stat()

    assert scan(config, db)

    assert names(comic) == ["ch1/001.webp", "ch1/002.webp", "ch2/001.webp",
                            "ch2/002.webp", "ch2/003.jxl", "ComicInfo.xml"]
    with zipfile.ZipFile(comic) as archive:
        assert archive.comment == b"a comment"
        assert archive.read("ch2/002.webp") == webp
        assert archive.read("ch2/003.jxl") == b"unknown page"
        assert archive.read("ComicInfo.xml") == b"<ComicInfo/>"
        with Image.open(archive.open("ch1/001.webp")) as page:
            assert (page.format, page.size) == ("WEBP", (300, 400))
    assert comic.stat().st_size < old.st_size
    assert comic.stat().st_mtime > old.st_mtime  # Komga needs this
    assert comic.stat().st_mode == old.st_mode
    assert (config.backup_dir / "Series" / "One.CBZ").read_bytes() == original
    assert os.listdir(comic.parent) == ["One.CBZ"]
    assert db.get("Series/One.CBZ")["status"] == "converted"


def test_second_scan_and_lost_database_do_nothing(env):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    make_cbz(comic, [("1.jpg", picture())])
    scan(config, db)
    before = comic.stat()
    config.quality = 40  # a new quality must not re-encode finished comics
    scan(config, db)
    scan(config, Database(config.data / "fresh.db"))
    assert converter.same_file(comic.stat(), before)


def test_ignores_cbr_hidden_and_links(env):
    config, db = env
    make_cbz(config.comics / "a" / "x.cbr", [("1.jpg", picture())])
    make_cbz(config.comics / "a" / ".x.cbz", [("1.jpg", picture())])
    make_cbz(config.comics / ".recycle" / "x.cbz", [("1.jpg", picture())])
    (config.comics / "a" / "link.cbz").symlink_to(config.comics / "a" / "x.cbr")
    before = (config.comics / "a" / "x.cbr").read_bytes()
    scan(config, db)
    assert db.db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0
    assert (config.comics / "a" / "x.cbr").read_bytes() == before


def test_dry_run_changes_nothing_then_real_run_converts(env):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    make_cbz(comic, [("1.jpg", picture())])
    before = comic.stat()
    config.dry_run = True
    os.chmod(comic.parent, 0o555)
    try:
        scan(config, db)
    finally:
        os.chmod(comic.parent, 0o755)
    row = db.get("a/x.cbz")
    assert row["status"] == "dry-run" and row["size_after"] < row["size_before"]
    assert converter.same_file(comic.stat(), before)
    assert not list(config.backup_dir.iterdir())
    config.dry_run = False
    scan(config, db)
    assert db.get("a/x.cbz")["status"] == "converted"


@pytest.mark.parametrize("content, note", [
    (b"Rar!\x1a\x07\x00 rest", "RAR"), (b"garbage", "damaged zip")])
def test_bad_archives_fail_three_times_then_stop(env, content, note):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    comic.parent.mkdir()
    comic.write_bytes(content)
    for _ in range(5):
        scan(config, db)
    row = db.get("a/x.cbz")
    assert (row["status"], row["attempts"]) == ("failed", 3)
    assert note in row["note"]
    assert comic.read_bytes() == content


def test_corrupt_entry_leaves_original(env):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    make_cbz(comic, [("1.jpg", picture()), ("2.jpg", picture())])
    data = bytearray(comic.read_bytes())
    data[len(data) // 4] ^= 0xFF
    comic.write_bytes(data)
    scan(config, db)
    assert db.get("a/x.cbz")["status"] == "failed"
    assert comic.read_bytes() == data
    assert os.listdir(comic.parent) == ["x.cbz"]


def test_damaged_page_and_name_clash_are_kept(env):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    make_cbz(comic, [("1.jpg", picture()), ("1.png", picture("PNG")), ("2.jpg", b"broken")])
    scan(config, db)
    assert names(comic) == ["1.webp", "1.png", "2.jpg"]
    assert "name clash" in db.get("a/x.cbz")["note"]


def test_small_saving_keeps_original(env):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    make_cbz(comic, [("1.jpg", picture()), ("big.bin", os.urandom(5_000_000))])
    before = comic.stat()
    scan(config, db)
    assert db.get("a/x.cbz")["status"] == "skipped"
    assert converter.same_file(comic.stat(), before)


def test_recent_files_wait(env):
    config, db = env
    config.min_age = 10
    make_cbz(config.comics / "a" / "x.cbz", [("1.jpg", picture())])
    scan(config, db)
    assert db.get("a/x.cbz") is None


@pytest.mark.parametrize("target", ["back_up", "verify_comic"])
def test_failure_before_replacing_keeps_original(env, monkeypatch, target):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    make_cbz(comic, [("1.jpg", picture())])
    before = comic.read_bytes()

    def fail(*_):
        raise OSError(errno.ENOSPC, "disk full")
    monkeypatch.setattr(converter, target, fail)
    assert scan(config, db) is False
    assert comic.read_bytes() == before
    assert os.listdir(comic.parent) == ["x.cbz"]
    assert db.get("a/x.cbz") is None  # retried once there is space


def test_file_changed_midway_is_not_overwritten(env, monkeypatch):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    make_cbz(comic, [("1.jpg", picture())])
    monkeypatch.setattr(converter, "back_up", lambda *_: comic.write_bytes(b"new version"))
    scan(config, db)
    assert comic.read_bytes() == b"new version"


def test_backup_never_overwrites_an_older_backup(env):
    config, db = env
    comic = config.comics / "a" / "x.cbz"
    for quality in (97, 98):
        make_cbz(comic, [("1.jpg", picture(quality=quality))])
        scan(config, db)
    assert len(list((config.backup_dir / "a").iterdir())) == 2


def age_backups(db, days):
    db.db.execute("UPDATE backups SET created_at = created_at - ?", (days * 86400,))


def test_old_backups_are_deleted(env):
    config, db = env
    make_cbz(config.comics / "a" / "old.cbz", [("1.jpg", picture())])
    scan(config, db)
    age_backups(db, 31)
    make_cbz(config.comics / "b" / "new.cbz", [("1.jpg", picture())])
    scan(config, db)
    old, new = config.backup_dir / "a" / "old.cbz", config.backup_dir / "b" / "new.cbz"
    assert new.stat().st_mtime == 1_600_000_000  # looks years old, but is a new backup

    converter.delete_old_backups(config, db)  # off by default
    config.backup_keep_days, config.dry_run = 30, True
    converter.delete_old_backups(config, db)
    assert old.exists()

    config.dry_run = False
    converter.delete_old_backups(config, db)
    assert not old.parent.exists() and new.exists()
    assert (config.comics / "a" / "old.cbz").exists()


def test_only_our_own_backups_are_deleted(env):
    config, db = env
    config.backup_keep_days = 30
    make_cbz(config.backup_dir / "a" / "mine.cbz", [("1.jpg", picture())])
    for name in ("x", "changed"):
        make_cbz(config.comics / "a" / f"{name}.cbz", [("1.jpg", picture())])
    scan(config, db)
    (config.backup_dir / "a" / "changed.cbz").write_bytes(b"something else")
    age_backups(db, 31)
    converter.delete_old_backups(config, db)
    assert sorted(os.listdir(config.backup_dir / "a")) == ["changed.cbz", "mine.cbz"]


def test_unverified_pre_upgrade_backups_are_retained(env):
    config, db = env
    config.backup_keep_days = 30
    make_cbz(config.comics / "a" / "x.cbz", [("1.jpg", picture())])
    scan(config, db)
    db.db.execute("DROP TABLE backups")
    db.db.execute("UPDATE files SET processed_at = '2026-01-01T02:00:00'")
    db.db.commit()
    converter.delete_old_backups(config, Database(config.data / "processed.db"))
    assert (config.backup_dir / "a/x.cbz").exists()


def test_pages_stay_in_order_with_many_workers(env):
    config, _ = env
    comic = config.comics / "x.cbz"
    make_cbz(comic, [(f"{i:03}.jpg", picture(size=(100 + i, 100))) for i in range(40)])
    with ThreadPoolExecutor(8) as pool:
        config.workers = 8
        expected, _ = converter.build_comic(comic, config.data / "out", config, pool)
    assert expected == {f"{i:03}.webp": (100 + i, 100) for i in range(40)}


def test_page_details():
    exif = Image.Exif()
    exif[0x0112] = 6  # rotated 90 degrees
    assert convert_page(picture(exif=exif), 85)[1] == (400, 300)
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    webp = convert_page(picture(icc_profile=srgb), 85)[0]
    assert Image.open(io.BytesIO(webp)).info["icc_profile"] == srgb
    for mode in ("L", "P", "RGBA", "LA"):
        assert convert_page(picture("PNG", mode, compress_level=0), 85)[0], mode
    line_art = io.BytesIO()
    Image.new("1", (900, 900), 1).save(line_art, "PNG", compress_level=0)
    assert convert_page(line_art.getvalue(), 85)[0]
    assert "colour mode" in convert_page(picture(mode="CMYK"), 85)[2]
    assert "too large" in convert_page(picture(size=(10, 16384)), 85)[2]
    frames = [Image.new("RGB", (50, 50), c) for c in ("red", "blue")]
    gif = io.BytesIO()
    frames[0].save(gif, "GIF", save_all=True, append_images=frames[1:])
    assert convert_page(gif.getvalue(), 85)[2] == "animated"


@pytest.mark.skipif(not Path("/System/Library/ColorSync/Profiles").exists(), reason="macOS only")
def test_grey_and_cmyk_profiles_are_applied():
    profiles = Path("/System/Library/ColorSync/Profiles")
    for mode, name in (("L", "Generic Gray Profile.icc"), ("CMYK", "Generic CMYK Profile.icc")):
        icc = (profiles / name).read_bytes()
        webp, _, reason = convert_page(picture(mode=mode, icc_profile=icc), 85)
        assert webp, reason
        assert "icc_profile" not in Image.open(io.BytesIO(webp)).info


def test_each_day_gets_its_own_log(tmp_path):
    handler = converter.DailyLogHandler(tmp_path)
    handler.setFormatter(logging.Formatter("%(message)s"))
    for day, text in ((30, "one"), (30, "two"), (31, "three")):
        record = logging.LogRecord("x", logging.INFO, "", 0, text, None, None)
        record.created = datetime(2026, 12, day, 23, 59).timestamp()
        handler.emit(record)
    handler.close()
    assert (tmp_path / "2026-12-30.log").read_text() == "one\ntwo\n"
    assert (tmp_path / "2026-12-31.log").read_text() == "three\n"


def test_old_logs_are_deleted(env):
    config, _ = env
    config.log_dir.mkdir()
    for name in ("2026-12-28", "2026-12-29", "2027-01-05", "notes"):
        (config.log_dir / f"{name}.log").touch()
    today = date(2027, 1, 5)
    converter.delete_old_logs(config, today)  # off by default
    assert len(os.listdir(config.log_dir)) == 4
    config.log_keep_days = 7
    converter.delete_old_logs(config, today)
    assert sorted(os.listdir(config.log_dir)) == ["2026-12-29.log", "2027-01-05.log", "notes.log"]


def test_schedule():
    assert converter.parse_schedule("6h") == ("every", 21600)
    assert converter.parse_schedule("02:00") == ("daily", (2, 0))
    for bad in ("", "0h", "25:00", "daily"):
        with pytest.raises(SystemExit):
            converter.parse_schedule(bad)
    now = datetime(2026, 12, 31, 2, 0)
    assert converter.next_daily_run(now, 2, 0) == datetime(2027, 1, 1, 2, 0)
    assert converter.next_daily_run(now, 3, 0) == datetime(2026, 12, 31, 3, 0)


def test_migrate_legacy_backup_table(env):
    cfg, db = env
    db.db.execute("ALTER TABLE backups DROP COLUMN sha256")
    db.db.execute("INSERT INTO backups VALUES (?, 3, 0)", (b"x.cbz",))
    db.db.commit()
    old = cfg.backup_dir / "x.cbz"
    old.write_bytes(b"old")
    cfg.backup_keep_days = 1
    upgraded = Database(cfg.data / "processed.db")
    converter.delete_old_backups(cfg, upgraded)
    assert old.read_bytes() == b"old"
    assert upgraded.db.execute("SELECT sha256 FROM backups").fetchone()[0] is None


def test_changed_backup_same_size(env):
    cfg, db = env
    make_cbz(cfg.comics / "x.cbz", [("1.jpg", picture())])
    scan(cfg, db)
    backup = cfg.backup_dir / "x.cbz"
    replacement = b"A" * backup.stat().st_size
    backup.write_bytes(replacement)
    age_backups(db, 2)
    cfg.backup_keep_days = 1
    converter.delete_old_backups(cfg, db)
    assert backup.read_bytes() == replacement


def test_redirected_backup_directory(env, tmp_path):
    cfg, db = env
    make_cbz(cfg.comics / "a/x.cbz", [("1.jpg", picture())])
    scan(cfg, db)
    folder = cfg.backup_dir / "a"
    outside = tmp_path / "outside"
    folder.rename(outside)
    folder.symlink_to(outside)
    age_backups(db, 2)
    cfg.backup_keep_days = 1
    converter.delete_old_backups(cfg, db)
    assert (outside / "x.cbz").exists()
    comic = cfg.comics / "a/y.cbz"
    make_cbz(comic, [("1.jpg", picture())])
    scan(cfg, db)
    assert names(comic) == ["1.jpg"]
    assert not (outside / "y.cbz").exists()


def test_unowned_files_survive_cleanup(env):
    cfg, db = env
    for suffix in ("cbr", "tmp"):
        path = cfg.comics / f".comic-converter-personal.{suffix}"
        path.write_bytes(b"mine")
        scan(cfg, db)
        assert path.read_bytes() == b"mine"


def test_png_colour_key():
    png = io.BytesIO()
    Image.new("RGB", (300, 300), "red").save(png, "PNG", transparency=(255, 0, 0))
    result, _, _ = convert_page(png.getvalue(), 85)
    with Image.open(io.BytesIO(result)) as page:
        assert page.convert("RGBA").getpixel((0, 0))[3] == 0


@pytest.mark.parametrize("setting", ["max_archive_entries", "max_archive_size_mb",
                                     "max_page_size_mb", "max_image_pixels"])
def test_resource_limits(env, setting):
    cfg, db = env
    setattr(cfg, setting, 1)
    comic = cfg.comics / "x.cbz"
    make_cbz(comic, [("1.jpg", picture()), ("extra", bytes(1024**2 + 1))])
    before = comic.read_bytes()
    scan(cfg, db)
    assert comic.read_bytes() == before
    assert setting.upper() in db.get("x.cbz")["note"]


@pytest.mark.parametrize("disk", ["comics", "backup_dir"])
def test_space_reserve(env, monkeypatch, disk):
    cfg, db = env
    cfg.min_free_space_gb = 1
    comic = cfg.comics / "x.cbz"
    make_cbz(comic, [("1.jpg", picture())])
    usage = converter.shutil.disk_usage(cfg.data)
    monkeypatch.setattr(converter.shutil, "disk_usage", lambda p: usage._replace(
        free=1024**3 if p == getattr(cfg, disk) else 2 * 1024**3))
    assert not scan(cfg, db)
    assert names(comic) == ["1.jpg"]
    assert db.get("x.cbz") is None


@pytest.mark.parametrize("field", ["data", "backup_dir"])
def test_nested_roots(env, field):
    cfg, _ = env
    setattr(cfg, field, cfg.comics / "nested")
    getattr(cfg, field).mkdir()
    with pytest.raises(SystemExit, match="separate"):
        converter.check_folders(cfg)


def test_managed_subtree_is_skipped(env):
    cfg, db = env
    comic = cfg.comics / "old-backup/x.cbz"
    make_cbz(comic, [("1.jpg", picture())])
    (comic.parent / ".comic-converter-backup").touch()
    scan(cfg, db)
    assert names(comic) == ["1.jpg"]


def test_failed_backup_verification(env, monkeypatch):
    cfg, db = env
    comic = cfg.comics / "x.cbz"
    make_cbz(comic, [("1.jpg", picture())])
    monkeypatch.setattr(converter.hashlib, "file_digest", lambda *_: converter.hashlib.sha256())
    scan(cfg, db)
    assert names(comic) == ["1.jpg"]
    assert not list(cfg.backup_dir.iterdir())
    assert "verification failed" in db.get("x.cbz")["note"]
