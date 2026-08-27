/// Visual design for a phone held by a frightened person in bad light.
///
/// Three constraints drive everything here:
///
/// * **Large targets.** A minimum 72 dp button height, because the user may be
///   injured, cold, wearing gloves, or holding a torch in the other hand.
/// * **Contrast that survives daylight and darkness.** A dark base with a
///   high-contrast mode one tap away, and colour never used as the only signal
///   - priority always carries a word as well as a colour.
/// * **No decoration that costs a frame.** Animations and gradients are absent
///   on purpose: this screen may be running on a phone at 4% battery.
library;

import 'package:flutter/material.dart';

class RempColors {
  static const Color p1 = Color(0xFFFF4D4D);
  static const Color p2 = Color(0xFFFF9F40);
  static const Color p3 = Color(0xFFFFD93D);
  static const Color p4 = Color(0xFF6FD08C);
  static const Color ok = Color(0xFF4ADE80);
  static const Color warn = Color(0xFFFBBF24);
  static const Color bad = Color(0xFFF87171);
}

/// Minimum height of any primary action. Well above the 48 dp platform
/// guidance, because the platform guidance assumes a calm user.
const double kEmergencyButtonHeight = 84;

ThemeData buildTheme({required bool highContrast, required double textScale}) {
  final scheme = highContrast
      ? const ColorScheme.dark(
          primary: Color(0xFF4DD2FF),
          surface: Colors.black,
          onSurface: Colors.white,
          outline: Colors.white,
        )
      : const ColorScheme.dark(
          primary: Color(0xFF4DA3FF),
          surface: Color(0xFF171D26),
          onSurface: Color(0xFFE7EDF5),
          outline: Color(0xFF2B3644),
        );

  return ThemeData(
    useMaterial3: true,
    colorScheme: scheme,
    scaffoldBackgroundColor: highContrast
        ? Colors.black
        : const Color(0xFF10141A),
    textTheme: Typography.whiteMountainView.apply(fontSizeFactor: textScale),
    filledButtonTheme: FilledButtonThemeData(
      style: FilledButton.styleFrom(
        minimumSize: const Size.fromHeight(kEmergencyButtonHeight),
        textStyle: TextStyle(
          fontSize: 20 * textScale,
          fontWeight: FontWeight.w700,
        ),
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
      ),
    ),
    outlinedButtonTheme: OutlinedButtonThemeData(
      style: OutlinedButton.styleFrom(
        minimumSize: const Size.fromHeight(64),
        side: BorderSide(color: scheme.outline, width: highContrast ? 2 : 1),
        textStyle: TextStyle(fontSize: 18 * textScale),
      ),
    ),
  );
}

Color colorForPriority(int priority) => switch (priority) {
  0 => RempColors.p1,
  1 => RempColors.p2,
  2 => RempColors.p3,
  _ => RempColors.p4,
};
