//
//  RempPeripheral.swift — BLE peripheral role for the phone-to-phone link.
//
//  Why this is native rather than Dart: flutter_blue_plus is a central-role
//  library. It scans and connects, but it cannot *advertise*, and two handsets
//  that can only scan will never find each other. Peripheral mode has to come
//  from CoreBluetooth directly.
//
//  What Apple actually allows, and what that costs. These are platform
//  constraints, not choices, and they shape the local Bluetooth transport:
//
//  * A backgrounded app may advertise, but its service UUIDs move out of the
//    advertisement packet into the "overflow area", which only another iOS
//    device explicitly scanning for that UUID can see. An Android central will
//    not find a backgrounded iOS peripheral. Two backgrounded iOS devices still
//    find each other.
//  * Background advertising is slower and lower duty cycle. Discovery latency of
//    tens of seconds is normal, so the transport must never treat a slow
//    discovery as a failure.
//  * `bluetooth-peripheral` and `bluetooth-central` background modes are both
//    required in Info.plist, with a truthful NSBluetoothAlwaysUsageDescription.
//  * State restoration is what lets iOS relaunch the app into the background
//    when a peer connects after the app was terminated. Without it, a phone in
//    someone's pocket stops relaying the moment iOS reclaims the app.
//
//  See docs/research/PHASE0-DECISIONS.md, item D-008.

import CoreBluetooth
import Flutter
import Foundation

/// REMP's own GATT service. Not MeshCore's Nordic UART service and not
/// AirLink's: this is a link between two copies of this application.
private let rempServiceUUID = CBUUID(string: "B7E0F2A4-3C51-4D7A-9A12-0F5D6C8E1A30")
private let rempFrameCharacteristicUUID = CBUUID(string: "B7E0F2A4-3C51-4D7A-9A12-0F5D6C8E1A31")
private let restoreIdentifier = "nl.remp.peripheral"
private let channelName = "nl.remp/peripheral"

public class RempPeripheral: NSObject, CBPeripheralManagerDelegate, FlutterPlugin {
    private var manager: CBPeripheralManager?
    private var frameCharacteristic: CBMutableCharacteristic?
    private var channel: FlutterMethodChannel?

    /// Frames queued while no central is subscribed. Bounded: the application's
    /// own outbox is the durable queue, this is only what is in flight.
    private var pending: [Data] = []
    private let pendingLimit = 64

    public static func register(with registrar: FlutterPluginRegistrar) {
        let instance = RempPeripheral()
        let channel = FlutterMethodChannel(name: channelName, binaryMessenger: registrar.messenger())
        instance.channel = channel
        registrar.addMethodCallDelegate(instance, channel: channel)
    }

    public func handle(_ call: FlutterMethodCall, result: @escaping FlutterResult) {
        switch call.method {
        case "start":
            start()
            result(nil)
        case "stop":
            stop()
            result(nil)
        case "send":
            guard let data = (call.arguments as? FlutterStandardTypedData)?.data else {
                result(FlutterError(code: "bad-argument", message: "send expects a byte array", details: nil))
                return
            }
            result(send(data))
        case "isAdvertising":
            result(manager?.isAdvertising ?? false)
        default:
            result(FlutterMethodNotImplemented)
        }
    }

    private func start() {
        guard manager == nil else { return }
        manager = CBPeripheralManager(
            delegate: self,
            queue: nil,
            options: [CBPeripheralManagerOptionRestoreIdentifierKey: restoreIdentifier]
        )
    }

    private func stop() {
        manager?.stopAdvertising()
        manager?.removeAllServices()
        manager = nil
        frameCharacteristic = nil
        pending.removeAll()
    }

    /// Push one REMP frame or fragment to every subscribed central.
    ///
    /// Returns false when the stack applied back pressure; the caller retries on
    /// its own schedule rather than this class buffering without limit.
    private func send(_ data: Data) -> Bool {
        guard let manager = manager, let characteristic = frameCharacteristic else {
            enqueue(data)
            return false
        }
        let sent = manager.updateValue(data, for: characteristic, onSubscribedCentrals: nil)
        if !sent { enqueue(data) }
        return sent
    }

    private func enqueue(_ data: Data) {
        pending.append(data)
        if pending.count > pendingLimit { pending.removeFirst() }
    }

    private func flushPending() {
        guard let manager = manager, let characteristic = frameCharacteristic else { return }
        while let next = pending.first {
            guard manager.updateValue(next, for: characteristic, onSubscribedCentrals: nil) else { return }
            pending.removeFirst()
        }
    }

    // MARK: - CBPeripheralManagerDelegate

    public func peripheralManagerDidUpdateState(_ peripheral: CBPeripheralManager) {
        channel?.invokeMethod("state", arguments: peripheral.state.rawValue)
        guard peripheral.state == .poweredOn else { return }

        let characteristic = CBMutableCharacteristic(
            type: rempFrameCharacteristicUUID,
            properties: [.notify, .writeWithoutResponse, .write],
            value: nil,
            permissions: [.writeable]
        )
        let service = CBMutableService(type: rempServiceUUID, primary: true)
        service.characteristics = [characteristic]
        peripheral.add(service)
        frameCharacteristic = characteristic

        // No local name in the advertisement: it would be a persistent
        // identifier broadcast to everyone in range, which is exactly the
        // tracking surface the privacy requirement says not to create.
        peripheral.startAdvertising([CBAdvertisementDataServiceUUIDsKey: [rempServiceUUID]])
    }

    public func peripheralManager(_ peripheral: CBPeripheralManager, willRestoreState dict: [String: Any]) {
        // iOS relaunched us in the background because a peer appeared.
        if let services = dict[CBPeripheralManagerRestoredStateServicesKey] as? [CBMutableService] {
            frameCharacteristic = services
                .compactMap { $0.characteristics as? [CBMutableCharacteristic] }
                .flatMap { $0 }
                .first { $0.uuid == rempFrameCharacteristicUUID }
        }
        channel?.invokeMethod("restored", arguments: nil)
    }

    public func peripheralManager(_ peripheral: CBPeripheralManager, central: CBCentral,
                                  didSubscribeTo characteristic: CBCharacteristic) {
        channel?.invokeMethod("peerConnected", arguments: central.identifier.uuidString)
        flushPending()
    }

    public func peripheralManager(_ peripheral: CBPeripheralManager, central: CBCentral,
                                  didUnsubscribeFrom characteristic: CBCharacteristic) {
        channel?.invokeMethod("peerDisconnected", arguments: central.identifier.uuidString)
    }

    public func peripheralManagerIsReady(toUpdateSubscribers peripheral: CBPeripheralManager) {
        flushPending()
    }

    public func peripheralManager(_ peripheral: CBPeripheralManager, didReceiveWrite requests: [CBATTRequest]) {
        for request in requests {
            if let value = request.value {
                channel?.invokeMethod("frame", arguments: FlutterStandardTypedData(bytes: value))
            }
            peripheral.respond(to: request, withResult: .success)
        }
    }
}
