import 'package:flutter_test/flutter_test.dart';

import 'package:comicserver_app/services/sdp_media.dart';

/// P2Pのofferに何を乗せて送るかの確認。
///
/// server.logでは、v1.2.2以降P2Pは一度も繋がっていなかった(11-23以降「映像/音声を
/// 含むofferを拒否」が4件、「新セッション」は0件)。flutter_webrtcの
/// `createOffer()`を引数なしで呼ぶと`OfferToReceiveAudio/Video = true`が
/// 既定で入り、offerにrecvonlyの`m=audio`と`m=video`が付く。サーバー
/// (manga_server_app.py `_offer_is_datachannel_only`)はそれを
/// 「アプリ以外からのもの」として黙って捨てるので、答えが返らない。
///
/// ここで守りたいのは、サーバーの見方とこちらの見方が食い違わない事。
/// 判定が食い違うと「送ったのに答えが来ない」で待ち続けるだけになり、
/// ログにも理由が残らない(今回それで気付くのに時間が掛かった)。
void main() {
  // 本物のSDPは行末がCRLF。サーバーのsplitlines()はどちらでも割る。
  String sdp(List<String> lines) => '${lines.join('\r\n')}\r\n';

  const head = [
    'v=0',
    'o=- 4611731400430051336 2 IN IP4 127.0.0.1',
    's=-',
    't=0 0',
    'a=extmap-allow-mixed',
    'a=msid-semantic: WMS',
  ];

  const dataChannel = [
    'm=application 9 UDP/DTLS/SCTP webrtc-datachannel',
    'c=IN IP4 0.0.0.0',
    'a=ice-ufrag:3Jdm',
    'a=mid:0',
    'a=sctp-port:5000',
    'a=max-message-size:262144',
  ];

  const recvonlyAudio = [
    'm=audio 9 UDP/TLS/RTP/SAVPF 111 63 9 0 8 13 110 126',
    'c=IN IP4 0.0.0.0',
    'a=rtcp:9 IN IP4 0.0.0.0',
    'a=mid:1',
    'a=recvonly',
    'a=rtpmap:111 opus/48000/2',
  ];

  const recvonlyVideo = [
    'm=video 9 UDP/TLS/RTP/SAVPF 96 97 98 99',
    'c=IN IP4 0.0.0.0',
    'a=rtcp:9 IN IP4 0.0.0.0',
    'a=mid:2',
    'a=recvonly',
    'a=rtpmap:96 VP8/90000',
  ];

  group('サーバーが受け取るofferか', () {
    test('DataChannelだけなら通る(直した後のoffer)', () {
      final s = sdp([...head, 'a=group:BUNDLE 0', ...dataChannel]);
      expect(offerIsDataChannelOnly(s), isTrue);
      expect(mediaKindsIn(s), isEmpty);
    });

    test('映像・音声が付いていたら通らない(引数なしcreateOfferのoffer)', () {
      final s = sdp([
        ...head,
        'a=group:BUNDLE 0 1 2',
        ...recvonlyAudio,
        ...recvonlyVideo,
        ...dataChannel,
      ]);
      expect(offerIsDataChannelOnly(s), isFalse);
      expect(mediaKindsIn(s), containsAll(<String>['audio', 'video']));
    });

    test('音声だけでも通らない', () {
      final s = sdp([...head, ...recvonlyAudio, ...dataChannel]);
      expect(offerIsDataChannelOnly(s), isFalse);
      expect(mediaKindsIn(s), <String>['audio']);
    });

    test('行末がLFだけでも同じ判定になる', () {
      final lf = [...head, ...recvonlyVideo, ...dataChannel].join('\n');
      expect(offerIsDataChannelOnly(lf), isFalse);
      expect(mediaKindsIn(lf), <String>['video']);
    });

    test('m=行が1本も無ければ通らない(DataChannelの口が無い)', () {
      final s = sdp(head);
      expect(offerIsDataChannelOnly(s), isFalse);
      // 「何が混ざっている」ではなく「DataChannelが無い」と言い分けるため、
      // ここは空でないといけない。
      expect(mediaKindsIn(s), isEmpty);
    });

    test('空文字でも落ちない', () {
      expect(offerIsDataChannelOnly(''), isFalse);
      expect(mediaKindsIn(''), isEmpty);
    });
  });

  group('サーバーと同じ字の読み方', () {
    test('m=applicationの後ろに空白が無いものはDataChannelとして数えない', () {
      // サーバーはstartswith("m=application ")で見る。空白まで含めて
      // 一致しなければ捨てられるので、こちらも通してはいけない。
      final s = sdp([...head, 'm=applicationfoo 9 UDP/DTLS/SCTP x']);
      expect(offerIsDataChannelOnly(s), isFalse);
      expect(mediaKindsIn(s), <String>['applicationfoo']);
    });

    test('m=行の前に空白があっても拾う(向こうはstrip()してから見る)', () {
      final s = sdp([...head, '   m=video 9 UDP/TLS/RTP/SAVPF 96']);
      expect(offerIsDataChannelOnly(s), isFalse);
      expect(mediaKindsIn(s), <String>['video']);
    });

    test('m=を含む属性行は数えない(行頭だけを見る)', () {
      final s = sdp([
        ...head,
        'a=fmtp:111 minptime=10;useinbandfec=1',
        'a=rid:m=video',
        ...dataChannel,
      ]);
      expect(offerIsDataChannelOnly(s), isTrue);
      expect(mediaKindsIn(s), isEmpty);
    });

    test('同じ種類が2本あっても1つに畳む(ログが長くならないように)', () {
      final s = sdp([
        ...head,
        ...recvonlyVideo,
        'm=video 9 UDP/TLS/RTP/SAVPF 100',
        'a=mid:3',
        ...dataChannel,
      ]);
      expect(mediaKindsIn(s), <String>['video']);
    });
  });
}
