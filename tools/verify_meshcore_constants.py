"""Cross-check our MeshCore adapter's constants against the firmware source.

Why this exists
---------------
``packages/meshcore-adapter`` was written from ``docs/companion_protocol.md``.
That document carries a "Last Updated" line which is **not maintained** - it read
2026-03-08 while the file had in fact been changed four months later - and the
document itself warns that "some information may be inaccurate".

The firmware is the authority. This script parses the ``#define`` constants out
of ``examples/companion_radio/MyMesh.cpp`` and compares them with the enums in
:mod:`meshcore_adapter.protocol`, so that a firmware change which moves a code
out from under us is a build failure rather than a field failure.

Usage::

    git clone --depth 1 https://github.com/meshcore-dev/meshcore /tmp/meshcore
    python tools/verify_meshcore_constants.py /tmp/meshcore

Exits non-zero on any disagreement. Codes the firmware defines and we do not
implement are reported as informational: we deliberately implement a subset,
but a *push* code we do not recognise is worth knowing about, because on real
hardware it arrives unannounced and gets counted as an unparsable frame.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _package in ("remp-protocol", "transport-core", "meshcore-adapter"):
    sys.path.insert(0, str(ROOT / "packages" / _package / "src"))

from meshcore_adapter import protocol as mc  # noqa: E402

FIRMWARE_FILE = Path("examples/companion_radio/MyMesh.cpp")

#: Firmware name -> our enum member. Where the names differ, the byte value is
#: what matters and the mapping records the rename explicitly rather than
#: matching on a guessed name.
COMMAND_MAP = {
    "CMD_APP_START": mc.Command.APP_START,
    "CMD_SEND_CHANNEL_TXT_MSG": mc.Command.SEND_CHANNEL_MESSAGE,
    "CMD_SYNC_NEXT_MESSAGE": mc.Command.SYNC_NEXT_MESSAGE,
    "CMD_GET_BATT_AND_STORAGE": mc.Command.GET_BATTERY,
    "CMD_DEVICE_QUERY": mc.Command.DEVICE_QUERY,
    "CMD_GET_CHANNEL": mc.Command.GET_CHANNEL,
    "CMD_SET_CHANNEL": mc.Command.SET_CHANNEL,
    "CMD_SEND_CHANNEL_DATA": mc.Command.SEND_CHANNEL_DATA,
}

RESPONSE_MAP = {
    "RESP_CODE_OK": mc.Response.OK,
    "RESP_CODE_ERR": mc.Response.ERROR,
    "RESP_CODE_CONTACTS_START": mc.Response.CONTACT_START,
    "RESP_CODE_CONTACT": mc.Response.CONTACT,
    "RESP_CODE_END_OF_CONTACTS": mc.Response.CONTACT_END,
    "RESP_CODE_SELF_INFO": mc.Response.SELF_INFO,
    "RESP_CODE_SENT": mc.Response.MSG_SENT,
    "RESP_CODE_CONTACT_MSG_RECV": mc.Response.CONTACT_MSG_RECV,
    "RESP_CODE_CHANNEL_MSG_RECV": mc.Response.CHANNEL_MSG_RECV,
    "RESP_CODE_CURR_TIME": mc.Response.CURRENT_TIME,
    "RESP_CODE_NO_MORE_MESSAGES": mc.Response.NO_MORE_MSGS,
    "RESP_CODE_BATT_AND_STORAGE": mc.Response.BATTERY,
    "RESP_CODE_DEVICE_INFO": mc.Response.DEVICE_INFO,
    "RESP_CODE_CONTACT_MSG_RECV_V3": mc.Response.CONTACT_MSG_RECV_V3,
    "RESP_CODE_CHANNEL_MSG_RECV_V3": mc.Response.CHANNEL_MSG_RECV_V3,
    "RESP_CODE_CHANNEL_INFO": mc.Response.CHANNEL_INFO,
    "RESP_CODE_CHANNEL_DATA_RECV": mc.Response.CHANNEL_DATA_RECV,
    "PUSH_CODE_ADVERT": mc.Response.ADVERTISEMENT,
    "PUSH_CODE_PATH_UPDATED": mc.Response.PATH_UPDATED,
    "PUSH_CODE_SEND_CONFIRMED": mc.Response.ACK,
    "PUSH_CODE_MSG_WAITING": mc.Response.MESSAGES_WAITING,
    "PUSH_CODE_RAW_DATA": mc.Response.RAW_DATA,
    "PUSH_CODE_LOGIN_SUCCESS": mc.Response.LOGIN_SUCCESS,
    "PUSH_CODE_LOGIN_FAIL": mc.Response.LOGIN_FAIL,
    "PUSH_CODE_STATUS_RESPONSE": mc.Response.STATUS_RESPONSE,
    "PUSH_CODE_LOG_RX_DATA": mc.Response.LOG_DATA,
    "PUSH_CODE_TRACE_DATA": mc.Response.TRACE_DATA,
    "PUSH_CODE_NEW_ADVERT": mc.Response.NEW_ADVERT,
    "PUSH_CODE_TELEMETRY_RESPONSE": mc.Response.TELEMETRY_RESPONSE,
    "PUSH_CODE_BINARY_RESPONSE": mc.Response.BINARY_RESPONSE,
    "PUSH_CODE_PATH_DISCOVERY_RESPONSE": mc.Response.PATH_DISCOVERY_RESPONSE,
    "PUSH_CODE_CONTROL_DATA": mc.Response.CONTROL_DATA,
    "PUSH_CODE_CONTACT_DELETED": mc.Response.CONTACT_DELETED,
    "PUSH_CODE_CONTACTS_FULL": mc.Response.CONTACTS_FULL,
}

ERROR_MAP = {
    "ERR_CODE_UNSUPPORTED_CMD": mc.ErrorCode.UNSUPPORTED_COMMAND,
    "ERR_CODE_NOT_FOUND": mc.ErrorCode.NOT_FOUND,
    "ERR_CODE_TABLE_FULL": mc.ErrorCode.TABLE_FULL,
    "ERR_CODE_BAD_STATE": mc.ErrorCode.BAD_STATE,
    "ERR_CODE_FILE_IO_ERROR": mc.ErrorCode.FILE_IO_ERROR,
    "ERR_CODE_ILLEGAL_ARG": mc.ErrorCode.ILLEGAL_ARG,
}

_DEFINE = re.compile(
    r"^\s*#define\s+((?:CMD|RESP_CODE|PUSH_CODE|ERR_CODE)_[A-Z0-9_]+)\s+"
    r"(0x[0-9a-fA-F]+|\d+)\b"
)


def parse_firmware(path: Path) -> dict[str, int]:
    constants: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _DEFINE.match(line)
        if match:
            constants[match.group(1)] = int(match.group(2), 0)
    return constants


#: MAX_CHANNEL_DATA_LENGTH is defined as an expression, not a literal, and the
#: MAX_FRAME_SIZE it derives from lives in a different file. Resolving it needs
#: its own step - which is why the first version of this script missed that the
#: firmware had grown the frame by four bytes while the document still said 163.
FRAME_SIZE_FILE = Path("src/helpers/BaseSerialInterface.h")
_FRAME_SIZE = re.compile(r"^\s*#define\s+MAX_FRAME_SIZE\s+(\d+)")


def check_datagram_limit(root: Path) -> int:
    """Compare our datagram MTU with the one the firmware actually enforces.

    Being *below* the firmware's limit is safe and is reported as such: it costs
    payload bytes, nothing else. Being *above* it is a defect - the firmware
    would reject every oversized datagram with ERR_CODE_ILLEGAL_ARG - and fails.
    """
    source = root / FRAME_SIZE_FILE
    if not source.is_file():
        print(f"  SKIP     {FRAME_SIZE_FILE} not found; cannot resolve MAX_FRAME_SIZE")
        return 0

    frame_size = None
    for line in source.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _FRAME_SIZE.match(line)
        if match:
            frame_size = int(match.group(1))
            break
    if frame_size is None:
        print(f"  SKIP     no MAX_FRAME_SIZE literal in {FRAME_SIZE_FILE}")
        return 0

    firmware_limit = frame_size - 9  # MAX_CHANNEL_DATA_LENGTH
    ours = mc.MAX_CHANNEL_DATA_LENGTH
    print(f"  firmware MAX_FRAME_SIZE          {frame_size}")
    print(f"  firmware MAX_CHANNEL_DATA_LENGTH {firmware_limit}")
    print(f"  ours                             {ours}")
    if ours > firmware_limit:
        print(
            f"  UNSAFE   we would send up to {ours} bytes into a {firmware_limit}-byte "
            "limit; the firmware rejects those with ERR_CODE_ILLEGAL_ARG"
        )
        return 1
    if ours < firmware_limit:
        print(
            f"  ok       conservative by {firmware_limit - ours} bytes - safe, and "
            "that much payload left unused"
        )
    else:
        print("  ok       exact match")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        print("error: pass the path to a MeshCore checkout", file=sys.stderr)
        return 2

    source = Path(argv[1]) / FIRMWARE_FILE
    if not source.is_file():
        print(f"error: {source} not found - is that a MeshCore checkout?", file=sys.stderr)
        return 2

    firmware = parse_firmware(source)
    if not firmware:
        print(f"error: no constants parsed from {source}", file=sys.stderr)
        return 2
    print(f"parsed {len(firmware)} constants from {source}\n")

    failures = 0
    for label, mapping in (
        ("commands", COMMAND_MAP),
        ("responses and pushes", RESPONSE_MAP),
        ("error codes", ERROR_MAP),
    ):
        print(f"--- {label} ---")
        for name, ours in sorted(mapping.items(), key=lambda kv: int(kv[1])):
            theirs = firmware.get(name)
            if theirs is None:
                print(f"  MISSING  {name}: not defined in this firmware")
                failures += 1
            elif theirs != int(ours):
                print(
                    f"  MISMATCH {name}: firmware {theirs:#04x}, "
                    f"ours {int(ours):#04x} ({ours.name})"
                )
                failures += 1
            else:
                print(f"  ok       {name:<32} {theirs:#04x}  {ours.name}")
        print()

    print("--- datagram size limit ---")
    failures += check_datagram_limit(Path(argv[1]))
    print()

    # A push code we do not recognise is not a failure, but it is worth knowing:
    # on real hardware it arrives unannounced and lands in the unparsable-frame
    # counter, which makes a healthy link look like it is corrupting data.
    known = {int(v) for v in RESPONSE_MAP.values()}
    unknown_pushes = {
        name: value
        for name, value in firmware.items()
        if name.startswith("PUSH_CODE_") and value not in known
    }
    if unknown_pushes:
        print("--- push codes the firmware sends that we do not recognise ---")
        for name, value in sorted(unknown_pushes.items(), key=lambda kv: kv[1]):
            print(f"  {value:#04x}  {name}")
        print()

    if failures:
        print(f"FAILED: {failures} disagreement(s) with the firmware")
        return 1
    print("All mapped constants agree with the firmware source.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
