import 'package:firebase_core/firebase_core.dart';
import 'package:flutter/material.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'firebase_options.dart';
import 'screens/login_screen.dart';
import 'screens/shelf_screen.dart';
import 'services/ads_service.dart';
import 'services/api_service.dart';
import 'services/firebase_signaling.dart';
import 'services/webrtc_service.dart';

void main() async {
  WidgetsFlutterBinding.ensureInitialized();
  // 画像キャッシュ上限の引き上げ（既定100MiB）。
  // デコード後のページ画像はピクセル数×4バイトを占め、4K相当(3840x2160)の
  // スキャンでは1枚で約32MiB。既定値では3枚しか保持できず、見開き(2枚)＋
  // 先読みが回るだけで直前のページが追い出され、前ページへ戻った瞬間に
  // 再デコード待ちのプレースホルダが一瞬見える（チラつき）原因になっていた。
  // 現在・前・次の見開きを確実に保持できる余裕を持たせる。
  PaintingBinding.instance.imageCache.maximumSizeBytes = 256 << 20; // 256MiB
  try {
    await Firebase.initializeApp(options: DefaultFirebaseOptions.currentPlatform);
  } catch (_) {
    // Firebase未設定の場合はWebRTC P2Pが無効になるが、LAN/VPN動作は継続する
  }
  try {
    await AdsService.initialize();
  } catch (_) {
    // 広告SDK初期化失敗時もアプリ本体の動作は継続する
  }
  runApp(const ArcHiveApp());
}

/// 日本語の字形を選ばせるための言語札。
///
/// 画面の字が中国語（簡体字）の形になる原因。fontFamily の 'Roboto' は漢字を
/// 持たないので、漢字は必ず端末側の代替フォントで描かれる。その選び方は文字に
/// 付いた言語札を見ており、札が無いと Android は漢字の並びの先頭にある中国語の
/// フォント（Noto Sans CJK SC）を使う。「直」「画」「骨」などは日中で形が違う
/// ので、日本語の文なのに中国語の字になって見える（「IPv6直結」などの接続状態
/// の表示で目に付く）。全ての文字様式に札を付けて日本語の形を選ばせる。
const Locale _jaLocale = Locale('ja', 'JP');

/// [TextTheme] の全様式に [_jaLocale] を付ける。
/// Material の各部品（AppBarの題・ボタンの字・本文・小さな注記）はそれぞれ別の
/// 様式を使うので、本文の1つだけに付けても他が中国語の形のまま残る。
TextTheme _stampJapanese(TextTheme t) {
  TextStyle? s(TextStyle? v) => v?.copyWith(locale: _jaLocale);
  return TextTheme(
    displayLarge: s(t.displayLarge),
    displayMedium: s(t.displayMedium),
    displaySmall: s(t.displaySmall),
    headlineLarge: s(t.headlineLarge),
    headlineMedium: s(t.headlineMedium),
    headlineSmall: s(t.headlineSmall),
    titleLarge: s(t.titleLarge),
    titleMedium: s(t.titleMedium),
    titleSmall: s(t.titleSmall),
    bodyLarge: s(t.bodyLarge),
    bodyMedium: s(t.bodyMedium),
    bodySmall: s(t.bodySmall),
    labelLarge: s(t.labelLarge),
    labelMedium: s(t.labelMedium),
    labelSmall: s(t.labelSmall),
  );
}

class ArcHiveApp extends StatelessWidget {
  const ArcHiveApp({super.key});

  @override
  Widget build(BuildContext context) {
    final base = ThemeData(
      colorScheme: ColorScheme.fromSeed(
        seedColor: const Color(0xFF89b4fa),
        brightness: Brightness.dark,
      ),
      scaffoldBackgroundColor: const Color(0xFF1e1e2e),
      fontFamily: 'Roboto',
      // 'Roboto' に無い漢字の代替を日本語のフォントで名指しする。この名前で
      // 引けない端末では黙って無視されるので、上の言語札が本命の手当て。
      fontFamilyFallback: const ['Noto Sans CJK JP', 'Noto Sans JP'],
    );
    return MaterialApp(
      title: 'ArcHive',
      debugShowCheckedModeBanner: false,
      theme: base.copyWith(
        textTheme: _stampJapanese(base.textTheme),
        primaryTextTheme: _stampJapanese(base.primaryTextTheme),
      ),
      home: const _StartScreen(),
    );
  }
}

class _StartScreen extends StatefulWidget {
  const _StartScreen();
  @override
  State<_StartScreen> createState() => _StartScreenState();
}

class _StartScreenState extends State<_StartScreen> {
  String _status = '接続先を確認中…';   // スプラッシュに出す現在の段階

  @override
  void initState() {
    super.initState();
    AdsService.requestConsent();
    _autoLogin();
  }

  Future<void> _autoLogin() async {
    final prefs  = await SharedPreferences.getInstance();
    final url    = prefs.getString('url');
    final token  = prefs.getString('token');
    var ipv6   = prefs.getString('ipv6');
    var ipv4Global = prefs.getString('ipv4_global');
    var ipv4Port   = prefs.getInt('ipv4_port') ?? 0;
    final roomId = prefs.getString('room_id') ?? '';
    final turnUrl  = prefs.getString('turn_url');
    final turnUser = prefs.getString('turn_username');
    final turnCred = prefs.getString('turn_credential');

    final certFingerprint = prefs.getString('cert_fingerprint') ?? '';

    if (url != null && token != null && token.isNotEmpty) {
      _setStatus('保存した接続先を確認中…');
      // 常にFirebaseから最新接続先を読んで prefs を上書きする。
      // IPv6はWindowsのプライバシーアドレス機能で数時間〜数日おきにローテーションするため、
      // prefs に保存した値はすぐ陳腐化する。UPnPポートもルーター再起動で変わりうる。
      // Firebase には monitor スレッドが60秒ごとに最新値を書き込んでいるので常に新鮮。
      if (roomId.isNotEmpty) {
        final host = await FirebaseSignaling.readServerHost(roomId);
        if (host != null) {
          final fv6 = (host['ipv6'] ?? '').toString();
          final fv4 = (host['ipv4'] ?? '').toString();
          final fp4 = (host['ipv4_port'] as num?)?.toInt() ?? 0;
          if (fv6.isNotEmpty) { ipv6 = fv6; await prefs.setString('ipv6', fv6); }
          if (fv4.isNotEmpty) { ipv4Global = fv4; await prefs.setString('ipv4_global', fv4); }
          if (fp4 > 0) { ipv4Port = fp4; await prefs.setInt('ipv4_port', fp4); }
        }
      }
      final candidates = buildCandidates(
          primaryUrl: url, ipv6: ipv6, ipv4Global: ipv4Global, ipv4Port: ipv4Port);
      final working = await ApiService.resolveBaseUrl(candidates, token,
          certFingerprint: certFingerprint);
      if (!mounted) return;
      if (working != null) {
        final api = ApiService(
            baseUrl: working, token: token, candidates: candidates,
            roomId: roomId, turnUrl: turnUrl,
            turnUsername: turnUser, turnCredential: turnCred,
            certFingerprint: certFingerprint);
        api.getConnectionInfo().then((info) async {
          if (info == null) return;
          final v6 = (info['ipv6'] ?? '').toString();
          if (v6.isNotEmpty) await prefs.setString('ipv6', v6);
          final g4 = (info['ipv4_global'] ?? '').toString();
          if (g4.isNotEmpty) await prefs.setString('ipv4_global', g4);
          final p4 = (info['ipv4_port'] as num?)?.toInt() ?? 0;
          if (p4 > 0) await prefs.setInt('ipv4_port', p4);
        });
        await _finish('接続しました', () => ShelfScreen(api: api));
        return;
      }

      // HTTP候補が全滅 → WebRTC P2P を試みる
      if (roomId.isNotEmpty) {
        _setStatus('WebRTC(P2P)で接続中…');
        final webRtc = WebRtcService.instance;
        final localUrl = await webRtc.connect(
          roomId: roomId,
          authToken: token,
          turnUrl:        turnUrl,
          turnUsername:   turnUser,
          turnCredential: turnCred,
        );
        if (!mounted) return;
        if (localUrl != null) {
          final api = ApiService(
              baseUrl: localUrl, token: token, candidates: candidates,
              viaWebRtc: true, roomId: roomId, turnUrl: turnUrl,
              turnUsername: turnUser, turnCredential: turnCred,
              certFingerprint: certFingerprint);
          api.getConnectionInfo().then((info) async {
            if (info == null) return;
            final v6 = (info['ipv6'] ?? '').toString();
            if (v6.isNotEmpty) await prefs.setString('ipv6', v6);
            final g4 = (info['ipv4_global'] ?? '').toString();
            if (g4.isNotEmpty) await prefs.setString('ipv4_global', g4);
            final p4 = (info['ipv4_port'] as num?)?.toInt() ?? 0;
            if (p4 > 0) await prefs.setInt('ipv4_port', p4);
          });
          await _finish('P2Pで接続しました', () => ShelfScreen(api: api));
          return;
        }
      }

      // 保存情報はあるが全滅 → 失敗ステータスを少し長めに見せてからログインへ
      if (!mounted) return;
      await _finish('接続できませんでした', () => const LoginScreen(), hold: true);
      return;
    }

    // 保存情報なし（初回起動など）→ そのままログイン画面へ
    if (!mounted) return;
    Navigator.pushReplacement(
        context, MaterialPageRoute(builder: (_) => const LoginScreen()));
  }

  void _setStatus(String s) {
    if (mounted) setState(() => _status = s);
  }

  /// 最終ステータスを少し長め（成功は短め・失敗は長め）に見せてから遷移する。
  Future<void> _finish(String msg, Widget Function() page,
      {bool hold = false}) async {
    _setStatus(msg);
    await Future.delayed(Duration(milliseconds: hold ? 1300 : 650));
    if (!mounted) return;
    Navigator.pushReplacement(
        context, MaterialPageRoute(builder: (_) => page()));
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFF1e1e2e),
      body: Center(
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          const Icon(Icons.menu_book, size: 72, color: Color(0xFF89b4fa)),
          const SizedBox(height: 16),
          const CircularProgressIndicator(color: Color(0xFF89b4fa)),
          const SizedBox(height: 22),
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 32),
            child: Text(_status,
                textAlign: TextAlign.center,
                style: const TextStyle(color: Color(0xFFa6adc8), fontSize: 14)),
          ),
        ]),
      ),
    );
  }
}
