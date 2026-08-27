/// The handset's message pipeline: compose, queue, send, receive, acknowledge.
///
/// This is the Dart counterpart of `packages/routing-engine`. It is
/// deliberately a smaller thing than the gateway's: a handset does not triage
/// or merge cases, it reports, relays and shows status. What it does share is
/// the parts that must behave identically at both ends of a link - priority
/// ordering, exponential backoff, deduplication, carry-forward relaying and
/// signature verification.
library;

import 'dart:async';
import 'dart:math';
import 'dart:typed_data';

import 'package:remp/remp.dart';

import 'identity_service.dart';
import 'message_store.dart';

/// Per-priority policy, mirroring `routing_engine/policy.py`.
///
/// A P1 keeps retrying for a full day because a citizen trapped in a building
/// may be out of range of everything for hours, and the message must still be
/// in the queue when a volunteer walks past with a handset. A P4 gives up after
/// an hour so informational traffic never competes with rescue traffic.
class PriorityPolicy {
  const PriorityPolicy({
    required this.maxParallelTransports,
    required this.retryLimit,
    required this.initialBackoff,
    required this.maxBackoff,
    required this.ttl,
    this.requireSignature = true,
  });

  final int maxParallelTransports;
  final int retryLimit;
  final Duration initialBackoff;
  final Duration maxBackoff;
  final Duration ttl;
  final bool requireSignature;

  static const Map<Priority, PriorityPolicy> defaults =
      <Priority, PriorityPolicy>{
        Priority.p1: PriorityPolicy(
          maxParallelTransports: 3,
          retryLimit: 48,
          initialBackoff: Duration(seconds: 5),
          maxBackoff: Duration(minutes: 15),
          ttl: Duration(hours: 24),
        ),
        Priority.p2: PriorityPolicy(
          maxParallelTransports: 2,
          retryLimit: 24,
          initialBackoff: Duration(seconds: 10),
          maxBackoff: Duration(minutes: 15),
          ttl: Duration(hours: 12),
        ),
        Priority.p3: PriorityPolicy(
          maxParallelTransports: 1,
          retryLimit: 12,
          initialBackoff: Duration(seconds: 30),
          maxBackoff: Duration(minutes: 30),
          ttl: Duration(hours: 6),
        ),
        Priority.p4: PriorityPolicy(
          maxParallelTransports: 1,
          retryLimit: 4,
          initialBackoff: Duration(minutes: 1),
          maxBackoff: Duration(minutes: 30),
          ttl: Duration(hours: 1),
          requireSignature: false,
        ),
      };

  static PriorityPolicy of(Priority priority) => defaults[priority]!;
}

/// How many times a node re-offers a frame it is only carrying for someone
/// else. Small on purpose: every carried copy is airtime taken from a
/// first-time transmission.
const int carryForwardAttempts = 3;
const Duration carryForwardInterval = Duration(seconds: 45);

class MessagingService {
  MessagingService({
    required IdentityService identity,
    required MessageStore store,
    required List<TransportProvider> transports,
    Random? random,
  }) : _identity = identity,
       _store = store,
       _transports = transports,
       _random = random ?? Random();

  final IdentityService _identity;
  final MessageStore _store;
  final List<TransportProvider> _transports;
  final Random _random;

  final StreamController<StoredMessage> _incoming =
      StreamController<StoredMessage>.broadcast();
  final StreamController<void> _changed = StreamController<void>.broadcast();
  final List<StreamSubscription<InboundFrame>> _subscriptions =
      <StreamSubscription<InboundFrame>>[];
  Timer? _pump;

  /// Messages that arrived and are for us.
  Stream<StoredMessage> get incoming => _incoming.stream;

  /// Fires whenever anything the UI shows has changed.
  Stream<void> get changed => _changed.stream;

  List<TransportProvider> get transports => List.unmodifiable(_transports);

  /// Transports that could carry a frame right now.
  List<TransportProvider> get usableTransports =>
      _transports.where((t) => t.status.canSend).toList(growable: false);

  bool get isOnline => usableTransports.isNotEmpty;

  int get peerCount =>
      _transports.fold(0, (sum, t) => sum + t.metrics.peerCount);

  /// The furthest any usable transport reaches; how the UI knows whether a
  /// noodsteunpunt is within reach at all.
  Reachability get bestReachability => usableTransports.isEmpty
      ? Reachability.none
      : usableTransports
            .map((t) => t.reachability)
            .reduce((a, b) => a.value >= b.value ? a : b);

  Future<void> start() async {
    for (final transport in _transports) {
      await transport.connect();
      _subscriptions.add(transport.inbound.listen(_onInbound));
    }
    _pump = Timer.periodic(const Duration(seconds: 5), (_) => runOnce());
    await announceIdentity();
  }

  Future<void> stop() async {
    _pump?.cancel();
    for (final subscription in _subscriptions) {
      await subscription.cancel();
    }
    _subscriptions.clear();
    for (final transport in _transports) {
      await transport.dispose();
    }
    await _incoming.close();
    await _changed.close();
  }

  // ---- composing --------------------------------------------------------

  /// Build, sign and queue an emergency report.
  ///
  /// Returns immediately after queueing. The message is on disk before this
  /// resolves, so closing the app - or the battery dying - does not lose it.
  Future<StoredMessage> sendEmergency({
    required Category category,
    required Priority priority,
    required String description,
    int peopleAffected = 0,
    Location? location,
  }) => _compose(
    messageType: MessageType.emergency,
    priority: priority,
    category: category,
    payload: EmergencyPayload(
      description: description,
      peopleAffected: peopleAffected,
    ).encode(),
    location: location,
    requestAck: true,
  );

  Future<StoredMessage> sendText(String text, {List<int>? destination}) =>
      _compose(
        messageType: MessageType.text,
        priority: Priority.p3,
        category: Category.other,
        payload: Uint8List.fromList(text.codeUnits),
        destination: destination,
        requestAck: false,
      );

  Future<void> announceIdentity() async {
    await _compose(
      messageType: MessageType.identity,
      priority: Priority.p4,
      category: Category.communication,
      payload: IdentityPayload(
        publicKey: _identity.identity.publicKey,
        role: 0,
        displayName: _identity.displayName,
      ).encode(),
      requestAck: false,
    );
  }

  Future<StoredMessage> _compose({
    required MessageType messageType,
    required Priority priority,
    required Category category,
    required Uint8List payload,
    Location? location,
    List<int>? destination,
    bool requestAck = false,
  }) async {
    final sequence = await _identity.nextSequence();
    // Clamped so a handset with a dead real-time clock can still transmit.
    final now = clampTimestamp(DateTime.now().millisecondsSinceEpoch ~/ 1000);
    final frame = _identity.identity.signFrame(
      Frame(
        messageType: messageType,
        messageId: deriveMessageId(_identity.nodeId, sequence, now),
        sourceId: _identity.nodeId,
        destinationId: destination,
        timestamp: now,
        priority: priority,
        category: category,
        sequence: sequence,
        location: location,
        payload: payload,
        flags: Flags.relayOk | (requestAck ? Flags.requestAck : Flags.none),
      ),
    );

    final policy = PriorityPolicy.of(priority);
    final nowMs = DateTime.now().millisecondsSinceEpoch;
    final message = StoredMessage(
      frame: frame,
      status: MessageStatus.queued,
      direction: 'OUT',
      receivedAt: nowMs,
      nextAttemptAt: nowMs,
      expiresAt: nowMs + policy.ttl.inMilliseconds,
      verified: true,
    );
    await _store.put(message);
    await _store.markSeen(message.messageId, nowMs);
    _changed.add(null);
    unawaited(runOnce());
    return message;
  }

  // ---- sending ----------------------------------------------------------

  /// Attempt every due message, most urgent first.
  Future<int> runOnce({int maxMessages = 25}) async {
    final nowMs = DateTime.now().millisecondsSinceEpoch;
    var sent = 0;
    final due = await _store.due(nowMs);
    for (final message in due.take(maxMessages)) {
      if (message.expiresAt != null && message.expiresAt! <= nowMs) {
        await _store.updateStatus(
          message.messageId,
          MessageStatus.expired,
          lastError: 'time to live exhausted before delivery',
        );
        continue;
      }
      if (await _attempt(message)) sent++;
    }
    if (due.isNotEmpty) _changed.add(null);
    return sent;
  }

  Future<bool> _attempt(StoredMessage message) async {
    final policy = PriorityPolicy.of(message.frame.priority);
    final encoded = message.frame.encode();
    final chosen = _chooseTransports(encoded.length, policy);

    message.attempts++;
    var delivered = false;
    for (final transport in chosen) {
      try {
        if (await transport.send(encoded)) delivered = true;
      } on NotConnectedException {
        // Ordinary: the link went away between choosing it and using it.
      } on FrameTooLargeForTransport {
        // Also ordinary; another transport in the plan may still take it.
      }
    }

    final nowMs = DateTime.now().millisecondsSinceEpoch;
    if (message.carry) {
      // A carried frame never waits for an acknowledgement: the ACK belongs to
      // the originator.
      final done = message.attempts >= carryForwardAttempts;
      await _store.updateStatus(
        message.messageId,
        done ? MessageStatus.forwarded : MessageStatus.queued,
        attempts: message.attempts,
        nextAttemptAt: nowMs + carryForwardInterval.inMilliseconds,
      );
      return delivered;
    }

    if (delivered && !message.frame.wantsAck) {
      await _store.updateStatus(
        message.messageId,
        MessageStatus.delivered,
        attempts: message.attempts,
      );
      return true;
    }

    final failedOff = message.attempts >= policy.retryLimit;
    await _store.updateStatus(
      message.messageId,
      delivered
          ? MessageStatus.sent
          : (failedOff ? MessageStatus.failed : MessageStatus.queued),
      attempts: message.attempts,
      nextAttemptAt: nowMs + _backoff(policy, message.attempts).inMilliseconds,
      lastError: delivered
          ? ''
          : (chosen.isEmpty
                ? 'no transport available'
                : 'all transports refused'),
    );
    return delivered;
  }

  /// Pick transports for a frame: furthest reach first, capped by policy.
  ///
  /// Deliberately simpler than the gateway's scorer, and for the same reason a
  /// handset's UI is simpler than a dashboard: there are at most a handful of
  /// bearers on a phone, and a decision a user cannot inspect should not be
  /// more elaborate than it has to be.
  List<TransportProvider> _chooseTransports(
    int frameSize,
    PriorityPolicy policy,
  ) {
    final eligible =
        _transports.where((t) {
          if (!t.status.canSend) return false;
          if (t.reachability == Reachability.none) return false;
          if (frameSize > t.capabilities.maxFrameBytes &&
              !t.capabilities.supportsFragmentation) {
            return false;
          }
          return true;
        }).toList()..sort((a, b) {
          final byReach = b.reachability.value.compareTo(a.reachability.value);
          if (byReach != 0) return byReach;
          final byReliability = b.metrics.recentSuccessRatio.compareTo(
            a.metrics.recentSuccessRatio,
          );
          if (byReliability != 0) return byReliability;
          return a.estimatedLatencyMs.compareTo(b.estimatedLatencyMs);
        });
    return eligible.take(policy.maxParallelTransports).toList(growable: false);
  }

  /// Exponential backoff with de-synchronising jitter.
  ///
  /// Jitter only ever shortens the wait, so it can never push an emergency
  /// retry later than the policy allows, while still spreading a hundred
  /// handsets that all woke up when a gateway came back.
  Duration _backoff(PriorityPolicy policy, int attempts) {
    final raw =
        policy.initialBackoff.inMilliseconds * (1 << max(0, attempts - 1));
    final capped = min(raw, policy.maxBackoff.inMilliseconds);
    return Duration(
      milliseconds: (capped * (1.0 - _random.nextDouble() * 0.3)).round(),
    );
  }

  // ---- receiving --------------------------------------------------------

  Future<void> _onInbound(InboundFrame inbound) async {
    final Frame frame;
    try {
      frame = Frame.decode(inbound.payload);
    } on DecodeException {
      return; // junk on a shared radio channel; drop without allocating
    }

    final nowMs = DateTime.now().millisecondsSinceEpoch;
    if (!await _store.markSeen(frame.messageIdHex, nowMs)) {
      return; // the mesh floods; this is the hottest path in the app
    }

    // Discard our own transmissions coming back at us. Several bearers echo -
    // a BLE mesh reflects through a neighbour, a MeshCore channel can hear
    // itself - and without this the handset would show the user their own
    // report as an incoming message.
    if (shortId(frame.sourceId) == shortId(_identity.nodeId)) return;

    // An IDENTITY frame is self-certifying: it carries the key that signs it.
    // The node-id check is what stops that from being a hole.
    if (frame.messageType == MessageType.identity && frame.isSigned) {
      await _learnIdentity(frame, nowMs);
    }

    final sender = await _store.lookupKey(frame.sourceId);
    var verified = false;
    if (frame.isSigned && sender != null) {
      verified = sender.verifyFrame(frame);
      if (!verified) return; // a known sender whose signature fails is hostile
    } else if (!frame.isSigned &&
        PriorityPolicy.of(frame.priority).requireSignature) {
      return;
    }

    final forUs =
        frame.isBroadcast ||
        shortId(frame.destinationId) == shortId(_identity.nodeId);

    if (forUs) {
      final message = StoredMessage(
        frame: frame,
        status: MessageStatus.delivered,
        direction: 'IN',
        receivedAt: nowMs,
        verified: verified,
        transport: inbound.transport.wire,
      );
      await _store.put(message);
      if (frame.messageType == MessageType.ack) await _applyAck(frame);
      if (!_incoming.isClosed) _incoming.add(message);
      _changed.add(null);
    }

    // Carry what we relay, so this handset can bridge a partition when it later
    // moves within range of a peer it could not reach before.
    if (frame.isRelayAllowed && !(forUs && !frame.isBroadcast)) {
      final hopped = frame.withHop();
      await _store.put(
        StoredMessage(
          frame: hopped,
          status: MessageStatus.queued,
          direction: 'RELAY',
          receivedAt: nowMs,
          nextAttemptAt: nowMs,
          expiresAt: nowMs + const Duration(minutes: 30).inMilliseconds,
          carry: true,
          transport: inbound.transport.wire,
        ),
      );
    }
  }

  Future<void> _learnIdentity(Frame frame, int nowMs) async {
    final IdentityPayload payload;
    try {
      payload = IdentityPayload.decode(frame.payload);
    } on DecodeException {
      return;
    }
    if (!nodeIdMatches(frame.sourceId, payload.publicKey)) return;
    if (!PublicIdentity(payload.publicKey).verifyFrame(frame)) return;

    // Trust on first use, and only on first use: a second key claiming a node
    // id we already hold is rejected, because a node id is 48 bits and a
    // collision is cheap to grind. Privileged identities are enrolled out of
    // band instead.
    if (await _store.lookupKey(frame.sourceId) != null) return;
    await _store.rememberContact(
      nodeId: frame.sourceId,
      publicKey: payload.publicKey,
      displayName: payload.displayName,
      role: payload.role,
      now: nowMs,
    );
  }

  Future<void> _applyAck(Frame frame) async {
    final AckPayload payload;
    try {
      payload = AckPayload.decode(frame.payload);
    } on DecodeException {
      return;
    }
    final referenced = shortId(payload.referenceId);
    final original = await _store.get(referenced);
    if (original == null) return;
    await _store.updateStatus(
      referenced,
      MessageStatus.acknowledged,
      acknowledgedAt: DateTime.now().millisecondsSinceEpoch,
      lastError: payload.note,
    );
  }

  // ---- reading ----------------------------------------------------------

  Future<List<StoredMessage>> recent({int limit = 100}) =>
      _store.recent(limit: limit);

  Future<StoredMessage?> byId(String messageId) => _store.get(messageId);

  /// Delete terminal messages older than [retention].
  Future<int> applyRetention(Duration retention) async {
    final cutoff = DateTime.now().subtract(retention).millisecondsSinceEpoch;
    final removed = await _store.applyRetention(cutoff);
    await _store.pruneSeen(cutoff);
    if (removed > 0) _changed.add(null);
    return removed;
  }
}
