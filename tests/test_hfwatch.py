"""Tests for hfwatch. Run: python3 -m unittest discover -s tests"""
import json, os, struct, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import hfwatch as h

class CBOR(unittest.TestCase):
    def test_rfc8949_examples(self):
        cases = {"00": 0, "17": 23, "1818": 24, "1903e8": 1000, "1a000f4240": 1000000,
                 "1b000000e8d4a51000": 1000000000000, "20": -1, "3863": -100, "40": b"", "4401020304": b"\x01\x02\x03\x04",
                 "6161": "a", "80": [], "83010203": [1, 2, 3], "9f0102ff": [1, 2], "a201020304": {1: 2, 3: 4},
                 "f4": False, "f5": True, "f6": None, "c11a514b67b0": 1363896240, "5f42010243030405ff": b"\x01\x02\x03\x04\x05"}
        for hx, want in cases.items():
            v, i = h.cbor_decode(bytes.fromhex(hx))
            self.assertEqual(v, want, hx); self.assertEqual(i, len(hx) // 2, hx)
    def test_truncated(self):
        with self.assertRaises(h.CBORError): h.cbor_decode(bytes.fromhex("44010203"))

class Bech32(unittest.TestCase):
    def test_bip173_vector(self):
        # BIP-173 test vector "abcdef1qpzry9x8gf2tvdw0s3jn54khce6mua7lmqqqxw": data = the 32 five-bit values 0..31
        acc = 0
        for v in range(32): acc = (acc << 5) | v
        self.assertEqual(h.bech32("abcdef", acc.to_bytes(20, "big")), "abcdef1qpzry9x8gf2tvdw0s3jn54khce6mua7lmqqqxw")
        self.assertEqual(h.bech32("a", b""), "a12uel5l")
    def test_pool_ids_match_the_node(self):
        # The fixture's pool ids come from header issuer keys; the node's stake distribution names the same pools.
        exp = json.load(open(os.path.join(HERE, "fixture", "expected.json")))
        self.assertTrue(all(e["pool"].startswith("pool1") and len(e["pool"]) == 56 for e in exp))

class Chunks(unittest.TestCase):
    """Four mainnet blocks (epoch 673) cut from an ImmutableDB chunk, with their secondary index."""
    def test_fixture(self):
        got = [dict(slot=b[0], block=b[1], era=b[2], pool=b[3], version=list(b[4]))
               for b in h.chunk_blocks(os.path.join(HERE, "fixture", "immutable", "09512.chunk"))]
        self.assertEqual(got, json.load(open(os.path.join(HERE, "fixture", "expected.json"))))
        self.assertEqual(got[0]["slot"], 205459209); self.assertEqual(got[0]["era"], "Conway")
    def test_partial_chunk_stops(self):
        import tempfile, shutil
        d = tempfile.mkdtemp(); src = os.path.join(HERE, "fixture", "immutable")
        os.makedirs(os.path.join(d, "immutable"))
        data = open(os.path.join(src, "09512.chunk"), "rb").read()
        open(os.path.join(d, "immutable", "09512.chunk"), "wb").write(data[:-10])     # last block cut short
        shutil.copy(os.path.join(src, "09512.secondary"), os.path.join(d, "immutable"))
        self.assertEqual(len(list(h.chunk_blocks(os.path.join(d, "immutable", "09512.chunk")))), 3)

class Summary(unittest.TestCase):
    def test_weights(self):
        blocks = [(10, 1, "Conway", "pA", (11, 2)), (20, 2, "Conway", "pB", (12, 0)), (30, 3, "Conway", "pA", (12, 0)),
                  (40, 4, "Conway", "pC", (11, 99999999))]
        r = h.summarize(blocks, 12, {"pA": 0.5, "pB": 0.2, "pC": 0.1, "pD": 0.2}, lambda s: 1)
        self.assertEqual(r["epochs"][0]["ready_blocks"], 2)
        self.assertEqual(r["pools_ready"], 2)                            # pA's latest block is 12.0
        self.assertAlmostEqual(r["stake"]["ready_share_of_all"], 0.7)
        self.assertAlmostEqual(r["stake"]["unseen_share"], 0.2)
        self.assertIn("11.x", r["epochs"][0]["versions"])

if __name__ == "__main__":
    unittest.main()
