import 'package:flutter_test/flutter_test.dart';

import 'package:comicserver_app/services/api_service.dart';

/// 表紙を端末に保存する時の目印が、接続の経路に左右されないかの確認。
///
/// 以前は目印がURLそのものだったので、家のWi-Fiでも LANのIPv4 と IPv6 の
/// どちらが先に繋がるかで目印が変わり、保存してある表紙が当たらずに
/// 本棚を開くたびサーバーから取り直していた（NASだと特に遅く見えた）。
/// P2Pは手元の中継のポートが毎回変わるので必ず外れていた。
///
/// ここで守りたいのは
///  - 経路（LAN／IPv6／グローバルIPv4／P2P）が違っても同じ本なら同じ目印
///  - 別のサーバーの同じ本IDは別の目印（PCとNASを両方使う人の表紙が混ざらない）
///  - 証明書の指紋が無い古い接続でも、保存してある接続先で安定して決まる
void main() {
  const fp = 'AB:CD:EF:01:23:45';
  const bid = '0123456789abcdef0123456789abcdef';

  group('serverKeyFor', () {
    test('指紋があれば経路のURLに関係なく指紋で決まる', () {
      final viaLan = serverKeyFor(
          certFingerprint: fp, primaryUrl: 'https://192.168.0.216:8765');
      final viaV6 = serverKeyFor(
          certFingerprint: fp, primaryUrl: 'https://[2400:4053::1]:8765');
      final viaP2p = serverKeyFor(
          certFingerprint: fp, primaryUrl: 'http://127.0.0.1:53211');
      expect(viaV6, viaLan);
      expect(viaP2p, viaLan);
    });

    test('指紋の書き方（コロン・大小文字・前後の空白）の揺れは同じ印になる', () {
      expect(
        serverKeyFor(certFingerprint: ' abcdef012345 ', primaryUrl: ''),
        serverKeyFor(certFingerprint: fp, primaryUrl: ''),
      );
    });

    test('別の証明書なら別の印', () {
      expect(
        serverKeyFor(certFingerprint: 'AA:BB', primaryUrl: 'https://x:8765'),
        isNot(serverKeyFor(certFingerprint: 'CC:DD', primaryUrl: 'https://x:8765')),
      );
    });

    test('指紋が無ければ保存してある接続先で決まり、末尾の/やhttpの揺れは吸収する', () {
      final a = serverKeyFor(
          certFingerprint: '', primaryUrl: 'https://192.168.0.216:8765');
      expect(
          serverKeyFor(certFingerprint: '', primaryUrl: 'http://192.168.0.216:8765/'),
          a);
      expect(
          serverKeyFor(certFingerprint: '', primaryUrl: 'https://192.168.0.25:8765'),
          isNot(a));
    });

    test('指紋の印とURLの印が取り違えられることはない', () {
      expect(serverKeyFor(certFingerprint: 'abc', primaryUrl: ''), startsWith('fp-'));
      expect(serverKeyFor(certFingerprint: '', primaryUrl: 'abc'), startsWith('url-'));
    });
  });

  group('coverCacheKeyFor', () {
    test('同じサーバーの同じ本なら同じ目印、本が違えば別', () {
      final s = serverKeyFor(certFingerprint: fp, primaryUrl: '');
      expect(coverCacheKeyFor(serverKey: s, bookId: bid),
          coverCacheKeyFor(serverKey: s, bookId: bid));
      expect(coverCacheKeyFor(serverKey: s, bookId: bid),
          isNot(coverCacheKeyFor(serverKey: s, bookId: 'other')));
    });

    test('別のサーバーの同じ本IDは別の目印', () {
      final pc = serverKeyFor(certFingerprint: 'AA', primaryUrl: '');
      final nas = serverKeyFor(certFingerprint: 'BB', primaryUrl: '');
      expect(coverCacheKeyFor(serverKey: pc, bookId: bid),
          isNot(coverCacheKeyFor(serverKey: nas, bookId: bid)));
    });

    test('目印はURLの形をしていない（URL単位の古い保存と混ざらない）', () {
      final k = coverCacheKeyFor(
          serverKey: serverKeyFor(certFingerprint: fp, primaryUrl: ''), bookId: bid);
      expect(k.startsWith('http'), isFalse);
      expect(k, contains(bid));
    });
  });
}
