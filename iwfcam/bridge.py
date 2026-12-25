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
import re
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


TIME_MSG_ID = 0x15     # message number the IWFCam app uses for "set clock"
TIME_RESYNC_S = 3600   # set the clock again this often


def time_request(now):
    """Set the camera clock (the time burned into the picture): local date and
    time in separate fields plus the Unix time, as the IWFCam app sends it
    every time it connects."""
    t = time.localtime(now)
    body = struct.pack("<8I", t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour,
                       t.tm_min, t.tm_sec, int(now), 0)
    head = struct.pack("<HHIIIII", 1, 20 + len(body), 1, TIME_MSG_ID, 2,
                       len(body), 0)
    return b"2TEG" + head + body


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
    """-> (frame_index, packet_index, payload, is_audio) for a media packet,
    else None. Audio packets (flag byte 14) share the frame-index counter."""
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
    return frame_idx, pkt_idx, payload, data[14] == 1


FULL_PAYLOAD = 1032  # payload of every packet of a frame except the last


def assemble(packets, partial=False):
    """Join one frame's packets into an Annex-B access unit.
    Returns None if the frame is damaged: a packet in the middle is missing,
    or the last packet is full-size (the real tail was lost).
    With partial=True a damaged frame is joined from what did arrive, as long
    as its first packet (with the header) is there."""
    if not packets or 0 not in packets:
        return None
    if not partial:
        if sorted(packets) != list(range(len(packets))):
            return None
        if len(packets) > 1 and len(packets[len(packets) - 1]) >= FULL_PAYLOAD:
            return None
    data = b"".join(packets[k] for k in sorted(packets))
    # The camera puts one stray byte in front of the 00 00 01 start code;
    # replace it by 0 to get 00 00 00 01.
    if data[1:4] == b"\x00\x00\x01":
        data = b"\x00" + data[1:]
    elif data[:3] != b"\x00\x00\x01" and data[:4] != b"\x00\x00\x00\x01":
        return None
    return data


def nal_type(frame):
    """NAL unit type of an Annex-B access unit (5 = IDR, 7/8 = SPS/PPS)."""
    i = frame.find(b"\x00\x00\x01")
    return frame[i + 3] & 0x1F if 0 <= i < 4 and len(frame) > i + 3 else -1


# --- audio: IMA ADPCM, 8 kHz mono, 516-byte blocks (4-byte header + 512 data) ---
_STEP = [7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37,
         41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173,
         190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658,
         724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
         2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894,
         6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289,
         16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767]
_INDEX = [-1, -1, -1, -1, 2, 4, 6, 8]
AUDIO_BLOCK = 516
AUDIO_RATE = 8000
AUDIO_LAG_S = 0.2    # further behind the clock than this -> add silence
AUDIO_LEAD_S = 0.5   # further ahead than this -> drop a block
# ffmpeg stops reading video while audio is behind it (which then gets uneven
# timestamps), so audio is fed this far ahead and shifted back with -itsoffset.
AUDIO_HEADSTART_S = 0.3


def adpcm_block(block):
    """One camera audio block -> signed 16-bit little-endian PCM bytes."""
    pred, idx = struct.unpack_from("<hB", block, 0)
    idx = min(idx, 88)
    out = [pred]
    for byte in block[4:]:
        for nib in (byte & 15, byte >> 4):
            step = _STEP[idx]
            diff = step >> 3
            if nib & 1:
                diff += step >> 2
            if nib & 2:
                diff += step >> 1
            if nib & 4:
                diff += step
            pred += -diff if nib & 8 else diff
            pred = max(-32768, min(32767, pred))
            idx = max(0, min(88, idx + _INDEX[nib & 7]))
            out.append(pred)
    return struct.pack("<%dh" % len(out), *out)


REORDER = 3      # a frame is final once a frame this many indexes newer arrived
MAX_WAIT_S = 0.2
LATE_RESYNC = 50  # this many "late" packets in a row = the counter restarted
QUEUE_FRAMES = 100  # ~4 s of video; more would only add delay
WRITE_STALL_S = 5   # ffmpeg not accepting data for this long -> restart it


class Reassembler:
    """Collects packets per frame index (packets can arrive slightly out of
    order) and emits frames in order. When data is lost it either passes on
    what did arrive (show_damaged: the picture keeps moving, with blocks until
    the next keyframe) or drops everything until that keyframe (the picture
    freezes, never shows blocks)."""

    def __init__(self, out, audio_out=None, resync=None, show_damaged=True):
        self.out = out
        self.show_damaged = show_damaged
        self.audio_out = audio_out
        self.resync = resync   # Event: set when the publisher restarted
        self.late_run = 0
        self.pending = {}      # frame index -> [first_seen, is_audio, {pkt: payload}]
        self.newest = None
        self.last_final = None
        self.need_idr = True   # start at the first keyframe
        self.last_good = 0.0
        self.reset_stats()

    def reset_stats(self):
        self.st = dict.fromkeys(("ok", "damaged", "audio", "skipped", "late",
                                 "full", "bytes", "resync"), 0)

    def add(self, fidx, pidx, payload, audio, now):
        if self.last_final is not None:
            behind = (self.last_final - fidx) & 0xFFFF
            if behind < 0x8000:  # same or older than the last emitted frame
                self.st["late"] += 1  # we already gave up on that frame
                self.late_run += 1
                if self.late_run >= LATE_RESYNC:
                    # Everything is "old": the camera restarted its frame
                    # counter. Forget our position and start over.
                    log.warning("frame counter jumped back, resynchronising")
                    self.pending.clear()
                    self.newest = self.last_final = None
                    self.need_idr = True
                    self.late_run = 0
                    self.st["resync"] += 1
                return
            self.late_run = 0
        fr = self.pending.setdefault(fidx, [now, audio, {}])
        fr[2][pidx] = payload
        if self.newest is None or (fidx - self.newest) & 0xFFFF < 0x8000:
            self.newest = fidx
        self.release(now)

    def release(self, now):
        while self.pending:
            old = max(self.pending, key=lambda k: (self.newest - k) & 0xFFFF)
            if ((self.newest - old) & 0xFFFF < REORDER
                    and now - self.pending[old][0] < MAX_WAIT_S):
                break
            self.finalize(old, self.pending.pop(old))

    def finalize(self, fidx, fr):
        if self.last_final is not None:
            lost = (fidx - self.last_final - 1) & 0xFFFF
            if lost:
                self.st["damaged"] += lost  # whole frames never arrived
                if not self.show_damaged:
                    self.need_idr = True
        self.last_final = fidx
        if fr[1]:
            self.st["audio"] += 1
            blk = fr[2].get(0)
            if (self.audio_out is not None and len(fr[2]) == 1
                    and blk is not None and len(blk) == AUDIO_BLOCK):
                try:
                    self.audio_out.put_nowait(blk)
                except queue.Full:
                    pass
            return
        if self.resync is not None and self.resync.is_set():
            self.resync.clear()    # new ffmpeg: it must start at a keyframe
            self.need_idr = True
        frame = assemble(fr[2])
        if frame is None:
            self.st["damaged"] += 1
            if self.show_damaged:
                frame = assemble(fr[2], partial=True)
            else:
                self.need_idr = True
            if frame is None:
                return
        kind = nal_type(frame)
        if self.need_idr and kind not in (5, 7, 8):
            self.st["skipped"] += 1  # P-frame that would decode wrongly
            return
        if kind == 5:
            self.need_idr = False
        self.st["ok"] += 1
        self.st["bytes"] += len(frame)
        self.last_good = time.time()
        try:
            self.out.put_nowait(frame)
        except queue.Full:
            self.st["full"] += 1
            if not self.show_damaged:
                self.need_idr = True


def kernel_drops(sock):
    """Packets the kernel threw away because this socket's receive buffer was
    full (Linux only), or None when unknown."""
    try:
        inode = str(os.fstat(sock.fileno()).st_ino)
        with open("/proc/net/udp") as f:
            for line in f:
                col = line.split()
                if len(col) > 12 and col[9] == inode:
                    return int(col[12])
    except (OSError, ValueError):
        pass
    return None


def retry_delay(fails):
    """Seconds to wait before the next attempt after `fails` sessions in a
    row without video. The first few retries are immediate; after that back
    off, so a stuck camera is not hammered with new sessions."""
    return 0 if fails <= 3 else min(5 * (fails - 3), 30)


def camera_loop(out, cam_ip, cmd_port, local_port, token, mode, advertise_ip,
                stop, audio_out=None, resync=None, show_damaged=True,
                set_time=False):
    fails = 0
    while not stop.is_set():
        delay = retry_delay(fails)
        if delay and stop.wait(delay):
            break
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        except OSError:
            pass
        sock.bind(("0.0.0.0", local_port))
        try:
            cam_addr = socket.gethostbyname(cam_ip)
            cam_port = handshake(sock, cam_ip, cmd_port, token, mode,
                                 advertise_ip)
            if cam_port is None:
                log.warning("camera %s did not answer, retrying", cam_ip)
                time.sleep(3)
                continue
            request = stream_request(mode)
            sock.settimeout(0.2)
            log.info("receive buffer: %d KB", sock.getsockopt(
                socket.SOL_SOCKET, socket.SO_RCVBUF) // 1024)
            drops = kernel_drops(sock) or 0
            asm = Reassembler(out, audio_out, resync, show_damaged)
            started = last_hb = last_stat = time.time()
            last_time_sync = 0
            time_confirmed = False
            while not stop.is_set():
                now = time.time()
                # Repeat the request every second until video flows (a single
                # request is sometimes ignored), then every HEARTBEAT_S.
                interval = HEARTBEAT_S if asm.last_good > started else 1.0
                if now - last_hb > interval:
                    sock.sendto(request, (cam_ip, cam_port))
                    last_hb = now
                # Only once video flows; repeat until the camera answers.
                if set_time and asm.last_good > started and now - last_time_sync > (
                        TIME_RESYNC_S if time_confirmed else 5):
                    sock.sendto(time_request(now), (cam_ip, cam_port))
                    last_time_sync = now
                    time_confirmed = False
                if now - last_stat >= 10:
                    total = kernel_drops(sock)
                    st = dict(asm.st, kb=asm.st["bytes"] // 1024,
                              drops="?" if total is None else total - drops)
                    drops = total or drops
                    log.info("last 10s: %(ok)d video frames ok, %(damaged)d "
                             "damaged, %(skipped)d skipped until keyframe, "
                             "%(late)d late packets, %(full)d queue full, "
                             "%(audio)d audio, %(kb)d KB, %(drops)s packets dropped "
                             "by this host", st)
                    asm.reset_stats()
                    last_stat = now
                if now - max(asm.last_good, started) > STALL_S:
                    log.warning("no video for %ds, reconnecting", STALL_S)
                    fails = fails + 1 if asm.last_good <= started else 1
                    if fails % 10 == 6:
                        log.warning(
                            "camera %s answers but sends no video. It may be "
                            "stuck after another viewer (IWFCam app): close "
                            "the app and power-cycle the camera", cam_ip)
                    break
                try:
                    data, src = sock.recvfrom(65536)
                except socket.timeout:
                    asm.release(now)
                    continue
                if src[0] != cam_addr:
                    continue  # not from our camera
                if asm.last_good > started:
                    fails = 0
                if (not time_confirmed and last_time_sync
                        and data[:4] == b"2TEG" and data[4:6] != b"\x03\x00"
                        and data[12:16] == struct.pack("<I", TIME_MSG_ID)):
                    time_confirmed = True
                    log.info("camera clock set to %s",
                             time.strftime("%Y-%m-%d %H:%M:%S %Z"))
                pkt = parse_packet(data)
                if pkt is not None:
                    asm.add(*pkt, now)
        except OSError as e:
            log.warning("socket error: %s", e)
            time.sleep(3)
        finally:
            sock.close()


def ffmpeg_cmd(rtsp_url, audio_fd=None):
    # The raw H.264 stream carries no timing, so stamp every frame with its
    # arrival time; a fixed -framerate gives non-monotonic DTS (stuttering).
    # Audio is timed by counting samples; audio_writer keeps that count in step
    # with the clock. (Arrival-time stamps there made ffmpeg try to fill
    # decades of silence, which broke playback in browsers.)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
           "-fflags", "+genpts+nobuffer", "-use_wallclock_as_timestamps", "1",
           "-f", "h264", "-i", "pipe:0"]
    if audio_fd is None:
        return cmd + ["-c:v", "copy", "-f", "rtsp", "-rtsp_transport", "tcp",
                      rtsp_url]
    return cmd + ["-itsoffset", str(-AUDIO_HEADSTART_S), "-f", "s16le", "-ar", "8000", "-ac", "1",
                  "-i", "pipe:%d" % audio_fd,
                  "-map", "0:v", "-map", "1:a", "-c:v", "copy",
                  "-c:a", "aac", "-b:a", "32k", "-ar", "16000",
                  "-f", "rtsp", "-rtsp_transport", "tcp", rtsp_url]


class AudioClock:
    """Keeps the amount of audio handed to ffmpeg equal to the time passed
    since the first video frame: lost blocks become silence, and blocks are
    dropped when the camera's audio clock runs fast."""

    def __init__(self, start):
        self.start = start - AUDIO_HEADSTART_S
        self.samples = 0

    def feed(self, pcm, now):
        """pcm: one decoded block or None. Returns the bytes to write."""
        behind = now - self.start - self.samples / AUDIO_RATE
        out = b""
        if pcm is not None and behind > -AUDIO_LEAD_S:
            out = pcm
            behind -= len(pcm) / 2 / AUDIO_RATE
        if behind > AUDIO_LAG_S:
            out = b"\x00\x00" * int(behind * AUDIO_RATE) + out
        self.samples += len(out) // 2
        return out


def audio_writer(audio, wfd, halt, video_started):
    clock = None
    while not halt.is_set():
        try:
            block = audio.get(timeout=0.05)
        except queue.Empty:
            block = None
        if clock is None:
            if not video_started.is_set():
                continue  # audio must not start before the picture does
            drain(audio)  # sound from before the picture
            block = None
            clock = AudioClock(time.time())
        data = clock.feed(None if block is None else adpcm_block(block),
                          time.time())
        try:
            while data:
                data = data[os.write(wfd, data):]
        except OSError:
            return  # ffmpeg is gone


def drain(q):
    try:
        while True:
            q.get_nowait()
    except queue.Empty:
        pass


def publish_loop(frames, audio, rtsp_url, stop, resync=None):
    """Feeds video (and audio) to ffmpeg; restarts it when it exits or when it
    stops accepting data (a blocked pipe would otherwise freeze the stream)."""
    while not stop.is_set():
        # Start clean: old frames would be minutes behind, and the new ffmpeg
        # must begin at a keyframe.
        drain(frames)
        if audio is not None:
            drain(audio)
        if resync is not None:
            resync.set()
        rfd = wfd = None
        if audio is not None:
            rfd, wfd = os.pipe()
        proc = subprocess.Popen(
            ffmpeg_cmd(rtsp_url, rfd), stdin=subprocess.PIPE,
            pass_fds=() if rfd is None else (rfd,))
        if rfd is not None:
            os.close(rfd)
        halt = threading.Event()
        busy = [None]   # start time of the write ffmpeg is currently blocking
        writer = None
        video_started = threading.Event()
        if audio is not None:
            writer = threading.Thread(target=audio_writer, daemon=True,
                                      args=(audio, wfd, halt, video_started))
            writer.start()

        def watchdog():
            while not halt.wait(1):
                t = busy[0]
                if t is not None and time.time() - t > WRITE_STALL_S:
                    log.warning("ffmpeg does not accept data for %ds, "
                                "restarting it", WRITE_STALL_S)
                    proc.kill()
                    return
        threading.Thread(target=watchdog, daemon=True).start()
        log.info("ffmpeg started, publishing to %s%s", rtsp_url,
                 " (with audio)" if audio is not None else "")
        try:
            while not stop.is_set() and proc.poll() is None:
                try:
                    frame = frames.get(timeout=1)
                except queue.Empty:
                    continue
                busy[0] = time.time()
                proc.stdin.write(frame)
                proc.stdin.flush()
                busy[0] = None
                video_started.set()
        except (BrokenPipeError, OSError):
            pass
        finally:
            halt.set()
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.kill()
            proc.wait()
            if writer is not None:
                writer.join(timeout=2)
                os.close(wfd)
        if not stop.is_set():
            log.warning("ffmpeg stopped, restarting in 1s")
            stop.wait(1)


def parse_cameras(spec):
    """'front=192.168.1.21,garage=192.168.1.22:token' ->
    [(name, ip, token or None), ...]. The name becomes the RTSP path."""
    cams = []
    for item in spec.replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, rest = item.partition("=")
        ip, _, token = rest.partition(":")
        name, ip, token = name.strip(), ip.strip(), token.strip()
        if not sep or not ip or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError("bad camera %r: use name=ip (name: letters, "
                             "digits, - and _)" % item)
        if any(n == name for n, _, _ in cams):
            raise ValueError("camera name %r is used twice" % name)
        cams.append((name, ip, token or None))
    if not cams:
        raise ValueError("no cameras given")
    return cams


def run_camera(name, ip, token, a, rtsp_url, local_port, stop):
    """Starts the receiving thread and returns the publishing thread."""
    frames = queue.Queue(maxsize=QUEUE_FRAMES)
    audio = None if a.no_audio else queue.Queue(maxsize=200)
    resync = threading.Event()
    threading.Thread(target=camera_loop, daemon=True, name=name, args=(
        frames, ip, a.cmd_port, local_port, (token or a.token).encode()[:12],
        a.mode, a.advertise_ip, stop, audio, resync,
        a.on_loss == "show", a.set_time == "1")).start()
    t = threading.Thread(target=publish_loop, daemon=True, name=name,
                         args=(frames, audio, rtsp_url, stop, resync))
    t.start()
    return t


def main():
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cameras", default=env("CAMERAS"),
                   help="name=ip[,name=ip...]; every camera is published as "
                        "rtsp://host:8554/name (env CAMERAS)")
    p.add_argument("--ip", default=env("CAM_IP"),
                   help="single camera IP, published as /cam (env CAM_IP)")
    p.add_argument("--cmd-port", type=int, default=int(env("CAM_PORT", 10104)))
    p.add_argument("--local-port", type=int, default=int(env("UDP_PORT", 0)),
                   help="fixed local UDP port, 0 = random; with several "
                        "cameras the next ports are used too (env UDP_PORT)")
    p.add_argument("--advertise-ip", default=env("ADVERTISE_IP"),
                   help="IP the camera sends video to; needed when the "
                        "container is not on host networking (env ADVERTISE_IP)")
    p.add_argument("--token", default=env("CAM_TOKEN", "9e8040834b3a"),
                   help="12-char token of SET_UDP_INFO (env CAM_TOKEN)")
    p.add_argument("--mode", type=int, default=int(env("CAM_STREAM_MODE", 3)),
                   help="3 = H.264 (default); other values are untested")
    p.add_argument("--on-loss", choices=("show", "freeze"),
                   default=env("CAM_ON_LOSS") or "show",
                   help="lost video data: show = keep playing with blocks, "
                        "freeze = hold the picture until the next keyframe "
                        "(env CAM_ON_LOSS)")
    p.add_argument("--set-time", choices=("0", "1"),
                   default=env("CAM_SET_TIME") or ("1" if env("TZ") else "0"),
                   help="set the camera clock to local time; on by default "
                        "when TZ is set (env CAM_SET_TIME)")
    p.add_argument("--no-audio", action="store_true",
                   default=env("CAM_AUDIO", "1") == "0",
                   help="leave audio out (env CAM_AUDIO=0)")
    p.add_argument("--rtsp-base", default=env("RTSP_PUBLISH_BASE",
                                              "rtsp://127.0.0.1:8554"),
                   help="where ffmpeg publishes; the camera name is appended")
    p.add_argument("--rtsp-url", default=env("RTSP_PUBLISH_URL"),
                   help="full publish URL, only for a single camera")
    p.add_argument("--debug", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s [%(threadName)s] "
                               "%(message)s")
    if a.on_loss not in ("show", "freeze"):
        p.error("CAM_ON_LOSS must be show or freeze, not %r" % a.on_loss)
    try:
        if a.cameras:
            cams = parse_cameras(a.cameras)
        elif a.ip:
            cams = [("cam", a.ip, None)]
        else:
            p.error("set CAMERAS (name=ip,...) or CAM_IP")
    except ValueError as e:
        p.error(str(e))

    if a.set_time != "1":
        log.info("camera clock is left alone; set TZ (for example "
                 "Europe/Amsterdam) to have it set")
    stop = threading.Event()
    threads = []
    for i, (name, ip, token) in enumerate(cams):
        url = (a.rtsp_url if a.rtsp_url and len(cams) == 1
               else "%s/%s" % (a.rtsp_base.rstrip("/"), name))
        port = a.local_port + i if a.local_port else 0
        log.info("camera %s: %s -> %s", name, ip, url)
        threads.append(run_camera(name, ip, token, a, url, port, stop))
    try:
        while all(t.is_alive() for t in threads):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    stop.set()


if __name__ == "__main__":
    main()
