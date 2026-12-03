"""Unit tests for `_webapp_output_hash` in ``hermes_cli.web_routers.status``."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from hermes_cli.web_routers.status import _WEBAPP_RECEIPT_CACHE, _webapp_output_hash


class TestWebappOutputHashStatus(unittest.TestCase):
    def setUp(self) -> None:
        _WEBAPP_RECEIPT_CACHE.clear()

    def tearDown(self) -> None:
        _WEBAPP_RECEIPT_CACHE.clear()

    def test_returns_none_when_web_dist_unset_or_missing(self) -> None:
        self.assertIsNone(_webapp_output_hash(SimpleNamespace()))
        self.assertIsNone(_webapp_output_hash(SimpleNamespace(web_dist=None)))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(_webapp_output_hash(SimpleNamespace(web_dist=Path(tmp))))
            bad = Path(tmp) / "hermes-build.json"
            bad.write_text("{not-json", encoding="utf-8")
            self.assertIsNone(_webapp_output_hash(SimpleNamespace(web_dist=Path(tmp))))

    def test_reads_and_refreshes_output_hash_when_receipt_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            receipt = dist / "hermes-build.json"
            receipt.write_text(json.dumps({"outputHash": "hash-one"}), encoding="utf-8")
            state = SimpleNamespace(web_dist=dist)

            self.assertEqual(_webapp_output_hash(state), "hash-one")
            # Second read hits mtime/size cache cleanly.
            self.assertEqual(_webapp_output_hash(state), "hash-one")

            receipt.write_text(json.dumps({"outputHash": "hash-two-updated"}), encoding="utf-8")
            st = receipt.stat()
            os.utime(receipt, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            self.assertEqual(_webapp_output_hash(state), "hash-two-updated")


if __name__ == "__main__":
    unittest.main()
