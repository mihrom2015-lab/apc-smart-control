from __future__ import annotations

import json
from pathlib import Path


def main() -> None:
    captures_dir = Path(__file__).parent / "captures"
    paths = sorted(captures_dir.glob("apc_hid_*.json"), key=lambda p: p.stat().st_mtime)
    if not paths:
        raise SystemExit("No capture found.")
    capture = json.loads(paths[-1].read_text(encoding="utf-8"))
    fields = capture["report_fields"]

    print("Latest capture:", paths[-1].name)
    print("Device:", capture["device"].get("product_string"))
    print("Standard Power Device/Battery reports:")
    for report in capture["reports"]:
        related = [
            field for field in fields
            if field["kind"] == report["kind"] and field["report_id"] == report["report_id"]
        ]
        if not related:
            continue
        if any(field["usage_page"] == 0x85 and 0x89 in field["usages"] for field in related):
            continue
        if any(field["usage_page"] not in (0x84, 0x85) for field in related):
            continue
        usages = [
            "page_%04x:%s" % (field["usage_page"], ",".join("%04x" % usage for usage in field["usages"]))
            for field in related
        ]
        print(
            "  %-7s id=%02x len=%d data=%-24s usages=%s"
            % (report["kind"], report["report_id"], report["returned_bytes"], report["data_hex"], " / ".join(usages))
        )
    if capture["errors"]:
        print("Errors:", len(capture["errors"]))


if __name__ == "__main__":
    main()