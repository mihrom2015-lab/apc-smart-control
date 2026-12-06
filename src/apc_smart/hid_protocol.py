"""APC Smart-UPS HID descriptor parsing and read-only report access."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import time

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
        "battery_test_code": (0x84, 0x58, 0x12),
    }
    telemetry = {
        name: round(value, 3)
        for name, (page, usage, collection) in specs.items()
        if (value := find_value(page, usage, collection)) is not None
    }
    temperature_kelvin = find_value(0x84, 0x36, 0x12)
    if temperature_kelvin is not None:
        telemetry["battery_temperature_c"] = round(temperature_kelvin - 273.15, 2)
    status_specs = {
        "ac_present": (0x85, 0xD0, 0x02),
        "charging": (0x85, 0x44, 0x02),
        "discharging": (0x85, 0x45, 0x02),
        "battery_low": (0x85, 0x43, 0x02),
        "shutdown_imminent": (0x84, 0x73, 0x02),
        "overload": (0x84, 0x65, 0x02),
        "battery_needs_replacement": (0x85, 0x4B, 0x02),
        "remaining_time_limit_expired": (0x85, 0xDB, 0x02),
    }
    for name, (page, usage, collection) in status_specs.items():
        value = find_value(page, usage, collection)
        if value is not None:
            telemetry[name] = bool(value)
    return telemetry


USAGE_NAMES = {
    0x84: {
        0x0001: "iName",
        0x0002: "PresentStatus",
        0x0004: "UPS",
        0x0010: "BatterySystem",
        0x0012: "Battery",
        0x001A: "Input",
        0x001C: "Output",
        0x0024: "PowerSummary",
        0x0030: "Voltage",
        0x0032: "Frequency",
        0x0035: "PercentLoad",
        0x0036: "Temperature",
        0x0040: "ConfigVoltage",
        0x0053: "LowVoltageTransfer",
        0x0054: "HighVoltageTransfer",
        0x0055: "DelayBeforeReboot",
        0x0056: "DelayBeforeStartup",
        0x0057: "DelayBeforeShutdown",
        0x0058: "Test",
        0x005A: "AudibleAlarmControl",
        0x0065: "Overload",
        0x0068: "ShutdownImminent",
        0x0069: "ShutdownRequested",
        0x0073: "ShutdownImminent",
    },
    0x85: {
        0x0042: "BatteryStatusFlag",
        0x0043: "BelowRemainingCapacityLimit",
        0x0044: "Charging",
        0x0045: "Discharging",
        0x004B: "NeedReplacement",
        0x0066: "RemainingCapacity",
        0x0068: "RunTimeToEmpty",
        0x0085: "BatteryInfo",
        0x0089: "SerialNumber",
        0x00D0: "ACPresent",
        0x00D1: "BatteryStatusFlag",
        0x00DB: "RemainingTimeLimitExpired",
    },
}

UNIT_NAMES = {
    0x00000000: "unitless",
    0x00F0D121: "V",
    0x0000F001: "Hz",
    0x00001001: "s",
    0x00010001: "K",
}

FAST_USAGE_TARGETS = (
    (0x85, 0x66, 0x24),
    (0x85, 0x68, 0x24),
    (0x84, 0x30, 0x24),
    (0x84, 0x40, 0x24),
    (0x84, 0x30, 0x1A),
    (0x84, 0x30, 0x1C),
    (0x84, 0x40, 0x1C),
    (0x84, 0x53, 0x1C),
    (0x84, 0x54, 0x1C),
    (0x84, 0x35, 0x1C),
    (0x84, 0x32, 0x1C),
    (0x84, 0x5A, 0x24),
    (0x84, 0x36, 0x12),
    (0x85, 0xD0, 0x02),
    (0x85, 0x44, 0x02),
    (0x85, 0x45, 0x02),
    (0x85, 0x43, 0x02),
    (0x84, 0x73, 0x02),
    (0x84, 0x65, 0x02),
    (0x84, 0x58, 0x12),
    (0x85, 0x4B, 0x02),
    (0x85, 0xDB, 0x02),
)


def usage_name(page: int, usage: int) -> str:
    return USAGE_NAMES.get(page, {}).get(usage, f"{page:04X}:{usage:04X}")


def _report_key(kind: str, report_id: int) -> tuple[str, int]:
    return kind, report_id


class APCDeviceReader:
    """Persistent, read-only USB/HID session for APC Smart-UPS 1000."""

    def __init__(self) -> None:
        self._handle = None
        self._raw_device_info = None
        self.device_info: dict = {}
        self.descriptor = b""
        self.fields: list[dict] = []
        self.report_lengths: dict[str, dict] = {}
        self._lengths_by_key: dict[tuple[str, int], dict] = {}
        self._serial_report_keys: set[tuple[str, int]] = set()
        self._fast_report_keys: list[tuple[str, int]] = []

    @classmethod
    def open_first(cls) -> "APCDeviceReader":
        reader = cls()
        devices = [
            item
            for item in hid.enumerate(APC_VENDOR_ID, TARGET_PRODUCT_ID)
            if item.get("product_id") == TARGET_PRODUCT_ID
        ]
        if not devices:
            raise RuntimeError("APC Smart-UPS 1000 HID interface 051D:0002 not found")
        reader._raw_device_info = devices[0]
        reader.device_info = {
            key: reader._raw_device_info.get(key) for key in SAFE_DEVICE_FIELDS
        }
        reader._handle = hid.device()
        try:
            reader._handle.open_path(reader._raw_device_info["path"])
            reader.descriptor = bytes(reader._handle.get_report_descriptor())
            reader.fields, reader.report_lengths = parse_report_descriptor(reader.descriptor)
            reader._lengths_by_key = {
                (item["kind"], item["report_id"]): item
                for item in reader.report_lengths.values()
            }
            reader._serial_report_keys = {
                (field["kind"], field["report_id"])
                for field in reader.fields
                if field["usage_page"] == 0x85 and 0x89 in field["usages"]
            }
            reader._fast_report_keys = reader._select_fast_reports()
            return reader
        except Exception:
            reader.close()
            raise

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            finally:
                self._handle = None

    def _select_fast_reports(self) -> list[tuple[str, int]]:
        selected: list[tuple[str, int]] = []
        for page, usage, parent in FAST_USAGE_TARGETS:
            candidates = [
                field
                for field in self.fields
                if field["usage_page"] == page
                and usage in field["usages"]
                and parent in _collection_usages(field)
                and field["kind"] in ("feature", "input")
                and (field["kind"], field["report_id"]) not in self._serial_report_keys
            ]
            candidates.sort(key=lambda field: field["kind"] != "feature")
            if candidates:
                key = (candidates[0]["kind"], candidates[0]["report_id"])
                if key not in selected:
                    selected.append(key)
        return selected

    def _read_report(self, kind: str, report_id: int) -> dict:
        if self._handle is None:
            raise RuntimeError("HID interface is closed")
        info = self._lengths_by_key[(kind, report_id)]
        if (kind, report_id) in self._serial_report_keys:
            raise RuntimeError("Serial-number report is intentionally skipped")
        requested = max(2, info["request_bytes_including_id"])
        if requested > 256:
            raise RuntimeError(f"Unusually large HID report ({requested} bytes)")
        if kind == "feature":
            data = self._handle.get_feature_report(report_id, requested)
        elif kind == "input":
            data = self._handle.get_input_report(report_id, requested)
        else:
            raise ValueError(f"Unsupported report type: {kind}")
        raw = bytes(data)
        if not raw:
            raise IOError("HID report returned no data")
        return {
            "kind": kind,
            "report_id": report_id,
            "requested_bytes": requested,
            "returned_bytes": len(raw),
            "data_hex": raw.hex(" "),
        }

    def set_feature_value(
        self,
        usage_page: int,
        usage: int,
        parent_collection: int,
        value: int,
    ) -> dict:
        """Set one known feature value while preserving the rest of its report."""
        if self._handle is None:
            raise RuntimeError("HID interface is closed")
        candidates = [
            field for field in self.fields
            if field["kind"] == "feature"
            and field["usage_page"] == usage_page
            and usage in field["usages"]
            and parent_collection in _collection_usages(field)
            and (field["kind"], field["report_id"]) not in self._serial_report_keys
        ]
        if not candidates:
            raise RuntimeError(
                f"No writable feature for usage {usage_page:04X}:{usage:04X}"
            )
        field = candidates[0]
        report_id = field["report_id"]
        report_info = self._lengths_by_key[("feature", report_id)]
        size = field["report_size_bits"]
        if size <= 0 or size > 32:
            raise RuntimeError(f"Unsupported feature field width: {size} bits")
        if value < field["logical_minimum"] or value > field["logical_maximum"]:
            raise ValueError(
                f"Value {value} outside HID range "
                f"{field['logical_minimum']}..{field['logical_maximum']}"
            )
        requested = max(2, report_info["request_bytes_including_id"])
        if requested > 256:
            raise RuntimeError(f"Unusually large HID report ({requested} bytes)")
        original = bytes(self._handle.get_feature_report(report_id, requested))
        if not original:
            raise IOError("Could not read the current feature report before writing")
        if original[0] != report_id:
            raise IOError(
                f"Unexpected feature report ID 0x{original[0]:02X}; expected 0x{report_id:02X}"
            )
        payload = bytearray(original[1:])
        required_bytes = report_info["data_bytes"]
        if len(payload) < required_bytes:
            raise IOError(
                f"Short feature report: {len(payload)} payload bytes; expected {required_bytes}"
            )

        usage_index = field["usages"].index(usage)
        bit_offset = field["bit_offset"] + usage_index * size
        if bit_offset + size > len(payload) * 8:
            raise IOError("Feature field lies outside the returned report")
        bit_mask = (1 << size) - 1
        packed_value = value & bit_mask
        packed = int.from_bytes(payload, "little")
        packed = (packed & ~(bit_mask << bit_offset)) | (packed_value << bit_offset)
        payload[:] = packed.to_bytes(len(payload), "little")

        packet = bytes((report_id,)) + bytes(payload)
        bytes_written = self._handle.send_feature_report(packet)
        if not bytes_written:
            raise IOError("HID device did not accept the feature report")

        readback_error = None
        observed = None
        try:
            readback = bytes(self._handle.get_feature_report(report_id, requested))
            if readback and readback[0] == report_id:
                readback_values = _decode_field_values(field, readback)
                observed = readback_values[usage_index] if usage_index < len(readback_values) else None
            else:
                readback_error = "Unexpected or empty feature report after write"
        except Exception as exc:
            readback_error = f"{type(exc).__name__}: {exc}"
        return {
            "usage_page": usage_page,
            "usage": usage,
            "report_id": report_id,
            "requested_value": value,
            "readback_value": observed,
            "readback_error": readback_error,
            "bytes_written": bytes_written,
        }

    def _build_field_rows(self, reports: list[dict]) -> list[dict]:
        report_data = {
            (item["kind"], item["report_id"]): bytes.fromhex(item["data_hex"])
            for item in reports
        }
        rows: list[dict] = []
        for field in self.fields:
            kind = field["kind"]
            report_id = field["report_id"]
            page = field["usage_page"]
            usages = field["usages"]
            is_serial_field = page == 0x85 and 0x89 in usages
            key = (kind, report_id)
            report = report_data.get(key)
            values = []
            if report is not None and key not in self._serial_report_keys:
                values = _decode_field_values(field, report)
            labels = usages or [None]
            for index, usage in enumerate(labels):
                if is_serial_field:
                    value: object = "redacted"
                elif report is None:
                    value = "not polled" if kind != "output" else "output report not queried"
                elif index < len(values):
                    value = round(values[index], 6)
                else:
                    value = "unavailable"
                if usage is None:
                    usage_label = "constant/reserved"
                else:
                    usage_label = usage_name(page, usage)
                rows.append(
                    {
                        "path": ".".join(field["collections"]),
                        "kind": kind,
                        "report_id": report_id,
                        "usage_page": page,
                        "usage": usage,
                        "usage_label": usage_label,
                        "value": value,
                        "logical_minimum": field["logical_minimum"],
                        "logical_maximum": field["logical_maximum"],
                        "physical_minimum": field["physical_minimum"],
                        "physical_maximum": field["physical_maximum"],
                        "report_size_bits": field["report_size_bits"],
                        "report_count": field["report_count"],
                        "bit_offset": field["bit_offset"],
                        "unit": field["unit"],
                        "unit_label": UNIT_NAMES.get(field["unit"], f"0x{field['unit']:08X}"),
                        "unit_exponent": field["unit_exponent"],
                        "flags": field["flags"],
                    }
                )
        return rows

    def read_snapshot(self, full: bool = False) -> dict:
        if self._handle is None:
            raise RuntimeError("HID interface is closed")
        started = time.perf_counter()
        if full:
            keys = [
                key
                for key in self._lengths_by_key
                if key[0] in ("input", "feature") and key not in self._serial_report_keys
            ]
        else:
            keys = self._fast_report_keys

        reports: list[dict] = []
        errors: list[str] = []
        for kind, report_id in keys:
            try:
                reports.append(self._read_report(kind, report_id))
            except Exception as exc:
                errors.append(f"{kind} report 0x{report_id:02X}: {type(exc).__name__}: {exc}")

        telemetry = decode_telemetry(self.fields, reports)
        snapshot = {
            "captured_at_utc": datetime.now(timezone.utc).isoformat(),
            "device": dict(self.device_info),
            "descriptor_length": len(self.descriptor),
            "field_count": len(self.fields),
            "report_count": len(reports),
            "full_scan": full,
            "poll_duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "telemetry": telemetry,
            "reports": reports,
            "errors": errors,
        }
        if full:
            snapshot["descriptor_hex"] = self.descriptor.hex(" ")
            snapshot["field_rows"] = self._build_field_rows(reports)
            snapshot["report_lengths"] = list(self.report_lengths.values())
        return snapshot
