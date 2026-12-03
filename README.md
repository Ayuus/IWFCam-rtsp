# IWFCam → RTSP

Bridge for cheap IWFCam-app cameras that have no RTSP/ONVIF. It talks the
camera's UDP "TEG" protocol, reassembles the H.264 stream and republishes it as
a normal RTSP stream (ffmpeg `-c copy`, no re-encoding) through MediaMTX, so
Frigate, VLC, Home Assistant, etc. can use it.

Protocol knowledge: [fersatgit/IWFCam](https://github.com/fersatgit/IWFCam),
[Bedz01/iwfcam-rtsp](https://github.com/Bedz01/iwfcam-rtsp) (MJPEG variant).

## Run

```
docker compose up -d --build
```

No internet on the target (e.g. a NAS)? Build once on a PC and move the image:

```
docker save iwfcam-rtsp | gzip > iwfcam-rtsp-amd64.tar.gz   # on the PC
gunzip -c iwfcam-rtsp-amd64.tar.gz | docker load             # on the NAS
docker compose up -d                                         # no --build
```

(The image architecture must match the target: amd64 or arm64.)

Stream: `rtsp://<host-ip>:8554/cam` (no authentication — keep it on your LAN).

Use **host networking** (as in `docker-compose.yml`). The camera sends video
to the container's address over UDP, which does not work behind Docker Desktop
for Windows/macOS NAT. On a Synology NAS: Container Manager → Project, or
`docker compose up -d` over SSH.

The camera accepts **one viewer at a time**: close the IWFCam app while the
bridge runs.

## Frigate

```yaml
go2rtc:
  streams:
    iwfcam: rtsp://NAS-IP:8554/cam

cameras:
  iwfcam:
    ffmpeg:
      inputs:
        - path: rtsp://127.0.0.1:8554/iwfcam
          input_args: preset-rtsp-restream
          roles: [detect, record]
    detect:
      width: 1280
      height: 720
      fps: 5
```

## Settings (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `CAM_IP` | – (required) | camera IP |
| `CAM_AUDIO` | 1 | `0` = leave audio out |
| `CAM_STREAM_MODE` | 3 | 3 = H.264 |
| `CAM_TOKEN` | `9e8040834b3a` | default token of the camera |
| `UDP_PORT` | 0 (random) | fixed local UDP port |
| `ADVERTISE_IP` | auto | address the camera sends video to |

## Known limitations

- Tested on one camera (H.264, 1280×720, 20 fps, LAN/station mode).
- After a restart the camera sometimes needs a few reconnect attempts
  (≈8 s each) before video flows; the bridge retries automatically.
- Audio (IMA-ADPCM 8 kHz from the camera) is published as AAC 16 kHz mono.
  Frigate only records it with an audio output preset, e.g.
  `output_args: {record: preset-record-generic-audio-aac}`.
