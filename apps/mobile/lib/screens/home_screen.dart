/// The main screen: six category buttons and two status entries.
///
/// The layout is fixed by requirement 11 and is deliberately unimaginative. A
/// person in an emergency should not have to learn anything, and a screen they
/// have seen once should look identical the next time even if the network state
/// has changed completely.
library;

import 'package:flutter/material.dart';
import 'package:remp/remp.dart';

import '../services/messaging_service.dart';
import '../theme.dart';
import '../widgets/link_status_bar.dart';
import 'emergency_flow.dart';
import 'messages_screen.dart';
import 'status_screen.dart';

class HomeScreen extends StatelessWidget {
  const HomeScreen({required this.messaging, super.key});

  final MessagingService messaging;

  static const List<(Category, String, IconData)> _categories =
      <(Category, String, IconData)>[
        (Category.medical, 'MEDISCH', Icons.medical_services_outlined),
        (Category.fire, 'BRAND', Icons.local_fire_department_outlined),
        (Category.security, 'VEILIGHEID', Icons.shield_outlined),
        (Category.water, 'WATER / VOEDSEL', Icons.water_drop_outlined),
        (Category.energy, 'ENERGIE', Icons.bolt_outlined),
        (Category.other, 'ANDERS', Icons.more_horiz),
      ];

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: SafeArea(
        child: Column(
          children: <Widget>[
            LinkStatusBar(messaging: messaging),
            Padding(
              padding: const EdgeInsets.fromLTRB(16, 20, 16, 8),
              child: Row(
                children: <Widget>[
                  Text(
                    'NOODMELDING',
                    style: Theme.of(context).textTheme.headlineSmall?.copyWith(
                      fontWeight: FontWeight.w800,
                      letterSpacing: 1.5,
                    ),
                  ),
                ],
              ),
            ),
            Expanded(
              child: ListView(
                padding: const EdgeInsets.symmetric(horizontal: 16),
                children: <Widget>[
                  for (final (category, label, icon)
                      in _categories) ...<Widget>[
                    _CategoryButton(
                      label: label,
                      icon: icon,
                      onPressed: () => Navigator.of(context).push(
                        MaterialPageRoute<void>(
                          builder: (_) => EmergencyFlow(
                            messaging: messaging,
                            category: category,
                            categoryLabel: label,
                          ),
                        ),
                      ),
                    ),
                    const SizedBox(height: 12),
                  ],
                  const SizedBox(height: 12),
                  const Divider(),
                  const SizedBox(height: 12),
                  _SecondaryButton(
                    label: 'STATUS OMGEVING',
                    icon: Icons.map_outlined,
                    onPressed: () => Navigator.of(context).push(
                      MaterialPageRoute<void>(
                        builder: (_) => StatusScreen(messaging: messaging),
                      ),
                    ),
                  ),
                  const SizedBox(height: 12),
                  _SecondaryButton(
                    label: 'BERICHTEN',
                    icon: Icons.forum_outlined,
                    onPressed: () => Navigator.of(context).push(
                      MaterialPageRoute<void>(
                        builder: (_) => MessagesScreen(messaging: messaging),
                      ),
                    ),
                  ),
                  const SizedBox(height: 24),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class _CategoryButton extends StatelessWidget {
  const _CategoryButton({
    required this.label,
    required this.icon,
    required this.onPressed,
  });

  final String label;
  final IconData icon;
  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) => SizedBox(
    height: kEmergencyButtonHeight,
    child: FilledButton.tonalIcon(
      onPressed: onPressed,
      icon: Icon(icon, size: 32),
      label: Align(
        alignment: Alignment.centerLeft,
        child: Text(label, textAlign: TextAlign.left),
      ),
    ),
  );
}

class _SecondaryButton extends StatelessWidget {
  const _SecondaryButton({
    required this.label,
    required this.icon,
    required this.onPressed,
  });

  final String label;
  final IconData icon;
  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) => OutlinedButton.icon(
    onPressed: onPressed,
    icon: Icon(icon, size: 26),
    label: Align(alignment: Alignment.centerLeft, child: Text(label)),
  );
}
