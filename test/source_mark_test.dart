// 书源标记：按书屏蔽后，换源列表不再出现该源。
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:sakura_read/src/data/source_mark_store.dart';
import 'package:sakura_read/src/platform/native_bridge.dart';

void main() {
  test('按书屏蔽可以持久化，别的书不受影响', () async {
    final tmp = await Directory.systemTemp.createTemp('mark_test');
    final dirs = AppDirs(
      files: '${tmp.path}/files',
      cache: '${tmp.path}/cache',
    );

    final a = SourceMarkStore.test(dirs);
    await a.ensureLoaded();
    await a.blockForBook('book-1', 'https://bad.example', '目录打不开');

    expect(a.isBlockedForBook('book-1', 'https://bad.example'), isTrue);
    expect(a.isBlockedForBook('book-2', 'https://bad.example'), isFalse);

    // 重新加载（模拟重启）
    final b = SourceMarkStore.test(dirs);
    await b.ensureLoaded();
    expect(b.isBlockedForBook('book-1', 'https://bad.example'), isTrue);

    await b.unblockForBook('book-1', 'https://bad.example');
    expect(b.isBlockedForBook('book-1', 'https://bad.example'), isFalse);

    try {
      await tmp.delete(recursive: true);
    } catch (_) {}
  });
}
