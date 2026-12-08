"""Bench capture for the ADX-HEME-340 (HL7 v2.3.1 over MLLP). Python 3.9+, stdlib only.

Acts as the LIS: records every byte the analyzer sends, ACKs results the way
the Lab Connect driver does, and answers worklist queries (ORM^O01) with an
ORR^O02 for the queried tube. Captures may hold patient data: use QC or dummy
patients, and keep the capture folder private.

    python3 adx_bench.py                      # listen on 0.0.0.0:5600
    python3 adx_bench.py --port 5100 --pid    # include a dummy PID in ORR
    python3 adx_bench.py --connect 192.168.1.50:5100   # if the analyzer is the server
"""

import argparse
import socket
import time
from datetime import datetime
from pathlib import Path

VT, FS, CR = b"\x0b", b"\x1c", b"\r"


def reply(kind, control, processing, segments):
    now = datetime.now().strftime("%Y%m%d%H%M%S")
    msh = f"MSH|^~\\&|LIS||||{now}||{kind}|{control}|{processing}|2.3.1||||||UNICODE"
    return VT + "\r".join([msh, *segments]).encode() + CR + FS + CR


def respond(msg, args):
    rows = [r.split("|") for r in msg.decode("utf-8", "replace").split("\r") if r]
    if not rows:
        return None
    msh = rows[0] + [""] * 12
    kind, control, processing = msh[8], msh[9], msh[10] or "P"
    if kind == "ORU^R01":
        return reply("ACK^R01", control, processing, [f"MSA|AA|{control}"])
    if kind == "ORM^O01":
        orc = next((r + [""] * 4 for r in rows if r[0] == "ORC"), [""] * 4)
        tube = orc[3].split("^")[0] or orc[2].split("^")[0]
        if not tube or args.no_orders:
            return reply("ORR^O02", control, "P", [f"MSA|AE|{control}"])
        segs = [f"MSA|AA|{control}"]
        if args.pid:
            segs += [
                "PID|1||BENCH-MRN^^^^MR||Bench^Test||19900101000000|Male",
                "PV1|1|Outpatient|",
            ]
        segs += [
            f"ORC|AF|{tube}|{tube}",
            f"OBR|1|{tube}|{tube}|00001^Automated Count^99MRC",
        ]
        return reply("ORR^O02", control, "P", segs)
    return None  # unknown type: record it, send nothing


def serve(conn, args, out):
    raw = (out / "raw.bin").open("ab")
    log = (out / "log.txt").open("a", encoding="utf-8")

    def note(text):
        line = f"{datetime.now().isoformat(timespec='milliseconds')} {text}"
        print(line, flush=True)
        log.write(line + "\n")
        log.flush()

    buf, beats, n, alive = b"", 0, 0, False
    while chunk := conn.recv(65536):
        raw.write(chunk)
        raw.flush()
        buf += chunk
        while True:
            start = buf.find(VT)
            noise = buf if start < 0 else buf[:start]
            if noise:
                if not alive and b"\x02" in noise:
                    alive = True
                    note("heartbeat received: link is up, waiting for messages")
                beats += noise.count(b"\x02")
                other = noise.replace(b"\x02", b"")
                if other:
                    note(f"pre-frame bytes {other!r}")
                buf = buf[len(noise) :]
            end = buf.find(FS + CR)
            if start < 0 or end < 0:
                break
            msg, buf = buf[1:end], buf[end + 2 :]
            n += 1
            (out / f"{n:03d}-in.hl7").write_bytes(msg)
            note(
                f"message {n} in ({beats} heartbeats since last):\n{msg.decode('utf-8', 'replace').replace(chr(13), chr(10))}"
            )
            beats = 0
            answer = respond(msg, args)
            if answer:
                time.sleep(args.delay)
                conn.sendall(answer)
                (out / f"{n:03d}-out.hl7").write_bytes(answer[1:-2])
                note(
                    f"reply {n} out:\n{answer[1:-2].decode().replace(chr(13), chr(10))}"
                )
    note("connection closed")


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--port", type=int, default=5600)
    p.add_argument(
        "--connect", help="host:port, when the analyzer listens instead of dialling out"
    )
    p.add_argument(
        "--pid", action="store_true", help="include a dummy PID/PV1 in ORR^O02"
    )
    p.add_argument(
        "--no-orders", action="store_true", help="answer every query with MSA|AE"
    )
    p.add_argument(
        "--delay", type=float, default=0, help="seconds to wait before replying"
    )
    p.add_argument("--out", default=f"adx-capture-{datetime.now():%Y%m%d-%H%M%S}")
    args = p.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    print(f"Writing capture to {out.resolve()}")
    if args.connect:
        host, port = args.connect.rsplit(":", 1)
        with socket.create_connection((host, int(port))) as conn:
            serve(conn, args, out)
        return
    with socket.create_server(("0.0.0.0", args.port)) as srv:
        while True:
            print(f"Waiting for the analyzer on port {args.port} ...", flush=True)
            conn, addr = srv.accept()
            print(f"Connected from {addr[0]}", flush=True)
            with conn:
                serve(conn, args, out)


if __name__ == "__main__":
    main()
