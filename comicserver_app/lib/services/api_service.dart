import 'dart:async';
import 'dart:convert';
import 'dart:io' show HttpException, SocketException;
import 'package:firebase_database/firebase_database.dart';
import 'package:flutter/foundation.dart';   // ValueNotifier
import 'package:flutter_cache_manager/flutter_cache_manager.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import '../models/book.dart';
import 'firebase_signaling.dart';
import 'http_pinned_client.dart';
import 'webrtc_service.dart';

/// keep-alive でプールに残っていた接続が、サーバー側では既に閉じられていた
/// 時の失敗かどうかを判定する。
///
/// HTTP/1.1 の keep-alive はサーバーが好きな時に接続を切れるが、dart:io の
/// HttpClient はプールから取り出した接続が死んでいても張り直さず、GET の
/// 再送もしない。サーバー(uvicorn)の既定は5秒で切る / dart:io のプールは
/// 15秒保持するので、その差の10秒間に来た最初のリクエストは必ず
/// 「Connection closed before full header was received」で即死する。
///
/// 判定は経過時間で行う。まだ一度もネットワークを往復していない（1秒未満で
/// 通信例外）なら、経路が死んだのではなく掴んだ接続が古かっただけなので、
/// 張り直せば直る。逆に本当に経路が死んでいる時は接続試行に時間がかかるため
/// ここには該当せず、従来どおりの回復処理へ進む。
bool _looksLikeStaleConnection(Object e, Stopwatch sw) =>
    sw.elapsedMilliseconds < 1000 &&
    (e is http.ClientException || e is HttpException || e is SocketException);

/// 寝ていた接続を掴んで即死した時だけ、張り直して取り直す。
///
/// 本命の対策は makePinnedClient の idleTimeout 短縮（死んだ接続をプールに
/// 残さない）で、こちらはその取りこぼし用の保険。keep-alive を4秒より短く
/// 切るサーバーや中継（トンネル等）、タイマーがずれた時の境界を拾う。
///
/// 1回では足りない。プールには死んだ接続が複数溜まっていることがあり、
/// 実測では2本続けて掴まされた。1本あたり数ミリ秒で落ちるので、
/// 数回回しても体感には出ない。参照系(GET/POST)なので再送して安全。
Future<T> _retryOnStaleConnection<T>(Future<T> Function() send,
    {int maxRetry = 3}) async {
  var tries = 0;
  while (true) {
    final sw = Stopwatch()..start();
    try {
      return await send();
    } catch (e) {
      if (tries >= maxRetry || !_looksLikeStaleConnection(e, sw)) rethrow;
      tries++;
    }
  }
}

/// HttpFileService にダウンロードタイムアウトを付与するラッパー。
/// flutter_cache_manager のデフォルトはタイムアウト無し（ハングが永続する）。
///
/// あわせて「寝ていた接続を掴んで即死した」時だけ取り直す。
/// ページ画像は _getWithRecovery を通らないため、ここで拾わないと
/// CachedNetworkImage の errorWidget（ブロークンアイコン）に直行する。
/// 本を開いた直後の1ページ目は、書棚の表紙取得から数秒〜十数秒空いた後の
/// 最初の1本になりやすく、ここが一番の当たり所だった。
class _TimeoutFileService implements FileService {
  final FileService _inner;
  const _TimeoutFileService(this._inner);

  @override
  int get concurrentFetches => _inner.concurrentFetches;

  @override
  set concurrentFetches(int value) => _inner.concurrentFetches = value;

  @override
  Future<FileServiceResponse> get(String url,
          {Map<String, String>? headers}) =>
      _retryOnStaleConnection(() =>
          _inner.get(url, headers: headers).timeout(const Duration(seconds: 10)));
}

class ApiService {
  String baseUrl;
  String token;              // 認証トークン（LANペアリングで受け取る or 手動入力）
  List<String> candidates;   // HTTP接続先候補（LAN直 / IPv6 など）。繋ぎ直しでレースする
  bool viaWebRtc;            // 現在 baseUrl がWebRTCローカルプロキシ(loopback)を指しているか

  // WebRTC P2P を張り直すための材料（prefsから渡す）。HTTP全滅時の保険。
  String? roomId;
  String? turnUrl;
  String? turnUsername;
  String? turnCredential;

  /// 再接続中に画面下部へ出すステータス文言。null=非表示。UIが購読する。
  final ValueNotifier<String?> status = ValueNotifier<String?>(null);

  /// 接続方式(LAN/IPv6/IPv4/WebRTC)が切り替わるたびに通知する。UIの「接続状況」表示用。
  final ValueNotifier<int> connectionVersion = ValueNotifier<int>(0);
  void _bumpConnectionVersion() => connectionVersion.value++;

  late final http.Client _client;
  late final CacheManager cacheManager;

  /// 表紙専用の保存場所。ページ画像（[cacheManager]）とは分けてある。
  ///
  /// 以前は表紙もページも同じ2000件の枠に入っていたので、本を数冊読むと
  /// 古い表紙から押し出され、本棚を開くたびにサーバーから取り直していた。
  /// 表紙は1枚十数KB（200x280のJPEG）なので、1万件でも百数十MBで済む。
  late final CacheManager coverCacheManager;

  /// どのサーバーの表紙かを見分ける印（[coverCacheKeyFor]参照）。
  late final String _serverKey;

  Future<bool>? _reconnectInFlight;   // 同時多発の繋ぎ直しを1本に集約
  StreamSubscription<Map<String, dynamic>>? _hostWatcher; // 直結アップグレード監視
  bool _upgrading = false;            // _onHostUpdate の多重実行防止

  // 安定維持のための状態（不安定モバイル回線対策）。
  DateTime _lastHostFetch =
      DateTime.fromMillisecondsSinceEpoch(0); // Firebase host読取スロットルの基点
  int _httpFailStreak = 0;            // 直結HTTPの連続全滅回数（WebRTC転落のヒステリシス）

  /// 現在の接続方式を画面表示用に判定する（設定画面の「接続状況」表示用）。
  /// サーバー側の_conn_type()と違い、クライアントは自分のIPv6prefixしか知らないので
  /// LAN(IPv6)とIPv6外部の区別はできない（簡易判定）。
  String get connectionLabel {
    if (viaWebRtc) return 'WebRTC（P2P経由）';
    final host = Uri.tryParse(baseUrl)?.host ?? baseUrl;
    if (host.contains(':')) return 'IPv6直結';
    final parts = host.split('.').map(int.tryParse).toList();
    if (parts.length == 4 && parts.every((p) => p != null)) {
      final a = parts[0]!, b = parts[1]!;
      if (a == 127 || a == 10 || (a == 172 && b >= 16 && b <= 31) || (a == 192 && b == 168)) {
        return 'LAN直結（Wi-Fi）';
      }
    }
    return 'IPv4直結（外部）';
  }

  ApiService({
    required this.baseUrl,
    required this.token,
    List<String>? candidates,
    this.roomId,
    this.turnUrl,
    this.turnUsername,
    this.turnCredential,
    this.viaWebRtc = false,
    String certFingerprint = '',
  }) : candidates =
            (candidates == null || candidates.isEmpty) ? [baseUrl] : candidates {
    _client = makePinnedClient(certFingerprint);
    cacheManager = CacheManager(Config(
      'comicPageCache',
      stalePeriod: const Duration(days: 90),
      maxNrOfCacheObjects: 2000,
      fileService: _TimeoutFileService(
          HttpFileService(httpClient: makePinnedClient(certFingerprint))),
    ));
    coverCacheManager = CacheManager(Config(
      'comicCoverCache',
      stalePeriod: const Duration(days: 365),
      maxNrOfCacheObjects: 10000,
      fileService: _TimeoutFileService(
          HttpFileService(httpClient: makePinnedClient(certFingerprint))),
    ));
    _serverKey = serverKeyFor(
        certFingerprint: certFingerprint, primaryUrl: this.candidates.first);
    if (viaWebRtc) _startHostWatcher();
  }

  void dispose() => _stopHostWatcher();

  String get _auth => 'Bearer $token';

  Map<String, String> get headers => {'Authorization': _auth};

  String coverUrl(String bookId) => '$baseUrl/api/books/$bookId/cover';

  /// 表紙を端末に保存する時の目印。URLではなく「どのサーバーの、どの本か」。
  String coverCacheKey(String bookId) =>
      coverCacheKeyFor(serverKey: _serverKey, bookId: bookId);
  String pageUrl(String bookId, int page) =>
      '$baseUrl/api/books/$bookId/pages/$page';

  /// フィルムストリップ用の小さいページ画像。
  /// `?w=` を解釈しない旧サーバーは通常サイズを返すだけなので、そのまま動く
  /// （表示はどちらでも同じ・通信量が減るのは対応サーバーのときだけ）。
  String pageThumbUrl(String bookId, int page, int width) =>
      '$baseUrl/api/books/$bookId/pages/$page?w=$width';

  Future<bool> testConnection() async {
    try {
      final res = await _client
          .get(Uri.parse('$baseUrl/api/status'), headers: headers)
          .timeout(const Duration(seconds: 5));
      return res.statusCode == 200;
    } catch (_) {
      return false;
    }
  }

  /// 候補 baseUrl 群に /api/status を同時に投げ、最初に成功したものを返す（Happy Eyeballs）。
  /// 家ではLAN直、外出先ではIPv6/VPN が自動的に勝つ。全滅なら null。
  static Future<String?> resolveBaseUrl(
    List<String> candidates,
    String token, {
    String certFingerprint = '',
    Duration timeout = const Duration(seconds: 4),
  }) async {
    if (candidates.isEmpty) return null;
    final auth = 'Bearer $token';
    final completer = Completer<String?>();
    int remaining = candidates.length;

    for (final base in candidates) {
      () async {
        String? ok;
        final client = makePinnedClient(certFingerprint);
        try {
          final res = await client
              .get(Uri.parse('$base/api/status'),
                  headers: {'Authorization': auth})
              .timeout(timeout);
          if (res.statusCode == 200) ok = base;
        } catch (_) {/* この候補は不通 */} finally {
          client.close();
        }
        if (ok != null) {
          if (!completer.isCompleted) completer.complete(ok); // 最初の成功で確定
        } else {
          remaining--;
          if (remaining == 0 && !completer.isCompleted) completer.complete(null);
        }
      }();
    }
    return completer.future;
  }

  /// WebRTC経路が死んでいるか（ローカルプロキシは生きていても切断後は404を返す）。
  bool get _transportDead => viaWebRtc && !WebRtcService.instance.isConnected;

  /// 経路が死んでいれば HTTP候補→WebRTC の順で繋ぎ直す。生きていれば即true。
  /// バックグラウンド復帰時や通信失敗時に呼ぶ（常駐せずオンデマンド）。
  /// 同時に何度呼ばれても張り直しは1回に集約する。
  Future<bool> reconnect() {
    final inflight = _reconnectInFlight;
    if (inflight != null) return inflight;
    final f = _doReconnect();
    _reconnectInFlight = f;
    f.whenComplete(() => _reconnectInFlight = null);
    return f;
  }

  Future<bool> _doReconnect() async {
    // 現行経路が生きていれば張り直さない（resume時の無駄な再接続・バナー点滅を防ぐ）。
    // モバイル回線の一時的な輻輳で1回pingが落ちても経路は生きていることが多いので、
    // 寛容な死活判定（数回試行）で「本当に死んだ」時だけ繋ぎ直しへ進む。
    final wasDirect = !viaWebRtc;
    if (!_transportDead && await _pingResilient(baseUrl)) {
      _httpFailStreak = 0;           // 直結が生きていた → 転落カウンタをリセット
      return true;
    }

    status.value = '再接続中…';
    try {
      // 1) HTTP候補（LAN/IPv6）をレース。自宅Wi-Fiに戻った等で勝つ。
      // 画面復帰直後はOS（Samsung等のバッテリー最適化）がバックグラウンド通信を
      // まだ解除し切っていない場合があるため、1回失敗しても即WebRTCに倒さず
      // 少し待ってもう一度だけレースし直す（無駄なP2P切替・不安定化を防ぐ）。
      var working = await resolveBaseUrl(candidates, token);
      if (working == null) {
        await Future.delayed(const Duration(seconds: 2));
        working = await resolveBaseUrl(candidates, token);
      }
      // 2) 持っている候補が全滅 → Firebaseに問い合わせて最新IPv6/IPv4を取得し再レース。
      // PCのIPv6は数時間おきにローテーションする(Windowsのプライバシー一時アドレス)ため、
      // 接続中に変わっていると古い候補は本当に届かない。サーバーは60秒ごとに最新値を
      // Firebaseへ書き込んでいるので、ここで読みに行けばWebRTC交渉なしに直結を保てる。
      // ただしFirebase読み取りはダウンロード課金が発生するため、不安定回線で毎回の失敗ごとに
      // 叩かないよう最短60秒間隔にスロットルする（IPローテーションは数時間周期なので十分）。
      if (working == null && (roomId ?? '').isNotEmpty) {
        final now = DateTime.now();
        if (now.difference(_lastHostFetch) > const Duration(seconds: 60)) {
          _lastHostFetch = now;
          final host = await FirebaseSignaling.readServerHost(roomId!);
          if (host != null) {
            final freshCands = _candidatesFromHost(host);
            for (final c in freshCands) {
              if (!candidates.contains(c)) candidates.add(c);
            }
            if (freshCands.isNotEmpty) {
              working = await resolveBaseUrl(freshCands, token);
            }
          }
        }
      }
      if (working != null) {
        if (viaWebRtc) await WebRtcService.instance.dispose();  // 古いP2Pを片付け
        baseUrl = working;
        viaWebRtc = false;
        _httpFailStreak = 0;
        _stopHostWatcher();
        _bumpConnectionVersion();
        return true;
      }

      // 3) HTTP直結が取れなかった。WebRTCへ倒すのはヒステリシス付き。
      // 直結中の一時的な不調で即WebRTCに落ちると体感が不安定になるため、
      // 直結からの転落は「連続3回失敗」して初めて許可する（それまでは現状の直結URLを
      // 据え置き、回線が戻れば次回の_pingResilientで復帰＝WebRTC交渉もFirebaseも使わない）。
      // 既にWebRTC上で死んでいた場合（wasDirect=false）は猶予なく即再確立する。
      _httpFailStreak++;
      final allowWebRtc = !wasDirect || _httpFailStreak >= 3;
      if (allowWebRtc && (roomId ?? '').isNotEmpty) {
        status.value = 'P2Pで再接続中…';
        final localUrl = await WebRtcService.instance.connect(
          roomId: roomId!,
          authToken: token,
          turnUrl: turnUrl,
          turnUsername: turnUsername,
          turnCredential: turnCredential,
        );
        if (localUrl != null) {
          baseUrl = localUrl;
          viaWebRtc = true;
          _httpFailStreak = 0;
          _startHostWatcher(); // IPv4/IPv6が復活したら自動で直結に切り替える
          _bumpConnectionVersion();
          return true;
        }
      }
      return false;
    } finally {
      status.value = null;   // バナーを消す（失敗時は呼び出し側がエラー表示を出す）
    }
  }

  /// モバイル回線の一時的な輻輳で1回のpingが落ちても経路自体は生きていることが多い。
  /// 短い間隔で数回試し、全滅した時だけ「経路が死んだ」と判定する（誤った再接続を防ぐ）。
  Future<bool> _pingResilient(String base) async {
    for (int i = 0; i < 3; i++) {
      if (await _ping(base)) return true;
      if (i < 2) await Future.delayed(const Duration(milliseconds: 600));
    }
    return false;
  }

  // ── 直結アップグレード監視 ──────────────────────────────────────────────────
  // WebRTC接続中にサーバーがFirebaseの rooms/{id}/host を更新したとき、
  // IPv4/IPv6直結が使えるなら静かにHTTPへ切り替える。
  // Firebase onValue はSSEプッシュ型（ポーリングではない）。

  void _startHostWatcher() {
    if ((roomId ?? '').isEmpty) return;
    _hostWatcher?.cancel();
    final sig = FirebaseSignaling(FirebaseDatabase.instance, roomId!);
    _hostWatcher = sig.watchHost().listen(_onHostUpdate);
  }

  void _stopHostWatcher() {
    _hostWatcher?.cancel();
    _hostWatcher = null;
    _upgrading = false;
  }

  /// Firebaseのhostレコード({ipv6, ipv4, ipv4_port})からHTTP候補URLを組み立てる。
  List<String> _candidatesFromHost(Map<String, dynamic> host) {
    final ipv6 = (host['ipv6'] ?? '').toString();
    final ipv4 = (host['ipv4'] ?? '').toString();
    final p4   = (host['ipv4_port'] as num?)?.toInt() ?? 0;
    final port = _portFromCandidates();
    return <String>[
      if (ipv6.isNotEmpty) 'https://[$ipv6]:$port',
      if (ipv4.isNotEmpty && p4 > 0) 'https://$ipv4:$p4',
    ];
  }

  Future<void> _onHostUpdate(Map<String, dynamic> host) async {
    if (!viaWebRtc) { _stopHostWatcher(); return; }
    if (_upgrading) return;
    _upgrading = true;
    try {
      final newCands = _candidatesFromHost(host);
      // 元のLAN/直結候補も一緒にレースする。これが無いと、画面ON直後の一時的な
      // 通信制限などで一度WebRTCに落ちた後、同じLANに戻ってもFirebaseのhost更新
      // （IPv6/IPv4グローバルのみ）でしか直結に戻れず、LANへは永久に戻れなくなる。
      for (final c in candidates) {
        if (!newCands.contains(c)) newCands.add(c);
      }
      if (newCands.isEmpty) return;

      final working = await resolveBaseUrl(newCands, token);
      if (working == null || !viaWebRtc) return;

      await WebRtcService.instance.dispose();
      baseUrl   = working;
      viaWebRtc = false;
      for (final c in newCands) {
        if (!candidates.contains(c)) candidates.add(c);
      }
      _stopHostWatcher();
      _bumpConnectionVersion();
      status.value = '直結接続に切り替えました';
      Future.delayed(const Duration(seconds: 3), () => status.value = null);
    } finally {
      _upgrading = false;
    }
  }

  int _portFromCandidates() {
    for (final c in candidates) {
      final u = Uri.tryParse(c);
      if (u != null && u.hasPort) return u.port;
    }
    return 8765;
  }
  // ──────────────────────────────────────────────────────────────────────────

  Future<bool> _ping(String base) async {
    try {
      final res = await _client
          .get(Uri.parse('$base/api/status'), headers: headers)
          .timeout(const Duration(seconds: 3));
      return res.statusCode == 200;
    } catch (_) {
      return false;
    }
  }

  /// 通信失敗時に1回だけ繋ぎ直して再試行するGET。
  Future<http.Response> _getWithRecovery(String pathAndQuery) async {
    Uri u() => Uri.parse('$baseUrl$pathAndQuery');
    try {
      // 寝ていた接続を掴んで即死しただけなら経路は生きているので、
      // reconnect()（候補レース・Firebase参照）まで行かずに張り直す。
      // 本を開いた直後の /info がここで数秒遅れると、1ページ目の取得も
      // まるごと後ろへずれてしまう。
      final res = await _retryOnStaleConnection(() =>
          _client.get(u(), headers: headers)
              .timeout(const Duration(seconds: 8)));
      // WebRTC切断後はローカルプロキシが404を返す（例外でないので個別に検知）。
      // 経路が死んでいる時の404だけ「繋ぎ直し」シグナルとして扱う。
      if (res.statusCode == 404 && _transportDead && await reconnect()) {
        return _client.get(u(), headers: headers)
            .timeout(const Duration(seconds: 8));
      }
      return res;
    } catch (_) {
      if (await reconnect()) {
        return _client.get(u(), headers: headers)
            .timeout(const Duration(seconds: 8));
      }
      rethrow;
    }
  }

  /// 通信失敗時に1回だけ繋ぎ直して再試行するPOST。
  Future<http.Response> _postWithRecovery(String pathAndQuery) async {
    Uri u() => Uri.parse('$baseUrl$pathAndQuery');
    try {
      final res = await _retryOnStaleConnection(() =>
          _client.post(u(), headers: headers)
              .timeout(const Duration(seconds: 8)));
      // WebRTC切断後はローカルプロキシが404を返す（例外でないので個別に検知）。
      if (res.statusCode == 404 && _transportDead && await reconnect()) {
        return _client.post(u(), headers: headers)
            .timeout(const Duration(seconds: 8));
      }
      return res;
    } catch (_) {
      if (await reconnect()) {
        return _client.post(u(), headers: headers)
            .timeout(const Duration(seconds: 8));
      }
      rethrow;
    }
  }

  Future<FolderContents> getFolders(String path) async {
    final res = await _getWithRecovery(
        '/api/folders?path=${Uri.encodeQueryComponent(path)}');
    if (res.statusCode != 200) throw Exception('HTTP ${res.statusCode}');
    return FolderContents.fromJson(jsonDecode(res.body));
  }

  /// 全冊リスト（id/title/rel）。フォルダ横断の検索に使う。
  Future<List<BookItem>> getBooks() async {
    final res = await _getWithRecovery('/api/books');
    if (res.statusCode != 200) throw Exception('HTTP ${res.statusCode}');
    final list = jsonDecode(res.body) as List;
    return list
        .map((e) => BookItem.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<BookInfo> getBookInfo(String bookId) async {
    final res = await _getWithRecovery('/api/books/$bookId/info');
    if (res.statusCode != 200) throw Exception('HTTP ${res.statusCode}');
    return BookInfo.fromJson(jsonDecode(res.body));
  }

  /// 接続情報（ipv6 など）を取得。次回接続のため保存に使う。
  /// 新たに判明したIPv6は今回のセッションの候補リストにも反映する
  /// （次回起動を待たずに reconnect() でレースに参加できるように）。
  /// これより古いPCサーバーには「更新してください」を案内する（安全のための修正が入った版）。
  static const minRecommendedServerVersion = '1.2.2';

  /// 接続先サーバーの版と、サーバー自身が見つけた新しい版を返す。
  /// 認証後の /api/status に載る `server_version` と `update_available`。
  /// 1.2.2より前のサーバーは版を返さないので、その場合は空文字（＝旧版）。
  /// `update_available` はサーバーがGitHubで見つけた版。これを読めば、
  /// minRecommendedServerVersion を上げてアプリを出し直さなくても、
  /// 端末が「PCに新しい版が出ている」ことに気付ける（載せないサーバーでは空）。
  /// 通信や解析に失敗した時は null（判定できない＝案内も出さない）。
  Future<ServerStatus?> getServerStatus() async {
    try {
      final res = await _getWithRecovery('/api/status');
      if (res.statusCode != 200) return null;
      return ServerStatus.parse(jsonDecode(res.body));
    } catch (_) {
      return null;
    }
  }

  /// サーバーから受け取った版の表記を、画面に出す前に削る。
  /// 数字と点だけの短い表記（例 "v1.2.4"）以外は空＝何も知らせない。
  static String sanitizeVersionTag(String raw) {
    final s = raw.trim();
    if (s.isEmpty || s.length > 20) return '';
    return RegExp(r'^v?[0-9]+(\.[0-9]+){0,3}$').hasMatch(s) ? s : '';
  }

  /// 版が空（旧サーバー）か、推奨版より古ければ true。
  static bool isServerOutdated(String version) {
    if (version.isEmpty) return true;
    List<int> parse(String v) => v
        .split(RegExp(r'[^0-9]+'))
        .where((s) => s.isNotEmpty)
        .map(int.parse)
        .toList();
    final a = parse(version);
    final b = parse(minRecommendedServerVersion);
    if (a.isEmpty) return true;
    for (int i = 0; i < b.length; i++) {
      final x = i < a.length ? a[i] : 0;
      if (x != b[i]) return x < b[i];
    }
    return false;
  }

  /// 「サーバー更新のお願い」を出し分けるための接続先の目印（同じPCなら同じ値）。
  String get serverKey {
    if ((roomId ?? '').isNotEmpty) return 'room:$roomId';
    final first = candidates.isNotEmpty ? candidates.first : baseUrl;
    return 'host:${Uri.tryParse(first)?.host ?? first}';
  }

  Future<Map<String, dynamic>?> getConnectionInfo() async {
    try {
      final res = await _getWithRecovery('/api/connection-info');
      if (res.statusCode == 200) {
        final info = jsonDecode(res.body) as Map<String, dynamic>;
        final v6 = (info['ipv6'] ?? '').toString();
        if (v6.isNotEmpty) {
          final p = Uri.tryParse(baseUrl);
          final port = (p != null && p.hasPort) ? p.port : 8765;
          final url = 'https://[$v6]:$port';
          if (!candidates.contains(url)) candidates.add(url);
        }
        final g4 = (info['ipv4_global'] ?? '').toString();
        if (g4.isNotEmpty) {
          // 外部ポートはサーバーがUPnPで実際に開けた値（内部ポートと異なることがある）
          final p4 = (info['ipv4_port'] as num?)?.toInt() ?? 0;
          final p = Uri.tryParse(baseUrl);
          final port = p4 > 0 ? p4 : ((p != null && p.hasPort) ? p.port : 8765);
          final url = 'https://$g4:$port';
          if (!candidates.contains(url)) candidates.add(url);
        }
        return info;
      }
    } catch (_) {}
    return null;
  }

  /// サーバー側の蔵書再スキャンを実行し、登録冊数を返す。
  Future<int> rescan() async {
    final res = await _postWithRecovery('/api/scan');
    if (res.statusCode != 200) throw Exception('HTTP ${res.statusCode}');
    final data = jsonDecode(res.body);
    if (data is Map && data['books'] is num) {
      return (data['books'] as num).toInt();
    }
    throw Exception('Invalid response');
  }
}

/// /api/status から読む版の情報。
class ServerStatus {
  const ServerStatus({required this.version, required this.newVersion});

  /// /api/status の答えから読む。形が違えば null（＝判定できない＝案内も出さない）。
  /// 版の表記はどちらも [ApiService.sanitizeVersionTag] で削る。画面に出す値なので、
  /// 数字と点だけの短い表記以外は信じない（削った結果が空の version は
  /// [ApiService.isServerOutdated] が「旧版」と見るので、普通の案内に落ちる）。
  static ServerStatus? parse(Object? body) {
    if (body is! Map) return null;
    return ServerStatus(
      version: ApiService.sanitizeVersionTag(
          (body['server_version'] ?? '').toString()),
      newVersion: ApiService.sanitizeVersionTag(
          (body['update_available'] ?? '').toString()),
    );
  }

  /// 接続先サーバーの版。1.2.2より前のサーバーは名乗らないので空。
  final String version;

  /// サーバー自身がGitHubで見つけた新しい版（例 "v1.2.4"）。無ければ空。
  final String newVersion;
}

/// サーバーを見分ける印。表紙の保存の目印（[coverCacheKeyFor]）に使う。
///
/// 証明書の指紋はサーバーごとに固有で、接続の経路（LANのIPv4／IPv6／
/// グローバルIPv4／P2P）が変わっても同じなので第一候補にする。
/// 指紋を持っていない古い接続だけ、保存してある接続先（buildCandidatesの
/// 先頭＝ペアリングした時のURL。経路の競争では変わらない）で代わりにする。
String serverKeyFor({required String certFingerprint, required String primaryUrl}) {
  final fp = certFingerprint.replaceAll(':', '').trim().toLowerCase();
  if (fp.isNotEmpty) return 'fp-$fp';
  var u = primaryUrl.trim().toLowerCase().replaceAll(RegExp(r'/+$'), '');
  if (u.startsWith('http://')) u = u.replaceFirst('http://', 'https://');
  return 'url-$u';
}

/// 表紙を端末に保存する時の目印。
///
/// 以前は目印がURLそのもの（`https://<接続先>/api/books/<本ID>/cover`）だった。
/// 家のWi-Fiでもアプリは LANのIPv4・IPv6・グローバルIPv4 を同時に試して先に
/// 返ってきた方を使うので、起動ごとに勝つ経路が変わると URL も変わり、
/// 端末に保存してある表紙が一枚も当たらず全部取り直していた。P2Pは毎回
/// 手元の中継のポートが変わるので必ず外れていた。本IDはサーバー側で
/// 書庫のパスから作る固定値なので、サーバーの印と組めば経路に依らない。
String coverCacheKeyFor({required String serverKey, required String bookId}) =>
    'cover|$serverKey|$bookId';

/// 保存済み設定から接続候補URLを優先順に作る（重複は除去）。
/// 1) primaryUrl（LAN直 / 手動。VPN接続中もLAN IPで到達できる）
/// 2) [ipv6]:port（IPv6が使える回線で勝つ）
/// 3) ipv4Global:ipv4Port（PPPoE等でグローバルIPv4があり、UPnPでポート開放済みの回線で勝つ。
///    外部ポートはサーバーが実際に開けた値で、内部ポートと異なることがある＝指定なければprimaryのport）
/// 遠隔時の最後の保険は Phase 2 で WebRTC 候補として足す。
List<String> buildCandidates({
  required String primaryUrl,
  String? ipv6,
  String? ipv4Global,
  int? ipv4Port,
}) {
  final list = <String>[];
  void add(String? u) {
    if (u == null || u.isEmpty) return;
    final v = u.replaceAll(RegExp(r'/+$'), '');
    if (!list.contains(v)) list.add(v);
  }

  // http:// で保存された旧 URL を https:// に正規化
  String toHttps(String u) =>
      u.startsWith('http://') ? u.replaceFirst('http://', 'https://') : u;

  add(toHttps(primaryUrl));
  if (ipv6 != null && ipv6.isNotEmpty) {
    final p = Uri.tryParse(primaryUrl);
    final port = (p != null && p.hasPort) ? p.port : 8765;
    add('https://[$ipv6]:$port');
  }
  if (ipv4Global != null && ipv4Global.isNotEmpty) {
    final p = Uri.tryParse(primaryUrl);
    final defPort = (p != null && p.hasPort) ? p.port : 8765;
    final port = (ipv4Port != null && ipv4Port > 0) ? ipv4Port : defPort;
    add('https://$ipv4Global:$port');
  }
  return list;
}

/// サーバーが知らせてきた「外からの道」を保存に写す。**空で来たら消す。**
///
/// [buildCandidates]と対になっている。あちらが「保存してある道を試す」側、
/// こちらが「保存する道を決める」側。
///
/// 以前は中身が空でない時だけ上書きしていたので、サーバーが知らせるのを
/// やめた道を端末がいつまでも覚えていた。画面で「IPv6アドレスを端末に
/// 知らせる」を切ってもアプリはIPv6で繋がり続け、IPv4だけの試験ができな
/// かった(MovieServerで2026-12-06に判明)。アプリの保存設定なのでAndroidの
/// 「キャッシュを削除」では消えず、「ストレージを消去」だと端末トークンまで
/// 消えて承認のやり直しになる。つまり利用者には直せない。
///
/// だからサーバーの答えをそのまま写す。空＝「今その道は使うな」なので消す。
/// 一時的に空だった時(UPnPの開放が落ちていた等)も、起動時は候補を組む前に
/// 伝言板を読み直すので取り戻せる。覚え続ける害の方が大きい。
///
/// **答えが取れなかった時は呼ばないこと。** 取れない(伝言板が読めない、
/// connection-infoが失敗)のは「道が無い」ではないので、前の値を残す。
Future<void> saveAdvertisedRoutes(
  SharedPreferences prefs, {
  required String ipv6,
  required String ipv4Global,
  required int ipv4Port,
}) async {
  if (ipv6.isEmpty) {
    await prefs.remove('ipv6');
  } else {
    await prefs.setString('ipv6', ipv6);
  }
  if (ipv4Global.isEmpty) {
    await prefs.remove('ipv4_global');
  } else {
    await prefs.setString('ipv4_global', ipv4Global);
  }
  if (ipv4Port > 0) {
    await prefs.setInt('ipv4_port', ipv4Port);
  } else {
    await prefs.remove('ipv4_port');
  }
}
