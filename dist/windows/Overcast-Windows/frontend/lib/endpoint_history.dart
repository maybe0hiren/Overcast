import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// Persists and manages previously used Overcast backend endpoints locally.
/// - Normalizes URLs and removes duplicates.
/// - Never saves credentials or auth tokens in endpoint history.
/// - Never hardcodes a server IP address.
/// - Only marks an endpoint as last-connected after a verified successful connection.
class EndpointHistoryManager extends ChangeNotifier {
  static const String _historyKey = 'overcast_endpoint_history';
  static const String _lastConnectedKey = 'overcast_last_connected_endpoint';
  static const String _legacyServerKey = 'server';
  static const int maxHistoryEntries = 20;

  final List<String> _endpoints = [];
  String _lastConnected = '';
  SharedPreferences? _prefs;

  List<String> get endpoints => List.unmodifiable(_endpoints);
  String get lastConnected => _lastConnected;

  /// Normalizes a backend endpoint URL cleanly:
  /// - Trims whitespace
  /// - Prepends `http://` if no scheme is given
  /// - Strips embedded userinfo/passwords/query/fragments
  /// - Lowercases scheme & host, strips trailing slashes
  /// Returns `null` if invalid.
  static String? normalizeUrl(String raw) {
    var trimmed = raw.trim();
    if (trimmed.isEmpty) return null;

    if (!RegExp(r'^https?://', caseSensitive: false).hasMatch(trimmed)) {
      trimmed = 'http://$trimmed';
    }

    final uri = Uri.tryParse(trimmed);
    if (uri == null || !uri.hasScheme || uri.host.isEmpty) {
      return null;
    }

    final scheme = uri.scheme.toLowerCase();
    if (scheme != 'http' && scheme != 'https') {
      return null;
    }

    final host = uri.host.toLowerCase();
    final includePort = uri.hasPort &&
        !((scheme == 'http' && uri.port == 80) ||
            (scheme == 'https' && uri.port == 443));
    final portSuffix = includePort ? ':${uri.port}' : '';

    var pathPart = uri.path.replaceFirst(RegExp(r'/+$'), '');
    if (pathPart == '/') pathPart = '';

    // Intentionally omit userInfo, query, and fragment so no tokens/passwords are stored
    return '$scheme://$host$portSuffix$pathPart';
  }

  Future<void> load([SharedPreferences? existingPrefs]) async {
    _prefs = existingPrefs ?? await SharedPreferences.getInstance();
    final savedList = _prefs!.getStringList(_historyKey) ?? const <String>[];
    final last = _prefs!.getString(_lastConnectedKey) ??
        _prefs!.getString(_legacyServerKey) ??
        '';

    _endpoints.clear();
    final seen = <String>{};

    final normalizedLast = normalizeUrl(last);
    if (normalizedLast != null) {
      _lastConnected = normalizedLast;
      _endpoints.add(normalizedLast);
      seen.add(normalizedLast);
    } else {
      _lastConnected = '';
    }

    for (final entry in savedList) {
      final norm = normalizeUrl(entry);
      if (norm != null && !seen.contains(norm)) {
        seen.add(norm);
        _endpoints.add(norm);
      }
    }

    notifyListeners();
  }

  /// Records a verified successful connection: promotes endpoint to top and
  /// updates the last successfully connected endpoint.
  Future<String?> recordSuccessfulConnection(String rawUrl) async {
    final normalized = normalizeUrl(rawUrl);
    if (normalized == null) return null;

    _endpoints.remove(normalized);
    _endpoints.insert(0, normalized);
    if (_endpoints.length > maxHistoryEntries) {
      _endpoints.removeRange(maxHistoryEntries, _endpoints.length);
    }
    _lastConnected = normalized;

    await _persist();
    notifyListeners();
    return normalized;
  }

  /// Removes an endpoint from saved history.
  Future<void> removeEndpoint(String rawUrl) async {
    final normalized = normalizeUrl(rawUrl) ?? rawUrl.trim();
    final removed = _endpoints.remove(normalized);
    if (!removed) return;

    if (_lastConnected == normalized) {
      _lastConnected = _endpoints.isNotEmpty ? _endpoints.first : '';
    }

    await _persist();
    notifyListeners();
  }

  Future<void> _persist() async {
    final prefs = _prefs ?? await SharedPreferences.getInstance();
    _prefs = prefs;
    await prefs.setStringList(_historyKey, _endpoints);
    await prefs.setString(_lastConnectedKey, _lastConnected);
    await prefs.setString(_legacyServerKey, _lastConnected);
  }
}

