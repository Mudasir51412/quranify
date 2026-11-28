import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:quranify/main.dart';
import 'package:quranify/models/models.dart';
import 'package:quranify/models/mushaf.dart';
import 'package:quranify/screens/home_screen.dart';
import 'package:quranify/screens/quran_screens.dart';
import 'package:quranify/services/api_client.dart';
import 'package:quranify/services/audio_service.dart';
import 'package:quranify/state/app_state.dart';
import 'package:quranify/widgets/mushaf_page.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _FakeAudio extends AudioService {
  final playedUrls = <String>[];
  Completer<bool>? current;
  bool paused = false;

  @override
  Future<bool> playUrlUntilComplete(String url) {
    playedUrls.add(url);
    current = Completer<bool>();
    return current!.future;
  }

  @override
  Future<bool> resumePlaybackUntilComplete() {
    paused = false;
    current = Completer<bool>();
    return current!.future;
  }

  @override
  Future<void> pausePlayback() async {
    paused = true;
    if (current != null && !current!.isCompleted) {
      current!.complete(false);
    }
  }

  @override
  Future<void> stopPlayback() async {
    if (current != null && !current!.isCompleted) {
      current!.complete(false);
    }
  }

  @override
  void dispose() {
    if (current != null && !current!.isCompleted) {
      current!.complete(false);
    }
  }
}

class _FakeHomeApi extends ApiClient {
  _FakeHomeApi() : super(baseUrl: 'http://unused', token: 'tok');

  @override
  Future<UserProfile> me() async => const UserProfile(
        id: 1,
        email: 'a@b.com',
        name: 'Tester',
        mode: 'normal',
        notificationsEnabled: true,
        lastSurah: 2,
        lastAyah: 142,
      );

  @override
  Future<Map<String, dynamic>> home() async => {
        'daily': {
          'ayah': {'surah': 1, 'ayah': 1, 'text': '...', 'theme': 'Mercy'},
          'hadith': {'text': 'Best among you...', 'source': 'Bukhari'},
        },
        'streak': {'current_streak': 1},
        'gamification': {
          'level': 1,
          'points': 10,
          'next_level_at': 100,
          'points_to_next_level': 90,
          'badges_earned': 0,
        },
        'continue_reading': {
          'surah': 2,
          'ayah': 142,
          'text': 'سَيَقُولُ السُّفَهَاءُ',
        },
      };
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late MushafBook book;

  setUpAll(() async {
    book = MushafBook.fromJson(
      jsonDecode(File('assets/mushaf/taj13.json').readAsStringSync())
          as Map<String, dynamic>,
    );
    final font = FontLoader('IndoPak')
      ..addFont(File('assets/fonts/DigitalKhattIndoPak.otf')
          .readAsBytes()
          .then(ByteData.sublistView));
    await font.load();
  });

  testWidgets(
      'SurahDetailScreen: Mushaf view, Ayah dropdown, pinch zoom, continuous audio, no eye/zoom icons',
      (tester) async {
    SharedPreferences.setMockInitialValues({});
    final state = AppState(api: ApiClient(baseUrl: 'http://unused'));
    final audio = _FakeAudio();

    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: MaterialApp(
          home: SurahDetailScreen(
            surahNumber: 2,
            initialAyah: 142,
            loadMushaf: () async => book,
            audio: audio,
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();

    // Opens directly to exact Ayah 142's Mushaf page (Page 29)
    expect(find.byType(MushafSheet), findsOneWidget);
    expect(find.text('Page 29 · Juz 2'), findsOneWidget);
    expect(find.text('Surah 2, Ayah 142'), findsOneWidget);
    expect(find.byIcon(Icons.visibility_off_outlined), findsNothing);
    expect(find.byIcon(Icons.zoom_in), findsNothing);
    expect(find.byType(InteractiveViewer), findsOneWidget);

    // Select Ayah 145 via top dropdown -> jumps to Page 30
    await tester.tap(find.byKey(const Key('surah-ayah-dropdown')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Ayah 145').last);
    await tester.pumpAndSettle();
    expect(find.text('Page 30 · Juz 2'), findsOneWidget);
    expect(find.text('Surah 2, Ayah 145'), findsOneWidget);

    // Continuous playback advances from Ayah 145 -> Ayah 146 until Pause is tapped
    await tester.tap(find.byKey(const Key('surah-audio-toggle')));
    await tester.pump();
    expect(find.byIcon(Icons.pause_circle_outline), findsOneWidget);
    expect(audio.playedUrls.last, endsWith('002145.mp3'));

    audio.current!.complete(true);
    await tester.pumpAndSettle();
    expect(audio.playedUrls.last, endsWith('002146.mp3'));
    expect(find.text('Surah 2, Ayah 146'), findsOneWidget);

    await tester.tap(find.byKey(const Key('surah-audio-toggle')));
    await tester.pumpAndSettle();
    expect(audio.paused, isTrue);
    expect(find.byIcon(Icons.play_circle_outline), findsOneWidget);
  });

  testWidgets('HomeScreen Continue Reading passes both surah and exact ayah',
      (tester) async {
    SharedPreferences.setMockInitialValues({'token': 'tok'});
    final state = AppState(api: _FakeHomeApi());
    await state.load();

    int? openedSurah;
    int? openedAyah;
    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: MaterialApp(
          home: HomeScreen(
            onOpenSurah: (s, {ayah}) {
              openedSurah = s;
              openedAyah = ayah;
            },
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();

    await tester.tap(find.text('Surah 2, Ayah 142'));
    await tester.pump();
    expect(openedSurah, 2);
    expect(openedAyah, 142);
  });

  testWidgets('MainShell bottom bar removes Recite tab (4 tabs total)',
      (tester) async {
    SharedPreferences.setMockInitialValues({'token': 'tok'});
    final state = AppState(api: _FakeHomeApi());
    await state.load();

    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: const MaterialApp(home: MainShell()),
      ),
    );
    await tester.pump();

    expect(find.byType(NavigationDestination), findsNWidgets(4));
    expect(find.text('Home'), findsOneWidget);
    expect(find.text('Quran'), findsOneWidget);
    expect(find.text('Progress'), findsOneWidget);
    expect(find.text('Profile'), findsOneWidget);
    expect(find.text('Recite'), findsNothing);
  });
}
