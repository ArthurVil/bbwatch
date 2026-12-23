#!/usr/bin/env bash
# Upload the bbwatch outbox (data/outbox/{clips,screenshots}) to Google Drive
# via rclone, deleting each outbox file once it is safely uploaded.
#
# bbwatch only puts files in the outbox when alerts.actions.destination is
# "cloud" or "both" (with "both" they are hard links, so the local copies in
# data/clips and data/screenshots stay). With "local", or with no
# screenshot/clip action, the outbox stays empty and this does nothing.
#
# Two ways to run it, on the host (not in the bbwatch container):
#   bbwatch-upload.sh          one pass, from bbwatch-upload.timer (every minute)
#   bbwatch-upload.sh --watch  never exits: uploads each file within ~1 s of it
#                              appearing (bbwatch-upload-watch.service, for
#                              home-watch mode: get pictures out before anyone
#                              can unplug the Pi). Screenshots and clips have
#                              separate loops, so a clip upload never delays a
#                              screenshot.
# Opt-in: see "Remote upload" in .claude/rules/reliability.md.
#
#   BBWATCH_DATA_DIR       bbwatch data dir holding outbox/ (default ~/bbwatch/data)
#   BBWATCH_UPLOAD_REMOTE  rclone destination (default gdrive:bbwatch)
#   BBWATCH_UPLOAD_POLL_S  --watch: seconds between outbox checks (default 0.5)
set -uo pipefail

DATA_DIR="${BBWATCH_DATA_DIR:-$HOME/bbwatch/data}"
REMOTE="${BBWATCH_UPLOAD_REMOTE:-gdrive:bbwatch}"
POLL_S="${BBWATCH_UPLOAD_POLL_S:-0.5}"

# upload KIND MIN_AGE: move finished files of one kind; non-zero on failure.
# In-progress clips are hidden ".HHMMSS.mp4.part" files and screenshots are
# written to a hidden ".HHMMSS.jpg" and renamed when complete: never upload
# hidden files. MIN_AGE is extra safety for the one-pass mode.
upload() {
    local kind=$1 min_age=$2 src="$DATA_DIR/outbox/$1"
    [ -d "$src" ] || return 0
    if ! rclone move "$src" "$REMOTE/$kind" \
        --exclude '.*' --exclude '*.part' \
        --min-age "$min_age" --no-traverse --no-update-dir-modtime \
        --contimeout 10s --timeout 60s \
        --retries 3 --low-level-retries 10 \
        --log-level INFO --stats 0; then
        echo "ERROR: upload of $kind to $REMOTE/$kind failed" >&2
        return 1
    fi
    # Prune emptied day folders. Not rclone's --delete-empty-src-dirs: bbwatch
    # creates today's folder just before the first file lands in it.
    find "$src" -mindepth 1 -type d -empty -mmin +60 -delete
}

pending() {
    find "$DATA_DIR/outbox/$1" -type f ! -name '.*' 2>/dev/null | wc -l
}

# watch KIND: upload as soon as a file is there; back off while failing.
watch_kind() {
    local kind=$1 failures=0
    echo "watching $DATA_DIR/outbox/$kind -> $REMOTE/$kind"
    while true; do
        if [ "$(pending "$kind")" -gt 0 ]; then
            if upload "$kind" 0s; then
                failures=0
            else
                failures=$((failures + 1))
                echo "$kind: $(pending "$kind") file(s) waiting, retry in $((failures < 12 ? failures * 5 : 60)) s" >&2
                sleep $((failures < 12 ? failures * 5 : 60))
            fi
        fi
        sleep "$POLL_S"
    done
}

if [ "${1:-}" = "--watch" ]; then
    # Stop both loops (and their sleeps) with us. systemd starts the service
    # as its own process group, so "kill 0" only reaches this script's processes.
    trap 'trap - TERM INT; kill 0' TERM INT
    watch_kind screenshots &
    watch_kind clips &
    # If either loop dies, exit so systemd (Restart=always) restarts both
    wait -n
    echo "ERROR: an upload loop exited; restarting" >&2
    exit 1
fi

status=0
for kind in clips screenshots; do
    upload "$kind" 10s || status=1
    echo "$kind: $(pending "$kind") file(s) waiting locally"
done
exit "$status"
