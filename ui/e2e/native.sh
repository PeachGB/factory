#!/usr/bin/env bash
# Opens the real Tauri window on a virtual display and saves what it shows.
#   ui/e2e/native.sh OUT.png [APP_BINARY]
# Needs Xvfb and WebKitWebDriver; point XVFB and WEBDRIVER at them when they are not on PATH.
set -euo pipefail

out=${1:?usage: native.sh OUT.png [APP_BINARY]}
here=$(cd "$(dirname "$0")/.." && pwd)
app=${2:-$here/src-tauri/target/debug/factory-graph-app}
xvfb=${XVFB:-Xvfb}
webdriver=${WEBDRIVER:-WebKitWebDriver}
port=${WEBDRIVER_PORT:-4555}
display=${E2E_DISPLAY:-:97}
url=http://127.0.0.1:$port/session

pids=()
session=
cleanup() {
  [[ -n $session ]] && curl -s -m 5 -X DELETE "$url/$session" >/dev/null || true
  for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done
}
trap cleanup EXIT

"$xvfb" "$display" -screen 0 1440x900x24 -nolisten tcp >/dev/null 2>&1 & pids+=($!)
sleep 1
unset WAYLAND_DISPLAY
export DISPLAY=$display GDK_BACKEND=x11 LIBGL_ALWAYS_SOFTWARE=1 LANG=es_AR.UTF-8
export TAURI_AUTOMATION=true TAURI_WEBVIEW_AUTOMATION=true
dbus-run-session -- "$webdriver" --port="$port" >/dev/null 2>&1 & pids+=($!)
sleep 2

value() { python3 -c 'import json,sys; v=json.load(sys.stdin)["value"]; print(v["sessionId"] if isinstance(v, dict) else json.dumps(v, ensure_ascii=False))'; }

caps=$(python3 -c 'import json,sys; print(json.dumps({"capabilities":{"alwaysMatch":{"webkitgtk:browserOptions":{"binary":sys.argv[1],"args":[]}}}}))' "$app")
session=$(curl -sf -m 30 -X POST "$url" -H 'content-type: application/json' -d "$caps" | value)
sleep "${E2E_SETTLE:-3}"
curl -sf -m 10 -X POST "$url/$session/execute/sync" -H 'content-type: application/json' \
  -d '{"script":"return [location.href, innerWidth, innerHeight, document.body.innerText]","args":[]}' | value
mounted=$(curl -sf -m 10 -X POST "$url/$session/execute/sync" -H 'content-type: application/json' \
  -d '{"script":"return Boolean(document.querySelector(\".shell, .gate\"))","args":[]}' 2>/dev/null | value || true)
if [[ "$mounted" != "true" ]]; then
  echo "native.sh: the app window did not mount (blank page)" >&2
  exit 1
fi
curl -sf -m 20 "$url/$session/screenshot" \
  | python3 -c 'import base64,json,sys; open(sys.argv[1],"wb").write(base64.b64decode(json.load(sys.stdin)["value"]))' "$out"
