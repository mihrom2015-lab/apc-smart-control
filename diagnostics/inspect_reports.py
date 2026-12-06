from __future__ import annotations

import json
from pathlib import Path


def main() -> None:
    captures_dir = Path(__file__).parent / "captures"
    paths = sorted(captures_dir.glob("apc_hid_*.json"), key=lambda p: p.stat().st_mtime)
    if not paths:
        raise SystemExit("No capture found.")
    capture = json.loads(paths[-1].read_text(encoding="utf-8"))
    reports = {(item["kind"], item["report_id"]): item for item in capture["reports"]}

    print("Device:", capture["device"].get("product_string"))
    print("Decoded raw values (HID logical units; serial-number report omitted):")
    for field in capture["report_fields"]:
        if field["usage_page"] not in (0x84, 0x85):
            continue
        if field["usage_page"] == 0x85 and 0x89 in field["usages"]:
            continue
        report = reports.get((field["kind"], field["report_id"]))
        if report is None:
            continue
        if field["report_count"] != 1:
            continue
        payload = bytes.fromhex(report["data_hex"])
        if field["report_id"]:
            if not payload or payload[0] != field["report_id"]:
                continue
            payload = payload[1:]
        bit_count = field["report_size_bits"]
        if bit_count <= 0 or field["bit_offset"] + bit_count > len(payload) * 8:
            continue
        raw = int.from_bytes(payload, "little")
        raw = (raw >> field["bit_offset"]) & ((1 << bit_count) - 1)
        if field["logical_minimum"] < 0 and raw & (1 << (bit_count - 1)):
            raw -= 1 << bit_count
        usage_text = ",".join("%04x" % usage for usage in field["usages"])
        path_text = " > ".join(field["collections"])
        print(
            "  %-7s id=%02x page=%04x usage=%s raw=%s unit=%08x exp=%d path=%s"
            % (
                field["kind"],
                field["report_id"],
                field["usage_page"],
                usage_text,
                raw,
                field["unit"],
                field["unit_exponent"],
                path_text,
            )
        )


if __name__ == "__main__":
    main()