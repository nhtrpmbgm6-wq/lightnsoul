/// Identifier derivation for REMP.
library;

import 'dart:typed_data';

import 'package:crypto/crypto.dart';

import 'constants.dart';
import 'errors.dart';

/// The window a REMP timestamp can represent.
const int minTimestamp = rempEpoch;
const int maxTimestamp = rempEpoch + 0xFFFFFFFF;

/// `node_id = SHA-256(ed25519_public_key)[:6]`.
///
/// Derived, never chosen: a node cannot claim someone else's identifier without
/// also holding the matching private key, so identity spoofing collapses into
/// key theft. Six bytes is only 48 bits, so a node id is a *routing*
/// identifier and never an authorisation credential - see the threat model.
Uint8List deriveNodeId(List<int> publicKey) {
  if (publicKey.length != 32) {
    throw EncodeException(
        'ed25519 public key must be 32 bytes, got ${publicKey.length}');
  }
  return Uint8List.fromList(
      sha256.convert(publicKey).bytes.sublist(0, nodeIdSize));
}

bool nodeIdMatches(List<int> nodeId, List<int> publicKey) {
  try {
    final derived = deriveNodeId(publicKey);
    if (derived.length != nodeId.length) return false;
    var difference = 0;
    for (var i = 0; i < derived.length; i++) {
      difference |= derived[i] ^ nodeId[i];
    }
    return difference == 0;
  } on EncodeException {
    return false;
  }
}

/// `message_id = SHA-256(source_id || uint32le(sequence) || uint32le(epoch))[:8]`.
///
/// Deterministic, so a node retrying the same message after a reboot produces
/// the same id and downstream deduplication still works.
Uint8List deriveMessageId(List<int> sourceId, int sequence, int timestamp) {
  if (sourceId.length != nodeIdSize) {
    throw EncodeException(
        'source_id must be $nodeIdSize bytes, got ${sourceId.length}');
  }
  if (sequence < 0 || sequence > 0xFFFFFFFF) {
    throw EncodeException('sequence out of range: $sequence');
  }
  final epochOffset = timestamp - rempEpoch;
  if (epochOffset < 0 || epochOffset > 0xFFFFFFFF) {
    throw EncodeException('timestamp outside representable range: $timestamp');
  }
  final material = BytesBuilder()
    ..add(sourceId)
    ..add(_uint32le(sequence))
    ..add(_uint32le(epochOffset));
  return Uint8List.fromList(
      sha256.convert(material.toBytes()).bytes.sublist(0, messageIdSize));
}

/// Force a timestamp into the range the wire format can represent.
///
/// A handset whose real-time clock is dead reports 1970, or 2106, or whatever
/// its uninitialised register holds. Refusing to encode that would mean the
/// device cannot call for help at all, which is the one outcome this platform
/// exists to prevent. Nothing load-bearing depends on a sender's clock:
/// deduplication keys on the message id, replay protection on the sequence
/// counter, and expiry is measured by each node against its own clock.
int clampTimestamp(int value) => value < minTimestamp
    ? minTimestamp
    : (value > maxTimestamp ? maxTimestamp : value);

/// Whether a claimed timestamp is close enough to ours to display as-is.
bool timestampIsPlausible(int value, int now, {int toleranceSeconds = 86400}) =>
    (value - now).abs() <= toleranceSeconds;

/// Human-facing short form used in the UI and logs.
String shortId(List<int> value) =>
    value.map((b) => b.toRadixString(16).padLeft(2, '0')).join().toUpperCase();

Uint8List _uint32le(int value) {
  final out = Uint8List(4);
  ByteData.view(out.buffer).setUint32(0, value, Endian.little);
  return out;
}
