/// Device identity, held in platform key storage.
///
/// The Ed25519 seed lives in the Keychain (iOS) or the Android Keystore, both
/// reached through `flutter_secure_storage`, and is loaded into memory only
/// while the app is running. See `docs/security/KEY-MANAGEMENT.md` for why the
/// Secure Enclave wraps this key rather than holding it: the enclave supports
/// P-256 only and cannot store an Ed25519 key directly.
library;

import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:remp/remp.dart';

class IdentityService {
  IdentityService({FlutterSecureStorage? storage})
    : _storage =
          storage ??
          const FlutterSecureStorage(
            iOptions: IOSOptions(
              // Never synced to iCloud and never restored to another device:
              // an emergency identity that follows a backup onto someone
              // else's phone is an impersonation waiting to happen.
              accessibility: KeychainAccessibility.first_unlock_this_device,
              synchronizable: false,
            ),
            aOptions: AndroidOptions(encryptedSharedPreferences: true),
          );

  static const String _seedKey = 'remp.identity.seed';
  static const String _sequenceKey = 'remp.identity.sequence';
  static const String _nameKey = 'remp.identity.name';
  static const String _dbKeyKey = 'remp.database.key';

  /// How far the counter jumps on restore.
  ///
  /// Sequence numbers issued but not flushed before a crash must never be
  /// reused: to every peer that already saw them, a reused number is
  /// indistinguishable from a replay and the message is silently dropped.
  static const int rebootGap = 16;

  final FlutterSecureStorage _storage;

  DeviceIdentity? _identity;
  int _sequence = 0;
  String _displayName = '';

  DeviceIdentity get identity {
    final value = _identity;
    if (value == null) {
      throw StateError('IdentityService.load() has not completed');
    }
    return value;
  }

  String get displayName => _displayName;
  Uint8List get nodeId => identity.nodeId;
  String get nodeIdHex => shortId(identity.nodeId);

  /// Load the identity, generating one on first run.
  Future<DeviceIdentity> load() async {
    final stored = await _storage.read(key: _seedKey);
    if (stored != null) {
      _identity = DeviceIdentity.fromSeed(base64Decode(stored));
    } else {
      final created = DeviceIdentity.generate();
      await _storage.write(
        key: _seedKey,
        value: base64Encode(created.exportSeed()),
      );
      _identity = created;
    }

    final persisted =
        int.tryParse(await _storage.read(key: _sequenceKey) ?? '0') ?? 0;
    _sequence = persisted + rebootGap;
    await _persistSequence();

    _displayName = await _storage.read(key: _nameKey) ?? '';
    return identity;
  }

  /// The SQLCipher key for the local database.
  ///
  /// Separate from the signing seed and generated independently, so that
  /// rotating one does not force rotating the other.
  Future<String> databaseKey() async {
    final existing = await _storage.read(key: _dbKeyKey);
    if (existing != null) return existing;
    final generated = base64Encode(DeviceIdentity.generate().exportSeed());
    await _storage.write(key: _dbKeyKey, value: generated);
    return generated;
  }

  Future<void> setDisplayName(String value) async {
    _displayName = value;
    await _storage.write(key: _nameKey, value: value);
  }

  /// Next outbound sequence number, persisted before it is handed out.
  Future<int> nextSequence() async {
    _sequence = (_sequence + 1) & 0xFFFFFFFF;
    await _persistSequence();
    return _sequence;
  }

  Future<void> _persistSequence() =>
      _storage.write(key: _sequenceKey, value: _sequence.toString());

  /// Delete the identity. Irreversible: everything this device signed becomes
  /// unattributable and peers treat it as a brand new, unknown node.
  Future<void> reset() async {
    await _storage.delete(key: _seedKey);
    await _storage.delete(key: _sequenceKey);
    _identity = null;
    _sequence = 0;
  }
}
