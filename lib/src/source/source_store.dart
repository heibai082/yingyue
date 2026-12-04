// 书源仓库：导入 / 导出 / 持久化（JSON 文件）/ 启用状态管理。
//
// 持久化位置：App files 目录下的 book_sources.json
// 结构：{"version": 1, "sources": [ {...书源JSON...} ]}
import 'dart:async';
import 'dart:convert';
import 'dart:io';

import '../data/persistence.dart';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart' show rootBundle;

import '../platform/native_bridge.dart';
import 'models.dart';

/// 导入结果统计。
class SourceImportReport {
  const SourceImportReport({
    this.added = 0,
    this.updated = 0,
    this.invalid = 0,
    this.blocked = 0,
    this.error,
  });

  final int added;
  final int updated;
  final int invalid;

  /// 今天刚被删掉过、所以没有再加回来的条目数。
  final int blocked;

  final String? error;

  bool get hasAny => added + updated > 0;

  String get summary {
    if (error != null) return error!;
    final parts = <String>[
      if (added > 0) '新增 $added 个',
      if (updated > 0) '更新 $updated 个',
      if (invalid > 0) '跳过 $invalid 个无效条目',
      if (blocked > 0) '跳过 $blocked 个今天删过的',
    ];
    return parts.isEmpty ? '没有可导入的书源' : parts.join('，');
  }
}

/// 书源仓库（可监听，UI 依赖它刷新）。
class SourceStore extends ChangeNotifier with ReliablePersistence {
  SourceStore({
    this._dirsOverride,
    List<BookSource>? initial,
    DateTime Function()? clock,
  }) : _clock = clock ?? DateTime.now {
    if (initial != null) _sources.addAll(initial);
  }

  /// 进程内共享实例（在线书籍内容读取器按 bookSourceUrl 查找书源时使用）。
  static SourceStore? shared;

  final AppDirs? _dirsOverride;
  final List<BookSource> _sources = [];

  /// 「今天删过」的书源：url -> 删除时间（毫秒）。
  ///
  /// 为什么要记：书源体检一天能删掉上百个死源，紧接着点「同步源仓库」时，
  /// 合集里那些刚被删掉的源又会被原样加回来，等于白删。
  final Map<String, int> _deletedAt = {};

  /// 可注入的时钟（测试用；正常运行就是 DateTime.now）。
  final DateTime Function() _clock;

  AppDirs? _dirs;
  File? _file;
  Timer? _saveTimer;

  List<BookSource> get sources => List.unmodifiable(_sources);

  int get enabledCount => _sources.where((s) => s.enabled).length;

  bool get isEmpty => _sources.isEmpty;

  /// 今天删掉的书源数量（给界面提示用）。
  int get deletedTodayCount {
    final now = _clock();
    return _deletedAt.keys.where((u) => isDeletedToday(u, now)).length;
  }

  /// 这个源今天是否被删过（被删过的不会被「同步源仓库」加回来）。
  bool isDeletedToday(String url, [DateTime? now]) {
    final at = _deletedAt[url];
    if (at == null) return false;
    final then = DateTime.fromMillisecondsSinceEpoch(at);
    final n = now ?? _clock();
    return then.year == n.year && then.month == n.month && then.day == n.day;
  }

  BookSource? byUrl(String url) {
    for (final s in _sources) {
      if (s.bookSourceUrl == url) return s;
    }
    return null;
  }

  List<BookSource> get enabled =>
      _sources.where((s) => s.enabled).toList(growable: false);

  // ---------- 加载 / 保存 ----------

  Future<void> load() async {
    _dirs = _dirsOverride ?? await NativeBridge.appDirs();
    _file = File('${_dirs!.files}/book_sources.json');
    try {
      if (await _file!.exists()) {
        final data = await readJson(_file!);
        if (data is Map && data['sources'] is List) {
          for (final item in data['sources'] as List) {
            try {
              final s = BookSource.fromJson(item);
              if (s.bookSourceUrl.isNotEmpty) _sources.add(s);
            } catch (_) {
              // 跳过坏条目
            }
          }
        }
        // 「今天删过」的记录：只留最近 7 天，别让文件无限膨胀
        final deleted = data is Map ? data['deletedAt'] : null;
        if (deleted is Map) {
          final cutoff = _clock()
              .subtract(const Duration(days: 7))
              .millisecondsSinceEpoch;
          deleted.forEach((k, v) {
            final at = v is num ? v.toInt() : int.tryParse('$v') ?? 0;
            if (at > cutoff) _deletedAt['$k'] = at;
          });
        }
      }
    } catch (_) {
      // 读取失败时以空列表启动
    }
    notifyListeners();
  }

  // ---------- 变更 ----------

  /// 批量导入；同一 bookSourceUrl 视为更新（保留原启用状态）。
  ({int added, int updated}) addAll(List<BookSource> items) {
    final r = addAllDetailed(items);
    return (added: r.added, updated: r.updated);
  }

  /// 同 [addAll]，但把「这次真正新增的条目」也返回（给「本次新增了哪些源」用）。
  ///
  /// 默认会跳过「今天刚被删掉」的源（[ignoreDeleted] = true 时不跳，撤销删除用）。
  ({int added, int updated, List<BookSource> addedSources, int blocked})
  addAllDetailed(List<BookSource> items, {bool ignoreDeleted = false}) {
    var added = 0;
    var updated = 0;
    var blocked = 0;
    final addedSources = <BookSource>[];
    final now = _clock();
    for (final s in items) {
      // 今天刚删掉的（体检清理 / 手动删）不要被「同步源仓库」原样加回来
      if (!ignoreDeleted && isDeletedToday(s.bookSourceUrl, now)) {
        blocked++;
        continue;
      }
      final i = _sources.indexWhere((x) => x.bookSourceUrl == s.bookSourceUrl);
      if (i >= 0) {
        // 保留用户当前的启用状态，以及体检出来的健康数据
        // （合集里来的 JSON 不带 healthFailCount，直接覆盖会把失败计数清零，
        //  等于「每同步一次死源就又活过来」）
        final existing = _sources[i];
        // 体检数据「谁更新信谁」：
        // - 合集 JSON 不带 health（checkedAt = 0）→ 保留本地已有结果，
        //   否则每同步一次就失败计数清零，死源又活过来（0.16 修过这个坑）；
        // - NAS 每天跑体检，下发的 healthCheckedAt 更晚 → 采用服务端的结论，
        //   否则「连续失败 2 次」永远传不回手机。
        final remoteNewer = s.healthCheckedAt > existing.healthCheckedAt;
        _sources[i] = s.copyWith(
          enabled: existing.enabled,
          healthFailCount: remoteNewer
              ? s.healthFailCount
              : existing.healthFailCount,
          healthCheckedAt: remoteNewer
              ? s.healthCheckedAt
              : existing.healthCheckedAt,
          healthError: remoteNewer ? s.healthError : existing.healthError,
          clearHealthError: remoteNewer
              ? s.healthError == null
              : existing.healthError == null,
        );
        updated++;
      } else {
        _sources.add(s);
        addedSources.add(s);
        added++;
      }
    }
    if (added + updated > 0) {
      _saveSoon();
      notifyListeners();
    }
    return (
      added: added,
      updated: updated,
      addedSources: addedSources,
      blocked: blocked,
    );
  }

  /// 撤销删除：先清掉「今天删过」的记录，再把书源加回来。
  int restoreSources(List<BookSource> items) {
    if (items.isEmpty) return 0;
    for (final s in items) {
      _deletedAt.remove(s.bookSourceUrl);
    }
    final r = addAllDetailed(items, ignoreDeleted: true);
    _saveSoon();
    notifyListeners();
    return r.added + r.updated;
  }

  void remove(String url) {
    final before = _sources.length;
    _sources.removeWhere((s) => s.bookSourceUrl == url);
    if (_sources.length != before) {
      _deletedAt[url] = _clock().millisecondsSinceEpoch;
      _saveSoon();
      notifyListeners();
    }
  }

  void setEnabled(String url, bool value) {
    final i = _sources.indexWhere((s) => s.bookSourceUrl == url);
    if (i < 0 || _sources[i].enabled == value) return;
    _sources[i] = _sources[i].copyWith(enabled: value);
    _saveSoon();
    notifyListeners();
  }

  /// 批量设置启用状态（书源管理「批量管理」用）。
  ///
  /// 返回实际变更的数量（已处于目标状态的条目不计入）。
  int setEnabledAll(Iterable<String> urls, bool value) {
    final targets = urls.toSet();
    if (targets.isEmpty) return 0;
    var changed = 0;
    for (var i = 0; i < _sources.length; i++) {
      final s = _sources[i];
      if (!targets.contains(s.bookSourceUrl) || s.enabled == value) continue;
      _sources[i] = s.copyWith(enabled: value);
      changed++;
    }
    if (changed > 0) {
      _saveSoon();
      notifyListeners();
    }
    return changed;
  }

  /// 批量删除（书源管理「批量管理」用）。返回实际删除的数量。
  int removeMany(Iterable<String> urls) {
    final targets = urls.toSet();
    if (targets.isEmpty) return 0;
    final before = _sources.length;
    final stamp = _clock().millisecondsSinceEpoch;
    _sources.removeWhere((s) {
      if (!targets.contains(s.bookSourceUrl)) return false;
      _deletedAt[s.bookSourceUrl] = stamp;
      return true;
    });
    final removed = before - _sources.length;
    if (removed > 0) {
      _saveSoon();
      notifyListeners();
    }
    return removed;
  }

  // ---------- 体检结果 ----------

  /// 记一次体检结果并落盘，返回「累计连续失败次数」。
  ///
  /// - 成功：失败计数清零、清掉错误原因；
  /// - 失败：计数 +1，记下原因与时间（跨启动累计，见书源体检页）。
  int noteHealth(String url, {required bool ok, String? error, DateTime? at}) {
    final i = _sources.indexWhere((s) => s.bookSourceUrl == url);
    if (i < 0) return 0;
    final current = _sources[i];
    final next = ok
        ? current.copyWith(
            healthFailCount: 0,
            healthCheckedAt: (at ?? DateTime.now()).millisecondsSinceEpoch,
            clearHealthError: true,
          )
        : current.copyWith(
            healthFailCount: current.healthFailCount + 1,
            healthCheckedAt: (at ?? DateTime.now()).millisecondsSinceEpoch,
            healthError: error ?? '未知错误',
          );
    _sources[i] = next;
    _saveSoon();
    notifyListeners();
    return next.healthFailCount;
  }

  /// 手动清除某源的失败计数（「重新相信它一次」）。
  void clearHealth(String url) {
    final i = _sources.indexWhere((s) => s.bookSourceUrl == url);
    if (i < 0) return;
    _sources[i] = _sources[i].copyWith(
      healthFailCount: 0,
      clearHealthError: true,
    );
    _saveSoon();
    notifyListeners();
  }

  // ---------- 导入 / 导出 ----------

  /// 从 JSON 文本导入（支持数组或单个对象；容忍 BOM 与首尾空白）。
  SourceImportReport importFromText(String text) {
    final trimmed = text.trim().replaceFirst('\uFEFF', '');
    if (trimmed.isEmpty) {
      return const SourceImportReport(error: '内容为空');
    }
    dynamic decoded;
    try {
      decoded = jsonDecode(trimmed);
    } catch (_) {
      return const SourceImportReport(error: '不是合法的 JSON（书源应为 JSON 数组或对象）');
    }
    final items = BookSource.listFromJson(decoded);
    if (items.isEmpty) {
      return const SourceImportReport(
        error: '没有解析到有效书源（需要 bookSourceUrl 与 bookSourceName）',
      );
    }
    final total = decoded is List ? decoded.length : 1;
    final r = addAllDetailed(items);
    return SourceImportReport(
      added: r.added,
      updated: r.updated,
      invalid: total - items.length,
      blocked: r.blocked,
    );
  }

  /// 从文件导入。
  Future<SourceImportReport> importFromFile(String path) async {
    try {
      final text = await File(path).readAsString();
      return importFromText(text);
    } catch (e) {
      return SourceImportReport(error: '读取文件失败：$e');
    }
  }

  /// 导出为 JSON 文本（数组格式，与阅读 3.0 互通）。
  String exportJson() {
    final list = _sources.map((s) => s.toJson()).toList();
    return const JsonEncoder.withIndent('  ').convert(list);
  }

  /// 只导出一条书源（同样是数组格式，另一台手机「粘贴导入」直接能用）。
  String exportOneJson(String bookSourceUrl) {
    final s = byUrl(bookSourceUrl);
    if (s == null) return '[]';
    return const JsonEncoder.withIndent('  ').convert([s.toJson()]);
  }

  /// 立即落盘（测试与退出前调用；平时是防抖保存）。
  Future<void> flush() {
    _saveTimer?.cancel();
    return _save();
  }

  /// 导入 / 更新内置书源（App 启动时调用）。
  ///
  /// - 首次启动（书源为空）：全量导入；
  /// - 已有书源：同地址的源以版本内置内容为准更新（保留用户启停状态），
  ///   并补齐版本升级新增的内置源；
  /// - 版本升级时，可清理「历史内置、现已下线」的源（见内置资产的
  ///   `legacyBuiltinUrls` 元数据；当前资产未登记任何地址）。
  Future<int> ensureBuiltinSources() async {
    try {
      final text = await rootBundle.loadString(
        'assets/sources/builtin_sources.json',
      );
      final removed = _dropLegacyBuiltinSources(text);
      final report = importFromText(text);
      await flush();
      return report.added + report.updated + removed;
    } catch (_) {
      return 0;
    }
  }

  /// 按内置资产里的 `legacyBuiltinUrls` 清单移除历史内置源。
  ///
  /// 只删「书源地址完全一致」的条目：用户自己导入的同名站点不受影响。
  int _dropLegacyBuiltinSources(String builtinJson) {
    final legacy = <String>{};
    try {
      final decoded = jsonDecode(builtinJson);
      if (decoded is List) {
        for (final item in decoded) {
          if (item is! Map) continue;
          final urls = item['legacyBuiltinUrls'];
          if (urls is List) {
            legacy.addAll(urls.map((u) => u.toString().trim()));
          }
        }
      }
    } catch (_) {
      return 0;
    }
    legacy.removeWhere((u) => u.isEmpty);
    if (legacy.isEmpty) return 0;
    final before = _sources.length;
    _sources.removeWhere((s) => legacy.contains(s.bookSourceUrl));
    return before - _sources.length;
  }

  @override
  void dispose() {
    _saveTimer?.cancel();
    unawaited(flush().catchError((Object _) {}));
    super.dispose();
  }

  // ---------- 持久化 ----------

  void _saveSoon() {
    _saveTimer?.cancel();
    _saveTimer = Timer(const Duration(milliseconds: 400), () {
      unawaited(_save().catchError((Object _) {}));
    });
  }

  Future<void> _save() {
    final file = _file;
    if (file == null) return Future.value();
    return writeJson(
      file,
      jsonEncode({
        'version': 1,
        'sources': _sources.map((s) => s.toJson()).toList(),
        // 只在有记录时写，避免老文件被无意义地改写
        if (_deletedAt.isNotEmpty) 'deletedAt': _deletedAt,
      }),
    );
  }
}
