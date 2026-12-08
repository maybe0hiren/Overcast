import 'dart:async';
import 'dart:collection';

import 'package:flutter/foundation.dart';

import 'api.dart';
import 'models.dart';

/// Centralized, resource-conscious thumbnail status & cache manager.
/// - Queries batch preview status for visible images/videos without blocking UI.
/// - Automatically polls pending/processing previews and updates file containers live.
/// - Caches compressed JPEG thumbnails in a bounded LRU memory cache with ETag reuse.
/// - Caps simultaneous thumbnail fetches so large directories stay smooth.
class ThumbnailManager extends ChangeNotifier {
  OvercastApi api;
  final int maxCacheEntries;
  final int maxConcurrentFetches;

  final Map<String, PreviewStatusInfo> _statuses = {};
  final LinkedHashMap<String, Uint8List> _byteCache = LinkedHashMap();
  final Map<String, String> _etagCache = {};
  final Map<String, String> _versionByUid = {};
  final Set<String> _inFlightFetches = {};
  final List<String> _fetchQueue = [];

  Set<String> _trackedMediaUids = {};
  Timer? _pollTimer;
  bool _isPolling = false;
  bool _bulkMode = false;
  bool _disposed = false;
  int _activeFetches = 0;

  ThumbnailManager({
    required this.api,
    this.maxCacheEntries = 240,
    this.maxConcurrentFetches = 4,
  });

  bool get isBulkMode => _bulkMode;

  void updateApi(OvercastApi newApi) {
    if (api.dio.options.baseUrl != newApi.dio.options.baseUrl) {
      _statuses.clear();
      _byteCache.clear();
      _etagCache.clear();
      _versionByUid.clear();
      _fetchQueue.clear();
      _inFlightFetches.clear();
      _trackedMediaUids.clear();
      _pollTimer?.cancel();
      _pollTimer = null;
    }
    api = newApi;
    notifyListeners();
  }

  PreviewStatusInfo? statusFor(String uid) => _statuses[uid];

  Uint8List? cachedBytesFor(OvercastFile file) {
    final key = _cacheKey(file.id, _effectiveVersion(file));
    final bytes = _byteCache.remove(key);
    if (bytes != null) {
      // Touch for LRU ordering
      _byteCache[key] = bytes;
      return bytes;
    }
    // Also check latest known version for this uid
    final knownVer = _versionByUid[file.id];
    if (knownVer != null) {
      final altKey = _cacheKey(file.id, knownVer);
      final altBytes = _byteCache.remove(altKey);
      if (altBytes != null) {
        _byteCache[altKey] = altBytes;
        return altBytes;
      }
    }
    return null;
  }

  String _effectiveVersion(OvercastFile file) {
    final st = _statuses[file.id];
    if (st != null && st.version.isNotEmpty) return st.version;
    final sha = file.sha256 ?? '';
    return sha.length >= 16 ? sha.substring(0, 16) : sha;
  }

  String _cacheKey(String uid, String version) => '$uid::$version';

  void _putCache(String uid, String version, Uint8List bytes) {
    final key = _cacheKey(uid, version);
    _byteCache.remove(key);
    _byteCache[key] = bytes;
    _versionByUid[uid] = version;
    while (_byteCache.length > maxCacheEntries) {
      _byteCache.remove(_byteCache.keys.first);
    }
  }

  void invalidateFile(String uid) {
    _statuses.remove(uid);
    _etagCache.remove(uid);
    _byteCache.removeWhere((key, _) => key.startsWith('$uid::'));
    notifyListeners();
  }

  /// Registers the currently visible directory files and kicks off non-blocking
  /// batch status sync and thumbnail fetching.
  void trackVisibleFiles(List<OvercastFile> visibleFiles) {
    if (_disposed) return;

    final mediaFiles =
        visibleFiles.where((f) => f.supportsThumbnail).toList(growable: false);
    final newTracked = mediaFiles.map((f) => f.id).toSet();
    _trackedMediaUids = newTracked;

    final uidsNeedingStatus = <String>[];
    bool changed = false;

    for (final file in mediaFiles) {
      final version = _effectiveVersion(file);
      final hasCached = cachedBytesFor(file) != null;

      if (file.previewStatus != null && _statuses[file.id] == null) {
        _statuses[file.id] = PreviewStatusInfo(
          uid: file.id,
          status: file.previewStatus!,
          thumbnailUrl: file.thumbnailUrl,
          version: version,
        );
        changed = true;
      }

      final currentStatus = _statuses[file.id];
      if (currentStatus != null && currentStatus.isReady) {
        if (!hasCached) {
          _enqueueFetch(file.id, currentStatus.version.isNotEmpty ? currentStatus.version : version);
        }
      } else if (currentStatus == null || currentStatus.isPendingOrProcessing) {
        uidsNeedingStatus.add(file.id);
      }
    }

    if (changed) {
      notifyListeners();
    }

    if (uidsNeedingStatus.isNotEmpty) {
      _pollStatuses(uidsNeedingStatus);
    } else {
      _scheduleNextPollIfNeeded();
    }
  }

  Future<void> _pollStatuses(List<String> uids) async {
    if (_disposed || _isPolling || uids.isEmpty) return;
    _isPolling = true;

    try {
      // Query in bounded batches of 100
      bool anyChanged = false;
      for (int i = 0; i < uids.length; i += 100) {
        if (_disposed) return;
        final chunk = uids.sublist(i, i + 100 > uids.length ? uids.length : i + 100);
        final response = await api.fetchBatchPreviewStatus(chunk);
        _bulkMode = response.bulkMode;

        for (final entry in response.statuses.entries) {
          final uid = entry.key;
          final info = entry.value;
          final prev = _statuses[uid];
          if (prev == null ||
              prev.status != info.status ||
              prev.version != info.version) {
            _statuses[uid] = info;
            anyChanged = true;
          }
          if (info.isReady) {
            final key = _cacheKey(uid, info.version);
            if (!_byteCache.containsKey(key)) {
              _enqueueFetch(uid, info.version);
            }
          }
        }
      }

      if (anyChanged && !_disposed) {
        notifyListeners();
      }
    } catch (_) {
      // Ignore transient network errors; next poll will retry gracefully
    } finally {
      _isPolling = false;
      _scheduleNextPollIfNeeded();
    }
  }

  void _scheduleNextPollIfNeeded() {
    _pollTimer?.cancel();
    _pollTimer = null;
    if (_disposed) return;

    final pendingUids = _trackedMediaUids.where((uid) {
      final st = _statuses[uid];
      return st == null || st.isPendingOrProcessing;
    }).toList(growable: false);

    if (pendingUids.isEmpty) return;

    final delay = _bulkMode
        ? const Duration(seconds: 4)
        : const Duration(seconds: 2);

    _pollTimer = Timer(delay, () {
      if (_disposed) return;
      final stillPending = _trackedMediaUids.where((uid) {
        final st = _statuses[uid];
        return st == null || st.isPendingOrProcessing;
      }).toList(growable: false);
      if (stillPending.isNotEmpty) {
        _pollStatuses(stillPending);
      }
    });
  }

  void _enqueueFetch(String uid, String version) {
    final key = _cacheKey(uid, version);
    if (_byteCache.containsKey(key) || _inFlightFetches.contains(key)) {
      return;
    }
    _inFlightFetches.add(key);
    _fetchQueue.add(key);
    _pumpFetches();
  }

  void _pumpFetches() {
    while (!_disposed &&
        _activeFetches < maxConcurrentFetches &&
        _fetchQueue.isNotEmpty) {
      final key = _fetchQueue.removeAt(0);
      final sep = key.indexOf('::');
      final uid = sep >= 0 ? key.substring(0, sep) : key;
      final version = sep >= 0 ? key.substring(sep + 2) : '';

      _activeFetches++;
      _fetchOne(uid, version, key).whenComplete(() {
        _activeFetches--;
        _inFlightFetches.remove(key);
        _pumpFetches();
      });
    }
  }

  Future<void> _fetchOne(String uid, String version, String key) async {
    try {
      final res = await api.fetchThumbnailBytes(
        uid,
        version: version,
        etag: _etagCache[uid],
      );
      if (_disposed) return;

      if (res.etag != null && res.etag!.isNotEmpty) {
        _etagCache[uid] = res.etag!;
      }

      if (res.statusCode == 200 && res.bytes != null) {
        _putCache(uid, version, res.bytes!);
        notifyListeners();
      } else if (res.statusCode == 202) {
        _statuses[uid] = PreviewStatusInfo(
          uid: uid,
          status: 'pending',
          version: version,
        );
        _scheduleNextPollIfNeeded();
      }
    } catch (_) {
      // Leave placeholder on transient fetch failure
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _pollTimer?.cancel();
    super.dispose();
  }
}

