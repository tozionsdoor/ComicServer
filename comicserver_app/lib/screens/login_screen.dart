import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:shared_preferences/shared_preferences.dart';
import '../services/api_service.dart';
import '../services/device_service.dart';
import '../services/discovery_service.dart';
import '../services/http_pinned_client.dart';
import '../services/saved_connections.dart';
import '../services/webrtc_service.dart';
import 'shelf_screen.dart';

/// サーバーごとに違う接続情報（証明書フィンガープリント・外部アドレス・WebRTC部屋ID）。
typedef _ConnMeta = ({
  String certFingerprint,
  String ipv6,
  String ipv4Global,
  int    ipv4Port,
  String roomId,
});

const _ConnMeta _noMeta =
    (certFingerprint: '', ipv6: '', ipv4Global: '', ipv4Port: 0, roomId: '');

_ConnMeta _metaFromPrefs(SharedPreferences prefs) => (
      certFingerprint: prefs.getString('cert_fingerprint') ?? '',
      ipv6:            prefs.getString('ipv6') ?? '',
      ipv4Global:      prefs.getString('ipv4_global') ?? '',
      ipv4Port:        prefs.getInt('ipv4_port') ?? 0,
      roomId:          prefs.getString('room_id') ?? '',
    );

/// 接続に成功したサーバーを「現在の接続先」として prefs に書き、接続履歴にも残す。
/// url/token と接続情報は必ず同じサーバーのものを組で書く（別サーバーの値が混ざると、
/// 次回の自動接続や履歴からの接続が証明書のピン留めで弾かれる）。
Future<void> _saveCurrentServer(
    SharedPreferences prefs, String url, String token, _ConnMeta meta) async {
  await prefs.setString('url',   url);
  await prefs.setString('token', token);
  await prefs.setString('cert_fingerprint', meta.certFingerprint);
  // 外からの道は空で来たら消す（空文字で残すと、知らせるのをやめた道を
  // 端末が覚え続ける元になる）。履歴の方は空文字のままでよい。
  await saveAdvertisedRoutes(prefs,
      ipv6: meta.ipv6, ipv4Global: meta.ipv4Global, ipv4Port: meta.ipv4Port);
  await prefs.setString('room_id',          meta.roomId);
  await SavedConnectionsStore.upsert(url, token,
      certFingerprint: meta.certFingerprint,
      ipv6:            meta.ipv6,
      ipv4Global:      meta.ipv4Global,
      ipv4Port:        meta.ipv4Port,
      roomId:          meta.roomId);
}

class LoginScreen extends StatefulWidget {
  const LoginScreen({super.key});
  @override
  State<LoginScreen> createState() => _LoginScreenState();
}

class _LoginScreenState extends State<LoginScreen> {
  final _urlCtrl   = TextEditingController(text: 'https://192.168.0.25:8765');
  final _tokenCtrl = TextEditingController();
  // TURN（任意・STUNで繋がらない少数派向け。標準は空＝STUN-only）
  final _turnUrlCtrl  = TextEditingController();
  final _turnUserCtrl = TextEditingController();
  final _turnCredCtrl = TextEditingController();
  bool _loading       = false;
  bool _discovering   = false;
  bool _obscure       = true;
  bool _showTurn      = false;
  String _error       = '';
  List<SavedConnection> _savedConnections = [];

  // 端末登録・承認待ちフロー
  bool   _waitingApproval  = false;
  String _regToken         = '';
  String _certFingerprint  = '';   // LAN発見で取得した証明書フィンガープリント
  // LAN発見で選んだサーバー。接続が成立するまでは prefs に書かず、ここに持っておく
  // （承認待ちをキャンセルした時に、別サーバーの接続情報だけが prefs に残らないように）。
  DiscoveredServer? _pairing;
  int    _approvalTimeout  = 180;
  Timer? _approvalTimer;

  @override
  void initState() {
    super.initState();
    _loadSaved();
  }

  @override
  void dispose() {
    _approvalTimer?.cancel();
    _urlCtrl.dispose();
    _tokenCtrl.dispose();
    _turnUrlCtrl.dispose();
    _turnUserCtrl.dispose();
    _turnCredCtrl.dispose();
    super.dispose();
  }

  Future<void> _loadSaved() async {
    final prefs = await SharedPreferences.getInstance();
    _certFingerprint = prefs.getString('cert_fingerprint') ?? '';
    var savedConns = await SavedConnectionsStore.load();
    // 旧バージョンが保存した履歴には接続情報が無い。現在の接続先の分だけは
    // prefs に残っているので、別のサーバーへ切り替える前に履歴へ写しておく。
    final curUrl   = prefs.getString('url') ?? '';
    final curToken = prefs.getString('token') ?? '';
    if (savedConns.any((c) => c.url == curUrl && !c.hasMeta)) {
      final m = _metaFromPrefs(prefs);
      savedConns = await SavedConnectionsStore.upsert(curUrl, curToken,
          certFingerprint: m.certFingerprint,
          ipv6:            m.ipv6,
          ipv4Global:      m.ipv4Global,
          ipv4Port:        m.ipv4Port,
          roomId:          m.roomId);
    }
    if (!mounted) return;
    setState(() {
      _savedConnections = savedConns;
      final savedUrl = prefs.getString('url') ?? _urlCtrl.text;
      // http:// → https:// に正規化（サーバーTLS化後の既存保存値を修正）
      _urlCtrl.text       = savedUrl.startsWith('http://')
          ? savedUrl.replaceFirst('http://', 'https://')
          : savedUrl;
      _tokenCtrl.text     = prefs.getString('token') ?? '';
      _turnUrlCtrl.text   = prefs.getString('turn_url')        ?? '';
      _turnUserCtrl.text  = prefs.getString('turn_username')   ?? '';
      _turnCredCtrl.text  = prefs.getString('turn_credential') ?? '';
    });
  }

  Future<void> _discover() async {
    setState(() { _discovering = true; _error = ''; });
    final servers = await discoverServers();
    if (!mounted) return;
    setState(() => _discovering = false);

    if (servers.isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(const SnackBar(
        content: Text('サーバーが見つかりませんでした（同じWi-Fiに接続しているか確認してください）'),
      ));
      return;
    }

    final selected = await showModalBottomSheet<DiscoveredServer>(
      context: context,
      backgroundColor: const Color(0xFF181825),
      builder: (ctx) => SafeArea(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Padding(
              padding: EdgeInsets.all(16),
              child: Text('見つかったサーバー',
                  style: TextStyle(
                      color: Color(0xFFcdd6f4),
                      fontSize: 16,
                      fontWeight: FontWeight.bold)),
            ),
            for (final s in servers)
              ListTile(
                leading: const Icon(Icons.dns, color: Color(0xFF89b4fa)),
                title: Text(s.name,
                    style: const TextStyle(color: Color(0xFFcdd6f4))),
                subtitle: Text(
                    '${s.host}:${s.port}'
                    '${s.ipv6.isNotEmpty ? '   ・IPv6あり' : ''}'
                    '${s.ipv4Global.isNotEmpty ? '   ・IPv4直結可' : ''}',
                    style: const TextStyle(color: Color(0xFFa6adc8))),
                onTap: () => Navigator.pop(ctx, s),
              ),
            const SizedBox(height: 8),
          ],
        ),
      ),
    );

    if (selected != null && mounted) {
      if (selected.regNonce.isNotEmpty) {
        // 新サーバー: 端末登録フロー
        await _startRegistration(selected);
      } else if (selected.token.isNotEmpty) {
        // 旧サーバー互換: トークンを直接受け取る
        // 接続情報は「接続」を押した時に _connect が _pairing から拾う
        setState(() {
          _pairing        = selected;
          _urlCtrl.text   = selected.baseUrl;
          _tokenCtrl.text = selected.token;
        });
      }
    }
  }

  // ── 端末登録フロー ──────────────────────────────────────────────────────────
  Future<void> _startRegistration(DiscoveredServer server) async {
    setState(() { _loading = true; _error = ''; });
    final deviceId = await DeviceService.getDeviceId();
    final baseUrl  = server.baseUrl;
    // フィンガープリントはこの登録フローのピン留めに使い、接続成立時に
    // _saveAndNavigate が他の接続情報と一緒に保存する
    _pairing         = server;
    _certFingerprint = server.certFingerprint;

    final pinnedClient = makePinnedClient(_certFingerprint);
    try {
      final res = await pinnedClient.post(
        Uri.parse('$baseUrl/api/devices/register'),
        headers: {'Content-Type': 'application/json'},
        body: jsonEncode({
          'device_id':   deviceId,
          'device_name': DeviceService.deviceName,
          'reg_nonce':   server.regNonce,
        }),
      ).timeout(const Duration(seconds: 10));

      if (!mounted) return;
      final data = jsonDecode(res.body) as Map<String, dynamic>;
      if (res.statusCode == 200) {
        final status = data['status'] as String? ?? '';
        if (status == 'pending') {
          setState(() {
            _loading        = false;
            _waitingApproval = true;
            _regToken       = data['reg_token'] as String? ?? '';
            _approvalTimeout = 180;
          });
          _startApprovalPolling(baseUrl, _regToken);
          return;
        }
        if (status == 'already_approved') {
          // 既承認端末の再ペアリング: 既存トークンが返るのでそのまま接続
          final token = data['token'] as String? ?? '';
          if (token.isNotEmpty) {
            await _saveAndNavigate(baseUrl, token);
            return;
          }
          setState(() { _loading = false; _urlCtrl.text = baseUrl; });
          return;
        }
      }
      setState(() {
        _loading = false;
        _error   = 'ペアリングに失敗しました (${res.statusCode})';
      });
    } catch (e) {
      if (mounted) setState(() { _loading = false; _error = '接続できません: $e'; });
    } finally {
      pinnedClient.close();
    }
  }

  void _startApprovalPolling(String baseUrl, String regToken) {
    _approvalTimer?.cancel();
    _approvalTimer = Timer.periodic(const Duration(seconds: 3), (timer) async {
      if (!mounted) { timer.cancel(); return; }
      if (_approvalTimeout <= 0) {
        timer.cancel();
        setState(() {
          _waitingApproval = false;
          _error = 'タイムアウト。もう一度「LAN内のサーバーを探す」を試してください。';
        });
        return;
      }
      try {
        final client = makePinnedClient(_certFingerprint);
        try {
          final res = await client.get(
            Uri.parse('$baseUrl/api/devices/status?reg_token=${Uri.encodeComponent(regToken)}'),
          ).timeout(const Duration(seconds: 5));
          if (!mounted) { timer.cancel(); return; }
          if (res.statusCode == 200) {
            final data = jsonDecode(res.body) as Map<String, dynamic>;
            if (data['status'] == 'approved') {
              timer.cancel();
              await _saveAndNavigate(baseUrl, data['token'] as String? ?? '');
              return;
            }
          } else if (res.statusCode == 403) {
            timer.cancel();
            setState(() { _waitingApproval = false; _error = '接続リクエストが拒否されました。'; });
            return;
          }
        } finally {
          client.close();
        }
      } catch (_) { /* ネットワークエラーは無視してリトライ */ }
      if (mounted) setState(() => _approvalTimeout -= 3);
    });
  }

  Future<void> _saveAndNavigate(String baseUrl, String token) async {
    final prefs = await SharedPreferences.getInstance();
    final s     = _pairing;
    final _ConnMeta meta = s == null
        ? _metaFromPrefs(prefs)
        : (
            certFingerprint: s.certFingerprint,
            ipv6:            s.ipv6,
            ipv4Global:      s.ipv4Global,
            ipv4Port:        s.ipv4Port,
            roomId:          s.roomId,
          );
    final candidates = buildCandidates(
        primaryUrl: baseUrl, ipv6: meta.ipv6,
        ipv4Global: meta.ipv4Global, ipv4Port: meta.ipv4Port);
    await _saveCurrentServer(prefs, baseUrl, token, meta);
    final working = await ApiService.resolveBaseUrl(candidates, token,
        certFingerprint: meta.certFingerprint);
    if (!mounted) return;
    final api = ApiService(
      baseUrl:          working ?? baseUrl,
      token:            token,
      candidates:       candidates,
      roomId:           meta.roomId,
      turnUrl:          prefs.getString('turn_url'),
      turnUsername:     prefs.getString('turn_username'),
      turnCredential:   prefs.getString('turn_credential'),
      certFingerprint:  meta.certFingerprint,
    );
    setState(() { _waitingApproval = false; });
    Navigator.pushReplacement(context, MaterialPageRoute(builder: (_) => ShelfScreen(api: api)));
  }

  /// 接続後にサーバーから最新の接続情報をもらい、現在の接続先と履歴を更新する。
  /// フィンガープリントを知らずに繋いだ（TOFU）場合は、ここで覚えて次回からピン留めする。
  void _refreshConnInfo(ApiService api, String url, String token, _ConnMeta used) {
    api.getConnectionInfo().then((info) async {
      if (info == null) return;
      final pr = await SharedPreferences.getInstance();
      // 取得を待つ間に別のサーバーへ切り替わっていたら、そちらの情報を上書きしない
      if (pr.getString('url') != url) return;
      final fp  = (info['cert_fingerprint'] ?? '').toString();
      final v6  = (info['ipv6'] ?? '').toString();
      final g4  = (info['ipv4_global'] ?? '').toString();
      final p4  = (info['ipv4_port'] as num?)?.toInt() ?? 0;
      final rid = (info['room_id'] ?? '').toString();
      // 道(ipv6/ipv4_global/ipv4_port)はサーバーの答えをそのまま採る。
      // 空＝「今その道は使うな」なので前の値を残さない（残すと、画面で
      // 「IPv6アドレスを端末に知らせる」を切っても端末が覚え続ける）。
      // 証明書と部屋IDは性質が違うので空なら前の値を残す。
      await _saveCurrentServer(pr, url, token, (
        certFingerprint:
            used.certFingerprint.isNotEmpty ? used.certFingerprint : fp,
        ipv6:       v6,
        ipv4Global: g4,
        ipv4Port:   p4,
        roomId:     rid.isNotEmpty ? rid : used.roomId,
      ));
    });
  }

  /// 入力されたURLのサーバーに繋ぐための接続情報を選ぶ。
  /// 接続情報はサーバーごとに違うので、必ず「そのURLのもの」を使う。
  _ConnMeta _metaFor(SharedPreferences prefs, String url) {
    // LAN発見で選んだばかりのサーバー
    final s = _pairing;
    if (s != null && s.baseUrl == url) {
      return (
        certFingerprint: s.certFingerprint,
        ipv6:            s.ipv6,
        ipv4Global:      s.ipv4Global,
        ipv4Port:        s.ipv4Port,
        roomId:          s.roomId,
      );
    }
    // 現在の接続先（prefs は起動時の自動接続でも更新されるので履歴より新しい）
    if (prefs.getString('url') == url) return _metaFromPrefs(prefs);
    // 履歴から選んだ別のサーバー
    for (final c in _savedConnections) {
      if (c.url == url && c.hasMeta) {
        return (
          certFingerprint: c.certFingerprint,
          ipv6:            c.ipv6,
          ipv4Global:      c.ipv4Global,
          ipv4Port:        c.ipv4Port,
          roomId:          c.roomId,
        );
      }
    }
    // 手入力のURL、または接続情報を持たない旧バージョンの履歴。
    // 証明書は初回だけそのまま受け入れ、繋がった後に _refreshConnInfo が覚える。
    return _noMeta;
  }

  Future<void> _connect() async {
    setState(() { _loading = true; _error = ''; });
    final url   = _urlCtrl.text.trim().replaceAll(RegExp(r'/$'), '');
    final token = _tokenCtrl.text.trim();

    final prefs  = await SharedPreferences.getInstance();
    // TURN設定を保存（任意。空ならSTUN-only）
    await prefs.setString('turn_url',        _turnUrlCtrl.text.trim());
    await prefs.setString('turn_username',   _turnUserCtrl.text.trim());
    await prefs.setString('turn_credential', _turnCredCtrl.text.trim());
    final meta       = _metaFor(prefs, url);
    final roomId     = meta.roomId;
    final candidates = buildCandidates(
        primaryUrl: url, ipv6: meta.ipv6,
        ipv4Global: meta.ipv4Global, ipv4Port: meta.ipv4Port);
    final working = await ApiService.resolveBaseUrl(candidates, token,
        certFingerprint: meta.certFingerprint);

    if (!mounted) return;
    if (working != null) {
      await _saveCurrentServer(prefs, url, token, meta);
      if (!mounted) return;
      final api = ApiService(
          baseUrl: working, token: token, candidates: candidates,
          roomId: roomId,
          turnUrl:          prefs.getString('turn_url'),
          turnUsername:     prefs.getString('turn_username'),
          turnCredential:   prefs.getString('turn_credential'),
          certFingerprint:  meta.certFingerprint);
      _refreshConnInfo(api, url, token, meta);
      Navigator.pushReplacement(context,
          MaterialPageRoute(builder: (_) => ShelfScreen(api: api)));
      return;
    }

    // HTTP全滅 → WebRTC P2P フォールバック
    if (roomId.isNotEmpty) {
      setState(() { _error = 'HTTP接続失敗。WebRTC P2Pで試みています...'; });
      final webRtc = WebRtcService.instance;
      final localUrl = await webRtc.connect(
        roomId: roomId,
        authToken: token,
        turnUrl:        prefs.getString('turn_url'),
        turnUsername:   prefs.getString('turn_username'),
        turnCredential: prefs.getString('turn_credential'),
      );
      if (!mounted) return;
      if (localUrl != null) {
        await _saveCurrentServer(prefs, url, token, meta);
        if (!mounted) return;
        final api = ApiService(
            baseUrl: localUrl, token: token, candidates: candidates,
            viaWebRtc: true, roomId: roomId,
            turnUrl:          prefs.getString('turn_url'),
            turnUsername:     prefs.getString('turn_username'),
            turnCredential:   prefs.getString('turn_credential'),
            certFingerprint:  meta.certFingerprint);
        _refreshConnInfo(api, url, token, meta);
        Navigator.pushReplacement(context,
            MaterialPageRoute(builder: (_) => ShelfScreen(api: api)));
        return;
      }
    }

    setState(() {
      _loading = false;
      _error   = '接続できませんでした。URLとトークンを確認してください。';
    });
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFF1e1e2e),
      body: Center(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(32),
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 440),
            child: _waitingApproval ? _buildWaitingApproval() : _buildLoginForm(),
          ),
        ),
      ),
    );
  }

  Widget _buildWaitingApproval() {
    return Column(
      children: [
        const Icon(Icons.menu_book, size: 72, color: Color(0xFF89b4fa)),
        const SizedBox(height: 12),
        const Text('ArcHive',
            style: TextStyle(
                fontSize: 28,
                fontWeight: FontWeight.bold,
                color: Color(0xFF89b4fa))),
        const SizedBox(height: 48),
        const Icon(Icons.devices, size: 64, color: Color(0xFFA6E3A1)),
        const SizedBox(height: 24),
        const Text('承認待ち',
            style: TextStyle(
                fontSize: 20,
                fontWeight: FontWeight.bold,
                color: Color(0xFFcdd6f4))),
        const SizedBox(height: 16),
        const Text(
          'サーバーの「端末管理」で\nこの端末を承認してください',
          textAlign: TextAlign.center,
          style: TextStyle(color: Color(0xFFa6adc8), fontSize: 15, height: 1.6),
        ),
        const SizedBox(height: 24),
        const CircularProgressIndicator(color: Color(0xFF89b4fa)),
        const SizedBox(height: 20),
        Text('残り約 $_approvalTimeout 秒',
            style: const TextStyle(color: Color(0xFF585b70), fontSize: 13)),
        const SizedBox(height: 32),
        TextButton(
          onPressed: () {
            _approvalTimer?.cancel();
            setState(() {
              _waitingApproval = false;
              _regToken        = '';
              _approvalTimeout = 180;
              _error           = '';
            });
          },
          child: const Text('キャンセル', style: TextStyle(color: Color(0xFFf38ba8))),
        ),
      ],
    );
  }

  Widget _buildLoginForm() {
    return Column(
      children: [
        const Icon(Icons.menu_book, size: 72, color: Color(0xFF89b4fa)),
        const SizedBox(height: 12),
        const Text('ArcHive',
            style: TextStyle(
                fontSize: 28,
                fontWeight: FontWeight.bold,
                color: Color(0xFF89b4fa))),
        const SizedBox(height: 40),
        _urlField(),
        const SizedBox(height: 6),
        Align(
          alignment: Alignment.centerRight,
          child: TextButton.icon(
            onPressed: _discovering ? null : _discover,
            icon: _discovering
                ? const SizedBox(
                    width: 16, height: 16,
                    child: CircularProgressIndicator(
                        strokeWidth: 2, color: Color(0xFF89b4fa)))
                : const Icon(Icons.wifi_find,
                    color: Color(0xFF89b4fa), size: 20),
            label: Text(_discovering ? '探索中…' : 'LAN内のサーバーを探す',
                style: const TextStyle(color: Color(0xFF89b4fa))),
          ),
        ),
        const SizedBox(height: 6),
        _field(_tokenCtrl, '認証トークン', Icons.key, true, allowReveal: false),
        const SizedBox(height: 12),
        _buildTurnSection(),
        const SizedBox(height: 24),
        if (_error.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(bottom: 16),
            child: Text(_error,
                style: const TextStyle(color: Color(0xFFf38ba8))),
          ),
        SizedBox(
          width: double.infinity,
          height: 50,
          child: ElevatedButton(
            onPressed: _loading ? null : _connect,
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFF89b4fa),
              foregroundColor: const Color(0xFF1e1e2e),
              shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(10)),
            ),
            child: _loading
                ? const CircularProgressIndicator(
                    color: Color(0xFF1e1e2e), strokeWidth: 2)
                : const Text('接続',
                    style: TextStyle(
                        fontSize: 16, fontWeight: FontWeight.bold)),
          ),
        ),
      ],
    );
  }

  /// TURN設定（折りたたみ・任意）。外出先でSTUNでも繋がらない環境向け。
  /// 標準は空＝STUN-only。入力すればWebRTCのiceServersに追加される。
  Widget _buildTurnSection() {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        InkWell(
          onTap: () => setState(() => _showTurn = !_showTurn),
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 4),
            child: Row(
              children: [
                Icon(_showTurn ? Icons.expand_less : Icons.expand_more,
                    color: const Color(0xFF585b70), size: 20),
                const SizedBox(width: 4),
                const Text('TURNサーバー設定（任意・繋がらない時のみ）',
                    style: TextStyle(color: Color(0xFF585b70), fontSize: 13)),
              ],
            ),
          ),
        ),
        if (_showTurn) ...[
          const SizedBox(height: 8),
          _field(_turnUrlCtrl, 'TURN URL（例 turn:host:3478）', Icons.lan, false),
          const SizedBox(height: 8),
          _field(_turnUserCtrl, 'TURN ユーザー名', Icons.person, false),
          const SizedBox(height: 8),
          _field(_turnCredCtrl, 'TURN 認証情報', Icons.password, true),
          const SizedBox(height: 4),
          const Text('※ 中継の通信費は挿したTURNサーバーの持ち主負担になります',
              style: TextStyle(color: Color(0xFF585b70), fontSize: 11)),
        ],
      ],
    );
  }

  /// サーバーURL入力欄。過去に接続成功した接続先はコンボボックスから選べて、
  /// 選ぶと紐づく認証トークンが自動入力される。手入力も従来通り可能。
  Widget _urlField() {
    final inputTheme = InputDecorationTheme(
      labelStyle: const TextStyle(color: Color(0xFFa6adc8)),
      filled: true,
      fillColor: const Color(0xFF181825),
      border: OutlineInputBorder(
          borderRadius: BorderRadius.circular(10), borderSide: BorderSide.none),
    );
    return DropdownMenu<String>(
      controller: _urlCtrl,
      expandedInsets: EdgeInsets.zero,
      enableFilter: true,
      requestFocusOnTap: true,
      label: const Text('サーバーURL'),
      leadingIcon: const Icon(Icons.dns, color: Color(0xFF585b70)),
      textStyle: const TextStyle(color: Color(0xFFcdd6f4)),
      inputDecorationTheme: inputTheme,
      menuStyle: const MenuStyle(
        backgroundColor: WidgetStatePropertyAll(Color(0xFF181825)),
      ),
      dropdownMenuEntries: [
        for (final c in _savedConnections)
          DropdownMenuEntry(
            value: c.url,
            label: c.url,
            style: MenuItemButton.styleFrom(foregroundColor: const Color(0xFFcdd6f4)),
          ),
      ],
      onSelected: (value) {
        if (value == null) return;
        final match = _savedConnections.firstWhere(
          (c) => c.url == value,
          orElse: () => const SavedConnection(url: '', token: ''),
        );
        if (match.token.isNotEmpty) {
          setState(() => _tokenCtrl.text = match.token);
        }
      },
    );
  }

  Widget _field(TextEditingController c, String label, IconData icon, bool isPass,
      {bool allowReveal = true}) {
    return TextField(
      controller: c,
      obscureText: isPass && (!allowReveal || _obscure),
      style: const TextStyle(color: Color(0xFFcdd6f4)),
      decoration: InputDecoration(
        labelText: label,
        labelStyle: const TextStyle(color: Color(0xFFa6adc8)),
        prefixIcon: Icon(icon, color: const Color(0xFF585b70)),
        suffixIcon: (isPass && allowReveal)
            ? IconButton(
                icon: Icon(_obscure ? Icons.visibility : Icons.visibility_off,
                    color: const Color(0xFF585b70)),
                onPressed: () => setState(() => _obscure = !_obscure),
              )
            : null,
        filled: true,
        fillColor: const Color(0xFF181825),
        border: OutlineInputBorder(
            borderRadius: BorderRadius.circular(10),
            borderSide: BorderSide.none),
      ),
    );
  }
}
