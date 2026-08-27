/// REMP - Resilient Emergency Messaging Protocol, version 1, for Dart.
///
/// A compact, signed, transport-agnostic message format for emergency
/// communication over degraded or absent infrastructure. This package is a
/// second, independent implementation of the same wire format as
/// `packages/remp-protocol` in Python; the two are held together by the shared
/// golden vectors in `docs/protocol/vectors/remp-v1-vectors.json`, which both
/// test suites load.
///
/// Pure Dart with no Flutter dependency, so it is testable on the command line
/// and reusable by tooling.
library;

export 'src/constants.dart';
export 'src/crc.dart';
export 'src/errors.dart';
export 'src/fragmentation.dart';
export 'src/frame.dart';
export 'src/identity.dart';
export 'src/ids.dart';
export 'src/payloads.dart';
export 'src/transport.dart';
