/// The REMP v1 frame: an immutable value object and its binary codec.
///
/// Wire layout, all multi-byte integers little-endian:
///
/// ```text
/// offset size field
/// 0      1    version (high nibble) | message_type (low nibble)
/// 1      1    flags
/// 2      8    message_id
/// 10     6    source_id
/// 16     6    destination_id      (all zero = broadcast)
/// 22     4    timestamp           (seconds since rempEpoch)
/// 26     1    priority (bits 7..6) | category (bits 5..2) | reserved
/// 27     1    hop_count (bits 7..4) | ttl (bits 3..0)
/// 28     4    sequence
/// --- fixed header ends at 32 ---
/// 32     9    location block      (only if Flags.hasLocation)
/// ...    2    payload_length      uint16
/// ...    n    payload
/// ...   64    signature           (only if Flags.signed)
/// ...    2    crc16 over everything before it
/// ```
library;

import 'dart:math' as math;
import 'dart:typed_data';

import 'constants.dart';
import 'crc.dart';
import 'errors.dart';

const int fixedHeaderSize = 32;
const int locationBlockSize = 9;
const int crcSize = 2;

/// Coordinates are degrees * 1e5 in an int32: ~1.1 m of resolution, far finer
/// than a civilian GPS fix and two bytes cheaper per coordinate than 1e-7.
const int coordScale = 100000;

/// Accuracy is log-encoded into one byte: `metres = 2^((code - 16) / 8)`.
/// Code 0 is 0.25 m, code 254 is roughly 900 km, and each step is ~9%.
const int accuracyUnknown = 255;
const int accuracyOffset = 16;

int encodeAccuracy(double? metres) {
  if (metres == null || metres <= 0) return accuracyUnknown;
  final code = (math.log(metres) / math.ln2 * 8).round() + accuracyOffset;
  return code < 0 ? 0 : (code > 254 ? 254 : code);
}

double? decodeAccuracy(int code) => code == accuracyUnknown
    ? null
    : math.pow(2, (code - accuracyOffset) / 8).toDouble();

/// A position fix carried inside a frame.
class Location {
  Location(this.latitude, this.longitude, [this.accuracyM]) {
    if (latitude < -90 || latitude > 90) {
      throw EncodeException('latitude out of range: $latitude');
    }
    if (longitude < -180 || longitude > 180) {
      throw EncodeException('longitude out of range: $longitude');
    }
  }

  final double latitude;
  final double longitude;
  final double? accuracyM;

  /// This location rounded to what the wire format can represent.
  ///
  /// Callers that need encode/decode round-tripping to compare equal should
  /// quantise before comparing.
  Location quantised() => Location(
        (latitude * coordScale).round() / coordScale,
        (longitude * coordScale).round() / coordScale,
        decodeAccuracy(encodeAccuracy(accuracyM)),
      );

  @override
  bool operator ==(Object other) =>
      other is Location &&
      other.latitude == latitude &&
      other.longitude == longitude &&
      other.accuracyM == accuracyM;

  @override
  int get hashCode => Object.hash(latitude, longitude, accuracyM);

  @override
  String toString() =>
      'Location($latitude, $longitude, ${accuracyM?.toStringAsFixed(1) ?? '?'} m)';
}

/// A decoded REMP frame. Immutable; forwarders use [withHop].
class Frame {
  Frame({
    required this.messageType,
    required this.messageId,
    required this.sourceId,
    List<int>? destinationId,
    this.timestamp = rempEpoch,
    this.priority = Priority.p3,
    this.category = Category.other,
    this.hopCount = 0,
    this.ttl = defaultTtl,
    this.sequence = 0,
    this.location,
    List<int>? payload,
    this.signature,
    int flags = Flags.relayOk,
  })  : destinationId = Uint8List.fromList(destinationId ?? broadcastId),
        payload = Uint8List.fromList(payload ?? const <int>[]),
        flags = _normaliseFlags(flags, signature, location) {
    _checkLength('message_id', messageId, messageIdSize);
    _checkLength('source_id', sourceId, nodeIdSize);
    _checkLength('destination_id', this.destinationId, nodeIdSize);
    if (signature != null) _checkLength('signature', signature!, signatureSize);
    if (hopCount < 0 || hopCount > maxHopCount) {
      throw EncodeException('hop_count out of range: $hopCount');
    }
    if (ttl < 0 || ttl > maxTtl) {
      throw EncodeException('ttl out of range: $ttl');
    }
    if (sequence < 0 || sequence > 0xFFFFFFFF) {
      throw EncodeException('sequence out of range: $sequence');
    }
    if (this.payload.length > maxPayloadSize) {
      throw EncodeException(
          'payload too large: ${this.payload.length} > $maxPayloadSize');
    }
    final epochOffset = timestamp - rempEpoch;
    if (epochOffset < 0 || epochOffset > 0xFFFFFFFF) {
      throw EncodeException(
          'timestamp outside representable range: $timestamp');
    }
  }

  final MessageType messageType;
  final List<int> messageId;
  final List<int> sourceId;
  final Uint8List destinationId;

  /// Absolute Unix seconds; converted to and from the REMP epoch on the wire.
  final int timestamp;
  final Priority priority;
  final Category category;
  final int hopCount;
  final int ttl;
  final int sequence;
  final Location? location;
  final Uint8List payload;
  final List<int>? signature;

  /// Derived from the optional members, never taken on trust from a caller: a
  /// frame must not be able to lie about its own body.
  final int flags;

  static int _normaliseFlags(
      int flags, List<int>? signature, Location? location) {
    var out = flags & ~(Flags.signed | Flags.hasLocation | Flags.reserved7);
    if (signature != null) out |= Flags.signed;
    if (location != null) out |= Flags.hasLocation;
    return out;
  }

  bool get isBroadcast => destinationId.every((b) => b == 0);
  bool get wantsAck => Flags.has(flags, Flags.requestAck);
  bool get isRelayAllowed => Flags.has(flags, Flags.relayOk) && ttl > 0;
  bool get isSigned => signature != null;
  bool get isEncrypted => Flags.has(flags, Flags.encrypted);
  String get messageIdHex => _hex(messageId);

  /// The copy a relay should transmit: +1 hop, -1 ttl, RELAYED set.
  Frame withHop() {
    if (ttl <= 0) {
      throw const EncodeException('cannot relay a frame with ttl 0');
    }
    return copyWith(
      hopCount: math.min(hopCount + 1, maxHopCount),
      ttl: ttl - 1,
      flags: flags | Flags.relayed,
    );
  }

  Frame withSignature(List<int> value) => copyWith(signature: value);

  Frame copyWith({
    MessageType? messageType,
    List<int>? messageId,
    List<int>? sourceId,
    List<int>? destinationId,
    int? timestamp,
    Priority? priority,
    Category? category,
    int? hopCount,
    int? ttl,
    int? sequence,
    Object? location = _sentinel,
    List<int>? payload,
    Object? signature = _sentinel,
    int? flags,
  }) =>
      Frame(
        messageType: messageType ?? this.messageType,
        messageId: messageId ?? this.messageId,
        sourceId: sourceId ?? this.sourceId,
        destinationId: destinationId ?? this.destinationId,
        timestamp: timestamp ?? this.timestamp,
        priority: priority ?? this.priority,
        category: category ?? this.category,
        hopCount: hopCount ?? this.hopCount,
        ttl: ttl ?? this.ttl,
        sequence: sequence ?? this.sequence,
        location: identical(location, _sentinel)
            ? this.location
            : location as Location?,
        payload: payload ?? this.payload,
        signature: identical(signature, _sentinel)
            ? this.signature
            : signature as List<int>?,
        flags: flags ?? this.flags,
      );

  static const Object _sentinel = Object();

  /// The exact bytes an Ed25519 signature is computed over.
  ///
  /// `hopCount`, `ttl` and the RELAYED flag change on every relay, so they are
  /// neutralised: covering them would mean a signature only ever verifies at
  /// the first hop, which defeats an end-to-end signature in a
  /// store-and-forward mesh. The cost is that a hostile relay can lower a
  /// frame's ttl - which it could achieve anyway by dropping the frame - while
  /// forging the content, source, priority or position stays impossible.
  Uint8List signingImage() => copyWith(
        hopCount: 0,
        ttl: 0,
        flags: (flags & ~Flags.relayed) | Flags.signed,
        signature: null,
      )._encodeBody(forceSignedFlag: true);

  Uint8List _encodeBody({bool forceSignedFlag = false}) {
    final effectiveFlags = forceSignedFlag ? flags | Flags.signed : flags;
    final builder = BytesBuilder();
    final header = Uint8List(fixedHeaderSize);
    final view = ByteData.view(header.buffer);

    header[0] = (protocolVersion << 4) | messageType.value;
    header[1] = effectiveFlags & 0xFF;
    header.setRange(2, 10, messageId);
    header.setRange(10, 16, sourceId);
    header.setRange(16, 22, destinationId);
    view.setUint32(22, timestamp - rempEpoch, Endian.little);
    header[26] = (priority.value << 6) | (category.value << 2);
    header[27] = (hopCount << 4) | ttl;
    view.setUint32(28, sequence, Endian.little);
    builder.add(header);

    final here = location;
    if (here != null) {
      final block = Uint8List(locationBlockSize);
      final blockView = ByteData.view(block.buffer);
      blockView.setInt32(
          0, (here.latitude * coordScale).round(), Endian.little);
      blockView.setInt32(
          4, (here.longitude * coordScale).round(), Endian.little);
      block[8] = encodeAccuracy(here.accuracyM);
      builder.add(block);
    }

    final length = Uint8List(2);
    ByteData.view(length.buffer).setUint16(0, payload.length, Endian.little);
    builder
      ..add(length)
      ..add(payload);
    return builder.toBytes();
  }

  /// Serialise to the REMP v1 wire format.
  Uint8List encode() {
    final builder = BytesBuilder()..add(_encodeBody());
    final sig = signature;
    if (sig != null) builder.add(sig);
    final body = builder.toBytes();

    final out = Uint8List(body.length + crcSize);
    out.setRange(0, body.length, body);
    ByteData.view(out.buffer)
        .setUint16(body.length, crc16(body), Endian.little);
    if (out.length > maxFrameSize) {
      throw FrameTooLargeException(
          'frame is ${out.length} bytes, max $maxFrameSize');
    }
    return out;
  }

  /// Parse a REMP v1 frame. Throws [DecodeException] on any problem.
  static Frame decode(List<int> data) {
    final buffer = Uint8List.fromList(data);
    if (buffer.length < fixedHeaderSize + 2 + crcSize) {
      throw DecodeException('frame too short: ${buffer.length} bytes');
    }
    if (buffer.length > maxFrameSize) {
      throw DecodeException('frame too long: ${buffer.length} bytes');
    }

    final version = buffer[0] >> 4;
    if (version != protocolVersion) {
      throw UnsupportedVersionException(version);
    }

    final body = Uint8List.sublistView(buffer, 0, buffer.length - crcSize);
    final trailing = ByteData.view(buffer.buffer, buffer.offsetInBytes)
        .getUint16(body.length, Endian.little);
    if (crc16(body) != trailing) {
      throw const ChecksumException('CRC-16 mismatch');
    }

    final view = ByteData.view(body.buffer, body.offsetInBytes, body.length);
    final messageType = MessageType.fromValue(buffer[0] & 0x0F);
    if (messageType == null) {
      throw DecodeException(
          'unknown message_type: 0x${(buffer[0] & 0x0F).toRadixString(16)}');
    }
    final flags = body[1];
    final prioCat = body[26];
    final category = Category.fromValue((prioCat >> 2) & 0x0F);
    if (category == null) {
      throw DecodeException('unknown category: ${(prioCat >> 2) & 0x0F}');
    }
    final hopTtl = body[27];

    var offset = fixedHeaderSize;
    Location? location;
    if (Flags.has(flags, Flags.hasLocation)) {
      if (body.length < offset + locationBlockSize) {
        throw const DecodeException('truncated location block');
      }
      location = Location(
        view.getInt32(offset, Endian.little) / coordScale,
        view.getInt32(offset + 4, Endian.little) / coordScale,
        decodeAccuracy(body[offset + 8]),
      );
      offset += locationBlockSize;
    }

    if (body.length < offset + 2) {
      throw const DecodeException('truncated payload length');
    }
    final payloadLength = view.getUint16(offset, Endian.little);
    offset += 2;
    final signatureLength = Flags.has(flags, Flags.signed) ? signatureSize : 0;
    if (body.length != offset + payloadLength + signatureLength) {
      throw DecodeException(
          'length mismatch: body has ${body.length} bytes, header implies '
          '${offset + payloadLength + signatureLength}');
    }

    return Frame(
      messageType: messageType,
      messageId: Uint8List.fromList(body.sublist(2, 10)),
      sourceId: Uint8List.fromList(body.sublist(10, 16)),
      destinationId: Uint8List.fromList(body.sublist(16, 22)),
      timestamp: view.getUint32(22, Endian.little) + rempEpoch,
      priority: Priority.fromValue((prioCat >> 6) & 0x03),
      category: category,
      hopCount: (hopTtl >> 4) & 0x0F,
      ttl: hopTtl & 0x0F,
      sequence: view.getUint32(28, Endian.little),
      location: location,
      payload: body.sublist(offset, offset + payloadLength),
      signature: signatureLength == 0
          ? null
          : Uint8List.fromList(body.sublist(offset + payloadLength)),
      flags: flags,
    );
  }

  @override
  bool operator ==(Object other) =>
      other is Frame &&
      other.messageType == messageType &&
      _bytesEqual(other.messageId, messageId) &&
      _bytesEqual(other.sourceId, sourceId) &&
      _bytesEqual(other.destinationId, destinationId) &&
      other.timestamp == timestamp &&
      other.priority == priority &&
      other.category == category &&
      other.hopCount == hopCount &&
      other.ttl == ttl &&
      other.sequence == sequence &&
      other.location == location &&
      _bytesEqual(other.payload, payload) &&
      _nullableBytesEqual(other.signature, signature) &&
      other.flags == flags;

  @override
  int get hashCode =>
      Object.hash(messageType, messageIdHex, timestamp, sequence, flags);

  @override
  String toString() =>
      'Frame(${messageType.name} ${priority.label} ${category.name} '
      '$messageIdHex hop=$hopCount ttl=$ttl ${payload.length}B'
      '${isSigned ? ' signed' : ''})';
}

void _checkLength(String name, List<int> value, int expected) {
  if (value.length != expected) {
    throw EncodeException('$name must be $expected bytes, got ${value.length}');
  }
}

bool _bytesEqual(List<int> a, List<int> b) {
  if (a.length != b.length) return false;
  for (var i = 0; i < a.length; i++) {
    if (a[i] != b[i]) return false;
  }
  return true;
}

bool _nullableBytesEqual(List<int>? a, List<int>? b) {
  if (a == null || b == null) return a == null && b == null;
  return _bytesEqual(a, b);
}

String _hex(List<int> value) =>
    value.map((b) => b.toRadixString(16).padLeft(2, '0')).join().toUpperCase();
