// offerのSDPに何が乗っているかを見る。
//
// サーバー(manga_server_app.py の _offer_is_datachannel_only、v1.2.2で追加)は、
// m=audioやm=videoを含むofferを「アプリ以外からのもの」として黙って捨てる
// (見知らぬSDPをaiortcのコーデック解析に渡さないため)。アプリは本の転送に
// DataChannelしか使わないので、映像・音声を申し込む理由は無い。
//
// 捨てられたofferには答えが返らないので、アプリは来ない答えを待ち続ける。
// 送る前にここで同じ見方をして、食い違っていたら送らずに諦める。

/// サーバーがこのofferを受け取るか。向こうの _offer_is_datachannel_only と
/// 同じ判定をする。
///
/// m=行が1つも無いものも向こうは捨てる(DataChannelの口が無いofferは用を
/// 為さない)ので、ここでも偽を返す。
bool offerIsDataChannelOnly(String sdp) {
  final mlines = _mLines(sdp);
  return mlines.isNotEmpty &&
      mlines.every((l) => l.startsWith('m=application '));
}

/// offerに乗っている映像・音声の種類(ログに出す用)。DataChannelだけなら空。
List<String> mediaKindsIn(String sdp) => _mLines(sdp)
    .where((l) => !l.startsWith('m=application '))
    .map((l) => l.substring(2).split(' ').first)
    .toSet()
    .toList();

/// SDPのm=行。行末のCRでも行頭の空白でも拾える(Python側のsplitlines()と
/// strip()に合わせる)。
List<String> _mLines(String sdp) => sdp
    .split('\n')
    .map((l) => l.trim())
    .where((l) => l.startsWith('m='))
    .toList();
