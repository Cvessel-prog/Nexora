"""Tests for segmented audit-log rotation (core.security).

Rotation must keep the ledger one continuous hash chain across sealed segments
and the live file, and must stay tamper-evident on both.  The threshold is
lowered for the test so a handful of events trigger a seal; behaviour below the
threshold is unchanged (single live file, no manifest).
"""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from core import profile, security


def _append_many(root: Path, count: int) -> None:
    for index in range(count):
        security.append_event(
            root, client_id=f"c{index}", event_type="test.event", resource_type="test",
            scope="profile:read", result="allowed", reason_code="TEST",
        )


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "vault"
        profile.init(str(root))

        # Below the threshold: the original single-file behaviour is unchanged.
        _append_many(root, 3)
        assert not (root / security.AUDIT_MANIFEST_FILE).exists()
        assert not list((root / security.AUDIT_DIR).glob("security.*.jsonl"))
        integrity = security.verify_audit(root)
        assert integrity["status"] == "verified" and integrity["events"] == 3

        # Lower the threshold so more events force at least one seal.
        original = security.AUDIT_ROTATE_BYTES
        security.AUDIT_ROTATE_BYTES = 300
        try:
            _append_many(root, 20)
        finally:
            security.AUDIT_ROTATE_BYTES = original

        segments = sorted((root / security.AUDIT_DIR).glob(security.AUDIT_SEGMENT_FORMAT.format("*")))
        assert segments, "expected at least one sealed segment"
        assert (root / security.AUDIT_MANIFEST_FILE).is_file()
        manifest = json.loads((root / security.AUDIT_MANIFEST_FILE).read_text(encoding="utf-8"))
        assert len(manifest["segments"]) == len(segments)

        # The whole ledger still verifies as one chain, with every event counted.
        integrity = security.verify_audit(root)
        assert integrity["status"] == "verified", integrity
        assert integrity["events"] == 23, integrity
        query = security.query_events(root, page_size=1000)
        assert query["total"] == 23 and len(query["items"]) == 23

        # The live file links to the last sealed root (chain continuity).
        live_prev = security._live_first_prev(root / security.AUDIT_FILE)
        assert live_prev == manifest["segments"][-1]["rootHash"]

        # Tampering with a sealed segment's last record changes its root hash:
        # the append guard detects the root mismatch and fails closed, and the
        # full verify flags the whole ledger invalid.
        target = segments[-1]
        lines = target.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[-1])
        record["reasonCode"] = "TAMPERED"
        lines[-1] = json.dumps(record, ensure_ascii=False)
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert security.verify_audit(root)["status"] == "invalid"
        assert security.query_events(root, page_size=10)["total"] == 0
        try:
            security.append_event(root, client_id="x", event_type="test.event", resource_type="test", scope="profile:read", result="allowed", reason_code="TEST")
            raise AssertionError("tampered audit must block protected writes")
        except RuntimeError:
            pass

    print("audit rotation tests passed")


if __name__ == "__main__":
    main()
