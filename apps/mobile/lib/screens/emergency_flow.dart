/// The four-step emergency report: priority, location, description, send.
///
/// Requirement 11 caps this at three or four steps. It is four, and the fourth
/// is a confirmation rather than an input, so a user who is only capable of
/// tapping "how bad is it" and "send" still gets a usable report out: the
/// location step defaults to the current fix and the description may be empty.
///
/// The design rule throughout is that **no step can fail closed**. No GPS fix
/// still sends. No description still sends. No network still queues.
library;

import 'package:flutter/material.dart';
import 'package:geolocator/geolocator.dart';
import 'package:remp/remp.dart';

import '../services/messaging_service.dart';
import '../theme.dart';

class EmergencyFlow extends StatefulWidget {
  const EmergencyFlow({
    required this.messaging,
    required this.category,
    required this.categoryLabel,
    super.key,
  });

  final MessagingService messaging;
  final Category category;
  final String categoryLabel;

  @override
  State<EmergencyFlow> createState() => _EmergencyFlowState();
}

class _EmergencyFlowState extends State<EmergencyFlow> {
  int _step = 0;
  Priority? _priority;
  Location? _location;
  bool _locating = false;
  String _locationError = '';
  final TextEditingController _description = TextEditingController();
  int _peopleAffected = 0;
  bool _sending = false;

  @override
  void initState() {
    super.initState();
    // Start the fix immediately: by the time the user has chosen a priority the
    // position is usually already there, which removes a whole step's wait.
    _locate();
  }

  @override
  void dispose() {
    _description.dispose();
    super.dispose();
  }

  Future<void> _locate() async {
    setState(() {
      _locating = true;
      _locationError = '';
    });
    try {
      var permission = await Geolocator.checkPermission();
      if (permission == LocationPermission.denied) {
        permission = await Geolocator.requestPermission();
      }
      if (permission == LocationPermission.denied ||
          permission == LocationPermission.deniedForever) {
        throw StateError('geen toestemming voor locatie');
      }
      final position = await Geolocator.getCurrentPosition(
        locationSettings: const LocationSettings(
          accuracy: LocationAccuracy.high,
          timeLimit: Duration(seconds: 20),
        ),
      );
      if (!mounted) return;
      setState(() {
        _location = Location(
          position.latitude,
          position.longitude,
          position.accuracy,
        );
        _locating = false;
      });
    } catch (error) {
      if (!mounted) return;
      // A failed fix is never fatal: the report goes without one.
      setState(() {
        _locating = false;
        _locationError = '$error';
      });
    }
  }

  Future<void> _send() async {
    setState(() => _sending = true);
    final message = await widget.messaging.sendEmergency(
      category: widget.category,
      priority: _priority ?? Priority.p2,
      description: _description.text.trim(),
      peopleAffected: _peopleAffected,
      location: _location,
    );
    if (!mounted) return;
    Navigator.of(context).pushReplacement(
      MaterialPageRoute<void>(
        builder: (_) => _SentScreen(
          messaging: widget.messaging,
          messageId: message.messageId,
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      title: Text(widget.categoryLabel),
      bottom: PreferredSize(
        preferredSize: const Size.fromHeight(4),
        child: LinearProgressIndicator(value: (_step + 1) / 4),
      ),
    ),
    body: SafeArea(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: switch (_step) {
          0 => _PriorityStep(
            selected: _priority,
            onSelected: (p) => setState(() {
              _priority = p;
              _step = 1;
            }),
          ),
          1 => _LocationStep(
            location: _location,
            locating: _locating,
            error: _locationError,
            onRetry: _locate,
            onContinue: () => setState(() => _step = 2),
          ),
          2 => _DescriptionStep(
            controller: _description,
            peopleAffected: _peopleAffected,
            onPeopleChanged: (value) => setState(() => _peopleAffected = value),
            onContinue: () => setState(() => _step = 3),
          ),
          _ => _ConfirmStep(
            categoryLabel: widget.categoryLabel,
            priority: _priority ?? Priority.p2,
            location: _location,
            description: _description.text.trim(),
            peopleAffected: _peopleAffected,
            sending: _sending,
            onSend: _send,
          ),
        },
      ),
    ),
  );
}

class _PriorityStep extends StatelessWidget {
  const _PriorityStep({required this.selected, required this.onSelected});

  final Priority? selected;
  final ValueChanged<Priority> onSelected;

  static const List<(Priority, String, String)> _options =
      <(Priority, String, String)>[
        (Priority.p1, 'LEVENSGEVAAR', 'Er is direct gevaar voor iemands leven'),
        (
          Priority.p2,
          'DRINGEND',
          'Snelle hulp nodig, geen direct levensgevaar',
        ),
        (Priority.p3, 'BELANGRIJK', 'Belangrijk maar het kan even wachten'),
        (Priority.p4, 'INFORMATIE', 'Informatie doorgeven'),
      ];

  @override
  Widget build(BuildContext context) => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: <Widget>[
      Text(
        'Hoe ernstig is het?',
        style: Theme.of(context).textTheme.headlineSmall,
      ),
      const SizedBox(height: 16),
      Expanded(
        child: ListView.separated(
          itemCount: _options.length,
          separatorBuilder: (_, __) => const SizedBox(height: 12),
          itemBuilder: (context, index) {
            final (priority, label, help) = _options[index];
            return SizedBox(
              height: kEmergencyButtonHeight,
              child: OutlinedButton(
                onPressed: () => onSelected(priority),
                style: OutlinedButton.styleFrom(
                  side: BorderSide(
                    color: colorForPriority(priority.value),
                    width: 3,
                  ),
                ),
                child: Row(
                  children: <Widget>[
                    Text(
                      priority.label,
                      style: TextStyle(
                        color: colorForPriority(priority.value),
                        fontWeight: FontWeight.w800,
                        fontSize: 22,
                      ),
                    ),
                    const SizedBox(width: 14),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        mainAxisAlignment: MainAxisAlignment.center,
                        children: <Widget>[
                          Text(
                            label,
                            style: const TextStyle(
                              fontWeight: FontWeight.w700,
                              fontSize: 17,
                            ),
                          ),
                          Text(
                            help,
                            style: Theme.of(context).textTheme.bodySmall,
                          ),
                        ],
                      ),
                    ),
                  ],
                ),
              ),
            );
          },
        ),
      ),
    ],
  );
}

class _LocationStep extends StatelessWidget {
  const _LocationStep({
    required this.location,
    required this.locating,
    required this.error,
    required this.onRetry,
    required this.onContinue,
  });

  final Location? location;
  final bool locating;
  final String error;
  final VoidCallback onRetry;
  final VoidCallback onContinue;

  @override
  Widget build(BuildContext context) {
    final here = location;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        Text('Waar bent u?', style: Theme.of(context).textTheme.headlineSmall),
        const SizedBox(height: 20),
        if (locating)
          const Row(
            children: <Widget>[
              SizedBox(
                width: 24,
                height: 24,
                child: CircularProgressIndicator(strokeWidth: 3),
              ),
              SizedBox(width: 12),
              Text('Positie bepalen…'),
            ],
          )
        else if (here != null)
          Card(
            child: ListTile(
              leading: const Icon(
                Icons.my_location,
                color: RempColors.ok,
                size: 32,
              ),
              title: Text(
                '${here.latitude.toStringAsFixed(5)}, '
                '${here.longitude.toStringAsFixed(5)}',
              ),
              subtitle: Text(
                here.accuracyM == null
                    ? 'Uw positie wordt meegestuurd'
                    : 'Nauwkeurigheid ongeveer ${here.accuracyM!.round()} meter',
              ),
            ),
          )
        else
          Card(
            child: ListTile(
              leading: const Icon(
                Icons.location_off,
                color: RempColors.warn,
                size: 32,
              ),
              title: const Text('Geen positie beschikbaar'),
              subtitle: Text(
                error.isEmpty
                    ? 'De melding wordt zonder positie verstuurd.'
                    : 'De melding wordt zonder positie verstuurd. ($error)',
              ),
            ),
          ),
        const Spacer(),
        if (!locating)
          OutlinedButton.icon(
            onPressed: onRetry,
            icon: const Icon(Icons.refresh),
            label: const Text('Positie opnieuw bepalen'),
          ),
        const SizedBox(height: 12),
        FilledButton(onPressed: onContinue, child: const Text('VERDER')),
      ],
    );
  }
}

class _DescriptionStep extends StatelessWidget {
  const _DescriptionStep({
    required this.controller,
    required this.peopleAffected,
    required this.onPeopleChanged,
    required this.onContinue,
  });

  final TextEditingController controller;
  final int peopleAffected;
  final ValueChanged<int> onPeopleChanged;
  final VoidCallback onContinue;

  @override
  Widget build(BuildContext context) => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: <Widget>[
      Text(
        'Korte omschrijving',
        style: Theme.of(context).textTheme.headlineSmall,
      ),
      const SizedBox(height: 16),
      TextField(
        controller: controller,
        maxLines: 3,
        // Long text fragments over LoRa, which multiplies the chance of
        // losing the whole message. The limit keeps a report inside one
        // datagram; the counter tells the user why.
        maxLength: 90,
        textCapitalization: TextCapitalization.sentences,
        style: const TextStyle(fontSize: 18),
        decoration: const InputDecoration(
          border: OutlineInputBorder(),
          hintText: 'Bijvoorbeeld: beknelling onder puin, twee personen',
          helperText: 'Kort houden: korte berichten komen betrouwbaarder aan.',
        ),
      ),
      const SizedBox(height: 20),
      Text('Aantal personen', style: Theme.of(context).textTheme.titleMedium),
      const SizedBox(height: 8),
      Wrap(
        spacing: 8,
        children: <Widget>[
          for (final count in <int>[0, 1, 2, 3, 5, 10])
            ChoiceChip(
              label: Text(count == 0 ? 'onbekend' : '$count'),
              selected: peopleAffected == count,
              onSelected: (_) => onPeopleChanged(count),
            ),
        ],
      ),
      const Spacer(),
      FilledButton(onPressed: onContinue, child: const Text('VERDER')),
    ],
  );
}

class _ConfirmStep extends StatelessWidget {
  const _ConfirmStep({
    required this.categoryLabel,
    required this.priority,
    required this.location,
    required this.description,
    required this.peopleAffected,
    required this.sending,
    required this.onSend,
  });

  final String categoryLabel;
  final Priority priority;
  final Location? location;
  final String description;
  final int peopleAffected;
  final bool sending;
  final VoidCallback onSend;

  @override
  Widget build(BuildContext context) => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: <Widget>[
      Text('Klopt dit?', style: Theme.of(context).textTheme.headlineSmall),
      const SizedBox(height: 16),
      Card(
        child: Column(
          children: <Widget>[
            ListTile(
              leading: Icon(
                Icons.priority_high,
                color: colorForPriority(priority.value),
                size: 30,
              ),
              title: Text('$categoryLabel — ${priority.label}'),
            ),
            ListTile(
              leading: const Icon(Icons.place_outlined, size: 30),
              title: Text(
                location == null
                    ? 'Geen positie'
                    : '${location!.latitude.toStringAsFixed(5)}, '
                          '${location!.longitude.toStringAsFixed(5)}',
              ),
            ),
            ListTile(
              leading: const Icon(Icons.notes_outlined, size: 30),
              title: Text(
                description.isEmpty ? '(geen omschrijving)' : description,
              ),
              subtitle: peopleAffected == 0
                  ? null
                  : Text('$peopleAffected personen'),
            ),
          ],
        ),
      ),
      const Spacer(),
      FilledButton(
        onPressed: sending ? null : onSend,
        style: FilledButton.styleFrom(
          backgroundColor: colorForPriority(priority.value),
          foregroundColor: Colors.black,
        ),
        child: sending
            ? const SizedBox(
                width: 26,
                height: 26,
                child: CircularProgressIndicator(strokeWidth: 3),
              )
            : const Text('VERSTUUR'),
      ),
    ],
  );
}

/// Shown after sending: the one screen a frightened person actually watches.
class _SentScreen extends StatelessWidget {
  const _SentScreen({required this.messaging, required this.messageId});

  final MessagingService messaging;
  final String messageId;

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(automaticallyImplyLeading: false),
    body: StreamBuilder<void>(
      stream: messaging.changed,
      builder: (context, _) => FutureBuilder<dynamic>(
        future: messaging.byId(messageId),
        builder: (context, snapshot) {
          final message = snapshot.data;
          final status = message?.status as MessageStatus?;
          final acknowledged = status == MessageStatus.acknowledged;
          return Padding(
            padding: const EdgeInsets.all(24),
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              children: <Widget>[
                Icon(
                  acknowledged ? Icons.check_circle : Icons.upload_outlined,
                  size: 96,
                  color: acknowledged ? RempColors.ok : RempColors.warn,
                ),
                const SizedBox(height: 24),
                Text(
                  acknowledged
                      ? 'MELDING ONTVANGEN'
                      : (messaging.isOnline
                            ? 'Bezig met verzenden'
                            : 'In wachtrij'),
                  textAlign: TextAlign.center,
                  style: Theme.of(context).textTheme.headlineSmall
                      ?.copyWith(fontWeight: FontWeight.w800),
                ),
                const SizedBox(height: 12),
                Text(
                  acknowledged
                      ? 'Een noodsteunpunt heeft uw melding bevestigd.'
                      : 'Uw melding is opgeslagen op dit toestel en wordt '
                            'automatisch verstuurd zodra er verbinding is. '
                            'U kunt de app sluiten.',
                  textAlign: TextAlign.center,
                ),
                const SizedBox(height: 32),
                Text(messageId, style: Theme.of(context).textTheme.bodySmall),
                const Spacer(),
                FilledButton(
                  onPressed: () =>
                      Navigator.of(context).popUntil((route) => route.isFirst),
                  child: const Text('TERUG NAAR START'),
                ),
              ],
            ),
          );
        },
      ),
    ),
  );
}
