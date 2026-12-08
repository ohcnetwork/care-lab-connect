import importlib.util
import json
import socket
import tempfile
import threading
import unittest
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "adx_bench", ROOT / "scripts" / "adx_bench.py"
)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)
V = {
    k: v.encode()
    for k, v in json.loads(
        (Path(__file__).parent / "vectors" / "adx-heme-340.json").read_text()
    ).items()
    if k != "provenance"
}


def read_frame(sock):
    data = b""
    while not data.endswith(b"\x1c\r"):
        data += sock.recv(4096)
    return data


class BenchTests(unittest.TestCase):
    def test_session(self):
        args = Namespace(pid=True, no_orders=False, delay=0)
        a, b = socket.socketpair()
        with tempfile.TemporaryDirectory() as out:
            t = threading.Thread(target=bench.serve, args=(b, args, Path(out)))
            t.start()
            # Heartbeats between frames, a result split across writes, then QC and a query.
            a.sendall(b"\x02\x02" + V["result"][:50])
            a.sendall(V["result"][50:])
            self.assertIn(b"|ACK^R01|4|P|2.3.1||||||UNICODE\rMSA|AA|4\r", read_frame(a))
            a.sendall(V["qc"])
            self.assertIn(b"|ACK^R01|6|Q|", read_frame(a))
            a.sendall(V["query"])
            orr = read_frame(a)
            self.assertIn(b"MSA|AA|7\rPID|1||BENCH-MRN", orr)
            self.assertIn(b"ORC|AF|1960|1960\rOBR|1|1960|1960|", orr)
            a.close()
            t.join(5)
            b.close()
            saved = sorted(p.name for p in Path(out).iterdir())
            self.assertEqual(saved[:2], ["001-in.hl7", "001-out.hl7"])
            self.assertEqual((Path(out) / "001-in.hl7").read_bytes(), V["result"][1:-2])

    def test_empty_frame_is_ignored(self):
        self.assertIsNone(bench.respond(b"", Namespace(pid=False, no_orders=False)))

    def test_no_orders(self):
        args = Namespace(pid=False, no_orders=True, delay=0)
        self.assertTrue(
            bench.respond(V["query"][1:-2], args).endswith(b"\rMSA|AE|7\r\x1c\r")
        )


if __name__ == "__main__":
    unittest.main()
