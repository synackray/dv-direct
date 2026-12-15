# dv-direct

> [!IMPORTANT]
> **This is not a Community Scripts script.** It is a personal project that I maintain on a best-effort basis. The installer runs on the [Community Scripts](https://community-scripts.org) engine, but the Community Scripts project has not reviewed it and does not support it. Please report problems [here](https://github.com/synackray/dv-direct/issues), not to Community Scripts.

dv-direct makes Dolby Vision films direct play on TVs that can't play Dolby Vision in an MKV. It remuxes them to MP4 overnight without re-encoding the video, and it keeps the original for 30 days in case you want it back.

I wrote it for an LG G3 on webOS 23. That TV refuses Dolby Vision in MKV, so Jellyfin remuxes the film on the fly to HLS with fMP4 segments. The LG player then freezes when you pause or seek. The same film in an MP4 direct plays, keeps Dolby Vision and seeks normally. I didn't want to update the TV to webOS 25, and I didn't want to strip Dolby Vision down to HDR10, so this converts the library once and then keeps up with new downloads each night.

## Status

The engine, the command line tool, the web UI and the LXC installer are done. It has converted its first films on an LG G3 with Dolby Vision, seeking and resume all working.

## What it does to a file

Only Dolby Vision films in an MKV are changed. Everything else in the library is scanned and reported, but left alone.

- **Profile 5 and 8:** the video is copied into an MP4 as it is.
- **Profile 7 (disc backups):** the Dolby Vision metadata is converted to Profile 8.1 with `dovi_tool -m 2 convert --discard`, then the film is remuxed to MP4. The TV can't use the enhancement layer, so it is dropped.
- **Audio:** every track is kept, in the original order, with its track name and the default track. Tracks that MP4 can hold are copied as they are. TrueHD and PCM can't go in an MP4 reliably, so those tracks are converted to E-AC3 (5.1 at 768 kb/s, 7.1 is downmixed to 5.1) and marked `[E-AC3]` in their name. This is the only thing dv-direct ever re-encodes. Set `audio_transcode=drop` to leave those tracks out instead.
- **Subtitles:** each subtitle track becomes a sidecar file next to the MP4, named `<file>.<lang>[.sdh][.forced].<ext>`. Text subtitles become `.srt` or `.ass`, PGS becomes `.sup` and VobSub becomes `.idx` and `.sub`. To keep only some languages, set `subtitle_languages`, for example `eng,ita`. Forced tracks and tracks with no language are always kept.
- **File name:** the MP4 keeps the name Radarr or Sonarr gave the MKV. Only the extension changes.

## How it keeps the library safe

The MP4 is built on the container's local disk and checked before the original is touched. The check compares the duration, the audio tracks and the number of video frames, and it confirms that Dolby Vision is present in the MP4. If any of that fails, the original stays where it is and the file is not tried again until it changes.

When the check passes, the original moves to `/mnt/media/_originals/YYYY-MM-DD/<same path>` and the MP4 takes its place. Each step of that swap is recorded before it happens. If the container stops halfway, the next start puts the original back. Every swap is also written to `manifest.tsv` in the archive folder, and any swap can be restored with one command.

Archived originals are deleted after 30 days.

It also stays out of the way of anyone watching:

- It runs one film at a time, from 02:00, and it doesn't start a new film after 04:00.
- It stops for the night if anyone is watching something in Jellyfin.
- It never swaps a film that is playing. If Jellyfin can't be reached, it doesn't swap at all.
- After a swap, it asks Radarr or Sonarr to rescan the film and tells Jellyfin which file changed.

## Why this isn't in Community Scripts

Community Scripts packages existing self-hosted apps. dv-direct is my own app, written for one problem on one TV, and it is far too new for their [script request requirements](https://github.com/community-scripts/ProxmoxVE/blob/main/.github/DISCUSSION_TEMPLATE/request-script.yml). I still wanted it to install and update like any other Community Scripts LXC, so the `ct/` and `install/` scripts use their shared engine.

What this means for you:

- **Support comes from this repo only.** The Community Scripts maintainers have not reviewed these scripts and can't help with them.
- **The engine is loaded live from `community-scripts/core@main`.** A change to the engine could break the installer before I notice. To pin it, set `COMMUNITY_SCRIPTS_CORE_URL` to a commit you have tested, as in [lxc-reostream](https://github.com/synackray/lxc-reostream#forking-and-pinning).
- **Read the scripts before you run them.** The install command runs code from a personal GitHub repository as root on your Proxmox host. The scripts are short: [`ct/dv-direct.sh`](ct/dv-direct.sh), [`install/dv-direct-install.sh`](install/dv-direct-install.sh) and [`misc/dv-direct-setup.sh`](misc/dv-direct-setup.sh).
- **It moves and deletes media files.** It only does so after checking the MP4, and it keeps every original for 30 days. Run the dry run first and convert one film by hand before you turn on the nightly run.

## Install

Run this in the **Proxmox VE host shell**:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/synackray/dv-direct/main/ct/dv-direct.sh)"
```

Choose **Default** or **Advanced** settings in the dialog. When the container is built, the script asks for two paths:

| Prompt | Default | What it is |
|---|---|---|
| Media share path on this host | none | Where the media share is mounted on the Proxmox host, for example `/mnt/pve/<storage>` |
| Media path inside the container | `/mnt/media` | Where the container sees it. Use the same path as Jellyfin and Radarr |

It adds the share as `mp0` and restarts the container. If you leave the host path empty, or it doesn't exist yet, it prints the `pct set` command to run once the share is mounted. You can skip the prompts by setting `var_media_host` and `var_media_path`.

The paths have to match what Jellyfin, Radarr and Sonarr see. dv-direct tells them which file changed by its path, so a film at `/mnt/media/movies/...` here must be at the same path for them.

The container runs as root inside an unprivileged LXC. That is what lets it write to a CIFS share mounted on the host with `uid=100000`.

## Defaults

| Setting | Value |
|---|---|
| OS | Debian 13 |
| CPU | 2 cores |
| RAM | 2 GB |
| Disk | 250 GB |
| Container | Unprivileged |
| Architecture | amd64 |

The disk is the work space. A film is converted on local disk before it is copied back to the share, and a Profile 7 conversion needs about 2.1 times the size of the film. That covers films up to about 115 GB. If the dry run says a film needs more space, grow the disk from the host with `pct resize <CTID> rootfs <size>G`. The film is skipped, not failed, until there is room. Every value can be changed in Advanced mode or with `var_*` environment variables.

## First run

Open the container console from the Proxmox host with `pct enter <CTID>`, then:

1. Add the Jellyfin, Radarr and Sonarr details and set the web UI password. The helper asks for each one, saves them and then checks the tools, the connections and the media folders:

   ```bash
   dv-direct-setup
   ```

   The Jellyfin key is required. Without it, dv-direct can't tell whether someone is watching, so it won't swap any file.

2. See what it would do, without changing anything:

   ```bash
   dv-direct run --dry-run
   ```

   The first scan reads the header of every file in the library, so it takes a while on a large share. It prints its progress as it goes. Later scans only read new or changed files.

3. Try one film and check it on the TV:

   ```bash
   dv-direct convert "/mnt/media/movies/Title (Year)/Title (Year).mkv"
   ```

4. When you are happy with the result, turn on the nightly run:

   ```bash
   dv-direct settings nightly_enabled=true
   ```

   The nightly run is off after install on purpose. Nothing in your library changes until you convert a film yourself or turn it on.

Every command also works from the host as `pct exec <CTID> -- dv-direct ...`, which is handy in scripts.

## Notifications

Notifications are optional. dv-direct uses [Apprise](https://github.com/caronc/apprise), so one setting covers ntfy, Gotify, Home Assistant, email and many others. By default it only sends a message when a film fails.

```bash
dv-direct settings "notify_url=hassio://<home-assistant-host>/<long-lived-token>"
dv-direct settings notify_on=failures      # failures | runs | never
```

## Update

Run this inside the container console:

```bash
update
```

You can also re-run the install command from the Proxmox host and choose the update option. The update checks the latest releases of dv-direct and dovi_tool and only updates what has a newer release. It refuses to update while a film is being converted. Your settings and history are kept.

## Paths

| Path | Purpose |
|---|---|
| `/opt/dv-direct` | Application (replaced on update) |
| `/opt/dv-direct-venv` | Python environment (replaced on update) |
| `/var/lib/dv-direct/dv-direct.db` | Settings, scan cache, history and the swap journal |
| `/var/lib/dv-direct/work` | Work space for the film being converted |
| `/var/lib/dv-direct/logs/jobs` | One log per film |
| `/mnt/media/_originals` | Archived originals and `manifest.tsv` |
| `/usr/bin/dv-direct-setup` | Setup helper |

## Service management

```bash
systemctl status dv-direct
systemctl restart dv-direct
journalctl -u dv-direct -f
```

## Web UI

The web UI is at `http://<container-ip>:8095`. Set its password with `dv-direct password` in the container console. `dv-direct-setup` asks for it the first time.

- **Dashboard:** what is running right now, who is watching, the queue, the last run, recent films, and the switch for the nightly run.
- **Queue:** the films waiting to convert, in order. Move a film up or down, exclude it, or convert it now. Failed and excluded films are listed underneath with a button to put them back.
- **Library:** every file the scanner has seen, with search, a filter by status, and what dv-direct would do with each one and why.
- **Archive:** each converted film with the days left on its original, and buttons to restore it or delete the original early.
- **History:** every run and every film, with the log for each.
- **Settings:** connections (with a test button), schedule, subtitle languages, audio handling, folders and notifications.

There is one login. The UI is meant for your own network, so don't expose it to the internet.

## Command line

```bash
dv-direct scan              # probe new or changed files
dv-direct list -v           # what needs converting, and why
dv-direct plan <file>       # exactly what would happen to one file
dv-direct run --dry-run     # what tonight's run would do, without changing anything
dv-direct convert <file>    # convert one file now (still checks Jellyfin)
dv-direct archive           # archived originals and the days left on each
dv-direct restore <id>      # put an original back and exclude it from future runs
dv-direct retry <file>      # put a failed or excluded film back in the queue
dv-direct cleanup --list    # archive folders past retention
dv-direct test              # check the tools and the connections
```

## Target devices

The rules for what a TV can play are kept as data in [`src/dvdirect/profiles/`](src/dvdirect/profiles/). The first profile is LG webOS 23. Adding another TV should only need a new profile file.

## Development

```bash
pip install -e '.[test,web]'
pytest
```

The tests need `ffmpeg`, `x265`, `mkvtoolnix` and `dovi_tool`. They build small synthetic Dolby Vision films (Profiles 5, 7 and 8) with [`tests/fixtures/make_samples.sh`](tests/fixtures/make_samples.sh) and run each one through a full conversion, restore and rollback. The Profile 7 test sample is cut from [dovi_tool](https://github.com/quietvoid/dovi_tool)'s own test assets (MIT).

## License

MIT. See [LICENSE](LICENSE). The web UI includes [htmx](https://htmx.org) (0BSD) in `src/dvdirect/web/static/`.
