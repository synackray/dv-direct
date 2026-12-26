#!/usr/bin/env bash
# Builds small synthetic test films for the dv-direct test suite.
#
#   tests/fixtures/make_samples.sh <out-dir>
#
# Needs: ffmpeg, x265, mkvmerge, dovi_tool. Each film is 2 s (48 frames, 24 fps),
# 10-bit HEVC with HDR10 tags, and is muxed with mkvmerge so the Dolby Vision
# configuration record is written the same way as in real MKV releases.
#
#   p8.mkv        DV Profile 8.1, audio ac3+truehd+dts+flac+aac, subs srt x3 + ass (ffmpeg cannot make PGS/VobSub), chapters
#   p5.mkv        DV Profile 5, one E-AC3 track, one "Credits" chapter at 1.5 s
#   p7.mkv        DV Profile 7 (MEL RPU from dovi_tool's own test assets), ac3 + truehd
#   hdr10.mkv     plain HDR10 HEVC, no DV (must be left alone)
#   longsub.mkv   DV Profile 8.1 with a subtitle that ends 4 s after the video
#   longsub_eac3.mkv  the same with an E-AC3 track
#   truehd.mkv    DV Profile 8.1 with TrueHD only (no MP4-safe audio: report only)
#   h264.mp4      SDR H.264 in MP4 (already fine)
#
# p7_mel_rpu.bin is cut from dovi_tool's assets/hevc_tests/regular_rpu_mel.bin
# (MIT, https://github.com/quietvoid/dovi_tool) to 48 frames.
set -Eeuo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out=${1:?usage: make_samples.sh <out-dir>}
mkdir -p "$out"
cd "$out"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

ff() { ffmpeg -nostdin -hide_banner -loglevel error -y "$@"; }
N=48

# --- base layer: 10-bit HEVC with HDR10 signalling -------------------------
ff -f lavfi -i "testsrc2=size=256x144:rate=24,format=yuv420p10le" -frames:v $N \
   -f yuv4mpegpipe -strict -1 "$tmp/src.y4m"
x265 --log-level error --no-progress --input "$tmp/src.y4m" --output-depth 10 --preset ultrafast \
  --colorprim bt2020 --transfer smpte2084 --colormatrix bt2020nc --range limited \
  --master-display "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)" \
  --max-cll "1000,400" --hdr10 --repeat-headers --aud -o "$tmp/bl.hevc"

# --- RPUs and injection ----------------------------------------------------
printf '{"cm_version":"V40","profile":"8.1","length":%d}' $N > "$tmp/g81.json"
printf '{"cm_version":"V40","profile":"5","length":%d}' $N > "$tmp/g5.json"
dovi_tool generate -j "$tmp/g81.json" -o "$tmp/p81.bin" >/dev/null
dovi_tool generate -j "$tmp/g5.json" -o "$tmp/p5.bin" >/dev/null
dovi_tool inject-rpu -i "$tmp/bl.hevc" --rpu-in "$tmp/p81.bin" -o "$tmp/p8.hevc" >/dev/null
dovi_tool inject-rpu -i "$tmp/bl.hevc" --rpu-in "$tmp/p5.bin" -o "$tmp/p5.hevc" >/dev/null
dovi_tool inject-rpu -i "$tmp/bl.hevc" --rpu-in "$here/p7_mel_rpu.bin" -o "$tmp/p7.hevc" >/dev/null

# --- audio and subtitles ---------------------------------------------------
sine() { ff -f lavfi -i "sine=frequency=$1:sample_rate=48000:duration=2" -ac "${3:-2}" "${@:4}" "$tmp/$2"; }
sine 440 a_ac3.ac3 6 -c:a ac3 -b:a 384k
sine 500 a_truehd.thd 2 -c:a truehd -strict -2
sine 550 a_dts.dts 2 -c:a dca -strict -2
sine 600 a_flac.flac 2 -c:a flac
sine 650 a_aac.m4a 2 -c:a aac
sine 700 a_eac3.eac3 6 -c:a eac3

cat > "$tmp/en.srt" <<'EOF'
1
00:00:00,200 --> 00:00:01,500
Hello from the test film.
EOF
cat > "$tmp/fr.srt" <<'EOF'
1
00:00:00,200 --> 00:00:01,500
Panneau.
EOF
ff -i "$tmp/en.srt" -c:s ass "$tmp/en.ass"
cat > "$tmp/chapters.txt" <<'EOF'
CHAPTER01=00:00:00.000
CHAPTER01NAME=Opening
CHAPTER02=00:00:01.000
CHAPTER02NAME=Middle
EOF

mux() { mkvmerge -q "$@" || [[ $? == 1 ]]; }   # exit 1 = warnings only
d="--default-duration 0:24fps"

mux -o p8.mkv --title "Test Film P8" --chapters "$tmp/chapters.txt" \
  $d "$tmp/p8.hevc" \
  --language 0:eng --track-name "0:Surround 5.1" "$tmp/a_ac3.ac3" \
  --language 0:eng --track-name "0:TrueHD Atmos" --default-track-flag 0:0 "$tmp/a_truehd.thd" \
  --language 0:eng --track-name "0:DTS" --default-track-flag 0:0 "$tmp/a_dts.dts" \
  --language 0:ita --track-name "0:Italiano FLAC" --default-track-flag 0:0 "$tmp/a_flac.flac" \
  --language 0:eng --track-name "0:Commentary" --default-track-flag 0:0 "$tmp/a_aac.m4a" \
  --language 0:eng "$tmp/en.srt" \
  --language 0:eng --hearing-impaired-flag 0:1 "$tmp/en.srt" \
  --language 0:fre --forced-display-flag 0:1 "$tmp/fr.srt" \
  --language 0:eng "$tmp/en.ass"

# A lone chapter that doesn't start at 0, as in real WEB releases.
printf 'CHAPTER01=00:00:01.500\nCHAPTER01NAME=Credits\n' > "$tmp/late.txt"
mux -o p5.mkv --chapters "$tmp/late.txt" $d "$tmp/p5.hevc" --language 0:eng "$tmp/a_eac3.eac3"
mux -o p7.mkv $d "$tmp/p7.hevc" \
  --language 0:eng --track-name "0:TrueHD 7.1" "$tmp/a_truehd.thd" \
  --language 0:eng --track-name "0:AC3 5.1" "$tmp/a_ac3.ac3"
mux -o hdr10.mkv $d "$tmp/bl.hevc" --language 0:eng "$tmp/a_ac3.ac3"
# A subtitle that runs 4 s past the end of the film, so the MKV is longer than
# its video and audio (seen on a real Blu-ray release).
printf '1\n00:00:05,000 --> 00:00:06,000\nAfter the end.\n' > "$tmp/late.srt"
mux -o longsub.mkv $d "$tmp/p8.hevc" --language 0:eng "$tmp/a_ac3.ac3" --language 0:eng "$tmp/late.srt"
# The same with E-AC3: ffprobe reports the length of the whole MKV for that track.
mux -o longsub_eac3.mkv $d "$tmp/p8.hevc" --language 0:eng "$tmp/a_eac3.eac3" --language 0:eng "$tmp/late.srt"
mux -o truehd.mkv $d "$tmp/p8.hevc" --language 0:eng "$tmp/a_truehd.thd"
ff -f lavfi -i "testsrc2=size=256x144:rate=24" -f lavfi -i "sine=duration=2" -t 2 \
   -c:v libx264 -pix_fmt yuv420p -c:a aac h264.mp4 2>/dev/null \
  || ff -f lavfi -i "testsrc2=size=256x144:rate=24" -f lavfi -i "sine=duration=2" -t 2 \
       -c:v mpeg4 -c:a aac h264.mp4
echo "samples in $out"
