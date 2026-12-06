#!/bin/bash
# Starts the storyBoard server (http://localhost:8100): loads the keys and the venv via
# setup.sh, then runs server.py. Extra arguments go to server.py, e.g.  ./run.sh --port 9000
#
#   ./run.sh --app    opens storyBoard in its own window, maximized. Closing the window stops
#                     the server. If a server is already running on that port, the window just
#                     opens on it and closing leaves that server running.
#                     On a Mac it's storyBoard.app (its own Dock icon; built from
#                     app/storyBoard.swift the first time, with Xcode's swiftc). Elsewhere, or
#                     if that can't be built, Chrome/Edge/Brave/Chromium in app mode.
#   --app=chrome      always use the Chrome-style window
cd "$(dirname "$0")" || exit 1

app=0 args=() port=8100 prev=""
for a in "$@"; do
  case "$a" in
    --app) app=1; continue ;;
    --app=chrome) app=chrome; continue ;;
    --port=*) port="${a#--port=}" ;;
  esac
  [ "$prev" = "--port" ] && port="$a"
  prev="$a"
  args+=("$a")
done

source ./setup.sh
[ -x .venv/bin/python ] || exit 1
[ "$app" = 0 ] && exec .venv/bin/python server.py "${args[@]}"

url="http://localhost:$port"
up() { curl -s -o /dev/null --max-time 1 "$url/api/projects"; }

browser=""
for b in "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
         "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" \
         "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser" \
         "/Applications/Chromium.app/Contents/MacOS/Chromium" \
         "$(command -v google-chrome chromium chromium-browser 2>/dev/null | head -1)"; do
  [ -n "$b" ] && [ -x "$b" ] && { browser="$b"; break; }
done

server=""
stop() {
  if [ -n "$server" ] && kill -0 "$server" 2>/dev/null; then
    echo "Stopping the storyBoard server."
    kill "$server" 2>/dev/null
    wait "$server" 2>/dev/null
  fi
}
trap 'stop; exit 130' INT TERM

if up; then
  echo "A server is already running on $url; opening a window on it (closing it won't stop that server)."
else
  .venv/bin/python server.py "${args[@]}" &
  server=$!
  for _ in $(seq 1 60); do
    up && break
    kill -0 "$server" 2>/dev/null || { echo "The server didn't start."; exit 1; }
    sleep 0.5
  done
  up || { echo "The server didn't answer on $url."; stop; exit 1; }
fi

# The native window (Mac): built when missing or older than its source.
native=storyBoard.app/Contents/MacOS/storyBoard
if [ "$app" = 1 ] && [ "$(uname)" = Darwin ]; then
  stale=0
  [ -x "$native" ] || stale=1
  for f in app/storyBoard.swift app/make_icon.py app/build.sh; do [ "$f" -nt "$native" ] && stale=1; done
  if [ "$stale" = 1 ]; then
    if command -v swiftc >/dev/null; then
      echo "Building the storyBoard app window (once)..."
      app/build.sh >/dev/null || { echo "Couldn't build it; using a Chrome-style window."; rm -f "$native"; }
    else
      echo "No swiftc (Xcode tools), so no storyBoard app; using a Chrome-style window."
    fi
  fi
  if [ -x "$native" ]; then
    "$native" "$url" >/dev/null 2>&1 &
    win=$!
    trap 'kill "$win" 2>/dev/null; stop; exit 130' INT TERM
    echo "storyBoard is open in its own window. Close the window (or press Ctrl-C here) to stop."
    while kill -0 "$win" 2>/dev/null; do sleep 1; done   # the app quits when its window closes
    stop
    exit 0
  fi
fi

if [ -z "$browser" ]; then
  echo "No Chrome, Edge, Brave or Chromium found, so no app window: opening $url in your browser."
  echo "Press Ctrl-C here to stop the server."
  open "$url" 2>/dev/null || xdg-open "$url" 2>/dev/null
  [ -n "$server" ] && wait "$server"
  exit
fi

# Its own browser profile, so it's a separate browser process (your normal browser's windows and
# tabs aren't touched).
profile="$HOME/.storyboard-app"
"$browser" --app="$url" --user-data-dir="$profile" --no-first-run --no-default-browser-check \
  --start-maximized >/dev/null 2>&1 &
win=$!
trap 'kill "$win" 2>/dev/null; stop; exit 130' INT TERM
echo "storyBoard is open in its own window. Close the window (or press Ctrl-C here) to stop."

# On a Mac the browser keeps running after its last window closes, so watch the page instead:
# every open page holds a connection to the server (/api/app/live). Once a page has been seen,
# no open page for ~3 s (a reload reconnects well within that) means the window was closed.
pages() { curl -s --max-time 1 "$url/api/app/pages" | sed -n 's/.*"open": *\([0-9]*\).*/\1/p'; }
seen=0 gone=0
while kill -0 "$win" 2>/dev/null; do
  sleep 1
  n=$(pages)
  [ -z "$n" ] && { [ -n "$server" ] && ! kill -0 "$server" 2>/dev/null && break; continue; }
  if [ "$n" -gt 0 ]; then seen=1 gone=0
  elif [ "$seen" = 1 ]; then
    gone=$((gone + 1))
    [ "$gone" -ge 3 ] && break
  fi
done
kill "$win" 2>/dev/null  # quits that browser (only the storyBoard profile's)
stop
exit 0
