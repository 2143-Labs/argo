#!/bin/bash
# Runs the official management script inside tmux so `console <cmd>` can type into
# the server console, streams the server output to the container log, and turns
# SIGTERM into the console command `exit`, which saves the world before quitting.
set -uo pipefail
out=/tmp/tml-output
rm -f "$out"
mkfifo "$out"
cat "$out" &
# ISDOCKER=1: the script detects containers only by /.dockerenv or /run/.containerenv,
# neither of which exists under containerd (k3s). Without it, `start` looks for the
# server under --folder instead of ~/server and exits "not installed".
tmux new-session -d -s tml -x 200 -y 50 \
  "cd /home/tml && ISDOCKER=1 ./manage-tModLoaderServer.sh start --folder /tModLoader 2>&1 | tee $out"
shutdown() {
  echo "tml-entrypoint: SIGTERM, sending exit"
  tmux send-keys -t tml "exit" Enter
}
trap shutdown TERM INT
# The session ends when the server process ends (exit, crash). Polling has no lost-
# signal race, and `sleep & wait` keeps the trap responsive. A crash exits the
# container, so the kubelet restarts it.
while tmux has-session -t tml 2>/dev/null; do
  sleep 2 &
  wait $! || true
done
echo "tml-entrypoint: server session ended"
