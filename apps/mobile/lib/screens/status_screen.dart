/// Area status: the offline map, nearby nodes and this device's own identity.
///
/// The map renders from a locally stored MBTiles pack. If no pack is installed
/// the widget says so and still plots positions on a plain background, because
/// a map with no tiles is more useful than an error message when someone is
/// trying to work out which way the support post is.
library;

import 'package:flutter/material.dart';
import 'package:flutter_map/flutter_map.dart';
import 'package:latlong2/latlong.dart';
import 'package:remp/remp.dart';

import '../services/message_store.dart';
import '../services/messaging_service.dart';
import '../theme.dart';

class StatusScreen extends StatelessWidget {
  const StatusScreen({required this.messaging, this.tileProvider, super.key});

  final MessagingService messaging;

  /// Supplied by the app when an MBTiles pack is installed; null otherwise.
  final TileProvider? tileProvider;

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: const Text('STATUS OMGEVING')),
    body: StreamBuilder<void>(
      stream: messaging.changed,
      builder: (context, _) => FutureBuilder<List<StoredMessage>>(
        future: messaging.recent(limit: 200),
        builder: (context, snapshot) {
          final located = <StoredMessage>[
            for (final message in snapshot.data ?? const <StoredMessage>[])
              if (message.frame.location != null) message,
          ];
          return Column(
            children: <Widget>[
              Expanded(child: _buildMap(context, located)),
              const Divider(height: 1),
              Expanded(child: _buildTransportList(context)),
            ],
          );
        },
      ),
    ),
  );

  Widget _buildMap(BuildContext context, List<StoredMessage> located) {
    final centre = located.isEmpty
        ? const LatLng(52.1, 5.1)
        : LatLng(
            located.first.frame.location!.latitude,
            located.first.frame.location!.longitude,
          );

    return Stack(
      children: <Widget>[
        FlutterMap(
          options: MapOptions(initialCenter: centre, initialZoom: 14),
          children: <Widget>[
            if (tileProvider != null)
              TileLayer(
                // No urlTemplate: tiles come from the local MBTiles pack only.
                // A map layer that reaches for the internet would break the
                // single promise this whole application makes.
                tileProvider: tileProvider!,
                tileBounds: null,
              ),
            MarkerLayer(
              markers: <Marker>[
                for (final message in located)
                  Marker(
                    point: LatLng(
                      message.frame.location!.latitude,
                      message.frame.location!.longitude,
                    ),
                    width: 22,
                    height: 22,
                    child: Container(
                      decoration: BoxDecoration(
                        color: colorForPriority(message.frame.priority.value),
                        shape: BoxShape.circle,
                        border: Border.all(color: Colors.black, width: 2),
                      ),
                    ),
                  ),
              ],
            ),
          ],
        ),
        if (tileProvider == null)
          Positioned(
            left: 8,
            bottom: 8,
            child: Container(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
              color: Colors.black54,
              child: const Text(
                'Geen offline kaartpakket geïnstalleerd — alleen posities',
                style: TextStyle(fontSize: 12),
              ),
            ),
          ),
      ],
    );
  }

  Widget _buildTransportList(BuildContext context) => ListView(
    children: <Widget>[
      for (final transport in messaging.transports)
        ListTile(
          dense: true,
          leading: Icon(
            transport.status.canSend ? Icons.link : Icons.link_off,
            color: transport.status.canSend ? RempColors.ok : RempColors.bad,
          ),
          title: Text(transport.capabilities.kind.wire),
          subtitle: Text(
            transport is UnavailableTransport
                ? transport.reason
                : '${transport.status.name} · '
                      '${transport.metrics.peerCount} peers · '
                      'MTU ${transport.capabilities.maxFrameBytes}',
          ),
        ),
    ],
  );
}
