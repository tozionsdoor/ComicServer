# -*- coding: utf-8 -*-
"""UPnPの転送を「リース0で一度だけ登録し、巡回では触らない」ことの検証。

ルーターの表から転送が消える現象は、こちらが毎分入れ直していたことで起きていた
（MovieServer側の実測: 無期限で置いて触らない行は8時間半で一度も欠けず、同じ時間に
入れ直している行はMovieServerが15回、ArcHiveの2行が6回/5回消えた）。
表は「読むのは安全、書くと揺れる」ので、書くのは次の3か所だけに絞った。
  (1) 新しく登録する時（リース0）
  (2) ルーターが「その登録は無い」と明言した時の入れ直し
  (3) 起動後1回だけ、前の版が残した期限付きを無期限へ書き換える
この試験は「それ以外では1文字も書かない」ことと、無期限を断るルーターでは
ちゃんと期限付きへ退避して延長を続けることを確かめる。
削除はこの機種だと他の機器の登録まで巻き込むので、巡回からは一度も出さない。

    python scripts/test_upnp_lease.py

MSS_SRC に別の manga_server_app.py を指すと、そちらを試験する（修正前との比較用）。
"""
import os, sys, tempfile, importlib.util, re, io

os.environ.pop("KEIRI_PYTHON", None)
os.environ["ARCHIVE_APP_DIR"] = tempfile.mkdtemp(prefix="lease_app_")
os.environ["ARCHIVE_IPC_PORT"] = "18795"
os.environ["ARCHIVE_STARTUP_DIR"] = tempfile.mkdtemp(prefix="lease_su_")
sys.stdout.reconfigure(encoding="utf-8")

SRC = os.environ.get("MSS_SRC") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manga_server_app.py")
spec = importlib.util.spec_from_file_location("mss", SRC)
mod = importlib.util.module_from_spec(spec)
sys.modules["mss"] = mod
spec.loader.exec_module(mod)

IP, PORT, PREV = "192.168.0.10", 8765, 51820
MYDESC = f"{mod._UPNP_MAP_DESC}:{PORT}"


def envelope(inner=""):
    return ('<?xml version="1.0"?><s:Envelope '
            'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
            + inner + "</s:Body></s:Envelope>")

def fault(code, desc="x"):
    return envelope("<s:Fault><detail><UPnPError>"
                    f'<errorCode xmlns="">{code}</errorCode>'
                    f"<errorDescription>{desc}</errorDescription>"
                    "</UPnPError></detail></s:Fault>")

def row(ext, client=IP, iport=PORT, desc=None, lease=0):
    desc = MYDESC if desc is None else desc
    return envelope(
        f"<NewExternalPort>{ext}</NewExternalPort><NewProtocol>TCP</NewProtocol>"
        f"<NewInternalClient>{client}</NewInternalClient>"
        f"<NewInternalPort>{iport}</NewInternalPort><NewEnabled>1</NewEnabled>"
        f"<NewPortMappingDescription>{desc}</NewPortMappingDescription>"
        f"<NewLeaseDuration>{lease}</NewLeaseDuration>")

BLANK = envelope("<NewExternalPort></NewExternalPort><NewProtocol></NewProtocol>"
                 "<NewInternalClient></NewInternalClient><NewInternalPort></NewInternalPort>"
                 "<NewEnabled></NewEnabled><NewPortMappingDescription></NewPortMappingDescription>")
OK = envelope("<u:AddPortMappingResponse />")
EXTIP = envelope("<NewExternalIPAddress>118.3.207.166</NewExternalIPAddress>")

# 実機の表を模す: 前にPlexが2行
PLEX = [row(32400, "192.168.0.50", 32400, "Plex"), row(32469, "192.168.0.50", 32469, "Plex")]
END = fault(713)


class Router:
    def __init__(self, specific, generic, add=lambda p, lease: OK):
        self.specific, self.generic, self.add_fn = specific, generic, add
        self.calls = []

    def soap(self, url, stype, action, body=""):
        self.calls.append((action, body))
        if action == "GetExternalIPAddress":
            return EXTIP
        if action == "GetSpecificPortMappingEntry":
            return self.specific(int(re.search(r"<NewExternalPort>(\d+)<", body).group(1)))
        if action == "GetGenericPortMappingEntry":
            return self.generic(int(re.search(r"<NewPortMappingIndex>(\d+)<", body).group(1)))
        if action == "AddPortMapping":
            return self.add_fn(int(re.search(r"<NewExternalPort>(\d+)<", body).group(1)),
                               int(re.search(r"<NewLeaseDuration>(\d+)<", body).group(1)))
        return OK

    def adds(self):
        """登録した (外部ポート, リース秒) の一覧。リース0＝無期限。"""
        return [(int(re.search(r"<NewExternalPort>(\d+)<", b).group(1)),
                 int(re.search(r"<NewLeaseDuration>(\d+)<", b).group(1)))
                for a, b in self.calls if a == "AddPortMapping"]

    def deletes(self):
        return [b for a, b in self.calls if a == "DeletePortMapping"]


def run(r, prev=PREV, lease_only=False, lease_fixed=True):
    """1巡回ぶん走らせ、(戻り値, 選ばれた外部ポート, 画面に出たログ) を返す。"""
    mod._upnp_soap = r.soap
    mod._upnp_v4.clear(); mod._upnp_v4.update({"url": "http://r/ctl", "stype": "urn:svc"})
    mod._upnp_abandoned.clear()
    mod._upnp_lease_only = lease_only
    mod._upnp_lease_fixed = lease_fixed
    mod._upnp_fail_streak = 0
    mod._upnp_ever_opened = True
    mod._upnp_last_conflict_note = ""
    mod._upnp_last_fail_note = ""
    mod._external_ipv4, mod._external_ipv4_port = "118.3.207.166", prev
    mod._config["upnp_ipv4_open"] = True
    mod._config["upnp_external_port"] = prev
    mod._support_state["blocked"] = False
    mod.save_config = lambda c: None
    while not mod._log_queue.empty():
        mod._log_queue.get()
    ret = mod._upnp_open_ipv4(IP, PORT)
    logs = []
    while not mod._log_queue.empty():
        logs.append(str(mod._log_queue.get()))
    return ret, mod._external_ipv4_port, logs


NG = 0
all_deletes = []
def check(name, cond, extra=""):
    global NG
    if cond:
        print(f"  OK   {name}")
    else:
        NG += 1
        print(f"  NG   {name}  {extra}")


print("1) ルーターが持っている（mine）→ 1文字も書かない")
r = Router(specific=lambda p: row(p) if p == PREV else fault(714),
           generic=lambda i: PLEX[i] if i < 2 else END)
ret, chosen, logs = run(r); all_deletes += r.deletes()
check("前回ポートを維持する", chosen == PREV, f"chosen={chosen}")
check("登録を一度も書かない", r.adds() == [], str(r.adds()))
check("削除も出さない", r.deletes() == [], str(r.deletes()))
check("画面に何も出さない", logs == [], str(logs))

print()
print("2) ルーターが答えない（unknown）→ 書かない（曖昧な答えで動かない）")
r = Router(specific=lambda p: "", generic=lambda i: "")
ret, chosen, logs = run(r); all_deletes += r.deletes()
check("前回ポートを維持する", chosen == PREV, f"chosen={chosen}")
check("登録を書かない", r.adds() == [], str(r.adds()))
check("見捨てない", PREV not in mod._upnp_abandoned, str(mod._upnp_abandoned))

print()
print("3) 「その登録は無い」と明言された（714）→ ここだけ入れ直す。リースは0")
r = Router(specific=lambda p: fault(714, "NoSuchEntryInArray"),
           generic=lambda i: PLEX[i] if i < 2 else END)
ret, chosen, logs = run(r); all_deletes += r.deletes()
check("同じポートで入れ直す（替えない）", chosen == PREV, f"chosen={chosen}")
check("無期限で登録する", r.adds() == [(PREV, 0)], str(r.adds()))
check("削除は出さない", r.deletes() == [], str(r.deletes()))

print()
print("4) 真っさらな初回（覚えているポートが無い）→ 無期限で登録")
r = Router(specific=lambda p: fault(714), generic=lambda i: PLEX[i] if i < 2 else END)
ret, chosen, logs = run(r, prev=0); all_deletes += r.deletes()
check("待ち受けポートで開ける", chosen == PORT, f"chosen={chosen}")
check("無期限で登録する", r.adds() == [(PORT, 0)], str(r.adds()))

print()
print("5) 自分の古い登録（desc完全一致・転送先が違う）→ 消さずに上書きAdd")
r = Router(specific=lambda p: row(p, IP, 9999, MYDESC),
           generic=lambda i: PLEX[i] if i < 2 else END)
ret, chosen, logs = run(r); all_deletes += r.deletes()
check("同じポートを使う", chosen == PREV, f"chosen={chosen}")
check("無期限で上書きする", r.adds() == [(PREV, 0)], str(r.adds()))
check("削除は出さない（他の機器を巻き込むので）", r.deletes() == [], str(r.deletes()))

print()
print("6) 無期限を断るルーター → 期限付きへ退避し、以後は延長を続ける")
def add_refuse_perm(p, lease):
    return fault(402, "Invalid Args") if lease == 0 else OK
r = Router(specific=lambda p: fault(714), generic=lambda i: PLEX[i] if i < 2 else END,
           add=add_refuse_perm)
ret, chosen, logs = run(r); all_deletes += r.deletes()
check("まず無期限を試す", r.adds() and r.adds()[0] == (PREV, 0), str(r.adds()))
check("断られたら期限付きで登録する",
      (PREV, mod._UPNP_FALLBACK_LEASE) in r.adds(), str(r.adds()))
check("ポートは開けたことになる", chosen == PREV, f"chosen={chosen}")
check("その機種だと分かったら覚える", mod._upnp_lease_only is True)
check("理由を画面に出す", any("無期限の登録を受け付けない" in x for x in logs), str(logs))

print("   （続き）その機種では mine でも毎分延長する")
r2 = Router(specific=lambda p: row(p) if p == PREV else fault(714),
            generic=lambda i: PLEX[i] if i < 2 else END, add=add_refuse_perm)
ret, chosen, logs = run(r2, lease_only=True); all_deletes += r2.deletes()
check("期限付きで入れ直す", r2.adds() == [(PREV, mod._UPNP_FALLBACK_LEASE)], str(r2.adds()))
check("ポートは維持", chosen == PREV, f"chosen={chosen}")

print()
print("7) 前の版が残した期限付きの登録 → 起動後1回だけ無期限へ書き換える")
r = Router(specific=lambda p: row(p, lease=3589) if p == PREV else fault(714),
           generic=lambda i: PLEX[i] if i < 2 else END)
ret, chosen, logs = run(r, lease_fixed=False); all_deletes += r.deletes()
check("無期限で書き換える", r.adds() == [(PREV, 0)], str(r.adds()))
check("済んだ印を立てる", mod._upnp_lease_fixed is True)
check("ポートは維持", chosen == PREV, f"chosen={chosen}")
check("画面には出さない（ログファイルだけ）", logs == [], str(logs))

print("   （続き）2巡目はもう書かない")
r2 = Router(specific=lambda p: row(p, lease=3589) if p == PREV else fault(714),
            generic=lambda i: PLEX[i] if i < 2 else END)
ret, chosen, logs = run(r2, lease_fixed=True); all_deletes += r2.deletes()
check("1文字も書かない", r2.adds() == [], str(r2.adds()))

print("   （続き）期限が残っていなければ書き換えもしない")
r3 = Router(specific=lambda p: row(p, lease=0) if p == PREV else fault(714),
            generic=lambda i: PLEX[i] if i < 2 else END)
ret, chosen, logs = run(r3, lease_fixed=False); all_deletes += r3.deletes()
check("書かない", r3.adds() == [], str(r3.adds()))
check("済んだ印は立てる（毎分調べ直さない）", mod._upnp_lease_fixed is True)

print()
print("8) 他人に占有されている → 奪わず別ポート。それでも削除は出さない")
r = Router(specific=lambda p: (row(p, "192.168.0.60", 80, "Other") if p == PREV
                               else fault(714)),
           generic=lambda i: PLEX[i] if i < 2 else END)
ret, chosen, logs = run(r); all_deletes += r.deletes()
check("前回ポートは見捨てる", PREV in mod._upnp_abandoned, str(mod._upnp_abandoned))
check("別のポートへ移る", chosen not in (0, PREV), f"chosen={chosen}")
check("移った先も無期限で登録", all(l == 0 for p, l in r.adds()), str(r.adds()))
check("削除は出さない", r.deletes() == [], str(r.deletes()))

print()
print("9) 巡回の全筋書きを通して DeletePortMapping を一度も出していない")
check("削除ゼロ", all_deletes == [], str(all_deletes))
# 筋書きの網だけに頼らず、関数の中に削除の口そのものが無いことも見る。
# （将来うっかり巡回から消せる道を足したら、ここで落ちる）
def _strings_in(code, seen=None):
    seen = set() if seen is None else seen
    if id(code) in seen:
        return
    seen.add(id(code))
    for c in code.co_consts:
        if isinstance(c, str):
            yield c
        elif hasattr(c, "co_consts"):
            yield from _strings_in(c, seen)

check("巡回の関数の中に削除の口が無い",
      not any("DeletePortMapping" in t for t in _strings_in(mod._upnp_open_ipv4.__code__)))
check("消すのは持ち主確認付きの道だけ",
      any("DeletePortMapping" in t for t in _strings_in(mod._upnp_delete_if_mine.__code__)))

print()
print("NG count =", NG)
sys.exit(1 if NG else 0)
