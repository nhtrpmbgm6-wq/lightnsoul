/// Structured payload codecs, mirroring `remp/payloads.py`.
///
/// Every codec is byte-frugal because the whole frame competes for the 163-byte
/// MeshCore datagram. Text fields always occupy the tail of the payload so they
/// need no length prefix.
library;

import 'dart:convert';
import 'dart:typed_data';

import 'constants.dart';
import 'errors.dart';

/// Decode the trailing UTF-8 text of a payload, tolerating a truncated tail.
///
/// A frame may be clipped by a transport that silently truncates; showing the
/// operator the readable prefix beats discarding an emergency report. Trailing
/// NUL padding is stripped, matching the Python codec.
String _decodeTailText(List<int> data) {
  final text = const Utf8Decoder(allowMalformed: true).convert(data);
  var end = text.length;
  while (end > 0 && text.codeUnitAt(end - 1) == 0) {
    end--;
  }
  return text.substring(0, end);
}

class AckPayload {
  const AckPayload(
      {required this.kind, required this.referenceId, this.note = ''});

  final AckKind kind;
  final List<int> referenceId;
  final String note;

  Uint8List encode() {
    if (referenceId.length != messageIdSize) {
      throw const EncodeException('reference_id must be 8 bytes');
    }
    return (BytesBuilder()
          ..addByte(kind.value)
          ..add(referenceId)
          ..add(utf8.encode(note)))
        .toBytes();
  }

  static AckPayload decode(List<int> data) {
    if (data.length < 1 + messageIdSize) {
      throw const DecodeException('ACK payload too short');
    }
    final kind = AckKind.fromValue(data[0]);
    if (kind == null) {
      throw DecodeException('unknown ack kind ${data[0]}');
    }
    return AckPayload(
      kind: kind,
      referenceId: Uint8List.fromList(data.sublist(1, 1 + messageIdSize)),
      note: _decodeTailText(data.sublist(1 + messageIdSize)),
    );
  }
}

class EmergencyPayload {
  const EmergencyPayload({
    required this.description,
    this.peopleAffected = 0,
    this.caseId = const <int>[],
  });

  final String description;

  /// 0 means "not stated"; 255 means "many / unknown but large".
  final int peopleAffected;

  /// Empty for a citizen's first report; filled in by a support post when the
  /// report is merged into an existing case, and echoed back so the handset can
  /// follow the case without learning who else is on it.
  final List<int> caseId;

  Uint8List encode() {
    if (peopleAffected < 0 || peopleAffected > 255) {
      throw EncodeException('people_affected out of range: $peopleAffected');
    }
    if (caseId.isNotEmpty && caseId.length != messageIdSize) {
      throw const EncodeException('case_id must be empty or 8 bytes');
    }
    return (BytesBuilder()
          ..addByte(peopleAffected)
          ..addByte(caseId.isEmpty ? 0 : 1)
          ..add(caseId)
          ..add(utf8.encode(description)))
        .toBytes();
  }

  static EmergencyPayload decode(List<int> data) {
    if (data.length < 2) {
      throw const DecodeException('EMERGENCY payload too short');
    }
    var offset = 2;
    var caseId = const <int>[];
    if (data[1] != 0) {
      if (data.length < offset + messageIdSize) {
        throw const DecodeException(
            'EMERGENCY payload claims a case_id but is truncated');
      }
      caseId = Uint8List.fromList(data.sublist(offset, offset + messageIdSize));
      offset += messageIdSize;
    }
    return EmergencyPayload(
      description: _decodeTailText(data.sublist(offset)),
      peopleAffected: data[0],
      caseId: caseId,
    );
  }
}

class StatusPayload {
  const StatusPayload({
    required this.caseId,
    required this.status,
    this.priority,
    this.category,
    this.note = '',
  });

  static const List<String> statusCodes = <String>[
    'RECEIVED',
    'TRIAGED',
    'DISPATCHED',
    'IN_PROGRESS',
    'RESOLVED',
    'CLOSED',
    'REJECTED',
    'MERGED',
  ];

  final List<int> caseId;
  final String status;
  final Priority? priority;
  final Category? category;
  final String note;

  Uint8List encode() {
    if (caseId.length != messageIdSize) {
      throw const EncodeException('case_id must be 8 bytes');
    }
    final code = statusCodes.indexOf(status);
    if (code < 0) {
      throw EncodeException('unknown status $status');
    }
    return (BytesBuilder()
          ..add(caseId)
          ..addByte(code)
          ..addByte(priority?.value ?? 0xFF)
          ..addByte(category?.value ?? 0xFF)
          ..add(utf8.encode(note)))
        .toBytes();
  }

  static StatusPayload decode(List<int> data) {
    if (data.length < messageIdSize + 3) {
      throw const DecodeException('STATUS payload too short');
    }
    final code = data[messageIdSize];
    if (code >= statusCodes.length) {
      throw DecodeException('unknown status code $code');
    }
    final prio = data[messageIdSize + 1];
    final cat = data[messageIdSize + 2];
    return StatusPayload(
      caseId: Uint8List.fromList(data.sublist(0, messageIdSize)),
      status: statusCodes[code],
      priority: prio == 0xFF ? null : Priority.fromValue(prio),
      category: cat == 0xFF ? null : Category.fromValue(cat),
      note: _decodeTailText(data.sublist(messageIdSize + 3)),
    );
  }
}

/// Bit flags advertised in a PRESENCE frame.
abstract final class NodeCapability {
  static const int relay = 1 << 0;
  static const int meshcoreBridge = 1 << 1;
  static const int ipUplink = 1 << 2;
  static const int gateway = 1 << 3;
  static const int supportPost = 1 << 4;
  static const int dares = 1 << 5;
  static const int satellite = 1 << 6;

  /// Mains or generator powered: safe to route bulk traffic through.
  static const int powered = 1 << 7;
}

class PresencePayload {
  const PresencePayload({
    required this.batteryPercent,
    required this.capabilities,
    required this.role,
    this.displayName = '',
  });

  final int batteryPercent;
  final int capabilities;
  final int role;
  final String displayName;

  Uint8List encode() {
    if ((batteryPercent < 0 || batteryPercent > 100) && batteryPercent != 255) {
      throw EncodeException('battery_percent out of range: $batteryPercent');
    }
    final head = Uint8List(4);
    head[0] = batteryPercent;
    ByteData.view(head.buffer).setUint16(1, capabilities, Endian.little);
    head[3] = role;
    return (BytesBuilder()
          ..add(head)
          ..add(utf8.encode(displayName)))
        .toBytes();
  }

  static PresencePayload decode(List<int> data) {
    if (data.length < 4) {
      throw const DecodeException('PRESENCE payload too short');
    }
    final bytes = Uint8List.fromList(data);
    return PresencePayload(
      batteryPercent: bytes[0],
      capabilities: ByteData.view(bytes.buffer, bytes.offsetInBytes)
          .getUint16(1, Endian.little),
      role: bytes[3],
      displayName: _decodeTailText(data.sublist(4)),
    );
  }
}

class IdentityPayload {
  const IdentityPayload({
    required this.publicKey,
    required this.role,
    this.displayName = '',
  });

  final List<int> publicKey;
  final int role;
  final String displayName;

  Uint8List encode() {
    if (publicKey.length != 32) {
      throw const EncodeException('public_key must be 32 bytes');
    }
    return (BytesBuilder()
          ..add(publicKey)
          ..addByte(role)
          ..add(utf8.encode(displayName)))
        .toBytes();
  }

  static IdentityPayload decode(List<int> data) {
    if (data.length < 33) {
      throw const DecodeException('IDENTITY payload too short');
    }
    return IdentityPayload(
      publicKey: Uint8List.fromList(data.sublist(0, 32)),
      role: data[32],
      displayName: _decodeTailText(data.sublist(33)),
    );
  }
}

class SyncRequestPayload {
  const SyncRequestPayload(
      {required this.since, this.knownIds = const <List<int>>[]});

  final int since;
  final List<List<int>> knownIds;

  Uint8List encode() {
    if (knownIds.length > 15) {
      throw const EncodeException('at most 15 known_ids fit in a sync request');
    }
    final head = Uint8List(5);
    ByteData.view(head.buffer).setUint32(0, since, Endian.little);
    head[4] = knownIds.length;
    final builder = BytesBuilder()..add(head);
    for (final id in knownIds) {
      if (id.length != messageIdSize) {
        throw const EncodeException('known id must be 8 bytes');
      }
      builder.add(id);
    }
    return builder.toBytes();
  }

  static SyncRequestPayload decode(List<int> data) {
    if (data.length < 5) {
      throw const DecodeException('SYNC_REQUEST payload too short');
    }
    final bytes = Uint8List.fromList(data);
    final since = ByteData.view(bytes.buffer, bytes.offsetInBytes)
        .getUint32(0, Endian.little);
    final count = bytes[4];
    if (bytes.length < 5 + count * messageIdSize) {
      throw const DecodeException('SYNC_REQUEST truncated known-id list');
    }
    return SyncRequestPayload(
      since: since,
      knownIds: <List<int>>[
        for (var i = 0; i < count; i++)
          Uint8List.fromList(bytes.sublist(
              5 + i * messageIdSize, 5 + (i + 1) * messageIdSize)),
      ],
    );
  }
}
