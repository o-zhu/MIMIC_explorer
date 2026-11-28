#!/usr/bin/env python3
"""Package the largest verified public CSV without changing its scientific bytes."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path


def sha(data):
    return hashlib.sha256(data).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--audit", type=Path, default=Path("audits/spo2/waveform"))
    a = p.parse_args()
    manifest = json.loads((a.audit / "source_manifest.json").read_text())
    raw_name = "six_hour_windows.csv"
    raw = (a.audit / raw_name).read_bytes()
    expected = manifest["outputs"][raw_name]
    if sha(raw) != expected:
        raise ValueError("CSV differs from the executed census receipt")
    packed = gzip.compress(raw, compresslevel=9, mtime=0)
    if gzip.decompress(packed) != raw:
        raise ValueError("Lossless package roundtrip failed")
    filename = raw_name + ".gz"
    (a.audit / filename).write_bytes(packed)
    receipt = {"source_csv": raw_name, "source_csv_sha256": sha(raw),
               "source_csv_bytes": len(raw), "published_file": filename,
               "published_file_sha256": sha(packed), "published_file_bytes": len(packed),
               "roundtrip_exact": True, "gzip_mtime": 0,
               "script_sha256": sha(Path(__file__).read_bytes()),
               "note": "The raw CSV is regenerated locally; the lossless gzip is versioned in GitHub."}
    (a.audit / "compressed_export.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
