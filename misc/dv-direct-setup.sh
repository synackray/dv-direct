#!/usr/bin/env bash
# dv-direct-setup: asks for the Jellyfin, Radarr and Sonarr details, saves them,
# and checks the tools, the connections and the media folders.
# Re-run it any time; press Enter to keep a value.
#
# Copyright (c) 2026 Raymond Beaudoin (synackray)
# License: MIT | https://github.com/synackray/dv-direct/raw/main/LICENSE
set -Eeuo pipefail
export DV_DIRECT_DATA=${DV_DIRECT_DATA:-/var/lib/dv-direct}
# "pct exec" runs with a minimal PATH.
export PATH="/usr/local/bin:$PATH"

current() { dv-direct settings | jq -r --arg k "$1" '.[$k]'; }

ask() {  # ask <key> <prompt> [secret]
  local key=$1 prompt=$2 secret=${3:-} cur val
  cur=$(current "$key")
  if [[ -n $secret ]]; then
    [[ -n $cur ]] && prompt+=" [keep current]"
    read -rsp "$prompt: " val; echo
  else
    read -rp "$prompt [${cur}]: " val
  fi
  [[ -n $val ]] && dv-direct settings "$key=$val" >/dev/null
  return 0
}

echo "Jellyfin: Dashboard > API Keys > +"
ask jellyfin_url "Jellyfin URL (e.g. http://<host>:8096)"
ask jellyfin_key "Jellyfin API key" secret
echo "Radarr: Settings > General > API Key"
ask radarr_url "Radarr URL, e.g. http://<host>:7878 (empty to skip)"
ask radarr_key "Radarr API key" secret
echo "Sonarr: Settings > General > API Key"
ask sonarr_url "Sonarr URL, e.g. http://<host>:8989 (empty to skip)"
ask sonarr_key "Sonarr API key" secret
echo "Subtitles: languages to extract next to converted films, e.g. eng,ita (empty = all)."
echo "Forced tracks and tracks with no language are always kept."
ask subtitle_languages "Subtitle languages"
echo
if [[ "$(current admin_password_hash)" == "" ]]; then
  echo "Web UI login (user: $(current admin_user))"
  dv-direct password
else
  read -rp "Change the web UI password? [y/N]: " yn
  [[ $yn == [yY]* ]] && dv-direct password
fi
echo
dv-direct test || true
echo
echo "Next: dv-direct scan && dv-direct run --dry-run"
