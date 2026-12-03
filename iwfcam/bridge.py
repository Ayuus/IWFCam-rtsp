"""IWFCam -> RTSP bridge.

Speaks the camera's UDP "TEG" protocol (reverse-engineered by fersatgit/IWFCam,
see also Bedz01/iwfcam-rtsp), reassembles the H.264 stream and pipes it into
ffmpeg, which publishes it (-c copy, no re-encoding) to a local RTSP server.
Only the Python standard library is used.
"""
import argparse
import logging
import os
import queue
import socket
import struct
import subprocess
import threading
import time

log = logging.getLogger("iwfcam")

GET_UDP_INFO = b"1TEG\x0b\x00\x0c\x00\x01" + b"\x00" * 11
GET_STREAM = (b"2TEG\x01\x00\x1c\x00\x01\x00\x00\x00\x00\x00\x00\x00"
              b"\x01\x00\x00\x00\x08" + b"\x00" * 11 + b"\x01\x00\x00\x00")
STREAM_MODE_OFFSET = 32  # last u32 of GET_STREAM: 1 = MJPEG, 3 = H.264
HEARTBEAT_S = 5
STALL_S = 8  # no frame for this long -> redo the handshake


def stream_request(mode):
    msg = bytearray(GET_STREAM)
    struct.pack_into("<I", msg, STREAM_MODE_OFFSET, mode)
    return bytes(msg)


def local_ip_for(target):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 1))
        return s.getsockname()[0]
    finally:
        s.close()


def handshake(sock, cam_ip, cmd_port, token, mode, advertise_ip=None):
    """Returns the camera's stream port, or None when it does not answer."""
    sock.settimeout(2.0)
    for _ in range(5):
        sock.sendto(GET_UDP_INFO, (cam_ip, cmd_port))
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        if data.startswith(b"1TEG") and len(data) >= 36:
            adv = struct.unpack(">H", data[34:36])[0]
            cam_port = addr[1] if addr[1] != cmd_port else adv
            break
    else:
        return None

    local_port = sock.getsockname()[1]
    local_ip = advertise_ip or local_ip_for(cam_ip)
    msg = bytearray(48)
    msg[0:4] = b"1TEG"
    struct.pack_into("<HH", msg, 4, 0x0D, 40)
    struct.pack_into(">H", msg, 26, local_port)
    msg[28:32] = socket.inet_aton(local_ip)
    msg[32] = 0x09
    msg[33:33 + len(token)] = token
    sock.sendto(bytes(msg), (cam_ip, cam_port))
    # The camera wants the plain request first, then the one that selects the
    # stream type; with only the second one it stays silent.
    sock.sendto(GET_STREAM, (cam_ip, cam_port))
    if mode != 1:
        sock.sendto(stream_request(mode), (cam_ip, cam_port))
    log.info("handshake ok: camera stream port %d, video goes to %s:%d",
             cam_port, local_ip, local_port)
    return cam_port


def parse_packet(data):
    """-> (frame_index, packet_index, payload) for a video packet, else None."""
    if len(data) < 24 or not data.startswith(b"2TEG"):
        return None
    if struct.unpack_from("<H", data, 4)[0] != 3:
        return None
    data_len = struct.unpack_from("<H", data, 6)[0]
    frame_idx, pkt_idx = struct.unpack_from("<HH", data, 16)
    img_len = struct.unpack_from("<I", data, 20)[0]
    if img_len == 0:
        return None
    off = 8 + data_len - img_len
    if off >= 24 and off + img_len <= len(data):
        payload = data[off:off + img_len]
    else:
        payload = data[-img_len:]
    return frame_idx, pkt_idx, payload


def assemble(packets):
    """Join one frame's packets into an Annex-B access unit, or None if a
    packet is missing. The camera puts one stray byte in front of the
    00 00 01 start code; it is replaced by a 0 so we get 00 00 00 01."""
    if not packets or sorted(packets) != list(range(len(packets))):
        return None
    data = b"".join(packets[k] for k in sorted(packets))
    if data[1:4] == b"\x00\x00\x01":
        data = b"\x00" + data[1:]
    elif data[:3] != b"\x00\x00\x01" and data[:4] != b"\x00\x00\x00\x01":
        return None
    return data


def camera_loop(out, cam_ip, cmd_port, local_port, token, mode, advertise_ip,
                stop):
    while not stop.is_set():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        except OSError:
            pass
        sock.bind(("0.0.0.0", local_port))
        try:
            cam_port = handshake(sock, cam_ip, cmd_port, token, mode,
                                 advertise_ip)
            if cam_port is None:
                log.warning("camera %s did not answer, retrying", cam_ip)
                time.sleep(3)
                continue
            request = stream_request(mode)
            sock.settimeout(1.0)
            cur, packets = -1, {}
            started = last_hb = last_frame = last_stat = time.time()
            st = {"ok": 0, "lost": 0, "full": 0, "bytes": 0}
            while not stop.is_set():
                now = time.time()
                # Repeat the request every second until video flows (a single
                # request is sometimes ignored), then every HEARTBEAT_S.
                interval = HEARTBEAT_S if last_frame > started else 1.0
                if now - last_hb > interval:
                    sock.sendto(request, (cam_ip, cam_port))
                    last_hb = now
                if now - last_stat >= 10:
                    log.info("last 10s: %(ok)d frames ok, %(lost)d dropped "
                             "(missing packets), %(full)d dropped (queue "
                             "full), %(bytes)d KB", dict(st, bytes=st["bytes"] // 1024))
                    st = dict.fromkeys(st, 0)
                    last_stat = now
                if now - last_frame > STALL_S:
                    log.warning("no video for %ds, reconnecting", STALL_S)
                    break
                try:
                    data, _ = sock.recvfrom(65536)
                except socket.timeout:
                    continue
                pkt = parse_packet(data)
                if pkt is None:
                    continue
                fidx, pidx, payload = pkt
                if fidx != cur:
                    frame = assemble(packets)
                    if frame:
                        last_frame = now
                        st["ok"] += 1
                        st["bytes"] += len(frame)
                        try:
                            out.put_nowait(frame)
                        except queue.Full:
                            st["full"] += 1  # ffmpeg is behind: drop, don't block
                    elif packets and cur != -1:
                        st["lost"] += 1
                    cur, packets = fidx, {}
                packets[pidx] = payload
        except OSError as e:
            log.warning("socket error: %s", e)
            time.sleep(3)
        finally:
            sock.close()


def ffmpeg_cmd(rtsp_url, fps):
    # The raw H.264 stream carries no timing, so stamp every frame with its
    # arrival time; a fixed -framerate gives non-monotonic DTS (stuttering).
    return ["ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-fflags", "+genpts+nobuffer", "-use_wallclock_as_timestamps", "1",
            "-f", "h264", "-i", "pipe:0",
            "-c:v", "copy", "-f", "rtsp", "-rtsp_transport", "tcp", rtsp_url]


def publish_loop(frames, rtsp_url, fps, stop):
    """Feeds frames to ffmpeg; restarts it when it exits."""
    while not stop.is_set():
        proc = subprocess.Popen(ffmpeg_cmd(rtsp_url, fps),
                                stdin=subprocess.PIPE)
        log.info("ffmpeg started, publishing to %s", rtsp_url)
        try:
            while not stop.is_set() and proc.poll() is None:
                try:
                    frame = frames.get(timeout=1)
                except queue.Empty:
                    continue
                proc.stdin.write(frame)
                proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.kill()
            proc.wait()
        if not stop.is_set():
            log.warning("ffmpeg stopped, restarting in 2s")
            time.sleep(2)


def main():
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ip", default=env("CAM_IP"), required="CAM_IP" not in os.environ,
                   help="camera IP (env CAM_IP)")
    p.add_argument("--cmd-port", type=int, default=int(env("CAM_PORT", 10104)))
    p.add_argument("--local-port", type=int, default=int(env("UDP_PORT", 0)),
                   help="fixed local UDP port, 0 = random (env UDP_PORT)")
    p.add_argument("--advertise-ip", default=env("ADVERTISE_IP"),
                   help="IP the camera sends video to; needed when the "
                        "container is not on host networking (env ADVERTISE_IP)")
    p.add_argument("--token", default=env("CAM_TOKEN", "9e8040834b3a"),
                   help="12-char token of SET_UDP_INFO (env CAM_TOKEN)")
    p.add_argument("--mode", type=int, default=int(env("CAM_STREAM_MODE", 3)),
                   help="3 = H.264 (default); other values are untested")
    p.add_argument("--fps", type=int, default=int(env("CAM_FPS", 20)))
    p.add_argument("--rtsp-url", default=env("RTSP_PUBLISH_URL",
                                             "rtsp://127.0.0.1:8554/cam"))
    p.add_argument("--debug", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    frames, stop = queue.Queue(maxsize=400), threading.Event()
    threading.Thread(target=camera_loop, daemon=True, name="camera", args=(
        frames, a.ip, a.cmd_port, a.local_port, a.token.encode()[:12], a.mode,
        a.advertise_ip, stop)).start()
    try:
        publish_loop(frames, a.rtsp_url, a.fps, stop)
    except KeyboardInterrupt:
        stop.set()


if __name__ == "__main__":
    main()
