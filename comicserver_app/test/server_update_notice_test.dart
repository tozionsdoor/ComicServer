import 'package:flutter_test/flutter_test.dart';

import 'package:comicserver_app/services/api_service.dart';

/// サーバーが見つけた新しい版を、端末にも知らせる仕掛けの確認。
///
/// アプリ側の目安（minRecommendedServerVersion）は埋め込みの定数なので、それだけに
/// 頼ると「新しいアプリを出すまで、新しいサーバーに永遠に気付けない」状態が続く。
/// そこでサーバーがGitHubで見つけた版を /api/status の update_available に載せ、
/// アプリはそれを読んで知らせる形にした（2026-12-06、v1.2.4から）。
///
/// 画面に出す文字がサーバー任せになるので、ここでは
///  - 版らしい短い表記だけを通す
///  - それ以外（長い文・改行・記号入り・未知の言葉）は空にして何も出さない
///  - 答えの形が違う時は null ＝ 判定できない ＝ 案内も出さない
///  - update_available を載せない古いサーバー（1.2.3以前）では静かなまま
/// を固定する。
void main() {
  group('sanitizeVersionTag', () {
    test('版らしい表記は通す', () {
      expect(ApiService.sanitizeVersionTag('v1.2.4'), 'v1.2.4');
      expect(ApiService.sanitizeVersionTag('1.2.4'), '1.2.4');
      expect(ApiService.sanitizeVersionTag(' v1.2.4 '), 'v1.2.4');
      expect(ApiService.sanitizeVersionTag('v1.2.3.4'), 'v1.2.3.4');
      expect(ApiService.sanitizeVersionTag('2'), '2');
    });

    test('版と言えない表記は空にする', () {
      const ng = [
        '',
        'latest',
        'v1.2.4-beta',
        'v1.2.4 をダウンロード',
        '1.2.4\n2行目',
        '<b>1.2.4</b>',
        'v1.2.3.4.5',              // 点が多すぎる
        'v1.2.4; rm -rf /',
        'v99999999999999999999',   // 20文字より長い
      ];
      for (final s in ng) {
        expect(ApiService.sanitizeVersionTag(s), '', reason: '通してはいけない: $s');
      }
    });
  });

  group('ServerStatus.parse', () {
    test('今の版と、サーバーが見つけた版の両方を読む', () {
      final s = ServerStatus.parse(
          {'server_version': '1.2.4', 'update_available': 'v1.2.5'})!;
      expect(s.version, '1.2.4');
      expect(s.newVersion, 'v1.2.5');
      expect(ApiService.isServerOutdated(s.version), isFalse);
    });

    test('update_available を載せないサーバー（1.2.3以前）は静かなまま', () {
      final s = ServerStatus.parse({'server_version': '1.2.3'})!;
      expect(s.version, '1.2.3');
      expect(s.newVersion, '');
      expect(ApiService.isServerOutdated(s.version), isFalse);
    });

    test('版を名乗らないサーバー（1.2.2より前）は旧版あつかい', () {
      final s = ServerStatus.parse({'books': 3})!;
      expect(s.version, '');
      expect(s.newVersion, '');
      expect(ApiService.isServerOutdated(s.version), isTrue);
    });

    test('答えの形が違えば null（案内を出す材料にしない）', () {
      expect(ServerStatus.parse(null), isNull);
      expect(ServerStatus.parse('ok'), isNull);
      expect(ServerStatus.parse([1, 2]), isNull);
    });

    test('おかしな版は空になり、普通の「更新をお願いします」に落ちる', () {
      final s = ServerStatus.parse({
        'server_version': 'どうぞ更新してください',
        'update_available': 'いますぐ',
      })!;
      expect(s.version, '');
      expect(s.newVersion, '');
      expect(ApiService.isServerOutdated(s.version), isTrue);
    });
  });
}
