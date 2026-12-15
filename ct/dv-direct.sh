#!/usr/bin/env bash
_CS_DEFAULT_URL="https://raw.githubusercontent.com/synackray/dv-direct/main"
# ^ This repo's raw base. It must be set before build.func is sourced below,
#   which is the only thing keeping the engine from looking in ProxmoxVE.
#   Hosting a fork? Point it at your repo, or set COMMUNITY_SCRIPTS_URL instead.
_cs_boot="${COMMUNITY_SCRIPTS_CORE_DIR:-$(dirname "${BASH_SOURCE[0]}")/../../core}/core/build.func"
source "$_cs_boot" 2>/dev/null || source <(curl -fsSL "${COMMUNITY_SCRIPTS_CORE_URL:-https://raw.githubusercontent.com/community-scripts/core/main}/core/build.func")
# Copyright (c) 2026 Raymond Beaudoin (synackray)
# Author: Raymond Beaudoin (synackray)
# License: MIT | https://github.com/synackray/dv-direct/raw/main/LICENSE
# Source: https://github.com/synackray/dv-direct
#
# Unofficial: not part of community-scripts/ProxmoxVE. It runs on their shared
# engine (community-scripts/core). See README.md for why it is hosted here.

APP="dv-direct"
var_tags="${var_tags:-media;jellyfin;dolby-vision}"
var_cpu="${var_cpu:-2}"
var_ram="${var_ram:-2048}"
# Work space must hold ~2.1x the largest Profile 7 film (250 GB covers ~115 GB films).
var_disk="${var_disk:-250}"
var_os="${var_os:-debian}"
var_version="${var_version:-13}"
var_arm64="${var_arm64:-no}"
var_unprivileged="${var_unprivileged:-1}"
# The media share, bind-mounted from the Proxmox host into the container.
var_media_host="${var_media_host:-}"
var_media_path="${var_media_path:-}"

header_info "$APP"
variables
color
catch_errors

function update_script() {
  header_info
  check_container_storage
  check_container_resources
  if [[ ! -d /opt/dv-direct ]]; then
    msg_error "No ${APP} Installation Found!"
    exit
  fi

  # Containers built with 0.1.0 linked the commands into /usr/local/bin, which
  # "pct exec" doesn't search. Link them into /usr/bin and refresh the helper.
  for f in dv-direct dovi_tool; do
    if [[ -e /usr/local/bin/$f ]]; then
      ln -sf "$(readlink -f "/usr/local/bin/$f")" "/usr/bin/$f"
    fi
  done
  rm -f /usr/local/bin/dv-direct /usr/local/bin/dovi_tool /usr/local/bin/dv-direct-setup
  curl -fsSL "${COMMUNITY_SCRIPTS_URL}/misc/dv-direct-setup.sh" -o /usr/bin/dv-direct-setup &&
    chmod 0755 /usr/bin/dv-direct-setup ||
    msg_warn "Could not refresh /usr/bin/dv-direct-setup"

  if check_for_gh_release "dovi_tool" "quietvoid/dovi_tool"; then
    fetch_and_deploy_gh_release "dovi_tool" "quietvoid/dovi_tool" "prebuild" "latest" "/opt/dovi_tool" "dovi_tool-*-x86_64-unknown-linux-musl.tar.gz"
    ln -sf "$(find /opt/dovi_tool -type f -name dovi_tool | head -1)" /usr/bin/dovi_tool
    msg_ok "Updated dovi_tool"
  fi

  if check_for_gh_release "dv-direct" "synackray/dv-direct"; then
    # Never replace the engine mid-conversion: the swap journal would recover
    # it, but tonight's work on that film would be lost.
    # The engine holds this lock for the whole of a run or a conversion.
    if [[ -e /var/lib/dv-direct/engine.lock ]] && ! flock -n /var/lib/dv-direct/engine.lock true; then
      msg_error "A conversion is running. Try again after it finishes."
      exit
    fi
    msg_info "Stopping Service"
    systemctl stop dv-direct
    msg_ok "Stopped Service"

    fetch_and_deploy_gh_release "dv-direct" "synackray/dv-direct" "tarball" "latest" "/opt/dv-direct"
    msg_info "Updating Python Environment"
    /opt/dv-direct-venv/bin/pip install -q --upgrade "/opt/dv-direct[web,notify]"
    msg_ok "Updated Python Environment"

    msg_info "Starting Service"
    systemctl start dv-direct
    msg_ok "Started Service"
    msg_ok "Updated successfully!"
  fi
  exit
}

start
build_container
description

# --- Media share --------------------------------------------------------------
# The share is mounted on the host (CIFS, uid=100000 = container root) and
# bind-mounted into the container, the same way as the Jellyfin and Radarr LXCs.
if [[ -z "$var_media_host" && -t 0 ]]; then
  read -rp "Media share path on this host (e.g. /mnt/pve/<storage>): " var_media_host
fi
if [[ -z "$var_media_path" && -t 0 ]]; then
  read -rp "Media path inside the container [/mnt/media]: " var_media_path
fi
var_media_path="${var_media_path:-/mnt/media}"
MOUNT_CMD="pct set ${CTID} -mp0 <host-path>,mp=${var_media_path} && pct reboot ${CTID}"

if pct config "$CTID" | grep -q '^mp0:'; then
  msg_warn "mp0 is already set on CT ${CTID}; leaving it as is"
elif [[ -z "$var_media_host" ]]; then
  msg_warn "No media share given. Mount it into the container with:"
  echo -e "${TAB}${BGN}${MOUNT_CMD}${CL}"
elif [[ -d "$var_media_host" ]]; then
  msg_info "Mounting ${var_media_host} at ${var_media_path}"
  pct set "$CTID" -mp0 "${var_media_host},mp=${var_media_path}"
  pct reboot "$CTID"
  for _ in $(seq 1 30); do
    pct exec "$CTID" -- test -d "$var_media_path" 2>/dev/null && break
    sleep 2
  done
  msg_ok "Mounted ${var_media_host} at ${var_media_path}"
else
  msg_warn "${var_media_host} doesn't exist on this host. Mount the share, then run:"
  echo -e "${TAB}${BGN}${MOUNT_CMD/<host-path>/${var_media_host}}${CL}"
fi

if [[ "$var_media_path" != "/mnt/media" ]]; then
  pct exec "$CTID" -- dv-direct settings "media_root=${var_media_path}" \
    "library_paths=${var_media_path}/movies,${var_media_path}/shows,${var_media_path}/music-videos" \
    "archive_path=${var_media_path}/_originals" >/dev/null
fi

msg_ok "Completed successfully!\n"
echo -e "${CREATING}${GN}${APP} setup has been successfully initialized!${CL}"
echo -e "${INFO}${YW}Open the container console (from this host shell):${CL}"
echo -e "${TAB}${BGN}pct enter ${CTID}${CL}"
echo -e "${INFO}${YW}Add the API keys and check the setup:${CL}"
echo -e "${TAB}${BGN}dv-direct-setup${CL}"
echo -e "${INFO}${YW}Then see what it would convert, without changing anything:${CL}"
echo -e "${TAB}${BGN}dv-direct run --dry-run${CL}"
echo -e "${INFO}${YW}The nightly run is off until you turn it on. Web UI:${CL}"
echo -e "${TAB}${GATEWAY}${BGN}http://${IP}:8095${CL}"
