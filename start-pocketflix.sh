#!/data/data/com.termux/files/usr/bin/sh
# Termux:Boot script - put in ~/.termux/boot/ and chmod +x it.
termux-wake-lock
cd ~/pocketflix
# Edit the folders and password below:
python pocketflix.py \
  --media ~/storage/shared/Movies ~/storage/shared/TV \
  --password choose-a-password \
  >> ~/pocketflix/pocketflix.log 2>&1
