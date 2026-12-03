import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';

import '../platform/native_bridge.dart';

/// 「书源标记」：记住哪些源不好用。
///
/// - 全局标记：`marks[sourceUrl]`，换源时提醒；
/// - **按书屏蔽**：`books[bookId][sourceUrl]`，下次给这本书换源时直接不出现。
class SourceMarkStore extends ChangeNotifier {
  SourceMarkStore._({AppDirs? dirs}) : _dirsOverride = dirs;

  static final SourceMarkStore instance = SourceMarkStore._();

  /// 测试用：指定目录，避免走平台通道。
  @visibleForTesting
  factory SourceMarkStore.test(AppDirs dirs) => SourceMarkStore._(dirs: dirs);

  final AppDirs? _dirsOverride;

  final Map<String, String> marks = <String, String>{};

  /// bookId -> (sourceUrl -> note)
  final Map<String, Map<String, String>> books =
      <String, Map<String, String>>{};

  bool _loaded = false;
  Future<void>? _loading;

  Future<File> _file() async {
    final dirs = _dirsOverride ?? await NativeBridge.appDirs();
    return File('${dirs.files}/source_marks.json');
  }

  Future<void> ensureLoaded() async {
    if (_loaded) return;
    _loading ??= _load();
    await _loading;
    _loaded = true;
  }

  Future<void> _load() async {
    try {
      final f = await _file();
      if (!await f.exists()) return;
      final data = jsonDecode(await f.readAsString());
      if (data is Map) {
        if (data['marks'] is Map || data['books'] is Map) {
          final m = data['marks'];
          if (m is Map) {
            marks
              ..clear()
              ..addAll(m.map((k, v) => MapEntry(k.toString(), v.toString())));
          }
          final b = data['books'];
          if (b is Map) {
            books.clear();
            b.forEach((k, v) {
              if (v is Map) {
                books[k.toString()] = {
                  for (final e in v.entries)
                    e.key.toString(): e.value.toString(),
                };
              }
            });
          }
        } else {
          // 旧格式：直接是 url -> note
          marks
            ..clear()
            ..addAll(data.map((k, v) => MapEntry(k.toString(), v.toString())));
        }
        notifyListeners();
      }
    } catch (_) {}
  }

  Future<void> _save() async {
    try {
      final f = await _file();
      await f.parent.create(recursive: true);
      await f.writeAsString(
        jsonEncode({'marks': marks, 'books': books}),
        flush: true,
      );
    } catch (_) {}
  }

  bool isMarked(String sourceUrl) => marks.containsKey(sourceUrl);

  String noteOf(String sourceUrl) => marks[sourceUrl] ?? '';

  /// 这本书是否屏蔽了这个源。
  bool isBlockedForBook(String bookId, String sourceUrl) =>
      books[bookId]?.containsKey(sourceUrl) ?? false;

  Future<void> mark(String sourceUrl, String note) async {
    if (sourceUrl.trim().isEmpty) return;
    marks[sourceUrl] = note.trim();
    notifyListeners();
    await _save();
  }

  Future<void> unmark(String sourceUrl) async {
    if (marks.remove(sourceUrl) == null) return;
    notifyListeners();
    await _save();
  }

  /// 只对这本书屏蔽该源（换源列表里不再出现）。
  Future<void> blockForBook(
    String bookId,
    String sourceUrl,
    String note,
  ) async {
    if (bookId.isEmpty || sourceUrl.trim().isEmpty) return;
    books.putIfAbsent(bookId, () => {})[sourceUrl] = note.trim();
    notifyListeners();
    await _save();
  }

  Future<void> unblockForBook(String bookId, String sourceUrl) async {
    final m = books[bookId];
    if (m == null || m.remove(sourceUrl) == null) return;
    if (m.isEmpty) books.remove(bookId);
    notifyListeners();
    await _save();
  }
}
