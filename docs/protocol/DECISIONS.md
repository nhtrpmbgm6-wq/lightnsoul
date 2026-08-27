# Protocol decision log

Every REMP wire-format decision, with the reason and the cost. Requirement 24
asks for each protocol decision to be documented; this is that record.

| ID | Decision | Why | What it costs |
|---|---|---|---|
| P-001 | Binary, not JSON or CBOR | A JSON emergency report is ~400 bytes and does not fit a 163-byte LoRa datagram. CBOR would fit but still costs ~40% more than a fixed layout. | Not human-readable on the wire; a decoder is mandatory. Mitigated by two tested implementations and shared vectors. |
| P-002 | Fixed 32-byte header, not TLV | Every field is present in every frame anyway, and a fixed layout parses without allocation on a phone at 4% battery. | No per-frame extensibility. Handled by the version nibble and the reserved flag. |
| P-003 | Little-endian throughout | Matches MeshCore, and both target CPU families. | Differs from network byte order; a reader expecting big-endian gets nonsense. Stated at the top of the layout. |
| P-004 | 2020 epoch in uint32 | A Unix-epoch uint32 wraps in 2038. This gives until ~2156 in the same four bytes. | Timestamps need conversion; a raw dump is not a Unix time. |
| P-005 | Coordinates at 1e-5 degrees | ~1.1 m, finer than civilian GPS. 1e-7 would cost two more bytes per coordinate. | Sub-metre positioning cannot be expressed. Irrelevant to the use case. |
| P-006 | Log-encoded 1-byte accuracy | 0.25 m to 900 km in one byte, worst-case error 4.5%. | Accuracy is approximate. It always was. |
| P-007 | 6-byte node ids | Matches MeshCore's contact prefix, so a REMP identity maps 1:1 onto a MeshCore contact with no translation table. | 48 bits is collidable for ~2²⁴ work. Answered by D-007: ids route, keys authorise. |
| P-008 | 8-byte message ids, derived not random | Deterministic from (source, sequence, timestamp), so a reboot-and-retry produces the same id and dedup still works. | A source that resets its sequence counter *and* its clock could repeat an id. The reboot gap prevents this. |
| P-009 | Full 64-byte Ed25519 signatures, never truncated | Truncating an Ed25519 signature does not weaken it gracefully — it breaks verification entirely. | 64 bytes is 39% of a LoRa datagram. Accepted; it is what makes the whole trust model work. |
| P-010 | 4-bit ttl (max 15) | Ample for a neighbourhood mesh, and it shares a byte with hop_count. | A network deeper than 15 hops cannot be spanned in one frame. Store-and-forward carry covers that case. |
| P-011 | 16-bit payload length | Bounds what a peer can make us allocate before we have parsed anything. | Two bytes. |
| P-012 | CRC-16 trailer despite link-layer CRCs | Link CRCs protect one hop; a frame is store-and-forwarded and may sit in flash for hours. | Two bytes, and it is not a security control — the signature is. |
| P-013 | Sign the content, not the routing fields | Otherwise a signature only verifies at hop 0. Found by a failing test. | A relay can lower ttl. It could drop the frame anyway. |
| P-014 | Encrypt-then-sign | The signature must cover what actually travels, so a relay can verify without holding the group key. | The frame must be re-signed after encryption; the API enforces the order by clearing the signature on encrypt. |
| P-015 | Signed by default, encrypted on request | A broadcast only its recipient can read is worthless when that recipient's radio is dead. Authenticity stops a forged P1; confidentiality matters only for traffic with names in it. | Metadata is public: who talked to whom, when, at what priority, from where. Stated in the threat model rather than glossed. |
| P-016 | Text at the tail of a payload, no length prefix | Saves a byte per string and lets a truncated frame still show its readable prefix. | Only one variable-length text field per payload. |
| P-017 | Fragment magic 0xF6 | A REMP v1 frame's first byte is 0x10–0x1F, so there is no collision with a bare frame. | A non-REMP payload beginning 0xF6 would be ambiguous; the codec wraps such payloads as 1-of-1 fragments so it is total. Found by a property test. |
| P-018 | Clamp rather than reject an out-of-range timestamp | A dead RTC must not silence a call for help. | A clamped timestamp is meaningless. Receivers can detect it (`timestamp_is_plausible`) and show arrival time instead. |
