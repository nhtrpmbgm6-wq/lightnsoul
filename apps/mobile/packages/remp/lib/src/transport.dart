/// The transport abstraction the mobile application is built on.
///
/// Nothing above this layer knows whether a frame travelled over AirLink,
/// Bluetooth, a MeshCore companion radio or IP. This mirrors
/// `packages/transport-core` on the Python side; the two must stay aligned
/// because the same routing decisions are made on both.
library;

import 'dart:async';
import 'dart:typed_data';

import 'fragmentation.dart';

enum TransportKind {
  airlink('airlink'),
  meshcoreBle('meshcore-ble'),
  localBluetooth('local-bluetooth'),
  ip('ip'),
  mock('mock'),
  loraDirect('lora-direct'),
  wifiDirect('wifi-direct'),
  dares('dares'),
  radioMail('radio-mail'),
  satellite('satellite');

  const TransportKind(this.wire);
  final String wire;
}

enum TransportStatus {
  /// The platform cannot offer this transport at all: no radio, no permission,
  /// or - in AirLink's case - no publicly implementable interface.
  unavailable,
  idle,
  discovering,
  connecting,
  connected,

  /// Up but unreliable. Distinct from disconnected on purpose: a BLE link that
  /// has lost three of its last five writes is still usable for a P1 and
  /// useless for bulk sync, and the router must be able to tell them apart.
  degraded,
  disconnected,
  failed;

  bool get canSend =>
      this == TransportStatus.connected || this == TransportStatus.degraded;
}

/// How far a transport can carry a frame. Higher reaches further.
enum Reachability {
  none(0),
  linkLocal(1),
  neighbourhood(2),
  regional(3),
  global(4);

  const Reachability(this.value);
  final int value;
}

/// Coarse energy classes in ascending cost per delivered frame.
///
/// Deliberately coarse: a phone cannot measure per-radio draw accurately, and a
/// router deciding on invented precision would be deciding on noise. The
/// ordering is what is stable, and the ordering is what is used.
enum EnergyCost {
  negligible(0),
  low(1),
  high(2),
  veryHigh(3);

  const EnergyCost(this.value);
  final int value;
}

class TransportCapabilities {
  const TransportCapabilities({
    required this.kind,
    required this.maxFrameBytes,
    required this.supportsBroadcast,
    required this.supportsUnicast,
    required this.supportsFragmentation,
    required this.trustLevel,
    this.monetaryCostPerFrame = 0.0,
  });

  final TransportKind kind;
  final int maxFrameBytes;
  final bool supportsBroadcast;
  final bool supportsUnicast;
  final bool supportsFragmentation;

  /// 0-3: how much the platform trusts frames arriving on this bearer to come
  /// from where they claim. Never enough to skip signature verification.
  final int trustLevel;
  final double monetaryCostPerFrame;
}

class PeerRef {
  const PeerRef({
    required this.transport,
    required this.address,
    this.displayName = '',
    this.nodeId,
    this.rssiDbm,
    this.snrDb,
    this.lastSeen = 0,
  });

  final TransportKind transport;
  final String address;
  final String displayName;
  final List<int>? nodeId;
  final int? rssiDbm;
  final double? snrDb;
  final int lastSeen;

  String get key => '${transport.wire}:$address';
}

class InboundFrame {
  const InboundFrame({
    required this.payload,
    required this.transport,
    this.peer,
    this.receivedAt = 0,
    this.rssiDbm,
    this.snrDb,
  });

  /// Raw REMP frame bytes, already reassembled if the bearer fragmented them.
  final Uint8List payload;
  final TransportKind transport;
  final PeerRef? peer;
  final int receivedAt;
  final int? rssiDbm;
  final double? snrDb;
}

class TransportMetrics {
  TransportStatus status = TransportStatus.idle;
  Reachability reachability = Reachability.none;
  double estimatedLatencyMs = 0;
  EnergyCost energyCost = EnergyCost.low;
  int peerCount = 0;
  int framesSent = 0;
  int framesReceived = 0;
  int sendFailures = 0;

  /// Share of send attempts that succeeded; optimistic when nothing was tried.
  ///
  /// Refusing to try a link because it has no track record is how a network
  /// partitions itself.
  double get recentSuccessRatio {
    final attempts = framesSent + sendFailures;
    return attempts == 0 ? 1.0 : framesSent / attempts;
  }
}

class NotConnectedException implements Exception {
  const NotConnectedException(this.message);
  final String message;

  @override
  String toString() => 'NotConnectedException: $message';
}

class FrameTooLargeForTransport implements Exception {
  const FrameTooLargeForTransport(this.message);
  final String message;

  @override
  String toString() => 'FrameTooLargeForTransport: $message';
}

/// A bearer. Implementations must never throw out of [send] for an ordinary
/// link failure; they return false and record it in [metrics].
abstract class TransportProvider {
  TransportProvider();

  TransportCapabilities get capabilities;

  final TransportMetrics metrics = TransportMetrics();
  final Reassembler _reassembler = Reassembler();
  final StreamController<InboundFrame> _inbound =
      StreamController<InboundFrame>.broadcast();
  final Map<String, PeerRef> _peers = <String, PeerRef>{};

  Stream<InboundFrame> get inbound => _inbound.stream;

  Future<List<PeerRef>> discover(
      {Duration timeout = const Duration(seconds: 10)});

  Future<bool> connect({PeerRef? peer});

  Future<void> disconnect();

  /// Transmit one already-MTU-sized unit. Implemented by subclasses.
  Future<bool> sendUnit(Uint8List unit, PeerRef? peer);

  /// Send a complete REMP frame, fragmenting when the MTU requires it.
  ///
  /// All-or-nothing: if any fragment fails the whole send is a failure, so the
  /// router tries another transport rather than leaving a torso in the mesh.
  Future<bool> send(Uint8List frameBytes, {PeerRef? peer}) async {
    if (!status.canSend) {
      metrics.sendFailures++;
      throw NotConnectedException(
          '${capabilities.kind.wire} is ${status.name}');
    }
    for (final unit in _prepareUnits(frameBytes)) {
      if (!await sendUnit(unit, peer)) {
        metrics.sendFailures++;
        return false;
      }
    }
    metrics.framesSent++;
    return true;
  }

  List<Uint8List> _prepareUnits(Uint8List frameBytes) {
    final mtu = capabilities.maxFrameBytes;
    if (frameBytes.length <= mtu) return <Uint8List>[frameBytes];
    if (!capabilities.supportsFragmentation) {
      throw FrameTooLargeForTransport(
          '${capabilities.kind.wire} mtu is $mtu, frame is ${frameBytes.length} '
          'bytes and this transport cannot fragment');
    }
    // message_id lives at offset 2 of a REMP frame.
    return fragment(frameBytes, mtu, groupIdFor(frameBytes.sublist(2, 10)));
  }

  TransportStatus get status => metrics.status;
  Reachability get reachability => metrics.reachability;
  double get estimatedLatencyMs => metrics.estimatedLatencyMs;
  EnergyCost get estimatedEnergyCost => metrics.energyCost;
  List<PeerRef> get knownPeers => _peers.values.toList(growable: false);

  /// Called by an implementation when the medium yields a unit.
  void deliver(Uint8List unit, {PeerRef? peer, int? rssiDbm, double? snrDb}) {
    final assembled = _reassembler.feed(unit);
    if (assembled == null) return;
    metrics.framesReceived++;
    if (_inbound.isClosed) return;
    _inbound.add(InboundFrame(
      payload: assembled,
      transport: capabilities.kind,
      peer: peer,
      receivedAt: DateTime.now().millisecondsSinceEpoch,
      rssiDbm: rssiDbm,
      snrDb: snrDb,
    ));
  }

  void rememberPeer(PeerRef peer) {
    _peers[peer.key] = peer;
    metrics.peerCount = _peers.length;
  }

  void forgetPeer(PeerRef peer) {
    _peers.remove(peer.key);
    metrics.peerCount = _peers.length;
  }

  void setStatus(TransportStatus value, {Reachability? reachability}) {
    metrics.status = value;
    if (reachability != null) {
      metrics.reachability = reachability;
    } else if (!value.canSend) {
      metrics.reachability = Reachability.none;
    }
  }

  Future<void> dispose() async {
    await disconnect();
    await _inbound.close();
  }
}

/// A transport this platform knows about but cannot offer here.
///
/// Used instead of simply omitting it, so the app can show
/// "AirLink: unavailable - no public interface" rather than silently leaving it
/// off the list. Silent omission is how a user comes to believe a route exists.
class UnavailableTransport extends TransportProvider {
  UnavailableTransport(TransportKind kind, this.reason)
      : capabilities = TransportCapabilities(
          kind: kind,
          maxFrameBytes: 0,
          supportsBroadcast: false,
          supportsUnicast: false,
          supportsFragmentation: false,
          trustLevel: 0,
        ) {
    metrics.status = TransportStatus.unavailable;
  }

  final String reason;

  @override
  final TransportCapabilities capabilities;

  @override
  Future<List<PeerRef>> discover(
          {Duration timeout = const Duration(seconds: 10)}) async =>
      const <PeerRef>[];

  @override
  Future<bool> connect({PeerRef? peer}) async => false;

  @override
  Future<void> disconnect() async {}

  @override
  Future<bool> sendUnit(Uint8List unit, PeerRef? peer) async => false;
}
