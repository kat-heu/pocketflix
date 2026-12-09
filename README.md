# PocketFlix

A free, Netflix-style media server built for an old phone. It's one Python file with no accounts, no subscriptions and no transcoding.

**What you get:** a home page with continue watching, up next, recently added, movies and TV shows. It also has season and episode pages, search, resume on any device, automatic next episode, subtitles (.srt/.vtt), automatic thumbnails, an optional password, an "Open in VLC" button for files the browser can't play, and installing it to the home screen like an app.

## Set it up on the S20 (Termux)

```sh
pkg update && pkg install python ffmpeg
termux-setup-storage            # allow access to your phone storage
mkdir -p ~/pocketflix
# copy pocketflix.py into ~/pocketflix (e.g. from Downloads):
cp ~/storage/downloads/pocketflix.py ~/pocketflix/
```

Run it:

```sh
termux-wake-lock
python ~/pocketflix/pocketflix.py \
  --media ~/storage/shared/Movies ~/storage/shared/TV \
  --password choose-a-password
```

Then open `http://<phone-ip>:8097` on your TV, laptop or phone. Over Tailscale, use the phone's Tailscale IP instead.

`--media` takes any number of folders, including the microSD card: `~/storage/external-1/Movies`.

## Start automatically when the phone boots

1. Install **Termux:Boot** from F-Droid and open it once.
2. Copy `start-pocketflix.sh` to `~/.termux/boot/` and edit the folders and password inside it.
3. Make it executable with `chmod +x ~/.termux/boot/start-pocketflix.sh`.

## How to name your files

```
Movies/Inception (2010)/Inception (2010).mp4
Movies/The.Matrix.1999.1080p.mp4
TV/Breaking Bad/Season 1/Breaking.Bad.S01E01.Pilot.mp4
TV/Breaking Bad/Season 1/Breaking.Bad.S01E01.Pilot.en.srt   <- subtitles
TV/Breaking Bad/poster.jpg                                 <- optional show poster
Movies/Inception (2010)/poster.jpg                         <- optional movie poster
```

If there's no poster file, a thumbnail is taken from the video with ffmpeg.

## Formats

Nothing is converted on the phone, which keeps the S20 cool and leaves the CPU free for Minecraft. Use **MP4 or MKV with H.264 (or H.265) video and AAC audio**. Chrome, Android TV browsers and Safari play these directly. For anything else (old AVI files, DTS audio and so on) tap **Open in VLC**.

## Options

| Flag | Default | |
|---|---|---|
| `--port` | 8097 | 8096 is left free for Jellyfin |
| `--password` | none | or set `POCKETFLIX_PASSWORD` |
| `--data` | `~/.pocketflix` | watch progress and thumbnails |
| `--rescan-minutes` | 15 | new files show up automatically |
