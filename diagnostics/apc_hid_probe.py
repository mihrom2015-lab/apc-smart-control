"""Read-only HID diagnostics for an APC Smart-UPS.

This probe enumerates APC HID interfaces, reads their report descriptors,
and requests current HID input/feature reports. It never sends output reports.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import hid


APC_VENDOR_ID = 0x051D
TARGET_PRODUCT_ID = 0x0002
SAFE_DEVICE_FIELDS = (
    "vendor_id",
    "product_id",
    "release_number",
    "manufacturer_string",
    "product_string",
    "usage_page",
    "usage",
    "interface_number",
    "bus_type",
)


def _signed(value: int, size: int) -> int:
    if size and value & (1 << (size * 8 - 1)):
        value -= 1 << (size * 8)
    return value


def parse_report_descriptor(descriptor: bytes) -> tuple[list[dict], dict]:
    global_state = {
        "usage_page": 0,
        "logical_minimum": 0,
        "logical_maximum": 0,
        "physical_minimum": 0,
        "physical_maximum": 0,
        "unit_exponent": 0,
        "unit": 0,
        "report_size": 0,
        "report_id": 0,
        "report_count": 0,
    }
    global_stack: list[dict] = []
    local_state: dict = {"usages": [], "usage_minimum": None, "usage_maximum": None}
    collection_stack: list[str] = []
    fields: list[dict] = []
    report_bits: dict[tuple[str, int], int] = defaultdict(int)

    def clear_local() -> None:
        local_state.update({"usages": [], "usage_minimum": None, "usage_maximum": None})

    position = 0
    while position < len(descriptor):
        prefix = descriptor[position]
        position += 1
        if prefix == 0xFE:
            if position + 1 >= len(descriptor):
                break
            long_size = descriptor[position]
            position += 2 + long_size
            continue

        size_code = prefix & 0x03
        size = (0, 1, 2, 4)[size_code]
        item_type = (prefix >> 2) & 0x03
        tag = (prefix >> 4) & 0x0F
        raw = descriptor[position : position + size]
        position += size
        unsigned_value = int.from_bytes(raw, "little") if raw else 0
        value = _signed(unsigned_value, size)

        if item_type == 1:  # Global
            if tag == 0:
                global_state["usage_page"] = unsigned_value
            elif tag == 1:
                global_state["logical_minimum"] = value
            elif tag == 2:
                minimum = global_state["logical_minimum"]
                global_state["logical_maximum"] = value if minimum < 0 else unsigned_value
            elif tag == 3:
                global_state["physical_minimum"] = value
            elif tag == 4:
                minimum = global_state["physical_minimum"]
                global_state["physical_maximum"] = value if minimum < 0 else unsigned_value
            elif tag == 5:
                exponent = unsigned_value & 0x0F
                global_state["unit_exponent"] = exponent - 16 if exponent & 0x08 else exponent
            elif tag == 6:
                global_state["unit"] = unsigned_value
            elif tag == 7:
                global_state["report_size"] = unsigned_value
            elif tag == 8:
                global_state["report_id"] = unsigned_value
            elif tag == 9:
                global_state["report_count"] = unsigned_value
            elif tag == 10:
                global_stack.append(global_state.copy())
            elif tag == 11 and global_stack:
                global_state = global_stack.pop()
            continue

        if item_type == 2:  # Local
            if tag == 0:
                local_state["usages"].append(unsigned_value)
            elif tag == 1:
                local_state["usage_minimum"] = unsigned_value
            elif tag == 2:
                local_state["usage_maximum"] = unsigned_value
            continue

        if item_type != 0:
            continue

        if tag == 10:  # Collection
            usages = local_state["usages"]
            collection_usage = usages[0] if usages else None
            if collection_usage is None:
                collection_usage = local_state["usage_minimum"]
            if collection_usage is None:
                label = "collection"
            else:
                label = f"page_{global_state['usage_page']:04x}:usage_{collection_usage:04x}"
            collection_stack.append(label)
        elif tag == 12:  # End Collection
            if collection_stack:
                collection_stack.pop()
        elif tag in (8, 9, 11):  # Input, Output, Feature
            kind = {8: "input", 9: "output", 11: "feature"}[tag]
            usages = list(local_state["usages"])
            if not usages and local_state["usage_minimum"] is not None:
                usages = [local_state["usage_minimum"]]
                if local_state["usage_maximum"] is not None:
                    usages.append(local_state["usage_maximum"])
            report_id = global_state["report_id"]
            bit_count = global_state["report_size"] * global_state["report_count"]
            key = (kind, report_id)
            bit_offset = report_bits[key]
            report_bits[key] += bit_count
            fields.append(
                {
                    "kind": kind,
                    "report_id": report_id,
                    "usage_page": global_state["usage_page"],
                    "usages": usages,
                    "logical_minimum": global_state["logical_minimum"],
                    "logical_maximum": global_state["logical_maximum"],
                    "physical_minimum": global_state["physical_minimum"],
                    "physical_maximum": global_state["physical_maximum"],
                    "unit_exponent": global_state["unit_exponent"],
                    "unit": global_state["unit"],
                    "report_size_bits": global_state["report_size"],
                    "report_count": global_state["report_count"],
                    "bit_offset": bit_offset,
                    "bit_count": bit_count,
                    "flags": unsigned_value,
                    "collections": collection_stack.copy(),
                }
            )
        clear_local()

    lengths = {
        f"{kind}:{report_id}": {
            "kind": kind,
            "report_id": report_id,
            "data_bits": bits,
            "data_bytes": (bits + 7) // 8,
            "request_bytes_including_id": (bits + 7) // 8 + (1 if report_id else 0),
        }
        for (kind, report_id), bits in sorted(report_bits.items())
    }
    return fields, lengths


UNIT_EXPONENT_OFFSETS = {
    0x00F0D121: 7,  # HID Power Device voltage unit
    0x0000F001: 0,  # hertz
    0x00001001: 0,  # seconds
    0x00010001: 0,  # kelvin
    0x00000000: 0,  # unitless flags and percentages
}


def _collection_usages(field: dict) -> list[int]:
    usages = []
    for label in field["collections"]:
        try:
            usages.append(int(label.rsplit("usage_", 1)[1], 16))
        except (IndexError, ValueError):
            continue
    return usages


def _decode_field_values(field: dict, report_data: bytes) -> list[float]:
    report_id = field["report_id"]
    if report_id:
        if not report_data or report_data[0] != report_id:
            return []
        payload = report_data[1:]
    else:
        payload = report_data

    size = field["report_size_bits"]
    count = field["report_count"]
    if size <= 0 or count <= 0:
        return []
    payload_bits = int.from_bytes(payload, "little")
    values: list[float] = []
    for index in range(count):
        offset = field["bit_offset"] + index * size
        if offset + size > len(payload) * 8:
            break
        value = (payload_bits >> offset) & ((1 << size) - 1)
        if field["logical_minimum"] < 0 and value & (1 << (size - 1)):
            value -= 1 << size

        logical_min = field["logical_minimum"]
        logical_max = field["logical_maximum"]
        physical_min = field["physical_minimum"]
        physical_max = field["physical_maximum"]
        if logical_max > logical_min and physical_max > physical_min:
            value = physical_min + (value - logical_min) * (
                (physical_max - physical_min) / (logical_max - logical_min)
            )

        unit_offset = UNIT_EXPONENT_OFFSETS.get(field["unit"], 0)
        exponent = field["unit_exponent"] - unit_offset
        values.append(float(value) * (10**exponent))
    return values


def decode_telemetry(fields: list[dict], reports: list[dict]) -> dict:
    report_data = {
        (report["kind"], report["report_id"]): bytes.fromhex(report["data_hex"])
        for report in reports
    }

    def find_value(usage_page: int, usage: int, parent_collection: int) -> float | None:
        candidates = []
        for field in fields:
            if field["usage_page"] != usage_page or usage not in field["usages"]:
                continue
            if parent_collection not in _collection_usages(field):
                continue
            if field["kind"] not in ("feature", "input"):
                continue
            if (field["kind"], field["report_id"]) not in report_data:
                continue
            candidates.append(field)

        candidates.sort(key=lambda field: field["kind"] != "feature")
        for field in candidates:
            values = _decode_field_values(
                field,
                report_data[(field["kind"], field["report_id"])],
            )
            try:
                usage_index = field["usages"].index(usage)
                return values[usage_index]
            except (ValueError, IndexError):
                continue
        return None

    specs = {
        "battery_charge_percent": (0x85, 0x66, 0x24),
        "battery_runtime_seconds": (0x85, 0x68, 0x24),
        "battery_voltage_v": (0x84, 0x30, 0x24),
        "battery_nominal_voltage_v": (0x84, 0x40, 0x24),
        "input_voltage_v": (0x84, 0x30, 0x1A),
        "output_voltage_v": (0x84, 0x30, 0x1C),
        "output_nominal_voltage_v": (0x84, 0x40, 0x1C),
        "input_transfer_low_v": (0x84, 0x53, 0x1C),
        "input_transfer_high_v": (0x84, 0x54, 0x1C),
        "output_load_percent": (0x84, 0x35, 0x1C),
        "output_frequency_hz": (0x84, 0x32, 0x1C),
        "beeper_control_code": (0x84, 0x5A, 0x24),
    }
    telemetry = {
        name: round(value, 3)
        for name, (page, usage, collection) in specs.items()
        if (value := find_value(page, usage, collection)) is not None
    }
    temperature_kelvin = find_value(0x84, 0x36, 0x12)
    if temperature_kelvin is not None:
        telemetry["battery_temperature_c"] = round(temperature_kelvin - 273.15, 2)
    ac_present = find_value(0x85, 0xD0, 0x02)
    if ac_present is not None:
        telemetry["ac_present"] = bool(ac_present)
    return telemetry


def capture(device_info: dict, output_dir: Path, query_reports: bool) -> dict:
    hid_device = hid.device()
    hid_device.open_path(device_info["path"])
    try:
        descriptor = bytes(hid_device.get_report_descriptor())
        fields, report_lengths = parse_report_descriptor(descriptor)
        captured_reports: list[dict] = []
        errors: list[str] = []
        serial_report_keys = {
            (field["kind"], field["report_id"])
            for field in fields
            if field["usage_page"] == 0x85 and 0x89 in field["usages"]
        }

        if query_reports:
            for key, info in report_lengths.items():
                if info["kind"] not in ("input", "feature"):
                    continue
                report_id = info["report_id"]
                if (info["kind"], report_id) in serial_report_keys:
                    continue
                max_length = max(2, info["request_bytes_including_id"])
                if max_length > 256:
                    errors.append(f"{key}: skipped unusually large report ({max_length} bytes)")
                    continue
                try:
                    if info["kind"] == "feature":
                        result = hid_device.get_feature_report(report_id, max_length)
                    else:
                        result = hid_device.get_input_report(report_id, max_length)
                    captured_reports.append(
                        {
                            "kind": info["kind"],
                            "report_id": report_id,
                            "requested_bytes": max_length,
                            "returned_bytes": len(result),
                            "data_hex": bytes(result).hex(" "),
                        }
                    )
                except Exception as exc:
                    errors.append(f"{key}: {type(exc).__name__}: {exc}")

        telemetry = decode_telemetry(fields, captured_reports)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"apc_hid_{stamp}.json"
        result = {
            "captured_at_utc": datetime.now(timezone.utc).isoformat(),
            "device": {key: device_info.get(key) for key in SAFE_DEVICE_FIELDS},
            "descriptor_length": len(descriptor),
            "descriptor_hex": descriptor.hex(" "),
            "report_fields": fields,
            "report_lengths": list(report_lengths.values()),
            "reports": captured_reports,
            "telemetry": telemetry,
            "errors": errors,
        }
        output_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        result["saved_to"] = str(output_path)
        return result
    finally:
        hid_device.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only APC HID inspection")
    parser.add_argument(
        "--descriptor-only",
        action="store_true",
        help="Read the HID report descriptor but do not request input/feature reports",
    )
    args = parser.parse_args()

    devices = [
        item
        for item in hid.enumerate(APC_VENDOR_ID, TARGET_PRODUCT_ID)
        if item.get("product_id") == TARGET_PRODUCT_ID
    ]
    if not devices:
        print("No APC Smart-UPS 1000 HID interface found (051D:0002).", file=sys.stderr)
        return 2

    for index, item in enumerate(devices, start=1):
        try:
            result = capture(item, Path(__file__).parent / "captures", not args.descriptor_only)
        except Exception as exc:
            print(f"Interface {index}: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue

        print(f"Interface {index}: {result['device'].get('product_string')}")
        print(f"  VID:PID = {item['vendor_id']:04X}:{item['product_id']:04X}")
        print(f"  HID report descriptor = {result['descriptor_length']} bytes")
        print(f"  Report fields = {len(result['report_fields'])}")
        print(f"  Captured input/feature reports = {len(result['reports'])}")
        print(f"  Query errors = {len(result['errors'])}")
        for name, value in result["telemetry"].items():
            print(f"  {name} = {value}")
        print(f"  Saved diagnostic = {result['saved_to']}")
        for error in result["errors"]:
            print(f"  {error}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
