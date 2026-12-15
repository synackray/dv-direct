#!/usr/bin/env bash

# Copyright (c) 2026 Raymond Beaudoin (synackray)
# Author: Raymond Beaudoin (synackray)
# License: MIT | https://github.com/synackray/dv-direct/raw/main/LICENSE
# Source: https://github.com/synackray/dv-direct
#
# Unofficial: not part of community-scripts/ProxmoxVE. It runs on their shared
# engine (community-scripts/core). See README.md for why it is hosted here.

source /dev/stdin <<<"$FUNCTIONS_FILE_PATH"
color
verb_ip6
catch_errors
setting_up_container
network_check
update_os

msg_info "Installing Dependencies"
# Debian 13 ships ffmpeg 7.1, new enough for Dolby Vision in MP4.
$STD apt-get install -y ffmpeg mkvtoolnix jq python3 python3-venv
msg_ok "Installed Dependencies"

fetch_and_deploy_gh_release "dovi_tool" "quietvoid/dovi_tool" "prebuild" "latest" "/opt/dovi_tool" "dovi_tool-*-x86_64-unknown-linux-musl.tar.gz"
# /usr/bin, not /usr/local/bin: "pct exec" runs with PATH=/sbin:/bin:/usr/sbin:/usr/bin.
ln -sf "$(find /opt/dovi_tool -type f -name dovi_tool | head -1)" /usr/bin/dovi_tool

fetch_and_deploy_gh_release "dv-direct" "synackray/dv-direct" "tarball" "latest" "/opt/dv-direct"

msg_info "Setting up Python Environment"
python3 -m venv /opt/dv-direct-venv
$STD /opt/dv-direct-venv/bin/pip install --upgrade pip
$STD /opt/dv-direct-venv/bin/pip install "/opt/dv-direct[web,notify]"
ln -sf /opt/dv-direct-venv/bin/dv-direct /usr/bin/dv-direct
msg_ok "Set up Python Environment"

msg_info "Installing Setup Helper"
# COMMUNITY_SCRIPTS_URL is exported into the container by the host and points
# at this repo (or a fork/branch), so the helper comes from the same source.
curl -fsSL "${COMMUNITY_SCRIPTS_URL}/misc/dv-direct-setup.sh" -o /usr/bin/dv-direct-setup
chmod 0755 /usr/bin/dv-direct-setup
msg_ok "Installed Setup Helper"

msg_info "Creating Service"
install -d -m 0700 /var/lib/dv-direct
cat <<EOF >/etc/systemd/system/dv-direct.service
[Unit]
Description=dv-direct: nightly lossless Dolby Vision MKV to MP4 remux, with web UI
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# Runs as container root: the CIFS share is mounted on the host as uid 100000,
# which is root inside an unprivileged container.
Environment=DV_DIRECT_DATA=/var/lib/dv-direct
ExecStart=/opt/dv-direct-venv/bin/dv-direct serve --port 8095
# Lower priority than anything the family is using.
Nice=10
IOSchedulingClass=idle
# A stop between files is clean. A stop mid-film kills ffmpeg; the original is
# untouched and an interrupted swap is rolled back at the next start.
KillMode=mixed
TimeoutStopSec=60
Restart=on-failure
RestartSec=10
NoNewPrivileges=true
ProtectSystem=full
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl enable -q --now dv-direct
msg_ok "Created Service"

motd_ssh
customize
cleanup_lxc
