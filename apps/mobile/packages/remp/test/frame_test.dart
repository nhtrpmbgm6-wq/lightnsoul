/// Codec, identity, fragmentation and transport tests for the Dart port.
library;

import 'dart:convert';
import 'dart:math';
import 'dart:typed_data';

import 'package:remp/remp.dart';
import 'package:test/test.dart';

final Uint8List nodeA =
    Uint8List.fromList(<int>[0xa1, 0xa2, 0xa3, 0xa4, 0xa5, 0xa6]);
final Uint8List nodeB =
    Uint8List.fromList(<int>[0xb1, 0xb2, 0xb3, 0xb4, 0xb5, 0xb6]);
final Uint8List mid = Uint8List.fromList(<int>[1, 2, 3, 4, 5, 6, 7, 8]);

Frame makeFrame({
  MessageType type = MessageType.emergency,
  Priority priority = Priority.p1,
  Category category = Category.medical,
  List<int>? payload,
  Location? location,
  List<int>? signature,
  int ttl = defaultTtl,
  int hopCount = 0,
  int flags = Flags.relayOk,
  List<int>? destination,
}) =>
    Frame(
      messageType: type,
      messageId: mid,
      sourceId: nodeA,
      destinationId: destination ?? nodeB,
      timestamp: rempEpoch + 1000000,
      priority: priority,
      category: category,
      ttl: ttl,
      hopCount: hopCount,
      payload: payload ?? utf8.encode('hello'),
      location: location,
      signature: signature,
      flags: flags,
    );

void main() {
  group('frame codec', () {
    test('round trips a minimal frame', () {
      final frame = makeFrame();
      expect(Frame.decode(frame.encode()), equals(frame));
    });

    test('round trips location and signature', () {
      final frame = makeFrame(
        location: Location(52.37021, 4.89516, 8),
        signature: List<int>.filled(64, 0x5a),
      );
      final decoded = Frame.decode(frame.encode());
      expect(decoded.location!.latitude, closeTo(52.37021, 1e-5));
      expect(Flags.has(decoded.flags, Flags.signed), isTrue);
      expect(Flags.has(decoded.flags, Flags.hasLocation), isTrue);
    });

    test('flags are derived, never taken on trust', () {
      final lying = makeFrame(flags: Flags.signed | Flags.hasLocation);
      expect(Flags.has(lying.flags, Flags.signed), isFalse);
      expect(Flags.has(lying.flags, Flags.hasLocation), isFalse);

      final honest =
          makeFrame(signature: List<int>.filled(64, 1), flags: Flags.none);
      expect(Flags.has(honest.flags, Flags.signed), isTrue);
    });

    test('a signed P1 with a position fits one LoRa datagram', () {
      // The sizing constraint the entire protocol design rests on.
      final frame = makeFrame(
        location: Location(52.37021, 4.89516, 8),
        signature: List<int>.filled(64, 0x5a),
        payload: utf8.encode('Beknelling onder puin, twee personen bij '),
      );
      expect(frame.encode().length, lessThanOrEqualTo(meshcoreGrpDataMtu));
    });

    test('broadcast detection', () {
      expect(makeFrame(destination: broadcastId).isBroadcast, isTrue);
      expect(makeFrame().isBroadcast, isFalse);
    });

    test('withHop increments and decrements', () {
      final hopped = makeFrame(ttl: 3).withHop();
      expect(hopped.hopCount, equals(1));
      expect(hopped.ttl, equals(2));
      expect(Flags.has(hopped.flags, Flags.relayed), isTrue);
    });

    test('withHop refuses a dead frame', () {
      expect(
          () => makeFrame(ttl: 0).withHop(), throwsA(isA<EncodeException>()));
    });

    test('the signing image is stable across relays', () {
      final frame = makeFrame(signature: List<int>.filled(64, 0x77), ttl: 9);
      final relayed = frame.withHop().withHop();
      expect(frame.signingImage(), equals(relayed.signingImage()));
    });

    test('the signing image changes when the payload changes', () {
      final frame = makeFrame(signature: List<int>.filled(64, 0x77));
      final tampered = frame.copyWith(payload: utf8.encode('hellp'));
      expect(frame.signingImage(), isNot(equals(tampered.signingImage())));
    });

    test('a corrupt CRC is rejected', () {
      final raw = makeFrame().encode();
      raw[raw.length - 1] ^= 0xFF;
      expect(() => Frame.decode(raw), throwsA(isA<ChecksumException>()));
    });

    test('every truncation is rejected', () {
      final encoded = makeFrame().encode();
      for (var cut = 1; cut < encoded.length; cut++) {
        expect(() => Frame.decode(encoded.sublist(0, cut)),
            throwsA(isA<DecodeException>()),
            reason: 'accepted a frame truncated to $cut bytes');
      }
    });

    test('an unknown version is rejected', () {
      final raw = makeFrame().encode();
      raw[0] = (9 << 4) | (raw[0] & 0x0F);
      final body = raw.sublist(0, raw.length - 2);
      ByteData.view(raw.buffer)
          .setUint16(body.length, crc16(body), Endian.little);
      expect(
          () => Frame.decode(raw), throwsA(isA<UnsupportedVersionException>()));
    });

    test('a lying payload length is rejected', () {
      final raw = makeFrame().encode();
      ByteData.view(raw.buffer).setUint16(fixedHeaderSize, 999, Endian.little);
      final body = raw.sublist(0, raw.length - 2);
      ByteData.view(raw.buffer)
          .setUint16(body.length, crc16(body), Endian.little);
      expect(() => Frame.decode(raw), throwsA(isA<DecodeException>()));
    });

    test('arbitrary bytes never crash the decoder', () {
      final random = Random(20260827);
      for (var trial = 0; trial < 500; trial++) {
        final blob = Uint8List.fromList(List<int>.generate(
            random.nextInt(200), (_) => random.nextInt(256)));
        try {
          Frame.decode(blob);
        } on DecodeException {
          // The only acceptable outcome for junk on a shared radio channel.
        }
      }
    });

    test('random frames round trip', () {
      final random = Random(7);
      for (var trial = 0; trial < 300; trial++) {
        final frame = Frame(
          messageType:
              MessageType.values[random.nextInt(MessageType.values.length)],
          messageId: List<int>.generate(8, (_) => random.nextInt(256)),
          sourceId: List<int>.generate(6, (_) => random.nextInt(256)),
          destinationId: List<int>.generate(6, (_) => random.nextInt(256)),
          timestamp: rempEpoch + random.nextInt(2000000000),
          priority: Priority.values[random.nextInt(4)],
          category: Category.values[random.nextInt(Category.values.length)],
          hopCount: random.nextInt(16),
          ttl: random.nextInt(16),
          sequence: random.nextInt(0x7FFFFFFF),
          payload: List<int>.generate(
              random.nextInt(300), (_) => random.nextInt(256)),
          signature: random.nextBool() ? List<int>.filled(64, 0xab) : null,
          location: random.nextBool()
              ? Location(random.nextDouble() * 180 - 90,
                      random.nextDouble() * 360 - 180)
                  .quantised()
              : null,
          flags: random.nextBool() ? Flags.requestAck : Flags.none,
        );
        expect(Frame.decode(frame.encode()), equals(frame),
            reason: 'failed on trial $trial');
      }
    });
  });

  group('accuracy encoding', () {
    test('is within ten percent across the useful range', () {
      for (final metres in <double>[0.5, 1, 5, 12, 100, 1000, 30000]) {
        final decoded = decodeAccuracy(encodeAccuracy(metres))!;
        expect((decoded - metres).abs() / metres, lessThan(0.10),
            reason: 'metres=$metres');
      }
    });

    test('unknown round trips', () {
      expect(decodeAccuracy(encodeAccuracy(null)), isNull);
    });
  });

  group('identity', () {
    test('sign and verify round trip', () {
      final identity = DeviceIdentity.generate();
      final frame = Frame(
        messageType: MessageType.emergency,
        messageId: mid,
        sourceId: identity.nodeId,
        timestamp: rempEpoch + 500,
        priority: Priority.p1,
        payload: utf8.encode('hulp'),
      );
      final signed = identity.signFrame(frame);
      verifyFrame(signed, identity.publicKey);
      verifyFrame(Frame.decode(signed.encode()), identity.publicKey);
    });

    test('a signature survives relaying', () {
      final identity = DeviceIdentity.generate();
      final signed = identity.signFrame(Frame(
        messageType: MessageType.emergency,
        messageId: mid,
        sourceId: identity.nodeId,
        timestamp: rempEpoch + 500,
        payload: utf8.encode('hulp'),
      ));
      verifyFrame(signed.withHop().withHop().withHop(), identity.publicKey);
    });

    test('a tampered payload fails verification', () {
      final identity = DeviceIdentity.generate();
      final signed = identity.signFrame(Frame(
        messageType: MessageType.emergency,
        messageId: mid,
        sourceId: identity.nodeId,
        timestamp: rempEpoch + 500,
        payload: utf8.encode('hulp'),
      ));
      final tampered = signed.copyWith(payload: utf8.encode('geen hulp'));
      expect(() => verifyFrame(tampered, identity.publicKey),
          throwsA(isA<SignatureVerificationException>()));
    });

    test('refuses to sign for another source', () {
      final alice = DeviceIdentity.generate();
      final bob = DeviceIdentity.generate();
      expect(
        () => alice.signFrame(Frame(
          messageType: MessageType.text,
          messageId: mid,
          sourceId: bob.nodeId,
          timestamp: rempEpoch + 1,
        )),
        throwsA(isA<ArgumentError>()),
      );
    });

    test('restores from a seed', () {
      final original = DeviceIdentity.generate();
      final restored = DeviceIdentity.fromSeed(original.exportSeed());
      expect(restored.nodeId, equals(original.nodeId));
    });
  });

  group('timestamps', () {
    test('a broken clock can still transmit', () {
      expect(clampTimestamp(0), equals(minTimestamp));
      expect(clampTimestamp(-1), equals(minTimestamp));
      expect(clampTimestamp(1 << 40), equals(maxTimestamp));
      expect(clampTimestamp(rempEpoch + 1000), equals(rempEpoch + 1000));
    });

    test('plausibility flags a wrong clock', () {
      final now = rempEpoch + 200000000;
      expect(timestampIsPlausible(now - 60, now), isTrue);
      expect(timestampIsPlausible(clampTimestamp(0), now), isFalse);
    });
  });

  group('fragmentation', () {
    test('a small frame is not fragmented', () {
      final data = makeFrame().encode();
      final units = fragment(data, 500, 1);
      expect(units.single, equals(data));
      expect(isFragment(units.single), isFalse);
    });

    test('fragments and reassembles', () {
      final data = makeFrame(payload: List<int>.filled(400, 0x78)).encode();
      final units = fragment(data, 64, 0x1234);
      expect(units.length, greaterThan(1));
      expect(units.every((u) => u.length <= 64), isTrue);

      final reassembler = Reassembler();
      Uint8List? result;
      for (final unit in units) {
        result = reassembler.feed(unit) ?? result;
      }
      expect(result, equals(data));
    });

    test('reassembly is order independent', () {
      final data = makeFrame(payload: List<int>.filled(300, 0x79)).encode();
      final units = fragment(data, 48, 7).reversed.toList();
      final reassembler = Reassembler();
      Uint8List? result;
      for (final unit in units) {
        result = reassembler.feed(unit) ?? result;
      }
      expect(result, equals(data));
    });

    test('duplicate fragments are absorbed', () {
      final data = makeFrame(payload: List<int>.filled(200, 0x7a)).encode();
      final units = fragment(data, 48, 9);
      final reassembler = Reassembler();
      Uint8List? result;
      for (final unit in units) {
        result = reassembler.feed(unit) ?? result;
        result = reassembler.feed(unit) ?? result;
      }
      expect(result, equals(data));
    });

    test('a payload starting with the fragment magic still round trips', () {
      final payload = Uint8List.fromList(<int>[0xF6, 0, 0, 0, 0]);
      final units = fragment(payload, 64, 1);
      expect(isFragment(units.first), isTrue);
      final reassembler = Reassembler();
      Uint8List? result;
      for (final unit in units) {
        result = reassembler.feed(unit) ?? result;
      }
      expect(result, equals(payload));
    });

    test('pending groups are capped', () {
      final reassembler = Reassembler(maxPending: 4);
      for (var group = 0; group < 20; group++) {
        reassembler.feed(fragment(
            makeFrame(payload: List<int>.filled(300, 0x7b)).encode(),
            48,
            group)[0]);
      }
      expect(reassembler.pendingGroups, lessThanOrEqualTo(4));
      expect(reassembler.droppedIncomplete, greaterThan(0));
    });

    test('an mtu smaller than the header is rejected', () {
      expect(() => fragment(makeFrame().encode(), fragmentHeaderSize, 1),
          throwsA(isA<EncodeException>()));
    });
  });

  group('transport abstraction', () {
    test('an unavailable transport reports why and refuses to send', () async {
      final transport = UnavailableTransport(
          TransportKind.airlink, 'no public AirLink interface is published');
      expect(transport.status, equals(TransportStatus.unavailable));
      expect(transport.status.canSend, isFalse);
      expect(await transport.connect(), isFalse);
      expect(() => transport.send(makeFrame().encode()),
          throwsA(isA<NotConnectedException>()));
      await transport.dispose();
    });

    test('success ratio is optimistic when untried', () {
      final metrics = TransportMetrics();
      expect(metrics.recentSuccessRatio, equals(1.0));
      metrics.sendFailures = 1;
      expect(metrics.recentSuccessRatio, equals(0.0));
    });
  });
}
