# NTRIP client for ESP32 (MicroPython)
# Connects to AUSCORS, reads the Noojee stream and lists the RTCM messages.

import binascii
import math
import socket
import time

import network

# ---------- Edit these four lines ----------
WIFI_SSID = "your-wifi-name"
WIFI_PASS = "your-wifi-password"
NTRIP_USER = "your-auscors-username"
NTRIP_PASS = "your-auscors-password"
# -------------------------------------------

HOST = "ntrip.data.gnss.ga.gov.au"
PORT = 2101
MOUNT = "NOOJ00AUS0"
REPORT_SECONDS = 10

SYSTEMS = {107: "GPS", 108: "GLONASS", 109: "Galileo", 110: "SBAS",
           111: "QZSS", 112: "BeiDou", 113: "NavIC"}


class SetupError(Exception):
    """A wrong setting: retrying will not help."""


def connect_wifi():
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        print("Connecting to Wi-Fi:", WIFI_SSID)
        try:
            wlan.disconnect()
        except OSError:
            pass
        wlan.connect(WIFI_SSID, WIFI_PASS)
        for _ in range(40):
            if wlan.isconnected():
                break
            time.sleep(0.5)
        else:
            raise OSError("Wi-Fi did not connect: check name, password, "
                          "antenna, and that the network is 2.4 GHz")
    print("Wi-Fi connected, IP address", wlan.ifconfig()[0])


def read_exact(sock, count):
    data = b""
    while len(data) < count:
        part = sock.read(count - len(data))
        if not part:
            raise OSError("stream closed or timed out")
        data += part
    return data


class Stream:
    """Reads the reply body, with or without HTTP chunking."""

    def __init__(self, sock, chunked):
        self.sock = sock
        self.chunked = chunked
        self.left = 0

    def read(self, count):
        if not self.chunked:
            return read_exact(self.sock, count)
        out = b""
        while len(out) < count:
            if self.left == 0:
                line = self.sock.readline()
                if not line:
                    raise OSError("stream closed or timed out")
                line = line.strip()
                if not line:
                    continue
                self.left = int(line.split(b";")[0], 16)
                if self.left == 0:
                    raise OSError("stream ended")
            take = min(self.left, count - len(out))
            out += read_exact(self.sock, take)
            self.left -= take
        return out


def open_stream():
    print("Connecting to", HOST, "port", PORT)
    sock = socket.socket()
    try:
        sock.settimeout(20)
        sock.connect(socket.getaddrinfo(HOST, PORT, 0, socket.SOCK_STREAM)[0][-1])
        login = binascii.b2a_base64(
            (NTRIP_USER + ":" + NTRIP_PASS).encode()).strip().decode()
        sock.write(("GET /" + MOUNT + " HTTP/1.0\r\n"
                    "Host: " + HOST + "\r\n"
                    "User-Agent: NTRIP ESP32-MicroPython/1.0\r\n"
                    "Authorization: Basic " + login + "\r\n\r\n").encode())
        status = sock.readline()
        if not status:
            raise OSError("no reply from caster")
        status = status.strip().decode()
        print("Caster replied:", status)
        if "401" in status or "403" in status:
            raise SetupError("Login rejected: check AUSCORS username and password")
        if "SOURCETABLE" in status or "404" in status:
            raise SetupError("Mountpoint not found: " + MOUNT)
        if "200" not in status:
            raise OSError("unexpected reply: " + status)
        chunked = False
        if status.startswith("HTTP"):
            while True:
                line = sock.readline()
                if not line:
                    raise OSError("reply ended early")
                line = line.strip().lower()
                if not line:
                    break
                if line.startswith(b"transfer-encoding") and b"chunked" in line:
                    chunked = True
                if line.startswith(b"content-type") and b"sourcetable" in line:
                    raise SetupError("Mountpoint not found: " + MOUNT)
        return sock, Stream(sock, chunked)
    except Exception:
        sock.close()
        raise


def crc24q(data):
    crc = 0
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc


def bits(data, start, count):
    end = start + count
    last = (end + 7) // 8
    value = int.from_bytes(data[start // 8:last], "big")
    return (value >> (last * 8 - end)) & ((1 << count) - 1)


def signed(value, count):
    return value - (1 << count) if value >> (count - 1) else value


def next_message(stream):
    """Return the next RTCM payload, or None if its checksum is wrong."""
    while stream.read(1) != b"\xd3":
        pass
    head = stream.read(2)
    if head[0] & 0xFC:
        return None
    length = ((head[0] & 0x03) << 8) | head[1]
    body = stream.read(length + 3)
    if crc24q(b"\xd3" + head + body[:-3]) != int.from_bytes(body[-3:], "big"):
        return None
    return body[:-3]


def station_position(payload):
    """Approximate latitude and longitude from message 1005 or 1006."""
    x, y, z = [signed(bits(payload, at, 38), 38) / 10000000
               for at in (34, 74, 114)]  # kilometres
    a, e2 = 6378.137, 0.00669438
    p = math.sqrt(x * x + y * y)
    lat = math.atan2(z, p * (1 - e2))
    for _ in range(4):
        n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
        lat = math.atan2(z + e2 * n * math.sin(lat), p)
    return math.degrees(lat), math.degrees(math.atan2(y, x))


def run():
    sock, stream = open_stream()
    print("Receiving", MOUNT, "- press Ctrl+C to stop")
    counts, sats, bad = {}, {}, 0
    shown_position = False
    last = time.time()
    try:
        while True:
            payload = next_message(stream)
            if payload is None:
                bad += 1
            elif len(payload) >= 2:
                kind = bits(payload, 0, 12)
                counts[kind] = counts.get(kind, 0) + 1
                if kind in (1005, 1006) and len(payload) >= 19 and not shown_position:
                    print("Station position: %.4f, %.4f" % station_position(payload))
                    shown_position = True
                if (kind // 10 in SYSTEMS and 1 <= kind % 10 <= 7
                        and len(payload) >= 18):
                    sats[SYSTEMS[kind // 10]] = bin(bits(payload, 73, 64)).count("1")
            if time.time() - last >= REPORT_SECONDS:
                print("\nMessages:", ", ".join(
                    "%d x%d" % (k, counts[k]) for k in sorted(counts)))
                print("Satellites:", ", ".join(
                    "%s %d" % (k, sats[k]) for k in sorted(sats)))
                print("Bad checksums:", bad)
                counts, sats, bad = {}, {}, 0
                last = time.time()
    finally:
        sock.close()


def main():
    while True:
        try:
            connect_wifi()
            run()
        except SetupError as err:
            print("STOPPED:", err)
            return
        except OSError as err:
            print("Problem:", err, "- retrying in 15 seconds")
            time.sleep(15)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped")
