import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:comicserver_app/services/api_service.dart';

/// サーバーが知らせるのをやめた「外からの道」を、端末が忘れるかの確認。
///
/// 以前は、保存してある ipv6 / ipv4_global / ipv4_port を**中身が空でない時だけ**
/// 上書きしていた。そのため画面で「IPv6アドレスを端末に知らせる」を切っても、
/// 一度アドレスを覚えた端末は次の起動でもそれを候補に並べ、IPv6で繋がり続けた。
/// MovieServer側で2026-12-06にIPv4だけの試験をしようとして判明し、同じ作りの
/// こちらにも移した。保存設定なのでAndroidの「キャッシュを削除」では消えず、
/// 「ストレージを消去」だと端末トークンまで消えて承認のやり直しになる
/// ＝利用者には直せない形だった。
///
/// ここで守りたいのは
///  - 空で来た道は**消える**(空文字で残らない)
///  - 生きている道は巻き込まれない
///  - 消した後に組んだ候補にその道のURLが並ばない
///  - 答えが取れなかった時(伝言板が読めない等)は前の値が残る＝呼ばないこと
/// という点。
void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  const v6 = '2400:4053:3be9:a000:418b:8db0:22b:ffa5';
  const v4 = '118.3.207.166';
  const lan = 'https://192.168.0.25:8765';

  Future<SharedPreferences> prefsWith(Map<String, Object> seed) async {
    SharedPreferences.setMockInitialValues(seed);
    return SharedPreferences.getInstance();
  }

  List<String> candsOf(SharedPreferences p) => buildCandidates(
        primaryUrl: p.getString('url')!,
        ipv6: p.getString('ipv6'),
        ipv4Global: p.getString('ipv4_global'),
        ipv4Port: p.getInt('ipv4_port') ?? 0,
      );

  final full = <String, Object>{
    'url': lan,
    'token': 'tok',
    'ipv6': v6,
    'ipv4_global': v4,
    'ipv4_port': 52736,
  };

  test('IPv6を知らせなくなったら忘れる(今回の不具合そのもの)', () async {
    final prefs = await prefsWith(full);

    // PCで「IPv6アドレスを端末に知らせる」を切った後のサーバーの答え。
    await saveAdvertisedRoutes(prefs, ipv6: '', ipv4Global: v4, ipv4Port: 52736);

    // 空文字で残すのではなく消す。
    expect(prefs.getString('ipv6'), isNull);
    expect(prefs.containsKey('ipv6'), isFalse);
    // IPv4は生きているので巻き込まない。
    expect(prefs.getString('ipv4_global'), v4);
    expect(prefs.getInt('ipv4_port'), 52736);

    // 候補にIPv6のURLが並ばない＝503で落ちるのを待たずIPv4へ行ける。
    expect(candsOf(prefs), [lan, 'https://118.3.207.166:52736']);
  });

  test('UPnPの開放が落ちたらIPv4の道を忘れる(IPv6は巻き込まない)', () async {
    final prefs = await prefsWith(full);

    await saveAdvertisedRoutes(prefs, ipv6: v6, ipv4Global: '', ipv4Port: 0);

    expect(prefs.getString('ipv4_global'), isNull);
    expect(prefs.getInt('ipv4_port'), isNull);
    expect(prefs.getString('ipv6'), v6);
    expect(candsOf(prefs), [lan, 'https://[$v6]:8765']);
  });

  test('外部ポートだけ分からなくなった時はグローバルIPv4を残す', () async {
    final prefs = await prefsWith(full);

    await saveAdvertisedRoutes(prefs, ipv6: v6, ipv4Global: v4, ipv4Port: 0);

    expect(prefs.getString('ipv4_global'), v4);
    expect(prefs.getInt('ipv4_port'), isNull);
    // ポートが無ければLANのURLと同じポートで試す(buildCandidatesの既定)。
    expect(candsOf(prefs),
        [lan, 'https://[$v6]:8765', 'https://118.3.207.166:8765']);
  });

  test('外向きの道が一つも無いと答えたら候補はLANだけになる', () async {
    final prefs = await prefsWith(full);

    await saveAdvertisedRoutes(prefs, ipv6: '', ipv4Global: '', ipv4Port: 0);

    expect(prefs.getString('ipv6'), isNull);
    expect(prefs.getString('ipv4_global'), isNull);
    expect(prefs.getInt('ipv4_port'), isNull);
    expect(candsOf(prefs), [lan]);
    // 端末トークンと接続先は触らない(承認のやり直しにならない)。
    expect(prefs.getString('token'), 'tok');
    expect(prefs.getString('url'), lan);
  });

  test('道が変わったら新しい値へ上書きする', () async {
    final prefs = await prefsWith(full);
    const newV6 = '2400:4053:3be9:a000:dead:beef:1:2';

    await saveAdvertisedRoutes(
        prefs, ipv6: newV6, ipv4Global: v4, ipv4Port: 49674);

    expect(prefs.getString('ipv6'), newV6);
    expect(prefs.getInt('ipv4_port'), 49674);
    expect(candsOf(prefs),
        [lan, 'https://[$newV6]:8765', 'https://118.3.207.166:49674']);
  });

  test('何も保存されていない時に空で来ても壊れない(ペアリング前)', () async {
    final prefs = await prefsWith({'url': lan});

    await saveAdvertisedRoutes(prefs, ipv6: '', ipv4Global: '', ipv4Port: 0);

    expect(prefs.getString('ipv6'), isNull);
    expect(candsOf(prefs), [lan]);
  });

  test('答えが取れなかった時は呼ばない＝前の値が残る', () async {
    final prefs = await prefsWith(full);

    // 伝言板が読めない / connection-infoが失敗 は「道が無い」ではないので、
    // 呼び出し側(main.dart の if (host != null)、info == null の早期return)が
    // ここを呼ばない。呼ばなければ前回の値で候補が組める。
    expect(prefs.getString('ipv6'), v6);
    expect(candsOf(prefs),
        [lan, 'https://[$v6]:8765', 'https://118.3.207.166:52736']);
  });
}
