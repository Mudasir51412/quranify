import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:quranify/models/models.dart';
import 'package:quranify/screens/profile_screen.dart';
import 'package:quranify/state/app_state.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  testWidgets('Profile Settings offers and persists recitation level 1..10',
      (tester) async {
    SharedPreferences.setMockInitialValues({});
    final state = AppState();
    await state.load();
    expect(state.recitationDifficulty, 5);
    state.setUser(const UserProfile(
      id: 1,
      email: 'reciter@example.test',
      name: 'Reciter',
      mode: 'normal',
      notificationsEnabled: false,
    ));
    await tester.pumpWidget(ChangeNotifierProvider.value(
      value: state,
      child: const MaterialApp(home: ProfileScreen()),
    ));
    final slider = find.byKey(const Key('recitation-difficulty'));
    await tester.ensureVisible(slider);
    expect(find.text('Settings'), findsOneWidget);
    expect(find.text('Level 5 · Balanced'), findsOneWidget);
    expect(tester.widget<Slider>(slider).value, 5.0);

    final inc = find.byKey(const Key('recitation-difficulty-increase'));
    await tester.ensureVisible(inc);
    await tester.tap(inc);
    await tester.pumpAndSettle();
    expect(state.recitationDifficulty, 6);
    expect(find.text('Level 6 · Balanced'), findsOneWidget);
    expect(state.user!.mode, 'normal');
    expect(
        (await SharedPreferences.getInstance())
            .getInt('recitation_difficulty'),
        6);

    final reloaded = AppState();
    await reloaded.load();
    expect(reloaded.recitationDifficulty, 6);
  });

  test('invalid saved recitation difficulty falls back to Level 5', () async {
    SharedPreferences.setMockInitialValues({'recitation_difficulty': 123});
    final state = AppState();
    await state.load();
    expect(state.recitationDifficulty, 5);
  });

  test('legacy named difficulties migrate to numeric levels', () async {
    for (final entry in {'beginner': 3, 'intermediate': 6, 'expert': 10}.entries) {
      SharedPreferences.setMockInitialValues(
          {'recitation_difficulty': entry.key});
      final state = AppState();
      await state.load();
      expect(state.recitationDifficulty, entry.value);
    }
  });
}
