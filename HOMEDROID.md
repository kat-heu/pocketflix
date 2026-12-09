# PocketFlix inside Homedroid

PocketFlix is in the Homedroid fork at https://github.com/kat-heu/homedroid as a normal app
(`app/src/main/assets/apps.json`, id `pocketflix`). It installs Python in Homedroid's Alpine
environment, runs on port **8097** and reads the same `/media` folder as Jellyfin.

`homedroid-app-entry.json` here is a copy of that catalog entry.

## Build the APK from your phone

1. Open https://github.com/kat-heu/homedroid/actions and tap **I understand my workflows, go ahead and enable them**
   (GitHub turns Actions off on new forks).
2. Open the **Build** workflow, tap **Run workflow** on `main`.
3. When it finishes (the first run builds the native parts and can take a while), download the
   **homedroid-apks** artifact and install the arm64 APK.

## Important

The APK is signed with a different key from the official Homedroid release, so Android won't
install it over the official app. Back up anything you need, uninstall the official Homedroid, then
install this one. Future builds from the fork install over each other normally.

## Updating PocketFlix

Change `pocketflix.py`, paste it into the `install` script of the entry and raise `VER` and
`update.target` together (e.g. `1.0.1`). Homedroid then shows an Update button.
