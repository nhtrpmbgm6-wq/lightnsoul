/// Wire-level constants for REMP v1.
///
/// This file is the Dart mirror of `packages/remp-protocol/src/remp/constants.py`.
/// The two are kept in step by the shared golden vectors in
/// `docs/protocol/vectors/remp-v1-vectors.json`, which both test suites load:
/// a handset that encodes a P1 report the gateway cannot decode is a defect
/// neither suite would catch on its own.
library;

/// Protocol version in the high nibble of byte 0.
const int protocolVersion = 1;

/// REMP timestamps are seconds since 2020-01-01T00:00:00Z, not the Unix epoch.
/// This buys ~50 years of headroom inside a uint32 and keeps the field at four
/// bytes, which matters when the whole frame competes for 163 bytes of LoRa.
const int rempEpoch = 1577836800;

/// Node identifiers are the first six bytes of SHA-256 over the Ed25519 public
/// key, matching MeshCore's contact public-key prefix length.
const int nodeIdSize = 6;

/// Globally unique message identifier, used for deduplication everywhere.
const int messageIdSize = 8;

/// Ed25519 detached signature length.
const int signatureSize = 64;

/// Largest frame this implementation encodes or accepts.
const int maxFrameSize = 1024;

/// Largest application payload: [maxFrameSize] minus the worst-case header.
const int maxPayloadSize =
    maxFrameSize - 32 - 9 - signatureSize - 2 - 2;

/// MeshCore `MAX_CHANNEL_DATA_LENGTH`, from the published companion protocol.
/// A REMP frame larger than this must be fragmented before it can ride LoRa.
const int meshcoreGrpDataMtu = 163;

/// MeshCore application identifier for REMP traffic.
///
/// 0xFF00-0xFFFE is the development range MeshCore allows without registration.
/// This MUST be replaced with an allocated value from 0x0100-0xFEFF before any
/// public deployment.
const int meshcoreDataTypeRemp = 0xFF10;

/// Broadcast destination: a node id of all zeroes.
final List<int> broadcastId = List<int>.filled(nodeIdSize, 0);

const int defaultTtl = 7;
const int maxTtl = 15;
const int maxHopCount = 15;

/// Low nibble of byte 0.
enum MessageType {
  emergency(0x0),
  text(0x1),
  ack(0x2),
  status(0x3),
  bulletin(0x4),
  presence(0x5),
  identity(0x6),
  syncRequest(0x7);

  const MessageType(this.value);
  final int value;

  static MessageType? fromValue(int value) {
    for (final type in MessageType.values) {
      if (type.value == value) return type;
    }
    return null;
  }
}

/// Two-bit priority. Lower numeric value means more urgent.
enum Priority {
  /// Life-threatening.
  p1(0),

  /// Urgent.
  p2(1),

  /// Operationally important.
  p3(2),

  /// Informational.
  p4(3);

  const Priority(this.value);
  final int value;

  static Priority fromValue(int value) => Priority.values[value & 0x03];

  String get label => name.toUpperCase();
}

/// Four-bit incident category.
enum Category {
  medical(0),
  fire(1),
  security(2),
  energy(3),
  water(4),
  food(5),
  shelter(6),
  infrastructure(7),
  communication(8),
  transport(9),
  other(10);

  const Category(this.value);
  final int value;

  static Category? fromValue(int value) {
    for (final category in Category.values) {
      if (category.value == value) return category;
    }
    return null;
  }
}

/// Byte 1 of the frame header.
abstract final class Flags {
  static const int none = 0;
  static const int signed = 1 << 0;
  static const int hasLocation = 1 << 1;
  static const int requestAck = 1 << 2;
  static const int encrypted = 1 << 3;
  static const int relayOk = 1 << 4;
  static const int relayed = 1 << 5;
  static const int fragmented = 1 << 6;
  static const int reserved7 = 1 << 7;

  static bool has(int flags, int flag) => (flags & flag) != 0;
}

/// Local lifecycle states of a message in the outbox.
enum MessageStatus {
  draft,
  queued,
  sending,
  sent,
  delivered,
  acknowledged,
  forwarded,
  failed,
  expired,
  closed;

  String get wire => name.toUpperCase();

  bool get isTerminal =>
      this == MessageStatus.acknowledged ||
      this == MessageStatus.failed ||
      this == MessageStatus.expired ||
      this == MessageStatus.closed;

  static MessageStatus fromWire(String value) => MessageStatus.values
      .firstWhere((s) => s.wire == value.toUpperCase(),
          orElse: () => MessageStatus.draft);
}

/// First byte of an ACK payload.
enum AckKind {
  received(0),
  delivered(1),
  acknowledged(2),
  rejected(3);

  const AckKind(this.value);
  final int value;

  static AckKind? fromValue(int value) {
    for (final kind in AckKind.values) {
      if (kind.value == value) return kind;
    }
    return null;
  }
}
