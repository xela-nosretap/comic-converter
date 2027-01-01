# Comic converter

Scans a folder of comics at start-up and then every night, and converts the pages inside each `.cbz`
to WebP, replacing the file in place. `.cbr` files are ignored.

## Set up on OpenMediaVault

GitHub builds the image, so the server only needs `compose.yaml` and `.env`.
Over SSH, create a folder for them and download both:

    mkdir comic-converter && cd comic-converter
    wget https://raw.githubusercontent.com/xela-nosretap/comic-converter/main/compose.yaml
    wget -O .env https://raw.githubusercontent.com/xela-nosretap/comic-converter/main/.env.example

1. Find the real path of the folder Komga reads, and who owns it:

       stat -c '%u:%g' /srv/dev-disk-by-uuid-XXXX/comics

2. Edit the paths, `PUID` and `PGID`:

       nano .env

3. Create the data and backup folders with the same owner, for example:

       sudo install -d -o 1000 -g 100 data /srv/dev-disk-by-uuid-XXXX/comics-originals

   The backup folder must be outside every Komga library, or Komga will list
   each comic twice.

4. Do a dry run now. It reports the savings and changes nothing:

       docker compose pull
       docker compose run --rm comic-converter once

5. Try it for real on a **copy** of one series. Point `COMICS_PATH` at the copy,
   set `DRY_RUN=false`, run the same `once` command, and read the results in Komga.

6. Restore `COMICS_PATH` and start the container. It scans immediately, then
   every night:

       docker compose up -d

## Everyday use

    docker compose logs -f                              # follow progress
    docker compose run --rm comic-converter status      # totals and failures
    docker compose pull && docker compose up -d         # update

Logs are also saved in `data/logs`, one file per day, such as `2026-12-29.log`.
Set `LOG_KEEP_DAYS` in `compose.yaml` to delete old ones automatically. The list of processed files is the
SQLite database `data/processed.db`.

Backups are kept forever by default. To delete them automatically, set
`BACKUP_KEEP_DAYS` in `compose.yaml`. For example, `30` deletes each backup 30
days after it was made. This happens just before each scan, never in a dry run,
and only affects backups the converter made itself. Deletion is permanent.

If you delete `data/processed.db`, the converter no longer knows which existing
backups are its own, so you will have to delete those by hand.

To stop making backups altogether, set `BACKUP: "false"`.

## Komga

Komga notices a replaced comic by its new modified time, then analyses it again
on its next library scan. Until then, opening that comic may show errors, so
schedule Komga's scan for after the converter. Reading progress is kept, because
the number of pages stays the same.

## What it leaves alone

- Comics that would shrink by less than `MIN_SAVING_PERCENT`.
- Pages that are already WebP, animated, damaged, over 16,383 pixels on a side,
  in an unusual colour mode, or that would be larger as WebP.
- Damaged archives and RAR files named `.cbz`. These are logged as failed, tried
  up to three times, and tried again if the file or settings change.
- Hidden files and folders, and symbolic links.

Changing `QUALITY` never re-encodes comics that are already converted.

## Development

Every push to `main` runs the tests, converts a sample comic in the container,
then publishes `ghcr.io/xela-nosretap/comic-converter:latest` for amd64 and arm64.

Each published build gets a number, `yyyy.mm.dd.n`, where `n` restarts at 1 each
day (UK time). It appears on every log line and in the `status` output. It is also
a git tag and an image tag, so you can go back to an earlier build by adding, for
example, `IMAGE=ghcr.io/xela-nosretap/comic-converter:2026.12.29.1` to `.env`.

    pip install -r requirements.txt pytest && pytest

## Storage safeguards

Use three separate host directories. Check their real paths on OpenMediaVault
before starting Docker. Bind mounts can hide nesting from the container.
The converter rejects visible overlap and skips managed subdirectories by
filesystem identity or a hidden .comic-converter-data or .comic-converter-backup
marker. Keep the markers in place.

New backups are read back and checked against the original using SHA-256 before
replacement. Expiry checks the stored checksum again and skips changed files,
links and **all backups created before checksum tracking**. Review those older
backups manually. The backup filesystem must support hard links within one
directory. If creating or verifying a backup fails, the original stays in place.
Backup files are private to the container user by default.

The converter removes its own working files on normal exit. After a hard kill,
inspect any leftover .comic-converter-*.tmp files manually with the service
stopped. Matching a filename alone never authorises removal.

| Compose setting | Default | Purpose |
| --- | ---: | --- |
| MAX_PAGE_SIZE_MB | 100 | Maximum uncompressed size of any ZIP entry in MiB |
| MAX_IMAGE_PIXELS | 80000000 | Maximum pixels per page selected for encoding |
| MAX_ARCHIVE_SIZE_MB | 2048 | Combined uncompressed size in MiB |
| MAX_ARCHIVE_ENTRIES | 5000 | Maximum entries per comic |
| MIN_FREE_SPACE_GB | 10 | Reserve in GiB on the working and backup disks |
| mem_limit | 2g | Docker memory ceiling for the container |

Over-limit archives stay unchanged and are logged as failures. Low space stops
the scan until the next scheduled run. A dry run needs workspace on the data
disk. Set MIN_FREE_SPACE_GB to 0 to disable the extra reserve. Space checks
are estimates and cannot reserve space against other writers. Large pages and
high worker counts can still hit the container memory ceiling. Existing installs
need to add mem_limit under the Compose service to enable that ceiling.
