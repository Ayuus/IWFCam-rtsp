# IWFCam → RTSP

Bridge for cheap cameras that work with the **IWFCam app** and have no RTSP or
ONVIF. It speaks the camera's UDP "TEG" protocol, reassembles the H.264 video
(and the audio), and republishes it as a normal RTSP stream through MediaMTX
(ffmpeg `-c copy`, video is not re-encoded). Frigate, VLC, Home Assistant,
Blue Iris, etc. can then use the camera.

```
camera --UDP 10104--> iwfcam bridge (Python) --> ffmpeg --> MediaMTX --> rtsp://host:8554/cam
```

This project builds on the work credited at the bottom of this page.

## Tested camera

Developed and tested with this camera from AliExpress, which works with the
IWFCam app:
<https://aliexpress.com/item/1005013388707782.html>

Other cameras that use the IWFCam app may work too, but only this one has been
tested. Sellers change hardware without changing the listing, so there is no
guarantee that a camera bought later behaves the same.

## This camera speaks H.264

The projects this one is based on target cameras that stream **MJPEG** and have
to convert every frame (transcode) to make it usable. The camera this bridge was
developed for already delivers **H.264** directly: after the normal handshake
the stream is switched to H.264 with a second request (stream mode 3). The
bridge therefore does not decode or re-encode anything. It only reassembles the
packets and hands the H.264 data to MediaMTX unchanged (ffmpeg `-c copy`), which
costs almost no CPU. Audio (IMA-ADPCM) is converted to AAC.

If your camera does MJPEG instead, it is probably one of the (older) models the
credited projects were written for.

## Before you start

- You need the camera's **IP address** (router, or the IWFCam app). Give it a
  fixed IP (DHCP reservation).
- The camera accepts **one viewer at a time**. Close the IWFCam app on your
  phone while the bridge runs, and run only one bridge.
- The container must use **host networking** (`network_mode: host`). The camera
  sends its video (UDP) straight to the machine running the container, which
  does not work behind Docker Desktop's NAT on Windows/macOS. Use Linux or a
  NAS.
- The stream has **no authentication**. Keep it on your LAN.

Result: `rtsp://<host-ip>:8554/cam` (H.264 1280x720 + AAC audio).

## Install with Docker Compose (command line)

On any Linux machine with Docker and the compose plugin:

```bash
git clone https://github.com/Ayuus/IWFCam-rtsp.git
cd IWFCam-rtsp
nano docker-compose.yml        # set CAM_IP to your camera's IP
docker compose up -d --build
docker compose logs -f         # look for "handshake ok" and "last 10s: ..."
```

Update later: `git pull && docker compose up -d --build`.
Stop: `docker compose down`.

Test with VLC (Media → Open Network Stream): `rtsp://<host-ip>:8554/cam`

### Without a build on the target machine

If the target (for example a NAS) should not download and build anything,
build once on another amd64/arm64 machine (matching the target's CPU) and move
the image:

```bash
# on the build machine
docker build -t iwfcam-rtsp .
docker save iwfcam-rtsp -o iwfcam-rtsp.tar

# on the target
docker load -i iwfcam-rtsp.tar
```

Then use a compose file that only refers to the image (no `build:`):

```yaml
services:
  iwfcam:
    image: iwfcam-rtsp
    container_name: iwfcam
    restart: unless-stopped
    network_mode: host
    environment:
      CAM_IP: 192.168.1.50     # your camera
```

and run `docker compose up -d` (without `--build`).

## Install on a Synology NAS (Container Manager, DSM 7.2+)

Building on the NAS downloads several hundred MB, so it is easier to build the
image on a PC and import it as a file.

1. **Build and export the image on a PC with Docker** (see the section above):
   `docker build -t iwfcam-rtsp .` then `docker save iwfcam-rtsp -o iwfcam-rtsp.tar`.
   The PC and the NAS must have the same CPU architecture (most Synology
   *Plus* models are amd64; many other models are arm64 — check DSM →
   Control Panel → Info Center).
2. **Import the image.** Container Manager → **Image** → **Add** → **Import
   from file** → choose `iwfcam-rtsp.tar`. Do not unpack the `.tar` itself.
3. **Create the project.** In File Station create a folder, for example
   `/docker/iwfcam`. In Container Manager → **Project** → **Create**:
   - Project name: `iwfcam`
   - Path: `/docker/iwfcam`
   - Source: *Create docker-compose.yml* and paste:

     ```yaml
     services:
       iwfcam:
         image: iwfcam-rtsp
         container_name: iwfcam
         restart: unless-stopped
         network_mode: host
         environment:
           CAM_IP: 192.168.1.50     # your camera
     ```

   - Next, finish. The project starts right away.
4. **Check the log.** Container Manager → **Container** → `iwfcam` → **Log**.
   You should see `handshake ok`, `ffmpeg started ... (with audio)` and every
   10 seconds `last 10s: ... video frames ok, 0 damaged ...`.
5. **Test.** VLC: `rtsp://<NAS-IP>:8554/cam`.

To update: stop and delete the project, delete the old image (Image →
`iwfcam-rtsp` → Delete), import the new `.tar`, and create the project again.
Starting a container with *Run* from the image page (instead of the project)
does not work: it has no `CAM_IP`.

If port 8554 is already in use on the NAS, stop whatever uses it first.

## Frigate

(With several cameras, add one `go2rtc` stream and one `cameras:` entry per
camera, using `/front`, `/garage`, ... instead of `/cam`.)

```yaml
go2rtc:
  streams:
    iwfcam: rtsp://HOST-IP:8554/cam   # with login: rtsp://user:pass@HOST-IP:8554/cam

cameras:
  iwfcam:
    ffmpeg:
      inputs:
        - path: rtsp://127.0.0.1:8554/iwfcam
          input_args: preset-rtsp-restream
          roles: [detect, record]
      output_args:
        record: preset-record-generic-audio-aac   # only if you want audio
    detect:
      width: 1280
      height: 720
      fps: 5
```

Running the bridge on a separate machine (NAS) keeps it away from the Frigate
server.

## Several cameras

One container can serve several cameras. Instead of `CAM_IP` set `CAMERAS`
to a list of `name=ip` pairs:

```yaml
    environment:
      CAMERAS: front=192.168.1.21,garage=192.168.1.22
```

Each camera gets its own stream, named after the camera:
`rtsp://<host-ip>:8554/front` and `rtsp://<host-ip>:8554/garage`. Names may
contain letters, digits, `-` and `_`. With only `CAM_IP` the stream is called
`cam`, as before. If one camera uses a different token, add it after the IP:
`garage=192.168.1.22:0123456789ab`. In the log every line starts with the
camera name, for example `[front] handshake ok ...`.

Every camera still accepts only one viewer at a time. Give each camera a fixed
IP, and keep the camera count modest: all of them share the host's wifi/LAN
and one (small) Python process, ffmpeg only copies the video.

## Password-protect the stream

By default anyone on your LAN can watch `rtsp://<host-ip>:8554/cam`. To require
a login, set both variables in the compose file / project:

```yaml
    environment:
      CAM_IP: 192.168.1.50
      RTSP_USER: viewer
      RTSP_PASS: choose-a-password
```

The stream is then `rtsp://viewer:choose-a-password@<host-ip>:8554/cam`
(use this URL in Frigate and VLC). The bridge itself publishes from inside the
container and needs no login. Notes:

- Special characters in the password must be percent-encoded in the URL
  (`#` = `%23`, `@` = `%40`, `$` = `%24`). Letters and digits avoid this.
  A single quote (`'`) is not allowed, and MediaMTX rejects some other
  characters too.
- RTSP sends the password unencrypted over the LAN: this keeps casual viewers
  out, it is not strong security. Do not expose port 8554 to the internet.

## Settings (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `CAM_IP` | – | IP of a single camera, published as `/cam` |
| `CAMERAS` | – | several cameras: `name=ip,name=ip`, published as `/name` (use this or `CAM_IP`) |
| `RTSP_USER` / `RTSP_PASS` | - (no login) | username and password to watch the stream (see below) |
| `CAM_ON_LOSS` | `show` | lost video data: `show` keeps playing with blocks until the next keyframe, `freeze` holds the last good picture instead |
| `TZ` | - | your time zone, for example `Europe/Amsterdam`; the bridge then sets the camera clock (the time shown in the picture) on connect and every hour |
| `CAM_SET_TIME` | 1 if `TZ` is set | `0` = never touch the camera clock |
| `CAM_AUDIO` | 1 | `0` = leave audio out |
| `CAM_STREAM_MODE` | 3 | 3 = H.264 |
| `CAM_TOKEN` | `9e8040834b3a` | default token used by these cameras |
| `UDP_PORT` | 0 (random) | fixed local UDP port |
| `ADVERTISE_IP` | auto | address the camera sends video to |
| `RTSP_PUBLISH_BASE` | `rtsp://127.0.0.1:8554` | where ffmpeg publishes (camera name is appended) |

## Troubleshooting

- **`error: set CAMERAS (name=ip,...) or CAM_IP`**: neither `CAM_IP` nor `CAMERAS` is set.
  Use the project / compose file above, not *Run* on the image.
- **`no video for 8s, reconnecting`**: the camera is busy (IWFCam app or a
  second bridge is connected) or has just been restarted. It can need a few
  reconnects (about 8 s each); the bridge retries by itself.
- **`handshake ok` over and over but never any video**: the camera is stuck,
  usually after a session of the IWFCam app. Reconnecting does not help (the
  bridge waits longer between attempts and logs a hint); close the app and
  power-cycle the camera. (The camera loses its clock on a power cycle; with
  `TZ` set the bridge sets it again.)
- **`ffmpeg does not accept data ... restarting it`**: the RTSP server or a
  reader blocked the stream; the bridge restarts ffmpeg by itself.
- **No video at all in a normal Docker (bridge) network**: use
  `network_mode: host`.
- **Blocky or smeared picture, or a frozen picture**: video data gets lost
  between camera and host (the camera uses UDP without retransmission). Check
  the log line `last 10s: ... damaged`. `packets dropped by this host` above 0
  means the receive buffer is too small (raise `net.core.rmem_max` on the
  host); 0 means the loss is in the wifi or network. With `CAM_ON_LOSS: freeze`
  you get a still picture instead of blocks. If a browser player stalls on the
  damaged frames, use `freeze` too.

## How it works / limitations

- Tested on one camera (see above): H.264 1280x720, about 24 fps, LAN (station) mode.
- The camera sends packets slightly out of order; the bridge reorders them
  within a short window.
- The H.264 stream has no timing, so ffmpeg stamps frames with their arrival
  time.
- Audio is IMA-ADPCM 8 kHz mono from the camera, published as AAC 16 kHz mono.
- The default token `9e8040834b3a` is what these cameras use out of the box.
- Camera control (pan/tilt, settings) is not implemented, except setting the clock.

## Credits

- **[fersatgit/IWFCam](https://github.com/fersatgit/IWFCam)**: the original
  reverse-engineering of the camera's UDP "TEG" protocol (handshake, packet
  layout, frame reassembly), as a Delphi viewer. Everything here starts with
  that work. (Unlicense)
- **[Bedz01/iwfcam-rtsp](https://github.com/Bedz01/iwfcam-rtsp)**: Go port that
  turns the MJPEG stream into RTSP, plus a Python prototype. It showed how to
  bridge the protocol to RTSP. (Unlicense)
- **[MediaMTX](https://github.com/bluenviron/mediamtx)** serves the RTSP
  stream (MIT) and **[FFmpeg](https://ffmpeg.org)** publishes video and audio
  to it.

What this project adds: support for the H.264 variant (stream mode 3 and the
two-step start), audio decoding, tolerance for packets arriving out of order
with resync at keyframes, wall-clock timestamps for ffmpeg, and a ready-to-run
Docker image with install guides for Docker Compose and Synology.

## License

MIT, see [LICENSE](LICENSE).
