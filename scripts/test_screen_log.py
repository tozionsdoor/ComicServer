# -*- coding: utf-8 -*-
"""画面のログ欄を「サーバーの状態」と「人が手を打つ必要がある事」だけに絞った件の検証。

画面のログ欄は10行ほどしか見えないのに、1回1回の出来事（本を開くたびの先読み完了、
100冊ごとの進捗、WebRTCのセッション1本ごとの経過、外から覗かれた404）が流れていて、
本当に見たい行（外からの経路、承認待ちの端末、異常）が押し出されて読めなかった。
ログファイルには全部残るので、画面に出す行を絞る。

誰が接続したかは画面に残す。HTTPの「接続:」には端末名を足した（IPだけでは誰だか
分からない）。P2Pは端末名の分かる1行に集約して、そちらを画面に出す。

併せて画面の控えを300行で打ち切る（入れっぱなしで稼働している間ずっと溜まっていた）。

    python scripts/test_screen_log.py
"""
import os, sys, ast, queue, logging, tempfile, importlib.util

os.environ.pop("KEIRI_PYTHON", None)
os.environ["ARCHIVE_APP_DIR"] = tempfile.mkdtemp(prefix="scrlog_app_")
os.environ["ARCHIVE_IPC_PORT"] = "18795"
os.environ["ARCHIVE_STARTUP_DIR"] = tempfile.mkdtemp(prefix="scrlog_su_")
sys.stdout.reconfigure(encoding="utf-8")

SRC = os.environ.get("MSS_SRC") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manga_server_app.py")

NG = 0
def check(label, ok, detail=""):
    global NG
    if not ok:
        NG += 1
    print(("  OK   " if ok else "  NG   ") + label + (("  " + str(detail)) if not ok else ""))


# ── 1. どの行がどちらへ行くか（ソースを読んで突き合わせる） ──────────────────
print("\n── 1. ログの行き先（ソース） ──")

SCREEN_METHODS = {"put", "_log"}
FILE_METHODS   = {"put_file_only", "_log_detail"}

def render(node):
    """ログに渡される文字列の雛形。差し込み部分は {} にする。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(render(v) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        return "{}"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return render(node.left) + render(node.right)
    return ""

with open(SRC, encoding="utf-8") as f:
    tree = ast.parse(f.read())

calls = []   # (行き先, 雛形, 行番号)
for node in ast.walk(tree):
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        continue
    recv = node.func.value
    name = recv.id if isinstance(recv, ast.Name) else None
    if name not in ("_log_queue", "self"):
        continue
    attr = node.func.attr
    if attr in SCREEN_METHODS:
        where = "画面"
    elif attr in FILE_METHODS:
        where = "ファイル"
    else:
        continue
    if name == "self" and attr not in ("_log", "_log_detail"):
        continue
    if not node.args:
        continue
    calls.append((where, render(node.args[0]), node.lineno))

check("ログの呼び出しを拾えた", len(calls) >= 100, f"{len(calls)}件")

FILE_ONLY = [
    "[キャッシュ] {}/{} 冊完了",
    "[キャッシュ] 本文先読み完了",
    "[キャッシュ] {} 冊は表紙が取れなかった",
    "[発見] LAN自動発見を待機中",
    "[WARN] 表紙取得失敗",
    "[WebRTC] トークンを再認証しました",
    "[WebRTC] Answer送信完了",
    "[WebRTC] P2P接続確立",
    "[WebRTC] Firebase token期限切れ",
    "[WebRTC] 古いセッションを破棄",
    "[WebRTC] 新セッション",
    "[WebRTC] シグナリング開始",
    "[IPv4] PCP: ルーター",
    "[外部] 到達",
    "[DEBUG] TLS証明書確認中",
    "  cert fingerprint",
    "[DEBUG] UvicornThread",
    "[DEBUG] start()",
    "[DEBUG] IPアドレス取得中",
    "ブラウザでビューワーを開きました",
    "システムトレイに格納しました",
]
SCREEN = [
    "[HTTP] 接続",
    "[WebRTC] P2P接続: {}",
    "[認証] 新端末が接続要求中",
    "[認証] 既承認端末が再ペアリング",
    "分間ブロックしました",
    "[認証] 端末を承認しました",
    "[安全]",
    "[更新]",
    "[警告] WinRAR が見つかりません",
    "[ERROR] サーバー起動失敗",
    "[キャッシュ] 完了",
    "[IPv4] UPnP: TCPポート",
    "[IPv6] UPnP: 失敗",
    "[接続情報] Firebase更新",
    "[注意] フォルダのロック",
    "[自動起動] 登録先が古かった",
    "サーバー起動完了",
    "サーバーを停止しました",
    "スキャン完了",
]

for frag in FILE_ONLY:
    hit = [(w, ln) for w, t, ln in calls if frag in t]
    bad = [ln for w, ln in hit if w != "ファイル"]
    check(f"ファイルだけ: {frag}", bool(hit) and not bad,
          "見つからない" if not hit else f"画面に出ている行 {bad}")

for frag in SCREEN:
    hit = [(w, ln) for w, t, ln in calls if frag in t]
    bad = [ln for w, ln in hit if w != "画面"]
    check(f"画面に残す: {frag}", bool(hit) and not bad,
          "見つからない" if not hit else f"ファイルだけになっている行 {bad}")


# ── ここから実物を読み込む ────────────────────────────────────────────────────
spec = importlib.util.spec_from_file_location("mss", SRC)
mod = importlib.util.module_from_spec(spec)
sys.modules["mss"] = mod
spec.loader.exec_module(mod)


# ── 2. キュー自身の振り分け ──────────────────────────────────────────────────
print("\n── 2. キューの振り分け ──")
logfile = os.path.join(os.environ["ARCHIVE_APP_DIR"], "q.log")
q = mod._FileLoggingQueue(__import__("pathlib").Path(logfile))
q.put("画面にも出る行")
q.put_file_only("ファイルだけの行")
drained = []
try:
    while True:
        drained.append(q.get_nowait())
except queue.Empty:
    pass
with open(logfile, encoding="utf-8") as f:
    written = f.read()
check("put は画面の列に入る", drained == ["画面にも出る行"], drained)
check("put_file_only は画面の列に入らない", "ファイルだけの行" not in drained)
check("どちらもファイルには残る",
      "画面にも出る行" in written and "ファイルだけの行" in written)


# ── 3. uvicorn のログは警告以上だけ画面へ ────────────────────────────────────
print("\n── 3. uvicorn のログ ──")
class FakeQueue:
    def __init__(self):
        self.screen, self.file = [], []
    def put(self, item, block=True, timeout=None):
        self.screen.append(item); self.file.append(item)
    def put_file_only(self, item):
        self.file.append(item)

fq = FakeQueue()
mod._log_queue = fq
h = mod._QueueHandler()

def rec(name, level, msg):
    return logging.LogRecord(name, level, "x", 1, msg, None, None)

h.emit(rec("uvicorn.access", logging.INFO, '1.2.3.4:5 - "GET /api/books HTTP/1.1" 404'))
h.emit(rec("uvicorn.access", logging.INFO, '1.2.3.4:5 - "GET /x HTTP/1.1" 403'))
h.emit(rec("uvicorn.error", logging.INFO, "Started server process"))
h.emit(rec("uvicorn.error", logging.WARNING, "Invalid HTTP request received"))
h.emit(rec("uvicorn.error", logging.ERROR, "Exception in ASGI application"))
h.emit(rec("uvicorn.access", logging.INFO, '1.2.3.4:5 - "GET /api/pages/1 HTTP/1.1" 200'))
h.emit(rec("uvicorn.access", logging.INFO, '1.2.3.4:5 - "GET /favicon.ico HTTP/1.1" 404'))

check("404は画面に出ない", not any("404" in m for m in fq.screen), fq.screen)
check("404はファイルに残る", any("404" in m for m in fq.file))
check("403は画面に出ない", not any("403" in m for m in fq.screen))
check("uvicorn自身の起動メッセージも画面に出ない",
      not any("Started server process" in m for m in fq.screen))
check("その起動メッセージはファイルに残る",
      any("Started server process" in m for m in fq.file))
check("警告は画面に出る", any("Invalid HTTP request" in m for m in fq.screen))
check("ERROR（=500）は画面に出る",
      any("Exception in ASGI application" in m for m in fq.screen))
check("200はどちらにも出ない", not any('" 200' in m for m in fq.file))
check("faviconはどちらにも出ない", not any("favicon" in m for m in fq.file))


# ── 4. 誰が接続したか（HTTPの「接続:」） ─────────────────────────────────────
print("\n── 4. 誰が接続したか ──")
mod._config = {"devices": {
    "dev-aaaaaaaaaaaa": {"status": "approved", "token": "tok-aaa", "name": "居間のタブレット"},
    "dev-bbbbbbbbbbbb": {"status": "approved", "token": "tok-bbb", "name": "Pixel 8"},
}}
mod._books = {}
mod._http_conn_log.clear()

class FakeReq:
    def __init__(self, ip, token=None):
        self.client = type("C", (), {"host": ip})()
        self.headers = {"authorization": f"Bearer {token}"} if token else {}
        self.query_params = {}
        self.cookies = {}

fq.screen.clear(); fq.file.clear()
who_a = mod._check_auth(FakeReq("192.168.0.30", "tok-aaa"))
who_b = mod._check_auth(FakeReq("192.168.0.31", "tok-bbb"))
check("_check_auth が端末名を返す", (who_a, who_b) == ("居間のタブレット", "Pixel 8"),
      (who_a, who_b))

mod.status(FakeReq("192.168.0.30"), who_a)
check("接続の1行に端末名が入る",
      any("端末「居間のタブレット」" in m and "192.168.0.30" in m for m in fq.screen),
      fq.screen)
check("接続の1行は画面に出る", any("[HTTP] 接続" in m for m in fq.screen))

n = len(fq.screen)
for _ in range(20):
    mod.status(FakeReq("192.168.0.30"), who_a)
check("同じ端末が何度ポーリングしても増えない", len(fq.screen) == n, fq.screen[n:])

mod.status(FakeReq("192.168.0.30"), who_b)
check("同じIPから別の端末が来れば出る",
      any("端末「Pixel 8」" in m for m in fq.screen), fq.screen)

mod._http_conn_log.clear(); fq.screen.clear()
mod.status(FakeReq("127.0.0.1"), "")
check("端末名が空でも1行は出る（鍵括弧は付けない）",
      any("[HTTP] 接続" in m and "端末「" not in m for m in fq.screen), fq.screen)


# ── 5. P2Pの行は端末名の1行だけが画面に出る ──────────────────────────────────
print("\n── 5. P2Pで誰が繋いだか ──")
label = mod._device_label_for_message('{"token": "tok-bbb"}')
check("トークンから端末名を引ける", "Pixel 8" in label and "認証成功" in label, label)
label2 = mod._device_label_for_message('{"token": "でたらめ"}')
check("知らないトークンは失敗として出る", "認証失敗" in label2, label2)


# ── 6. 画面の控えを300行で打ち切る（本物のTextで確かめる） ───────────────────
print("\n── 6. 300行で打ち切る ──")
check("上限は300行", mod.LOG_BOX_LINES == 300, mod.LOG_BOX_LINES)
try:
    import tkinter as tk
    root = tk.Tk()
    root.withdraw()
    box = tk.Text(root)
    fake_gui = type("G", (), {"_log_box": box, "after": lambda *a, **k: None})()
    fake_gui._poll_log = lambda: None   # 末尾の after() が参照するだけ
    real_q = queue.Queue()
    mod._log_queue = real_q
    for i in range(1, 401):
        real_q.put(f"L{i}")
    mod.App._poll_log(fake_gui)
    text = box.get("1.0", "end-1c")
    lines = text.split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    check("400行入れたら300行になる", len(lines) == 300, len(lines))
    check("残るのは新しい方", lines[0] == "L101" and lines[-1] == "L400",
          (lines[0], lines[-1]))
    for i in range(401, 411):
        real_q.put(f"L{i}")
    mod.App._poll_log(fake_gui)
    lines = [x for x in box.get("1.0", "end-1c").split("\n") if x != ""]
    check("足しても300行のまま", len(lines) == 300, len(lines))
    check("足した分が末尾に在る", lines[-1] == "L410", lines[-1])
    real_q.put("最後の1行")
    mod.App._poll_log(fake_gui)
    lines = [x for x in box.get("1.0", "end-1c").split("\n") if x != ""]
    check("1行だけでも壊れない", lines[-1] == "最後の1行" and len(lines) == 300, len(lines))
    root.destroy()
except tk.TclError as e:
    check("本物のTextで確かめられた", False, e)

print()
print("NG" if NG else "すべて合格", NG if NG else "")
sys.exit(1 if NG else 0)
