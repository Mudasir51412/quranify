import 'package:flutter/material.dart';
import 'package:provider/provider.dart';

import '../models/models.dart';
import '../services/api_client.dart';
import '../state/app_state.dart';
import '../widgets/common.dart';

class ProfileScreen extends StatefulWidget {
  const ProfileScreen({super.key});

  @override
  State<ProfileScreen> createState() => _ProfileScreenState();
}

class _ProfileScreenState extends State<ProfileScreen> {
  late TextEditingController _apiUrl;
  late TextEditingController _name;
  bool _saving = false;
  bool _savingDifficulty = false;

  @override
  void initState() {
    super.initState();
    final state = context.read<AppState>();
    _apiUrl = TextEditingController(text: state.api.baseUrl);
    _name = TextEditingController(text: state.user?.name ?? '');
  }

  @override
  void dispose() {
    _apiUrl.dispose();
    _name.dispose();
    super.dispose();
  }

  Future<void> _patch(Map<String, dynamic> patch) async {
    final state = context.read<AppState>();
    setState(() => _saving = true);
    try {
      state.setUser(await state.api.patchMe(patch));
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(e.message)));
      }
    } finally {
      if (mounted) setState(() => _saving = false);
    }
  }

  Future<void> _setDifficulty(int level) async {
    final target = RecitationDifficulty.clamp(level);
    final state = context.read<AppState>();
    if (state.recitationDifficulty == target) return;
    setState(() => _savingDifficulty = true);
    try {
      await state.setRecitationDifficulty(target);
    } catch (_) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
              content: Text('Could not save recitation level.')),
        );
      }
    } finally {
      if (mounted) setState(() => _savingDifficulty = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final state = context.watch<AppState>();
    final user = state.user;
    if (user == null) {
      return const Scaffold(body: Center(child: Text('Not signed in')));
    }
    return Scaffold(
      appBar: AppBar(title: const Text('Profile')),
      body: ListView(
        children: [
          const SizedBox(height: 16),
          Center(
            child: Column(
              children: [
                const CircleAvatar(
                    radius: 36, child: Icon(Icons.person, size: 36)),
                const SizedBox(height: 8),
                Text(user.name.isEmpty ? 'Quranify User' : user.name,
                    style: Theme.of(context).textTheme.titleLarge),
                Text(user.email, style: const TextStyle(color: Colors.grey)),
              ],
            ),
          ),
          SectionCard(
            title: 'Settings',
            child: Column(
              children: [
                TextField(
                  controller: _name,
                  decoration: const InputDecoration(labelText: 'Name'),
                  onSubmitted: (v) => _patch({'name': v.trim()}),
                ),
                const SizedBox(height: 12),
                Row(
                  children: [
                    const Expanded(child: Text('Learning mode')),
                    SegmentedButton<String>(
                      segments: const [
                        ButtonSegment(value: 'normal', label: Text('Normal')),
                        ButtonSegment(value: 'hafiz', label: Text('Hafiz')),
                      ],
                      selected: {user.mode},
                      onSelectionChanged:
                          _saving ? null : (s) => _patch({'mode': s.first}),
                    ),
                  ],
                ),
                const SizedBox(height: 12),
                Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Row(
                      children: [
                        const Expanded(child: Text('Recitation level')),
                        Container(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 10, vertical: 4),
                          decoration: BoxDecoration(
                            color: Theme.of(context)
                                .colorScheme
                                .primaryContainer,
                            borderRadius: BorderRadius.circular(12),
                          ),
                          child: Text(
                            RecitationDifficulty.label(
                                state.recitationDifficulty),
                            style: Theme.of(context)
                                .textTheme
                                .labelMedium
                                ?.copyWith(
                                  fontWeight: FontWeight.w600,
                                  color: Theme.of(context)
                                      .colorScheme
                                      .onPrimaryContainer,
                                ),
                          ),
                        ),
                      ],
                    ),
                    Row(
                      children: [
                        IconButton(
                          key: const Key('recitation-difficulty-decrease'),
                          tooltip: 'Decrease level',
                          onPressed: _savingDifficulty ||
                                  state.recitationDifficulty <=
                                      RecitationDifficulty.minLevel
                              ? null
                              : () => _setDifficulty(
                                  state.recitationDifficulty - 1),
                          icon: const Icon(Icons.remove_circle_outline),
                        ),
                        Expanded(
                          child: Slider(
                            key: const Key('recitation-difficulty'),
                            value: state.recitationDifficulty.toDouble(),
                            min: RecitationDifficulty.minLevel.toDouble(),
                            max: RecitationDifficulty.maxLevel.toDouble(),
                            divisions: RecitationDifficulty.maxLevel -
                                RecitationDifficulty.minLevel,
                            label: '${state.recitationDifficulty}',
                            onChanged: _savingDifficulty
                                ? null
                                : (v) => _setDifficulty(v.round()),
                          ),
                        ),
                        IconButton(
                          key: const Key('recitation-difficulty-increase'),
                          tooltip: 'Increase level',
                          onPressed: _savingDifficulty ||
                                  state.recitationDifficulty >=
                                      RecitationDifficulty.maxLevel
                              ? null
                              : () => _setDifficulty(
                                  state.recitationDifficulty + 1),
                          icon: const Icon(Icons.add_circle_outline),
                        ),
                      ],
                    ),
                    Text(
                      '${RecitationDifficulty.description(state.recitationDifficulty)} '
                      '(1 = Most forgiving · 10 = Strictest. Applies to new Normal and Hifz sessions.)',
                      style: Theme.of(context).textTheme.bodySmall?.copyWith(
                            color: Theme.of(context)
                                .colorScheme
                                .onSurfaceVariant,
                          ),
                    ),
                  ],
                ),
                SwitchListTile(
                  title: const Text('Daily reminder notifications'),
                  subtitle: const Text('Ayah & Hadith of the day reminder'),
                  value: user.notificationsEnabled,
                  onChanged: _saving
                      ? null
                      : (v) => _patch({'notifications_enabled': v}),
                ),
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  leading: const Icon(Icons.bookmark),
                  title: const Text('Reading position'),
                  subtitle: Text(user.lastSurah == null
                      ? 'Not set yet — save one from any Surah page'
                      : 'Surah ${user.lastSurah}, Ayah ${user.lastAyah}'),
                ),
              ],
            ),
          ),
          SectionCard(
            title: 'Connection',
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                TextField(
                  controller: _apiUrl,
                  decoration: const InputDecoration(
                    labelText: 'API URL',
                    helperText:
                        'Emulator: http://10.0.2.2:8000 · Phone on same Wi-Fi: your PC\'s LAN IP',
                  ),
                ),
                const SizedBox(height: 8),
                FilledButton.tonal(
                  onPressed: () async {
                    final messenger = ScaffoldMessenger.of(context);
                    await state.setApiUrl(_apiUrl.text);
                    await state.refreshUser();
                    messenger.showSnackBar(
                        const SnackBar(content: Text('API URL saved')));
                  },
                  child: const Text('Save API URL'),
                ),
              ],
            ),
          ),
          const SectionCard(
            title: 'Offline availability',
            child: Text(
              'Quran text you open is saved on this device and stays readable '
              'without internet. Your reading position and profile are stored '
              'locally too. Recitation analysis needs a connection to the '
              'server in this version — an on-device model is planned.',
            ),
          ),
          Padding(
            padding: const EdgeInsets.all(16),
            child: OutlinedButton.icon(
              icon: const Icon(Icons.logout),
              label: const Text('Sign Out'),
              onPressed: () => state.logout(),
            ),
          ),
        ],
      ),
    );
  }
}
