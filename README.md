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
