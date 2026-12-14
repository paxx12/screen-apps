#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/paxx12/screen-apps
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

import argparse
import ctypes
import errno
import fcntl
import hashlib
import mmap
import os
import socket
import struct
import threading
import time
import zlib
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from io import BytesIO
from urllib.parse import urlparse, parse_qs

from PIL import Image

FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602

SHARE_READ_S = 0.04  # viewers polling within this window reuse the last framebuffer read
KEEPALIVE_S = 10  # /stream resends the last frame after this long without changes
FRAME_DELAY_S = 1 / 15  # /stream checks for a new frame at this fixed pace (15fps)
MIN_FRAME_DELAY_S = 0.02  # minimum idle time per frame when a frame takes longer than FRAME_DELAY_S

class FbVarScreeninfo(ctypes.Structure):
    _fields_ = [
        ("xres", ctypes.c_uint32),
        ("yres", ctypes.c_uint32),
        ("xres_virtual", ctypes.c_uint32),
        ("yres_virtual", ctypes.c_uint32),
        ("xoffset", ctypes.c_uint32),
        ("yoffset", ctypes.c_uint32),
        ("bits_per_pixel", ctypes.c_uint32),
        ("grayscale", ctypes.c_uint32),
        ("red", ctypes.c_uint32 * 3),
        ("green", ctypes.c_uint32 * 3),
        ("blue", ctypes.c_uint32 * 3),
        ("transp", ctypes.c_uint32 * 3),
        ("nonstd", ctypes.c_uint32),
        ("activate", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("width", ctypes.c_uint32),
        ("accel_flags", ctypes.c_uint32),
        ("pixclock", ctypes.c_uint32),
        ("left_margin", ctypes.c_uint32),
        ("right_margin", ctypes.c_uint32),
        ("upper_margin", ctypes.c_uint32),
        ("lower_margin", ctypes.c_uint32),
        ("hsync_len", ctypes.c_uint32),
        ("vsync_len", ctypes.c_uint32),
        ("sync", ctypes.c_uint32),
        ("vmode", ctypes.c_uint32),
        ("rotate", ctypes.c_uint32),
        ("colorspace", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 4),
    ]

class FbFixScreeninfo(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_char * 16),
        ("smem_start", ctypes.c_ulong),
        ("smem_len", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("type_aux", ctypes.c_uint32),
        ("visual", ctypes.c_uint32),
        ("xpanstep", ctypes.c_uint16),
        ("ypanstep", ctypes.c_uint16),
        ("ywrapstep", ctypes.c_uint16),
        ("line_length", ctypes.c_uint32),
        ("mmio_start", ctypes.c_ulong),
        ("mmio_len", ctypes.c_uint32),
        ("accel", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16 * 2),
    ]

EV_SYN = 0x00
EV_KEY = 0x01
EV_ABS = 0x03
SYN_REPORT = 0x00
BTN_TOUCH = 0x14a
ABS_X = 0x00
ABS_Y = 0x01
ABS_MT_SLOT = 0x2f
ABS_MT_TRACKING_ID = 0x39
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36

def _png_chunk(tag, data):
    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))

def encode_png_zlib(img, level=3):
    # Filter type None on every row: Pillow's per-row filter selection costs
    # more than the deflate itself and compresses flat UI content worse.
    width, height = img.size
    stride = width * 3
    raw = img.tobytes()
    rows = b''.join(b'\x00' + raw[y * stride:(y + 1) * stride] for y in range(height))
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + _png_chunk(b'IHDR', ihdr) +
            _png_chunk(b'IDAT', zlib.compress(rows, level)) + _png_chunk(b'IEND', b''))

def encode_png_pillow(img):
    buf = BytesIO()
    img.save(buf, 'PNG', compress_level=6)
    return buf.getvalue()

PNG_ENCODERS = {
    'zlib': encode_png_zlib,
    'pillow': encode_png_pillow,
}

def log(msg):
    ts = time.strftime('%H:%M:%S')
    print(f"[{ts}] {msg}", flush=True)

class Framebuffer:
    def __init__(self, device='/dev/fb0', png_encoder='zlib'):
        self.device = device
        self.encode_png = PNG_ENCODERS[png_encoder]
        self.fd = None
        self.mm = None
        self.width = 0
        self.height = 0
        self.virtual_width = 0
        self.virtual_height = 0
        self.bpp = 0
        self.line_length = 0
        self._cache_hash = None
        self._cache_raw = None
        self._cache_png = None
        self._cache_time = 0
        self._lock = threading.Lock()
        self._open()

    def _open(self):
        self.fd = os.open(self.device, os.O_RDONLY)
        vinfo = FbVarScreeninfo()
        fcntl.ioctl(self.fd, FBIOGET_VSCREENINFO, vinfo)
        finfo = FbFixScreeninfo()
        fcntl.ioctl(self.fd, FBIOGET_FSCREENINFO, finfo)

        self.width = vinfo.xres
        self.virtual_width = vinfo.xres_virtual
        self.height = vinfo.yres
        self.virtual_height = vinfo.yres_virtual
        self.bpp = vinfo.bits_per_pixel
        self.line_length = finfo.line_length

        size = self.line_length * self.virtual_height
        self.mm = mmap.mmap(self.fd, size, mmap.MAP_SHARED, mmap.PROT_READ)
        log(f"Framebuffer: {self.width}x{self.height} ({self.virtual_width}x{self.virtual_height} virtual) @ {self.bpp}bpp, line_length={self.line_length}")

    def get_snapshot(self, client_etag=None):
        raw_hash, png_data = self._cached_read()
        if client_etag and client_etag == raw_hash:
            return raw_hash, None
        return raw_hash, png_data

    def _cached_read(self, force=False, cache_duration_s=SHARE_READ_S):
        # All viewers share one framebuffer read: re-read at most every cache_duration_s.
        with self._lock:
            if not force and time.monotonic() - self._cache_time < cache_duration_s:
                return self._cache_hash, self._cache_png

            vinfo = FbVarScreeninfo()
            fcntl.ioctl(self.fd, FBIOGET_VSCREENINFO, vinfo)
            offset = vinfo.yoffset * self.line_length

            raw = self.mm[offset:offset + self.line_length * self.height]
            raw_hash = hashlib.md5(raw).hexdigest()[:16]
            if raw_hash != self._cache_hash or not self._cache_png:
                if self.bpp == 32:
                    img = Image.frombytes('RGB', (self.width, self.height), raw, 'raw', 'BGRX', self.line_length)
                elif self.bpp == 16:
                    img = Image.frombytes('RGB', (self.width, self.height), raw, 'raw', 'BGR;16', self.line_length)
                else:
                    img = Image.frombytes('RGB', (self.width, self.height), raw, 'raw', 'BGR', self.line_length)
                self._cache_png = self.encode_png(img)
                self._cache_hash = raw_hash
            self._cache_time = time.monotonic()
            return self._cache_hash, self._cache_png

    def close(self):
        if self.mm:
            self.mm.close()
        if self.fd:
            os.close(self.fd)

# A write fails with one of these once the input device has been removed.
DEVICE_GONE_ERRNOS = (errno.ENODEV, errno.EBADF, errno.EIO)

class TouchInput:
    def __init__(self, device='/dev/input/event0', fb_width=1024, fb_height=600):
        self.device = device
        self.fd = None
        self.fb_width = fb_width
        self.fb_height = fb_height
        self.touch_max_x = 1024
        self.touch_max_y = 600
        self.open_failed = False
        # Requests run on separate threads; one lock keeps each frame whole
        # and serializes reopening the device.
        self.lock = threading.Lock()
        self._open()

    def _open(self):
        try:
            self.fd = os.open(self.device, os.O_WRONLY)
            self._get_abs_info()
            log(f"Touch device: {self.device}, range: {self.touch_max_x}x{self.touch_max_y}")
            self.open_failed = False
        except OSError as e:
            # Logged once per outage: touch requests retry the open each time.
            if not self.open_failed:
                log(f"Failed to open touch device: {e}")
            self.open_failed = True
            self.fd = None

    def _reopen(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        self._open()

    def _get_abs_info(self):
        EVIOCGABS = lambda axis: 0x80184540 + axis
        try:
            buf = bytearray(24)
            fcntl.ioctl(self.fd, EVIOCGABS(ABS_MT_POSITION_X), buf)
            self.touch_max_x = struct.unpack('iiiii', buf[:20])[2]
            fcntl.ioctl(self.fd, EVIOCGABS(ABS_MT_POSITION_Y), buf)
            self.touch_max_y = struct.unpack('iiiii', buf[:20])[2]
        except OSError:
            try:
                fcntl.ioctl(self.fd, EVIOCGABS(ABS_X), buf)
                self.touch_max_x = struct.unpack('iiiii', buf[:20])[2]
                fcntl.ioctl(self.fd, EVIOCGABS(ABS_Y), buf)
                self.touch_max_y = struct.unpack('iiiii', buf[:20])[2]
            except OSError:
                pass

    @staticmethod
    def _pack(events):
        now = time.time()
        tv_sec = int(now)
        tv_usec = int((now % 1) * 1000000)
        return b''.join(struct.pack('llHHi', tv_sec, tv_usec, ev_type, code, value)
                        for ev_type, code, value in events)

    def _send(self, events):
        """Write one frame in a single write. If the device has gone away
        (the touch controller re-registered, so the old handle answers
        ENODEV), reopen it by path and send the frame once more."""
        with self.lock:
            if self.fd is None:
                self._open()
                if self.fd is None:
                    return False
            data = self._pack(events)
            try:
                os.write(self.fd, data)
                return True
            except OSError as e:
                if e.errno not in DEVICE_GONE_ERRNOS:
                    raise
                log(f"Touch write failed ({e}), reopening {self.device}")
                self._reopen()
                if self.fd is None:
                    raise
                os.write(self.fd, self._pack(events))
                return True

    def _scale(self, x, y):
        touch_x = int(x * self.touch_max_x / self.fb_width)
        touch_y = int(y * self.touch_max_y / self.fb_height)
        return touch_x, touch_y

    def _down_frame(self, touch_x, touch_y):
        return [
            (EV_ABS, ABS_MT_SLOT, 0),
            (EV_ABS, ABS_MT_TRACKING_ID, 1),
            (EV_ABS, ABS_MT_POSITION_X, touch_x),
            (EV_ABS, ABS_MT_POSITION_Y, touch_y),
            (EV_KEY, BTN_TOUCH, 1),
            (EV_SYN, SYN_REPORT, 0),
        ]

    UP_FRAME = [
        (EV_ABS, ABS_MT_TRACKING_ID, -1),
        (EV_KEY, BTN_TOUCH, 0),
        (EV_SYN, SYN_REPORT, 0),
    ]

    def tap(self, x, y):
        touch_x, touch_y = self._scale(x, y)
        if not self._send(self._down_frame(touch_x, touch_y)):
            log(f"Touch device not available, would tap at ({x}, {y})")
            return
        log(f"Tap at ({x}, {y}) -> touch ({touch_x}, {touch_y})")
        time.sleep(0.05)
        self._send(self.UP_FRAME)

    def touch_down(self, x, y):
        touch_x, touch_y = self._scale(x, y)
        if self._send(self._down_frame(touch_x, touch_y)):
            log(f"Touch down at ({x}, {y})")

    def touch_move(self, x, y):
        touch_x, touch_y = self._scale(x, y)
        self._send([
            (EV_ABS, ABS_MT_POSITION_X, touch_x),
            (EV_ABS, ABS_MT_POSITION_Y, touch_y),
            (EV_SYN, SYN_REPORT, 0),
        ])

    def touch_up(self):
        if self._send(self.UP_FRAME):
            log(f"Touch up")

    def close(self):
        if self.fd is not None:
            os.close(self.fd)

class ScreenHandler(SimpleHTTPRequestHandler):
    framebuffer = None
    touch_input = None
    html_dir = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=self.html_dir, **kwargs)

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path = urlparse(self.path).path
        if path == '/snapshot':
            self.handle_snapshot()
        elif path == '/stream':
            self.handle_stream()
        else:
            super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == '/touch':
            self.handle_touch(parsed.query)
        else:
            self.send_error(404, 'Not Found')

    def handle_snapshot(self):
        try:
            client_etag = self.headers.get('If-None-Match', '').strip('"')
            etag, png_data = self.framebuffer.get_snapshot(client_etag)
            if png_data is None:
                self.send_response(304)
                self.send_header('ETag', f'"{etag}"')
                self.end_headers()
                return
            log(f"Snapshot: {len(png_data)} bytes, etag={etag}")
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', len(png_data))
            self.send_header('ETag', f'"{etag}"')
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(png_data)
        except Exception as e:
            log(f"Snapshot error: {e}")
            self.send_error(500, str(e))

    def handle_stream(self):
        # MJPEG-style multipart stream with PNG parts, pushed whenever the screen changes.
        # multipart/mixed, not x-mixed-replace: WebKit (Safari, every iOS browser) fails a
        # fetch() of an x-mixed-replace body with "Load failed". The parts are identical.
        # The last frame is resent after KEEPALIVE_S without changes so idle proxies keep the connection.
        self.send_response(200)
        self.send_header('Content-Type', 'multipart/mixed; boundary=frame')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        # Small send buffer so a slow client gets the newest frame, not a backlog.
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32768)
        etag, last_sent = None, 0
        try:
            while True:
                frame_time = time.monotonic()
                keepalive = frame_time - last_sent >= KEEPALIVE_S
                etag, png_data = self.framebuffer.get_snapshot(None if keepalive else etag)
                if png_data:
                    self.wfile.write(b'--frame\r\nContent-Type: image/png\r\nContent-Length: %d\r\n\r\n'
                                     % len(png_data) + png_data + b'\r\n')
                    self.wfile.flush()
                    last_sent = time.monotonic()
                frame_duration = time.monotonic() - frame_time
                time.sleep(max(FRAME_DELAY_S - frame_duration, MIN_FRAME_DELAY_S))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def handle_touch(self, query):
        try:
            params = parse_qs(query)
            action = params.get('a', ['tap'])[0]
            x = int(params.get('x', [0])[0])
            y = int(params.get('y', [0])[0])
            if action == 'down':
                self.touch_input.touch_down(x, y)
            elif action == 'move':
                self.touch_input.touch_move(x, y)
            elif action == 'up':
                self.touch_input.touch_up()
            else:
                self.touch_input.tap(x, y)
            response = f'{{"status":"ok","a":"{action}","x":{x},"y":{y}}}'.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', len(response))
            self.end_headers()
            self.wfile.write(response)
        except Exception as e:
            log(f"Touch error: {e}")
            response = f'{{"status":"error","message":"{e}"}}'.encode()
            self.send_response(500)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', len(response))
            self.end_headers()
            self.wfile.write(response)

def main():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    local_html_dir = os.path.join(script_dir, 'html')
    installed_html_dir = '/usr/share/fb-http/html'

    if os.path.isdir(local_html_dir):
        default_html_dir = local_html_dir
    else:
        default_html_dir = installed_html_dir

    parser = argparse.ArgumentParser(description='Framebuffer HTTP Server')
    parser.add_argument('-p', '--port', type=int, default=8092, help='HTTP port')
    parser.add_argument('--bind', default='0.0.0.0', help='Bind address')
    parser.add_argument('--fb', default='/dev/fb0', help='Framebuffer device')
    parser.add_argument('--touch', default='/dev/input/event0', help='Touch input device')
    parser.add_argument('--html-dir', default=default_html_dir, help='Path to HTML directory')
    parser.add_argument('--png-encoder', choices=PNG_ENCODERS, default='zlib',
                        help='PNG encoder: zlib (unfiltered, fast) or pillow (Pillow, compress_level=6)')
    args = parser.parse_args()

    fb = Framebuffer(args.fb, args.png_encoder)
    touch = TouchInput(args.touch, fb.width, fb.height)

    ScreenHandler.framebuffer = fb
    ScreenHandler.touch_input = touch
    ScreenHandler.html_dir = os.fspath(args.html_dir)

    server = ThreadingHTTPServer((args.bind, args.port), ScreenHandler)
    log(f"Server running on http://{args.bind}:{args.port}")
    log(f"  HTML directory: {args.html_dir}")
    log(f"  PNG encoder: {args.png_encoder}")
    log(f"  GET  /           - HTML viewer")
    log(f"  GET  /snapshot   - PNG snapshot")
    log(f"  GET  /stream     - multipart PNG stream, pushed on change")
    log(f"  POST /touch?x=&y= - Send touch event")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Shutting down...")
    finally:
        fb.close()
        touch.close()

if __name__ == '__main__':
    main()
