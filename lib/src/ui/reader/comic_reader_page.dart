// 漫画阅读页：纵向连续滚动看一话，可切上一话 / 下一话 / 目录。
//
// 设计取舍：
//   - 不做分页手势（左右滑），先做「一条长图往下滚」，和站点本身一致，
//     也避免了每张图尺寸不一导致的翻页错位；
//   - 图片用 Image.network 的内存缓存，换话时清掉旧误差；
//   - 进度只记「第几话」（Book.chapterIndex），符合漫画的阅读习惯。
import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../data/book_store.dart';
import '../../data/comic_image_cache.dart';
import '../../data/models.dart';
import '../../data/prefs.dart';
import '../../source/analyze_url.dart';
import '../../source/models.dart';
import '../../data/comic_view.dart';
import '../../data/sync_service.dart';
import '../../source/ad_page_filter.dart';
import '../../source/chapter_order.dart';
import '../../source/comic_chapter_cache.dart';
import '../../source/online_book_service.dart';

class ComicReaderPage extends StatefulWidget {
  const ComicReaderPage({
    super.key,
    required this.store,
    required this.prefs,
    required this.bookId,
    required this.source,
    this.initialChapter,
  });

  final BookStore store;
  final AppPrefs prefs;
  final String bookId;
  final BookSource source;

  /// 从文字阅读器切过来时，指定从哪一话开始。
  final int? initialChapter;

  @override
  State<ComicReaderPage> createState() => _ComicReaderPageState();
}

class _ComicReaderPageState extends State<ComicReaderPage> {
  final OnlineBookService _service = OnlineBookService();
  final ScrollController _scroll = ScrollController();
  PageController? _pageController;

  late int _chapterIndex;
  List<String> _images = const [];
  bool _loading = true;
  String? _error;

  /// 顶栏 / 底栏是否露出。横屏默认收起，点画面中间切换（沉浸式看漫画）。
  bool _chrome = true;
  bool? _wasLandscape;

  /// 每本书一份「章节地址 → 图片列表」缓存：翻回来 / 预取过的直接出图，
  /// 并且会落到这本书的缓存目录，下次打开 App 也算预取过。
  static final Map<String, ComicChapterCache> _caches = {};
  static final Set<String> _loadedBooks = {};

  /// 正在预取的章节，避免重复请求。
  static final Set<String> _prefetching = {};

  Timer? _cacheSaveTimer;

  /// 同步：把这一话的图片地址传给服务器（网页端能直接看）。
  late final SyncService _sync = SyncService(
    prefs: widget.prefs,
    store: widget.store,
    platform: Platform.operatingSystem,
  );

  ComicChapterCache get _chapterCache =>
      _caches.putIfAbsent(widget.bookId, ComicChapterCache.new);

  File get _cacheFile => File(
    '${widget.store.chapterCacheDir(widget.bookId).path}/comic_list_cache.json',
  );

  Future<void> _ensureCacheLoaded() async {
    if (!_loadedBooks.add(widget.bookId)) return;
    await _chapterCache.loadFrom(_cacheFile);
    if (mounted) setState(() {});
  }

  void _scheduleCacheSave() {
    _cacheSaveTimer?.cancel();
    _cacheSaveTimer = Timer(const Duration(seconds: 2), () {
      unawaited(_chapterCache.saveTo(_cacheFile));
    });
  }

  Book? get _book => widget.store.byId(widget.bookId);

  @override
  void initState() {
    super.initState();
    final book = _book;
    _chapterIndex = widget.initialChapter ?? book?.safeChapterIndex ?? 0;
    unawaited(_ensureCacheLoaded());
    unawaited(_load(_chapterIndex));
  }

  @override
  void dispose() {
    // 退出阅读页时把系统栏放回来，别把沉浸式带到书架
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge);
    _cacheSaveTimer?.cancel();
    unawaited(_chapterCache.saveTo(_cacheFile));
    _scroll.dispose();
    _pageController?.dispose();
    _service.dispose();
    _sync.dispose();
    super.dispose();
  }

  void _setImmersive(bool hide) {
    SystemChrome.setEnabledSystemUIMode(
      hide ? SystemUiMode.immersiveSticky : SystemUiMode.edgeToEdge,
    );
  }

  void _toggleChrome() {
    setState(() => _chrome = !_chrome);
    // 横屏时连系统状态栏一起收，才算真全屏
    _setImmersive(!_chrome && _wasLandscape == true);
  }

  Future<void> _load(int index) async {
    final book = _book;
    if (book == null || book.chapters.isEmpty) return;
    final safe = index.clamp(0, book.chapters.length - 1);
    final href = resolveUrl(
      book.chapters[safe].href ?? '',
      widget.source.bookSourceUrl,
    );
    // 先把「看到第几话」记下来：哪怕这一话取不到图，退出再进来也该回到这儿
    widget.store.updateProgress(book.id, chapter: safe, offset: 0);
    // 这一话刚看过（或后台预取过）：直接出图，不再转圈
    // 老缓存里可能还留着广告横幅（地址带 qrcode/banner/app 的），先剔掉
    final rawCached = _chapterCache[href];
    final cached = rawCached == null
        ? null
        : [
            for (final u in rawCached)
              if (!looksLikeAdUrl(u)) u,
          ];
    setState(() {
      _chapterIndex = safe;
      _loading = cached == null;
      _error = null;
      _images = cached ?? const [];
    });
    if (_scroll.hasClients) _scroll.jumpTo(0);
    if (cached != null) {
      _afterLoaded(book, safe, href, cached);
      return;
    }
    try {
      final fetched = await _service.fetchComicImages(widget.source, href);
      final urls = [
        for (final u in fetched)
          if (!looksLikeAdUrl(u)) u,
      ];
      if (!mounted) return;
      _putCache(href, urls);
      setState(() {
        _images = urls;
        _loading = false;
        if (urls.isEmpty) {
          _error =
              '这一话没取到图片：站点网页版可能只给 App/会员看（包子漫画的'
              '「最新一话」就是这样）。\n试试上一话 / 下一话，或者换个漫画源。\n'
              '（章节地址：$href）';
        }
      });
      if (urls.isNotEmpty) _afterLoaded(book, safe, href, urls);
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _loading = false;
        // ComicUnavailable 自带给读者看的解释，别再加一层「加载失败」
        final base = e is ComicUnavailable ? '$e' : '加载失败：$e';
        _error = _chapterCache[href] == null
            // 这一话从没缓存过：断网时最需要知道「怎么办」
            ? '$base\n\n这一话还没缓存。联网时打开一次会自动存到本机，'
                  '之后断网也能看（已缓存的章节直接秒开）。'
            : base;
      });
    }
  }

  /// 出图之后的后台活儿：预热前几页、去掉广告页、把下一话预备好。
  ///
  /// 都不挡当前这一话的显示 —— 这是「打开不转圈」的关键。
  void _resetPageController() {
    _pageController?.dispose();
    _pageController = null;
  }

  void _afterLoaded(Book book, int index, String href, List<String> urls) {
    _resetPageController();
    widget.store.updateProgress(book.id, chapter: index, offset: 0);
    if (widget.prefs.syncEnabled && widget.prefs.syncCache) {
      unawaited(
        _sync.uploadChapterImages(
          path: book.path,
          index: index,
          title: book.chapters[index].title,
          urls: urls,
          referer: href,
        ),
      );
    }
    _warmFirstPages(urls);
    unawaited(_stripAdsInBackground(href, urls));
    // 缓存整话的图片：下次进来（甚至断网）直接从磁盘出图，不再一张张转圈
    if (widget.prefs.autoPrefetchChapters) {
      unawaited(_cacheChapterImages(book.id, href, urls));
    }
    // 默认往后缓存两章：看完这一话点「下一话」基本秒开
    if (widget.prefs.autoPrefetchChapters) {
      final step = olderStep(book.chapters);
      for (var d = 1; d <= 2; d++) {
        // 「下一话」的方向（漫画是索引 -1）
        unawaited(_prefetch(index - step * d));
      }
    }
  }

  /// 正在把这几个章节的图片落盘（避免滚动时同一话重复排队）。
  static final Set<String> _imageCaching = {};
  static final Set<String> _imageCachedBooks = {};

  /// 把这一话的图片按顺序下到磁盘（.part → 改名），不挡阅读。
  Future<void> _cacheChapterImages(
    String bookId,
    String href,
    List<String> urls,
  ) async {
    if (urls.isEmpty) return;
    if (!_imageCaching.add(href)) return;
    try {
      await cacheComicImages(widget.store, bookId, href, urls);
      _imageCachedBooks.add(href);
    } catch (_) {
      // 网络不好就先算了，滚动浏览时还会顺手下到
    } finally {
      _imageCaching.remove(href);
    }
  }

  /// 先把前 3 页拉进 Flutter 的图片缓存，滚下去时就不用一张张转圈。
  void _warmFirstPages(List<String> urls) {
    for (final u in urls.take(3)) {
      unawaited(
        precacheImage(NetworkImage(u), context).catchError((Object _) {}),
      );
    }
  }

  /// 广告页探测比较慢（要读每张图尺寸），放后台；有删减再刷新列表。
  Future<void> _stripAdsInBackground(String href, List<String> urls) async {
    if (urls.length < 4) return;
    List<String> kept;
    try {
      kept = await _service.removeAdPages(urls);
    } catch (_) {
      return;
    }
    if (!mounted || kept.length == urls.length) return;
    _putCache(href, kept);
    // 用户已经翻到别的话了就别动当前画面
    if (_images.length != urls.length) return;
    setState(() => _images = kept);
  }

  void _putCache(String href, List<String> urls) {
    _chapterCache.put(href, urls);
    _scheduleCacheSave();
  }

  /// 后台把下一话的图片列表取好，点「下一话」就是秒开。
  Future<void> _prefetch(int index) async {
    final book = _book;
    if (book == null || index < 0 || index >= book.chapters.length) return;
    final href = resolveUrl(
      book.chapters[index].href ?? '',
      widget.source.bookSourceUrl,
    );
    if (_chapterCache.contains(href) || !_prefetching.add(href)) return;
    try {
      final urls = await _service.fetchComicImages(widget.source, href);
      _putCache(href, urls);
    } catch (_) {
      // 预取失败无所谓，点进去时会再试
    } finally {
      _prefetching.remove(href);
    }
  }

  /// 漫画目录是「最新话在前」（降序），所以「上一话」是索引 +1、「下一话」是 -1。
  /// 以前写死 ±1，结果上一话跑到更新的一话去了。
  void _prev() {
    final book = _book;
    if (book == null) return;
    final i = olderIndex(book.chapters, _chapterIndex);
    if (i == null) return;
    unawaited(_load(i));
  }

  void _next() {
    final book = _book;
    if (book == null) return;
    final i = newerIndex(book.chapters, _chapterIndex);
    if (i == null) return;
    unawaited(_load(i));
  }

  Future<void> _openToc() async {
    final book = _book;
    if (book == null) return;
    final picked = await showModalBottomSheet<int>(
      context: context,
      showDragHandle: true,
      isScrollControlled: true,
      builder: (ctx) => SafeArea(
        child: ConstrainedBox(
          constraints: BoxConstraints(
            maxHeight: MediaQuery.of(ctx).size.height * 0.7,
          ),
          child: ListView.builder(
            itemCount: book.chapters.length,
            itemBuilder: (_, i) {
              final cur = i == _chapterIndex;
              return ListTile(
                dense: true,
                selected: cur,
                title: Text(
                  book.chapters[i].title,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                ),
                trailing: cur
                    ? const Icon(Icons.play_arrow_rounded, size: 18)
                    : null,
                onTap: () => Navigator.pop(ctx, i),
              );
            },
          ),
        ),
      ),
    );
    if (picked != null && picked != _chapterIndex) {
      unawaited(_load(picked));
    }
  }

  @override
  Widget build(BuildContext context) {
    final book = _book;
    if (book == null) {
      return const Scaffold(body: Center(child: Text('这本书不见了')));
    }
    final chapter = book.chapters.isEmpty
        ? null
        : book.chapters[_chapterIndex.clamp(0, book.chapters.length - 1)];

    final landscape =
        MediaQuery.of(context).orientation == Orientation.landscape;
    if (_wasLandscape != landscape) {
      _wasLandscape = landscape;
      // 横屏默认收起顶栏/底栏 + 隐藏系统栏：画面铺满整屏，不留黑边
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted) return;
        setState(() => _chrome = !landscape);
        _setImmersive(landscape);
      });
    }

    return Scaffold(
      backgroundColor: Colors.black,
      // 顶栏 / 底栏不再占布局空间，改成浮在画面上的叠加层：
      // 这样图片能顶到屏幕边缘，点画面中间可以随时收起/唤出
      body: Stack(
        children: [
          Positioned.fill(
            child: GestureDetector(
              behavior: HitTestBehavior.opaque,
              onTap: _toggleChrome,
              // 上下滑 = 亮度；左右滑 = 色温（翻页模式下左右留给 PageView）
              onVerticalDragUpdate: (d) {
                final p = widget.prefs;
                p.setComicBrightness(p.comicBrightness - d.delta.dy / 400);
              },
              onHorizontalDragUpdate: widget.prefs.comicPageMode == 'paged'
                  ? null
                  : (d) {
                      final p = widget.prefs;
                      p.setComicWarmth(p.comicWarmth + d.delta.dx / 400);
                    },
              child: _buildBody(),
            ),
          ),
          Positioned(
            left: 0,
            right: 0,
            top: 0,
            child: _overlay(visible: _chrome, child: _topBar(book, chapter)),
          ),
          Positioned(
            left: 0,
            right: 0,
            bottom: 0,
            child: _overlay(visible: _chrome, child: _bottomBar(book)),
          ),
        ],
      ),
    );
  }

  /// 叠加层：隐藏时不接手势，避免挡住「点一下切换」。
  Widget _overlay({required bool visible, required Widget child}) {
    return IgnorePointer(
      ignoring: !visible,
      child: AnimatedOpacity(
        opacity: visible ? 1 : 0,
        duration: const Duration(milliseconds: 160),
        child: child,
      ),
    );
  }

  Widget _topBar(Book book, ChapterRef? chapter) {
    return Container(
      decoration: BoxDecoration(
        gradient: LinearGradient(
          begin: Alignment.topCenter,
          end: Alignment.bottomCenter,
          colors: [
            Colors.black.withValues(alpha: .78),
            Colors.black.withValues(alpha: .0),
          ],
        ),
      ),
      child: SafeArea(
        bottom: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(4, 6, 4, 14),
          child: Row(
            children: [
              IconButton(
                tooltip: '返回',
                onPressed: () => Navigator.of(context).maybePop(),
                icon: const Icon(Icons.arrow_back_rounded),
                color: Colors.white,
              ),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      book.title,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(fontSize: 15, color: Colors.white),
                    ),
                    if (chapter != null)
                      Text(
                        chapter.title,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontSize: 11,
                          color: Colors.white.withValues(alpha: .7),
                        ),
                      ),
                  ],
                ),
              ),
              IconButton(
                tooltip: '阅读设置',
                onPressed: _showComicSettings,
                icon: const Icon(Icons.tune_rounded),
                color: Colors.white,
              ),
              IconButton(
                tooltip: '目录',
                onPressed: _openToc,
                icon: const Icon(Icons.list_rounded),
                color: Colors.white,
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildBody() {
    if (_loading) {
      return const Center(child: CircularProgressIndicator());
    }
    final error = _error;
    if (_images.isEmpty) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 28),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(
                error ?? '这一话是空的',
                textAlign: TextAlign.center,
                style: const TextStyle(color: Colors.white70, height: 1.6),
              ),
              const SizedBox(height: 12),
              FilledButton(
                onPressed: () => _load(_chapterIndex),
                child: const Text('重试'),
              ),
            ],
          ),
        ),
      );
    }
    final href = _hrefOf(_chapterIndex);
    final prefs = widget.prefs;
    final size = MediaQuery.sizeOf(context);
    final paged = prefs.comicPageMode == 'paged';

    Widget imageAt(int index) => GestureDetector(
      onDoubleTap: () => _openZoom(_images[index]),
      child: ComicImage(
        store: widget.store,
        bookId: widget.bookId,
        href: href,
        index: index,
        url: _images[index],
        fit: paged ? BoxFit.contain : BoxFit.fitWidth,
      ),
    );

    Widget content;
    if (paged) {
      final doublePage = shouldUseDoublePage(
        landscape: size.width > size.height,
        width: size.width,
      );
      final pages = paginateImages(_images, doublePage: doublePage);
      final book0 = widget.store.byId(widget.bookId);
      final resume = book0 != null && book0.chapterIndex == _chapterIndex
          ? book0.pageIndex
          : 0;
      _pageController ??= PageController(
        initialPage: resume.clamp(0, pages.isEmpty ? 0 : pages.length - 1),
      );
      content = PageView.builder(
        controller: _pageController,
        reverse: reversePages(rightToLeft: prefs.comicRightToLeft),
        onPageChanged: (p) {
          widget.store.updatePage(widget.bookId, p);
        },
        itemCount: pages.length,
        itemBuilder: (context, p) {
          final urls = pages[p];
          return Row(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (final url in urls)
                Expanded(child: imageAt(_images.indexOf(url))),
            ],
          );
        },
      );
    } else {
      content = ListView.builder(
        controller: _scroll,
        itemCount: _images.length,
        itemBuilder: (context, i) => Padding(
          padding: const EdgeInsets.only(bottom: 2),
          child: imageAt(i),
        ),
      );
    }

    // 亮度（黑遮罩）+ 色温（暖/冷薄色）叠在画面上，手势实时调
    final dim = dimAlphaFor(prefs.comicBrightness);
    final warmth = prefs.comicWarmth;
    return Stack(
      children: [
        Positioned.fill(child: content),
        if (dim > 0.001)
          Positioned.fill(
            child: IgnorePointer(
              child: ColoredBox(color: Colors.black.withValues(alpha: dim)),
            ),
          ),
        if (warmth.abs() > 0.001)
          Positioned.fill(
            child: IgnorePointer(
              child: ColoredBox(
                color: (warmth > 0 ? Colors.orange : Colors.blue).withValues(
                  alpha: warmthAlphaFor(warmth),
                ),
              ),
            ),
          ),
      ],
    );
  }

  /// 双击放大看细节（全屏，可拖动/缩放，点一下退出）。
  void _openZoom(String url) {
    showDialog<void>(
      context: context,
      barrierColor: Colors.black,
      builder: (ctx) => GestureDetector(
        onTap: () => Navigator.pop(ctx),
        child: InteractiveViewer(
          maxScale: 5,
          child: Center(child: _zoomImage(url)),
        ),
      ),
    );
  }

  /// 放大时用的图：有缓存读本地，没有就走网络。
  Widget _zoomImage(String url) {
    final href = _hrefOf(_chapterIndex);
    final file = comicImageCacheFile(
      widget.store,
      widget.bookId,
      href,
      _images.indexOf(url),
      url,
    );
    try {
      if (file.existsSync() && file.lengthSync() > 0) {
        return Image.file(file, fit: BoxFit.contain);
      }
    } catch (_) {}
    return Image.network(
      url,
      fit: BoxFit.contain,
      headers: {'Referer': href},
      errorBuilder: (ctx, e, st) => const Padding(
        padding: EdgeInsets.all(24),
        child: Text('这张图加载失败', style: TextStyle(color: Colors.white70)),
      ),
    );
  }

  /// 漫画阅读设置：翻页模式 / 阅读方向 / 亮度 / 色温。
  void _showComicSettings() {
    showModalBottomSheet<void>(
      context: context,
      showDragHandle: true,
      builder: (ctx) => AnimatedBuilder(
        animation: widget.prefs,
        builder: (ctx, _) {
          final p = widget.prefs;
          return SafeArea(
            child: SingleChildScrollView(
              padding: const EdgeInsets.fromLTRB(20, 4, 20, 20),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    '漫画阅读',
                    style: TextStyle(fontSize: 16, fontWeight: FontWeight.w800),
                  ),
                  const SizedBox(height: 10),
                  const Text('翻页方式', style: TextStyle(fontSize: 12.5)),
                  const SizedBox(height: 6),
                  Wrap(
                    spacing: 8,
                    children: [
                      ChoiceChip(
                        label: const Text('纵向滚动'),
                        selected: p.comicPageMode == 'scroll',
                        onSelected: (_) => p.setComicPageMode('scroll'),
                      ),
                      ChoiceChip(
                        label: const Text('一页一屏（可双页）'),
                        selected: p.comicPageMode == 'paged',
                        onSelected: (_) => p.setComicPageMode('paged'),
                      ),
                    ],
                  ),
                  const SizedBox(height: 12),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    value: p.comicRightToLeft,
                    onChanged: p.setComicRightToLeft,
                    title: const Text('从右往左读', style: TextStyle(fontSize: 14)),
                    subtitle: const Text(
                      '日漫习惯：翻页方向反过来',
                      style: TextStyle(fontSize: 12),
                    ),
                  ),
                  const SizedBox(height: 4),
                  Text(
                    '亮度 ${(p.comicBrightness * 100).round()}%',
                    style: const TextStyle(fontSize: 12.5),
                  ),
                  Slider(
                    value: p.comicBrightness,
                    min: 0.3,
                    max: 1,
                    onChanged: p.setComicBrightness,
                  ),
                  Text(
                    '色温 ${p.comicWarmth >= 0 ? '偏暖' : '偏冷'} '
                    '${(p.comicWarmth.abs() * 100).round()}%',
                    style: const TextStyle(fontSize: 12.5),
                  ),
                  Slider(
                    value: p.comicWarmth,
                    min: -1,
                    max: 1,
                    onChanged: p.setComicWarmth,
                  ),
                  Align(
                    alignment: Alignment.centerRight,
                    child: TextButton(
                      onPressed: () {
                        p.setComicBrightness(1);
                        p.setComicWarmth(0);
                      },
                      child: const Text('恢复默认'),
                    ),
                  ),
                ],
              ),
            ),
          );
        },
      ),
    );
  }

  /// 这一话的章节链接（图片缓存按它分目录）。
  String _hrefOf(int index) {
    final book = _book;
    if (book == null || index < 0 || index >= book.chapters.length) return '';
    return resolveUrl(
      book.chapters[index].href ?? '',
      widget.source.bookSourceUrl,
    );
  }

  Widget _bottomBar(Book book) {
    return SafeArea(
      top: false,
      child: Container(
        color: Colors.black.withValues(alpha: .9),
        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 6),
        child: Row(
          children: [
            TextButton.icon(
              onPressed: olderIndex(book.chapters, _chapterIndex) == null
                  ? null
                  : _prev,
              icon: const Icon(Icons.chevron_left_rounded),
              label: const Text('上一话'),
            ),
            Expanded(
              child: Text(
                '${_chapterIndex + 1}/${book.chapters.length}'
                '${_images.isNotEmpty ? ' · ${_images.length} 张' : ''}',
                textAlign: TextAlign.center,
                style: const TextStyle(color: Colors.white70, fontSize: 12),
              ),
            ),
            TextButton.icon(
              onPressed: newerIndex(book.chapters, _chapterIndex) == null
                  ? null
                  : _next,
              icon: const Icon(Icons.chevron_right_rounded),
              label: const Text('下一话'),
            ),
          ],
        ),
      ),
    );
  }
}
