import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:provider/provider.dart';

import '../config.dart';
import '../models/models.dart';
import '../models/mushaf.dart';
import '../services/audio_service.dart';
import '../state/app_state.dart';
import '../widgets/common.dart';
import '../widgets/mushaf_page.dart';
import 'recite_screens.dart';

class QuranListScreen extends StatefulWidget {
  const QuranListScreen({super.key});

  @override
  State<QuranListScreen> createState() => _QuranListScreenState();
}

class _QuranListScreenState extends State<QuranListScreen> {
  String _query = '';
  late Future<List<SurahMeta>> _future;

  @override
  void initState() {
    super.initState();
    _future = _load();
  }

  Future<List<SurahMeta>> _load() async {
    final state = context.read<AppState>();
    try {
      final list = await state.api.surahs();
      await state.cacheSurahs(list);
      return list;
    } catch (_) {
      final cached = await state.loadCachedSurahs();
      if (cached != null) return cached;
      rethrow;
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('Quran')),
      body: Column(
        children: [
          Padding(
            padding: const EdgeInsets.all(12),
            child: TextField(
              decoration: const InputDecoration(
                hintText: 'Search Surah by name or number',
                prefixIcon: Icon(Icons.search),
                border: OutlineInputBorder(),
              ),
              onChanged: (v) => setState(() => _query = v.toLowerCase()),
            ),
          ),
          Expanded(
            child: FutureBuilder<List<SurahMeta>>(
              future: _future,
              builder: (context, snap) {
                if (snap.connectionState == ConnectionState.waiting) {
                  return const Center(child: CircularProgressIndicator());
                }
                if (snap.hasError) {
                  return Center(
                      child:
                          Text('Could not load the Quran list.\n${snap.error}'));
                }
                final list = snap.data!
                    .where((s) =>
                        s.nameEn.toLowerCase().contains(_query) ||
                        s.nameAr.contains(_query) ||
                        s.number.toString().contains(_query))
                    .toList();
                return ListView.builder(
                  itemCount: list.length,
                  itemBuilder: (context, i) {
                    final s = list[i];
                    return ListTile(
                      leading: CircleAvatar(child: Text('${s.number}')),
                      title: Text(s.nameEn),
                      subtitle: Text('${s.ayahCount} Ayahs'),
                      trailing: Directionality(
                        textDirection: TextDirection.rtl,
                        child: Text(s.nameAr, style: arabicStyle(size: 20)),
                      ),
                      onTap: () => Navigator.of(context).push(MaterialPageRoute(
                        builder: (_) =>
                            SurahDetailScreen(surahNumber: s.number),
                      )),
                    );
                  },
                );
              },
            ),
          ),
        ],
      ),
    );
  }
}

class SurahDetailScreen extends StatefulWidget {
  final int surahNumber;
  final int? initialAyah;
  final Future<MushafBook?> Function()? loadMushaf;
  final AudioService? audio;

  const SurahDetailScreen({
    super.key,
    required this.surahNumber,
    this.initialAyah,
    this.loadMushaf,
    this.audio,
  });

  @override
  State<SurahDetailScreen> createState() => _SurahDetailScreenState();
}

class _SurahDetailScreenState extends State<SurahDetailScreen> {
  late final AudioService _audio = widget.audio ?? AudioService();
  final TransformationController _transform = TransformationController();
  PageController? _pager;
  MushafBook? _mushaf;
  SurahDetail? _detail;
  String? _error;
  bool _loading = true;
  bool _isZoomed = false;
  bool _isPlayingAudio = false;
  bool _isPausedAudio = false;
  int? _playingAyah;
  int _audioSession = 0;
  int? _visiblePage;
  int? _selectedAyah;

  @override
  void initState() {
    super.initState();
    _transform.addListener(_onTransformChanged);
    unawaited(_load());
  }

  void _onTransformChanged() {
    final zoomed = _transform.value.getMaxScaleOnAxis() > 1.05;
    if (zoomed != _isZoomed && mounted) {
      setState(() => _isZoomed = zoomed);
    }
  }

  Future<void> _load() async {
    final state = context.read<AppState>();
    MushafBook? book;
    try {
      book = await (widget.loadMushaf?.call() ?? MushafBook.load());
    } catch (_) {
      book = null;
    }

    final cached = await state.loadCachedSurahDetail(widget.surahNumber);
    if (!mounted) return;

    if (book != null) {
      final first = book.pageForAyah(widget.surahNumber, 1);
      final last = book.lastPage(widget.surahNumber);
      final targetAyah = widget.initialAyah ?? 1;
      final targetPage =
          book.pageForAyah(widget.surahNumber, targetAyah).clamp(first, last);
      setState(() {
        _mushaf = book;
        _detail = cached;
        _visiblePage = targetPage;
        _selectedAyah = widget.initialAyah;
        _pager?.dispose();
        _pager = PageController(initialPage: targetPage - first, keepPage: false);
        _loading = false;
      });
      unawaited(_refreshDetail(state));
      return;
    }

    await _refreshDetail(state, fallback: cached);
  }

  Future<void> _refreshDetail(AppState state, {SurahDetail? fallback}) async {
    SurahDetail? detail = fallback;
    try {
      detail = await state.api.surah(widget.surahNumber);
      await state.cacheSurahDetail(detail);
    } catch (_) {
      detail ??= await state.loadCachedSurahDetail(widget.surahNumber);
    }
    if (!mounted) return;
    setState(() {
      _detail = detail;
      _loading = false;
      if (_mushaf == null && detail == null) {
        _error = 'Could not load this Surah.';
      }
    });
  }

  @override
  void dispose() {
    _audioSession++;
    _transform.removeListener(_onTransformChanged);
    _transform.dispose();
    _audio.dispose();
    _pager?.dispose();
    super.dispose();
  }

  int _totalAyahs(MushafBook book) => book.surahs[widget.surahNumber - 1].ayahs;

  int _activeAyahOnPage(MushafPage page) {
    final onPage = page.tokens
        .where((t) => t.surah == widget.surahNumber && !t.isEnding)
        .map((t) => t.ayah)
        .toSet();
    if (_selectedAyah != null && onPage.contains(_selectedAyah)) {
      return _selectedAyah!;
    }
    return onPage.isEmpty ? 1 : onPage.reduce(math.min);
  }

  void _jumpToAyah(MushafBook book, int ayah, {bool stopAudio = true}) {
    if (stopAudio && (_isPlayingAudio || _isPausedAudio)) {
      _stopAudio();
    }
    final first = book.pageForAyah(widget.surahNumber, 1);
    final last = book.lastPage(widget.surahNumber);
    final targetPage =
        book.pageForAyah(widget.surahNumber, ayah).clamp(first, last);
    if (_visiblePage != targetPage && _pager?.hasClients == true) {
      _transform.value = Matrix4.identity();
      _pager!.jumpToPage(targetPage - first);
    }
    setState(() {
      _visiblePage = targetPage;
      _selectedAyah = ayah;
    });
  }

  void _stopAudio() {
    _audioSession++;
    if (_isPlayingAudio || _isPausedAudio || _playingAyah != null) {
      setState(() {
        _isPlayingAudio = false;
        _isPausedAudio = false;
        _playingAyah = null;
      });
    }
    unawaited(_audio.stopPlayback());
  }

  Future<void> _togglePlayback(MushafBook book, int startAyah) async {
    if (_isPlayingAudio) {
      _audioSession++;
      setState(() {
        _isPlayingAudio = false;
        _isPausedAudio = true;
      });
      await _audio.pausePlayback();
      return;
    }

    final session = ++_audioSession;
    final resumeCurrent = _isPausedAudio && _playingAyah == startAyah;
    final total = _totalAyahs(book);
    setState(() {
      _isPlayingAudio = true;
      _isPausedAudio = false;
      _playingAyah = startAyah;
      _selectedAyah = startAyah;
    });

    try {
      var nextAyah = startAyah;
      if (resumeCurrent) {
        final finished = await _audio.resumePlaybackUntilComplete();
        if (!mounted || session != _audioSession || !_isPlayingAudio) return;
        if (!finished) {
          setState(() => _isPlayingAudio = false);
          return;
        }
        nextAyah = startAyah + 1;
      }

      for (var ayah = nextAyah; ayah <= total; ayah++) {
        if (!mounted || session != _audioSession || !_isPlayingAudio) return;
        _jumpToAyah(book, ayah, stopAudio: false);
        setState(() => _playingAyah = ayah);
        final finished = await _audio.playUrlUntilComplete(
          AppConfig.ayahAudioUrl(widget.surahNumber, ayah),
        );
        if (!mounted || session != _audioSession || !_isPlayingAudio) return;
        if (!finished) break;
      }

      if (mounted && session == _audioSession) {
        setState(() {
          _isPlayingAudio = false;
          _isPausedAudio = false;
          _playingAyah = null;
        });
      }
    } catch (_) {
      if (mounted && session == _audioSession) {
        setState(() {
          _isPlayingAudio = false;
          _isPausedAudio = false;
          _playingAyah = null;
        });
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Could not play recitation audio.')),
        );
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final book = _mushaf;
    final detail = _detail;
    final surahTitle = detail?.nameEn ??
        (book != null
            ? 'Surah ${widget.surahNumber} · ${book.surahs[widget.surahNumber - 1].name}'
            : 'Surah ${widget.surahNumber}');

    return Scaffold(
      appBar: AppBar(
        toolbarHeight: 48,
        title: Text(surahTitle),
      ),
      body: _loading
          ? const Center(child: CircularProgressIndicator())
          : _error != null
              ? Center(child: Text(_error!))
              : book != null
                  ? _mushafReader(book)
                  : _fallbackReadingView(detail!),
    );
  }

  Widget _mushafReader(MushafBook book) {
    final first = book.pageForAyah(widget.surahNumber, 1);
    final last = book.lastPage(widget.surahNumber);
    final shown = (_visiblePage ?? first).clamp(first, last);
    final sheet = book.page(shown);
    final activeAyah = _activeAyahOnPage(sheet);
    final totalAyahs = _totalAyahs(book);
    final state = context.read<AppState>();

    return Column(
      children: [
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
          child: Row(
            children: [
              IconButton(
                tooltip: 'Previous printed page',
                visualDensity: VisualDensity.compact,
                onPressed: shown == first
                    ? null
                    : () {
                        _transform.value = Matrix4.identity();
                        _pager?.previousPage(
                          duration: const Duration(milliseconds: 180),
                          curve: Curves.easeOut,
                        );
                      },
                icon: const Icon(Icons.chevron_right),
              ),
              Expanded(
                child: Text(
                  'Page $shown · Juz ${sheet.juz}',
                  key: const Key('surah-mushaf-page'),
                  textAlign: TextAlign.center,
                  style: Theme.of(context).textTheme.labelLarge,
                ),
              ),
              IconButton(
                tooltip: 'Next printed page',
                visualDensity: VisualDensity.compact,
                onPressed: shown == last
                    ? null
                    : () {
                        _transform.value = Matrix4.identity();
                        _pager?.nextPage(
                          duration: const Duration(milliseconds: 180),
                          curve: Curves.easeOut,
                        );
                      },
                icon: const Icon(Icons.chevron_left),
              ),
              const SizedBox(width: 4),
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 10),
                decoration: BoxDecoration(
                  color: Theme.of(context).colorScheme.surfaceContainerLow,
                  borderRadius: BorderRadius.circular(20),
                  border: Border.all(
                    color: Theme.of(context).colorScheme.outlineVariant,
                  ),
                ),
                child: DropdownButtonHideUnderline(
                  child: DropdownButton<int>(
                    key: const Key('surah-ayah-dropdown'),
                    isDense: true,
                    value: activeAyah.clamp(1, totalAyahs),
                    items: [
                      for (var a = 1; a <= totalAyahs; a++)
                        DropdownMenuItem(
                          value: a,
                          child: Text(
                            'Ayah $a',
                            style: Theme.of(context).textTheme.labelMedium,
                          ),
                        ),
                    ],
                    onChanged: (value) {
                      if (value != null) _jumpToAyah(book, value);
                    },
                  ),
                ),
              ),
            ],
          ),
        ),
        Expanded(
          child: ColoredBox(
            color: Colors.white,
            child: Directionality(
              textDirection: TextDirection.rtl,
              child: PageView.builder(
                controller: _pager,
                physics:
                    _isZoomed ? const NeverScrollableScrollPhysics() : null,
                itemCount: last - first + 1,
                onPageChanged: (index) {
                  final next = first + index;
                  _transform.value = Matrix4.identity();
                  if (_visiblePage != next) {
                    setState(() {
                      _visiblePage = next;
                      if (_isPlayingAudio) {
                        // Audio loop updates _selectedAyah itself.
                      } else {
                        _selectedAyah = null;
                      }
                    });
                  }
                },
                itemBuilder: (context, index) {
                  final page = book.page(first + index);
                  return LayoutBuilder(
                    builder: (context, constraints) {
                      final width = math.min(600.0, constraints.maxWidth);
                      return InteractiveViewer(
                        transformationController: _transform,
                        minScale: 1.0,
                        maxScale: 3.0,
                        panEnabled: _isZoomed,
                        scaleEnabled: true,
                        onInteractionEnd: (_) {
                          if (_transform.value.getMaxScaleOnAxis() < 1.04) {
                            _transform.value = Matrix4.identity();
                          }
                        },
                        child: Center(
                          child: SizedBox(
                            width: width,
                            child: SingleChildScrollView(
                              primary: false,
                              physics: _isZoomed
                                  ? const NeverScrollableScrollPhysics()
                                  : null,
                              child: MushafSheet(
                                key: ValueKey(
                                    'surah-mushaf-sheet-${page.number}'),
                                book: book,
                                page: page,
                                hideCatchword: false,
                                wordBuilder: _buildToken,
                              ),
                            ),
                          ),
                        ),
                      );
                    },
                  );
                },
              ),
            ),
          ),
        ),
        SafeArea(
          top: false,
          child: Container(
            padding: const EdgeInsets.fromLTRB(12, 6, 12, 8),
            decoration: BoxDecoration(
              color: Theme.of(context).colorScheme.surface,
              border: Border(
                top: BorderSide(
                  color: Theme.of(context).colorScheme.outlineVariant,
                ),
              ),
            ),
            child: Row(
              children: [
                Expanded(
                  child: Text(
                    'Surah ${widget.surahNumber}, Ayah $activeAyah',
                    style: Theme.of(context).textTheme.bodyMedium,
                  ),
                ),
                IconButton(
                  key: const Key('surah-audio-toggle'),
                  icon: Icon(_isPlayingAudio
                      ? Icons.pause_circle_outline
                      : Icons.play_circle_outline),
                  tooltip: _isPlayingAudio ? 'Pause' : 'Listen',
                  onPressed: () => _togglePlayback(book, activeAyah),
                ),
                IconButton(
                  icon: const Icon(Icons.bookmark_add_outlined),
                  tooltip: 'Save as my reading position',
                  onPressed: () async {
                    final messenger = ScaffoldMessenger.of(context);
                    await state.api
                        .setReadingPosition(widget.surahNumber, activeAyah);
                    await state.refreshUser();
                    messenger.showSnackBar(const SnackBar(
                        content: Text('Reading position saved')));
                  },
                ),
                const SizedBox(width: 4),
                FilledButton.icon(
                  icon: const Icon(Icons.mic, size: 18),
                  label: const Text('Recite'),
                  onPressed: () {
                    _stopAudio();
                    Navigator.of(context).push(MaterialPageRoute(
                      builder: (_) => ReciteScreen(
                        initialSurah: widget.surahNumber,
                        initialAyah: activeAyah,
                      ),
                    ));
                  },
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildToken(MushafToken token, double size) {
    if (token.isEnding) {
      final number =
          token.text.isEmpty ? '' : mushafDigits(int.parse(token.text));
      return Semantics(
        label:
            number.isEmpty ? 'Bismillah rosette' : 'Printed ayah ${token.text}',
        excludeSemantics: true,
        child: MushafEnding(label: number, size: size, stop: token.stop),
      );
    }
    final inSurah = token.surah == widget.surahNumber;
    final selected = inSurah && _selectedAyah == token.ayah;
    return GestureDetector(
      behavior: HitTestBehavior.opaque,
      onTap: !inSurah
          ? null
          : () {
              if (_isPlayingAudio || _isPausedAudio) _stopAudio();
              setState(() => _selectedAyah = token.ayah);
            },
      child: DecoratedBox(
        decoration: BoxDecoration(
          color: selected ? const Color(0xFFCCF2D9) : null,
          borderRadius: BorderRadius.circular(3),
        ),
        child: Center(
          child: RichText(
            textDirection: TextDirection.rtl,
            text: mushafWordSpan(token, size, mushafInk),
            overflow: TextOverflow.visible,
            maxLines: 1,
          ),
        ),
      ),
    );
  }

  Widget _fallbackReadingView(SurahDetail d) {
    return SingleChildScrollView(
      padding: const EdgeInsets.all(16),
      child: Directionality(
        textDirection: TextDirection.rtl,
        child: RichText(
          text: TextSpan(
            style: arabicStyle(size: 26),
            children: [
              for (final a in d.ayahs)
                TextSpan(children: [
                  TextSpan(text: '${a.text} '),
                  TextSpan(
                    text: '﴿${a.ayah}﴾ ',
                    style:
                        TextStyle(color: Colors.green.shade700, fontSize: 22),
                  ),
                ]),
            ],
          ),
        ),
      ),
    );
  }
}
