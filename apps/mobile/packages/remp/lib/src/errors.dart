/// Exception hierarchy for the REMP codec.
///
/// Callers must be able to tell "this is not a REMP frame at all" - drop it
/// silently, another application may share the radio - from "this is a corrupt
/// REMP frame", which indicates a link problem worth counting.
library;

sealed class RempException implements Exception {
  const RempException(this.message);
  final String message;

  @override
  String toString() => '$runtimeType: $message';
}

class DecodeException extends RempException {
  const DecodeException(super.message);
}

class UnsupportedVersionException extends DecodeException {
  UnsupportedVersionException(this.version)
      : super('unsupported REMP protocol version: $version');
  final int version;
}

class ChecksumException extends DecodeException {
  const ChecksumException(super.message);
}

class EncodeException extends RempException {
  const EncodeException(super.message);
}

class FrameTooLargeException extends EncodeException {
  const FrameTooLargeException(super.message);
}
