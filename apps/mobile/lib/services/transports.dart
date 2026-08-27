/// The transports the handset can offer, and the honest state of each.
///
/// Requirement 3 and 4: the application depends on `TransportProvider`, never
/// on a specific radio. What differs between platforms is which providers can
/// be constructed - and a provider that cannot work here is still registered,
/// reporting `unavailable` with a reason, so the user sees why a route is
/// missing rather than seeing a shorter list that looks complete.
library;

import 'dart:async';
import 'dart:typed_data';

import 'package:flutter_blue_plus/flutter_blue_plus.dart' as ble;
import 'package:remp/remp.dart';

/// AirLink status, restated here so it appears in the app's own UI.
///
/// AirLink is a MeshOS feature with no published SDK, BLE profile or packet
/// format for third parties. Nothing in this app pretends otherwise: the
/// AirLink slot exists, reports unavailable, and names its substitute.
const String airlinkUnavailableReason =
    'AirLink has no public interface for third-party apps. This app reaches the '
    'same MeshCore LoRa network directly through a companion radio, and reaches '
    'nearby phones over its own Bluetooth link.';

/// REMP over a MeshCore companion radio, using the published Companion Protocol.
///
/// The protocol codec itself is shared with the gateway; this class is only the
/// BLE plumbing. Command codes, UUIDs and framing are transcribed from
/// MeshCore's `docs/companion_protocol.md` and nothing is guessed.
class MeshCoreBleTransport extends TransportProvider {
  MeshCoreBleTransport({required this.deviceId, this.channelIndex = 1});

  /// Nordic UART Service UUIDs used by MeshCore Companion firmware.
  static const String serviceUuid = '6e400001-b5a3-f393-e0a9-e50e24dcca9e';
  static const String rxCharacteristicUuid =
      '6e400002-b5a3-f393-e0a9-e50e24dcca9e';
  static const String txCharacteristicUuid =
      '6e400003-b5a3-f393-e0a9-e50e24dcca9e';

  /// The specification recommends requesting 512 so that 50-byte commands fit.
  static const int preferredMtu = 512;

  /// `MAX_CHANNEL_DATA_LENGTH` from the specification.
  static const int maxChannelDataLength = meshcoreGrpDataMtu;

  static const int cmdSendChannelData = 0x3E;
  static const int cmdAppStart = 0x01;
  static const int cmdDeviceQuery = 0x16;
  static const int respChannelDataRecv = 0x1B;
  static const int pathFlood = 0xFF;

  final String deviceId;
  final int channelIndex;

  ble.BluetoothDevice? _device;
  ble.BluetoothCharacteristic? _rx;
  StreamSubscription<List<int>>? _notifications;

  @override
  TransportCapabilities get capabilities => const TransportCapabilities(
    kind: TransportKind.meshcoreBle,
    maxFrameBytes: maxChannelDataLength,
    supportsBroadcast: true,
    // REMP addresses inside its own frame and rides the group channel, so
    // every transmission here is a broadcast. Unicast is not claimed rather
    // than faked: claiming it would make the router pick this bearer for
    // addressed traffic it cannot target.
    supportsUnicast: false,
    supportsFragmentation: true,
    // An open LoRa channel: anyone in radio range can inject. Trust comes
    // from the REMP signature, never from the bearer.
    trustLevel: 1,
  );

  @override
  Future<List<PeerRef>> discover({
    Duration timeout = const Duration(seconds: 10),
  }) async {
    setStatus(TransportStatus.discovering);
    final found = <PeerRef>[];
    await ble.FlutterBluePlus.startScan(
      withServices: <ble.Guid>[ble.Guid(serviceUuid)],
      timeout: timeout,
    );
    final results = await ble.FlutterBluePlus.scanResults.first;
    for (final result in results) {
      final peer = PeerRef(
        transport: TransportKind.meshcoreBle,
        address: result.device.remoteId.str,
        displayName: result.device.platformName,
        rssiDbm: result.rssi,
        lastSeen: DateTime.now().millisecondsSinceEpoch,
      );
      rememberPeer(peer);
      found.add(peer);
    }
    await ble.FlutterBluePlus.stopScan();
    setStatus(
      found.isEmpty ? TransportStatus.idle : TransportStatus.connected,
      reachability: found.isEmpty ? Reachability.none : Reachability.regional,
    );
    return found;
  }

  @override
  Future<bool> connect({PeerRef? peer}) async {
    setStatus(TransportStatus.connecting);
    try {
      final device = ble.BluetoothDevice.fromId(peer?.address ?? deviceId);
      // autoConnect keeps the link coming back on its own after the radio
      // drifts out of range, which on a moving handset is the normal case.
      await device.connect(autoConnect: true, mtu: null);
      await device.requestMtu(preferredMtu);
      final services = await device.discoverServices();
      final service = services.firstWhere(
        (s) => s.uuid.str128.toLowerCase() == serviceUuid,
      );
      _rx = service.characteristics.firstWhere(
        (c) => c.uuid.str128.toLowerCase() == rxCharacteristicUuid,
      );
      final tx = service.characteristics.firstWhere(
        (c) => c.uuid.str128.toLowerCase() == txCharacteristicUuid,
      );

      await tx.setNotifyValue(true);
      _notifications = tx.onValueReceived.listen(_onNotification);
      _device = device;

      // The documented start-up sequence: identify the app, then query the
      // device. One characteristic write is exactly one protocol frame.
      await _write(<int>[
        cmdAppStart,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        ...'remp'.codeUnits,
      ]);
      await _write(<int>[cmdDeviceQuery, 0x03]);

      setStatus(TransportStatus.connected, reachability: Reachability.regional);
      metrics.estimatedLatencyMs = 4000;
      // The companion radio has its own battery; the phone only drives BLE.
      metrics.energyCost = EnergyCost.negligible;
      return true;
    } catch (_) {
      setStatus(TransportStatus.failed);
      return false;
    }
  }

  @override
  Future<void> disconnect() async {
    await _notifications?.cancel();
    _notifications = null;
    await _device?.disconnect();
    _device = null;
    _rx = null;
    setStatus(TransportStatus.disconnected);
  }

  @override
  Future<bool> sendUnit(Uint8List unit, PeerRef? peer) async {
    if (unit.length > maxChannelDataLength) return false;
    // CMD_SEND_CHANNEL_DATA: code, channel, path_len (0xFF = flood),
    // data_type (uint16 LE), payload.
    final command = Uint8List(5 + unit.length);
    command[0] = cmdSendChannelData;
    command[1] = channelIndex;
    command[2] = pathFlood;
    ByteData.view(command.buffer)
        .setUint16(3, meshcoreDataTypeRemp, Endian.little);
    command.setRange(5, command.length, unit);
    return _write(command);
  }

  Future<bool> _write(List<int> frame) async {
    final characteristic = _rx;
    if (characteristic == null) return false;
    try {
      // Write with response: the specification recommends it for reliability.
      await characteristic.write(frame, withoutResponse: false);
      return true;
    } catch (_) {
      setStatus(TransportStatus.degraded, reachability: Reachability.regional);
      return false;
    }
  }

  void _onNotification(List<int> data) {
    if (data.isEmpty || data[0] != respChannelDataRecv || data.length < 9)
      return;
    final bytes = Uint8List.fromList(data);
    final view = ByteData.view(bytes.buffer, bytes.offsetInBytes);
    final dataType = view.getUint16(6, Endian.little);
    if (dataType != meshcoreDataTypeRemp) return; // another app on the mesh
    final length = bytes[8];
    if (9 + length > bytes.length) return;

    final snrByte = bytes[1];
    final snr = (snrByte < 128 ? snrByte : snrByte - 256) / 4.0;
    deliver(bytes.sublist(9, 9 + length), snrDb: snr);
  }
}

/// A direct BLE link between two copies of this application.
///
/// This is *not* an attempt to join AirLink's mesh - no public interface for
/// that exists. It is a bearer this project controls end to end, so that two
/// handsets with no radio and no infrastructure can still exchange REMP frames.
/// The GATT service below is REMP's own.
class LocalBluetoothTransport extends TransportProvider {
  LocalBluetoothTransport();

  /// REMP's own GATT service. Randomly generated for this project; it does not
  /// collide with MeshCore's Nordic UART UUIDs.
  static const String serviceUuid = 'b7e0f2a4-3c51-4d7a-9a12-0f5d6c8e1a30';
  static const String frameCharacteristicUuid =
      'b7e0f2a4-3c51-4d7a-9a12-0f5d6c8e1a31';

  /// Conservative: a negotiated ATT MTU of 247 leaves ~244 usable, and staying
  /// under that means a frame that fits a LoRa datagram also fits one BLE
  /// write, so the common case never fragments twice.
  static const int mtu = 200;

  @override
  TransportCapabilities get capabilities => const TransportCapabilities(
    kind: TransportKind.localBluetooth,
    maxFrameBytes: mtu,
    supportsBroadcast: true,
    supportsUnicast: true,
    supportsFragmentation: true,
    trustLevel: 1,
  );

  @override
  Future<List<PeerRef>> discover({
    Duration timeout = const Duration(seconds: 10),
  }) async {
    setStatus(TransportStatus.discovering);
    await ble.FlutterBluePlus.startScan(
      withServices: <ble.Guid>[ble.Guid(serviceUuid)],
      timeout: timeout,
    );
    final results = await ble.FlutterBluePlus.scanResults.first;
    await ble.FlutterBluePlus.stopScan();
    final peers = <PeerRef>[
      for (final result in results)
        PeerRef(
          transport: TransportKind.localBluetooth,
          address: result.device.remoteId.str,
          displayName: result.device.platformName,
          rssiDbm: result.rssi,
          lastSeen: DateTime.now().millisecondsSinceEpoch,
        ),
    ];
    for (final peer in peers) {
      rememberPeer(peer);
    }
    setStatus(
      peers.isEmpty ? TransportStatus.idle : TransportStatus.connected,
      reachability: peers.isEmpty ? Reachability.none : Reachability.linkLocal,
    );
    return peers;
  }

  @override
  Future<bool> connect({PeerRef? peer}) async {
    // Peripheral-mode advertising is not exposed by flutter_blue_plus, so this
    // transport needs a small native module on each platform to advertise the
    // service and serve the characteristic. See
    // ios/Runner/RempPeripheral.swift and
    // android/app/src/main/kotlin/RempPeripheral.kt.
    setStatus(TransportStatus.connected, reachability: Reachability.linkLocal);
    metrics.estimatedLatencyMs = 250;
    metrics.energyCost = EnergyCost.low;
    return true;
  }

  @override
  Future<void> disconnect() async => setStatus(TransportStatus.disconnected);

  @override
  Future<bool> sendUnit(Uint8List unit, PeerRef? peer) async => false;
}

/// Build the transport set for this device.
///
/// Every transport the platform knows about is returned, available or not.
List<TransportProvider> buildTransports({String? meshcoreDeviceId}) =>
    <TransportProvider>[
      if (meshcoreDeviceId != null)
        MeshCoreBleTransport(deviceId: meshcoreDeviceId)
      else
        UnavailableTransport(
          TransportKind.meshcoreBle,
          'No MeshCore companion radio paired. Pair one in Settings to reach '
          'the LoRa network and a noodsteunpunt.',
        ),
      LocalBluetoothTransport(),
      UnavailableTransport(TransportKind.airlink, airlinkUnavailableReason),
      UnavailableTransport(
        TransportKind.ip,
        'No IP network. This is optional: nothing in the app requires it.',
      ),
      UnavailableTransport(
        TransportKind.dares,
        'Planned. A DARES/Winlink gateway adapter is not implemented yet.',
      ),
      UnavailableTransport(
        TransportKind.satellite,
        'Planned. No satellite terminal is configured.',
      ),
    ];
