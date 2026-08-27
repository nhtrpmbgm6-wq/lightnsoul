/// Device identity: an Ed25519 key pair and the node id derived from it.
///
/// Platform key storage
/// --------------------
/// This class holds the key in process memory and is the reference
/// implementation used by tests and tooling. On a handset the seed is sealed by
/// the platform:
///
/// * **iOS** - Keychain with `kSecAttrAccessibleWhenUnlockedThisDeviceOnly`,
///   wrapped by a Secure Enclave P-256 key where the device has one.
/// * **Android** - Android Keystore, StrongBox-backed where
///   `FEATURE_STRONGBOX_KEYSTORE` is present.
///
/// The Secure Enclave cannot itself hold an Ed25519 key - it is P-256 only - so
/// the enclave key wraps the Ed25519 seed rather than replacing it. That keeps
/// the wire format unchanged and is documented in
/// `docs/security/KEY-MANAGEMENT.md`.
library;

import 'dart:typed_data';

import 'package:ed25519_edwards/ed25519_edwards.dart' as ed;

import 'frame.dart';
import 'ids.dart';

class SignatureVerificationException implements Exception {
  const SignatureVerificationException(this.message);
  final String message;

  @override
  String toString() => 'SignatureVerificationException: $message';
}

/// The part of an identity that is safe to broadcast.
class PublicIdentity {
  PublicIdentity(this.publicKey) : nodeId = deriveNodeId(publicKey);

  final List<int> publicKey;
  final Uint8List nodeId;

  bool verify(List<int> message, List<int> signature) {
    try {
      return ed.verify(
        ed.PublicKey(Uint8List.fromList(publicKey)),
        Uint8List.fromList(message),
        Uint8List.fromList(signature),
      );
    } catch (_) {
      return false;
    }
  }

  /// Whether the frame is signed by this identity *and* claims it.
  ///
  /// Both halves matter. Checking only the signature would let a node replay
  /// someone else's signed frame under its own `sourceId`; checking only the id
  /// would let anyone claim any id.
  bool verifyFrame(Frame frame) {
    final signature = frame.signature;
    if (signature == null) return false;
    if (!_bytesEqual(frame.sourceId, nodeId)) return false;
    return verify(frame.signingImage(), signature);
  }
}

/// A private Ed25519 identity.
class DeviceIdentity {
  DeviceIdentity._(this._keyPair)
      : public = PublicIdentity(_keyPair.publicKey.bytes);

  final ed.KeyPair _keyPair;
  final PublicIdentity public;

  static DeviceIdentity generate() => DeviceIdentity._(ed.generateKey());

  /// Restore from the 32-byte Ed25519 seed held in platform key storage.
  static DeviceIdentity fromSeed(List<int> seed) {
    if (seed.length != 32) {
      throw ArgumentError('ed25519 seed must be 32 bytes, got ${seed.length}');
    }
    final private = ed.newKeyFromSeed(Uint8List.fromList(seed));
    return DeviceIdentity._(ed.KeyPair(private, ed.public(private)));
  }

  Uint8List get nodeId => public.nodeId;
  List<int> get publicKey => public.publicKey;

  /// The 32-byte seed. Only for persistence into platform key storage.
  Uint8List exportSeed() =>
      Uint8List.fromList(_keyPair.privateKey.bytes.sublist(0, 32));

  Uint8List sign(List<int> message) =>
      ed.sign(_keyPair.privateKey, Uint8List.fromList(message));

  /// Return a copy of [frame] carrying this identity's signature.
  ///
  /// Refuses to sign a frame claiming a different source: a signed frame with
  /// someone else's `sourceId` is exactly the artefact an attacker wants, and
  /// there is no legitimate reason to produce one.
  Frame signFrame(Frame frame) {
    if (!_bytesEqual(frame.sourceId, nodeId)) {
      throw ArgumentError(
        'refusing to sign a frame whose source_id (${shortId(frame.sourceId)}) '
        'is not this identity (${shortId(nodeId)})',
      );
    }
    return frame.withSignature(sign(frame.signingImage()));
  }

  @override
  String toString() => 'DeviceIdentity(${shortId(nodeId)})';
}

/// Verify [frame] against [publicKey], throwing on failure.
///
/// Throws rather than returning a bool so a caller cannot forget to check.
void verifyFrame(Frame frame, List<int> publicKey) {
  if (!PublicIdentity(publicKey).verifyFrame(frame)) {
    throw SignatureVerificationException(
        'signature check failed for message ${frame.messageIdHex}');
  }
}

bool _bytesEqual(List<int> a, List<int> b) {
  if (a.length != b.length) return false;
  var difference = 0;
  for (var i = 0; i < a.length; i++) {
    difference |= a[i] ^ b[i];
  }
  return difference == 0;
}
