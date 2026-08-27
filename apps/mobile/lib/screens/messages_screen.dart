/// The message list: what was sent, what arrived, and the honest status of each.
library;

import 'package:flutter/material.dart';
import 'package:remp/remp.dart';

import '../services/message_store.dart';
import '../services/messaging_service.dart';
import '../theme.dart';

class MessagesScreen extends StatelessWidget {
  const MessagesScreen({required this.messaging, super.key});

  final MessagingService messaging;

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: const Text('BERICHTEN')),
    body: StreamBuilder<void>(
      stream: messaging.changed,
      builder: (context, _) => FutureBuilder<List<StoredMessage>>(
        future: messaging.recent(),
        builder: (context, snapshot) {
          final messages = snapshot.data ?? const <StoredMessage>[];
          if (messages.isEmpty) {
            return const Center(child: Text('Nog geen berichten.'));
          }
          return ListView.separated(
            itemCount: messages.length,
            separatorBuilder: (_, __) => const Divider(height: 1),
            itemBuilder: (context, index) => _MessageTile(messages[index]),
          );
        },
      ),
    ),
  );
}

class _MessageTile extends StatelessWidget {
  const _MessageTile(this.message);

  final StoredMessage message;

  @override
  Widget build(BuildContext context) {
    final frame = message.frame;
    return ListTile(
      leading: Column(
        mainAxisAlignment: MainAxisAlignment.center,
        children: <Widget>[
          Text(
            frame.priority.label,
            style: TextStyle(
              color: colorForPriority(frame.priority.value),
              fontWeight: FontWeight.w800,
            ),
          ),
          Icon(
            message.direction == 'IN' ? Icons.south_west : Icons.north_east,
            size: 16,
          ),
        ],
      ),
      title: Text(_summarise(frame)),
      subtitle: Row(
        children: <Widget>[
          Text(_statusLabel(message)),
          const SizedBox(width: 8),
          if (message.direction == 'IN')
            Text(
              message.verified ? 'geverifieerd' : 'niet geverifieerd',
              style: TextStyle(
                fontSize: 12,
                color: message.verified ? RempColors.ok : RempColors.warn,
              ),
            ),
        ],
      ),
      trailing: Text(
        frame.category.name,
        style: Theme.of(context).textTheme.bodySmall,
      ),
    );
  }

  String _summarise(Frame frame) {
    switch (frame.messageType) {
      case MessageType.emergency:
        try {
          final report = EmergencyPayload.decode(frame.payload);
          return report.description.isEmpty
              ? '(melding zonder omschrijving)'
              : report.description;
        } on DecodeException {
          return '(onleesbare melding)';
        }
      case MessageType.text:
      case MessageType.bulletin:
        return String.fromCharCodes(frame.payload);
      case MessageType.ack:
        return 'Bevestiging ontvangen';
      case MessageType.identity:
        return 'Identiteit van een ander toestel';
      case MessageType.presence:
        return 'Aanwezigheidsbaken';
      case MessageType.status:
        return 'Statuswijziging';
      case MessageType.syncRequest:
        return 'Synchronisatieverzoek';
    }
  }

  String _statusLabel(StoredMessage message) => switch (message.status) {
    MessageStatus.acknowledged => 'MELDING ONTVANGEN',
    MessageStatus.delivered => 'afgeleverd',
    MessageStatus.sent => 'verzonden, wacht op bevestiging',
    MessageStatus.queued => 'in wachtrij (${message.attempts} pogingen)',
    MessageStatus.sending => 'bezig met verzenden',
    MessageStatus.failed => 'niet verzonden',
    MessageStatus.expired => 'verlopen',
    MessageStatus.forwarded => 'doorgestuurd voor iemand anders',
    MessageStatus.closed => 'afgesloten',
    MessageStatus.draft => 'concept',
  };
}
