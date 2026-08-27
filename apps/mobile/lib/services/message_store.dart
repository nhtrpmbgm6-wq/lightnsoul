/// Encrypted local message store.
///
/// SQLCipher rather than plain SQLite: a handset in a disaster area holds
/// identifiable information about people who did not choose to be in a
/// database, and a lost phone must not become a casualty list. The database
/// key is held in platform key storage alongside the signing identity.
///
/// Retention is explicit and configurable (requirement 8): nothing is deleted
/// implicitly, and nothing still being retried is deleted at all - an old
/// undelivered message is a live call for help, not litter.
library;

import 'dart:convert';
import 'dart:typed_data';

import 'package:path/path.dart' as p;
import 'package:path_provider/path_provider.dart';
import 'package:remp/remp.dart';
import 'package:sqflite_sqlcipher/sqflite.dart';

class StoredMessage {
  StoredMessage({
    required this.frame,
    required this.status,
    required this.direction,
    required this.receivedAt,
    this.attempts = 0,
    this.nextAttemptAt,
    this.expiresAt,
    this.lastError = '',
    this.verified = false,
    this.transport = '',
    this.acknowledgedAt,
    this.carry = false,
  });

  final Frame frame;
  MessageStatus status;
  final String direction;
  final int receivedAt;
  int attempts;
  int? nextAttemptAt;
  int? expiresAt;
  String lastError;
  final bool verified;
  final String transport;
  int? acknowledgedAt;

  /// True when this node is only carrying the frame for someone else.
  final bool carry;

  String get messageId => frame.messageIdHex;
  bool get isTerminal => status.isTerminal;
}

class MessageStore {
  MessageStore._(this._db);

  final Database _db;

  static const int schemaVersion = 1;

  /// Open the encrypted database. [password] comes from platform key storage.
  static Future<MessageStore> open(
    String password, {
    String? overridePath,
  }) async {
    final path =
        overridePath ??
        p.join((await getApplicationDocumentsDirectory()).path, 'remp.db');
    final db = await openDatabase(
      path,
      password: password,
      version: schemaVersion,
      onConfigure: (Database db) async {
        await db.execute('PRAGMA foreign_keys = ON');
      },
      onCreate: _createSchema,
    );
    return MessageStore._(db);
  }

  static Future<void> _createSchema(Database db, int version) async {
    for (final statement in _schema) {
      await db.execute(statement);
    }
  }

  static const List<String> _schema = <String>[
    'CREATE TABLE messages ('
        'message_id TEXT PRIMARY KEY,'
        'frame BLOB NOT NULL,'
        'message_type INTEGER NOT NULL,'
        'priority INTEGER NOT NULL,'
        'category INTEGER NOT NULL,'
        'source_id TEXT NOT NULL,'
        'destination_id TEXT NOT NULL,'
        'timestamp INTEGER NOT NULL,'
        'received_at INTEGER NOT NULL,'
        'direction TEXT NOT NULL,'
        "verified INTEGER NOT NULL DEFAULT 0,"
        "transport TEXT NOT NULL DEFAULT '',"
        'carry INTEGER NOT NULL DEFAULT 0)',
    'CREATE TABLE message_status ('
        'message_id TEXT PRIMARY KEY REFERENCES messages(message_id) ON DELETE CASCADE,'
        'status TEXT NOT NULL,'
        'attempts INTEGER NOT NULL DEFAULT 0,'
        'next_attempt_at INTEGER,'
        'expires_at INTEGER,'
        'acknowledged_at INTEGER,'
        "last_error TEXT NOT NULL DEFAULT '')",
    'CREATE TABLE contacts ('
        'node_id TEXT PRIMARY KEY,'
        'public_key TEXT NOT NULL,'
        "display_name TEXT NOT NULL DEFAULT '',"
        'role INTEGER NOT NULL DEFAULT 0,'
        'enrolled INTEGER NOT NULL DEFAULT 0,'
        'last_seen INTEGER NOT NULL)',
    'CREATE TABLE seen_messages ('
        'message_id TEXT PRIMARY KEY,'
        'first_seen INTEGER NOT NULL)',
    'CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)',
    'CREATE INDEX idx_messages_received ON messages(received_at DESC)',
    'CREATE INDEX idx_status_pending ON message_status(status, next_attempt_at)',
  ];

  Future<void> close() => _db.close();

  // ---- messages ---------------------------------------------------------

  Future<void> put(StoredMessage message) async {
    final frame = message.frame;
    await _db.transaction((Transaction txn) async {
      await txn.insert('messages', <String, Object?>{
        'message_id': message.messageId,
        'frame': frame.encode(),
        'message_type': frame.messageType.value,
        'priority': frame.priority.value,
        'category': frame.category.value,
        'source_id': shortId(frame.sourceId),
        'destination_id': shortId(frame.destinationId),
        'timestamp': frame.timestamp,
        'received_at': message.receivedAt,
        'direction': message.direction,
        'verified': message.verified ? 1 : 0,
        'transport': message.transport,
        'carry': message.carry ? 1 : 0,
      }, conflictAlgorithm: ConflictAlgorithm.replace);
      await txn.insert('message_status', <String, Object?>{
        'message_id': message.messageId,
        'status': message.status.wire,
        'attempts': message.attempts,
        'next_attempt_at': message.nextAttemptAt,
        'expires_at': message.expiresAt,
        'acknowledged_at': message.acknowledgedAt,
        'last_error': message.lastError,
      }, conflictAlgorithm: ConflictAlgorithm.replace);
    });
  }

  static const String _joinedSelect =
      'SELECT m.*, s.status, s.attempts, s.next_attempt_at, s.expires_at, '
      's.acknowledged_at, s.last_error FROM messages m '
      'JOIN message_status s ON s.message_id = m.message_id ';

  Future<StoredMessage?> get(String messageId) async {
    final rows = await _db.rawQuery(
      '${_joinedSelect}WHERE m.message_id = ?',
      <Object?>[messageId],
    );
    return rows.isEmpty ? null : _fromRow(rows.first);
  }

  Future<List<StoredMessage>> recent({int limit = 100}) async {
    final rows = await _db.rawQuery(
      '${_joinedSelect}ORDER BY m.received_at DESC LIMIT ?',
      <Object?>[limit],
    );
    return rows.map(_fromRow).toList(growable: false);
  }

  /// Messages due to be attempted, most urgent first.
  Future<List<StoredMessage>> due(int now) async {
    final rows = await _db.rawQuery(
      '${_joinedSelect}'
      "WHERE s.status NOT IN ('ACKNOWLEDGED','FAILED','EXPIRED','CLOSED') "
      'AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= ?) '
      'ORDER BY m.priority ASC, s.next_attempt_at ASC',
      <Object?>[now],
    );
    return rows.map(_fromRow).toList(growable: false);
  }

  Future<void> updateStatus(
    String messageId,
    MessageStatus status, {
    int? attempts,
    int? nextAttemptAt,
    int? acknowledgedAt,
    String? lastError,
  }) async {
    await _db.update(
      'message_status',
      <String, Object?>{
        'status': status.wire,
        if (attempts != null) 'attempts': attempts,
        if (nextAttemptAt != null) 'next_attempt_at': nextAttemptAt,
        if (acknowledgedAt != null) 'acknowledged_at': acknowledgedAt,
        if (lastError != null) 'last_error': lastError,
      },
      where: 'message_id = ?',
      whereArgs: <Object?>[messageId],
    );
  }

  StoredMessage _fromRow(Map<String, Object?> row) => StoredMessage(
    frame: Frame.decode(row['frame']! as Uint8List),
    status: MessageStatus.fromWire(row['status']! as String),
    direction: row['direction']! as String,
    receivedAt: row['received_at']! as int,
    attempts: row['attempts']! as int,
    nextAttemptAt: row['next_attempt_at'] as int?,
    expiresAt: row['expires_at'] as int?,
    acknowledgedAt: row['acknowledged_at'] as int?,
    lastError: (row['last_error'] as String?) ?? '',
    verified: (row['verified']! as int) == 1,
    transport: (row['transport'] as String?) ?? '',
    carry: (row['carry'] as int? ?? 0) == 1,
  );

  // ---- deduplication ----------------------------------------------------

  /// Record a message id as seen. Returns true if it is new.
  ///
  /// Persisted rather than kept in memory, so a phone that restarts mid-incident
  /// does not re-process and re-relay everything it already handled - which on a
  /// flooding mesh is an amplification attack on itself.
  Future<bool> markSeen(String messageId, int now) async {
    final inserted = await _db.insert('seen_messages', <String, Object?>{
      'message_id': messageId,
      'first_seen': now,
    }, conflictAlgorithm: ConflictAlgorithm.ignore);
    return inserted != 0;
  }

  Future<void> pruneSeen(int cutoff) => _db.delete(
    'seen_messages',
    where: 'first_seen < ?',
    whereArgs: <Object?>[cutoff],
  );

  // ---- contacts ---------------------------------------------------------

  Future<void> rememberContact({
    required List<int> nodeId,
    required List<int> publicKey,
    required int now,
    String displayName = '',
    int role = 0,
    bool enrolled = false,
  }) async {
    await _db.insert('contacts', <String, Object?>{
      'node_id': shortId(nodeId),
      'public_key': base64Encode(publicKey),
      'display_name': displayName,
      'role': role,
      'enrolled': enrolled ? 1 : 0,
      'last_seen': now,
    }, conflictAlgorithm: ConflictAlgorithm.replace);
  }

  Future<PublicIdentity?> lookupKey(List<int> nodeId) async {
    final rows = await _db.query(
      'contacts',
      where: 'node_id = ?',
      whereArgs: <Object?>[shortId(nodeId)],
      limit: 1,
    );
    if (rows.isEmpty) return null;
    return PublicIdentity(base64Decode(rows.first['public_key']! as String));
  }

  Future<bool> isEnrolled(List<int> nodeId) async {
    final rows = await _db.query(
      'contacts',
      columns: <String>['enrolled'],
      where: 'node_id = ?',
      whereArgs: <Object?>[shortId(nodeId)],
      limit: 1,
    );
    return rows.isNotEmpty && (rows.first['enrolled']! as int) == 1;
  }

  // ---- retention --------------------------------------------------------

  /// Delete terminal messages older than [cutoff].
  ///
  /// Only terminal ones: anything still being retried stays, however old.
  Future<int> applyRetention(int cutoff) => _db.rawDelete(
    'DELETE FROM messages WHERE message_id IN ('
    '  SELECT m.message_id FROM messages m '
    '  JOIN message_status s ON s.message_id = m.message_id '
    '  WHERE m.received_at < ? '
    "    AND s.status IN ('ACKNOWLEDGED','CLOSED','EXPIRED','FAILED','DELIVERED')"
    ')',
    <Object?>[cutoff],
  );

  Future<String?> setting(String key) async {
    final rows = await _db.query(
      'settings',
      where: 'key = ?',
      whereArgs: <Object?>[key],
      limit: 1,
    );
    return rows.isEmpty ? null : rows.first['value'] as String?;
  }

  Future<void> setSetting(String key, String value) => _db.insert(
    'settings',
    <String, Object?>{'key': key, 'value': value},
    conflictAlgorithm: ConflictAlgorithm.replace,
  );
}
