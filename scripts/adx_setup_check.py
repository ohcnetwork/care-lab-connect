"""First-connection check for the ADX-HEME-340. Python 3.8+, stdlib only, any OS.

Listens on one or more ports as the LIS, logs every connection and every byte the
analyzer sends (heartbeats, HL7 frames, anything else), and ACKs each HL7 message so
the analyzer carries on. Prints this machine's IPv4 addresses first, so you can check
the analyzer's "LIS IP" points here.

    python3 adx_setup_check.py                    # listen on 2575
    python3 adx_setup_check.py 2575 5006          # listen on several ports
    python3 adx_setup_check.py --probe 192.168.0.103:5100   # connect out, only read

Everything goes to the screen and to adx-setup-<time>.log. Results may hold patient
data: keep the log private.
"""

import socket
import sys
import threading
import time
from datetime import datetime

LOG = open(f"adx-setup-{datetime.now():%Y%m%d-%H%M%S}.log", "a", encoding="utf-8")
LOCK = threading.Lock()


def note(text):
    line = f"{datetime.now():%H:%M:%S.%f}"[:-3] + " " + text
    with LOCK:
        print(line, flush=True)
        LOG.write(line + "\n")
        LOG.flush()


def my_ips():
    ips = set()
    try:
        ips.update(
            i[4][0]
            for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        )
    except OSError:
        pass
    try:  # the address used for the default route
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips - {"127.0.0.1"})


def ack(frame):
    """ACK^R01 echoing MSH-10 (control id) and MSH-11 (P or Q), as the HL7 manual shows."""
    msh = frame.split(b"\r", 1)[0].decode("utf-8", "replace").split("|") + [""] * 12
    if msh[0] != "MSH" or msh[8].split("^")[0] != "ORU":
        return None
    now = datetime.now().strftime("%Y%m%d%H%M%S")
    text = f"MSH|^~\\&|LIS||||{now}||ACK^R01|{msh[9]}|{msh[10] or 'P'}|2.3.1||||||UNICODE\rMSA|AA|{msh[9]}\r"
    return b"\x0b" + text.encode() + b"\x1c\r"


def session(conn, who, reply):
    note(f"{who}: CONNECTED")
    buf, beats, total = b"", 0, 0
    conn.settimeout(30)
    while True:
        try:
            data = conn.recv(65536)
        except socket.timeout:
            note(f"{who}: connected, nothing received in 30 s ({total} bytes so far)")
            continue
        except OSError as e:
            note(f"{who}: connection error {e}")
            break
        if not data:
            note(f"{who}: closed by the other side")
            break
        total += len(data)
        note(
            f"{who}: {len(data)} bytes  hex={data[:64].hex(' ')}{' ...' if len(data) > 64 else ''}"
        )
        buf += data
        while True:
            start = buf.find(b"\x0b")
            noise = buf if start < 0 else buf[:start]
            if noise:
                n = noise.count(b"\x02")
                if n and not beats:
                    note(f"{who}: HEARTBEAT received - the link is up")
                beats += n
                other = noise.replace(b"\x02", b"")
                if other:
                    note(f"{who}: non-HL7 bytes {other[:200]!r}")
                buf = buf[len(noise) :]
            end = buf.find(b"\x1c\r")
            if start < 0 or end < 0:
                break
            frame, buf = buf[1:end], buf[end + 2 :]
            note(
                f"{who}: HL7 MESSAGE ({beats} heartbeats before it):\n    "
                + frame.decode("utf-8", "replace").replace("\r", "\n    ")
            )
            answer = ack(frame) if reply else None
            if answer:
                conn.sendall(answer)
                note(f"{who}: sent ACK {answer[1:-2].decode()!r}")
    conn.close()


def listen(port):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("0.0.0.0", port))
    except OSError as e:
        note(f"port {port}: cannot listen ({e}) - is another program using it?")
        return
    srv.listen(5)
    note(f"port {port}: waiting for the analyzer")
    while True:
        conn, addr = srv.accept()
        threading.Thread(
            target=session, args=(conn, f"{addr[0]} -> :{port}", True), daemon=True
        ).start()


def main():
    args = sys.argv[1:]
    note(f"this machine's IPv4 addresses: {', '.join(my_ips()) or 'unknown'}")
    if args[:1] == ["--probe"]:
        host, port = args[1].rsplit(":", 1)
        note(f"probing {host}:{port} (read only)")
        try:
            conn = socket.create_connection((host, int(port)), timeout=5)
        except OSError as e:
            note(f"{host}:{port}: cannot connect ({e})")
            return
        session(conn, f"{host}:{port}", False)
        return
    for port in [int(p) for p in args] or [2575]:
        threading.Thread(target=listen, args=(port,), daemon=True).start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        note("stopped")


if __name__ == "__main__":
    main()
