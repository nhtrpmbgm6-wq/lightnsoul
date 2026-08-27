/// Fragmentation and reassembly for bearers whose MTU is below the frame size.
///
/// A signed P1 report with a GPS fix is about 142 bytes and fits a MeshCore
/// datagram (163 bytes). Anything longer does not, so rather than crippling the
/// protocol to the smallest bearer, the transport layer fragments.
///
/// ```text
/// offset size field
/// 0      1    0xF6  magic
/// 1      2    group_id   uint16, identifies the frame being carried
/// 3      1    index      0-based fragment number
/// 4      1    total      number of fragments, 1-255
/// 5      n    fragment payload
/// ```
library;

import 'dart:typed_data';

import 'errors.dart';

const int fragmentMagic = 0xF6;
const int fragmentHeaderSize = 5;
const int maxFragments = 255;

/// Whether [data] is a fragment rather than an unfragmented payload.
///
/// Checks the magic byte *and* that index/total are internally consistent. A
/// REMP v1 frame can never start with 0xF6 - its first byte is 0x10-0x1F - but
/// this codec also carries opaque payloads, so it does not lean on that alone.
bool isFragment(List<int> data) {
  if (data.length < fragmentHeaderSize || data[0] != fragmentMagic) {
    return false;
  }
  final index = data[3];
  final total = data[4];
  return total > 0 && index < total;
}

/// Split [frameBytes] into units that each fit [mtu].
///
/// A payload that fits is returned as-is, which is the common path and costs
/// nothing. The exception is a payload that itself begins with the fragment
/// magic: sent bare it would be mistaken for a fragment and dropped, so it is
/// wrapped as a single 1-of-1 fragment instead.
List<Uint8List> fragment(List<int> frameBytes, int mtu, int groupId) {
  if (mtu <= fragmentHeaderSize) {
    throw EncodeException('mtu $mtu leaves no room for a fragment header');
  }
  if (frameBytes.length <= mtu &&
      !(frameBytes.isNotEmpty && frameBytes[0] == fragmentMagic)) {
    return <Uint8List>[Uint8List.fromList(frameBytes)];
  }

  final chunkSize = mtu - fragmentHeaderSize;
  final total = (frameBytes.length + chunkSize - 1) ~/ chunkSize;
  if (total > maxFragments) {
    throw EncodeException(
        'frame of ${frameBytes.length} bytes needs $total fragments at mtu $mtu, '
        'maximum is $maxFragments');
  }

  return <Uint8List>[
    for (var index = 0; index < total; index++)
      (() {
        final start = index * chunkSize;
        final end = (start + chunkSize) > frameBytes.length
            ? frameBytes.length
            : start + chunkSize;
        final unit = Uint8List(fragmentHeaderSize + (end - start));
        unit[0] = fragmentMagic;
        ByteData.view(unit.buffer)
            .setUint16(1, groupId & 0xFFFF, Endian.little);
        unit[3] = index;
        unit[4] = total;
        unit.setRange(
            fragmentHeaderSize, unit.length, frameBytes.sublist(start, end));
        return unit;
      })(),
  ];
}

/// Derive the 16-bit fragment group id from a REMP message id.
int groupIdFor(List<int> messageId) => messageId[0] | (messageId[1] << 8);

class _Assembly {
  _Assembly(this.total, this.firstSeen);
  final int total;
  final int firstSeen;
  final Map<int, List<int>> parts = <int, List<int>>{};

  bool get complete => parts.length == total;

  Uint8List join() {
    final builder = BytesBuilder();
    for (var i = 0; i < total; i++) {
      builder.add(parts[i]!);
    }
    return builder.toBytes();
  }
}

/// Collects fragments and yields completed frames.
///
/// Bounded in both count and age: a handset in a disaster area has better uses
/// for its RAM than half-received bulletins, and an attacker flooding first
/// fragments must not be able to exhaust it.
class Reassembler {
  Reassembler(
      {this.maxPending = 32, this.timeoutMs = 120000, int Function()? clock})
      : _clock = clock ?? _defaultClock;

  final int maxPending;
  final int timeoutMs;
  final int Function() _clock;
  final Map<int, _Assembly> _pending = <int, _Assembly>{};

  int droppedIncomplete = 0;

  static int _defaultClock() => DateTime.now().millisecondsSinceEpoch;

  int get pendingGroups => _pending.length;

  /// Feed one received transport unit.
  ///
  /// Returns the complete frame when this was the last missing fragment, the
  /// data itself when it was never a fragment, and null while incomplete.
  Uint8List? feed(List<int> data) {
    if (!isFragment(data)) return Uint8List.fromList(data);

    final bytes = Uint8List.fromList(data);
    final groupId = ByteData.view(bytes.buffer, bytes.offsetInBytes)
        .getUint16(1, Endian.little);
    final index = bytes[3];
    final total = bytes[4];
    final payload = bytes.sublist(fragmentHeaderSize);

    var assembly = _pending[groupId];
    if (assembly == null || assembly.total != total) {
      // A mismatched total means a new frame reused the 16-bit group id.
      assembly = _Assembly(total, _clock());
      _pending[groupId] = assembly;
    }
    assembly.parts[index] = payload;

    if (assembly.complete) {
      _pending.remove(groupId);
      return assembly.join();
    }
    _evict();
    return null;
  }

  void _evict() {
    final cutoff = _clock() - timeoutMs;
    _pending.removeWhere((_, assembly) {
      final stale = assembly.firstSeen < cutoff;
      if (stale) droppedIncomplete++;
      return stale;
    });
    while (_pending.length > maxPending) {
      final oldest = _pending.entries
          .reduce((a, b) => a.value.firstSeen <= b.value.firstSeen ? a : b);
      _pending.remove(oldest.key);
      droppedIncomplete++;
    }
  }
}
