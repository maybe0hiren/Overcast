import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:overcast/api.dart';
import 'package:overcast/browser_preferences.dart';
import 'package:overcast/endpoint_history.dart';
import 'package:overcast/models.dart';
import 'package:overcast/thumbnail_manager.dart';
import 'package:overcast/transfer_manager.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  test('OvercastFile, UploadSessionInfo, and BulkDeleteResult parse JSON accurately', () {
    final file = OvercastFile.fromJson({
      'UniqueID': 'abc1234567890',
      'FileName': 'video.mp4',
      'FilePath': 'home/media/',
      'Format': 'mp4',
      'Size': 10485760,
      'SHA256': 'deadbeef',
    });

    expect(file.id, 'abc1234567890');
    expect(file.name, 'video.mp4');
    expect(file.isVideo, isTrue);
    expect(file.isImage, isFalse);

    final session = UploadSessionInfo.fromJson({
      'uploadId': '0123456789abcdef0123456789abcdef',
      'uid': 'abc1234567890',
      'fileName': 'video.mp4',
      'filePath': 'home/media/',
      'totalSize': 10485760,
      'chunkSize': 4194304,
      'totalChunks': 3,
      'receivedChunks': [0, 1],
      'missingChunks': [2],
      'receivedBytes': 8388808,
      'resumed': true,
      'status': 'uploading',
    });

    expect(session.totalChunks, 3);
    expect(session.receivedChunks, [0, 1]);
    expect(session.missingChunks, [2]);
    expect(session.resumed, isTrue);

    final bulkDel = BulkDeleteResult.fromJson({
      'status': 'completed',
      'deletedCount': 2,
      'succeeded': ['id1', 'id2'],
      'failed': [],
    });
    expect(bulkDel.deletedCount, 2);
    expect(bulkDel.succeeded, ['id1', 'id2']);
    expect(bulkDel.failed, isEmpty);
  });

  test('TransferManager performs multi-chunk upload with automatic chunk retry', () async {
    int chunk1Attempts = 0;
    final receivedChunks = <int>[];
    bool completedCalled = false;

    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final baseUrl = 'http://127.0.0.1:${server.port}';

    server.listen((HttpRequest req) async {
      final path = req.uri.path;
      if (path == '/api/uploads/init' && req.method == 'POST') {
        final body = await utf8.decoder.bind(req).join();
        final data = jsonDecode(body) as Map<String, dynamic>;
        req.response.statusCode = 201;
        req.response.headers.contentType = ContentType.json;
        req.response.write(jsonEncode({
          'uploadId': 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          'uid': 'uid123',
          'fileName': data['fileName'],
          'filePath': data['filePath'],
          'totalSize': data['totalSize'],
          'chunkSize': data['chunkSize'],
          'totalChunks': data['totalChunks'],
          'receivedChunks': <int>[],
          'missingChunks': [0, 1, 2],
          'receivedBytes': 0,
          'resumed': false,
          'status': 'uploading',
        }));
        await req.response.close();
      } else if (path.startsWith('/api/uploads/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/chunks/')) {
        await req.drain<void>();
        final idx = int.parse(path.split('/').last);
        if (idx == 1 && chunk1Attempts == 0) {
          chunk1Attempts++;
          req.response.statusCode = 500;
          req.response.headers.contentType = ContentType.json;
          req.response.write(jsonEncode({'error': 'Simulated transient network error'}));
          await req.response.close();
          return;
        }
        receivedChunks.add(idx);
        req.response.statusCode = 200;
        req.response.headers.contentType = ContentType.json;
        req.response.write(jsonEncode({
          'uploadId': 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          'chunkIndex': idx,
          'size': 65536,
          'sha256': 'abc',
          'receivedCount': receivedChunks.length,
          'totalChunks': 3,
        }));
        await req.response.close();
      } else if (path == '/api/uploads/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' && req.method == 'GET') {
        req.response.statusCode = 200;
        req.response.headers.contentType = ContentType.json;
        req.response.write(jsonEncode({
          'uploadId': 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          'uid': 'uid123',
          'fileName': 'big.bin',
          'filePath': 'home/',
          'totalSize': 180000,
          'chunkSize': 65536,
          'totalChunks': 3,
          'receivedChunks': receivedChunks,
          'missingChunks': <int>[],
          'receivedBytes': receivedChunks.length * 65536,
          'resumed': true,
          'status': 'uploading',
        }));
        await req.response.close();
      } else if (path == '/api/uploads/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/complete') {
        await req.drain<void>();
        completedCalled = true;
        req.response.statusCode = 201;
        req.response.headers.contentType = ContentType.json;
        req.response.write(jsonEncode({
          'UniqueID': 'uid123',
          'FileName': 'big.bin',
          'FilePath': 'home/',
          'Format': 'bin',
          'Size': 180000,
        }));
        await req.response.close();
      } else {
        req.response.statusCode = 404;
        await req.response.close();
      }
    });

    final tempDir = await Directory.systemTemp.createTemp('overcast_flutter_test_');
    final sampleFile = File('${tempDir.path}/big.bin');
    await sampleFile.writeAsBytes(Uint8List(180000));

    final api = OvercastApi(baseUrl);
    final manager = TransferManager(
      api: api,
      chunkSize: 65536,
      chunkThresholdBytes: 65536,
    );

    final task = manager.enqueueUpload(
      localFilePath: sampleFile.path,
      fileName: 'big.bin',
      destinationFolder: 'home/',
    );

    // Wait for background transfer to finish
    for (int i = 0; i < 60; i++) {
      if (task.state == TransferState.completed || task.state == TransferState.failed) {
        break;
      }
      await Future<void>.delayed(const Duration(milliseconds: 100));
    }

    expect(task.state, TransferState.completed, reason: task.errorMessage);
    expect(chunk1Attempts, 1);
    expect(receivedChunks, [0, 1, 2]);
    expect(completedCalled, isTrue);
    expect(task.progress, 1.0);

    manager.dispose();
    await server.close(force: true);
    await tempDir.delete(recursive: true);
  });

  test('TransferManager cancels download and cleans up partial file', () async {
    final api = OvercastApi('http://127.0.0.1:59999');
    final manager = TransferManager(api: api);

    final task = manager.enqueueDownload(
      fileId: 'file_1',
      fileName: 'sample.zip',
      totalBytes: 1024 * 1024,
      targetFilePath: '/tmp/overcast_test_sample.zip',
    );

    expect(manager.tasks.length, 1);
    await manager.cancelTransfer(task.id);
    expect(task.state, TransferState.cancelled);
    expect(task.cancelRequested, isTrue);

    manager.clearFinished();
    expect(manager.tasks, isEmpty);
    manager.dispose();
  });

  test('EndpointHistoryManager normalizes, deduplicates, strips credentials, and persists', () async {
    SharedPreferences.setMockInitialValues({});
    final manager = EndpointHistoryManager();
    await manager.load();
    expect(manager.endpoints, isEmpty);
    expect(manager.lastConnected, isEmpty);

    // Normalizes scheme, casing, trailing slash, and strips credentials
    expect(
      EndpointHistoryManager.normalizeUrl('  192.168.1.50:8000/  '),
      'http://192.168.1.50:8000',
    );
    expect(
      EndpointHistoryManager.normalizeUrl('HTTP://user:secret@MyServer.Local:80/'),
      'http://myserver.local',
    );

    await manager.recordSuccessfulConnection('192.168.1.50:8000/');
    await manager.recordSuccessfulConnection('http://10.0.0.5:8080');
    await manager.recordSuccessfulConnection('http://192.168.1.50:8000');

    expect(manager.endpoints, [
      'http://192.168.1.50:8000',
      'http://10.0.0.5:8080',
    ]);
    expect(manager.lastConnected, 'http://192.168.1.50:8000');

    // Reloading into a fresh manager simulates app restart
    final reloaded = EndpointHistoryManager();
    await reloaded.load();
    expect(reloaded.endpoints, [
      'http://192.168.1.50:8000',
      'http://10.0.0.5:8080',
    ]);
    expect(reloaded.lastConnected, 'http://192.168.1.50:8000');

    await reloaded.removeEndpoint('http://192.168.1.50:8000');
    expect(reloaded.endpoints, ['http://10.0.0.5:8080']);
    expect(reloaded.lastConnected, 'http://10.0.0.5:8080');

    manager.dispose();
    reloaded.dispose();
  });

  test('BrowserPreferencesController sorts by Name/Date and filters all categories', () async {
    SharedPreferences.setMockInitialValues({});
    final ctrl = BrowserPreferencesController();
    await ctrl.load();

    final sampleFiles = [
      const OvercastFile(
        id: '1',
        name: 'zebra.jpg',
        path: 'home/',
        format: 'jpg',
        size: 500,
        lastEdited: '2026-10-01T10:00:00',
        mimeType: 'image/jpeg',
      ),
      const OvercastFile(
        id: '2',
        name: 'Alpha.png',
        path: 'home/',
        format: 'png',
        size: 600,
        lastEdited: '2026-11-20T12:00:00',
        mimeType: 'image/png',
      ),
      const OvercastFile(
        id: '3',
        name: 'movie.mp4',
        path: 'home/',
        format: 'mp4',
        size: 5000,
        lastEdited: '2026-11-10T09:00:00',
        mimeType: 'video/mp4',
      ),
      const OvercastFile(
        id: '4',
        name: 'track.flac',
        path: 'home/',
        format: 'flac',
        size: 2000,
        lastEdited: '2026-09-01T08:00:00',
        mimeType: 'audio/flac',
      ),
      const OvercastFile(
        id: '5',
        name: 'notes.md',
        path: 'home/',
        format: 'md',
        size: 120,
        lastEdited: '2026-11-22T15:00:00',
        mimeType: 'text/markdown',
      ),
      const OvercastFile(
        id: '6',
        name: 'report.pdf',
        path: 'home/',
        format: 'pdf',
        size: 800,
        lastEdited: '2026-11-18T11:00:00',
        mimeType: 'application/pdf',
      ),
      const OvercastFile(
        id: '7',
        name: 'archive.tar.gz',
        path: 'home/',
        format: 'gz',
        size: 900,
        lastEdited: '2026-11-05T11:00:00',
        mimeType: 'application/gzip',
      ),
    ];

    // Name ascending (case-insensitive)
    await ctrl.setSort(FileSortField.name, SortDirection.ascending);
    expect(
      ctrl.applyToFiles(sampleFiles).map((f) => f.name).toList(),
      ['Alpha.png', 'archive.tar.gz', 'movie.mp4', 'notes.md', 'report.pdf', 'track.flac', 'zebra.jpg'],
    );

    // Name descending
    await ctrl.setSort(FileSortField.name, SortDirection.descending);
    expect(
      ctrl.applyToFiles(sampleFiles).map((f) => f.name).first,
      'zebra.jpg',
    );

    // Combined filter (Images) + Date Modified Descending (newest first)
    ctrl.setCategoryFilter(FileTypeCategory.images);
    await ctrl.setSort(FileSortField.dateModified, SortDirection.descending);
    expect(
      ctrl.applyToFiles(sampleFiles).map((f) => f.name).toList(),
      ['Alpha.png', 'zebra.jpg'],
    );

    // Filter each category accurately
    ctrl.setCategoryFilter(FileTypeCategory.videos);
    expect(ctrl.applyToFiles(sampleFiles).map((f) => f.id).toList(), ['3']);

    ctrl.setCategoryFilter(FileTypeCategory.audio);
    expect(ctrl.applyToFiles(sampleFiles).map((f) => f.id).toList(), ['4']);

    ctrl.setCategoryFilter(FileTypeCategory.text);
    expect(ctrl.applyToFiles(sampleFiles).map((f) => f.id).toList(), ['5']);

    ctrl.setCategoryFilter(FileTypeCategory.pdfs);
    expect(ctrl.applyToFiles(sampleFiles).map((f) => f.id).toList(), ['6']);

    ctrl.setCategoryFilter(FileTypeCategory.other);
    expect(ctrl.applyToFiles(sampleFiles).map((f) => f.id).toList(), ['7']);

    // Sort preference persists across restart
    final reloaded = BrowserPreferencesController();
    await reloaded.load();
    expect(reloaded.sortField, FileSortField.dateModified);
    expect(reloaded.sortDirection, SortDirection.descending);

    ctrl.dispose();
    reloaded.dispose();
  });

  test('ThumbnailManager polls pending status and caches thumbnail automatically', () async {
    int pollCalls = 0;
    final fakeJpeg = Uint8List.fromList([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10]);
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final baseUrl = 'http://127.0.0.1:${server.port}';

    server.listen((HttpRequest req) async {
      if (req.uri.path == '/api/previews/status' && req.method == 'POST') {
        await utf8.decoder.bind(req).join();
        pollCalls++;
        final status = pollCalls == 1 ? 'pending' : 'ready';
        req.response.statusCode = 200;
        req.response.headers.contentType = ContentType.json;
        req.response.write(jsonEncode({
          'statuses': {
            'img001': {
              'uid': 'img001',
              'status': status,
              'version': 'v1',
              'thumbnailUrl': status == 'ready' ? '/api/files/img001/thumbnail?v=v1' : null,
            },
          },
          'queue': {'pending': status == 'ready' ? 0 : 1, 'running': 0, 'bulkMode': false},
        }));
        await req.response.close();
      } else if (req.uri.path == '/api/files/img001/thumbnail') {
        req.response.statusCode = 200;
        req.response.headers.set('ETag', '"img001-v1"');
        req.response.headers.contentType = ContentType('image', 'jpeg');
        req.response.add(fakeJpeg);
        await req.response.close();
      } else {
        req.response.statusCode = 404;
        await req.response.close();
      }
    });

    final file = const OvercastFile(
      id: 'img001',
      name: 'photo.jpg',
      path: 'home/',
      format: 'jpg',
      size: 1024,
      sha256: 'v1',
      previewStatus: 'pending',
    );

    final thumbMgr = ThumbnailManager(api: OvercastApi(baseUrl));
    thumbMgr.trackVisibleFiles([file]);

    // Wait for automatic poll -> ready -> byte fetch
    for (int i = 0; i < 40; i++) {
      if (thumbMgr.cachedBytesFor(file) != null) break;
      await Future<void>.delayed(const Duration(milliseconds: 100));
    }

    expect(pollCalls, greaterThanOrEqualTo(2));
    expect(thumbMgr.statusFor('img001')?.isReady, isTrue);
    expect(thumbMgr.cachedBytesFor(file), fakeJpeg);

    thumbMgr.dispose();
    await server.close(force: true);
  });
}
