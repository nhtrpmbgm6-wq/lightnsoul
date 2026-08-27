/// The one-line truth about connectivity, always on screen.
///
/// It never says "connected" when it is not, and never hides a transport that
/// is missing. A person deciding whether to walk to a support post needs to
/// know whether their phone can reach one, and a hopeful-looking status bar is
/// worse than no status bar at all.
library;

import 'dart:async';

import 'package:flutter/material.dart';
import 'package:remp/remp.dart';

import '../services/messaging_service.dart';
import '../theme.dart';

class LinkStatusBar extends StatefulWidget {
  const LinkStatusBar({required this.messaging, super.key});

  final MessagingService messaging;

  @override
  State<LinkStatusBar> createState() => _LinkStatusBarState();
}

class _LinkStatusBarState extends State<LinkStatusBar> {
  Timer? _tick;

  @override
  void initState() {
    super.initState();
    // Poll rather than subscribe: transport metrics change continuously and a
    // once-a-second repaint of one row is cheaper than a stream per metric.
    _tick = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() {});
    });
  }

  @override
  void dispose() {
    _tick?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final messaging = widget.messaging;
    final reach = messaging.bestReachability;
    final peers = messaging.peerCount;

    final (Color color, String text) = switch (reach) {
      Reachability.none => (
        RempColors.bad,
        'Geen verbinding — meldingen blijven bewaard',
      ),
      Reachability.linkLocal => (
        RempColors.warn,
        '$peers ${peers == 1 ? 'toestel' : 'toestellen'} in de buurt',
      ),
      Reachability.neighbourhood => (
        RempColors.warn,
        'Lokaal mesh — $peers in bereik',
      ),
      Reachability.regional => (RempColors.ok, 'Noodsteunpunt bereikbaar'),
      Reachability.global => (
        RempColors.ok,
        'Verbinding met crisisorganisatie',
      ),
    };

    return Material(
      color: Theme.of(context).colorScheme.surface,
      child: InkWell(
        onTap: () => _showDetail(context, messaging),
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
          child: Row(
            children: <Widget>[
              Container(
                width: 14,
                height: 14,
                decoration: BoxDecoration(color: color, shape: BoxShape.circle),
              ),
              const SizedBox(width: 10),
              Expanded(child: Text(text, style: const TextStyle(fontSize: 15))),
              const Icon(Icons.info_outline, size: 20),
            ],
          ),
        ),
      ),
    );
  }

  void _showDetail(BuildContext context, MessagingService messaging) {
    showModalBottomSheet<void>(
      context: context,
      showDragHandle: true,
      builder: (context) => SafeArea(
        child: ListView(
          shrinkWrap: true,
          padding: const EdgeInsets.all(16),
          children: <Widget>[
            Text('Verbindingen', style: Theme.of(context).textTheme.titleLarge),
            const SizedBox(height: 12),
            for (final transport in messaging.transports)
              ListTile(
                dense: true,
                leading: Icon(
                  transport.status.canSend ? Icons.check_circle : Icons.cancel,
                  color: transport.status.canSend
                      ? RempColors.ok
                      : RempColors.bad,
                ),
                title: Text(transport.capabilities.kind.wire),
                subtitle: Text(_describe(transport)),
                trailing: Text('${transport.metrics.peerCount}'),
              ),
          ],
        ),
      ),
    );
  }

  /// The reason a transport is unavailable, verbatim.
  ///
  /// Showing the reason is the whole point: "AirLink: unavailable" invites the
  /// user to assume a bug, whereas the actual sentence explains that no public
  /// interface exists and what the app does instead.
  String _describe(TransportProvider transport) {
    if (transport is UnavailableTransport) return transport.reason;
    return '${transport.status.name} · ${transport.reachability.name} · '
        '${(transport.metrics.recentSuccessRatio * 100).round()}% geslaagd';
  }
}
