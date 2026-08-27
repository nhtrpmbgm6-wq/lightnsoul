/// CRC-16/CCITT-FALSE, the REMP end-to-end integrity check.
///
/// BLE and LoRa both carry link-layer CRCs, but a REMP frame is
/// store-and-forwarded through heterogeneous hops and may sit in flash for
/// hours. This cheap end-to-end check catches storage corruption and gateway
/// re-framing bugs before a message is shown to a human as authentic. It is
/// not a security control; the signature is.
///
/// poly=0x1021, init=0xFFFF, no reflection, no final XOR.
/// Check value: `crc16(utf8.encode('123456789')) == 0x29B1`.
library;

import 'dart:typed_data';

final Uint16List _table = _buildTable();

Uint16List _buildTable() {
  final table = Uint16List(256);
  for (var byte = 0; byte < 256; byte++) {
    var crc = byte << 8;
    for (var bit = 0; bit < 8; bit++) {
      crc = (crc & 0x8000) != 0
          ? ((crc << 1) ^ 0x1021) & 0xFFFF
          : (crc << 1) & 0xFFFF;
    }
    table[byte] = crc;
  }
  return table;
}

int crc16(List<int> data) {
  var crc = 0xFFFF;
  for (final byte in data) {
    crc = ((crc << 8) & 0xFFFF) ^ _table[((crc >> 8) ^ byte) & 0xFF];
  }
  return crc;
}
