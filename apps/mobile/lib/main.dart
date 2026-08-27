/// REMP emergency communication app.
///
/// Offline first, network optional. Nothing in the start-up path touches the
/// internet, and nothing in it can fail in a way that leaves the user unable to
/// call for help: if the database will not open, if there is no radio, if the
/// clock is wrong, the app still reaches the emergency screen.
library;

import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_localizations/flutter_localizations.dart';

import 'screens/home_screen.dart';
import 'services/identity_service.dart';
import 'services/message_store.dart';
import 'services/messaging_service.dart';
import 'services/transports.dart';
import 'theme.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await SystemChrome.setPreferredOrientations(<DeviceOrientation>[
    DeviceOrientation.portraitUp,
  ]);
  runApp(const RempApp());
}

class RempApp extends StatefulWidget {
  const RempApp({super.key});

  @override
  State<RempApp> createState() => _RempAppState();
}

class _RempAppState extends State<RempApp> {
  MessagingService? _messaging;
  String? _startupError;
  bool _highContrast = false;
  double _textScale = 1.0;
  Locale _locale = const Locale('nl');

  @override
  void initState() {
    super.initState();
    unawaited(_start());
  }

  Future<void> _start() async {
    try {
      final identity = IdentityService();
      await identity.load();
      final store = await MessageStore.open(await identity.databaseKey());
      final messaging = MessagingService(
        identity: identity,
        store: store,
        transports: buildTransports(),
      );
      await messaging.start();
      if (mounted) setState(() => _messaging = messaging);
    } catch (error) {
      // Report, but never block: a start-up failure must not be the reason
      // somebody cannot report an emergency.
      if (mounted) setState(() => _startupError = '$error');
    }
  }

  @override
  void dispose() {
    final messaging = _messaging;
    if (messaging != null) unawaited(messaging.stop());
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final messaging = _messaging;
    return MaterialApp(
      title: 'Noodcommunicatie',
      debugShowCheckedModeBanner: false,
      theme: buildTheme(highContrast: _highContrast, textScale: _textScale),
      locale: _locale,
      supportedLocales: const <Locale>[Locale('nl'), Locale('en')],
      localizationsDelegates: const <LocalizationsDelegate<Object>>[
        GlobalMaterialLocalizations.delegate,
        GlobalWidgetsLocalizations.delegate,
        GlobalCupertinoLocalizations.delegate,
      ],
      home: messaging != null
          ? HomeScreen(messaging: messaging)
          : _StartupScreen(error: _startupError, onRetry: _start),
    );
  }
}

class _StartupScreen extends StatelessWidget {
  const _StartupScreen({required this.error, required this.onRetry});

  final String? error;
  final VoidCallback onRetry;

  @override
  Widget build(BuildContext context) => Scaffold(
    body: Center(
      child: Padding(
        padding: const EdgeInsets.all(24),
        child: Column(
          mainAxisAlignment: MainAxisAlignment.center,
          children: <Widget>[
            if (error == null) ...<Widget>[
              const CircularProgressIndicator(),
              const SizedBox(height: 20),
              const Text('Beveiligde opslag openen…'),
            ] else ...<Widget>[
              const Icon(Icons.warning_amber, size: 72, color: Colors.amber),
              const SizedBox(height: 20),
              const Text(
                'De app kon niet volledig starten.',
                style: TextStyle(fontSize: 18, fontWeight: FontWeight.w700),
              ),
              const SizedBox(height: 8),
              Text(error!, textAlign: TextAlign.center),
              const SizedBox(height: 24),
              FilledButton(
                onPressed: onRetry,
                child: const Text('OPNIEUW PROBEREN'),
              ),
            ],
          ],
        ),
      ),
    ),
  );
}
