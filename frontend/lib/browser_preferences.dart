import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'models.dart';

enum FileSortField {
  name,
  dateModified,
}

enum SortDirection {
  ascending,
  descending,
}

enum FileTypeCategory {
  all,
  images,
  videos,
  audio,
  text,
  pdfs,
  other,
}

extension FileSortFieldLabel on FileSortField {
  String get label {
    switch (this) {
      case FileSortField.name:
        return 'File Name';
      case FileSortField.dateModified:
        return 'Date Modified';
    }
  }

  String get shortLabel {
    switch (this) {
      case FileSortField.name:
        return 'Name';
      case FileSortField.dateModified:
        return 'Modified';
    }
  }
}

extension FileTypeCategoryLabel on FileTypeCategory {
  String get label {
    switch (this) {
      case FileTypeCategory.all:
        return 'All Files';
      case FileTypeCategory.images:
        return 'Images';
      case FileTypeCategory.videos:
        return 'Videos';
      case FileTypeCategory.audio:
        return 'Audio';
      case FileTypeCategory.text:
        return 'Text Documents';
      case FileTypeCategory.pdfs:
        return 'PDFs';
      case FileTypeCategory.other:
        return 'Other Files';
    }
  }
}

/// Centralized sorting and file-type filtering controller for Overcast.
class BrowserPreferencesController extends ChangeNotifier {
  static const String _sortFieldKey = 'overcast_sort_field';
  static const String _sortDirectionKey = 'overcast_sort_direction';

  FileSortField _sortField = FileSortField.name;
  SortDirection _sortDirection = SortDirection.ascending;
  FileTypeCategory _categoryFilter = FileTypeCategory.all;
  SharedPreferences? _prefs;

  FileSortField get sortField => _sortField;
  SortDirection get sortDirection => _sortDirection;
  FileTypeCategory get categoryFilter => _categoryFilter;

  Future<void> load([SharedPreferences? existingPrefs]) async {
    _prefs = existingPrefs ?? await SharedPreferences.getInstance();
    final savedField = _prefs!.getString(_sortFieldKey);
    final savedDir = _prefs!.getString(_sortDirectionKey);

    if (savedField == 'dateModified') {
      _sortField = FileSortField.dateModified;
    } else {
      _sortField = FileSortField.name;
    }

    if (savedDir == 'descending') {
      _sortDirection = SortDirection.descending;
    } else {
      _sortDirection = SortDirection.ascending;
    }
    notifyListeners();
  }

  Future<void> setSort(FileSortField field, SortDirection direction) async {
    if (_sortField == field && _sortDirection == direction) return;
    _sortField = field;
    _sortDirection = direction;
    notifyListeners();
    final prefs = _prefs ?? await SharedPreferences.getInstance();
    _prefs = prefs;
    await prefs.setString(_sortFieldKey, field.name);
    await prefs.setString(_sortDirectionKey, direction.name);
  }

  Future<void> setSortField(FileSortField field) async {
    if (_sortField == field) {
      await toggleDirection();
      return;
    }
    final defaultDir = field == FileSortField.dateModified
        ? SortDirection.descending
        : SortDirection.ascending;
    await setSort(field, defaultDir);
  }

  Future<void> toggleDirection() async {
    final next = _sortDirection == SortDirection.ascending
        ? SortDirection.descending
        : SortDirection.ascending;
    await setSort(_sortField, next);
  }

  void setCategoryFilter(FileTypeCategory category) {
    if (_categoryFilter == category) return;
    _categoryFilter = category;
    notifyListeners();
  }

  /// Classifies a file using MIME type and reliable metadata.
  static FileTypeCategory classifyFile(OvercastFile file) {
    if (file.isImage) return FileTypeCategory.images;
    if (file.isVideo) return FileTypeCategory.videos;
    if (file.isAudio) return FileTypeCategory.audio;
    if (file.isPdf) return FileTypeCategory.pdfs;
    if (file.isText) return FileTypeCategory.text;
    return FileTypeCategory.other;
  }

  bool matchesCategory(OvercastFile file) {
    if (_categoryFilter == FileTypeCategory.all) return true;
    return classifyFile(file) == _categoryFilter;
  }

  /// Applies search query, active file-type category filter, and active sort rule.
  List<OvercastFile> applyToFiles(
    List<OvercastFile> source, {
    String query = '',
  }) {
    final q = query.trim().toLowerCase();
    final list = source.where((f) {
      if (q.isNotEmpty && !f.name.toLowerCase().contains(q)) {
        return false;
      }
      return matchesCategory(f);
    }).toList();

    final ascending = _sortDirection == SortDirection.ascending;
    list.sort((a, b) {
      int cmp;
      switch (_sortField) {
        case FileSortField.name:
          cmp = a.name.toLowerCase().compareTo(b.name.toLowerCase());
          if (cmp == 0) cmp = a.name.compareTo(b.name);
          break;
        case FileSortField.dateModified:
          final da = a.modifiedDateTime ?? DateTime.fromMillisecondsSinceEpoch(0);
          final db = b.modifiedDateTime ?? DateTime.fromMillisecondsSinceEpoch(0);
          cmp = da.compareTo(db);
          if (cmp == 0) {
            cmp = a.name.toLowerCase().compareTo(b.name.toLowerCase());
          }
          break;
      }
      return ascending ? cmp : -cmp;
    });
    return list;
  }

  /// Sorts folder names using the active sort rule while keeping folders navigable.
  List<String> sortFolders(
    List<String> folderNames, {
    required String currentPath,
    required List<OvercastFile> allFiles,
  }) {
    final list = List<String>.from(folderNames);
    final ascending = _sortDirection == SortDirection.ascending;
    final prefix = currentPath.endsWith('/') ? currentPath : '$currentPath/';

    if (_sortField == FileSortField.name) {
      list.sort((a, b) {
        final cmp = a.toLowerCase().compareTo(b.toLowerCase());
        return ascending ? cmp : -cmp;
      });
      return list;
    }

    // For Date Modified sort, compute latest modified timestamp among files inside each folder
    final latestByFolder = <String, DateTime>{};
    for (final name in list) {
      final folderPrefix = '$prefix$name/';
      DateTime latest = DateTime.fromMillisecondsSinceEpoch(0);
      for (final f in allFiles) {
        if (f.path.startsWith(folderPrefix)) {
          final dt = f.modifiedDateTime;
          if (dt != null && dt.isAfter(latest)) {
            latest = dt;
          }
        }
      }
      latestByFolder[name] = latest;
    }

    list.sort((a, b) {
      final da = latestByFolder[a] ?? DateTime.fromMillisecondsSinceEpoch(0);
      final db = latestByFolder[b] ?? DateTime.fromMillisecondsSinceEpoch(0);
      var cmp = da.compareTo(db);
      if (cmp == 0) {
        cmp = a.toLowerCase().compareTo(b.toLowerCase());
      }
      return ascending ? cmp : -cmp;
    });
    return list;
  }
}

